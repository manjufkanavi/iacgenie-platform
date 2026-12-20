# SPDX-License-Identifier: MPL-2.0
"""P2a security-fixes intake endpoint - router tests with no DB, no broker, no LLM.

Doubling strategy cloned from ``tests/unit/test_remediation_api.py``: build a
MINIMAL FastAPI app containing only :mod:`routers.remediation`, neutralise the
auth and adapter seams via ``dependency_overrides``, and replace
``celery_worker.remediation_draft.delay`` with a recorder so the enqueue can be
asserted WITH THE RIGHT PROPOSAL ID.

The fake speaks POSITIONAL tuples and stores JSON columns as TEXT - the harder
of the two driver opinions, and therefore the one worth exercising.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_security_fix_proposal_api.py -q
"""

import json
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
VIEWER = {"uid": "uid-viewer", "email": "viewer@example.com", "role": "viewer"}

PROJECT = "proj-1"
BASE_TIME = datetime(2026, 3, 1, 12, 0, 0)

FINDING = {
    "scanner": "trivy",
    "check_id": "AWS-0026",
    "severity": "HIGH",
    "file": "main.tf",
    "line": 12,
    "message": "S3 bucket does not have public access block",
}
FILE_ENTRY = {"path": "main.tf", "content": 'resource "aws_s3_bucket" "b" {\n  acl = "public-read"\n}\n'}


def _body(**overrides: Any) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "project_id": PROJECT,
        "source_session_id": "sess-abc",
        "findings": [dict(FINDING)],
        "files": [dict(FILE_ENTRY)],
    }
    body.update(overrides)
    return body


class FakeRemediationAdapter:
    """Enough SQL for ``remediation_proposals`` (+ the two RBAC probes).

    Local copy of test_remediation_api.py's double, trimmed to what the
    security-fixes intake touches; unexpected SQL raises rather than returning
    something convenient.
    """

    def __init__(self, *, owner_uid: Optional[str] = OWNER["uid"]) -> None:
        self.owner_uid = owner_uid
        self.proposals: Dict[str, Dict[str, Any]] = {}
        self.calls: List[Dict[str, Any]] = []
        self.project_orgs: Dict[str, str] = {PROJECT: "org-1"}
        self._clock = BASE_TIME

    async def get_project(self, uid: str, project_id: str) -> Optional[Dict[str, Any]]:
        if self.owner_uid and uid == self.owner_uid:
            return {"id": project_id, "owner": uid}
        return None

    async def list_team_members(self, uid: str, project_id: str) -> List[Dict[str, Any]]:
        return [{"user_id": "uid-somebody-else", "role": "viewer", "email": "x@example.com"}]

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
            columns = tuple(
                chunk.strip()
                for chunk in statement[len("SELECT ") : statement.index(" FROM ")].split(",")
            )
            row = self.proposals.get(str(params.get("proposal_id")))
            if row is None:
                return []
            return [tuple(row.get(column) for column in columns)]

        if statement.startswith("SELECT org_id FROM projects WHERE id"):
            org = self.project_orgs.get(str(params.get("project_id")))
            return [] if org is None else [(org,)]

        raise AssertionError(f"unexpected SQL: {statement}")


