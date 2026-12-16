# SPDX-License-Identifier: MPL-2.0
"""F7.10 autonomy API + engine-service tests — no DB, no broker, no wall clock.

Doubling strategy cloned from ``tests/unit/test_approvals_api.py``: a MINIMAL
FastAPI app carrying ONLY :mod:`routers.autonomy` under the production mount
shape (``/api/remediation`` prefix inherited from its parent), with the auth
seam overridden and a positional-tuple fake speaking every statement the
router AND the engine issue. Unexpected SQL raises — a growing query must
fail loudly here, not pass vacuously.

The engine-service half drives :mod:`services.remediation.autonomy` directly
(the same fake), proving the earned-auto-approval path end to end: streak
accrual/reset, the structural/security hard floor, window deferral, gate
fail-closed behaviour, the race-guarded write and the audit-compensation
rule.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_autonomy_api.py -q
"""

import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import celery_worker  # noqa: E402
import routers.autonomy as autonomy_router_mod  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services.remediation import autonomy as eng  # noqa: E402

UTC = timezone.utc

OWNER = {"uid": "uid-owner", "email": "owner@example.com"}
ADMIN = {"uid": "uid-admin", "email": "admin@example.com"}
MEMBER = {"uid": "uid-member", "email": "member@example.com"}

PROJECT = "proj-1"

