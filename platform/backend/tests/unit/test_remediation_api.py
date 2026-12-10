# SPDX-License-Identifier: MPL-2.0
"""F7.3 remediation-proposal API - router tests with no DB, no broker, no LLM.

Doubling strategy cloned from ``tests/unit/test_monitoring_api.py``: build a
MINIMAL FastAPI app containing only :mod:`routers.remediation`, then neutralise
its two seams:

  * authentication - ``app.dependency_overrides[verify_access_token]`` returns a
    canned user, so no Keycloak/JWT machinery enters a unit test;
  * the DB adapter - ``app.dependency_overrides[get_remediation_adapter]`` decides
    whether the process "has" a database. ``None`` exercises the honest 503 paths.

The THIRD seam is Celery: ``celery_worker.remediation_draft.delay`` is replaced by
a recorder, because a unit test that brokers a task would be testing Redis rather
than the router. Recording the argument (instead of firing it) is what lets these
tests assert the enqueue happened WITH THE RIGHT PROPOSAL ID.

The fake speaks POSITIONAL tuples and stores JSON columns as TEXT - the harder of
the two driver opinions, and therefore the one worth exercising.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_remediation_api.py -q
"""

import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import celery_worker  # noqa: E402
import routers.remediation as remediation  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402

OWNER = {"uid": "uid-owner", "email": "owner@example.com", "role": "owner"}
ADMIN = {"uid": "uid-admin", "email": "admin@example.com", "role": "admin"}
VIEWER = {"uid": "uid-viewer", "email": "viewer@example.com", "role": "viewer"}

PROJECT = "proj-1"
BASE_TIME = datetime(2026, 3, 1, 12, 0, 0)

#: The frozen frontend contract (platform/frontend/services/remediationService.ts,
#: interface RemediationProposal). Listed here INDEPENDENTLY of the router so a
#: rename on either side fails this test instead of silently drifting.
CONTRACT_KEYS = {
    "id",
    "project_id",
    "drift_event_id",
    "status",
    "title",
    "summary",
    "diff_files",
    "impacted_resources",
    "gates",
    "blast_radius",
    "rollback_plan",
    "change_windows",
    "emergency_roles",
    "created_by_agent",
    "created_at",
    "approved_by",
    "approved_at",
    "window_ok",
}

DETAIL_ONLY_KEYS = {
    "expected_outcome",
    "diff_unified",
    "reasoning",
    "context_manifest",
    "draft_error",
    "updated_at",
}


# ---------------------------------------------------------------------------
# Double
# ---------------------------------------------------------------------------


