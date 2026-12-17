# SPDX-License-Identifier: MPL-2.0
"""F7.8 approval-flow router tests — no DB, no broker, no wall clock.

Doubling strategy cloned from ``tests/unit/test_remediation_api.py``: a MINIMAL
FastAPI app containing only :mod:`routers.approvals`, with three seams
neutralised — authentication (``verify_access_token`` override), the DB adapter
(``get_approvals_adapter`` override) and the clock (``approvals._utc_now``
monkeypatched to a frozen instant, because change-window enforcement is
wall-clock dependent BY DESIGN and a test that trusts the host clock is a test
that sometimes approves).

The fake speaks POSITIONAL tuples (the harder driver opinion) and stores every
table the flow touches: proposals (incl. ``requested_by``), gate_results,
change_windows, proposal_escalations and audit entries (both the typed
``create_audit_log`` path and the raw-SQL fallback). Unexpected SQL raises —
a router that grows a query must fail loudly here, not pass vacuously.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_approvals_api.py -q
"""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import celery_worker  # noqa: E402
from _row_shape_fakes import _Row  # noqa: E402 (tests/unit is on sys.path under pytest)
import routers.approvals as approvals  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402

UTC = timezone.utc

OWNER = {"uid": "uid-owner", "email": "owner@example.com", "role": "owner"}
ADMIN = {"uid": "uid-admin", "email": "admin@example.com", "role": "admin"}
MEMBER = {"uid": "uid-member", "email": "member@example.com", "role": "member"}
VIEWER = {"uid": "uid-viewer", "email": "viewer@example.com", "role": "viewer"}
RESPONDER = {"uid": "uid-responder", "email": "irc@example.com", "role": "incident-responder"}

PROJECT = "proj-1"
OTHER_USER = "uid-someone-else"

