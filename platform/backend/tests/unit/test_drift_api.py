# SPDX-License-Identifier: MPL-2.0
"""F2.5 drift API - the full route matrix, with no DB, no broker, no LLM.

Doubling strategy cloned from ``tests/unit/test_remediation_api.py``: build a
MINIMAL FastAPI app containing only :mod:`routers.drift`, then neutralise its
seams -

  * authentication - ``app.dependency_overrides[verify_access_token]`` returns a
    canned user, so no Keycloak/JWT machinery enters a unit test;
  * the DB adapter - ``app.dependency_overrides[get_drift_adapter]`` decides
    whether the process "has" a database; ``None`` exercises the honest 503s;
  * Celery - ``drift_scan_workspace.delay`` / ``drift_scan_all.delay`` are
    replaced by recorders, because a unit test that talks to Redis is testing
    Redis rather than the router.

The fake speaks POSITIONAL tuples with JSON columns held as TEXT - the harder of
the two driver opinions - and raises on unexpected SQL, so a router that sprouts
another query fails here instead of passing vacuously.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_drift_api.py -q
"""

import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import celery_worker  # noqa: E402
import routers.drift as drift  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services.drift.scheduler import _as_utc  # noqa: E402

OPERATOR = {"uid": "uid-operator", "email": "operator@example.com", "role": "admin"}

#: T1 mission D-1: the org this suite's callers belong to. The fake maps
#: ``proj-alpha`` onto it, mirroring production's ``projects.org_id`` anchor.
ORG_ALPHA = "org-alpha"

#: A SECOND org, planted mid-suite so cross-tenant scan rows can be proven
#: invisible through the COALESCE tenancy predicate (kanban T3 GET /scans).
ORG_BETA = "org-beta"

BASE_TIME = datetime(2026, 3, 1, 12, 0, 0, tzinfo=timezone.utc)

DIFF_JSON = json.dumps(
    [
        {"attribute": "instance_type", "before": "t3.small", "after": "t3.medium"},
    ]
)


# ---------------------------------------------------------------------------
# Double
# ---------------------------------------------------------------------------


