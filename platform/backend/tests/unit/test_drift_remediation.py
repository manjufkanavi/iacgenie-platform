# SPDX-License-Identifier: MPL-2.0
"""Kanban 4.2 drift-event actions + targeted remediation - no DB, no broker.

Self-contained suite (no fixtures imported from sibling test modules). Two
doubles, both pattern-matching statement prefixes like the rest of this folder's
fakes and raising on SQL they do not recognise, so a router that sprouts another
query fails here instead of passing vacuously:

  * ``FakeDriftAdapter`` - ``drift_events`` rows in a dict, answering the SELECT /
    UPDATE shapes :mod:`routers.drift` emits, COALESCE tenancy emulated through a
    project -> org map;
  * ``FakeCmAdapter`` - CM bindings + ``cm_runs`` inserts for
    :mod:`routers.cm`, plus the ownership/roster probes behind
    ``_require_cm_manager``.

The audit sink (:func:`services.audit.log_admin_action`) and the Celery seam
(``routers.cm.dispatch_cm``) are monkeypatched to RECORD calls; neither broker
nor database is ever contacted.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_drift_remediation.py -q
"""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import routers.cm as cm_router  # noqa: E402
import routers.drift as drift_router  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services import cm_runner  # noqa: E402

OPERATOR = {"uid": "uid-operator", "email": "operator@example.com", "role": "admin"}

#: Tenants for the COALESCE emulation: the caller's org and a foreign one.
ORG_ALPHA = "org-alpha"
ORG_BETA = "org-beta"

PROJECT = "proj-alpha"
FOREIGN_PROJECT = "proj-gamma"
EVENT = "evt-1"

BASE_TIME = datetime(2026, 3, 1, 12, 0, 0, tzinfo=timezone.utc)