@pytest.fixture()
def delays(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """Capture enqueues instead of talking to a broker."""
    recorded: List[str] = []
    monkeypatch.setattr(
        celery_worker.remediation_draft, "delay", lambda proposal_id: recorded.append(proposal_id)
    )
    return recorded


@pytest.fixture()
def emitted(monkeypatch: pytest.MonkeyPatch) -> List[Dict[str, Any]]:
    """Record proposal-notification emissions instead of ringing anything."""
    recorded: List[Dict[str, Any]] = []

    async def recorder(_adapter: Any, **kwargs: Any) -> int:
        recorded.append(kwargs)
        return 0

    import services.drift.notifier as notifier_module

    monkeypatch.setattr(notifier_module, "emit_proposal_notification", recorder)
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
# Row 12: acceptance shape
# ---------------------------------------------------------------------------


def test_post_security_fix_returns_201_item(
    adapter: FakeRemediationAdapter,
    delays: List[str],
    emitted: List[Dict[str, Any]],
):
    client = TestClient(_build_app(adapter))

    response = client.post("/api/remediation/proposals/security-fixes", json=_body())

    assert response.status_code == 201, response.text
    body = response.json()
    assert set(body) == {"item"}
    item = body["item"]
    assert item["project_id"] == PROJECT
    assert item["status"] == "drafted"
    assert item["title"] == "" and item["summary"] == "", "a draft is not a finished proposal"
    assert item["drift_event_id"] is None, "security fixes are not keyed to drift events"
    assert item["created_by_agent"] == "security-fix-agent"

    stored = list(adapter.proposals.values())[0]
    manifest = json.loads(stored["context_manifest_json"])
    assert manifest["kind"] == "security_fixes"
    assert manifest["source_session_id"] == "sess-abc"
    assert manifest["findings"] == [FINDING], "findings round-trip verbatim"
    assert manifest["files"] == [FILE_ENTRY]
    assert stored["created_by_agent"] == "security-fix-agent"
    assert stored["title"] is None and stored["draft_error"] is None

    assert len(delays) == 1, "exactly one draft must be queued"
    assert delays[0] == stored["id"]

    assert len(emitted) == 1, "the bell rings exactly once (best-effort Q8)"
    assert emitted[0]["project_id"] == PROJECT
    assert emitted[0]["proposal_id"] == stored["id"]
    assert emitted[0]["drift_event_id"] is None
    assert emitted[0]["org_id"] == "org-1"


# ---------------------------------------------------------------------------
# Row 13: request refusals
# ---------------------------------------------------------------------------


def test_empty_findings_422(adapter: FakeRemediationAdapter, delays: List[str]):
    client = TestClient(_build_app(adapter))

    response = client.post("/api/remediation/proposals/security-fixes", json=_body(findings=[]))

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "SECURITY_FINDINGS_REQUIRED"
    assert adapter.proposals == {}
    assert delays == []


def test_empty_files_422(adapter: FakeRemediationAdapter, delays: List[str]):
    client = TestClient(_build_app(adapter))

    response = client.post("/api/remediation/proposals/security-fixes", json=_body(files=[]))

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "SECURITY_FILES_REQUIRED"
    assert adapter.proposals == {}
    assert delays == []


def test_duplicate_file_path_422(adapter: FakeRemediationAdapter, delays: List[str]):
    client = TestClient(_build_app(adapter))
    duplicated = [dict(FILE_ENTRY), {"path": "main.tf", "content": "// other copy\n"}]

    response = client.post(
        "/api/remediation/proposals/security-fixes", json=_body(files=duplicated)
    )

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "SECURITY_DUPLICATE_FILE_PATH"
    assert detail["path"] == "main.tf"
    assert adapter.proposals == {}


def test_finding_file_not_provided_422(adapter: FakeRemediationAdapter, delays: List[str]):
    client = TestClient(_build_app(adapter))
    finding = dict(FINDING)
    finding["file"] = "network.tf"

    response = client.post(
        "/api/remediation/proposals/security-fixes", json=_body(findings=[finding])
    )

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "SECURITY_FILES_MISSING"
    assert detail["missing_files"] == ["network.tf"]
    assert adapter.proposals == {}


def test_payload_too_large_422(adapter: FakeRemediationAdapter, delays: List[str]):
    client = TestClient(_build_app(adapter))
    oversized = [{"path": "big.tf", "content": "x" * (1024 * 1024 + 1)}]
    finding = dict(FINDING)
    finding["file"] = "big.tf"

    response = client.post(
        "/api/remediation/proposals/security-fixes",
        json=_body(findings=[finding], files=oversized),
    )

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "SECURITY_FIXES_PAYLOAD_TOO_LARGE"
    assert detail["limit_bytes"] == 1048576
    assert adapter.proposals == {}


def test_non_manager_403(adapter: FakeRemediationAdapter, delays: List[str]):
    """Authorization precedes mutation: a viewer learns nothing but 'no'."""
    client = TestClient(_build_app(adapter, user=VIEWER))

    response = client.post("/api/remediation/proposals/security-fixes", json=_body())

    assert response.status_code == 403, response.text
    assert response.json()["detail"]["code"] == "REMEDIATION_MANAGER_REQUIRED"
    assert adapter.proposals == {}
    assert delays == []


def test_no_adapter_503(delays: List[str]):
    """Rule 1: no store => no proposal, and no illusion that one was queued."""
    client = TestClient(_build_app(None))

    response = client.post("/api/remediation/proposals/security-fixes", json=_body())

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "DATABASE_UNAVAILABLE"
    assert delays == [], "nothing may be enqueued when nothing could be persisted"


def test_enqueue_failure_survives_the_row(
    adapter: FakeRemediationAdapter, monkeypatch: pytest.MonkeyPatch
):
    """503 that ADMITS the row exists - silently dropping it would hide an event."""

    def exploding_delay(_proposal_id: str) -> None:
        raise RuntimeError("broker unreachable")

    monkeypatch.setattr(celery_worker.remediation_draft, "delay", exploding_delay)
    client = TestClient(_build_app(adapter))

    response = client.post("/api/remediation/proposals/security-fixes", json=_body())

    assert response.status_code == 503, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "REMEDIATION_ENQUEUE_FAILED"
    assert len(adapter.proposals) == 1, "the persisted row must survive the failed enqueue"
    surviving_id = next(iter(adapter.proposals))
    assert detail["proposal_id"] == surviving_id
    assert detail["persisted"] is True