class FakeDriftAdapter:
    """Enough SQL for ``drift_events``, ``drift_scans`` and CM lookups.

    Filtering is driven by the BOUND PARAMETERS rather than by parsing the WHERE
    clause: the point of these tests is that user text travels as a parameter,
    so reimplementing SQL evaluation here would prove nothing. Dedicated tests
    assert the emitted SQL fragments instead.
    """

    def __init__(self, *, missing_table: bool = False) -> None:
        #: Emulates a fresh database: migration 033 not applied.
        self.missing_table = missing_table
        self.events: Dict[str, Dict[str, Any]] = {}
        #: Scan ledger rows (kanban T3 GET /scans). Same positional-tuple
        #: discipline: the router's SELECT is answered from this dict.
        self.scans: Dict[str, Dict[str, Any]] = {}
        #: Remediation proposals (kanban T3 summary counters). Only the columns
        #: the fleet-summary COUNTs read are carried.
        self.proposals: Dict[str, Dict[str, Any]] = {}
        #: CM bindings (F2.7): only the four columns the trigger SELECTs.
        self.bindings: Dict[str, Dict[str, Any]] = {}
        #: T1 mission D-1: project -> org attribution (``projects.org_id``,
        #: migration 041). Seeded so the router's tenancy probes resolve.
        self.projects: Dict[str, str] = {"proj-alpha": ORG_ALPHA, "proj-beta": ORG_ALPHA}
        self.calls: List[Dict[str, Any]] = []

    # -- driver surface -----------------------------------------------------
    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        self.calls.append({"sql": statement, "params": dict(params)})
        if self.missing_table and ("drift_events" in statement or "drift_scans" in statement):
            table = "drift_scans" if "drift_scans" in statement else "drift_events"
            raise RuntimeError(f'relation "{table}" does not exist')

        if statement.startswith("SELECT COUNT(*) FROM drift_events"):
            return [(len(self._filtered(params)),)]

        if statement.startswith("SELECT COUNT(*) FROM drift_scans"):
            return [(len(self._filtered_scans(params)),)]

        # Kanban T3 fleet reads. These branches MUST precede the drift_scans
        # paged catch-all below: the /workspaces UNION embeds "FROM drift_scans"
        # INSIDE its body and would be swallowed (answered as paged scans).
        if statement.startswith("SELECT severity, COUNT(*) FROM drift_events"):
            return self._tally(self._filtered(params), "severity")

        if statement.startswith("SELECT status, COUNT(*) FROM drift_events"):
            return self._tally(self._filtered(params), "status")

        if statement.startswith("SELECT COUNT(*) FROM remediation_proposals"):
            rows = [
                row for row in self.proposals.values() if self._row_in_caller_org(row, params)
            ]
            wanted = params.get("project_id")
            if wanted:
                rows = [
                    row for row in rows if str(row.get("project_id") or "") == str(wanted)
                ]
            if "status IN ('drafted', 'gated')" in statement:
                rows = [row for row in rows if str(row.get("status")) in ("drafted", "gated")]
            elif "status = 'applied'" in statement:
                cutoff = datetime.now(timezone.utc) - timedelta(days=7)
                rows = [
                    row
                    for row in rows
                    if str(row.get("status")) == "applied"
                    and _as_utc(row.get("updated_at")) is not None
                    and _as_utc(row["updated_at"]) >= cutoff
                ]
            return [(len(rows),)]

        if statement.startswith("SELECT COUNT(*) FROM ("):
            return [(len(self._fleet_workspaces(params)),)]

        if statement.startswith("SELECT workspace_id, event_count, last_detected_at FROM ("):
            fleet = self._fleet_workspaces(params)
            limit = int(params.get("limit") or 50)
            return [tuple(item) for item in fleet[:limit]]

        # Card P4.2 causal-candidate fetch (services/drift/inbox): bounded by
        # source + probe-clock window, org-scoped like every other read. This
        # branch MUST precede the generic drift_events catch-all below (its
        # WHERE carries no key _filtered understands, so the catch-all would
        # answer it with the whole page instead of the candidate set).
        if statement.startswith(
            "SELECT id, project_id, resource_address, detected_at FROM drift_events"
        ):
            wanted_source = str(params.get("infra_source") or "")
            lower = _as_utc(params.get("causal_lo"))
            upper = _as_utc(params.get("causal_hi"))
            columns = self._columns_of(statement)
            rows = []
            for row in self.events.values():
                if not self._row_in_caller_org(row, params):
                    continue
                if str(row.get("source") or "") != wanted_source:
                    continue
                moment = _as_utc(row.get("detected_at"))
                if moment is None or lower is None or upper is None:
                    continue
                if lower <= moment <= upper:
                    rows.append(self._tuple(row, columns))
            return rows

        if statement.startswith("SELECT ") and "FROM drift_scans" in statement:
            columns = self._columns_of(statement)
            return [self._tuple(row, columns) for row in self._paged_scans(params)]

        if statement.startswith("UPDATE drift_events"):
            return self._update(statement, params)

        if statement.startswith("SELECT id, project_id, cm_type, enabled FROM cm_bindings"):
            binding = self.bindings.get(str(params.get("binding_id")))
            if binding is None:
                return []
            return [
                (
                    binding.get("id"),
                    binding.get("project_id"),
                    binding.get("cm_type"),
                    binding.get("enabled"),
                )
            ]

        if statement.startswith("SELECT org_id FROM projects WHERE id"):
            org = self.projects.get(str(params.get("project_id")))
            return [] if org is None else [(org,)]

        if statement.startswith("SELECT id FROM cm_bindings WHERE project_id"):
            wanted = str(params.get("project_id"))
            return [
                (binding["id"],)
                for binding in self.bindings.values()
                if str(binding.get("project_id")) == wanted and binding.get("enabled")
            ]

        if statement.startswith("SELECT ") and "FROM drift_events" in statement:
            columns = self._columns_of(statement)
            if "WHERE id = %(event_id)s" in statement:
                row = self.events.get(str(params.get("event_id")))
                # The COALESCE tenancy predicate applies here too: a cross-tenant
                # id must surface as a 404, exactly like SQL would answer it.
                if row is None or not self._row_in_caller_org(row, params):
                    return []
                return [self._tuple(row, columns)]
            return [self._tuple(row, columns) for row in self._paged(params)]

        raise AssertionError(f"unexpected SQL: {statement}")

    def seed_binding(
        self,
        *,
        binding_id: str = "bind-alpha",
        project_id: str = "proj-alpha",
        cm_type: str = "ansible",
        enabled: bool = True,
    ) -> Dict[str, Any]:
        """Plant a CM binding row (F2.7 trigger target)."""
        row = {
            "id": binding_id,
            "project_id": project_id,
            "cm_type": cm_type,
            "enabled": enabled,
        }
        self.bindings[binding_id] = row
        return row

    # -- helpers ------------------------------------------------------------
    def _columns_of(self, statement: str) -> tuple:
        return tuple(
            chunk.strip()
            for chunk in statement[len("SELECT ") : statement.index(" FROM ")].split(",")
        )

    def _tuple(self, row: Dict[str, Any], columns: tuple) -> tuple:
        return tuple(row.get(column) for column in columns)

    def _filtered(self, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        rows = [row for row in self.events.values() if self._row_in_caller_org(row, params)]
        for key in ("workspace_id", "project_id", "source"):
            wanted = params.get(key)
            if wanted:
                rows = [row for row in rows if str(row.get(key) or "") == str(wanted)]

        statuses = [value for name, value in params.items() if name.startswith("status_")]
        if statuses:
            rows = [row for row in rows if str(row.get("status")) in set(statuses)]

        severities = [value for name, value in params.items() if name.startswith("severity_")]
        if severities:
            rows = [row for row in rows if str(row.get("severity")) in set(severities)]

        pattern = params.get("address_pattern")
        if pattern:
            needle = str(pattern)
            if needle.startswith("%"):
                needle = needle[1:]
            if needle.endswith("%"):
                needle = needle[:-1]
            needle = (
                needle.replace("\\%", "%").replace("\\_", "_").replace("\\\\", "\\")
            )
            rows = [
                row
                for row in rows
                if needle.lower() in str(row.get("resource_address") or "").lower()
            ]

        since = _as_utc(params.get("since"))
        if since is not None:
            rows = [row for row in rows if _as_utc(row.get("detected_at")) and _as_utc(row["detected_at"]) >= since]
        until = _as_utc(params.get("until"))
        if until is not None:
            rows = [row for row in rows if _as_utc(row.get("detected_at")) and _as_utc(row["detected_at"]) <= until]
        return rows

    def _paged(self, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Newest detection first, sliced by the bound limit/offset."""
        rows = sorted(
            self._filtered(params),
            key=lambda row: (_as_utc(row.get("detected_at")) or BASE_TIME, str(row.get("id"))),
            reverse=True,
        )
        offset = int(params.get("offset") or 0)
        limit = int(params.get("limit") or 50)
        return rows[offset : offset + limit]

    def _update(self, statement: str, params: Dict[str, Any]) -> List[Any]:
        """Honour each transition's status guard, then apply it.

        Discriminating on the SET clause (not on literals appearing anywhere in
        the statement) is what keeps the snooze guard - which mentions
        ``'acknowledged'`` as an ALLOWED source - from being mistaken for an ack.
        """
        row = self.events.get(str(params.get("event_id")))
        if row is None:
            return []
        if not self._row_in_caller_org(row, params):
            # The UPDATE's own COALESCE guard matched zero rows: a caller may
            # not triage another org's event even by racing past _load_event.
            return []
        status = str(row.get("status") or "")

        if "SET status = 'acknowledged'" in statement:
            if status not in ("open", "snoozed"):
                return []
            row["status"] = "acknowledged"
            row["acknowledged_by"] = params.get("who")
            row["acknowledged_at"] = params.get("now")
        elif "SET status = 'snoozed'" in statement:
            if status not in ("open", "acknowledged", "snoozed"):
                return []
            row["status"] = "snoozed"
            row["snoozed_until"] = params.get("until")
        elif "SET status = 'resolved'" in statement:
            if status in ("resolved", "accepted"):
                return []
            row["status"] = "resolved"
            row["resolved_by"] = params.get("who")
            row["resolved_at"] = params.get("now")
            row["resolution_note"] = params.get("note")
        elif "SET status = 'accepted'" in statement:
            if status not in ("open", "acknowledged", "snoozed"):
                return []
            row["status"] = "accepted"
            row["resolved_by"] = params.get("who")
            row["resolved_at"] = params.get("now")
            row["resolution_note"] = params.get("note")
        elif "SET status = 'waived'" in statement:
            # Kanban 4.2 (migration 058): same guard as the SQL's own status IN
            # list; a waiver may be RE-set from 'waived' (extend/replace).
            if status not in ("open", "acknowledged", "snoozed", "waived"):
                return []
            row["status"] = "waived"
            row["resolved_by"] = params.get("who")
            row["resolved_at"] = params.get("now")
            row["resolution_note"] = params.get("note")
            row["waiver_expires_at"] = params.get("expiry")
        elif "SET status = 'dismissed'" in statement:
            if status not in ("open", "acknowledged", "snoozed", "waived"):
                return []
            row["status"] = "dismissed"
            row["resolved_by"] = params.get("who")
            row["resolved_at"] = params.get("now")
            row["resolution_note"] = params.get("note")
            row["waiver_expires_at"] = None
        else:  # pragma: no cover - an unknown transition must fail loudly
            raise AssertionError(f"unrecognized UPDATE: {statement}")

        row["updated_at"] = params.get("now")
        return []

    # -- tenancy emulation (T1 mission D-1) -----------------------------------
    def _row_org(self, row: Dict[str, Any]) -> Optional[str]:
        """COALESCE emulation: stamped org_id first, then the project anchor."""
        stamped = row.get("org_id")
        if stamped:
            return str(stamped)
        pid = row.get("project_id")
        return self.projects.get(str(pid)) if pid else None

    def _row_in_caller_org(self, row: Dict[str, Any], params: Dict[str, Any]) -> bool:
        """SQL equality semantics: NULL on EITHER side makes the predicate false."""
        caller_org = params.get("caller_org")
        if not caller_org:
            return False
        return self._row_org(row) == str(caller_org)

    # -- inspection ---------------------------------------------------------
    def statements(self) -> List[str]:
        return [call["sql"] for call in self.calls]

    def seed_event(
        self,
        *,
        event_id: str = "evt-1",
        workspace_id: str = "ws-alpha",
        project_id: Optional[str] = "proj-alpha",
        source: str = "tofu",
        scan_id: Optional[str] = "scan-1",
        resource_address: Optional[str] = "aws_instance.web",
        action: Optional[str] = "update",
        attribute_diff: Any = DIFF_JSON,
        severity: str = "medium",
        status: str = "open",
        detected_at: Optional[datetime] = None,
        snoozed_until: Optional[datetime] = None,
        advisory_only: bool = False,
        waiver_expires_at: Optional[datetime] = None,
        component_id: Optional[str] = None,
        target_refs: Any = None,
    ) -> Dict[str, Any]:
        """Plant a row WITHOUT going through HTTP (JSON stays TEXT)."""
        row = {
            "id": event_id,
            "workspace_id": workspace_id,
            "project_id": project_id,
            "source": source,
            "scan_id": scan_id,
            "resource_address": resource_address,
            "action": action,
            "attribute_diff": attribute_diff,
            "severity": severity,
            "status": status,
            "detected_at": detected_at or BASE_TIME,
            "created_at": BASE_TIME,
            "updated_at": BASE_TIME,
            "acknowledged_by": None,
            "acknowledged_at": None,
            "snoozed_until": snoozed_until,
            "resolved_by": None,
            "resolved_at": None,
            "resolution_note": None,
            # Migration 038. Seeded FALSE because every Layer-A row is EVIDENCE.
            "advisory_only": advisory_only,
            # Migration 058. NULL = waiver without expiry (or not waived).
            "waiver_expires_at": waiver_expires_at,
            # Migration 059 (card P4.1). Stored as TEXT exactly like
            # attribute_diff - the harder driver opinion the router tolerates.
            "component_id": component_id,
            "target_refs": (
                json.dumps(target_refs) if isinstance(target_refs, (dict, list)) else target_refs
            ),
        }
        self.events[event_id] = row
        return row

    def seed_scan(
        self,
        *,
        scan_id: str = "scan-1",
        workspace_id: str = "ws-alpha",
        project_id: Optional[str] = "proj-alpha",
        layer: str = "a",
        tool: str = "tofu",
        status: str = "completed",
        classification: Optional[str] = None,
        exit_code: Optional[int] = 0,
        started_at: Optional[datetime] = None,
        finished_at: Optional[datetime] = None,
        org_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Plant a ``drift_scans`` ledger row WITHOUT going through HTTP."""
        row = {
            "id": scan_id,
            "workspace_id": workspace_id,
            "project_id": project_id,
            "layer": layer,
            "tool": tool,
            "status": status,
            "classification": classification,
            "exit_code": exit_code,
            "started_at": started_at or BASE_TIME,
            "finished_at": finished_at,
            # Not SELECTed by the router (tenancy anchor stays internal), but
            # honoured here so the COALESCE emulation sees stamped orgs too.
            "org_id": org_id,
        }
        self.scans[scan_id] = row
        return row

    def seed_proposal(
        self,
        *,
        proposal_id: str = "prop-1",
        project_id: Optional[str] = "proj-alpha",
        status: str = "drafted",
        updated_at: Optional[datetime] = None,
        org_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Plant a ``remediation_proposals`` row for the summary counters.

        The COALESCE tenancy emulation sees a stamped ``org_id`` first, then
        resolves through ``self.projects`` exactly like the SQL predicate would.
        ``updated_at`` defaults to BASE_TIME (far outside the 7-day window), so
        week-window tests must seed a recent stamp explicitly.
        """
        row = {
            "id": proposal_id,
            "project_id": project_id,
            "status": status,
            "updated_at": updated_at or BASE_TIME,
            "org_id": org_id,
        }
        self.proposals[proposal_id] = row
        return row


    def _filtered_scans(self, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        rows = [row for row in self.scans.values() if self._row_in_caller_org(row, params)]
        for key in ("workspace_id", "project_id"):
            wanted = params.get(key)
            if wanted:
                rows = [row for row in rows if str(row.get(key) or "") == str(wanted)]
        statuses = [value for name, value in params.items() if name.startswith("scan_status_")]
        if statuses:
            rows = [row for row in rows if str(row.get("status")) in set(statuses)]
        return rows

    def _paged_scans(self, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Newest probe first (ties by id ascending), sliced by bound limit/offset."""
        rows = sorted(self._filtered_scans(params), key=lambda row: str(row.get("id")))
        rows = sorted(
            rows,
            key=lambda row: _as_utc(row.get("started_at")) or BASE_TIME,
            reverse=True,
        )
        offset = int(params.get("offset") or 0)
        limit = int(params.get("limit") or 50)
        return rows[offset : offset + limit]


    def _tally(self, rows: List[Dict[str, Any]], key: str) -> List[tuple]:
        """(value, count) pairs for one GROUP BY column, deterministic order."""
        counts: Dict[str, int] = {}
        for row in rows:
            label = str(row.get(key) or "")
            if label:
                counts[label] = counts.get(label, 0) + 1
        return [(label, total) for label, total in sorted(counts.items())]

    def _fleet_workspaces(self, params: Dict[str, Any]) -> List[tuple]:
        """Emulate the /workspaces UNION: evented sandboxes (count + newest
        detection) then scan-only targets (zero events, null timestamp); newest
        detection first, undated last, ties by workspace id ascending.
        """
        evented: Dict[str, List[Any]] = {}
        for row in self._filtered(params):
            workspace = str(row.get("workspace_id") or "")
            if not workspace:
                continue
            bucket = evented.setdefault(workspace, [0, None])
            bucket[0] += 1
            detected = _as_utc(row.get("detected_at"))
            if detected is not None and (bucket[1] is None or detected > bucket[1]):
                bucket[1] = detected
        items: List[tuple] = [
            (workspace, count, last) for workspace, (count, last) in evented.items()
        ]
        seen = set(evented)
        for row in self._filtered_scans(params):
            workspace = str(row.get("workspace_id") or "")
            if workspace and workspace not in seen:
                items.append((workspace, 0, None))
        dated = [item for item in items if item[2] is not None]
        undated = [item for item in items if item[2] is None]
        dated.sort(key=lambda item: str(item[0]))
        dated.sort(key=lambda item: item[2], reverse=True)
        undated.sort(key=lambda item: str(item[0]))
        return dated + undated


# ---------------------------------------------------------------------------
# App + fixtures
# ---------------------------------------------------------------------------


def _build_app(
    adapter: Any,
    user: Optional[Dict[str, Any]] = None,
    *,
    org: Optional[str] = ORG_ALPHA,
) -> FastAPI:
    app = FastAPI()
    app.include_router(drift.router)
    app.dependency_overrides[verify_access_token] = lambda: dict(user or OPERATOR)
    app.dependency_overrides[drift.get_drift_adapter] = lambda: adapter

    @app.middleware("http")
    async def org_context(request, call_next):  # noqa: ANN001, ANN202
        """Stand-in for production's org_context_middleware (verified claims ->
        request.state.org_id). ``org=None`` emulates a tenant-less caller."""
        request.state.org_id = org
        return await call_next(request)

    return app


@pytest.fixture()
def adapter() -> FakeDriftAdapter:
    return FakeDriftAdapter()


@pytest.fixture()
def client(adapter: FakeDriftAdapter) -> TestClient:
    return TestClient(_build_app(adapter))


@pytest.fixture()
def enqueues(monkeypatch: pytest.MonkeyPatch) -> Dict[str, List[Any]]:
    """Record task publications instead of talking to a broker."""
    recorded: Dict[str, List[Any]] = {"workspace": [], "all": []}
    monkeypatch.setattr(
        celery_worker.drift_scan_workspace,
        "delay",
        lambda payload: recorded["workspace"].append(payload),
    )
    monkeypatch.setattr(
        celery_worker.drift_scan_all,
        "delay",
        lambda *args, **kwargs: recorded["all"].append(True),
    )
    return recorded


@pytest.fixture()
def cm_enqueues(monkeypatch: pytest.MonkeyPatch) -> Dict[str, List[Any]]:
    """Record CM drift task publications instead of talking to a broker."""
    recorded: Dict[str, List[Any]] = {"probe": [], "sweep": []}
    monkeypatch.setattr(
        celery_worker.cm_drift_probe_binding,
        "delay",
        lambda binding_id: recorded["probe"].append(binding_id),
    )
    monkeypatch.setattr(
        celery_worker.cm_drift_sweep_all,
        "delay",
        lambda *args, **kwargs: recorded["sweep"].append(True),
    )
    return recorded


# ---------------------------------------------------------------------------
# POST /api/drift/scans
# ---------------------------------------------------------------------------


def test_trigger_publishes_one_workspace_scan(enqueues: Dict[str, List[Any]]):
    client = TestClient(_build_app(None))

    response = client.post("/api/drift/scans", json={"workspace_id": "ws-alpha"})

    assert response.status_code == 202, response.text
    assert response.json() == {"enqueued": 1, "queue": "drift"}
    assert enqueues["workspace"] == [{"workspace_id": "ws-alpha", "project_id": ""}]
    assert enqueues["all"] == []


def test_trigger_forwards_the_optional_project_label(enqueues: Dict[str, List[Any]]):
    client = TestClient(_build_app(None))

    response = client.post(
        "/api/drift/scans", json={"workspace_id": "ws_alpha.1", "project_id": "proj-alpha"}
    )

    assert response.status_code == 202
    assert enqueues["workspace"] == [{"workspace_id": "ws_alpha.1", "project_id": "proj-alpha"}]


def test_trigger_with_all_true_sweeps_the_whole_fleet(enqueues: Dict[str, List[Any]]):
    client = TestClient(_build_app(None))

    response = client.post("/api/drift/scans", json={"all": True})

    assert response.status_code == 202
    assert response.json()["enqueued"] == 1
    assert enqueues["all"] == [True]
    assert enqueues["workspace"] == []


def test_trigger_accepting_both_names_both_subjects(enqueues: Dict[str, List[Any]]):
    client = TestClient(_build_app(None))

    response = client.post("/api/drift/scans", json={"workspace_id": "ws-alpha", "all": True})

    assert response.status_code == 202
    assert response.json()["enqueued"] == 2


def test_trigger_refuses_an_unsafe_workspace_name_before_touching_the_broker(
    enqueues: Dict[str, List[Any]],
):
    """Traversal defence at the EDGE: the scheduler would refuse it slower."""
    client = TestClient(_build_app(None))

    for hostile in ("../../etc/passwd", "../ws", "/abs/ws", ".", "ws;rm -rf /", "ws alpha"):
        response = client.post("/api/drift/scans", json={"workspace_id": hostile})
        assert response.status_code == 422, hostile
        assert response.json()["detail"]["code"] == "UNSAFE_WORKSPACE_ID"

    assert enqueues == {"workspace": [], "all": []}


def test_trigger_without_a_subject_is_a_validation_error(enqueues: Dict[str, List[Any]]):
    client = TestClient(_build_app(None))

    response = client.post("/api/drift/scans", json={})

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "SCAN_TARGET_REQUIRED"
    assert enqueues == {"workspace": [], "all": []}


def test_trigger_reports_a_dead_broker_as_503(monkeypatch: pytest.MonkeyPatch):
    def explode(payload: Any) -> None:
        raise ConnectionError("broker unreachable")

    monkeypatch.setattr(celery_worker.drift_scan_workspace, "delay", explode)
    client = TestClient(_build_app(None))

    response = client.post("/api/drift/scans", json={"workspace_id": "ws-alpha"})

    assert response.status_code == 503
    detail = response.json()["detail"]
    assert detail["code"] == "DRIFT_ENQUEUE_FAILED"
    assert detail["queue"] == "drift"


def test_trigger_needs_no_database_at_all(enqueues: Dict[str, List[Any]]):
    """Publishing to a queue is not a store operation; a DB-less control plane
    must still be able to ask for a scan."""
    client = TestClient(_build_app(None))

    assert client.post("/api/drift/scans", json={"workspace_id": "ws-alpha"}).status_code == 202


# ---------------------------------------------------------------------------
# POST /api/drift/scans/cm  (F2.7, Layer B)
# ---------------------------------------------------------------------------


def test_cm_trigger_probes_one_named_binding(adapter: FakeDriftAdapter, cm_enqueues):
    adapter.seed_binding(binding_id="bind-alpha")

    response = TestClient(_build_app(adapter)).post(
        "/api/drift/scans/cm", json={"binding_id": "bind-alpha"}
    )

    assert response.status_code == 202, response.text
    assert response.json() == {"enqueued": 1, "queue": "cm"}
    assert cm_enqueues["probe"] == ["bind-alpha"]
    assert cm_enqueues["sweep"] == []


def test_cm_trigger_probes_every_enabled_binding_of_a_project(
    adapter: FakeDriftAdapter, cm_enqueues
):
    adapter.seed_binding(binding_id="bind-one", project_id="proj-alpha")
    adapter.seed_binding(binding_id="bind-two", project_id="proj-alpha")
    adapter.seed_binding(binding_id="bind-off", project_id="proj-beta")

    response = TestClient(_build_app(adapter)).post("/api/drift/scans/cm", json={"project_id": "proj-alpha"})

    assert response.status_code == 202, response.text
    assert response.json()["enqueued"] == 2
    assert sorted(cm_enqueues["probe"]) == ["bind-one", "bind-two"]


def test_cm_trigger_with_all_true_sweeps_the_fleet(adapter: FakeDriftAdapter, cm_enqueues):
    response = TestClient(_build_app(adapter)).post("/api/drift/scans/cm", json={"all": True})

    assert response.status_code == 202, response.text
    assert response.json() == {"enqueued": 1, "queue": "cm"}
    assert cm_enqueues["sweep"] == [True]


def test_cm_trigger_refuses_an_unknown_binding(adapter: FakeDriftAdapter, cm_enqueues):
    response = TestClient(_build_app(adapter)).post("/api/drift/scans/cm", json={"binding_id": "ghost"})

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "CM_BINDING_NOT_FOUND"
    assert cm_enqueues["probe"] == []


def test_cm_trigger_refuses_a_disabled_binding(adapter: FakeDriftAdapter, cm_enqueues):
    """Probing what an operator switched off resurrects the work they stopped."""
    adapter.seed_binding(binding_id="bind-off", enabled=False)

    response = TestClient(_build_app(adapter)).post("/api/drift/scans/cm", json={"binding_id": "bind-off"})

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "CM_BINDING_DISABLED"
    assert cm_enqueues["probe"] == []


def test_cm_trigger_refuses_a_project_with_no_enabled_bindings(
    adapter: FakeDriftAdapter, cm_enqueues
):
    response = TestClient(_build_app(adapter)).post("/api/drift/scans/cm", json={"project_id": "proj-none"})

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "CM_NO_ENABLED_BINDINGS"


def test_cm_trigger_refuses_an_unsafe_binding_id(adapter: FakeDriftAdapter, cm_enqueues):
    response = TestClient(_build_app(adapter)).post(
        "/api/drift/scans/cm", json={"binding_id": "../../etc"}
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "UNSAFE_BINDING_ID"


def test_cm_trigger_without_a_subject_is_a_validation_error(adapter: FakeDriftAdapter, cm_enqueues):
    response = TestClient(_build_app(adapter)).post("/api/drift/scans/cm", json={})

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "SCAN_TARGET_REQUIRED"


def test_cm_trigger_NEEDS_a_databaseUnlikeItsLayer_ATwin(cm_enqueues):
    """Bindings live in the store: 202 for a target nobody can verify is a lie."""
    response = TestClient(_build_app(None)).post("/api/drift/scans/cm", json={"all": True})

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "DATABASE_UNAVAILABLE"
    assert cm_enqueues["sweep"] == []


def test_cm_trigger_reports_a_dead_broker_as_503(adapter: FakeDriftAdapter, monkeypatch):
    def explode(binding_id: str) -> None:
        raise ConnectionError("broker unreachable")

    adapter.seed_binding(binding_id="bind-alpha")
    monkeypatch.setattr(celery_worker.cm_drift_probe_binding, "delay", explode)

    response = TestClient(_build_app(adapter)).post(
        "/api/drift/scans/cm", json={"binding_id": "bind-alpha"}
    )

    assert response.status_code == 503
    detail = response.json()["detail"]
    assert detail["code"] == "CM_DRIFT_ENQUEUE_FAILED"
    assert detail["queue"] == "cm"


# ---------------------------------------------------------------------------
# GET /api/drift/events
# ---------------------------------------------------------------------------


def test_list_is_honest_about_an_empty_inbox(adapter: FakeDriftAdapter, client: TestClient):
    response = client.get("/api/drift/events")

    assert response.status_code == 200
    assert response.json() == {"items": [], "total": 0}


def test_list_returns_items_newest_detection_first(adapter: FakeDriftAdapter, client: TestClient):
    adapter.seed_event(event_id="old", detected_at=BASE_TIME)
    adapter.seed_event(
        event_id="new", detected_at=BASE_TIME + timedelta(days=2), resource_address="aws_eip.web"
    )

    body = client.get("/api/drift/events").json()

    assert body["total"] == 2
    assert [item["id"] for item in body["items"]] == ["new", "old"]
    assert body["items"][0]["resource_address"] == "aws_eip.web"


def test_item_shape_is_the_contract_the_ui_consumes(adapter: FakeDriftAdapter, client: TestClient):
    adapter.seed_event()

    item = client.get("/api/drift/events").json()["items"][0]

    assert set(item) == {
        "id",
        "workspace_id",
        "project_id",
        "source",
        "scan_id",
        "resource_address",
        "action",
        "attribute_diff",
        "severity",
        "status",
        "effective_status",
        "detected_at",
        "created_at",
        "updated_at",
        "acknowledged_by",
        "acknowledged_at",
        "snoozed_until",
        "resolved_by",
        "resolved_at",
        "resolution_note",
        "advisory_only",
        "waiver_expires_at",
        # Card P4.2: the three additive list-only keys. ALWAYS present; on a
        # legacy row (no migration-059 correlation) they are null - the
        # characterisation of the additive contract.
        "component_id",
        "target_refs",
        "causal_annotation",
    }
    # Legacy zero-diff: a pre-P4.1 row keeps every pre-existing value AND
    # carries the new keys as honest NULLs rather than invented data.
    assert item["component_id"] is None
    assert item["target_refs"] is None
    assert item["causal_annotation"] is None
    # F2.7: EVIDENCE versus SIMULATION. A tofu plan is a measurement.
    assert item["advisory_only"] is False
    assert item["attribute_diff"] == [
        {"attribute": "instance_type", "before": "t3.small", "after": "t3.medium"}
    ]
    assert item["effective_status"] == "open"
    assert item["detected_at"].startswith("2026-03-01T12:00:00")


@pytest.mark.parametrize(
    ("params", "expected_ids"),
    [
        ({"workspace_id": "ws-alpha"}, ["a"]),
        ({"workspace_id": "ws-other"}, ["b"]),
        ({"project_id": "proj-beta"}, ["b"]),
        ({"source": "aws_config"}, ["b"]),
        ({"severity": "high"}, ["b"]),
        ({"status": "resolved"}, ["b"]),
        ({"status": "open,resolved"}, ["a", "b"]),
        ({"resource_address": "eip"}, ["b"]),
        ({"resource_address": "WEB"}, ["a", "b"]),
        ({"since": "2026-03-02T00:00:00+00:00"}, ["b"]),
        ({"until": "2026-03-01T23:59:59+00:00"}, ["a"]),
    ],
)
def test_each_documented_filter_narrows_the_inbox(
    adapter: FakeDriftAdapter, client: TestClient, params: Dict[str, str], expected_ids: List[str]
):
    adapter.seed_event(
        event_id="a", detected_at=BASE_TIME, resource_address="aws_instance.web"
    )
    adapter.seed_event(
        event_id="b",
        detected_at=BASE_TIME + timedelta(days=1),
        workspace_id="ws-other",
        project_id="proj-beta",
        source="aws_config",
        resource_address="aws_eip.web",
        severity="high",
        status="resolved",
    )

    body = client.get("/api/drift/events", params=params).json()

    assert sorted(item["id"] for item in body["items"]) == sorted(expected_ids)
    assert body["total"] == len(expected_ids), "total counts FILTERS, not the page"


def test_status_filter_accepts_a_repeatable_parameter(
    adapter: FakeDriftAdapter, client: TestClient
):
    adapter.seed_event(event_id="open-one")
    adapter.seed_event(event_id="gone-two", status="resolved")

    body = client.get("/api/drift/events", params=[("status", "open"), ("status", "resolved")]).json()

    assert sorted(item["id"] for item in body["items"]) == ["gone-two", "open-one"]


def test_pagination_slices_and_clamps(adapter: FakeDriftAdapter, client: TestClient):
    for index in range(5):
        adapter.seed_event(
            event_id=f"evt-{index}", detected_at=BASE_TIME + timedelta(minutes=index)
        )

    first = client.get("/api/drift/events", params={"limit": 2}).json()
    second = client.get("/api/drift/events", params={"limit": 2, "offset": 2}).json()
    clamped = client.get("/api/drift/events", params={"limit": 5000}).json()
    floored = client.get("/api/drift/events", params={"limit": 0}).json()

    assert len(first["items"]) == 2 and first["total"] == 5
    assert len(second["items"]) == 2
    assert {item["id"] for item in first["items"]}.isdisjoint(
        {item["id"] for item in second["items"]}
    )
    assert len(clamped["items"]) == 5, "an oversized page is CLAMPED, not rejected"
    assert len(floored["items"]) == 1, "zero clamps up to the smallest legal page"


def test_list_events_honors_limit_and_offset_params(
    adapter: FakeDriftAdapter, client: TestClient
):
    """Regression for the KeyError 'limit' 500 on GET /api/drift/events.

    Fixed centrally by commit 7bc22e8 (pyformat ``%(name)s`` -> named-bind
    rewrite in ``db/adapters/postgres_adapter.py`` ``execute_query``): the
    router's ``LIMIT %(limit)s OFFSET %(offset)s`` clause used to reach
    ``sqlalchemy.text()`` unrepaired and blew up. This pins the router-side
    contract - limit and offset must arrive intact as BOUND PARAMETERS on the
    SELECT hitting ``drift_events``, and slice newest-first from the offset.
    """
    for index in range(3):
        adapter.seed_event(
            event_id=f"evt-{index}", detected_at=BASE_TIME + timedelta(minutes=index)
        )

    response = client.get("/api/drift/events", params={"limit": 2, "offset": 1})

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 3
    assert len(body["items"]) == 2
    # Newest-first ordering (evt-2, evt-1, evt-0); offset=1 skips the newest row.
    assert [item["id"] for item in body["items"]] == ["evt-1", "evt-0"]

    select_calls = [
        call
        for call in adapter.calls
        if call["sql"].startswith("SELECT ")
        and "FROM drift_events" in call["sql"]
        and "LIMIT %(limit)s" in call["sql"]
    ]
    assert len(select_calls) == 1, "exactly one paged SELECT against drift_events"
    assert select_calls[0]["params"]["limit"] == 2
    assert select_calls[0]["params"]["offset"] == 1


def test_an_expired_snooze_reads_as_open_while_the_stored_row_sleeps(
    adapter: FakeDriftAdapter, client: TestClient
):
    """Expiry is arithmetic at READ time; nothing rewrites the ledger."""
    adapter.seed_event(
        event_id="stale",
        status="snoozed",
        snoozed_until=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    adapter.seed_event(
        event_id="fresh",
        status="snoozed",
        snoozed_until=datetime.now(timezone.utc) + timedelta(hours=4),
    )

    items = {item["id"]: item for item in client.get("/api/drift/events").json()["items"]}

    assert items["stale"]["effective_status"] == "open"
    assert items["stale"]["status"] == "snoozed", "stored status is untouched by a GET"
    assert items["fresh"]["effective_status"] == "snoozed"


def test_a_snooze_with_no_expiry_stays_snoozed(adapter: FakeDriftAdapter, client: TestClient):
    """Resurrecting on a guess would unmute something an operator muted."""
    adapter.seed_event(event_id="forever", status="snoozed", snoozed_until=None)

    item = client.get("/api/drift/events/forever").json()

    assert item["effective_status"] == "snoozed"


@pytest.mark.parametrize(
    ("params", "code"),
    [
        ({"status": "exploded"}, "INVALID_STATUS"),
        ({"severity": "apocalyptic"}, "INVALID_SEVERITY"),
        ({"since": "last tuesday"}, "INVALID_TIMESTAMP"),
        ({"until": "not-a-date"}, "INVALID_TIMESTAMP"),
    ],
)
def test_unknown_enum_and_bad_dates_are_validated_not_swallowed(
    adapter: FakeDriftAdapter, client: TestClient, params: Dict[str, str], code: str
):
    """An empty list would read as 'nothing drifted'; a 422 says 'ask again'."""
    response = client.get("/api/drift/events", params=params)

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == code


def test_search_terms_are_bound_never_interpolated(adapter: FakeDriftAdapter, client: TestClient):
    """The injection guard: user text must never appear inside the SQL string."""
    hostile = "'; DROP TABLE drift_events; --"

    client.get("/api/drift/events", params={"resource_address": hostile})

    for call in adapter.calls:
        assert hostile not in call["sql"]
        assert "--" not in call["sql"]
    assert "%" in str([call["params"] for call in adapter.calls][-1]["address_pattern"])


def test_wildcards_in_a_search_term_are_escaped(adapter: FakeDriftAdapter, client: TestClient):
    """Searching for a literal ``%`` must not suddenly match every row."""
    adapter.seed_event(event_id="percent", resource_address="disk_usage%off")
    adapter.seed_event(event_id="plain", resource_address="aws_instance.web")

    body = client.get("/api/drift/events", params={"resource_address": "%"}).json()

    assert [item["id"] for item in body["items"]] == ["percent"]


def test_a_missing_table_surfaces_as_a_structured_500():
    client = TestClient(_build_app(FakeDriftAdapter(missing_table=True)))

    response = client.get("/api/drift/events")

    assert response.status_code == 500
    assert response.json()["detail"]["code"] == "DRIFT_QUERY_FAILED"


# ---------------------------------------------------------------------------
# GET /api/drift/events/{event_id} and /diff
# ---------------------------------------------------------------------------


def test_detail_returns_the_whole_row(adapter: FakeDriftAdapter, client: TestClient):
    adapter.seed_event(event_id="evt-detail")

    body = client.get("/api/drift/events/evt-detail").json()

    assert body["id"] == "evt-detail"
    assert body["scan_id"] == "scan-1"
    assert body["action"] == "update"
    assert body["attribute_diff"][0]["attribute"] == "instance_type"


def test_detail_missing_row_is_a_structured_404(adapter: FakeDriftAdapter, client: TestClient):
    response = client.get("/api/drift/events/nope")

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "DRIFT_EVENT_NOT_FOUND"


def test_detail_tolerates_a_corrupt_json_cell(adapter: FakeDriftAdapter, client: TestClient):
    """One bad cell degrades to 'undetailed'; it must not 500 the page."""
    adapter.seed_event(event_id="evt-corrupt", attribute_diff="{not json")

    body = client.get("/api/drift/events/evt-corrupt").json()

    assert body["attribute_diff"] is None


def test_diff_route_marks_a_parsed_event(adapter: FakeDriftAdapter, client: TestClient):
    adapter.seed_event(event_id="evt-parsed")

    body = client.get("/api/drift/events/evt-parsed/diff").json()

    assert body == {
        "event_id": "evt-parsed",
        "resource_address": "aws_instance.web",
        "action": "update",
        "severity": "medium",
        "attribute_diff": [
            {"attribute": "instance_type", "before": "t3.small", "after": "t3.medium"}
        ],
        "parsed": True,
    }


def test_diff_route_flags_an_aggregate_event_as_unparsed(adapter: FakeDriftAdapter, client: TestClient):
    """``parsed=False`` tells a client to re-scan, not to conclude 'no changes'."""
    adapter.seed_event(
        event_id="evt-aggregate",
        resource_address=None,
        action=None,
        attribute_diff=None,
        severity="medium",
    )

    body = client.get("/api/drift/events/evt-aggregate/diff").json()

    assert body["parsed"] is False
    assert body["attribute_diff"] is None
    assert body["resource_address"] is None


def test_diff_route_404s_on_an_unknown_id(adapter: FakeDriftAdapter, client: TestClient):
    assert client.get("/api/drift/events/nope/diff").status_code == 404


# ---------------------------------------------------------------------------
# POST /api/drift/events/{event_id}/{ack,snooze,resolve}
# ---------------------------------------------------------------------------


def test_ack_stamps_who_looked(adapter: FakeDriftAdapter, client: TestClient):
    adapter.seed_event(event_id="evt-ack")

    response = client.post("/api/drift/events/evt-ack/ack")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "acknowledged"
    assert body["effective_status"] == "acknowledged"
    assert body["acknowledged_by"] == OPERATOR["uid"]
    assert body["acknowledged_at"]
    assert adapter.events["evt-ack"]["acknowledged_by"] == OPERATOR["uid"]


def test_ack_from_a_live_snooze_overrides_the_mute(adapter: FakeDriftAdapter, client: TestClient):
    """Looking at something beats deciding to look at it later."""
    adapter.seed_event(
        event_id="evt-muted",
        status="snoozed",
        snoozed_until=datetime.now(timezone.utc) + timedelta(hours=2),
    )

    body = client.post("/api/drift/events/evt-muted/ack").json()

    assert body["status"] == "acknowledged"


def test_ack_missing_event_is_404(adapter: FakeDriftAdapter, client: TestClient):
    response = client.post("/api/drift/events/nope/ack")

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "DRIFT_EVENT_NOT_FOUND"


def test_ack_refuses_to_reopen_a_resolved_event(adapter: FakeDriftAdapter, client: TestClient):
    adapter.seed_event(event_id="evt-done", status="resolved")

    response = client.post("/api/drift/events/evt-done/ack")

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "DRIFT_EVENT_ALREADY_RESOLVED"
    assert detail["current_status"] == "resolved"


def test_snooze_sets_an_expiry_from_the_request(adapter: FakeDriftAdapter, client: TestClient):
    adapter.seed_event(event_id="evt-snooze")

    before = datetime.now(timezone.utc)
    response = client.post("/api/drift/events/evt-snooze/snooze", json={"hours": 4})
    after = datetime.now(timezone.utc)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "snoozed"
    assert body["effective_status"] == "snoozed"
    until = _as_utc(body["snoozed_until"])
    assert before + timedelta(hours=4) <= until <= after + timedelta(hours=4)


def test_snooze_is_allowed_from_acknowledged(adapter: FakeDriftAdapter, client: TestClient):
    adapter.seed_event(event_id="evt-seen", status="acknowledged")

    assert client.post("/api/drift/events/evt-seen/snooze", json={"hours": 1}).status_code == 200


@pytest.mark.parametrize("hours", [0, 0.1, -4, 721, 10_000])
def test_snooze_bounds_are_enforced_not_clamped(
    adapter: FakeDriftAdapter, client: TestClient, hours: float
):
    adapter.seed_event(event_id="evt-bound")

    response = client.post("/api/drift/events/evt-bound/snooze", json={"hours": hours})

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "INVALID_SNOOZE_HOURS"


def test_snooze_demands_a_number(adapter: FakeDriftAdapter, client: TestClient):
    """Rejected at the model boundary (FastAPI shapes that as a list) or by the
    route's own bounds check - either way it is a 422 and nothing is mutated."""
    adapter.seed_event(event_id="evt-nan")

    response = client.post("/api/drift/events/evt-nan/snooze", json={"hours": "soon"})

    assert response.status_code == 422
    assert adapter.events["evt-nan"]["status"] == "open"


def test_snooze_refuses_a_resolved_event(adapter: FakeDriftAdapter, client: TestClient):
    adapter.seed_event(event_id="evt-settled", status="resolved")

    assert client.post("/api/drift/events/evt-settled/snooze", json={"hours": 2}).status_code == 409


def test_resolve_closes_from_any_open_state_and_keeps_the_reason(
    adapter: FakeDriftAdapter, client: TestClient
):
    adapter.seed_event(event_id="evt-fix", status="acknowledged")

    response = client.post("/api/drift/events/evt-fix/resolve", json={"note": "recreated by hand"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "resolved"
    assert body["resolution_note"] == "recreated by hand"
    assert body["resolved_by"] == OPERATOR["uid"]
    assert body["resolved_at"]


def test_resolve_without_a_note_is_legal(adapter: FakeDriftAdapter, client: TestClient):
    adapter.seed_event(event_id="evt-quiet")

    body = client.post("/api/drift/events/evt-quiet/resolve", json={}).json()

    assert body["status"] == "resolved"
    assert body["resolution_note"] is None


def test_resolve_rejects_an_epic_note(adapter: FakeDriftAdapter, client: TestClient):
    adapter.seed_event(event_id="evt-verbose")

    response = client.post("/api/drift/events/evt-verbose/resolve", json={"note": "x" * 2001})

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "NOTE_TOO_LONG"


def test_resolve_twice_is_a_conflict_not_a_silent_rewrite(
    adapter: FakeDriftAdapter, client: TestClient
):
    """The first resolution is a human judgement; it is not editable by clicking."""
    adapter.seed_event(event_id="evt-twice")
    assert client.post("/api/drift/events/evt-twice/resolve", json={"note": "first"}).status_code == 200

    response = client.post("/api/drift/events/evt-twice/resolve", json={"note": "second"})

    assert response.status_code == 409
    assert adapter.events["evt-twice"]["resolution_note"] == "first"


# ---------------------------------------------------------------------------
# POST /api/drift/events/{event_id}/accept - intentional drift (terminal)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("origin", ["open", "acknowledged", "snoozed"])
def test_accept_closes_from_any_live_state_and_keeps_the_reason(
    adapter: FakeDriftAdapter, client: TestClient, origin: str
):
    adapter.seed_event(event_id="evt-accept", status=origin)

    response = client.post(
        "/api/drift/events/evt-accept/accept", json={"note": "intentional tag change"}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "accepted"
    assert body["effective_status"] == "accepted"
    assert body["resolution_note"] == "intentional tag change"
    assert body["resolved_by"] == OPERATOR["uid"]
    assert body["resolved_at"]


def test_accept_without_a_note_is_legal(adapter: FakeDriftAdapter, client: TestClient):
    adapter.seed_event(event_id="evt-quiet-accept")

    body = client.post("/api/drift/events/evt-quiet-accept/accept", json={}).json()

    assert body["status"] == "accepted"
    assert body["resolution_note"] is None


def test_accept_rejects_an_epic_note(adapter: FakeDriftAdapter, client: TestClient):
    adapter.seed_event(event_id="evt-verbose-accept")

    response = client.post(
        "/api/drift/events/evt-verbose-accept/accept", json={"note": "x" * 2001}
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "NOTE_TOO_LONG"
    assert adapter.events["evt-verbose-accept"]["status"] == "open"


def test_accept_twice_is_a_conflict_not_a_silent_rewrite(
    adapter: FakeDriftAdapter, client: TestClient
):
    """The first acceptance is a human judgement; it is not editable by clicking."""
    adapter.seed_event(event_id="evt-accept-twice")
    assert client.post(
        "/api/drift/events/evt-accept-twice/accept", json={"note": "first"}).status_code == 200

    response = client.post(
        "/api/drift/events/evt-accept-twice/accept", json={"note": "second"}
    )

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "DRIFT_EVENT_ALREADY_RESOLVED"
    assert detail["current_status"] == "accepted"
    assert adapter.events["evt-accept-twice"]["resolution_note"] == "first"


def test_resolve_after_accept_is_a_conflict(adapter: FakeDriftAdapter, client: TestClient):
    """Acceptance IS a closure: the resolve door refuses an accepted event too."""
    adapter.seed_event(event_id="evt-then-resolve")
    assert client.post("/api/drift/events/evt-then-resolve/accept", json={}).status_code == 200

    response = client.post("/api/drift/events/evt-then-resolve/resolve", json={"note": "late"})

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "DRIFT_EVENT_ALREADY_RESOLVED"
    assert detail["current_status"] == "accepted"
    assert adapter.events["evt-then-resolve"]["status"] == "accepted"
    assert adapter.events["evt-then-resolve"]["resolution_note"] is None


def test_accept_refuses_a_resolved_event(adapter: FakeDriftAdapter, client: TestClient):
    adapter.seed_event(event_id="evt-done-accept", status="resolved")

    response = client.post("/api/drift/events/evt-done-accept/accept", json={})

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "DRIFT_EVENT_ALREADY_RESOLVED"
    assert detail["current_status"] == "resolved"


def test_ack_and_snooze_refuse_an_accepted_event(adapter: FakeDriftAdapter, client: TestClient):
    """The widened refusal closes the back doors too: no triage reopens acceptance."""
    adapter.seed_event(event_id="evt-no-reopen")
    assert client.post("/api/drift/events/evt-no-reopen/accept", json={}).status_code == 200

    assert client.post("/api/drift/events/evt-no-reopen/ack").status_code == 409
    assert (
        client.post("/api/drift/events/evt-no-reopen/snooze", json={"hours": 1}).status_code
        == 409
    )


def test_list_validates_and_filters_accepted(adapter: FakeDriftAdapter, client: TestClient):
    adapter.seed_event(event_id="evt-acc", status="accepted")
    adapter.seed_event(event_id="evt-open")

    response = client.get("/api/drift/events?status=accepted")

    assert response.status_code == 200, response.text
    ids = [row["id"] for row in response.json()["items"]]
    assert ids == ["evt-acc"]

    exploded = client.get("/api/drift/events?status=exploded")
    assert exploded.status_code == 422
    assert exploded.json()["detail"]["code"] == "INVALID_STATUS"


def test_mutations_404_on_an_unknown_id(adapter: FakeDriftAdapter, client: TestClient):
    assert client.post("/api/drift/events/nope/ack").status_code == 404
    assert client.post("/api/drift/events/nope/snooze", json={"hours": 1}).status_code == 404
    assert client.post("/api/drift/events/nope/resolve", json={}).status_code == 404
    assert client.post("/api/drift/events/nope/accept", json={}).status_code == 404


def test_a_dead_store_breaks_every_read_route():
    """Rule 1 of the house oath: no adapter => 503, on every route that reads."""
    client = TestClient(_build_app(None))

    assert client.get("/api/drift/events").status_code == 503
    assert client.get("/api/drift/events/x").status_code == 503
    assert client.get("/api/drift/events/x/diff").status_code == 503
    assert client.post("/api/drift/events/x/ack").status_code == 503
    assert client.post("/api/drift/events/x/snooze", json={"hours": 1}).status_code == 503
    assert client.post("/api/drift/events/x/resolve", json={}).status_code == 503
    assert client.post("/api/drift/events/x/accept", json={}).status_code == 503
    assert client.get("/api/drift/events/summary").status_code == 503
    assert client.get("/api/drift/workspaces").status_code == 503


def test_the_503_names_the_problem_structurally():
    client = TestClient(_build_app(None))

    detail = client.get("/api/drift/events").json()["detail"]

    assert detail["code"] == "DATABASE_UNAVAILABLE"
    assert detail["error"] == "DATABASE_UNAVAILABLE"


# ---------------------------------------------------------------------------
# GET /api/drift/events - unified inbox (card P4.2: grouping + annotation)
# ---------------------------------------------------------------------------

#: Canonical target_refs shape from migration 059: base-address -> host ids.
INFRA_TARGET_REFS = {"aws_instance.web": ["52.10.0.10", "web-2.example.com"]}


def _seed_correlated_pair(
    adapter: "FakeDriftAdapter",
    *,
    infra_detected_at: datetime,
    cfg_id: str = "evt-cfg",
    infra_id: str = "evt-infra",
    infra_address: Optional[str] = "aws_instance.web[0]",
) -> None:
    """One Layer B config event (correlated) + one Layer A tofu event."""
    adapter.seed_event(
        event_id=cfg_id,
        source="ansible",
        resource_address="/etc/nginx/nginx.conf",
        action="modify",
        severity="high",
        detected_at=BASE_TIME,
        component_id="webcfg",
        target_refs=INFRA_TARGET_REFS,
    )
    adapter.seed_event(
        event_id=infra_id,
        source="tofu",
        resource_address=infra_address,
        action="replace",
        severity="medium",
        detected_at=infra_detected_at,
    )


def test_legacy_page_envelope_is_byte_compat_with_additive_null_keys(
    adapter: FakeDriftAdapter, client: TestClient
):
    """A page with NO correlated items keeps {items, total} EXACTLY - and the
    three new per-event keys ride along as honest NULLs (characterization)."""
    adapter.seed_event()  # plain tofu row, no migration-059 correlation

    body = client.get("/api/drift/events").json()

    assert set(body) == {"items", "total"}
    item = body["items"][0]
    assert item["component_id"] is None
    assert item["target_refs"] is None
    assert item["causal_annotation"] is None
    # No candidate query is even issued without correlated items on the page.
    assert not any(
        statement.startswith("SELECT id, project_id, resource_address, detected_at FROM drift_events")
        for statement in adapter.statements()
    )


def test_correlated_page_returns_groups_envelope_with_annotation(
    adapter: FakeDriftAdapter, client: TestClient
):
    """The happy path: grouped lanes, ungrouped bucket, full annotation."""
    _seed_correlated_pair(adapter, infra_detected_at=BASE_TIME - timedelta(hours=1))
    adapter.seed_event(
        event_id="evt-lonely",
        source="tofu",
        resource_address="aws_s3_bucket.logs",
        detected_at=BASE_TIME - timedelta(hours=2),
    )

    body = client.get("/api/drift/events").json()

    assert set(body) == {"items", "total", "groups", "ungrouped_event_ids"}
    assert body["total"] == 3
    # Flat items keep their EXACT current order (detected_at DESC): newest
    # config event, its infra cause, then the oldest unmatched tofu event.
    assert [item["id"] for item in body["items"]] == ["evt-cfg", "evt-infra", "evt-lonely"]
    (group,) = body["groups"]
    assert group["component_id"] == "webcfg"
    assert group["project_id"] == "proj-alpha"
    assert group["event_count"] == 2
    assert [event["id"] for event in group["config_events"]] == ["evt-cfg"]
    assert [event["id"] for event in group["infra_events"]] == ["evt-infra"]
    # Only the unmatched tofu event lands in the ungrouped bucket.
    assert body["ungrouped_event_ids"] == ["evt-lonely"]

    cfg_item = next(item for item in body["items"] if item["id"] == "evt-cfg")
    assert cfg_item["component_id"] == "webcfg"
    assert cfg_item["target_refs"] == INFRA_TARGET_REFS
    assert cfg_item["causal_annotation"] == {
        "kind": "infra_caused_config_drift",
        "label": "Config drift caused by infra drift",
        "target_ref": "aws_instance.web",
        "infra_event_id": "evt-infra",
        "infra_resource_address": "aws_instance.web[0]",
        "infra_detected_at": (BASE_TIME - timedelta(hours=1)).isoformat(),
        "window_hours": 24,
    }
    # The key rides on EVERY list item - absent causality is null, not missing.
    infra_item = next(item for item in body["items"] if item["id"] == "evt-infra")
    assert infra_item["causal_annotation"] is None
    lonely_item = next(item for item in body["items"] if item["id"] == "evt-lonely")
    assert lonely_item["causal_annotation"] is None


def test_annotation_window_edge_misses_but_grouping_proceeds(
    adapter: FakeDriftAdapter, client: TestClient
):
    """24h+1min before E: outside the probe-clock window => no annotation.
    Grouping does NOT depend on the candidate query and proceeds regardless."""
    _seed_correlated_pair(
        adapter, infra_detected_at=BASE_TIME - timedelta(hours=24, minutes=1)
    )

    body = client.get("/api/drift/events").json()

    cfg_item = next(item for item in body["items"] if item["id"] == "evt-cfg")
    assert cfg_item["causal_annotation"] is None
    (group,) = body["groups"]
    # The infra event still JOINED the group's lane (address match is
    # time-window-free); only the annotation withheld itself.
    assert [event["id"] for event in group["infra_events"]] == ["evt-infra"]


def test_detail_endpoint_carries_keys_but_no_annotation(
    adapter: FakeDriftAdapter, client: TestClient
):
    """causal_annotation is a LIST-view enrichment; detail stays annotation-free."""
    _seed_correlated_pair(adapter, infra_detected_at=BASE_TIME - timedelta(hours=1))

    body = client.get("/api/drift/events/evt-cfg").json()

    assert body["component_id"] == "webcfg"
    assert body["target_refs"] == INFRA_TARGET_REFS
    assert "causal_annotation" not in body


def test_summary_unaffected_by_correlated_rows(adapter: FakeDriftAdapter, client: TestClient):
    _seed_correlated_pair(adapter, infra_detected_at=BASE_TIME - timedelta(hours=1))

    body = client.get("/api/drift/events/summary").json()

    assert body["total"] == 2
    assert "groups" not in body
    assert "ungrouped_event_ids" not in body


def test_grouped_envelope_survives_the_sqlalchemy_row_shape():
    """RowShapeAdapter re-wraps every positional tuple as a driver-shaped Row:
    the grouped envelope must read identically through that tolerance ladder."""
    adapter = RowShapeAdapter()
    _seed_correlated_pair(adapter, infra_detected_at=BASE_TIME - timedelta(hours=1))
    client = TestClient(_build_app(adapter))

    body = client.get("/api/drift/events").json()

    (group,) = body["groups"]
    assert group["event_count"] == 2
    cfg_item = next(item for item in body["items"] if item["id"] == "evt-cfg")
    assert cfg_item["target_refs"] == INFRA_TARGET_REFS
    assert cfg_item["causal_annotation"]["infra_event_id"] == "evt-infra"


def test_annotation_query_failure_degrades_to_null_without_sinking_the_inbox():
    """Enrichment failure => causal_annotation null + warning; the page still
    answers 200 with its groups ("bookkeeping never sinks the probe")."""

    class CandidateFailingAdapter(FakeDriftAdapter):
        async def execute_query(self, sql, params=None):
            if "causal_lo" in (params or {}):
                raise RuntimeError("candidate query exploded")
            return await super().execute_query(sql, params)

    adapter = CandidateFailingAdapter()
    _seed_correlated_pair(adapter, infra_detected_at=BASE_TIME - timedelta(hours=1))
    client = TestClient(_build_app(adapter))

    response = client.get("/api/drift/events")

    assert response.status_code == 200, response.text
    body = response.json()
    cfg_item = next(item for item in body["items"] if item["id"] == "evt-cfg")
    assert cfg_item["causal_annotation"] is None
    (group,) = body["groups"]
    assert group["event_count"] == 2


# ---------------------------------------------------------------------------
# GET /api/drift/events/summary  (kanban T3 fleet reads)
# ---------------------------------------------------------------------------


def test_summary_empty_fleet_answers_zero_filled_vocabularies(client: TestClient):
    """Filters narrow the ROW SET; the count KEYS never shift under the consumer."""
    response = client.get("/api/drift/events/summary")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {
        "total": 0,
        "severity_counts": {"critical": 0, "high": 0, "medium": 0, "low": 0},
        "status_counts": {
            "open": 0,
            "acknowledged": 0,
            "snoozed": 0,
            "resolved": 0,
            "accepted": 0,
            "waived": 0,
            "dismissed": 0,
        },
        "awaiting_approval_count": 0,
        "fixes_applied_this_week": 0,
    }
    # Stable key order for T11's heat strip: loudest rank first, lifecycle order.
    assert list(body["severity_counts"]) == ["critical", "high", "medium", "low"]
    assert list(body["status_counts"]) == [
        "open",
        "acknowledged",
        "snoozed",
        "resolved",
        "accepted",
        "waived",
        "dismissed",
    ]


def test_summary_counts_follow_the_filters(adapter: FakeDriftAdapter, client: TestClient):
    adapter.seed_event(
        event_id="evt-a",
        workspace_id="ws-alpha",
        project_id="proj-alpha",
        severity="critical",
        status="open",
        detected_at=BASE_TIME,
    )
    adapter.seed_event(
        event_id="evt-b",
        workspace_id="ws-other",
        project_id="proj-beta",
        severity="high",
        status="resolved",
        detected_at=BASE_TIME + timedelta(days=1),
    )
    adapter.seed_event(
        event_id="evt-c",
        workspace_id="ws-alpha",
        severity="medium",
        status="open",
        detected_at=BASE_TIME + timedelta(days=2),
    )
    adapter.seed_event(
        event_id="evt-d",
        workspace_id="ws-alpha",
        severity="medium",
        status="acknowledged",
        detected_at=BASE_TIME + timedelta(days=3),
    )

    unfiltered = client.get("/api/drift/events/summary").json()
    assert unfiltered["total"] == 4
    assert unfiltered["severity_counts"] == {"critical": 1, "high": 1, "medium": 2, "low": 0}
    assert unfiltered["status_counts"] == {
        "open": 2,
        "acknowledged": 1,
        "snoozed": 0,
        "resolved": 1,
        "accepted": 0,
        "waived": 0,
        "dismissed": 0,
    }

    critical_only = client.get("/api/drift/events/summary?severity=critical").json()
    assert critical_only["total"] == 1
    assert critical_only["severity_counts"] == {"critical": 1, "high": 0, "medium": 0, "low": 0}
    assert critical_only["status_counts"] == {
        "open": 1,
        "acknowledged": 0,
        "snoozed": 0,
        "resolved": 0,
        "accepted": 0,
        "waived": 0,
        "dismissed": 0,
    }

    open_resolved = client.get("/api/drift/events/summary?status=open,resolved").json()
    assert open_resolved["total"] == 3
    assert open_resolved["status_counts"] == {
        "open": 2,
        "acknowledged": 0,
        "snoozed": 0,
        "resolved": 1,
        "accepted": 0,
        "waived": 0,
        "dismissed": 0,
    }


def test_summary_counts_are_not_capped_by_the_default_page_size(
    adapter: FakeDriftAdapter, client: TestClient
):
    """Server-side COUNT over ALL filtered rows - a page-limited implementation
    would report <= DEFAULT_LIMIT (50) here."""
    for i in range(51):
        adapter.seed_event(
            event_id=f"evt-{i}",
            workspace_id=f"ws-{i}",
            severity=("critical", "high", "medium", "low")[i % 4],
            status="open",
            detected_at=BASE_TIME + timedelta(minutes=i),
        )

    body = client.get("/api/drift/events/summary").json()

    assert body["total"] == 51
    assert sum(body["severity_counts"].values()) == 51
    assert sum(body["status_counts"].values()) == 51


def test_summary_awaiting_approval_counts_drafted_and_gated_in_scope(
    adapter: FakeDriftAdapter, client: TestClient
):
    """The dashboard's 'Needs me' chip: drafted OR gated, scoped by org AND the
    optional project narrowing (proposals carry no workspace/severity axis)."""
    adapter.projects["proj-gamma"] = ORG_BETA
    adapter.seed_proposal(proposal_id="prop-d1", project_id="proj-alpha", status="drafted")
    adapter.seed_proposal(proposal_id="prop-g1", project_id="proj-alpha", status="gated")
    adapter.seed_proposal(proposal_id="prop-ap", project_id="proj-alpha", status="approved")
    adapter.seed_proposal(proposal_id="prop-re", project_id="proj-alpha", status="rejected")
    adapter.seed_proposal(proposal_id="prop-g2", project_id="proj-beta", status="gated")
    adapter.seed_proposal(proposal_id="prop-d3", project_id="proj-gamma", status="drafted")

    unfiltered = client.get("/api/drift/events/summary").json()
    assert unfiltered["awaiting_approval_count"] == 3  # d1, g1, g2

    alpha = client.get("/api/drift/events/summary?project_id=proj-alpha").json()
    assert alpha["awaiting_approval_count"] == 2

    beta = client.get("/api/drift/events/summary?project_id=proj-beta").json()
    assert beta["awaiting_approval_count"] == 1


def test_summary_fixes_applied_this_week_windows_on_updated_at(
    adapter: FakeDriftAdapter, client: TestClient
):
    now = datetime.now(timezone.utc)
    adapter.projects["proj-gamma"] = ORG_BETA
    adapter.seed_proposal(
        proposal_id="prop-fresh",
        project_id="proj-alpha",
        status="applied",
        updated_at=now - timedelta(hours=1),
    )
    adapter.seed_proposal(
        proposal_id="prop-stale",
        project_id="proj-alpha",
        status="applied",
        updated_at=now - timedelta(days=30),
    )
    adapter.seed_proposal(
        proposal_id="prop-draft",
        project_id="proj-alpha",
        status="drafted",
        updated_at=now - timedelta(hours=1),
    )
    adapter.seed_proposal(
        proposal_id="prop-theirs",
        project_id="proj-gamma",
        status="applied",
        updated_at=now - timedelta(hours=1),
    )

    body = client.get("/api/drift/events/summary").json()

    assert body["fixes_applied_this_week"] == 1


def test_summary_null_caller_org_reads_zero_everywhere(adapter: FakeDriftAdapter):
    """Fail-closed across BOTH tables: the NULL-org predicate compares false
    against every drift_events AND remediation_proposals row."""
    adapter.seed_event(event_id="evt-1")
    adapter.seed_proposal(proposal_id="prop-1")

    client = TestClient(_build_app(adapter, org=None))
    body = client.get("/api/drift/events/summary").json()

    assert body == {
        "total": 0,
        "severity_counts": {"critical": 0, "high": 0, "medium": 0, "low": 0},
        "status_counts": {
            "open": 0,
            "acknowledged": 0,
            "snoozed": 0,
            "resolved": 0,
            "accepted": 0,
            "waived": 0,
            "dismissed": 0,
        },
        "awaiting_approval_count": 0,
        "fixes_applied_this_week": 0,
    }


def test_summary_another_orgs_rows_are_invisible(adapter: FakeDriftAdapter, client: TestClient):
    adapter.projects["proj-gamma"] = ORG_BETA
    adapter.seed_event(event_id="evt-mine", project_id="proj-alpha")
    adapter.seed_event(event_id="evt-theirs", project_id="proj-gamma")
    adapter.seed_proposal(proposal_id="prop-mine", project_id="proj-alpha", status="drafted")
    adapter.seed_proposal(proposal_id="prop-theirs", project_id="proj-gamma", status="drafted")

    body = client.get("/api/drift/events/summary").json()

    assert body["total"] == 1
    assert body["awaiting_approval_count"] == 1


def test_summary_rejects_unknown_enum_and_bad_dates(client: TestClient):
    """Identical validation to ``list_events`` - fired inside ``_build_where``
    BEFORE any query touches the store."""
    bad_status = client.get("/api/drift/events/summary?status=exploded")
    assert bad_status.status_code == 422
    assert bad_status.json()["detail"]["code"] == "INVALID_STATUS"

    bad_severity = client.get("/api/drift/events/summary?severity=nope")
    assert bad_severity.status_code == 422
    assert bad_severity.json()["detail"]["code"] == "INVALID_SEVERITY"

    bad_since = client.get("/api/drift/events/summary?since=not-a-date")
    assert bad_since.status_code == 422
    assert bad_since.json()["detail"]["code"] == "INVALID_TIMESTAMP"


def test_summary_route_is_not_shadowed_by_the_event_id_path(
    adapter: FakeDriftAdapter, client: TestClient
):
    """THE registration-order guard: a static path registered AFTER the dynamic
    one would be captured as an unknown event id and answered as a 404."""
    adapter.seed_event(event_id="evt-1")

    summary = client.get("/api/drift/events/summary")
    assert summary.status_code == 200, summary.text
    assert "severity_counts" in summary.json()

    one = client.get("/api/drift/events/evt-1")
    assert one.status_code == 200
    assert one.json()["id"] == "evt-1"


def test_summary_without_adapter_is_an_honest_503():
    client = TestClient(_build_app(None))

    response = client.get("/api/drift/events/summary")

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "DATABASE_UNAVAILABLE"


def test_summary_missing_table_surfaces_as_a_structured_500():
    client = TestClient(_build_app(FakeDriftAdapter(missing_table=True)))

    response = client.get("/api/drift/events/summary")

    assert response.status_code == 500
    assert response.json()["detail"]["code"] == "DRIFT_SUMMARY_QUERY_FAILED"


def test_summary_row_shape_reports_real_counts():
    """``_grouped_counts``/``_scalar_count`` must tolerate live-driver ``_Row``
    shapes on the NEW statements (positional reading, no AS aliases trusted)."""
    adapter = RowShapeAdapter()
    adapter.seed_event(event_id="evt-crit", severity="critical", status="open")
    adapter.seed_event(event_id="evt-med", severity="medium", status="resolved")
    adapter.seed_proposal(proposal_id="prop-d", status="drafted")
    adapter.seed_proposal(
        proposal_id="prop-f", status="applied", updated_at=datetime.now(timezone.utc)
    )

    client = TestClient(_build_app(adapter))
    body = client.get("/api/drift/events/summary").json()

    assert body["total"] == 2
    assert body["severity_counts"]["critical"] == 1
    assert body["severity_counts"]["medium"] == 1
    assert body["awaiting_approval_count"] == 1
    assert body["fixes_applied_this_week"] == 1


# ---------------------------------------------------------------------------
# GET /api/drift/workspaces  (kanban T3 fleet reads)
# ---------------------------------------------------------------------------


def test_workspaces_empty_fleet_answers_the_envelope(client: TestClient):
    response = client.get("/api/drift/workspaces")

    assert response.status_code == 200, response.text
    assert response.json() == {"items": [], "total": 0}


def test_workspaces_lists_evented_sandboxes_newest_first(
    adapter: FakeDriftAdapter, client: TestClient
):
    adapter.seed_event(event_id="evt-a1", workspace_id="ws-alpha", detected_at=BASE_TIME)
    adapter.seed_event(
        event_id="evt-a2",
        workspace_id="ws-alpha",
        detected_at=BASE_TIME + timedelta(days=2),
    )
    adapter.seed_event(
        event_id="evt-o", workspace_id="ws-old", detected_at=BASE_TIME + timedelta(days=1)
    )
    adapter.seed_event(
        event_id="evt-z", workspace_id="ws-zzz", detected_at=BASE_TIME + timedelta(days=3)
    )

    body = client.get("/api/drift/workspaces").json()

    assert body["total"] == 3
    assert [item["workspace_id"] for item in body["items"]] == ["ws-zzz", "ws-alpha", "ws-old"]
    for item in body["items"]:
        assert set(item) == {"workspace_id", "event_count", "last_detected_at"}
    by_ws = {item["workspace_id"]: item for item in body["items"]}
    assert by_ws["ws-alpha"]["event_count"] == 2
    assert by_ws["ws-alpha"]["last_detected_at"].startswith("2026-03-03T12:00:00")
    assert by_ws["ws-old"]["event_count"] == 1


def test_workspaces_includes_never_evented_scan_targets(
    adapter: FakeDriftAdapter, client: TestClient
):
    """A sandbox that only ever appeared in the scan ledger is still a scan
    TARGET: zero events, NO invented ``last_detected_at`` (a scan is not a
    detection), ordered after every dated sandbox."""
    adapter.seed_scan(scan_id="scan-s1", workspace_id="ws-scanonly", project_id="proj-alpha")
    adapter.seed_event(event_id="evt-a", workspace_id="ws-alpha")
    adapter.seed_scan(scan_id="scan-a1", workspace_id="ws-alpha")

    body = client.get("/api/drift/workspaces").json()

    assert body["total"] == 2
    by_ws = {item["workspace_id"]: item for item in body["items"]}
    # Dedup: the event branch owns ws-alpha; the scan branch does NOT zero it.
    assert by_ws["ws-alpha"]["event_count"] == 1
    assert by_ws["ws-scanonly"]["event_count"] == 0
    assert by_ws["ws-scanonly"]["last_detected_at"] is None
    ids = [item["workspace_id"] for item in body["items"]]
    assert ids.index("ws-alpha") < ids.index("ws-scanonly")


def test_workspaces_project_filter_narrows_both_sources(
    adapter: FakeDriftAdapter, client: TestClient
):
    adapter.seed_event(event_id="evt-alpha", workspace_id="ws-a", project_id="proj-alpha")
    adapter.seed_event(event_id="evt-beta", workspace_id="ws-b", project_id="proj-beta")
    adapter.seed_scan(scan_id="scan-c", workspace_id="ws-c", project_id="proj-beta")
    adapter.seed_scan(scan_id="scan-d", workspace_id="ws-d", project_id="proj-alpha")

    unfiltered = client.get("/api/drift/workspaces").json()
    assert unfiltered["total"] == 4
    assert {item["workspace_id"] for item in unfiltered["items"]} == {
        "ws-a",
        "ws-b",
        "ws-c",
        "ws-d",
    }

    alpha = client.get("/api/drift/workspaces?project_id=proj-alpha").json()
    assert alpha["total"] == 2
    assert {item["workspace_id"] for item in alpha["items"]} == {"ws-a", "ws-d"}


def test_workspaces_null_caller_org_reads_zero_rows(adapter: FakeDriftAdapter):
    """Fail-closed on BOTH union branches: a tenant-less caller sees nothing."""
    adapter.seed_event(event_id="evt-1")
    adapter.seed_scan(scan_id="scan-1")

    client = TestClient(_build_app(adapter, org=None))

    assert client.get("/api/drift/workspaces").json() == {"items": [], "total": 0}


def test_workspaces_another_org_rows_are_invisible(adapter: FakeDriftAdapter, client: TestClient):
    adapter.projects["proj-gamma"] = ORG_BETA
    adapter.seed_event(event_id="evt-mine", workspace_id="ws-mine", project_id="proj-alpha")
    adapter.seed_event(event_id="evt-theirs", workspace_id="ws-theirs", project_id="proj-gamma")
    adapter.seed_scan(
        scan_id="scan-t", workspace_id="ws-scantheirs", project_id="proj-gamma"
    )

    body = client.get("/api/drift/workspaces").json()

    assert body["total"] == 1
    assert [item["workspace_id"] for item in body["items"]] == ["ws-mine"]


def test_workspaces_limit_clamps_and_total_survives_truncation(
    adapter: FakeDriftAdapter, client: TestClient
):
    """``total`` reflects the FILTERS, not the page (house doctrine); the limit
    clamps into MIN_LIMIT..MAX_LIMIT without a 422."""
    adapter.seed_event(event_id="evt-1", workspace_id="ws-1")
    adapter.seed_event(event_id="evt-2", workspace_id="ws-2")
    adapter.seed_event(event_id="evt-3", workspace_id="ws-3")

    one = client.get("/api/drift/workspaces?limit=1").json()
    assert len(one["items"]) == 1
    assert one["total"] == 3

    many = client.get("/api/drift/workspaces?limit=5000").json()
    assert len(many["items"]) == 3

    zero = client.get("/api/drift/workspaces?limit=0").json()
    assert len(zero["items"]) == 1


def test_workspaces_sql_carries_tenancy_predicates_with_bound_caller_org(
    adapter: FakeDriftAdapter, client: TestClient
):
    client.get("/api/drift/workspaces")

    joined = " ".join(adapter.statements())
    assert "COALESCE(drift_events.org_id," in joined
    assert "COALESCE(drift_scans.org_id," in joined
    assert "NOT EXISTS" in joined
    assert adapter.calls
    for call in adapter.calls:
        assert call["params"]["caller_org"] == ORG_ALPHA


def test_workspaces_without_adapter_is_an_honest_503():
    client = TestClient(_build_app(None))

    response = client.get("/api/drift/workspaces")

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "DATABASE_UNAVAILABLE"


def test_workspaces_missing_table_surfaces_as_a_structured_500():
    client = TestClient(_build_app(FakeDriftAdapter(missing_table=True)))

    response = client.get("/api/drift/workspaces")

    assert response.status_code == 500
    assert response.json()["detail"]["code"] == "WORKSPACES_QUERY_FAILED"


def test_workspaces_row_shape_reports_real_fields():
    """Live-driver ``_Row`` shapes survive the mapping: scan-only workspaces
    keep their meaningful NULL ``last_detected_at``."""
    adapter = RowShapeAdapter()
    adapter.seed_event(event_id="evt-a", workspace_id="ws-alpha")
    adapter.seed_scan(scan_id="scan-s", workspace_id="ws-scanonly")

    client = TestClient(_build_app(adapter))
    body = client.get("/api/drift/workspaces").json()

    by_ws = {item["workspace_id"]: item for item in body["items"]}
    assert isinstance(by_ws["ws-alpha"]["workspace_id"], str)
    assert by_ws["ws-alpha"]["event_count"] == 1
    assert by_ws["ws-alpha"]["last_detected_at"] is not None
    assert by_ws["ws-scanonly"]["event_count"] == 0
    assert by_ws["ws-scanonly"]["last_detected_at"] is None


# ---------------------------------------------------------------------------
# Wiring sanity
# ---------------------------------------------------------------------------


def test_app_factory_registers_the_drift_router():
    """Mounting is a two-line contract; a forgotten include is an invisible API.

    Checked STATICALLY because ``create_app()`` drags in the whole application
    (and, in some environments, a broken telemetry install) - the wiring itself
    is what needs guarding, not the lifespan.
    """
    source = (BACKEND_ROOT / "app_factory.py").read_text(encoding="utf-8")

    assert "from routers.drift import router as drift_router" in source
    assert "app.include_router(drift_router)" in source


def test_router_mounts_under_the_drift_prefix_with_the_expected_paths():
    paths = {route.path for route in drift.router.routes}

    assert paths == {
        "/api/drift/scans",
        "/api/drift/scans/cm",
        "/api/drift/events",
        "/api/drift/events/{event_id}",
        "/api/drift/events/{event_id}/diff",
        "/api/drift/events/{event_id}/ack",
        "/api/drift/events/{event_id}/snooze",
        "/api/drift/events/{event_id}/resolve",
        "/api/drift/events/{event_id}/accept",
        # Kanban T3 fleet reads.
        "/api/drift/events/summary",
        "/api/drift/workspaces",
        # F2.9 Layer-B shadow-infrastructure detection.
        "/api/drift/shadow-infra/scan",
        "/api/drift/shadow-infra/history",
    }
    assert drift.router.tags == ["drift"]


def test_every_column_the_router_selects_exists_in_the_migration():
    """A rename in either file must fail here rather than at 3am in production.

    The migration is located by NAME PATTERN, not by numeral: parallel workstreams
    renumber freely (this card moved twice while being written), and the pairing
    that matters is ``drift_events`` <-> ``routers/drift.py``.
    """
    versions = BACKEND_ROOT / "migrations" / "versions"
    candidates = sorted(versions.glob("*_drift_events.py"))
    assert len(candidates) == 1, f"expected exactly one *_drift_events.py, got {candidates}"
    migration = " ".join(candidates[0].read_text(encoding="utf-8").split())

    # Columns added LATER by ``ALTER TABLE drift_events ADD COLUMN`` (F2.7's
    # ``advisory_only``) live in their own revision, so the effective schema is
    # the CREATE plus every ALTER since - stitched across Python string-literal
    # continuations before matching.
    widened = set()
    alter = re.compile(
        r"ALTER TABLE drift_events ADD COLUMN IF NOT EXISTS (\w+) "
        r"(?:VARCHAR|CHAR|TEXT|TIMESTAMPTZ|TIMESTAMP|DATE|INTEGER|BIGINT|BOOLEAN|JSON|JSONB)",
        re.IGNORECASE,
    )
    for path in sorted(versions.glob("[0-9]*.py")):
        surface = " ".join(path.read_text(encoding="utf-8").replace('"', " ").split())
        widened.update(alter.findall(surface))

    for column in drift._EVENT_COLUMNS:
        assert (f" {column} " in migration) or (column in widened), (
            f"{candidates[0].name} lacks column {column!r}"
        )


# ---------------------------------------------------------------------------
# GET /scans - the org-scoped ledger history (kanban T3)
# ---------------------------------------------------------------------------

SCAN_CONTRACT_KEYS = {
    "id",
    "workspace_id",
    "project_id",
    "layer",
    "tool",
    "status",
    "classification",
    "exit_code",
    "started_at",
    "finished_at",
}


def test_list_scans_empty_ledger_answers_the_envelope(client: TestClient):
    response = client.get("/api/drift/scans")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {"items": [], "total": 0}


def test_list_scans_is_newest_first_with_the_contract_item_shape(client: TestClient, adapter: FakeDriftAdapter):
    older = BASE_TIME - timedelta(hours=2)
    newer = BASE_TIME + timedelta(hours=1)
    adapter.seed_scan(
        scan_id="scan-old",
        started_at=older,
        finished_at=older + timedelta(minutes=6),
        classification="no drift",
    )
    adapter.seed_scan(
        scan_id="scan-new",
        status="failed",
        exit_code=1,
        started_at=newer,
        finished_at=None,
    )

    body = client.get("/api/drift/scans").json()

    assert body["total"] == 2
    assert [item["id"] for item in body["items"]] == ["scan-new", "scan-old"]
    first, second = body["items"]
    assert set(first) == SCAN_CONTRACT_KEYS
    # Datetimes travel as ISO strings; a running scan keeps finished_at null.
    assert first["started_at"] == newer.isoformat()
    assert first["finished_at"] is None
    assert first["status"] == "failed"
    assert first["exit_code"] == 1
    assert second["classification"] == "no drift"
    assert second["finished_at"] == (older + timedelta(minutes=6)).isoformat()
    # org_id is deliberately NOT exposed: the tenancy anchor stays internal.
    assert "org_id" not in first


def test_list_scans_workspace_filter_narrows(client: TestClient, adapter: FakeDriftAdapter):
    adapter.seed_scan(scan_id="s1", workspace_id="ws-alpha")
    adapter.seed_scan(scan_id="s2", workspace_id="ws-beta")

    body = client.get("/api/drift/scans", params={"workspace_id": "ws-beta"}).json()

    assert body["total"] == 1
    assert [item["id"] for item in body["items"]] == ["s2"]


def test_list_scans_project_filter_narrows(client: TestClient, adapter: FakeDriftAdapter):
    adapter.seed_scan(scan_id="s1", project_id="proj-alpha")
    adapter.seed_scan(scan_id="s2", project_id="proj-beta")

    body = client.get("/api/drift/scans", params={"project_id": "proj-beta"}).json()

    assert body["total"] == 1
    assert [item["id"] for item in body["items"]] == ["s2"]


def test_list_scans_status_filter_is_repeatable_and_comma_separated(
    client: TestClient, adapter: FakeDriftAdapter
):
    adapter.seed_scan(scan_id="s-done", status="completed")
    adapter.seed_scan(scan_id="s-fail", status="failed")
    adapter.seed_scan(scan_id="s-other", status="running")

    single = client.get("/api/drift/scans", params=[("status", "failed")]).json()
    assert single["total"] == 1
    assert [item["id"] for item in single["items"]] == ["s-fail"]

    both = client.get("/api/drift/scans", params={"status": "completed,failed"}).json()
    assert both["total"] == 2
    assert {item["id"] for item in both["items"]} == {"s-done", "s-fail"}


def test_list_scans_rejects_unknown_status(client: TestClient):
    response = client.get("/api/drift/scans", params={"status": "exploded"})

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "INVALID_SCAN_STATUS"
    assert "exploded" in detail["message"]


def test_list_scans_rejects_unsafe_workspace_id(client: TestClient):
    response = client.get("/api/drift/scans", params={"workspace_id": "../etc"})

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "UNSAFE_WORKSPACE_ID"


def test_list_scans_clamps_limit_and_honours_offset_paging(
    client: TestClient, adapter: FakeDriftAdapter
):
    for index in range(5):
        adapter.seed_scan(scan_id=f"s-{index}", started_at=BASE_TIME + timedelta(minutes=index))

    page = client.get("/api/drift/scans", params={"limit": 2, "offset": 1}).json()
    # Newest first: s-4, s-3, s-2, s-1, s-0 -> offset 1 skips s-4, keeps s-3, s-2.
    assert page["total"] == 5
    assert [item["id"] for item in page["items"]] == ["s-3", "s-2"]

    huge = client.get("/api/drift/scans", params={"limit": 10_000, "offset": -3})
    assert huge.status_code == 200
    bound = adapter.calls[-1]["params"]
    assert bound["limit"] == drift.MAX_LIMIT  # clamped, never 422
    assert bound["offset"] == 0  # negative offsets coerce to zero


def test_list_scans_without_adapter_is_an_honest_503():
    client = TestClient(_build_app(None))

    response = client.get("/api/drift/scans")

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "DATABASE_UNAVAILABLE"


def test_list_scans_missing_table_surfaces_as_a_structured_500():
    client = TestClient(_build_app(FakeDriftAdapter(missing_table=True)))

    response = client.get("/api/drift/scans")

    assert response.status_code == 500, response.text
    assert response.json()["detail"]["code"] == "SCAN_HISTORY_QUERY_FAILED"


def test_list_scans_sql_carries_the_tenancy_predicate_with_bound_caller_org(
    client: TestClient, adapter: FakeDriftAdapter
):
    client.get("/api/drift/scans")

    emitted = " ".join(adapter.statements())
    assert "COALESCE(drift_scans.org_id," in emitted
    assert "drift_scans.project_id)) = %(caller_org)s" in emitted
    for call in adapter.calls:
        assert call["params"].get("caller_org") == ORG_ALPHA


def test_list_scans_null_caller_org_reads_zero_rows(
    adapter: FakeDriftAdapter,
):
    """Fail-closed: a tenant-less caller binds NULL and sees nobody's ledger."""
    adapter.seed_scan(scan_id="s-secret")
    client = TestClient(_build_app(adapter, org=None))

    body = client.get("/api/drift/scans").json()

    assert body == {"items": [], "total": 0}


def test_list_scans_another_org_rows_are_invisible(adapter: FakeDriftAdapter):
    adapter.projects["proj-gamma"] = ORG_BETA
    adapter.seed_scan(scan_id="s-mine", project_id="proj-alpha")
    adapter.seed_scan(scan_id="s-theirs", project_id="proj-gamma")
    adapter.seed_scan(scan_id="s-stamped", org_id=ORG_BETA)
    client = TestClient(_build_app(adapter))

    body = client.get("/api/drift/scans").json()

    assert body["total"] == 1
    assert [item["id"] for item in body["items"]] == ["s-mine"]


# ---------------------------------------------------------------------------
# SQLAlchemy Row shape (kanban T9)
# ---------------------------------------------------------------------------
# WHY this section exists: the unit suite above speaks POSITIONAL tuples, so
# both defects the live dev stack exhibited - every inbox field rendered as its
# default, and total=0 on a page that carried rows - passed here unnoticed.
# The LIVE adapter (PostgreSQLAdapter.execute_query) returns plain lists of
# ``sqlalchemy.engine.Row`` objects (sqlalchemy 2.0.36): not dicts, their
# ``_mapping`` is a ``RowMapping`` that is NOT a dict subclass, ``Row`` itself
# has no callable ``keys()``, and it is neither list nor tuple. The fakes below
# reproduce that shape faithfully so the router's tolerance ladders are proven
# against the driver opinion that actually ships.


class _RowMapping:
    """Stands in for SQLAlchemy's ``RowMapping`` - a mapping that is NOT a dict.

    In 2.0.36 ``RowMapping`` subclasses ``typing.Mapping`` (an abc.Mapping), so
    an ``isinstance(mapping, dict)`` gate misses it even though ``.get(col)``
    reads by name. Only ``.get`` is exposed here: that is exactly the surface
    the widened mapping branch in the router relies on.
    """

    def __init__(self, data: Dict[str, Any]) -> None:
        self._data = dict(data)

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)


class _Row:
    """Stands in for a ``sqlalchemy.engine.Row``: non-dict ``_mapping``, no
    callable ``keys()``, neither dict nor list/tuple.

    Faithful to 2.0.36 where the only ``def keys`` in ``sqlalchemy/engine/row.py``
    belongs to ``RowMapping`` - the absence of ``Row.keys()`` is precisely what
    makes these tests RED pre-fix. ``__getitem__`` takes int (positional) or str
    (by key); ``__iter__`` walks the values (Row is a Sequence); ``__str__`` is
    the tuple-ish ``"(value,)"`` that leaked into UUID binds when the mapping
    branch was missed.
    """

    def __init__(self, data: Dict[str, Any]) -> None:
        self._data = dict(data)
        self._mapping = _RowMapping(self._data)

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, int):
            return list(self._data.values())[key]
        return self._data.get(key)

    def __iter__(self):
        return iter(self._data.values())

    def __str__(self) -> str:
        values = ", ".join(repr(value) for value in self._data.values())
        return f"({values},)"


class RowShapeAdapter(FakeDriftAdapter):
    """The tuple-talking fake above, now answering in SHAPE OF THE LIVE DRIVER.

    Every tuple result the parent produces is re-wrapped as a ``_Row`` keyed by
    the statement's own column list (COUNT results become ``_Row({"count": n})``
    because the COUNT(*) label varies by driver). Filtering, paging and tenancy
    logic stay the PARENT's - byte-identical on the default path - and unexpected
    SQL still fails loudly via the parent's AssertionError.
    """

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        #: Layer-B snapshot rows for GET /shadow-infra/history (kanban T9 case 7).
        self.snapshots: Dict[str, Dict[str, Any]] = {}

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._rowify(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._rowify(sql, params or {})

    def _rowify(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        if "FROM shadow_infra_snapshots" in statement:
            result = self._snapshots_statement(statement, params)
        else:
            result = FakeDriftAdapter._handle(self, sql, params)
        converted: List[Any] = []
        for item in result:
            if not isinstance(item, tuple):
                # Non-row payloads (DML guards answer []) pass through untouched.
                converted.append(item)
            elif statement.startswith("SELECT COUNT(*)"):
                converted.append(_Row({"count": item[0]}))
            else:
                converted.append(_Row(dict(zip(self._columns_of(statement), item))))
        return converted

    def seed_snapshot(
        self,
        *,
        snapshot_id: str = "snap-1",
        workspace_id: str = "ws-alpha",
        project_id: Optional[str] = "proj-alpha",
        scan_started_at: Optional[datetime] = None,
        scan_finished_at: Optional[datetime] = None,
        total_resources: int = 0,
        matched_resources: int = 0,
        shadow_resources: int = 0,
        status: str = "completed",
        error_detail: Optional[str] = None,
        org_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Plant a ``shadow_infra_snapshots`` row WITHOUT going through HTTP."""
        row = {
            "id": snapshot_id,
            "workspace_id": workspace_id,
            "project_id": project_id,
            "scan_started_at": scan_started_at or BASE_TIME,
            "scan_finished_at": scan_finished_at,
            "total_resources": total_resources,
            "matched_resources": matched_resources,
            "shadow_resources": shadow_resources,
            "status": status,
            "error_detail": error_detail,
            "created_at": BASE_TIME,
            "updated_at": BASE_TIME,
            # Not SELECTed by the router, but honoured by the COALESCE emulation.
            "org_id": org_id,
        }
        self.snapshots[snapshot_id] = row
        return row

    def _snapshots_statement(
        self, statement: str, params: Dict[str, Any]
    ) -> List[Any]:
        """Answer the history endpoint's two statements from ``self.snapshots``."""
        rows = [
            row
            for row in self.snapshots.values()
            if self._row_in_caller_org(row, params)
        ]
        wanted = params.get("workspace_id")
        if wanted:
            rows = [
                row
                for row in rows
                if str(row.get("workspace_id") or "") == str(wanted)
            ]
        rows = sorted(
            rows,
            key=lambda row: (
                _as_utc(row.get("scan_started_at")) or BASE_TIME,
                str(row.get("id")),
            ),
            reverse=True,
        )
        if statement.startswith("SELECT COUNT(*)"):
            return [(len(rows),)]
        columns = self._columns_of(statement)
        offset = int(params.get("offset") or 0)
        limit = int(params.get("limit") or 50)
        return [self._tuple(row, columns) for row in rows[offset : offset + limit]]


# -- helper level: the mappers and the counter, fed Row shapes directly -------


@pytest.mark.parametrize(
    "mapper, columns",
    [
        (drift._row_as_dict, drift._EVENT_COLUMNS),
        (drift._row_as_snapshot, drift._SNAPSHOT_COLUMNS),
        (drift._row_as_scan, drift._SCAN_COLUMNS),
        (drift._row_as_binding, drift._BINDING_COLUMNS),
    ],
    ids=["events", "snapshots", "scans", "bindings"],
)
def test_per_table_mappers_read_sqlalchemy_rows_by_name(mapper, columns):
    """Each mapper extracts REAL values from a fully seeded Row (kanban T9).

    Pre-fix the ladder fell through to its blank record: every field None.
    """
    sample = {column: f"value-for-{column}" for column in columns}

    record = mapper(_Row(sample))

    assert record == sample


def test_scalar_count_reads_a_row_shape():
    """A COUNT(*) answered as a Row yields the number, not a silent zero."""
    assert drift._scalar_count([_Row({"count": 3})]) == 3


def test_scalar_count_legacy_shapes_are_preserved():
    """dict, positional tuple and bare scalar paths keep working unchanged."""
    assert drift._scalar_count([{"count": 3}]) == 3
    assert drift._scalar_count([(3,)]) == 3
    assert drift._scalar_count([3]) == 3


# -- endpoint level: the full route stack over Row-shaped answers -------------


def test_list_events_row_shape_reports_real_fields_and_total():
    """The inbox shows stored values and a total matching the page (T9 cases 4)."""
    adapter = RowShapeAdapter()
    adapter.seed_event(
        event_id="evt-row-1",
        resource_address="aws_instance.web",
        action="update",
        severity="critical",
    )
    adapter.seed_event(
        event_id="evt-row-2",
        resource_address="aws_s3_bucket.logs",
        action="delete",
        severity="medium",
    )
    client = TestClient(_build_app(adapter))

    body = client.get("/api/drift/events").json()

    assert body["total"] == len(body["items"]) == 2
    # NOT the blank-record default shape (id:"", address null, invented defaults).
    by_id = {item["id"]: item for item in body["items"]}
    assert set(by_id) == {"evt-row-1", "evt-row-2"}
    assert by_id["evt-row-1"]["resource_address"] == "aws_instance.web"
    assert by_id["evt-row-1"]["action"] == "update"
    assert by_id["evt-row-1"]["severity"] == "critical"
    assert by_id["evt-row-1"]["status"] == "open"
    assert by_id["evt-row-2"]["resource_address"] == "aws_s3_bucket.logs"
    assert by_id["evt-row-2"]["action"] == "delete"


def test_list_events_severity_filter_keeps_total_consistent():
    """``total`` reflects the FILTERS: filtered page stays self-consistent."""
    adapter = RowShapeAdapter()
    adapter.seed_event(event_id="evt-crit", severity="critical")
    adapter.seed_event(event_id="evt-med", severity="medium")
    client = TestClient(_build_app(adapter))

    body = client.get("/api/drift/events", params={"severity": "critical"}).json()

    assert body["total"] == len(body["items"]) == 1
    assert body["items"][0]["id"] == "evt-crit"
    assert body["items"][0]["severity"] == "critical"


def test_list_scans_row_shape_reports_real_fields_and_total():
    """The scan ledger survives Row shapes end to end (T9 case 6)."""
    adapter = RowShapeAdapter()
    adapter.seed_scan(scan_id="scan-row-1", tool="tofu", status="completed", exit_code=0)
    adapter.seed_scan(scan_id="scan-row-2", tool="checkov", status="failed", exit_code=1)
    client = TestClient(_build_app(adapter))

    body = client.get("/api/drift/scans").json()

    assert body["total"] == len(body["items"]) == 2
    by_id = {item["id"]: item for item in body["items"]}
    assert by_id["scan-row-2"]["tool"] == "checkov"
    assert by_id["scan-row-2"]["status"] == "failed"
    assert by_id["scan-row-2"]["exit_code"] == 1
    assert by_id["scan-row-1"]["tool"] == "tofu"


def test_shadow_history_row_shape_reports_real_snapshots_and_total():
    """The trend line reads snapshots through the route stack (T9 case 7)."""
    adapter = RowShapeAdapter()
    adapter.seed_snapshot(
        snapshot_id="snap-row-1",
        workspace_id="ws-alpha",
        total_resources=10,
        matched_resources=2,
        shadow_resources=3,
        status="completed",
    )
    adapter.seed_snapshot(
        snapshot_id="snap-row-2",
        workspace_id="ws-beta",
        total_resources=4,
        matched_resources=1,
        shadow_resources=0,
        status="failed",
        error_detail="credentials expired",
    )
    client = TestClient(_build_app(adapter))

    body = client.get("/api/drift/shadow-infra/history").json()

    assert body["total"] == len(body["snapshots"]) == 2
    by_id = {item["id"]: item for item in body["snapshots"]}
    assert by_id["snap-row-1"]["total_resources"] == 10
    assert by_id["snap-row-1"]["shadow_resources"] == 3
    assert by_id["snap-row-2"]["status"] == "failed"
    assert by_id["snap-row-2"]["error_detail"] == "credentials expired"


def test_get_event_detail_row_shape_reports_real_fields():
    """The detail path through ``_load_event`` serves stored values (T9 case 8)."""
    adapter = RowShapeAdapter()
    adapter.seed_event(
        event_id="evt-detail",
        resource_address="aws_db_instance.main",
        action="modify",
        severity="high",
    )
    client = TestClient(_build_app(adapter))

    body = client.get("/api/drift/events/evt-detail").json()

    assert body["id"] == "evt-detail"
    assert body["resource_address"] == "aws_db_instance.main"
    assert body["action"] == "modify"
    assert body["severity"] == "high"


def test_ack_resolved_event_conflicts_under_row_shape():
    """The triage guard is RESTORED: blank records defeated it (T9 case 9)."""
    adapter = RowShapeAdapter()
    adapter.seed_event(event_id="evt-done", status="resolved")
    client = TestClient(_build_app(adapter))

    response = client.post("/api/drift/events/evt-done/ack")

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "DRIFT_EVENT_ALREADY_RESOLVED"
    assert detail["current_status"] == "resolved"


def test_ack_open_event_returns_stored_view_under_row_shape():
    """``_transition``'s re-SELECT serialises the STORED row, not blanks (case 10)."""
    adapter = RowShapeAdapter()
    adapter.seed_event(event_id="evt-ack-row", resource_address="aws_instance.web")
    client = TestClient(_build_app(adapter))

    response = client.post("/api/drift/events/evt-ack-row/ack")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == "evt-ack-row"
    assert body["status"] == "acknowledged"
    assert body["effective_status"] == "acknowledged"
    assert body["resource_address"] == "aws_instance.web"