#: Wednesday noon UTC — INSIDE a Mon-Fri 09:00-17:00 window.
WEDNESDAY_NOON = datetime(2026, 12, 9, 10, 0, 0, tzinfo=UTC)
#: Saturday morning UTC — OUTSIDE it.
SATURDAY_MORNING = datetime(2026, 12, 12, 10, 0, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Double
# ---------------------------------------------------------------------------


def _columns_of(statement: str) -> tuple:
    body = statement[len("SELECT ") : statement.index(" FROM ")]
    return tuple(chunk.strip() for chunk in body.split(","))


class FakeAutonomyAdapter:
    """Positional-tuple fake covering every statement F7.10 issues."""

    def __init__(self, *, typed_audit: bool = True, audit_raises: bool = False) -> None:
        self.roster = [
            {"user_id": ADMIN["uid"], "role": "admin", "email": ADMIN["email"]},
            {"user_id": MEMBER["uid"], "role": "member", "email": MEMBER["email"]},
        ]
        self.typed_audit = typed_audit
        self.audit_raises = audit_raises
        self.settings: Dict[str, Dict[str, Any]] = {}
        self.whitelist: Dict[str, Dict[str, Any]] = {}
        self.streaks: Dict[tuple, Dict[str, Any]] = {}
        self.proposals: Dict[str, Dict[str, Any]] = {}
        self.gate_rows: List[Dict[str, Any]] = []
        self.windows: List[Dict[str, Any]] = []
        self.audit_entries: List[Dict[str, Any]] = []
        self.audit_sql_rows: List[Dict[str, Any]] = []
        self.calls: List[Dict[str, Any]] = []
        self._counter = 0

    # -- authorisation probes -------------------------------------------------
    async def get_project(self, uid: str, project_id: str) -> Optional[Dict[str, Any]]:
        if uid == OWNER["uid"]:
            return {"id": project_id, "owner": uid}
        return None

    async def list_team_members(self, uid: str, project_id: str) -> List[Dict[str, Any]]:
        return list(self.roster)

    # -- typed audit path -------------------------------------------------------
    async def create_audit_log(self, user_id: str, log: Dict[str, Any]) -> str:
        if self.audit_raises:
            raise RuntimeError("audit sink exploded")
        self._counter += 1
        entry_id = f"audit-{self._counter}"
        self.audit_entries.append({"id": entry_id, "user_id": user_id, **log})
        return entry_id

    # -- driver surface ----------------------------------------------------------
    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        self.calls.append({"sql": statement, "params": dict(params)})

        if statement.startswith("SELECT ") and "FROM autonomy_settings" in statement:
            row = self.settings.get(str(params.get("project_id")))
            return [] if row is None else [tuple(row.get(c) for c in _columns_of(statement))]
        if statement.startswith("INSERT INTO autonomy_settings"):
            self.settings[str(params["project_id"])] = dict(params)
            return []
        if statement.startswith("SELECT ") and "FROM remediation_whitelist" in statement:
            return self._select_whitelist(statement, params)
        if statement.startswith("INSERT INTO remediation_whitelist"):
            return self._insert_whitelist(params)
        if statement.startswith("DELETE FROM remediation_whitelist"):
            self.whitelist.pop(str(params.get("entry_id")), None)
            return []
        if statement.startswith("SELECT ") and "FROM remediation_class_streaks" in statement:
            return self._select_streaks(statement, params)
        if statement.startswith("INSERT INTO remediation_class_streaks"):
            key = (str(params["project_id"]), str(params["class_key"]))
            self.streaks[key] = dict(params)
            return []
        if statement.startswith("SELECT ") and "FROM remediation_proposals" in statement:
            return self._select_proposal(statement, params)
        if statement.startswith("UPDATE remediation_proposals SET class_key"):
            row = self.proposals.get(str(params.get("proposal_id")))
            if row is not None:
                row["class_key"] = params.get("class_key")
                row["class_category"] = params.get("class_category")
                row["updated_at"] = params.get("updated_at")
            return []
        if statement.startswith("UPDATE remediation_proposals SET status"):
            return self._update_decision(statement, params)
        if statement.startswith("SELECT gate, verdict, ran_at FROM gate_results"):
            rows = [g for g in self.gate_rows if str(g.get("proposal_id")) == str(params.get("proposal_id"))]
            rows.sort(key=lambda g: g.get("ran_at") or "")
            return [(g.get("gate"), g.get("verdict"), g.get("ran_at")) for g in rows]
        if statement.startswith("SELECT ") and "FROM change_windows" in statement:
            rows = [w for w in self.windows if str(w.get("project_id")) == str(params.get("project_id"))]
            if "enabled = TRUE" in statement:
                rows = [w for w in rows if w.get("enabled")]
            return [tuple(w.get(c) for c in _columns_of(statement)) for w in rows]
        if statement.startswith("INSERT INTO audit_logs"):
            self.audit_sql_rows.append(dict(params))
            return []
        raise AssertionError(f"unexpected SQL: {statement}")

    # -- table emulations ---------------------------------------------------------
    def _select_whitelist(self, statement: str, params: Dict[str, Any]) -> List[Any]:
        columns = _columns_of(statement)
        rows = list(self.whitelist.values())
        if "WHERE id =" in statement:
            row = self.whitelist.get(str(params.get("entry_id")))
            return [] if row is None else [tuple(row.get(c) for c in columns)]
        project = params.get("project_id")
        if project:
            rows = [r for r in rows if r.get("project_id") == project]
        class_key = params.get("class_key")
        if class_key is not None and "AND class_key =" in statement:
            rows = [r for r in rows if r.get("class_key") == class_key]
        rows.sort(key=lambda r: str(r.get("class_key")))
        return [tuple(r.get(c) for c in columns) for r in rows]

    def _insert_whitelist(self, params: Dict[str, Any]) -> List[Any]:
        entry_id = str(params["id"])
        clash = any(
            r.get("project_id") == params["project_id"] and r.get("class_key") == params["class_key"]
            for r in self.whitelist.values()
        )
        if clash:
            # Emulate the UNIQUE index (uq_remediation_whitelist_project_class).
            raise Exception('duplicate key value violates unique constraint "uq_remediation_whitelist_project_class"')
        self.whitelist[entry_id] = dict(params)
        return []

    def _select_streaks(self, statement: str, params: Dict[str, Any]) -> List[Any]:
        columns = _columns_of(statement)
        rows = [s for s in self.streaks.values() if str(s.get("project_id")) == str(params.get("project_id"))]
        if params.get("class_key") is not None:
            rows = [s for s in rows if s.get("class_key") == params.get("class_key")]
        rows.sort(key=lambda s: str(s.get("class_key")))
        return [tuple(s.get(c) for c in columns) for s in rows]

    def _select_proposal(self, statement: str, params: Dict[str, Any]) -> List[Any]:
        columns = _columns_of(statement)
        row = self.proposals.get(str(params.get("proposal_id")))
        return [] if row is None else [tuple(row.get(c) for c in columns)]

    def _update_decision(self, statement: str, params: Dict[str, Any]) -> List[Any]:
        row = self.proposals.get(str(params.get("id")))
        if row is None:
            return []
        if "approved_by = NULL" in statement:
            # Compensating revert: UNCONDITIONAL by design.
            row["status"] = params.get("status")
            row["approved_by"] = None
            row["approved_at"] = None
            row["window_ok"] = None
            row["updated_at"] = params.get("updated_at")
            return []
        # The race-guarded decision write: status precondition.
        if str(row.get("status")) not in ("drafted", "gated"):
            return []
        row["status"] = params.get("status")
        row["approved_by"] = params.get("approved_by")
        row["approved_at"] = params.get("approved_at")
        row["window_ok"] = params.get("window_ok")
        row["updated_at"] = params.get("updated_at")
        return []

    # -- seeding helpers -----------------------------------------------------------
    def seed_proposal(
        self,
        proposal_id: str = "prop-1",
        *,
        status: str = "gated",
        class_key: Optional[str] = "tag-drift",
        class_category: Optional[str] = "cosmetic",
        titled: bool = True,
    ) -> Dict[str, Any]:
        row = {
            "id": proposal_id,
            "project_id": PROJECT,
            "status": status,
            "class_key": class_key,
            "class_category": class_category,
            "title": "Align tags with code" if titled else None,
            "summary": None,
            "diff_unified": "--- a/main.tf\n+++ b/main.tf" if titled else None,
            "approved_by": None,
            "approved_at": None,
            "window_ok": None,
            "updated_at": None,
        }
        self.proposals[proposal_id] = row
        return row

    def seed_gates(self, proposal_id: str, verdicts: Dict[str, str]) -> None:
        for index, (gate, verdict) in enumerate(sorted(verdicts.items())):
            self.gate_rows.append(
                {"proposal_id": proposal_id, "gate": gate, "verdict": verdict, "ran_at": f"t{index:02d}"}
            )

    def seed_weekday_window(self) -> None:
        self.windows.append(
            {
                "id": "win-1",
                "project_id": PROJECT,
                "label": "Weekdays",
                "schedule_type": "interval",
                "days_json": "[1, 2, 3, 4, 5]",
                "start_time": "09:00",
                "end_time": "17:00",
                "cron_expr": None,
                "duration_minutes": 120,
                "timezone": "UTC",
                "emergency_roles_json": "[]",
                "enabled": True,
                "created_at": datetime(2026, 12, 1, tzinfo=UTC),
                "created_by": OWNER["uid"],
            }
        )


# ---------------------------------------------------------------------------
# App/client factory
# ---------------------------------------------------------------------------


def build_client(adapter: Any, user: Dict[str, Any]) -> TestClient:
    app = FastAPI()
    # Replicate the PRODUCTION mount: routers.autonomy carries relative paths
    # and inherits /api/remediation from routers.remediation.
    parent = APIRouter(prefix="/api/remediation")
    parent.include_router(autonomy_router_mod.router)
    app.include_router(parent)
    app.dependency_overrides[verify_access_token] = lambda: dict(user)
    app.dependency_overrides[autonomy_router_mod.get_autonomy_adapter] = lambda: adapter
    return TestClient(app, raise_server_exceptions=False)


def run(coro):
    return asyncio.run(coro)


@pytest.fixture()
def adapter():
    return FakeAutonomyAdapter()


# ---------------------------------------------------------------------------
# Availability
# ---------------------------------------------------------------------------


def test_reads_without_database_are_503():
    client = build_client(None, OWNER)
    response = client.get("/api/remediation/autonomy", params={"project_id": PROJECT})
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "DATABASE_UNAVAILABLE"


# ---------------------------------------------------------------------------
# GET /autonomy — the default dial
# ---------------------------------------------------------------------------


def test_get_autonomy_defaults_to_level_zero_report_only(adapter):
    client = build_client(adapter, MEMBER)
    response = client.get("/api/remediation/autonomy", params={"project_id": PROJECT})
    assert response.status_code == 200
    body = response.json()
    assert body["settings"]["configured"] is False
    assert body["settings"]["level"] == 0
    assert body["settings"]["level_name"] == "report_only"
    assert body["settings"]["auto_after_n_approvals"] == eng.DEFAULT_THRESHOLD
    assert body["items"] == []
    assert body["streaks"] == []


def test_get_autonomy_requires_project_id(adapter):
    client = build_client(adapter, MEMBER)
    response = client.get("/api/remediation/autonomy")
    assert response.status_code == 422  # FastAPI query validation


# ---------------------------------------------------------------------------
# PUT /autonomy — the dial
# ---------------------------------------------------------------------------


def test_put_autonomy_by_member_is_403(adapter):
    client = build_client(adapter, MEMBER)
    response = client.put("/api/remediation/autonomy", json={"project_id": PROJECT, "level": 2})
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "REMEDIATION_MANAGER_REQUIRED"


def test_put_autonomy_by_owner_persists_and_audits(adapter):
    client = build_client(adapter, OWNER)
    response = client.put(
        "/api/remediation/autonomy",
        json={"project_id": PROJECT, "level": 2, "auto_after_n_approvals": 4},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["item"]["level"] == 2
    assert body["item"]["level_name"] == "auto_whitelisted"
    assert body["item"]["auto_after_n_approvals"] == 4
    assert body["descriptor"]["auto_eligible_categories"] == ["cosmetic"]
    assert adapter.settings[PROJECT]["level"] == 2
    assert len(adapter.audit_entries) == 1
    assert adapter.audit_entries[0]["action"] == eng.ACTION_AUTONOMY_UPDATED


def test_put_autonomy_rejects_bad_level_and_threshold(adapter):
    client = build_client(adapter, OWNER)
    bad_level = client.put("/api/remediation/autonomy", json={"project_id": PROJECT, "level": 4})
    assert bad_level.status_code == 422
    assert bad_level.json()["detail"]["code"] == "AUTONOMY_VALIDATION"
    bad_threshold = client.put(
        "/api/remediation/autonomy", json={"project_id": PROJECT, "level": 2, "auto_after_n_approvals": 0}
    )
    assert bad_threshold.status_code == 422


def test_put_then_get_round_trip(adapter):
    client = build_client(adapter, ADMIN)
    client.put("/api/remediation/autonomy", json={"project_id": PROJECT, "level": 3})
    response = client.get("/api/remediation/autonomy", params={"project_id": PROJECT})
    settings = response.json()["settings"]
    assert settings["configured"] is True
    assert settings["level"] == 3
    assert settings["level_name"] == "guarded_auto"


# ---------------------------------------------------------------------------
# Whitelist CRUD
# ---------------------------------------------------------------------------


def _wl_body(**overrides: Any) -> Dict[str, Any]:
    body = {"project_id": PROJECT, "class_key": "tag-drift", "category": "cosmetic"}
    body.update(overrides)
    return body


def test_post_whitelist_by_member_is_403(adapter):
    client = build_client(adapter, MEMBER)
    response = client.post("/api/remediation/whitelist", json=_wl_body())
    assert response.status_code == 403


def test_post_whitelist_admits_and_flags_protected_categories(adapter):
    client = build_client(adapter, OWNER)
    okay = client.post("/api/remediation/whitelist", json=_wl_body())
    assert okay.status_code == 201
    assert okay.json()["item"]["auto_eligible"] is True

    protected = client.post(
        "/api/remediation/whitelist", json=_wl_body(class_key="sg-open", category="security")
    )
    assert protected.status_code == 201
    # Accepted for inventory, but the UI is told the truth at admit time.
    assert protected.json()["item"]["auto_eligible"] is False


def test_post_whitelist_duplicate_is_409(adapter):
    client = build_client(adapter, OWNER)
    assert client.post("/api/remediation/whitelist", json=_wl_body()).status_code == 201
    second = client.post("/api/remediation/whitelist", json=_wl_body())
    assert second.status_code == 409
    assert second.json()["detail"]["code"] == "WHITELIST_DUPLICATE"


def test_post_whitelist_validation(adapter):
    client = build_client(adapter, OWNER)
    bad_category = client.post("/api/remediation/whitelist", json=_wl_body(category="chaotic"))
    assert bad_category.status_code == 422
    empty_key = client.post("/api/remediation/whitelist", json=_wl_body(class_key="  "))
    assert empty_key.status_code == 422


def test_delete_whitelist_missing_is_404(adapter):
    client = build_client(adapter, OWNER)
    response = client.delete("/api/remediation/whitelist/nope", params={"project_id": PROJECT})
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "WHITELIST_ENTRY_NOT_FOUND"


def test_delete_whitelist_revokes_and_audits(adapter):
    client = build_client(adapter, OWNER)
    created = client.post("/api/remediation/whitelist", json=_wl_body()).json()["item"]
    response = client.delete(
        f"/api/remediation/whitelist/{created['id']}", params={"project_id": PROJECT}
    )
    assert response.status_code == 200
    assert response.json() == {"deleted": created["id"]}
    assert adapter.whitelist == {}
    removals = [e for e in adapter.audit_entries if e["action"] == eng.ACTION_WHITELIST_ENTRY_REMOVED]
    assert len(removals) == 1


# ---------------------------------------------------------------------------
# POST /proposals/{id}/classify
# ---------------------------------------------------------------------------


def test_classify_unknown_proposal_is_404(adapter):
    client = build_client(adapter, OWNER)
    response = client.post("/api/remediation/proposals/ghost/classify", json={"class_key": "tag-drift"})
    assert response.status_code == 404


def test_classify_by_member_is_403(adapter):
    adapter.seed_proposal()
    client = build_client(adapter, MEMBER)
    response = client.post("/api/remediation/proposals/prop-1/classify", json={"class_key": "tag-drift"})
    assert response.status_code == 403


def test_classify_snapshots_live_whitelist_category(adapter):
    adapter.seed_proposal(class_key=None, class_category=None)
    run(eng.add_whitelist_entry(adapter, PROJECT, class_key="tag-drift", category="cosmetic", user_id=OWNER["uid"]))
    client = build_client(adapter, OWNER)
    response = client.post("/api/remediation/proposals/prop-1/classify", json={"class_key": "tag-drift"})
    assert response.status_code == 200
    item = response.json()["item"]
    assert item["classified"] is True
    assert item["class_category"] == "cosmetic"
    assert item["whitelisted"] is True
    assert adapter.proposals["prop-1"]["class_key"] == "tag-drift"


def test_classify_unlisted_class_stays_auto_ineligible(adapter):
    adapter.seed_proposal(class_key=None, class_category=None)
    client = build_client(adapter, OWNER)
    response = client.post("/api/remediation/proposals/prop-1/classify", json={"class_key": "mystery"})
    assert response.status_code == 200
    item = response.json()["item"]
    assert item["class_category"] is None
    assert item["whitelisted"] is False


# ---------------------------------------------------------------------------
# Engine service — streak bookkeeping
# ---------------------------------------------------------------------------


def test_record_human_decision_accrues_and_reset(adapter):
    run(eng.record_human_decision(adapter, PROJECT, "tag-drift", approved=True))
    run(eng.record_human_decision(adapter, PROJECT, "tag-drift", approved=True))
    streak = run(eng.fetch_streak(adapter, PROJECT, "tag-drift"))
    assert streak["consecutive_approvals"] == 2
    assert streak["total_approvals"] == 2

    run(eng.record_human_decision(adapter, PROJECT, "tag-drift", approved=False))
    streak = run(eng.fetch_streak(adapter, PROJECT, "tag-drift"))
    assert streak["consecutive_approvals"] == 0  # trust is RE-EARNED
    assert streak["total_rejections"] == 1
    assert streak["total_approvals"] == 2  # lifetime counters survive


def test_record_auto_approval_never_inflates_the_streak(adapter):
    run(eng.record_human_decision(adapter, PROJECT, "tag-drift", approved=True))
    run(eng.record_auto_approval(adapter, PROJECT, "tag-drift"))
    streak = run(eng.fetch_streak(adapter, PROJECT, "tag-drift"))
    assert streak["consecutive_approvals"] == 1
    assert streak["total_auto_approvals"] == 1


def test_hook_skips_unclassified_proposals(adapter):
    adapter.seed_proposal(class_key=None)
    outcome = run(eng.record_human_decision_for_proposal(adapter, "prop-1", approved=True))
    assert outcome == {"recorded": False, "reason": "unclassified"}
    assert adapter.streaks == {}


# ---------------------------------------------------------------------------
# Engine — the earned auto-approval path
# ---------------------------------------------------------------------------


def _seed_eligible(adapter: FakeAutonomyAdapter, *, level: int = 2, streak: int = 3) -> None:
    run(eng.save_settings(adapter, PROJECT, level=level, auto_after_n_approvals=3, user_id=OWNER["uid"]))
    run(eng.add_whitelist_entry(adapter, PROJECT, class_key="tag-drift", category="cosmetic", user_id=OWNER["uid"]))
    adapter.seed_proposal()
    adapter.seed_gates("prop-1", {"g1": "pass", "g2": "pass", "g3": "pass"})
    run(eng.record_human_decision(adapter, PROJECT, "tag-drift", approved=True))
    run(eng.record_human_decision(adapter, PROJECT, "tag-drift", approved=True))
    run(eng.record_human_decision(adapter, PROJECT, "tag-drift", approved=True))
    assert streak == 3  # documentary: the fixture seeds exactly N approvals


@pytest.fixture(autouse=True)
def apply_enqueues(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """B-1 (kanban t_a741618b): keep unit runs broker-free.

    ``maybe_auto_approve`` best-effort enqueues the approved proposal to
    ``celery_worker.remediation_apply``; recording instead of publishing keeps
    every existing and new test hermetic AND lets them assert exactly which
    proposals were handed to the executor.
    """
    recorded: List[str] = []
    monkeypatch.setattr(
        celery_worker.remediation_apply, "delay", lambda proposal_id: recorded.append(proposal_id)
    )
    return recorded


def test_engine_auto_approves_earned_cosmetic_proposal(adapter):
    _seed_eligible(adapter)
    descriptor = run(eng.maybe_auto_approve("prop-1", adapter=adapter, now=WEDNESDAY_NOON.replace(tzinfo=None)))
    assert descriptor["auto_approved"] is True
    row = adapter.proposals["prop-1"]
    assert row["status"] == "approved"
    assert row["approved_by"] == eng.AUTO_APPROVER_ID
    assert row["window_ok"] is True
    audits = [e for e in adapter.audit_entries if e["action"] == eng.ACTION_AUTO_APPROVED]
    assert len(audits) == 1
    assert audits[0]["details"]["class_key"] == "tag-drift"
    assert audits[0]["details"]["streak"] == 3
    # The streak itself is UNTOUCHED by the auto-approval; only the lifetime
    # auto-counter moved.
    streak = run(eng.fetch_streak(adapter, PROJECT, "tag-drift"))
    assert streak["consecutive_approvals"] == 3
    assert streak["total_auto_approvals"] == 1


def test_engine_defers_below_level_two(adapter):
    _seed_eligible(adapter, level=1)
    descriptor = run(eng.maybe_auto_approve("prop-1", adapter=adapter, now=WEDNESDAY_NOON.replace(tzinfo=None)))
    assert descriptor["auto_approved"] is False
    assert descriptor["reason"] == eng.REASON_LEVEL_BELOW_AUTO
    assert adapter.proposals["prop-1"]["status"] == "gated"


def test_engine_hard_floor_structural_and_security_at_every_level(adapter):
    for category in ("structural", "security"):
        fresh = FakeAutonomyAdapter()
        run(eng.save_settings(fresh, PROJECT, level=3, user_id=OWNER["uid"]))
        run(eng.add_whitelist_entry(fresh, PROJECT, class_key=f"class-{category}", category=category, user_id=OWNER["uid"]))
        fresh.seed_proposal(class_key=f"class-{category}", class_category=category)
        fresh.seed_gates("prop-1", {"g1": "pass"})
        for _ in range(5):
            run(eng.record_human_decision(fresh, PROJECT, f"class-{category}", approved=True))
        descriptor = run(eng.maybe_auto_approve("prop-1", adapter=fresh, now=WEDNESDAY_NOON.replace(tzinfo=None)))
        assert descriptor["auto_approved"] is False
        assert eng.REASON_CATEGORY_PROTECTED in descriptor["reasons"]
        assert fresh.proposals["prop-1"]["status"] == "gated"


def test_engine_operational_eligible_only_at_level_three(adapter):
    run(eng.save_settings(adapter, PROJECT, level=2, user_id=OWNER["uid"]))
    run(eng.add_whitelist_entry(adapter, PROJECT, class_key="instance-size", category="operational", user_id=OWNER["uid"]))
    adapter.seed_proposal(class_key="instance-size", class_category="operational")
    adapter.seed_gates("prop-1", {"g1": "pass"})
    for _ in range(3):
        run(eng.record_human_decision(adapter, PROJECT, "instance-size", approved=True))
    at_two = run(eng.maybe_auto_approve("prop-1", adapter=adapter, now=WEDNESDAY_NOON.replace(tzinfo=None)))
    assert at_two["auto_approved"] is False
    assert eng.REASON_CATEGORY_NOT_ELIGIBLE_FOR_LEVEL in at_two["reasons"]

    run(eng.save_settings(adapter, PROJECT, level=3, user_id=OWNER["uid"]))
    at_three = run(eng.maybe_auto_approve("prop-1", adapter=adapter, now=WEDNESDAY_NOON.replace(tzinfo=None)))
    assert at_three["auto_approved"] is True


def test_engine_defers_when_streak_short(adapter):
    _seed_eligible(adapter)
    run(eng.record_human_decision(adapter, PROJECT, "tag-drift", approved=False))  # reset!
    descriptor = run(eng.maybe_auto_approve("prop-1", adapter=adapter, now=WEDNESDAY_NOON.replace(tzinfo=None)))
    assert descriptor["auto_approved"] is False
    assert eng.REASON_STREAK_BELOW_THRESHOLD in descriptor["reasons"]


def test_engine_defers_outside_change_window(adapter):
    _seed_eligible(adapter)
    adapter.seed_weekday_window()
    descriptor = run(eng.maybe_auto_approve("prop-1", adapter=adapter, now=SATURDAY_MORNING.replace(tzinfo=None)))
    assert descriptor["auto_approved"] is False
    assert eng.REASON_WINDOW_CLOSED in descriptor["reasons"]
    # ...but INSIDE the same window the very same proposal sails through.
    inside = run(eng.maybe_auto_approve("prop-1", adapter=adapter, now=WEDNESDAY_NOON.replace(tzinfo=None)))
    assert inside["auto_approved"] is True


def test_auto_approval_enqueues_the_apply_for_eligible_proposals(adapter, apply_enqueues: List[str]):
    """The autonomy lane hands its OWN approvals to the executor - and only those."""
    _seed_eligible(adapter)

    descriptor = run(eng.maybe_auto_approve("prop-1", adapter=adapter, now=WEDNESDAY_NOON.replace(tzinfo=None)))

    assert descriptor["auto_approved"] is True
    assert descriptor["apply_queued"] is True, "the descriptor must disclose the hand-off"
    assert apply_enqueues == ["prop-1"]


def test_deferred_proposal_never_enqueues(adapter, apply_enqueues: List[str]):
    _seed_eligible(adapter, level=1)  # below the auto whitelist level -> deferred
    descriptor = run(eng.maybe_auto_approve("prop-1", adapter=adapter, now=WEDNESDAY_NOON.replace(tzinfo=None)))
    assert descriptor["auto_approved"] is False
    assert apply_enqueues == [], "a deferred proposal must never reach the executor"
    assert "apply_queued" not in descriptor, "disclosure only when a decision was made"


def test_structural_category_never_enqueues(adapter, apply_enqueues: List[str]):
    """PROTECTED categories can never reach the enqueue point, by construction."""
    run(eng.save_settings(adapter, PROJECT, level=3, user_id=OWNER["uid"]))
    run(eng.add_whitelist_entry(adapter, PROJECT, class_key="class-structural", category="structural", user_id=OWNER["uid"]))
    adapter.seed_proposal(class_key="class-structural", class_category="structural")
    adapter.seed_gates("prop-1", {"g1": "pass"})
    for _ in range(5):
        run(eng.record_human_decision(adapter, PROJECT, "class-structural", approved=True))

    descriptor = run(eng.maybe_auto_approve("prop-1", adapter=adapter, now=WEDNESDAY_NOON.replace(tzinfo=None)))

    assert descriptor["auto_approved"] is False
    assert apply_enqueues == []


def test_unclassified_proposal_never_enqueues(adapter, apply_enqueues: List[str]):
    adapter.seed_proposal(class_key=None, class_category=None)  # NO class -> ineligible
    descriptor = run(eng.maybe_auto_approve("prop-1", adapter=adapter, now=WEDNESDAY_NOON.replace(tzinfo=None)))
    assert descriptor["reason"] == "unclassified"
    assert apply_enqueues == []


def test_broker_fault_is_disclosed_not_raised(adapter, monkeypatch: pytest.MonkeyPatch):
    """A dead broker must not spoil the durable auto-approval; it gets DISCLOSED."""
    def exploding_delay(_proposal_id: str) -> None:
        raise RuntimeError("broker down")

    monkeypatch.setattr(celery_worker.remediation_apply, "delay", exploding_delay)
    _seed_eligible(adapter)

    descriptor = run(eng.maybe_auto_approve("prop-1", adapter=adapter, now=WEDNESDAY_NOON.replace(tzinfo=None)))

    assert descriptor["auto_approved"] is True, "the approval itself is durable"
    assert descriptor["apply_queued"] is False, "the missed enqueue is disclosed"
    assert adapter.proposals["prop-1"]["status"] == "approved"


def test_engine_fails_closed_on_failing_gates(adapter):
    _seed_eligible(adapter)
    adapter.gate_rows.append({"proposal_id": "prop-1", "gate": "g2", "verdict": "fail", "ran_at": "t99"})
    descriptor = run(eng.maybe_auto_approve("prop-1", adapter=adapter, now=WEDNESDAY_NOON.replace(tzinfo=None)))
    assert descriptor["auto_approved"] is False
    assert eng.REASON_GATES_FAILED in descriptor["reasons"]


def test_engine_defers_unclassified_and_undrafted(adapter):
    _seed_eligible(adapter)
    adapter.proposals["prop-1"]["class_key"] = None
    unclassified = run(eng.maybe_auto_approve("prop-1", adapter=adapter, now=WEDNESDAY_NOON.replace(tzinfo=None)))
    assert unclassified["reason"] == "unclassified"

    adapter.proposals["prop-1"]["class_key"] = "tag-drift"
    adapter.proposals["prop-1"]["title"] = None
    adapter.proposals["prop-1"]["diff_unified"] = None
    undrafted = run(eng.maybe_auto_approve("prop-1", adapter=adapter, now=WEDNESDAY_NOON.replace(tzinfo=None)))
    assert eng.REASON_UNDATED in undrafted["reasons"]


def test_engine_defers_non_decidable_status(adapter):
    _seed_eligible(adapter)
    adapter.proposals["prop-1"]["status"] = "applied"
    descriptor = run(eng.maybe_auto_approve("prop-1", adapter=adapter, now=WEDNESDAY_NOON.replace(tzinfo=None)))
    assert descriptor["reason"] == "status_not_decidable"


def test_engine_lost_race_leaves_the_winner_alone(adapter):
    _seed_eligible(adapter)
    # Somebody decided the proposal BETWEEN our read and our write: the
    # precondition UPDATE misses, the re-read shows 'approved' by a HUMAN
    # (approved_by != the engine's id), and the engine backs off without
    # auditing over them.
    original_query = adapter.execute_query
    original_command = adapter.execute_command

    def _flip_to_human(sql, params):
        statement = " ".join(sql.split())
        if (
            statement.startswith("UPDATE remediation_proposals SET status")
            and (params or {}).get("approved_by") == eng.AUTO_APPROVER_ID
        ):
            # Pretend the UPDATE missed: flip to a human decision instead.
            adapter.proposals["prop-1"]["status"] = "approved"
            adapter.proposals["prop-1"]["approved_by"] = "uid-owner"
            return []

    async def interleaved_query(sql, params=None):
        flipped = _flip_to_human(sql, params)
        return flipped if flipped is not None else await original_query(sql, params)

    async def interleaved_command(sql, params=None):
        flipped = _flip_to_human(sql, params)
        return flipped if flipped is not None else await original_command(sql, params)

    adapter.execute_query = interleaved_query
    adapter.execute_command = interleaved_command
    descriptor = run(eng.maybe_auto_approve("prop-1", adapter=adapter, now=WEDNESDAY_NOON.replace(tzinfo=None)))
    assert descriptor["auto_approved"] is False
    assert descriptor["reason"] == "lost_race"
    # The human's decision stands; the engine wrote NO audit over it.
    assert adapter.proposals["prop-1"]["approved_by"] == "uid-owner"
    assert not [e for e in adapter.audit_entries if e["action"] == eng.ACTION_AUTO_APPROVED]


def test_engine_compensates_when_audit_fails():
    broken = FakeAutonomyAdapter(typed_audit=True, audit_raises=True)
    _seed_eligible(broken)
    descriptor = run(eng.maybe_auto_approve("prop-1", adapter=broken, now=WEDNESDAY_NOON.replace(tzinfo=None)))
    assert descriptor["auto_approved"] is False
    assert descriptor["reason"] == "audit_failed_compensated"
    # The compensating revert put the proposal BACK to its prior status.
    assert broken.proposals["prop-1"]["status"] == "gated"
    assert broken.proposals["prop-1"]["approved_by"] is None


def test_engine_reports_missing_proposal_and_missing_db(adapter, monkeypatch):
    assert run(eng.maybe_auto_approve("", adapter=adapter))["reason"] == "no proposal_id supplied"
    assert run(eng.maybe_auto_approve("ghost", adapter=adapter))["reason"] == "proposal_not_found"
    # No adapter injectable AND no live db_provider => disclosed, never raised.
    monkeypatch.setattr(eng, "_current_adapter", lambda: None)
    descriptor = run(eng.maybe_auto_approve("prop-1"))
    assert descriptor["auto_approved"] is False
    assert descriptor["reason"] == "database unavailable in this process"