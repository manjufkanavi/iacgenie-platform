# SPDX-License-Identifier: MPL-2.0
"""T1 mission D-1 - cross-tenant isolation on the DRIFT lane.

Red-before-fix, green-after: every case below seeds rows for BOTH orgs and
asserts that neither org can read, triage, or mislabel the other's data. The
pre-fix router applied NO org predicate, so these fail against it.

Doubling strategy cloned from ``tests/unit/test_drift_api.py``: a MINIMAL FastAPI
app carrying only :mod:`routers.drift`, with ``verify_access_token`` and
``get_drift_adapter`` overridden. The drift tables are deliberately ABSENT from
the isolation conftest's SQLite metadata (audit D-4), so this suite uses its own
fake adapter speaking positional tuples - never the SQLite ``PersistenceAdapter``.

Org injection mirrors PRODUCTION semantics (never a client-supplied header or
query parameter): a test middleware maps the overridden token's uid onto the
tenant's org on ``request.state.org_id``, exactly where the real
``org_context_middleware`` publishes it from VERIFIED claims.

Run with::

    cd platform/backend && python3 -m pytest tests/isolation/test_drift_cross_tenant.py -q
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import celery_worker  # noqa: E402
import routers.drift as drift  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services.drift.scheduler import _as_utc  # noqa: E402

BASE_TIME = datetime(2026, 3, 1, 12, 0, 0, tzinfo=timezone.utc)

DIFF_JSON = json.dumps([{"attribute": "instance_type", "before": "t3.small", "after": "t3.medium"}])


# ---------------------------------------------------------------------------
# Fake adapter (positional tuples; raises on unexpected SQL)
# ---------------------------------------------------------------------------


class CrossTenantDriftAdapter:
    """Seeded drift-lane tables WITH ``org_id`` columns and the T1 SQL shapes.

    Filtering is driven by BOUND PARAMETERS (never by parsing WHERE text), and
    the COALESCE tenancy predicate is emulated with SQL equality semantics: a
    NULL caller org compares false against everything. Rows seeded with a NULL
    ``org_id`` stay visible to their own org THROUGH ``project_id`` - the
    pre-fix-gap-row case the COALESCE exists for.
    """

    def __init__(self) -> None:
        self.events: Dict[str, Dict[str, Any]] = {}
        self.snapshots: Dict[str, Dict[str, Any]] = {}
        self.bindings: Dict[str, Dict[str, Any]] = {}
        #: projects.org_id (migration 041) - the tenant anchor.
        self.projects: Dict[str, str] = {"proj-alpha": "org-alpha", "proj-beta": "org-beta"}
        self.calls: List[Dict[str, Any]] = []

    # -- driver surface -----------------------------------------------------
    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        self.calls.append({"sql": statement, "params": dict(params)})

        if statement.startswith("SELECT org_id FROM projects WHERE id"):
            org = self.projects.get(str(params.get("project_id")))
            return [] if org is None else [(org,)]

        if statement.startswith("SELECT COUNT(*) FROM drift_events"):
            return [(len(self._events_in_org(params)),)]

        if statement.startswith("UPDATE drift_events"):
            return self._update(statement, params)

        if statement.startswith("SELECT COUNT(*) FROM shadow_infra_snapshots"):
            return [(len(self._snapshots_in_org(params)),)]

        if statement.startswith("SELECT id, workspace_id") and "FROM shadow_infra_snapshots" in statement:
            rows = sorted(
                self._snapshots_in_org(params),
                key=lambda row: str(row.get("scan_started_at") or ""),
                reverse=True,
            )
            offset = int(params.get("offset") or 0)
            limit = int(params.get("limit") or 50)
            return [
                tuple(row.get(column) for column in _columns_of(statement))
                for row in rows[offset : offset + limit]
            ]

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

        if statement.startswith("SELECT id FROM cm_bindings WHERE project_id"):
            wanted = str(params.get("project_id"))
            return [
                (binding["id"],)
                for binding in self.bindings.values()
                if str(binding.get("project_id")) == wanted and binding.get("enabled")
            ]

        if statement.startswith("SELECT ") and "FROM drift_events" in statement:
            columns = _columns_of(statement)
            if "WHERE id = %(event_id)s" in statement:
                row = self.events.get(str(params.get("event_id")))
                if row is None or not self._in_caller_org(row, params):
                    return []
                return [tuple(row.get(column) for column in columns)]
            rows = sorted(
                self._events_in_org(params),
                key=lambda row: (_as_utc(row.get("detected_at")) or BASE_TIME, str(row.get("id"))),
                reverse=True,
            )
            offset = int(params.get("offset") or 0)
            limit = int(params.get("limit") or 50)
            return [tuple(row.get(column) for column in columns) for row in rows[offset : offset + limit]]

        raise AssertionError(f"unexpected SQL: {statement}")

    # -- tenancy emulation ----------------------------------------------------
    @staticmethod
    def _effective_org(row: Dict[str, Any], projects: Dict[str, str]) -> Optional[str]:
        """COALESCE(org_id, projects.org_id-of-project_id), per SQL semantics."""
        stamped = row.get("org_id")
        if stamped:
            return str(stamped)
        pid = row.get("project_id")
        return projects.get(str(pid)) if pid else None

    def _in_caller_org(self, row: Dict[str, Any], params: Dict[str, Any]) -> bool:
        caller_org = params.get("caller_org")
        if not caller_org:
            # NULL binds into "= %(caller_org)s": the comparison is NULL, i.e.
            # false for EVERY row. Fail-closed, by SQL's own arithmetic.
            return False
        return self._effective_org(row, self.projects) == str(caller_org)

    def _events_in_org(self, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        rows = [row for row in self.events.values() if self._in_caller_org(row, params)]
        for key in ("workspace_id", "project_id", "source"):
            wanted = params.get(key)
            if wanted:
                rows = [row for row in rows if str(row.get(key) or "") == str(wanted)]
        statuses = [value for name, value in params.items() if name.startswith("status_")]
        if statuses:
            rows = [row for row in rows if str(row.get("status")) in set(statuses)]
        return rows

    def _snapshots_in_org(self, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        rows = [row for row in self.snapshots.values() if self._in_caller_org(row, params)]
        scoped = params.get("workspace_id")
        if scoped:
            rows = [row for row in rows if str(row.get("workspace_id") or "") == str(scoped)]
        return rows

    def _update(self, statement: str, params: Dict[str, Any]) -> List[Any]:
        row = self.events.get(str(params.get("event_id")))
        if row is None or not self._in_caller_org(row, params):
            # The UPDATE's own COALESCE guard matched zero rows: defense in
            # depth behind the _load_event 404.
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
            if status == "resolved":
                return []
            row["status"] = "resolved"
            row["resolved_by"] = params.get("who")
            row["resolved_at"] = params.get("now")
            row["resolution_note"] = params.get("note")
        else:  # pragma: no cover - an unknown transition must fail loudly
            raise AssertionError(f"unrecognized UPDATE: {statement}")
        row["updated_at"] = params.get("now")
        return []

    # -- inspection ------------------------------------------------------------
    def statements(self) -> List[str]:
        return [call["sql"] for call in self.calls]

    # -- seeding ----------------------------------------------------------------
    def seed_event(
        self,
        *,
        event_id: str,
        org_id: Optional[str],
        project_id: Optional[str] = None,
        workspace_id: str = "ws-shared",
        detected_at: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        row = {
            "id": event_id,
            "workspace_id": workspace_id,
            "project_id": project_id,
            "source": "tofu",
            "scan_id": "scan-1",
            "resource_address": "aws_instance.web",
            "action": "update",
            "attribute_diff": DIFF_JSON,
            "severity": "high",
            "status": "open",
            "detected_at": detected_at or BASE_TIME,
            "created_at": BASE_TIME,
            "updated_at": BASE_TIME,
            "acknowledged_by": None,
            "acknowledged_at": None,
            "snoozed_until": None,
            "resolved_by": None,
            "resolved_at": None,
            "resolution_note": None,
            "advisory_only": False,
            "org_id": org_id,
        }
        self.events[event_id] = row
        return row

    def seed_snapshot(
        self,
        *,
        snapshot_id: str,
        org_id: Optional[str],
        project_id: Optional[str] = None,
        workspace_id: str = "ws-shared",
    ) -> Dict[str, Any]:
        row = {
            "id": snapshot_id,
            "workspace_id": workspace_id,
            "project_id": project_id,
            "scan_started_at": BASE_TIME,
            "scan_finished_at": BASE_TIME,
            "total_resources": 10,
            "matched_resources": 9,
            "shadow_resources": 1,
            "status": "completed",
            "error_detail": None,
            "created_at": BASE_TIME,
            "updated_at": BASE_TIME,
            "org_id": org_id,
        }
        self.snapshots[snapshot_id] = row
        return row

    def seed_binding(
        self,
        *,
        binding_id: str,
        project_id: str,
        enabled: bool = True,
    ) -> Dict[str, Any]:
        row = {"id": binding_id, "project_id": project_id, "cm_type": "ansible", "enabled": enabled}
        self.bindings[binding_id] = row
        return row


def _columns_of(statement: str) -> tuple:
    body = statement[len("SELECT ") : statement.index(" FROM ")]
    return tuple(chunk.strip() for chunk in body.split(","))


# ---------------------------------------------------------------------------
# App doubling: token + org injected the way production publishes them
# ---------------------------------------------------------------------------


def _build_app(adapter: Any, user: Optional[Dict[str, Any]], org: Optional[str]) -> FastAPI:
    app = FastAPI()
    app.include_router(drift.router)
    app.dependency_overrides[verify_access_token] = lambda: dict(user or {})
    app.dependency_overrides[drift.get_drift_adapter] = lambda: adapter

    @app.middleware("http")
    async def org_context(request, call_next):  # noqa: ANN001, ANN202
        """Production's org_context_middleware stand-in: the org comes from the
        VERIFIED identity mapping, never from a client-supplied header/param.
        ``org=None`` emulates a caller whose membership cannot be resolved."""
        request.state.org_id = org
        return await call_next(request)

    return app


def _tenant_user(tenants: Dict[str, Any], which: str) -> Dict[str, Any]:
    """Identity from the conftest's tenant vocabulary; role raised to admin so
    the ability floors (drift:scan/ack/...) do not mask the TENANCY assertions.
    Tenancy itself is decided by the org mapping, never by the role claim."""
    return {**tenants[which]["claims"], "role": "admin"}


@pytest.fixture()
def enqueues(monkeypatch: pytest.MonkeyPatch) -> Dict[str, List[Any]]:
    recorded: Dict[str, List[Any]] = {"workspace": [], "probe": [], "detect": []}
    monkeypatch.setattr(
        celery_worker.drift_scan_workspace,
        "delay",
        lambda payload: recorded["workspace"].append(payload),
    )
    monkeypatch.setattr(
        celery_worker.cm_drift_probe_binding,
        "delay",
        lambda binding_id: recorded["probe"].append(binding_id),
    )
    monkeypatch.setattr(
        celery_worker.shadow_infra_detect,
        "delay",
        lambda payload: recorded["detect"].append(payload),
    )
    return recorded


# ---------------------------------------------------------------------------
# GET /events - the inbox is org-scoped
# ---------------------------------------------------------------------------


def test_a_lists_only_its_own_events(tenants: Dict[str, Any]):
    adapter = CrossTenantDriftAdapter()
    # A's rows: one stamped, one pre-fix gap row (NULL org, resolvable project).
    adapter.seed_event(event_id="evt-a1", org_id="org-alpha", project_id="proj-alpha")
    adapter.seed_event(event_id="evt-a2", org_id=None, project_id="proj-alpha")
    # B's rows: invisible to A by stamp AND by project anchor.
    adapter.seed_event(event_id="evt-b1", org_id="org-beta", project_id="proj-beta")
    adapter.seed_event(event_id="evt-b2", org_id=None, project_id="proj-beta")

    client = TestClient(_build_app(adapter, _tenant_user(tenants, "a"), tenants["a"]["org"]))

    body = client.get("/api/drift/events").json()

    assert {item["id"] for item in body["items"]} == {"evt-a1", "evt-a2"}
    assert body["total"] == 2, "total counts the FILTERED set, not the page"
    assert client.get("/api/drift/events", params={"project_id": "proj-beta"}).json()["total"] == 0


def test_b_cannot_read_or_triage_a_events(tenants: Dict[str, Any]):
    adapter = CrossTenantDriftAdapter()
    adapter.seed_event(event_id="evt-a1", org_id="org-alpha", project_id="proj-alpha")

    client = TestClient(_build_app(adapter, _tenant_user(tenants, "b"), tenants["b"]["org"]))

    assert client.get("/api/drift/events/evt-a1").status_code == 404
    assert client.get("/api/drift/events/evt-a1/diff").status_code == 404
    assert client.post("/api/drift/events/evt-a1/ack").status_code == 404
    assert client.post("/api/drift/events/evt-a1/snooze", json={"hours": 1}).status_code == 404
    assert client.post("/api/drift/events/evt-a1/resolve", json={}).status_code == 404

    # Nothing moved: the guarded UPDATEs matched zero rows.
    row = adapter.events["evt-a1"]
    assert row["status"] == "open"
    assert row["acknowledged_by"] is None and row["resolved_by"] is None


def test_a_own_transitions_still_work(tenants: Dict[str, Any]):
    adapter = CrossTenantDriftAdapter()
    adapter.seed_event(event_id="evt-a1", org_id="org-alpha", project_id="proj-alpha")

    client = TestClient(_build_app(adapter, _tenant_user(tenants, "a"), tenants["a"]["org"]))

    acked = client.post("/api/drift/events/evt-a1/ack")
    assert acked.status_code == 200
    assert acked.json()["status"] == "acknowledged"
    resolved = client.post("/api/drift/events/evt-a1/resolve", json={"note": "handled"})
    assert resolved.status_code == 200
    assert resolved.json()["status"] == "resolved"


def test_tenantless_caller_reads_zero_rows_and_mutates_nothing(tenants: Dict[str, Any]):
    """org None binds NULL into every predicate: fail-closed, no bypass.

    SUPERVISOR DECISION #1: there is NO platform-admin bypass - even a token
    claiming platform-admin with no org membership sees nothing here.
    """
    adapter = CrossTenantDriftAdapter()
    adapter.seed_event(event_id="evt-a1", org_id="org-alpha", project_id="proj-alpha")
    adapter.seed_snapshot(snapshot_id="snap-a1", org_id="org-alpha", project_id="proj-alpha")

    claims = {**tenants["admin"], "uid": "root"}  # role claim is UNTRUSTED here
    client = TestClient(_build_app(adapter, claims, None))

    assert client.get("/api/drift/events").json() == {"items": [], "total": 0}
    assert client.get("/api/drift/events/evt-a1").status_code == 404
    assert client.get("/api/drift/shadow-infra/history").json() == {"snapshots": [], "total": 0}
    assert client.post("/api/drift/events/evt-a1/ack").status_code == 404


# ---------------------------------------------------------------------------
# GET /shadow-infra/history - scoped identically
# ---------------------------------------------------------------------------


def test_shadow_history_is_org_scoped(tenants: Dict[str, Any]):
    adapter = CrossTenantDriftAdapter()
    adapter.seed_snapshot(snapshot_id="snap-a1", org_id="org-alpha", project_id="proj-alpha")
    adapter.seed_snapshot(
        snapshot_id="snap-b1", org_id="org-beta", project_id="proj-beta", workspace_id="ws-b"
    )

    client = TestClient(_build_app(adapter, _tenant_user(tenants, "a"), tenants["a"]["org"]))

    body = client.get("/api/drift/shadow-infra/history").json()
    assert {snapshot["id"] for snapshot in body["snapshots"]} == {"snap-a1"}
    assert body["total"] == 1


# ---------------------------------------------------------------------------
# POST /scans/cm - cross-tenant bindings are 404s
# ---------------------------------------------------------------------------


def test_cm_trigger_on_another_orgs_binding_is_404(
    tenants: Dict[str, Any], enqueues: Dict[str, List[Any]]
):
    adapter = CrossTenantDriftAdapter()
    adapter.seed_binding(binding_id="bind-b", project_id="proj-beta")

    client = TestClient(_build_app(adapter, _tenant_user(tenants, "a"), tenants["a"]["org"]))

    response = client.post("/api/drift/scans/cm", json={"binding_id": "bind-b"})

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "CM_BINDING_NOT_FOUND"
    assert enqueues["probe"] == []


def test_cm_trigger_on_its_own_binding_is_accepted(
    tenants: Dict[str, Any], enqueues: Dict[str, List[Any]]
):
    adapter = CrossTenantDriftAdapter()
    adapter.seed_binding(binding_id="bind-a", project_id="proj-alpha")

    client = TestClient(_build_app(adapter, _tenant_user(tenants, "a"), tenants["a"]["org"]))

    response = client.post("/api/drift/scans/cm", json={"binding_id": "bind-a"})

    assert response.status_code == 202
    assert enqueues["probe"] == ["bind-a"]


def test_cm_trigger_without_an_org_fails_closed(
    tenants: Dict[str, Any], enqueues: Dict[str, List[Any]]
):
    adapter = CrossTenantDriftAdapter()
    adapter.seed_binding(binding_id="bind-a", project_id="proj-alpha")

    client = TestClient(_build_app(adapter, _tenant_user(tenants, "a"), None))

    response = client.post("/api/drift/scans/cm", json={"binding_id": "bind-a"})

    assert response.status_code == 404
    assert enqueues["probe"] == []


# ---------------------------------------------------------------------------
# Scan triggers - a caller may not LABEL work with another org's project
# ---------------------------------------------------------------------------


def test_layer_a_trigger_with_a_cross_org_project_is_403(
    tenants: Dict[str, Any], enqueues: Dict[str, List[Any]]
):
    adapter = CrossTenantDriftAdapter()

    client = TestClient(_build_app(adapter, _tenant_user(tenants, "a"), tenants["a"]["org"]))

    response = client.post(
        "/api/drift/scans", json={"workspace_id": "ws-a", "project_id": "proj-beta"}
    )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "PROJECT_ORG_MISMATCH"
    assert enqueues["workspace"] == []


def test_layer_a_trigger_with_its_own_project_is_accepted(
    tenants: Dict[str, Any], enqueues: Dict[str, List[Any]]
):
    adapter = CrossTenantDriftAdapter()

    client = TestClient(_build_app(adapter, _tenant_user(tenants, "a"), tenants["a"]["org"]))

    response = client.post(
        "/api/drift/scans", json={"workspace_id": "ws-a", "project_id": "proj-alpha"}
    )

    assert response.status_code == 202
    assert enqueues["workspace"] == [{"workspace_id": "ws-a", "project_id": "proj-alpha"}]


def test_shadow_trigger_with_a_cross_org_project_is_403(
    tenants: Dict[str, Any], enqueues: Dict[str, List[Any]]
):
    adapter = CrossTenantDriftAdapter()

    client = TestClient(_build_app(adapter, _tenant_user(tenants, "a"), tenants["a"]["org"]))

    response = client.post(
        "/api/drift/shadow-infra/scan",
        json={"workspace_id": "ws-a", "project_id": "proj-beta"},
    )

    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "PROJECT_ORG_MISMATCH"
    assert enqueues["detect"] == []


# ---------------------------------------------------------------------------
# Emitted-SQL fence: the predicate is REAL SQL, not caller diligence
# ---------------------------------------------------------------------------


def test_every_read_statement_carries_the_org_predicate(tenants: Dict[str, Any]):
    adapter = CrossTenantDriftAdapter()
    adapter.seed_event(event_id="evt-a1", org_id="org-alpha", project_id="proj-alpha")
    adapter.seed_snapshot(snapshot_id="snap-a1", org_id="org-alpha", project_id="proj-alpha")

    client = TestClient(_build_app(adapter, _tenant_user(tenants, "a"), tenants["a"]["org"]))
    client.get("/api/drift/events")
    client.get("/api/drift/events/evt-a1")
    client.post("/api/drift/events/evt-a1/ack")
    client.get("/api/drift/shadow-infra/history")

    statements = adapter.statements()
    assert statements, "sanity: the router queried at all"
    for statement in statements:
        assert "%(caller_org)s" in statement, f"missing org binding: {statement}"
    assert any("COALESCE(drift_events.org_id" in s for s in statements)
    assert any("COALESCE(shadow_infra_snapshots.org_id" in s for s in statements)
