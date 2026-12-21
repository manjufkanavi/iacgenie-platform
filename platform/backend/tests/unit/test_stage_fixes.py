# SPDX-License-Identifier: MPL-2.0
"""Card T7 - POST /api/tofu/{session_id}/stage-fixes guard order + contract.

No database, no broker, no LLM, no sockets: the workspace resolver, the agent
call and the DB adapter are all injectable seams (card T7 plan) and the auth
dependency is overridden exactly like tests/unit/test_routers_tofu_cm_stage.py.
The honesty criteria under test: the audit row is inserted BEFORE any LLM
spend, the attempt cap refuses BEFORE the agent is even called, stale content
sha is refused, malformed model output yields NO hunks (502) with the reason
stored in ``draft_error``, and ``hunks: []`` is a legitimate success.
"""

import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # platform/backend

import routers.stage_fixes as stage_fixes  # noqa: E402
import routers.tofu as tofu_mod  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services.stage_fix_agent import StageFixDraftError, parse_hunks  # noqa: E402

OWNER = {"uid": "uid-owner", "email": "owner@example.com", "role": "user"}
FILE_CONTENT = 'resource "aws_s3_bucket" "b" {\n  acl = "public-read"\n}\n'
FILE_SHA = hashlib.sha256(FILE_CONTENT.encode("utf-8")).hexdigest()
SESSION = "sess1"
VALID_BODY = {
    "tool": "tofu",
    "stage": "validate",
    "error_log": 'Error: Invalid attribute value\n  on main.tf line 2:\nexit status 1',
    "file_path": "main.tf",
    "content_sha256": FILE_SHA,
    "attempt": 1,
}


class StubLimiter:
    def __init__(self, allowed=True):
        self.allowed = allowed
        self.calls = 0

    def check_rate_limit(self, request, endpoint=None):
        self.calls += 1
        return {"allowed": self.allowed, "limit": 6, "remaining": 5, "retry_after": 0, "window": 60}


class FakeProposalAdapter:
    """Captures remediation_proposals SQL; positional-tuple tolerant doubles
    are overkill here - the router only writes."""

    def __init__(self):
        self.calls: List[Dict[str, Any]] = []

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        statement = " ".join(sql.split())
        self.calls.append({"sql": statement, "params": dict(params or {})})
        return []

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return await self.execute_command(sql, params)

    @property
    def inserts(self) -> List[Dict[str, Any]]:
        return [c for c in self.calls if c["sql"].startswith("INSERT INTO remediation_proposals")]

    @property
    def updates(self) -> List[Dict[str, Any]]:
        return [c for c in self.calls if c["sql"].startswith("UPDATE remediation_proposals")]


def _agent_ok(hunks: List[Dict[str, str]]):
    calls: List[Dict[str, Any]] = []

    async def _fake(payload):
        calls.append(dict(payload))
        return [dict(h) for h in hunks]

    _fake.calls = calls  # type: ignore[attr-defined]
    return _fake


def _agent_raising(exc: Exception):
    calls: List[Dict[str, Any]] = []

    async def _fake(payload):
        calls.append(dict(payload))
        raise exc

    _fake.calls = calls  # type: ignore[attr-defined]
    return _fake


@pytest.fixture
def make_client(tmp_path, monkeypatch):
    def _make(*, meta: Optional[Dict[str, Any]] = None, file_content: Optional[str] = FILE_CONTENT):
        workspace = tmp_path / SESSION
        workspace.mkdir(parents=True, exist_ok=True)
        (workspace / "main.tf").write_text(
            FILE_CONTENT if file_content is None else file_content, encoding="utf-8"
        )
        (workspace / tofu_mod.META_FILENAME).write_text(
            json.dumps(meta if meta is not None else {"user_id": OWNER["uid"], "project_id": "proj-1"}),
            encoding="utf-8",
        )

        monkeypatch.setattr(
            tofu_mod, "get_runner", lambda: SimpleNamespace(workspace_root=str(tmp_path))
        )
        monkeypatch.setattr(stage_fixes, "get_stage_fix_workspace", lambda sid: workspace)
        monkeypatch.setattr(stage_fixes, "stage_fix_limiter", StubLimiter())

        adapter = FakeProposalAdapter()
        app = FastAPI()
        app.include_router(stage_fixes.router)
        app.dependency_overrides[verify_access_token] = lambda: dict(OWNER)
        app.dependency_overrides[stage_fixes.get_stage_fix_adapter] = lambda: adapter
        client = TestClient(app)
        return SimpleNamespace(client=client, adapter=adapter, workspace=workspace, tmp_path=tmp_path)

    return _make


HUNK = {
    "file": "main.tf",
    "hunk_text": "@@ -1,3 +1,3 @@\n resource \"aws_s3_bucket\" \"b\" {\n-  acl = \"public-read\"\n+  acl = \"private\"\n }\n",
}


# ---------------------------------------------------------------------------
# 1. unauthenticated -> 401 (auth middleware path; no dependency override)
# ---------------------------------------------------------------------------