def _in_the_future(hours: int = 1) -> datetime:
    return datetime.now(timezone.utc) + timedelta(hours=hours)


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeDriftAdapter:
    """Just enough ``drift_events`` SQL for the waive/dismiss routes."""

    def __init__(self) -> None:
        self.events: Dict[str, Dict[str, Any]] = {}
        #: project -> org attribution (``projects.org_id``), for COALESCE.
        self.projects: Dict[str, str] = {PROJECT: ORG_ALPHA, FOREIGN_PROJECT: ORG_BETA}
        self.calls: List[Dict[str, Any]] = []

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        self.calls.append({"sql": statement, "params": dict(params)})

        if statement.startswith("SELECT COUNT(*) FROM drift_events"):
            return [(len(self._visible(params)),)]

        if "FROM drift_events" in statement and "WHERE id = %(event_id)s" in statement:
            row = self.events.get(str(params.get("event_id")))
            if row is None or not self._row_in_caller_org(row, params):
                return []
            return [self._tuple(row, self._columns_of(statement))]

        if statement.startswith("UPDATE drift_events SET status = 'waived'"):
            return self._apply(row=self.events.get(str(params.get("event_id"))),
                               params=params, target="waived", expiry=True)
        if statement.startswith("UPDATE drift_events SET status = 'dismissed'"):
            return self._apply(row=self.events.get(str(params.get("event_id"))),
                               params=params, target="dismissed", expiry=False)

        if statement.startswith("SELECT ") and "FROM drift_events" in statement:
            columns = self._columns_of(statement)
            rows = sorted(
                self._visible(params),
                key=lambda row: (row.get("detected_at") or BASE_TIME, str(row.get("id"))),
                reverse=True,
            )
            return [self._tuple(row, columns) for row in rows]

        raise AssertionError(f"unexpected SQL: {statement}")

    # -- helpers ------------------------------------------------------------
    def _columns_of(self, statement: str) -> tuple:
        return tuple(
            chunk.strip()
            for chunk in statement[len("SELECT ") : statement.index(" FROM ")].split(",")
        )

    def _tuple(self, row: Dict[str, Any], columns: tuple) -> tuple:
        return tuple(row.get(column) for column in columns)

    def _row_org(self, row: Dict[str, Any]) -> Optional[str]:
        stamped = row.get("org_id")
        if stamped:
            return str(stamped)
        pid = row.get("project_id")
        return self.projects.get(str(pid)) if pid else None

    def _row_in_caller_org(self, row: Dict[str, Any], params: Dict[str, Any]) -> bool:
        caller_org = params.get("caller_org")
        if not caller_org:
            return False
        return self._row_org(row) == str(caller_org)

    def _visible(self, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        return [row for row in self.events.values() if self._row_in_caller_org(row, params)]

    def _apply(self, *, row: Optional[Dict[str, Any]], params: Dict[str, Any],
               target: str, expiry: bool) -> List[Any]:
        """Honour the statement's own status guard, then apply the transition."""
        if row is None or not self._row_in_caller_org(row, params):
            return []
        if str(row.get("status") or "") not in ("open", "acknowledged", "snoozed", "waived"):
            return []
        row["status"] = target
        row["resolved_by"] = params.get("who")
        row["resolved_at"] = params.get("now")
        row["resolution_note"] = params.get("note")
        row["waiver_expires_at"] = params.get("expiry") if expiry else None
        row["updated_at"] = params.get("now")
        return []

    def seed_event(
        self,
        *,
        event_id: str = EVENT,
        project_id: Optional[str] = PROJECT,
        source: str = "tofu",
        status: str = "open",
        detected_at: Optional[datetime] = None,
        waiver_expires_at: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        row = {
            "id": event_id,
            "workspace_id": "ws-alpha",
            "project_id": project_id,
            "source": source,
            "scan_id": "scan-1",
            "resource_address": "aws_instance.web",
            "action": "update",
            "attribute_diff": None,
            "severity": "medium",
            "status": status,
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
            "waiver_expires_at": waiver_expires_at,
        }
        self.events[event_id] = row
        return row


class FakeCmAdapter:
    """CM bindings + ``cm_runs`` for the remediate route, plus the RBAC probes."""

    def __init__(self, *, manager: bool = True) -> None:
        self.bindings: Dict[str, Dict[str, Any]] = {}
        self.runs: Dict[str, Dict[str, Any]] = {}
        self.events: Dict[str, Dict[str, Any]] = {}
        self.projects: Dict[str, str] = {PROJECT: ORG_ALPHA, FOREIGN_PROJECT: ORG_BETA}
        #: Every INSERT INTO cm_runs parameter dict, in order (assertion target).
        self.run_inserts: List[Dict[str, Any]] = []
        self.manager = manager
        self._clock = BASE_TIME

    # -- authorisation probes used by routers.cm._require_cm_manager ----------
    async def get_project(self, uid: str, project_id: str) -> Optional[Dict[str, Any]]:
        return {"id": project_id, "owner": uid} if self.manager else None

    async def list_team_members(self, uid: str, project_id: str) -> List[Dict[str, Any]]:
        if self.manager:
            return [{"user_id": uid, "role": "owner", "email": OPERATOR["email"]}]
        return [{"user_id": "uid-somebody-else", "role": "admin", "email": "x@example.com"}]

    # -- driver surface -------------------------------------------------------
    def _tick(self) -> datetime:
        self._clock += timedelta(minutes=1)
        return self._clock

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())

        if statement.startswith(
            "SELECT id, project_id, source, status, workspace_id FROM drift_events"
        ):
            event = self.events.get(str(params.get("event_id")))
            if event is None or str(event.get("project_id")) != str(params.get("project_id")):
                return []
            pid = str(event.get("project_id"))
            org = self.projects.get(pid)
            caller_org = params.get("caller_org")
            if not caller_org or org != str(caller_org):
                return []
            return [(event["id"], event["project_id"], event["source"],
                     event["status"], event["workspace_id"])]

        if statement.startswith(
            "SELECT id, name, cm_type, inventory FROM cm_bindings WHERE project_id"
        ):
            wanted = str(params.get("project_id"))
            rows = [
                binding
                for binding in self.bindings.values()
                if str(binding.get("project_id")) == wanted and binding.get("enabled")
            ]
            rows.sort(key=lambda binding: str(binding.get("name")))
            return [(b["id"], b["name"], b["cm_type"], b["inventory"]) for b in rows]

        if statement.startswith("INSERT INTO cm_runs"):
            self.run_inserts.append(dict(params))
            row = {
                "id": params["id"],
                "project_id": params["project_id"],
                "binding_id": params["binding_id"],
                "kind": params["kind"],
                "mechanism": params.get("mechanism"),
                "status": params["status"],
                "image": None,
                "exit_code": None,
                "summary": None,
                "celery_task_id": params["celery_task_id"],
                "error": None,
                "created_by": params["created_by"],
                "started_at": None,
                "finished_at": None,
                "created_at": self._tick(),
                "target_host": params.get("target_host"),
                "source_event_id": params.get("source_event_id"),
            }
            self.runs[row["id"]] = row
            return [
                (
                    row["id"],
                    row["project_id"],
                    row["binding_id"],
                    row["kind"],
                    row["mechanism"],
                    row["status"],
                    row["image"],
                    row["exit_code"],
                    row["summary"],
                    row["celery_task_id"],
                    row["error"],
                    row["created_by"],
                    row["started_at"],
                    row["finished_at"],
                    row["created_at"],
                    row["target_host"],
                    row["source_event_id"],
                )
            ]

        if statement.startswith("UPDATE cm_runs SET celery_task_id"):
            run = self.runs.get(str(params.get("run_id")))
            if run is not None:
                run["celery_task_id"] = params.get("celery_task_id")
            return []

        raise AssertionError(f"unexpected SQL: {statement}")

    # -- seeding --------------------------------------------------------------
    def seed_binding(
        self,
        *,
        binding_id: str = "bind-ansible",
        name: str = "web-tier",
        cm_type: str = "ansible",
        enabled: bool = True,
        inventory: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        row = {
            "id": binding_id,
            "project_id": PROJECT,
            "name": name,
            "cm_type": cm_type,
            "inventory": inventory if inventory is not None else {"hosts": ["web1"]},
            "enabled": enabled,
        }
        self.bindings[binding_id] = row
        return row

    def seed_event(
        self,
        *,
        event_id: str = EVENT,
        project_id: str = PROJECT,
        source: str = "ansible",
        status: str = "open",
    ) -> Dict[str, Any]:
        row = {
            "id": event_id,
            "project_id": project_id,
            "source": source,
            "status": status,
            "workspace_id": "ws-alpha",
        }
        self.events[event_id] = row
        return row


# ---------------------------------------------------------------------------
# App + fixtures
# ---------------------------------------------------------------------------


def _build_app(
    drift_adapter: Any,
    cm_adapter: Any,
    user: Optional[Dict[str, Any]] = None,
    *,
    org: Optional[str] = ORG_ALPHA,
) -> FastAPI:
    app = FastAPI()
    app.include_router(drift_router.router)
    app.include_router(cm_router.router)
    app.dependency_overrides[verify_access_token] = lambda: dict(user or OPERATOR)
    app.dependency_overrides[drift_router.get_drift_adapter] = lambda: drift_adapter
    app.dependency_overrides[cm_router.get_cm_adapter] = lambda: cm_adapter

    @app.middleware("http")
    async def org_context(request, call_next):  # noqa: ANN001, ANN202
        """Stand-in for production's org_context_middleware (verified claims)."""
        request.state.org_id = org
        return await call_next(request)

    return app


@pytest.fixture()
def drift_adapter() -> FakeDriftAdapter:
    return FakeDriftAdapter()


@pytest.fixture()
def cm_adapter() -> FakeCmAdapter:
    return FakeCmAdapter()


@pytest.fixture()
def client(drift_adapter: FakeDriftAdapter, cm_adapter: FakeCmAdapter) -> TestClient:
    return TestClient(_build_app(drift_adapter, cm_adapter))


@pytest.fixture()
def audits(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    """Record audit entries instead of writing them anywhere."""
    recorded: List[Dict[str, Any]] = []
    monkeypatch.setattr(
        "services.audit.log_admin_action", lambda **kwargs: recorded.append(kwargs)
    )
    return recorded


@pytest.fixture()
def dispatches(monkeypatch: pytest.MonkeyPatch) -> List[Any]:
    """Record (task_name, run_id) instead of touching a broker."""
    recorded: List[Any] = []
    monkeypatch.setattr(
        cm_router, "dispatch_cm", lambda task_name, run_id: recorded.append((task_name, run_id)) or "task-1"
    )
    return recorded


def _detail(response) -> Dict[str, Any]:
    """The structured error detail every refusal in these lanes carries."""
    return response.json()["detail"]


# ---------------------------------------------------------------------------
# PATCH /api/drift/events/{event_id} - waiver lifecycle
# ---------------------------------------------------------------------------


def test_waive_an_open_event_stamps_who_when_and_why(client: TestClient, drift_adapter: FakeDriftAdapter):
    drift_adapter.seed_event()
    expiry = _in_the_future(hours=6)

    response = client.patch(
        f"/api/drift/events/{EVENT}",
        json={"status": "waived", "waiver_expiry": expiry.isoformat(), "justification": "accepted risk"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "waived"
    assert body["resolved_by"] == OPERATOR["uid"]
    assert body["resolved_at"] is not None
    assert body["resolution_note"] == "accepted risk"
    assert body["waiver_expires_at"].startswith(expiry.isoformat()[:19])


def test_waive_records_an_audit_entry(client: TestClient, drift_adapter: FakeDriftAdapter, audits):
    drift_adapter.seed_event()

    response = client.patch(f"/api/drift/events/{EVENT}", json={"status": "waived"})

    assert response.status_code == 200, response.text
    entry = audits[-1]
    assert entry["action"] == "drift.event.waived"
    assert entry["resource_type"] == "drift_event"
    assert entry["resource_id"] == EVENT
    assert entry["details"]["previous_status"] == "open"


def test_unexpired_waiver_reads_as_effectively_waived(client: TestClient, drift_adapter: FakeDriftAdapter):
    drift_adapter.seed_event(status="waived", waiver_expires_at=_in_the_future(hours=4))

    body = client.get(f"/api/drift/events/{EVENT}").json()

    assert body["effective_status"] == "waived"


def test_expired_waiver_resurfaces_as_open_on_read_and_in_lists(
    client: TestClient, drift_adapter: FakeDriftAdapter
):
    # BASE_TIME (2026-03-01) is far in the past: read-time arithmetic revives it.
    drift_adapter.seed_event(status="waived", waiver_expires_at=BASE_TIME)

    single = client.get(f"/api/drift/events/{EVENT}").json()
    listed = client.get("/api/drift/events").json()["items"]

    assert single["effective_status"] == "open"
    assert [item["effective_status"] for item in listed] == ["open"]
    # The stored row is untouched: effective-status derivation never mutates.
    assert drift_adapter.events[EVENT]["status"] == "waived"


def test_waiver_without_expiry_stays_waived_forever(client: TestClient, drift_adapter: FakeDriftAdapter):
    drift_adapter.seed_event(status="waived", waiver_expires_at=None)

    body = client.get(f"/api/drift/events/{EVENT}").json()

    assert body["status"] == "waived"
    assert body["effective_status"] == "waived"
    assert body["waiver_expires_at"] is None


def test_dismiss_nulls_the_expiry_and_audits(client: TestClient, drift_adapter: FakeDriftAdapter, audits):
    drift_adapter.seed_event(
        status="waived", waiver_expires_at=_in_the_future(hours=4),
    )

    response = client.patch(
        f"/api/drift/events/{EVENT}",
        json={"status": "dismissed", "justification": "not our resource"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "dismissed"
    assert body["waiver_expires_at"] is None
    assert audits[-1]["action"] == "drift.event.dismissed"
    assert audits[-1]["details"]["justification"] == "not our resource"


def test_second_act_on_a_dismissed_event_conflicts(client: TestClient, drift_adapter: FakeDriftAdapter):
    drift_adapter.seed_event(status="dismissed")

    response = client.patch(f"/api/drift/events/{EVENT}", json={"status": "waived"})

    assert response.status_code == 409
    assert _detail(response)["error"] == "DRIFT_EVENT_ALREADY_DISMISSED"


def test_acting_on_a_resolved_event_conflicts_via_the_existing_path(
    client: TestClient, drift_adapter: FakeDriftAdapter
):
    drift_adapter.seed_event(status="resolved")

    response = client.patch(f"/api/drift/events/{EVENT}", json={"status": "waived"})

    assert response.status_code == 409
    assert _detail(response)["error"] == "DRIFT_EVENT_ALREADY_RESOLVED"


def test_unknown_status_token_is_a_structured_422(client: TestClient, drift_adapter: FakeDriftAdapter):
    drift_adapter.seed_event()

    response = client.patch(f"/api/drift/events/{EVENT}", json={"status": "resolved"})

    assert response.status_code == 422
    detail = _detail(response)
    assert detail["code"] == "INVALID_EVENT_STATUS"
    assert detail["known_values"] == ["waived", "dismissed"]


def test_malformed_and_past_waiver_expiries_are_rejected(
    client: TestClient, drift_adapter: FakeDriftAdapter
):
    drift_adapter.seed_event()

    malformed = client.patch(
        f"/api/drift/events/{EVENT}", json={"status": "waived", "waiver_expiry": "next tuesday"}
    )
    assert malformed.status_code == 422
    assert _detail(malformed)["code"] == "INVALID_WAIVER_EXPIRY"

    past = client.patch(
        f"/api/drift/events/{EVENT}",
        json={"status": "waived", "waiver_expiry": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()},
    )
    assert past.status_code == 422
    assert _detail(past)["code"] == "WAIVER_EXPIRY_IN_PAST"


def test_oversized_justification_is_rejected(client: TestClient, drift_adapter: FakeDriftAdapter):
    drift_adapter.seed_event()

    response = client.patch(
        f"/api/drift/events/{EVENT}",
        json={"status": "waived", "justification": "x" * 2001},
    )

    assert response.status_code == 422
    detail = _detail(response)
    assert detail["code"] == "NOTE_TOO_LONG"
    assert detail["length"] == 2001


def test_waive_without_an_adapter_answers_503(drift_adapter: FakeDriftAdapter):
    client = TestClient(_build_app(None, FakeCmAdapter()))

    response = client.patch(f"/api/drift/events/{EVENT}", json={"status": "waived"})

    assert response.status_code == 503
    assert _detail(response)["error"] == "DATABASE_UNAVAILABLE"


def test_another_orgs_event_surfaces_as_404(drift_adapter: FakeDriftAdapter):
    drift_adapter.seed_event(event_id=EVENT, project_id=FOREIGN_PROJECT)

    client = TestClient(_build_app(drift_adapter, FakeCmAdapter()))
    response = client.patch(f"/api/drift/events/{EVENT}", json={"status": "waived"})

    assert response.status_code == 404
    assert _detail(response)["error"] == "DRIFT_EVENT_NOT_FOUND"


def test_rewaiving_replaces_the_justification_and_expiry(
    client: TestClient, drift_adapter: FakeDriftAdapter
):
    drift_adapter.seed_event(status="waived", waiver_expires_at=BASE_TIME)

    replacement = _in_the_future(hours=12)
    response = client.patch(
        f"/api/drift/events/{EVENT}",
        json={"status": "waived", "waiver_expiry": replacement.isoformat(), "justification": "second thought"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "waived"
    assert body["resolution_note"] == "second thought"
    assert body["waiver_expires_at"].startswith(replacement.isoformat()[:19])


# ---------------------------------------------------------------------------
# POST /api/cm/{project_id}/remediate
# ---------------------------------------------------------------------------


def test_remediate_happy_path_persists_and_dispatches(
    client: TestClient, cm_adapter: FakeCmAdapter, dispatches, audits
):
    cm_adapter.seed_event(source="ansible")
    cm_adapter.seed_binding(cm_type="ansible", name="a-web")

    response = client.post(f"/api/cm/{PROJECT}/remediate", json={"event_id": EVENT})

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["accepted"] is True
    assert body["event_id"] == EVENT
    run = body["run"]
    assert run["id"]
    stored = cm_adapter.runs[run["id"]]
    assert stored["kind"] == "converge"
    assert stored["mechanism"] == "drift_remediate"
    assert stored["status"] == "queued"
    assert dispatches == [("cm_converge", run["id"])]
    assert audits[-1]["action"] == "cm.remediate"
    assert audits[-1]["resource_type"] == "cm_run"


def test_remediate_forwards_limit_host_into_the_run_row(
    client: TestClient, cm_adapter: FakeCmAdapter, dispatches
):
    cm_adapter.seed_event(source="ansible")
    cm_adapter.seed_binding(cm_type="ansible")

    response = client.post(
        f"/api/cm/{PROJECT}/remediate", json={"event_id": EVENT, "limit_host": "web1"}
    )

    assert response.status_code == 202, response.text
    assert cm_adapter.run_inserts[-1]["target_host"] == "web1"
    assert cm_adapter.run_inserts[-1]["source_event_id"] == EVENT


def test_unsafe_limit_host_is_refused_before_any_dispatch(
    client: TestClient, cm_adapter: FakeCmAdapter, dispatches
):
    cm_adapter.seed_event(source="ansible")
    cm_adapter.seed_binding(cm_type="ansible")

    response = client.post(
        f"/api/cm/{PROJECT}/remediate", json={"event_id": EVENT, "limit_host": "web; rm -rf /"}
    )

    assert response.status_code == 422
    assert _detail(response)["code"] == "UNSAFE_TARGET_HOST"
    assert dispatches == []
    assert cm_adapter.run_inserts == []


def test_unknown_or_foreign_project_event_is_404(client: TestClient, cm_adapter: FakeCmAdapter):
    cm_adapter.seed_binding(cm_type="ansible")

    missing = client.post(f"/api/cm/{PROJECT}/remediate", json={"event_id": "evt-ghost"})
    assert missing.status_code == 404
    assert _detail(missing)["error"] == "DRIFT_EVENT_NOT_FOUND"

    cm_adapter.seed_event(event_id="evt-elsewhere", project_id=FOREIGN_PROJECT)
    elsewhere = client.post(f"/api/cm/{PROJECT}/remediate", json={"event_id": "evt-elsewhere"})
    assert elsewhere.status_code == 404
    assert _detail(elsewhere)["error"] == "DRIFT_EVENT_NOT_FOUND"


def test_no_enabled_bindings_is_a_structured_422(client: TestClient, cm_adapter: FakeCmAdapter):
    cm_adapter.seed_event(source="ansible")
    cm_adapter.seed_binding(cm_type="ansible", enabled=False)

    response = client.post(f"/api/cm/{PROJECT}/remediate", json={"event_id": EVENT})

    assert response.status_code == 422
    assert _detail(response)["code"] == "CM_NO_ENABLED_BINDINGS"


def test_binding_is_chosen_by_the_events_source_tool(client: TestClient, cm_adapter: FakeCmAdapter, dispatches):
    cm_adapter.seed_event(source="chef")
    cm_adapter.seed_binding(binding_id="bind-ansible", cm_type="ansible", name="a-web")
    cm_adapter.seed_binding(binding_id="bind-chef", cm_type="chef", name="z-db")

    response = client.post(f"/api/cm/{PROJECT}/remediate", json={"event_id": EVENT})

    assert response.status_code == 202, response.text
    assert response.json()["run"]["binding_id"] == "bind-chef"


def test_single_binding_falls_back_when_types_do_not_match(
    client: TestClient, cm_adapter: FakeCmAdapter
):
    cm_adapter.seed_event(source="chef")
    cm_adapter.seed_binding(cm_type="ansible")

    response = client.post(f"/api/cm/{PROJECT}/remediate", json={"event_id": EVENT})

    assert response.status_code == 202, response.text
    assert response.json()["run"]["binding_id"] == "bind-ansible"


def test_ambiguous_binding_choice_is_refused(client: TestClient, cm_adapter: FakeCmAdapter, dispatches):
    cm_adapter.seed_event(source="tofu")
    cm_adapter.seed_binding(binding_id="bind-ansible", cm_type="ansible", name="a-web")
    cm_adapter.seed_binding(binding_id="bind-chef", cm_type="chef", name="z-db")

    response = client.post(f"/api/cm/{PROJECT}/remediate", json={"event_id": EVENT})

    assert response.status_code == 422
    detail = _detail(response)
    assert detail["code"] == "REMEDIATE_BINDING_UNRESOLVED"
    assert {candidate["id"] for candidate in detail["candidates"]} == {"bind-ansible", "bind-chef"}
    assert dispatches == []


def test_caller_without_manager_role_gets_403_and_nothing_dispatches(dispatches):
    adapter = FakeCmAdapter(manager=False)
    adapter.seed_event(source="ansible")
    adapter.seed_binding(cm_type="ansible")
    client = TestClient(_build_app(FakeDriftAdapter(), adapter))

    response = client.post(f"/api/cm/{PROJECT}/remediate", json={"event_id": EVENT})

    assert response.status_code == 403
    assert _detail(response)["error"] == "CM_MANAGER_REQUIRED"
    assert dispatches == []
    assert adapter.run_inserts == []


# ---------------------------------------------------------------------------
# services.cm_runner.filter_inventory_for_target
# ---------------------------------------------------------------------------


SAMPLE_INVENTORY = {
    "hosts": [
        {"hostname": "web1", "address": "10.0.0.5"},
        {"hostname": "web2", "address": "10.0.0.6"},
        {"hostname": "db1", "address": "10.0.0.9"},
    ],
}


def test_filter_matches_hostname_and_address_preserving_order():
    by_hostname = cm_runner.filter_inventory_for_target(SAMPLE_INVENTORY, "web2")
    by_address = cm_runner.filter_inventory_for_target(SAMPLE_INVENTORY, "10.0.0.9")

    assert [host["hostname"] for host in by_hostname] == ["web2"]
    assert [host["hostname"] for host in by_address] == ["db1"]


def test_filter_blank_target_returns_every_host_in_normalized_order():
    kept = cm_runner.filter_inventory_for_target(SAMPLE_INVENTORY, "   ")

    assert [host["hostname"] for host in kept] == ["web1", "web2", "db1"]


def test_filter_unknown_host_returns_nothing():
    assert cm_runner.filter_inventory_for_target(SAMPLE_INVENTORY, "nope") == []