class FakeRemediationAdapter:
    """Enough SQL for ``remediation_proposals`` (+ the two RBAC probes).

    Statements are matched by prefix and every call recorded, so a test can prove
    WHICH branch ran and with what parameters. Unexpected SQL raises rather than
    returning something convenient: a router that grows a fourth query must fail
    loudly here instead of passing vacuously.
    """

    def __init__(
        self,
        *,
        owner_uid: Optional[str] = OWNER["uid"],
        roster: Optional[List[Dict[str, Any]]] = None,
        missing_table: bool = False,
    ) -> None:
        self.owner_uid = owner_uid
        self.roster = roster
        #: Emulates a fresh database: migration 023 not applied.
        self.missing_table = missing_table
        self.proposals: Dict[str, Dict[str, Any]] = {}
        self.audit_rows: List[Dict[str, Any]] = []
        self.calls: List[Dict[str, Any]] = []
        self._clock = BASE_TIME

    # -- authorisation probes used by _require_remediation_manager ----------
    async def get_project(self, uid: str, project_id: str) -> Optional[Dict[str, Any]]:
        if self.owner_uid and uid == self.owner_uid:
            return {"id": project_id, "owner": uid}
        return None

    async def list_team_members(self, uid: str, project_id: str) -> List[Dict[str, Any]]:
        if self.roster is None:
            return [{"user_id": "uid-somebody-else", "role": "viewer", "email": "x@example.com"}]
        return list(self.roster)

    # -- driver surface -----------------------------------------------------
    def _tick(self) -> datetime:
        self._clock += timedelta(minutes=1)
        return self._clock

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        self.calls.append({"sql": statement, "params": dict(params)})
        if self.missing_table and "remediation_proposals" in statement:
            raise RuntimeError('relation "remediation_proposals" does not exist')

        if statement.startswith("INSERT INTO remediation_proposals"):
            row = {
                "id": params["id"],
                "project_id": params["project_id"],
                "drift_event_id": params.get("drift_event_id"),
                "status": params.get("status") or "drafted",
                "title": params.get("title"),
                "summary": params.get("summary"),
                "reasoning": params.get("reasoning"),
                "expected_outcome": params.get("expected_outcome"),
                "diff_unified": params.get("diff_unified"),
                "diff_files_json": params.get("diff_files_json"),
                "blast_radius_json": params.get("blast_radius_json"),
                "context_manifest_json": params.get("context_manifest_json"),
                "draft_error": params.get("draft_error"),
                "created_by_agent": params.get("created_by_agent") or "remediation-agent",
                "created_at": params.get("created_at"),
                "updated_at": params.get("updated_at"),
                "approved_by": None,
                "approved_at": None,
                "window_ok": None,
            }
            self.proposals[row["id"]] = row
            return []

        if statement.startswith("SELECT ") and "FROM remediation_proposals" in statement:
            return self._select(statement, params)

        if statement.startswith("SELECT id, user_id, action") and "FROM audit_logs" in statement:
            return [[row[column] for column in (
                "id", "user_id", "action", "resource_type", "resource_id", "created_at"
            )] for row in self.audit_rows]

        raise AssertionError(f"unexpected SQL: {statement}")

    def _select(self, statement: str, params: Dict[str, Any]) -> List[List[Any]]:
        columns = tuple(
            chunk.strip()
            for chunk in statement[len("SELECT ") : statement.index(" FROM ")].split(",")
        )
        if "WHERE id = %(proposal_id)s" in statement:
            row = self.proposals.get(str(params.get("proposal_id")))
            return [] if row is None else [self._tuple(row, columns)]

        rows = list(self.proposals.values())
        project = params.get("project_id")
        if project:
            rows = [row for row in rows if row["project_id"] == project]
        status = params.get("status")
        if status:
            rows = [row for row in rows if row["status"] == status]
        rows.sort(key=lambda row: row.get("created_at") or BASE_TIME, reverse=True)
        limit = int(params.get("limit") or 50)
        return [self._tuple(row, columns) for row in rows[:limit]]

    def _tuple(self, row: Dict[str, Any], columns: tuple) -> tuple:
        return tuple(row.get(column) for column in columns)

    # -- inspection helpers -------------------------------------------------
    def statements(self) -> List[str]:
        return [call["sql"] for call in self.calls]

    def params_for(self, prefix: str) -> Dict[str, Any]:
        for call in self.calls:
            if call["sql"].startswith(prefix):
                return call["params"]
        raise AssertionError(f"no statement starting with {prefix!r} was issued")

    def seed_proposal(
        self,
        *,
        proposal_id: str = "prop-seed",
        project_id: str = PROJECT,
        status: str = "drafted",
        title: Optional[str] = None,
        summary: Optional[str] = None,
        diff_files_json: Any = None,
        blast_radius_json: Any = None,
        context_manifest_json: Any = None,
        draft_error: Any = None,
        created_at: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Plant a row WITHOUT going through HTTP (JSON columns stay TEXT)."""
        row = {
            "id": proposal_id,
            "project_id": project_id,
            "drift_event_id": None,
            "status": status,
            "title": title,
            "summary": summary,
            "reasoning": None,
            "expected_outcome": None,
            "diff_unified": None,
            "diff_files_json": diff_files_json,
            "blast_radius_json": blast_radius_json,
            "context_manifest_json": context_manifest_json,
            "draft_error": draft_error,
            "created_by_agent": "remediation-agent",
            "created_at": created_at or BASE_TIME,
            "updated_at": None,
            "approved_by": None,
            "approved_at": None,
            "window_ok": None,
        }
        self.proposals[proposal_id] = row
        return row


@pytest.fixture()
def delays(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """Capture enqueues instead of talking to a broker."""
    recorded: List[str] = []
    monkeypatch.setattr(
        celery_worker.remediation_draft, "delay", lambda proposal_id: recorded.append(proposal_id)
    )
    return recorded


def _build_app(adapter: Any, user: Optional[Dict[str, Any]] = None) -> FastAPI:
    app = FastAPI()
    app.include_router(remediation.router)
    app.dependency_overrides[verify_access_token] = lambda: dict(user or OWNER)
    app.dependency_overrides[remediation.get_remediation_adapter] = lambda: adapter
    return app


@pytest.fixture()
def adapter() -> FakeRemediationAdapter:
    return FakeRemediationAdapter()


@pytest.fixture()
def client(adapter: FakeRemediationAdapter, delays: List[str]) -> TestClient:
    return TestClient(_build_app(adapter))


# ---------------------------------------------------------------------------
# POST /api/remediation/proposals
# ---------------------------------------------------------------------------


def test_post_without_adapter_is_honest_503(delays: List[str]):
    """Rule 1: no store => no proposal, and no illusion that one was queued."""
    client = TestClient(_build_app(None))

    response = client.post("/api/remediation/proposals", json={"project_id": PROJECT})

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "DATABASE_UNAVAILABLE"
    assert delays == [], "nothing may be enqueued when nothing could be persisted"


def test_post_requires_a_project_id(adapter: FakeRemediationAdapter, delays: List[str]):
    client = TestClient(_build_app(adapter))

    response = client.post("/api/remediation/proposals", json={"project_id": "   "})

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "PROJECT_REQUIRED"
    assert adapter.proposals == {}


def test_post_as_non_manager_is_forbidden(adapter: FakeRemediationAdapter, delays: List[str]):
    """Authorization precedes mutation: a viewer learns nothing but 'no'."""
    client = TestClient(_build_app(adapter, user=VIEWER))

    response = client.post("/api/remediation/proposals", json={"project_id": PROJECT})

    assert response.status_code == 403, response.text
    assert response.json()["detail"]["code"] == "REMEDIATION_MANAGER_REQUIRED"
    assert adapter.proposals == {}
    assert delays == []


def test_post_inserts_an_unfinished_row_and_enqueues_it(
    adapter: FakeRemediationAdapter, delays: List[str]
):
    """The row exists, is visibly UNDONE, and the draft was queued with its id."""
    client = TestClient(_build_app(adapter))

    response = client.post(
        "/api/remediation/proposals",
        json={"project_id": PROJECT, "drift_event_id": "evt-9", "trigger": "sg drift"},
    )

    assert response.status_code == 201, response.text
    body = response.json()
    assert set(body) == {"item"}
    item = body["item"]
    assert item["project_id"] == PROJECT
    assert item["status"] == "drafted"
    assert item["title"] == "" and item["summary"] == "", "a draft is not a finished proposal"
    assert item["diff_files"] == []
    assert item["created_by_agent"] == "remediation-agent"
    assert item["drift_event_id"] == "evt-9"

    stored = list(adapter.proposals.values())[0]
    assert stored["title"] is None and stored["summary"] is None
    assert stored["diff_unified"] is None and stored["draft_error"] is None
    assert stored["created_at"] is not None

    assert len(delays) == 1, "exactly one draft must be queued"
    assert delays[0] == stored["id"]


def test_post_reports_enqueue_failure_while_the_row_survives(
    adapter: FakeRemediationAdapter, monkeypatch: pytest.MonkeyPatch
):
    """503 that ADMITS the row exists - silently dropping it would hide an event."""

    def exploding_delay(_proposal_id: str) -> None:
        raise RuntimeError("broker unreachable")

    monkeypatch.setattr(celery_worker.remediation_draft, "delay", exploding_delay)
    client = TestClient(_build_app(adapter))

    response = client.post("/api/remediation/proposals", json={"project_id": PROJECT})

    assert response.status_code == 503, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "REMEDIATION_ENQUEUE_FAILED"
    assert "NOT queued" in detail["message"]
    assert len(adapter.proposals) == 1, "the persisted row must survive the failed enqueue"
    surviving_id = next(iter(adapter.proposals))
    assert surviving_id in detail["message"], "the operator needs the id to retry"
    assert detail["proposal_id"] == surviving_id, "structured, not prose-only"
    assert detail["persisted"] is True


def test_post_as_admin_via_roster_is_allowed(adapter: FakeRemediationAdapter, delays: List[str]):
    """Delegated admins manage remediation without being the project creator."""
    adapter.owner_uid = None
    adapter.roster = [{"user_id": ADMIN["uid"], "role": "admin", "email": ADMIN["email"]}]
    client = TestClient(_build_app(adapter, user=ADMIN))

    response = client.post("/api/remediation/proposals", json={"project_id": PROJECT})

    assert response.status_code == 201, response.text
    assert len(delays) == 1


# ---------------------------------------------------------------------------
# GET /api/remediation/proposals
# ---------------------------------------------------------------------------


def test_list_returns_the_items_envelope(
    adapter: FakeRemediationAdapter, client: TestClient
):
    """The FE accepts ``{items: [...]}``; an empty inbox is still an answer."""
    response = client.get("/api/remediation/proposals")

    assert response.status_code == 200, response.text
    assert set(response.json()) == {"items"}
    assert response.json()["items"] == []


def test_list_views_match_the_frontend_contract_field_for_field(
    adapter: FakeRemediationAdapter, client: TestClient
):
    adapter.seed_proposal(title="Close open SSH", summary="Restrict ingress to the office CIDR.")

    items = client.get("/api/remediation/proposals").json()["items"]

    assert len(items) == 1
    assert set(items[0]) == CONTRACT_KEYS, set(items[0]) ^ CONTRACT_KEYS
    assert items[0]["title"] == "Close open SSH"
    assert items[0]["impacted_resources"] == []
    assert items[0]["gates"] == []
    assert items[0]["rollback_plan"] is None
    assert items[0]["change_windows"] is None
    assert items[0]["emergency_roles"] == []


def test_list_filters_by_status_and_rejects_unknown_ones(
    adapter: FakeRemediationAdapter, client: TestClient
):
    adapter.seed_proposal(proposal_id="p-approved", status="approved")
    adapter.seed_proposal(proposal_id="p-drafted", status="drafted")

    filtered = client.get("/api/remediation/proposals", params={"status": "approved"}).json()
    assert [item["id"] for item in filtered["items"]] == ["p-approved"]

    rejected = client.get("/api/remediation/proposals", params={"status": "teleported"})
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["detail"]["code"] == "INVALID_STATUS"


def test_list_clamps_the_page_size(adapter: FakeRemediationAdapter, client: TestClient):
    for index in range(5):
        adapter.seed_proposal(proposal_id=f"p-{index}")

    absurd = client.get("/api/remediation/proposals", params={"limit": 5000}).json()
    assert len(absurd["items"]) == 5, "clamping means 'as many as exist', not a 422"

    # A non-numeric limit never reaches the clamp: FastAPI's typed query parameter
    # answers 422 first, which is the cheapest honest feedback available.
    nonsense = client.get("/api/remediation/proposals", params={"limit": "banana"})
    assert nonsense.status_code == 422, nonsense.text

    negative = client.get("/api/remediation/proposals", params={"limit": -3}).json()
    assert len(negative["items"]) == 1, "the floor is one row, never zero or negative"


def test_list_orders_newest_first_and_filters_by_project(
    adapter: FakeRemediationAdapter, client: TestClient
):
    adapter.seed_proposal(proposal_id="old", project_id=PROJECT, created_at=BASE_TIME)
    newer = BASE_TIME + timedelta(hours=3)
    adapter.seed_proposal(proposal_id="new", project_id=PROJECT, created_at=newer)
    adapter.seed_proposal(proposal_id="other", project_id="proj-2", created_at=newer)

    items = client.get("/api/remediation/proposals", params={"project": PROJECT}).json()["items"]

    assert [item["id"] for item in items] == ["new", "old"]


def test_list_without_adapter_is_honest_503(delays: List[str]):
    client = TestClient(_build_app(None))

    response = client.get("/api/remediation/proposals")

    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "DATABASE_UNAVAILABLE"


# ---------------------------------------------------------------------------
# GET /api/remediation/proposals/{id}
# ---------------------------------------------------------------------------


def test_detail_missing_row_is_a_structured_404(adapter: FakeRemediationAdapter, client: TestClient):
    response = client.get("/api/remediation/proposals/does-not-exist")

    assert response.status_code == 404, response.text
    assert response.json()["detail"]["code"] == "PROPOSAL_NOT_FOUND"


def test_detail_parses_json_columns_and_carries_the_extras(
    adapter: FakeRemediationAdapter, client: TestClient
):
    adapter.seed_proposal(
        proposal_id="prop-detail",
        title="Restore encrypted bucket policy",
        summary="Re-add the SSE-KMS block that drift removed.",
        diff_files_json='[{"path": "s3.tf", "before": "a\\n", "after": "b\\n", "added": 1, "removed": 1}]',
        blast_radius_json='{"resources_changed": 1, "resources_destroyed": 0}',
        context_manifest_json='{"repo_head": {"available": true}}',
        draft_error=None,
    )

    response = client.get("/api/remediation/proposals/prop-detail")

    assert response.status_code == 200, response.text
    view = response.json()
    assert set(view) == CONTRACT_KEYS | DETAIL_ONLY_KEYS, set(view) ^ (CONTRACT_KEYS | DETAIL_ONLY_KEYS)
    assert view["diff_files"] == [
        {"path": "s3.tf", "before": "a\n", "after": "b\n", "added": 1, "removed": 1}
    ]
    assert view["blast_radius"] == {"resources_changed": 1, "resources_destroyed": 0}
    assert view["context_manifest"] == {"repo_head": {"available": True}}
    assert view["draft_error"] is None
    assert view["created_at"].startswith("2026-03-01T12:00:00")


def test_detail_tolerates_corrupt_json_cells(adapter: FakeRemediationAdapter, client: TestClient):
    """A damaged cell degrades to an empty structure; it never 500s the card."""
    adapter.seed_proposal(proposal_id="prop-corrupt", diff_files_json="{not json", blast_radius_json="[1,2]")

    view = client.get("/api/remediation/proposals/prop-corrupt").json()

    assert view["diff_files"] == []
    assert view["blast_radius"] is None


def test_router_mounts_f78_decisions_but_still_no_rollback():
    """F7.8 LANDED: approve/reject/escalate/change-windows ride underneath
    routers.remediation via routers.approvals (included at the bottom of that
    module). F7.9's rollback route remains DELIBERATELY ABSENT — a stub flipping
    status without rollback artefacts would be the dangerous no-op this file's
    header warns about. Also guards the prefix-concatenation trap: every route
    lives on exactly ONE /api/remediation surface."""
    paths = {route.path for route in remediation.router.routes}
    assert "/api/remediation/proposals/{proposal_id}/approve" in paths
    assert "/api/remediation/proposals/{proposal_id}/reject" in paths
    assert "/api/remediation/proposals/{proposal_id}/escalate" in paths
    assert "/api/remediation/change-windows" in paths
    assert not any("rollback" in path for path in paths)
    assert all(path.startswith("/api/remediation/") for path in paths)
    assert not any("/api/remediation/api/" in path for path in paths)