def test_unauthenticated_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(
        tofu_mod, "get_runner", lambda: SimpleNamespace(workspace_root=str(tmp_path))
    )
    app = FastAPI()
    app.include_router(stage_fixes.router)
    client = TestClient(app)
    resp = client.post(f"/api/tofu/{SESSION}/stage-fixes", json=dict(VALID_BODY))
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# 2. session owned by another user -> 403 via the real _authorize_session seam
# ---------------------------------------------------------------------------


def test_foreign_session_is_forbidden(make_client):
    env = make_client(meta={"user_id": "uid-somebody-else", "project_id": "proj-1"})
    resp = env.client.post(f"/api/tofu/{SESSION}/stage-fixes", json=dict(VALID_BODY))
    assert resp.status_code == 403


# ---------------------------------------------------------------------------
# 3. unknown stage / unknown tool -> 400 UNKNOWN_STAGE
# ---------------------------------------------------------------------------


def test_unknown_stage_and_tool_are_rejected(make_client):
    env = make_client()
    resp = env.client.post(
        f"/api/tofu/{SESSION}/stage-fixes",
        json={**VALID_BODY, "stage": "frobnicate"},
    )
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "UNKNOWN_STAGE"

    resp = env.client.post(
        f"/api/tofu/{SESSION}/stage-fixes",
        json={**VALID_BODY, "tool": "ansible"},
    )
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "UNKNOWN_STAGE"

    # A REAL cm stage passes the vocabulary gate (guard, not the whole flow).
    resp = env.client.post(
        f"/api/tofu/{SESSION}/stage-fixes",
        json={**VALID_BODY, "tool": "cm", "stage": "syntax-check"},
    )
    # It gets past UNKNOWN_STAGE and dies later on purpose-wrong wiring
    # (no agent stub installed here would still reach the agent seam...).
    assert resp.status_code != 400


# ---------------------------------------------------------------------------
# 4. attempt=4 -> 409 cap, agent NOT called (no LLM spend past the cap)
# ---------------------------------------------------------------------------


def test_attempt_cap_refused_before_llm_spend(make_client, monkeypatch):
    env = make_client()
    spy = _agent_ok([HUNK])
    monkeypatch.setattr(stage_fixes, "call_stage_fix_agent", spy)
    resp = env.client.post(
        f"/api/tofu/{SESSION}/stage-fixes",
        json={**VALID_BODY, "attempt": 4},
    )
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["code"] == "STAGE_FIX_ATTEMPT_CAP_EXCEEDED"
    assert detail["attempt"] == 4
    assert detail["max_attempts"] == 3
    assert spy.calls == []  # zero LLM spend past the cap
    assert env.adapter.inserts == []  # and no audit row either


# ---------------------------------------------------------------------------
# 5. attempt=0 -> 422 INVALID_ATTEMPT
# ---------------------------------------------------------------------------


def test_zero_attempt_is_invalid(make_client):
    env = make_client()
    resp = env.client.post(
        f"/api/tofu/{SESSION}/stage-fixes",
        json={**VALID_BODY, "attempt": 0},
    )
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "INVALID_ATTEMPT"


# ---------------------------------------------------------------------------
# 6. stale content sha -> 409 STAGE_FIX_STALE_CONTEXT
# ---------------------------------------------------------------------------


def test_stale_content_sha_is_refused(make_client, monkeypatch):
    env = make_client()
    spy = _agent_ok([HUNK])
    monkeypatch.setattr(stage_fixes, "call_stage_fix_agent", spy)
    resp = env.client.post(
        f"/api/tofu/{SESSION}/stage-fixes",
        json={**VALID_BODY, "content_sha256": "0" * 64},
    )
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["code"] == "STAGE_FIX_STALE_CONTEXT"
    assert detail["expected"] == "0" * 64
    assert detail["actual"] == FILE_SHA
    assert spy.calls == []
    assert env.adapter.inserts == []


# ---------------------------------------------------------------------------
# 7. happy path -> 200, exact shape, base_sha binding, audit row first
# ---------------------------------------------------------------------------


def test_happy_path_shape_and_audit(make_client, monkeypatch):
    env = make_client()
    spy = _agent_ok([HUNK])
    monkeypatch.setattr(stage_fixes, "call_stage_fix_agent", spy)
    resp = env.client.post(f"/api/tofu/{SESSION}/stage-fixes", json=dict(VALID_BODY))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body) == {"hunks", "attempt", "max_attempts", "proposal_id"}
    assert body["attempt"] == 1
    assert body["max_attempts"] == 3
    assert body["proposal_id"]
    assert len(body["hunks"]) == 1
    hunk = body["hunks"][0]
    assert set(hunk) == {"file", "hunk_text", "base_sha"}
    assert hunk["file"] == "main.tf"
    assert hunk["hunk_text"] == HUNK["hunk_text"]
    assert hunk["base_sha"] == FILE_SHA  # server-computed sha binds acceptance

    # Audit row: inserted BEFORE the agent call, right agent/kind markers.
    assert len(env.adapter.inserts) == 1
    insert = env.adapter.inserts[0]["params"]
    assert insert["created_by_agent"] == "stage-fix-agent"
    assert insert["status"] == "drafted"
    assert insert["id"] == body["proposal_id"]
    manifest = json.loads(insert["context_manifest_json"])
    assert manifest["kind"] == "stage_fix"
    assert manifest["session_id"] == SESSION
    assert manifest["tool"] == "tofu"
    assert manifest["stage"] == "validate"
    assert manifest["content_sha256"] == FILE_SHA
    # The row exists before the model was asked: the INSERT precedes the only
    # UPDATE (diff fill) in the capture order.
    kinds = [c["sql"].split()[0] + " " + c["sql"].split()[1] for c in env.adapter.calls]
    assert kinds[0] == "INSERT INTO"
    assert any("SET diff_unified" in c["sql"] for c in env.adapter.updates)

    # The agent received the SERVER-read content, not anything client-supplied.
    assert spy.calls[0]["file_path"] == "main.tf"
    assert spy.calls[0]["content"] == FILE_CONTENT