#: Wednesday 2026-12-09 10:00 UTC — INSIDE a Mon-Fri 09:00-17:00 window.
WEDNESDAY_NOON = datetime(2026, 12, 9, 10, 0, 0, tzinfo=UTC)
#: Saturday 2026-12-12 10:00 UTC — OUTSIDE it.
SATURDAY_MORNING = datetime(2026, 12, 12, 10, 0, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Double
# ---------------------------------------------------------------------------


class FakeApprovalsAdapter:
    """Positional-tuple fake covering every statement the approvals router issues."""

    def __init__(
        self,
        *,
        owner_uid: Optional[str] = OWNER["uid"],
        roster: Optional[List[Dict[str, Any]]] = None,
        audit_raises: bool = False,
        typed_audit: bool = True,
    ) -> None:
        self.owner_uid = owner_uid
        self.roster = roster if roster is not None else [
            {"user_id": ADMIN["uid"], "role": "admin", "email": ADMIN["email"]},
            {"user_id": MEMBER["uid"], "role": "member", "email": MEMBER["email"]},
            {"user_id": RESPONDER["uid"], "role": "incident-responder", "email": RESPONDER["email"]},
        ]
        self.audit_raises = audit_raises
        if not typed_audit:
            # Shadow the typed method so the router falls back to raw SQL.
            self.create_audit_log = None  # type: ignore[assignment]
        self.proposals: Dict[str, Dict[str, Any]] = {}
        self.gate_rows: List[Dict[str, Any]] = []
        self.windows: Dict[str, Dict[str, Any]] = {}
        self.escalations: Dict[str, Dict[str, Any]] = {}
        self.audit_entries: List[Dict[str, Any]] = []
        self.audit_sql_rows: List[Dict[str, Any]] = []
        self.calls: List[Dict[str, Any]] = []
        self._counter = 0

    # -- authorisation probes -------------------------------------------------
    async def get_project(self, uid: str, project_id: str) -> Optional[Dict[str, Any]]:
        if self.owner_uid and uid == self.owner_uid:
            return {"id": project_id, "owner": uid}
        return None

    async def list_team_members(self, uid: str, project_id: str) -> List[Dict[str, Any]]:
        return list(self.roster)

    # -- typed audit path ------------------------------------------------------
    async def create_audit_log(self, user_id: str, log: Dict[str, Any]) -> str:
        if self.audit_raises:
            raise RuntimeError("audit sink exploded")
        self._counter += 1
        entry_id = f"audit-{self._counter}"
        self.audit_entries.append({
            "id": entry_id,
            "user_id": user_id,
            # T14: the timeline endpoint orders by created_at — every entry
            # needs one. Seconds-apart stamps keep insertion order == time order.
            "created_at": WEDNESDAY_NOON + timedelta(seconds=self._counter),
            **log,
        })
        return entry_id

    # -- driver surface ---------------------------------------------------------
    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        self.calls.append({"sql": statement, "params": dict(params)})

        if statement.startswith("SELECT ") and "FROM remediation_proposals" in statement:
            return self._select_proposal(statement, params)
        if statement.startswith("UPDATE remediation_proposals SET status = %(status)s, approved_by = NULL"):
            # Compensating revert: UNCONDITIONAL by design (see _UPDATE_REVERT_SQL).
            row = self.proposals.get(str(params.get("id")))
            if row is None:
                return []
            row["status"] = params.get("status")
            row["approved_by"] = None
            row["approved_at"] = None
            row["window_ok"] = None
            row["updated_at"] = params.get("updated_at")
            return []
        if statement.startswith("UPDATE remediation_proposals"):
            return self._update_proposal(params)
        if statement.startswith("SELECT gate, verdict, ran_at FROM gate_results"):
            return self._select_gates(params)
        if statement.startswith("INSERT INTO change_windows"):
            return self._insert_window(params)
        if statement.startswith("SELECT ") and "FROM change_windows" in statement:
            return self._select_windows(statement, params)
        if statement.startswith("DELETE FROM change_windows"):
            return self._delete_window(params)
        if statement.startswith("INSERT INTO proposal_escalations"):
            return self._insert_escalation(params)
        if statement.startswith("SELECT ") and "FROM proposal_escalations" in statement:
            return self._select_escalations(statement, params)
        if statement.startswith("UPDATE proposal_escalations"):
            return self._update_escalation(params)
        if statement.startswith("SELECT ") and "FROM audit_logs" in statement:
            return self._select_audit_logs(statement, params)
        if statement.startswith("INSERT INTO audit_logs"):
            self.audit_sql_rows.append({
                "user_id": params.get("user_id"),
                "action": params.get("action"),
                "resource_type": params.get("resource_type"),
                "resource_id": params.get("resource_id"),
                "details": params.get("details"),
            })
            return []
        raise AssertionError(f"unexpected SQL: {statement}")

    # -- proposals ---------------------------------------------------------------
    def _select_proposal(self, statement: str, params: Dict[str, Any]) -> List[Any]:
        columns = _columns_of(statement)
        row = self.proposals.get(str(params.get("proposal_id")))
        if row is None:
            return []
        return [tuple(row.get(column) for column in columns)]

    def _update_proposal(self, params: Dict[str, Any]) -> List[Any]:
        row = self.proposals.get(str(params.get("id")))
        if row is None:
            return []
        # Emulate the WHERE precondition: only decidable statuses move.
        if str(row.get("status")) not in ("drafted", "gated"):
            return []
        row["status"] = params.get("status")
        row["approved_by"] = params.get("approved_by")
        row["approved_at"] = params.get("approved_at")
        row["window_ok"] = params.get("window_ok")
        row["updated_at"] = params.get("updated_at")
        return []

    def _select_gates(self, params: Dict[str, Any]) -> List[Any]:
        rows = [g for g in self.gate_rows if str(g.get("proposal_id")) == str(params.get("proposal_id"))]
        rows.sort(key=lambda g: g.get("ran_at") or datetime.min.replace(tzinfo=UTC))
        return [(g.get("gate"), g.get("verdict"), g.get("ran_at")) for g in rows]

    # -- windows ------------------------------------------------------------------
    def _insert_window(self, params: Dict[str, Any]) -> List[Any]:
        self.windows[str(params["id"])] = dict(params)
        return []

    def _select_windows(self, statement: str, params: Dict[str, Any]) -> List[Any]:
        columns = _columns_of(statement)
        rows = list(self.windows.values())
        window_id = params.get("window_id")
        if window_id is not None and "WHERE id =" in statement:
            row = self.windows.get(str(window_id))
            return [] if row is None else [tuple(row.get(c) for c in columns)]
        project = params.get("project_id")
        if project:
            rows = [r for r in rows if r.get("project_id") == project]
        if "enabled = TRUE" in statement:
            rows = [r for r in rows if bool(r.get("enabled"))]
        rows.sort(key=lambda r: r.get("created_at") or datetime.min.replace(tzinfo=UTC))
        if "DESC" in statement:
            rows.reverse()
        limit = int(params.get("limit") or 50)
        return [tuple(r.get(c) for c in columns) for r in rows[:limit]]

    def _delete_window(self, params: Dict[str, Any]) -> List[Any]:
        self.windows.pop(str(params.get("window_id")), None)
        return []

    # -- escalations ----------------------------------------------------------------
    def _insert_escalation(self, params: Dict[str, Any]) -> List[Any]:
        self.escalations[str(params["id"])] = dict(params)
        return []

    def _select_escalations(self, statement: str, params: Dict[str, Any]) -> List[Any]:
        columns = _columns_of(statement)
        rows = list(self.escalations.values())
        if "WHERE id =" in statement:
            row = self.escalations.get(str(params.get("escalation_id")))
            return [] if row is None else [tuple(row.get(c) for c in columns)]
        proposal = params.get("proposal_id")
        if proposal:
            rows = [r for r in rows if r.get("proposal_id") == proposal]
        if "status = 'open'" in statement:
            rows = [r for r in rows if r.get("status") == "open"]
        contested = params.get("contested_action")
        if contested is not None and "contested_action =" in statement:
            rows = [r for r in rows if r.get("contested_action") == contested]
        project = params.get("project_id")
        if project:
            rows = [r for r in rows if r.get("project_id") == project]
        rows.sort(key=lambda r: r.get("created_at") or datetime.min.replace(tzinfo=UTC), reverse=True)
        limit = int(params.get("limit") or 50)
        return [tuple(r.get(c) for c in columns) for r in rows[:limit]]

    # -- audit trail (T14) -----------------------------------------------------
    def _select_audit_logs(self, statement: str, params: Dict[str, Any]) -> List[Any]:
        columns = _columns_of(statement)
        rows = [
            entry for entry in self.audit_entries
            if str(entry.get("resource_type")) == "remediation_proposal"
            and str(entry.get("resource_id")) == str(params.get("proposal_id"))
        ]
        rows.sort(key=lambda entry: entry.get("created_at") or datetime.min.replace(tzinfo=UTC))
        return [tuple(entry.get(column) for column in columns) for entry in rows]

    def _update_escalation(self, params: Dict[str, Any]) -> List[Any]:
        row = self.escalations.get(str(params.get("escalation_id")))
        if row is None or row.get("status") != "open":
            return []
        row["status"] = "resolved"
        row["resolved_at"] = params.get("resolved_at")
        row["resolved_by"] = params.get("resolved_by")
        row["resolution_note"] = params.get("resolution_note")
        return []

    # -- seeding -----------------------------------------------------------------------
    def seed_proposal(
        self,
        *,
        proposal_id: str = "prop-1",
        status: str = "drafted",
        requested_by: Optional[str] = OTHER_USER,
        created_by_agent: str = "remediation-agent",
    ) -> Dict[str, Any]:
        row = {
            "id": proposal_id,
            "project_id": PROJECT,
            "drift_event_id": None,
            "status": status,
            "title": "Converge SG ingress to code",
            "summary": "Removes 0.0.0.0/0 from the SSH rule.",
            "reasoning": None,
            "expected_outcome": None,
            "diff_unified": None,
            "diff_files_json": None,
            "blast_radius_json": None,
            "context_manifest_json": None,
            "draft_error": None,
            "created_by_agent": created_by_agent,
            "created_at": WEDNESDAY_NOON - timedelta(hours=2),
            "updated_at": None,
            "approved_by": None,
            "approved_at": None,
            "window_ok": None,
            "requested_by": requested_by,
        }
        self.proposals[proposal_id] = row
        return row

    def seed_gates(self, proposal_id: str, verdicts: Dict[str, str], *, base=None) -> None:
        base = base or (WEDNESDAY_NOON - timedelta(hours=1))
        for offset, (gate, verdict) in enumerate(sorted(verdicts.items())):
            self.gate_rows.append({
                "proposal_id": proposal_id,
                "gate": gate,
                "verdict": verdict,
                "ran_at": base + timedelta(minutes=offset),
            })

    def seed_window(
        self,
        *,
        window_id: str = "win-1",
        schedule_type: str = "interval",
        days_json: str = "[1, 2, 3, 4, 5]",
        start_time: str = "09:00",
        end_time: str = "17:00",
        cron_expr: Optional[str] = None,
        duration_minutes: int = 120,
        timezone_name: str = "UTC",
        emergency_roles: Optional[List[str]] = None,
        enabled: bool = True,
        project_id: str = PROJECT,
    ) -> Dict[str, Any]:
        row = {
            "id": window_id,
            "project_id": project_id,
            "label": "Business hours",
            "schedule_type": schedule_type,
            "days_json": days_json,
            "start_time": start_time,
            "end_time": end_time,
            "cron_expr": cron_expr,
            "duration_minutes": duration_minutes,
            "timezone": timezone_name,
            "emergency_roles_json": __import__("json").dumps(emergency_roles or []),
            "enabled": enabled,
            "created_at": WEDNESDAY_NOON - timedelta(days=1),
            "created_by": OWNER["uid"],
        }
        self.windows[window_id] = row
        return row


def _columns_of(select_statement: str) -> tuple:
    body = select_statement[len("SELECT "): select_statement.index(" FROM ")]
    return tuple(chunk.strip() for chunk in body.split(","))


# ---------------------------------------------------------------------------
# App/client factory
# ---------------------------------------------------------------------------


class _FrozenClock:
    """Mutable holder for the frozen instant; the fixture resets it per test."""

    now: datetime = WEDNESDAY_NOON


def build_client(adapter: Any, user: Dict[str, Any], *, now: datetime = WEDNESDAY_NOON) -> TestClient:
    app = FastAPI()
    # Replicate the PRODUCTION mount: routers.approvals carries relative paths
    # and inherits /api/remediation from its parent (routers.remediation does
    # the same include in production). Including it bare would test URLs the
    # platform never serves.
    parent = APIRouter(prefix="/api/remediation")
    parent.include_router(approvals.router)
    app.include_router(parent)
    app.dependency_overrides[verify_access_token] = lambda: dict(user)
    app.dependency_overrides[approvals.get_approvals_adapter] = lambda: adapter
    _FrozenClock.now = now
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture()
def freeze_clock(monkeypatch: pytest.MonkeyPatch):
    """Freeze the router's single clock seam at a KNOWN instant.

    Change-window enforcement is wall-clock dependent BY DESIGN, so every test
    that touches a window must go through this fixture — a test trusting the
    host clock is a test that sometimes approves.
    """
    _FrozenClock.now = WEDNESDAY_NOON
    monkeypatch.setattr(approvals, "_utc_now", lambda: _FrozenClock.now)
    return _FrozenClock


@pytest.fixture(autouse=True)
def apply_enqueues(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """B-1 (kanban t_a741618b): keep unit runs broker-free.

    ``approve_proposal`` best-effort enqueues the approved proposal to
    ``celery_worker.remediation_apply``. Recording instead of publishing keeps
    every test hermetic AND lets them assert exactly which proposals were handed
    to the executor (and - on the compensating path - that NONE were).
    """
    recorded: List[str] = []
    monkeypatch.setattr(
        celery_worker.remediation_apply, "delay", lambda proposal_id: recorded.append(proposal_id)
    )
    return recorded


def seed_ready(adapter: FakeApprovalsAdapter, *, requested_by: Optional[str] = OTHER_USER) -> Dict[str, Any]:
    """A proposal that satisfies every rule except the one under test."""
    row = adapter.seed_proposal(requested_by=requested_by)
    adapter.seed_gates(row["id"], {"g1": "pass", "g2": "pass", "g3": "pass"})
    return row


# ---------------------------------------------------------------------------
# Availability + existence
# ---------------------------------------------------------------------------


def test_approve_without_database_is_503(freeze_clock):
    client = build_client(None, OWNER)
    response = client.post("/api/remediation/proposals/whatever/approve", json={})
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "DATABASE_UNAVAILABLE"


def test_approve_missing_proposal_is_404(freeze_clock):
    adapter = FakeApprovalsAdapter()
    client = build_client(adapter, OWNER)
    response = client.post("/api/remediation/proposals/nope/approve", json={})
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "PROPOSAL_NOT_FOUND"


def test_approve_already_rejected_is_409(freeze_clock):
    adapter = FakeApprovalsAdapter()
    seed_ready(adapter)
    adapter.proposals["prop-1"]["status"] = "rejected"
    client = build_client(adapter, OWNER)
    response = client.post("/api/remediation/proposals/prop-1/approve", json={})
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "INVALID_TRANSITION"
    assert detail["current_status"] == "rejected"


# ---------------------------------------------------------------------------
# Standing + independence (rules 1 and the door)
# ---------------------------------------------------------------------------


def test_approve_by_viewer_is_403(freeze_clock):
    adapter = FakeApprovalsAdapter()
    seed_ready(adapter)
    client = build_client(adapter, VIEWER)
    response = client.post("/api/remediation/proposals/prop-1/approve", json={})
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "REMEDIATION_MANAGER_REQUIRED"
    assert adapter.proposals["prop-1"]["status"] == "drafted"  # nothing moved


def test_approve_self_approval_is_403_and_audited(freeze_clock):
    adapter = FakeApprovalsAdapter()
    seed_ready(adapter, requested_by=ADMIN["uid"])  # admin commissioned it
    client = build_client(adapter, ADMIN)
    response = client.post("/api/remediation/proposals/prop-1/approve", json={})
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "SELF_APPROVAL_FORBIDDEN"
    denials = [e for e in adapter.audit_entries if e["action"] == "remediation.decision.denied"]
    assert len(denials) == 1
    assert denials[0]["details"]["code"] == "SELF_APPROVAL_FORBIDDEN"
    assert adapter.proposals["prop-1"]["status"] == "drafted"


def test_approve_legacy_row_without_lineage_is_allowed_and_disclosed(freeze_clock):
    adapter = FakeApprovalsAdapter()
    seed_ready(adapter, requested_by=None)  # pre-migration row: independence unknowable
    adapter.seed_gates("prop-1", {"g1": "pass"})
    client = build_client(adapter, OWNER)
    response = client.post("/api/remediation/proposals/prop-1/approve", json={"comment": "ship it"})
    assert response.status_code == 200
    decision = response.json()["decision"]
    assert decision["independence_verified"] is False  # SAID, not assumed
    assert adapter.proposals["prop-1"]["status"] == "approved"


# ---------------------------------------------------------------------------
# Gates before humans (rule 2)
# ---------------------------------------------------------------------------


def test_approve_without_gate_results_is_409(freeze_clock):
    adapter = FakeApprovalsAdapter()
    adapter.seed_proposal()  # NO gate rows seeded
    client = build_client(adapter, OWNER)
    response = client.post("/api/remediation/proposals/prop-1/approve", json={})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "GATES_PENDING"


def test_approve_with_all_skipped_gates_is_409(freeze_clock):
    adapter = FakeApprovalsAdapter()
    adapter.seed_proposal()
    adapter.seed_gates("prop-1", {"g1": "skip", "g4": "skip"})
    client = build_client(adapter, OWNER)
    response = client.post("/api/remediation/proposals/prop-1/approve", json={})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "GATES_PENDING"


def test_approve_with_failed_gate_is_409(freeze_clock):
    adapter = FakeApprovalsAdapter()
    seed_ready(adapter)
    adapter.seed_gates("prop-1", {"g2": "fail"}, base=WEDNESDAY_NOON)  # later ran_at supersedes the pass
    client = build_client(adapter, OWNER)
    response = client.post("/api/remediation/proposals/prop-1/approve", json={})
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "GATES_FAILED"
    assert "g2" in detail["failed_gates"]
    assert adapter.proposals["prop-1"]["status"] == "drafted"
    assert any(e["action"] == "remediation.decision.denied" for e in adapter.audit_entries)


def test_approve_with_error_verdict_fails_closed(freeze_clock):
    adapter = FakeApprovalsAdapter()
    seed_ready(adapter)
    adapter.seed_gates("prop-1", {"g3": "error"}, base=WEDNESDAY_NOON)
    client = build_client(adapter, OWNER)
    response = client.post("/api/remediation/proposals/prop-1/approve", json={})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "GATES_FAILED"


def test_approve_latest_verdict_per_gate_wins(freeze_clock):
    adapter = FakeApprovalsAdapter()
    seed_ready(adapter)
    # g1 failed EARLY, then passed LATER — the latest verdict is what counts.
    adapter.seed_gates("prop-1", {"g1": "fail"}, base=WEDNESDAY_NOON - timedelta(hours=3))
    adapter.gate_rows.append({
        "proposal_id": "prop-1", "gate": "g1", "verdict": "pass",
        "ran_at": WEDNESDAY_NOON - timedelta(minutes=30),
    })
    client = build_client(adapter, OWNER)
    response = client.post("/api/remediation/proposals/prop-1/approve", json={})
    assert response.status_code == 200


# ---------------------------------------------------------------------------
# Change windows (rule 3)
# ---------------------------------------------------------------------------


def test_approve_unrestricted_project_has_window_ok_true(freeze_clock):
    adapter = FakeApprovalsAdapter()
    seed_ready(adapter)
    client = build_client(adapter, OWNER)
    response = client.post("/api/remediation/proposals/prop-1/approve", json={})
    assert response.status_code == 200
    decision = response.json()["decision"]
    assert decision["window_ok"] is True
    assert decision["emergency_override"] is False
    assert adapter.proposals["prop-1"]["window_ok"] is True


def test_approve_inside_window_passes(freeze_clock):
    adapter = FakeApprovalsAdapter()
    seed_ready(adapter)
    adapter.seed_window()  # Mon-Fri 09:00-17:00 UTC; clock is Wednesday noon
    client = build_client(adapter, OWNER)
    response = client.post("/api/remediation/proposals/prop-1/approve", json={})
    assert response.status_code == 200
    assert response.json()["decision"]["window_ok"] is True


def test_approve_outside_window_is_409_and_auto_escalates(freeze_clock):
    adapter = FakeApprovalsAdapter()
    seed_ready(adapter)
    adapter.seed_window(emergency_roles=["incident-responder"])
    client = build_client(adapter, OWNER, now=SATURDAY_MORNING)
    response = client.post("/api/remediation/proposals/prop-1/approve", json={})
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "CHANGE_WINDOW_CLOSED"
    assert detail["escalation_id"]  # the contest reached the ledger
    open_esc = [e for e in adapter.escalations.values() if e["status"] == "open"]
    assert len(open_esc) == 1
    assert open_esc[0]["contested_action"] == "approve.change_window_closed"
    assert adapter.proposals["prop-1"]["status"] == "drafted"  # denial moved nothing
    assert any(e["action"] == "remediation.decision.denied" for e in adapter.audit_entries)


def test_window_denial_escalation_is_deduped(freeze_clock):
    adapter = FakeApprovalsAdapter()
    seed_ready(adapter)
    adapter.seed_window()
    client = build_client(adapter, OWNER, now=SATURDAY_MORNING)
    first = client.post("/api/remediation/proposals/prop-1/approve", json={})
    second = client.post("/api/remediation/proposals/prop-1/approve", json={})
    assert first.status_code == second.status_code == 409
    assert len(adapter.escalations) == 1  # piled up nowhere
    assert first.json()["detail"]["escalation_id"] == second.json()["detail"]["escalation_id"]


def test_emergency_role_holder_can_approve_outside_window(freeze_clock):
    adapter = FakeApprovalsAdapter(roster=[
        {"user_id": RESPONDER["uid"], "role": "incident-responder", "email": RESPONDER["email"]},
    ])
    seed_ready(adapter)
    adapter.seed_window(emergency_roles=["Incident-Responder"])  # casing must not matter
    client = build_client(adapter, RESPONDER, now=SATURDAY_MORNING)
    response = client.post("/api/remediation/proposals/prop-1/approve", json={"comment": "P1 outage"})
    assert response.status_code == 200
    decision = response.json()["decision"]
    assert decision["window_ok"] is False
    assert decision["emergency_override"] is True
    assert adapter.proposals["prop-1"]["window_ok"] is False
    approved = [e for e in adapter.audit_entries if e["action"] == "remediation.proposal.approved"]
    assert approved and approved[0]["details"]["emergency_override"] is True


def test_plain_admin_still_locked_outside_window(freeze_clock):
    adapter = FakeApprovalsAdapter()
    seed_ready(adapter)
    adapter.seed_window(emergency_roles=["incident-responder"])
    client = build_client(adapter, ADMIN, now=SATURDAY_MORNING)
    response = client.post("/api/remediation/proposals/prop-1/approve", json={})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "CHANGE_WINDOW_CLOSED"


def test_cron_window_enforced_at_decision_time(freeze_clock):
    adapter = FakeApprovalsAdapter()
    seed_ready(adapter)
    # Weekday mornings 09:00 fire, 480min wide => inside Tue 09:00-16:59 only.
    adapter.seed_window(schedule_type="cron", cron_expr="0 9 * * 1-5", duration_minutes=480)
    late_monday = datetime(2026, 12, 7, 20, 0, 0, tzinfo=UTC)  # Monday evening
    client = build_client(adapter, OWNER, now=late_monday)
    response = client.post("/api/remediation/proposals/prop-1/approve", json={})
    assert response.status_code == 409
    tuesday_morning = datetime(2026, 12, 8, 10, 0, 0, tzinfo=UTC)  # Tuesday 10:00
    client2 = build_client(adapter, OWNER, now=tuesday_morning)
    response2 = client2.post("/api/remediation/proposals/prop-1/approve", json={})
    assert response2.status_code == 200
    assert response2.json()["decision"]["window_ok"] is True


# ---------------------------------------------------------------------------
# Audit integrity
# ---------------------------------------------------------------------------


def test_approved_decision_writes_audit_entry(freeze_clock):
    adapter = FakeApprovalsAdapter()
    seed_ready(adapter)
    client = build_client(adapter, OWNER)
    response = client.post("/api/remediation/proposals/prop-1/approve", json={"comment": "lgtm"})
    assert response.status_code == 200
    entries = [e for e in adapter.audit_entries if e["action"] == "remediation.proposal.approved"]
    assert len(entries) == 1
    details = entries[0]["details"]
    assert details["comment"] == "lgtm"
    assert details["window_ok"] is True
    assert details["project_id"] == PROJECT
    assert entries[0]["user_id"] == OWNER["uid"]


def test_audit_failure_compensates_the_approval(freeze_clock):
    adapter = FakeApprovalsAdapter(audit_raises=True)
    seed_ready(adapter)
    client = build_client(adapter, OWNER)
    response = client.post("/api/remediation/proposals/prop-1/approve", json={})
    assert response.status_code == 500
    assert response.json()["detail"]["code"] == "APPROVAL_AUDIT_FAILED"
    # The status write was REVERTED: no unaudited approval survives.
    assert adapter.proposals["prop-1"]["status"] == "drafted"
    assert adapter.proposals["prop-1"]["approved_by"] is None


def test_raw_audit_insert_is_the_fallback_path(freeze_clock):
    adapter = FakeApprovalsAdapter(typed_audit=False)
    seed_ready(adapter)
    client = build_client(adapter, OWNER)
    response = client.post("/api/remediation/proposals/prop-1/approve", json={})
    assert response.status_code == 200
    assert adapter.audit_entries == []  # typed path NOT used
    assert len(adapter.audit_sql_rows) == 1  # raw INSERT took it
    assert adapter.audit_sql_rows[0]["action"] == "remediation.proposal.approved"


# ---------------------------------------------------------------------------
# Reject
# ---------------------------------------------------------------------------


def test_reject_happy_path(freeze_clock):
    adapter = FakeApprovalsAdapter()
    seed_ready(adapter)
    client = build_client(adapter, ADMIN)
    response = client.post("/api/remediation/proposals/prop-1/reject", json={"reason": "wrong subnet"})
    assert response.status_code == 200
    assert adapter.proposals["prop-1"]["status"] == "rejected"
    entries = [e for e in adapter.audit_entries if e["action"] == "remediation.proposal.rejected"]
    assert len(entries) == 1
    assert entries[0]["details"]["reason"] == "wrong subnet"
    assert response.json()["decision"]["reason"] == "wrong subnet"


def test_reject_needs_no_independence_check(freeze_clock):
    # Withdrawal-by-rejection of one's OWN commissioned proposal stays allowed.
    adapter = FakeApprovalsAdapter()
    seed_ready(adapter, requested_by=ADMIN["uid"])
    client = build_client(adapter, ADMIN)
    response = client.post("/api/remediation/proposals/prop-1/reject", json={})
    assert response.status_code == 200


def test_reject_by_member_is_403(freeze_clock):
    adapter = FakeApprovalsAdapter()
    seed_ready(adapter)
    client = build_client(adapter, MEMBER)
    response = client.post("/api/remediation/proposals/prop-1/reject", json={})
    assert response.status_code == 403


# ---------------------------------------------------------------------------
# Escalation ledger
# ---------------------------------------------------------------------------


def test_requester_can_escalate_a_contested_rejection(freeze_clock):
    adapter = FakeApprovalsAdapter()
    row = adapter.seed_proposal(status="rejected", requested_by=MEMBER["uid"])
    client = build_client(adapter, MEMBER)
    response = client.post(f"/api/remediation/proposals/{row['id']}/escalate", json={"reason": "disagree"})
    assert response.status_code == 201
    escalation = response.json()["escalation"]
    assert escalation["status"] == "open"
    assert escalation["contested_action"] == "manual.contest"
    assert any(e["action"] == "remediation.escalation.raised" for e in adapter.audit_entries)


def test_second_manual_escalation_is_409(freeze_clock):
    adapter = FakeApprovalsAdapter()
    row = adapter.seed_proposal(requested_by=MEMBER["uid"])
    client = build_client(adapter, MEMBER)
    first = client.post(f"/api/remediation/proposals/{row['id']}/escalate", json={})
    assert first.status_code == 201
    second = client.post(f"/api/remediation/proposals/{row['id']}/escalate", json={})
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "ALREADY_ESCALATED"
    assert second.json()["detail"]["escalation_id"] == first.json()["escalation"]["id"]


def test_stranger_cannot_escalate(freeze_clock):
    adapter = FakeApprovalsAdapter()
    adapter.seed_proposal(requested_by=OTHER_USER)
    client = build_client(adapter, VIEWER)
    response = client.post("/api/remediation/proposals/prop-1/escalate", json={})
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "ESCALATION_STANDING_REQUIRED"


def test_resolve_closes_the_contest(freeze_clock):
    adapter = FakeApprovalsAdapter()
    row = adapter.seed_proposal(requested_by=MEMBER["uid"])
    client_member = build_client(adapter, MEMBER)
    raised = client_member.post(f"/api/remediation/proposals/{row['id']}/escalate", json={}).json()
    escalation_id = raised["escalation"]["id"]

    client_admin = build_client(adapter, ADMIN)
    response = client_admin.post(f"/api/remediation/escalations/{escalation_id}/resolve", json={"note": "talked it out"})
    assert response.status_code == 200
    resolved = response.json()["escalation"]
    assert resolved["status"] == "resolved"
    assert resolved["resolved_by"] == ADMIN["uid"]
    assert resolved["resolution_note"] == "talked it out"
    assert any(e["action"] == "remediation.escalation.resolved" for e in adapter.audit_entries)

    again = client_admin.post(f"/api/remediation/escalations/{escalation_id}/resolve", json={})
    assert again.status_code == 409
    assert again.json()["detail"]["code"] == "ALREADY_RESOLVED"


def test_resolving_somebody_elses_escalation_needs_management(freeze_clock):
    adapter = FakeApprovalsAdapter()
    row = adapter.seed_proposal(requested_by=MEMBER["uid"])
    client_member = build_client(adapter, MEMBER)
    raised = client_member.post(f"/api/remediation/proposals/{row['id']}/escalate", json={}).json()
    escalation_id = raised["escalation"]["id"]
    client_viewer = build_client(adapter, VIEWER)
    response = client_viewer.post(f"/api/remediation/escalations/{escalation_id}/resolve", json={})
    assert response.status_code == 403


# ---------------------------------------------------------------------------
# Change-window administration
# ---------------------------------------------------------------------------


def test_create_interval_window_201_and_audited(freeze_clock):
    adapter = FakeApprovalsAdapter()
    client = build_client(adapter, OWNER)
    response = client.post("/api/remediation/change-windows", json={
        "project_id": PROJECT, "label": "Weekday business hours",
        "schedule_type": "interval", "days": [1, 2, 3, 4, 5],
        "start": "09:00", "end": "17:00", "emergency_roles": ["Admin"],
    })
    assert response.status_code == 201
    item = response.json()["item"]
    assert item["schedule_type"] == "interval"
    assert item["schedule"]["days"] == [1, 2, 3, 4, 5]
    assert item["emergency_roles"] == ["admin"]  # canonicalised lowercase
    stored = list(adapter.windows.values())[0]
    assert stored["days_json"] == "[1, 2, 3, 4, 5]"
    assert any(e["action"] == "remediation.change_window.created" for e in adapter.audit_entries)


def test_create_window_validation(freeze_clock):
    adapter = FakeApprovalsAdapter()
    client = build_client(adapter, OWNER)
    missing_days = client.post("/api/remediation/change-windows", json={
        "project_id": PROJECT, "schedule_type": "interval", "start": "09:00", "end": "17:00",
    })
    assert missing_days.status_code == 422
    assert missing_days.json()["detail"]["code"] == "INVALID_SCHEDULE"

    bad_clock = client.post("/api/remediation/change-windows", json={
        "project_id": PROJECT, "schedule_type": "interval", "days": [1],
        "start": "25:00", "end": "17:00",
    })
    assert bad_clock.status_code == 422

    bad_tz = client.post("/api/remediation/change-windows", json={
        "project_id": PROJECT, "schedule_type": "interval", "days": [1],
        "start": "09:00", "end": "17:00", "timezone": "Gazorpazorp",
    })
    assert bad_tz.status_code == 422
    assert bad_tz.json()["detail"]["code"] == "INVALID_TIMEZONE"

    bad_cron = client.post("/api/remediation/change-windows", json={
        "project_id": PROJECT, "schedule_type": "cron", "cron_expr": "whenever",
    })
    assert bad_cron.status_code == 422
    assert bad_cron.json()["detail"]["code"] == "INVALID_SCHEDULE"

    zero_duration = client.post("/api/remediation/change-windows", json={
        "project_id": PROJECT, "schedule_type": "cron", "cron_expr": "0 9 * * *",
        "duration_minutes": 0,
    })
    assert zero_duration.status_code == 422


def test_create_window_requires_management(freeze_clock):
    adapter = FakeApprovalsAdapter()
    client = build_client(adapter, MEMBER)
    response = client.post("/api/remediation/change-windows", json={
        "project_id": PROJECT, "schedule_type": "interval", "days": [1],
        "start": "09:00", "end": "17:00",
    })
    assert response.status_code == 403


def test_list_and_delete_window(freeze_clock):
    adapter = FakeApprovalsAdapter()
    adapter.seed_window(window_id="win-x")
    client = build_client(adapter, VIEWER)  # reads are open to authenticated
    listing = client.get(f"/api/remediation/change-windows?project={PROJECT}")
    assert listing.status_code == 200
    assert len(listing.json()["items"]) == 1

    owner_client = build_client(adapter, OWNER)
    deleted = owner_client.delete("/api/remediation/change-windows/win-x")
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": "win-x"}
    assert adapter.windows == {}
    assert any(e["action"] == "remediation.change_window.deleted" for e in adapter.audit_entries)

    gone = owner_client.delete("/api/remediation/change-windows/win-x")
    assert gone.status_code == 404


# ---------------------------------------------------------------------------
# Approval context (the Proposal Card's feed)
# ---------------------------------------------------------------------------


def test_approval_context_aggregates_everything(freeze_clock):
    adapter = FakeApprovalsAdapter()
    seed_ready(adapter)
    adapter.seed_window(emergency_roles=["incident-responder"])
    # Plant an open escalation directly.
    adapter.escalations["esc-1"] = {
        "id": "esc-1", "proposal_id": "prop-1", "project_id": PROJECT,
        "raised_by": MEMBER["uid"], "reason": "why?", "contested_action": "manual.contest",
        "status": "open", "created_at": WEDNESDAY_NOON, "resolved_at": None,
        "resolved_by": None, "resolution_note": None,
    }
    client = build_client(adapter, VIEWER)
    response = client.get("/api/remediation/proposals/prop-1/approval-context")
    assert response.status_code == 200
    payload = response.json()
    assert payload["gates"]["latest_verdicts"] == {"g1": "pass", "g2": "pass", "g3": "pass"}
    assert payload["gates"]["blocking"] is False
    assert payload["change_windows"][0]["start"] == "09:00"  # display rule synthesized
    assert payload["emergency_roles"] == ["incident-responder"]
    assert payload["evaluation"]["configured"] is True
    assert payload["evaluation"]["in_window"] is True  # Wednesday noon
    assert len(payload["open_escalations"]) == 1
    assert payload["proposal"]["requested_by"] == OTHER_USER


def test_approval_context_flags_blocking_gates(freeze_clock):
    adapter = FakeApprovalsAdapter()
    seed_ready(adapter)
    adapter.seed_gates("prop-1", {"g2": "fail"}, base=WEDNESDAY_NOON)
    client = build_client(adapter, OWNER)
    payload = client.get("/api/remediation/proposals/prop-1/approval-context").json()
    assert payload["gates"]["blocking"] is True


# ---------------------------------------------------------------------------
# B-1: apply enqueue on approval (kanban t_a741618b)
# ---------------------------------------------------------------------------


def test_approve_happy_path_enqueues_the_apply(freeze_clock, apply_enqueues: List[str]):
    adapter = FakeApprovalsAdapter()
    seed_ready(adapter)
    client = build_client(adapter, OWNER)

    response = client.post("/api/remediation/proposals/prop-1/approve", json={})

    assert response.status_code == 200
    body = response.json()
    assert body["apply_queued"] is True, "the additive key discloses the hand-off"
    assert apply_enqueues == ["prop-1"]
    assert adapter.proposals["prop-1"]["status"] == "approved"


def test_audit_compensation_path_never_enqueues(freeze_clock, apply_enqueues: List[str]):
    """An UNAUDITED approval must never trigger execution."""
    adapter = FakeApprovalsAdapter(audit_raises=True)
    seed_ready(adapter)
    client = build_client(adapter, OWNER)

    response = client.post("/api/remediation/proposals/prop-1/approve", json={})

    assert response.status_code == 500
    assert response.json()["detail"]["code"] == "APPROVAL_AUDIT_FAILED"
    assert apply_enqueues == [], "the compensating revert raises BEFORE the enqueue"


def test_broker_fault_still_answers_200_with_apply_queued_false(freeze_clock, monkeypatch: pytest.MonkeyPatch):
    """The decision is durable; a missed enqueue is fail-closed and DISCLOSED."""
    def exploding_delay(_proposal_id: str) -> None:
        raise RuntimeError("broker down")

    monkeypatch.setattr(celery_worker.remediation_apply, "delay", exploding_delay)
    adapter = FakeApprovalsAdapter()
    seed_ready(adapter)
    client = build_client(adapter, OWNER)

    response = client.post("/api/remediation/proposals/prop-1/approve", json={})

    assert response.status_code == 200
    assert response.json()["apply_queued"] is False
    assert adapter.proposals["prop-1"]["status"] == "approved"


# ---------------------------------------------------------------------------
# T14 (kanban t_c9685858): Row-shape red/green — sqlalchemy hands back Rows
# ---------------------------------------------------------------------------


class RowShapeFakeApprovalsAdapter(FakeApprovalsAdapter):
    """The positional-tuple fake above, now answering in SHAPE OF THE LIVE DRIVER.

    WHY: the live 409 ``current_status=''`` was produced by ``sqlalchemy.engine.Row``
    objects falling through every rung of ``_row_map``'s ladder. Re-wrapping each
    tuple result as a ``_Row`` keyed by the statement's own column list reproduces
    that opinion; storage/authorisation logic stays the PARENT's byte-identical.
    """

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._rowify(await FakeApprovalsAdapter.execute_query(self, sql, params), sql)

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._rowify(await FakeApprovalsAdapter.execute_command(self, sql, params), sql)

    @staticmethod
    def _rowify(result: List[Any], sql: str) -> List[Any]:
        statement = " ".join(sql.split())
        converted: List[Any] = []
        for item in result:
            if isinstance(item, tuple):
                converted.append(_Row(dict(zip(_columns_of(statement), item))))
            else:
                # Non-row payloads (DML guards answer []) pass through untouched.
                converted.append(item)
        return converted


def test_row_map_reads_status_from_sqlalchemy_row():
    """A live-driver Row must yield field VALUES, not the all-None blank row."""
    record = approvals._row_map(
        _Row({"id": "prop-1", "status": "drafted"}),
        approvals._APPROVAL_PROPOSAL_COLUMNS,
    )
    assert record["status"] == "drafted", (
        "RowMapping is not a dict; a bare isinstance(mapping, dict) gate drops it"
    )


def test_approve_drafted_proposal_row_shape_proceeds(freeze_clock):
    """The live 409 regression: drafted + Rows must transition, not INVALID_TRANSITION."""
    adapter = RowShapeFakeApprovalsAdapter()
    seed_ready(adapter)
    client = build_client(adapter, OWNER)

    response = client.post("/api/remediation/proposals/prop-1/approve", json={})

    assert response.status_code != 409, response.json()
    assert response.status_code == 200, response.json()
    assert adapter.proposals["prop-1"]["status"] == "approved"


# ---------------------------------------------------------------------------
# T2: apply-retry — re-enqueue an approved proposal (no re-decision)
# ---------------------------------------------------------------------------


def test_apply_retry_without_database_is_503():
    client = build_client(None, OWNER)
    response = client.post("/api/remediation/proposals/whatever/apply-retry", json={})
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "DATABASE_UNAVAILABLE"


def test_apply_retry_missing_proposal_is_404():
    adapter = FakeApprovalsAdapter()
    client = build_client(adapter, OWNER)
    response = client.post("/api/remediation/proposals/nope/apply-retry", json={})
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "PROPOSAL_NOT_FOUND"


def test_apply_retry_by_viewer_is_403(apply_enqueues: List[str]):
    adapter = FakeApprovalsAdapter()
    adapter.seed_proposal(status="approved")
    client = build_client(adapter, VIEWER)
    response = client.post("/api/remediation/proposals/prop-1/apply-retry", json={})
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "REMEDIATION_MANAGER_REQUIRED"
    assert apply_enqueues == []
    assert adapter.proposals["prop-1"]["status"] == "approved"  # nothing moved


def test_apply_retry_non_manager_gets_403_before_status_disclosure():
    adapter = FakeApprovalsAdapter()
    adapter.seed_proposal()  # drafted
    client = build_client(adapter, VIEWER)
    response = client.post("/api/remediation/proposals/prop-1/apply-retry", json={})
    # Authz precedes the status check: a non-manager never sees current_status.
    assert response.status_code == 403
    detail = response.json()["detail"]
    assert detail["code"] == "REMEDIATION_MANAGER_REQUIRED"
    assert "current_status" not in detail


def test_apply_retry_approved_proposal_enqueues_and_returns_item(apply_enqueues: List[str]):
    adapter = FakeApprovalsAdapter()
    adapter.seed_proposal(status="approved")
    client = build_client(adapter, OWNER)

    response = client.post("/api/remediation/proposals/prop-1/apply-retry", json={})

    assert response.status_code == 200
    body = response.json()
    assert set(body.keys()) == {"item", "apply_queued"}
    assert body["apply_queued"] is True
    assert apply_enqueues == ["prop-1"]
    assert body["item"]["id"] == "prop-1"
    assert body["item"]["status"] == "approved"
    assert "requested_by" in body["item"]


def test_apply_retry_drafted_proposal_is_409(apply_enqueues: List[str]):
    adapter = FakeApprovalsAdapter()
    adapter.seed_proposal()  # drafted
    client = build_client(adapter, OWNER)
    response = client.post("/api/remediation/proposals/prop-1/apply-retry", json={})
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "INVALID_STATUS"
    assert detail["current_status"] == "drafted"
    assert detail["required_status"] == "approved"
    assert apply_enqueues == []


def test_apply_retry_applied_proposal_is_409(apply_enqueues: List[str]):
    adapter = FakeApprovalsAdapter()
    adapter.seed_proposal(status="applied")
    client = build_client(adapter, OWNER)
    response = client.post("/api/remediation/proposals/prop-1/apply-retry", json={})
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "INVALID_STATUS"
    assert detail["current_status"] == "applied"
    assert apply_enqueues == []


def test_apply_retry_broker_fault_answers_200_with_apply_queued_false(monkeypatch: pytest.MonkeyPatch):
    def exploding_delay(proposal_id: str):
        raise RuntimeError("broker down")

    monkeypatch.setattr(celery_worker.remediation_apply, "delay", exploding_delay)
    adapter = FakeApprovalsAdapter()
    adapter.seed_proposal(status="approved")
    client = build_client(adapter, OWNER)

    response = client.post("/api/remediation/proposals/prop-1/apply-retry", json={})

    assert response.status_code == 200
    body = response.json()
    assert body["apply_queued"] is False
    assert body["item"]["id"] == "prop-1"


# ---------------------------------------------------------------------------
# Proposal timeline (kanban T14)
# ---------------------------------------------------------------------------


def test_timeline_without_database_is_503(freeze_clock):
    client = build_client(None, OWNER)
    response = client.get("/api/remediation/proposals/whatever/timeline")
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "DATABASE_UNAVAILABLE"


def test_timeline_missing_proposal_is_404(freeze_clock):
    adapter = FakeApprovalsAdapter()
    client = build_client(adapter, OWNER)
    response = client.get("/api/remediation/proposals/nope/timeline")
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "PROPOSAL_NOT_FOUND"


def test_timeline_empty_for_proposal_without_audit_rows(freeze_clock):
    adapter = FakeApprovalsAdapter()
    adapter.seed_proposal()
    client = build_client(adapter, OWNER)
    response = client.get("/api/remediation/proposals/prop-1/timeline")
    assert response.status_code == 200
    assert response.json() == {"items": []}


def test_timeline_orders_and_scopes_audit_rows(freeze_clock):
    adapter = FakeApprovalsAdapter()
    adapter.seed_proposal()
    # Seeded OUT OF ORDER, plus two rows that must NOT come back: another
    # proposal's trail, and a non-proposal resource_type sharing the id.
    adapter.audit_entries.extend([
        {
            "id": "a2", "user_id": OWNER["uid"],
            "created_at": WEDNESDAY_NOON + timedelta(hours=1),
            "action": "remediation.proposal.applied",
            "resource_type": "remediation_proposal", "resource_id": "prop-1",
            "details": {"session_id": "sbx-1"},
        },
        {
            "id": "a1", "user_id": OTHER_USER,
            "created_at": WEDNESDAY_NOON,
            "action": "remediation.proposal.approved",
            "resource_type": "remediation_proposal", "resource_id": "prop-1",
            "details": {"comment": "lgtm"},
        },
        {
            "id": "a3", "user_id": OWNER["uid"],
            "created_at": WEDNESDAY_NOON + timedelta(hours=2),
            "action": "remediation.proposal.approved",
            "resource_type": "remediation_proposal", "resource_id": "prop-OTHER",
            "details": {},
        },
        {
            "id": "a4", "user_id": OWNER["uid"],
            "created_at": WEDNESDAY_NOON + timedelta(hours=3),
            "action": "login", "resource_type": "session", "resource_id": "prop-1",
            "details": {},
        },
    ])
    client = build_client(adapter, OWNER)
    response = client.get("/api/remediation/proposals/prop-1/timeline")
    assert response.status_code == 200
    items = response.json()["items"]
    assert [item["id"] for item in items] == ["a1", "a2"]  # ASC, scoped rows only
    assert items[0]["actor_user_id"] == OTHER_USER
    assert items[1]["details"] == {"session_id": "sbx-1"}  # JSON decoded, not str


def test_timeline_reflects_a_real_decision_flow(freeze_clock):
    adapter = FakeApprovalsAdapter()
    seed_ready(adapter)
    client = build_client(adapter, OWNER)
    approved = client.post("/api/remediation/proposals/prop-1/approve", json={})
    assert approved.status_code == 200

    response = client.get("/api/remediation/proposals/prop-1/timeline")
    assert response.status_code == 200
    items = response.json()["items"]
    assert len(items) == 1
    item = items[0]
    assert item["action"] == "remediation.proposal.approved"
    assert item["actor_user_id"] == OWNER["uid"]
    assert item["created_at"]  # ISO stamp present
    assert isinstance(item["details"], dict)


def test_timeline_is_readable_by_any_authenticated_caller(freeze_clock):
    # GET reads stay role-readable (routers/abilities.py ALL-GET exemption) —
    # same doctrine as approval-context: the history is not a secret.
    adapter = FakeApprovalsAdapter()
    adapter.seed_proposal()
    client = build_client(adapter, VIEWER)
    response = client.get("/api/remediation/proposals/prop-1/timeline")
    assert response.status_code == 200