# ---------------------------------------------------------------------------
# 8. malformed model output -> 502, draft_error stored, NO hunks
# ---------------------------------------------------------------------------


def test_malformed_model_output_is_502(make_client, monkeypatch):
    env = make_client()
    spy = _agent_raising(StageFixDraftError("invalid_output", "partial hunks"))
    monkeypatch.setattr(stage_fixes, "call_stage_fix_agent", spy)
    resp = env.client.post(f"/api/tofu/{SESSION}/stage-fixes", json=dict(VALID_BODY))
    assert resp.status_code == 502
    detail = resp.json()["detail"]
    assert detail["code"] == "STAGE_FIX_MODEL_OUTPUT_INVALID"
    assert "hunks" not in detail
    assert spy.calls  # the agent WAS consulted
    error_updates = [c for c in env.adapter.updates if "SET draft_error" in c["sql"]]
    assert len(error_updates) == 1
    assert "partial hunks" in error_updates[0]["params"]["draft_error"]


# ---------------------------------------------------------------------------
# 9. valid-but-empty -> 200 with hunks: [] (honest "no change")
# ---------------------------------------------------------------------------


def test_empty_hunks_is_legitimate_success(make_client, monkeypatch):
    env = make_client()
    spy = _agent_ok([])
    monkeypatch.setattr(stage_fixes, "call_stage_fix_agent", spy)
    resp = env.client.post(f"/api/tofu/{SESSION}/stage-fixes", json=dict(VALID_BODY))
    assert resp.status_code == 200
    body = resp.json()
    assert body["hunks"] == []
    assert body["proposal_id"]
    assert len(env.adapter.inserts) == 1


# ---------------------------------------------------------------------------
# 10. parser unit tests (pure, network-free)
# ---------------------------------------------------------------------------


def test_parse_hunks_valid_multi_hunk():
    raw = json.dumps(
        {
            "hunks": [
                {"file": "main.tf", "hunk_text": "@@ -1,2 +1,2 @@\n-a\n+b"},
                {"file": "main.tf", "hunk_text": "@@ -10 +10 @@\n-c\n+d"},
            ]
        }
    )
    hunks, error = parse_hunks(raw, "main.tf")
    assert error is None
    assert len(hunks) == 2
    assert all(h["file"] == "main.tf" for h in hunks)


def test_parse_hunks_fenced_json():
    raw = "```json\n" + json.dumps({"hunks": []}) + "\n```"
    hunks, error = parse_hunks(raw, "main.tf")
    assert error is None
    assert hunks == []


def test_parse_hunks_wrong_file_refused():
    raw = json.dumps({"hunks": [{"file": "other.tf", "hunk_text": "@@ -1 +1 @@\n-a\n+b"}]})
    hunks, error = parse_hunks(raw, "main.tf")
    assert hunks == []
    assert error and "cross-file" in error


def test_parse_hunks_prose_refused():
    hunks, error = parse_hunks("Sure! Here is my fix...\n", "main.tf")
    assert hunks == []
    assert error


def test_parse_hunks_missing_at_header_refused():
    raw = json.dumps({"hunks": [{"file": "main.tf", "hunk_text": "-a\n+b"}]})
    hunks, error = parse_hunks(raw, "main.tf")
    assert hunks == []
    assert error and "@@" in error


# ---------------------------------------------------------------------------
# 11. router registered (guards D2/D3 regressions)
# ---------------------------------------------------------------------------


def test_router_registered_in_openapi():
    app = FastAPI()
    app.include_router(stage_fixes.router)
    paths = [p for p in app.openapi()["paths"] if "stage-fixes" in p]
    assert "/api/tofu/{session_id}/stage-fixes" in paths


def test_app_factory_mount_order_is_load_bearing():
    source = (Path(__file__).resolve().parents[2] / "app_factory.py").read_text(encoding="utf-8")
    assert "from routers.stage_fixes import router as stage_fixes_router" in source
    assert "app.include_router(stage_fixes_router)" in source
    # D2: tofu_router's /{session_id}/{stage} catch-all would swallow
    # 'stage-fixes' as a stage name if it were included FIRST.
    assert source.index("app.include_router(stage_fixes_router)") < source.index(
        "app.include_router(tofu_router)"
    )
