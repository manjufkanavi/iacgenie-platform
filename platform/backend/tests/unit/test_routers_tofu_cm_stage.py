# SPDX-License-Identifier: MPL-2.0
"""Card T5 - POST /api/tofu/{session_id}/cm/{stage} guard order + contract.

No database, no redis, no container runtime: the runner, limiter, db provider
and auth dependency are doubles (mirroring tests/test_tofu_router.py). The
honesty criteria under test: chef ``test`` answers a STRUCTURED 409
(``cli_unavailable:inspec``) from the real availability gate with ZERO adapter
statements, and an execution failure travels as 200 + ``ok:false`` - never a
synthesized HTTP success.
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # platform/backend

import routers.tofu as tofu_mod  # noqa: E402
import utils.workspace_security as ws_mod  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services import cm_stages  # noqa: E402

OWNER_UID = "uid-alice"
DEFAULT_USER = {"uid": OWNER_UID, "email": "alice@example.com", "role": "user"}
MALORY_USER = {"uid": "uid-mallory", "email": "mallory@example.com", "role": "user"}

#: Keys the frontend's TofuStageResult parser reads off the body.
FRONTEND_PARSED_KEYS = {
    "stage",
    "attempt",
    "exit_code",
    "ok",
    "stdout_tail",
    "stderr_tail",
    "duration_ms",
    "diagnostics",
    "artifacts",
    "session_id",
}


class StubLimiter:
    def __init__(self, allowed=True):
        self.allowed = allowed
        self.calls = 0
        self.endpoints: List[str] = []

    def check_rate_limit(self, request, endpoint=None):
        self.calls += 1
        self.endpoints.append(endpoint or "")
        return {"allowed": self.allowed, "limit": 10, "remaining": 9, "retry_after": 0, "window": 60}


class FakeDb:
    """projects.cm_tool lookup + audit sink double."""

    def __init__(self, cm_tool_row: Any = [("ansible",)]):
        self.cm_tool_row = cm_tool_row
        self.audit_calls: List[Dict[str, Any]] = []
        self.queries: List[str] = []

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        norm = " ".join(sql.split())
        self.queries.append(norm)
        if "SELECT cm_tool FROM projects" in norm:
            return list(self.cm_tool_row or [])
        return []

    async def create_audit_log(self, user_id, log):
        self.audit_calls.append({"user_id": user_id, "log": log})
        return "audit-1"


def _write_meta(workspace_root: Path, session_id: str, meta: dict) -> None:
    sess = workspace_root / session_id
    sess.mkdir(parents=True, exist_ok=True)
    (sess / tofu_mod.META_FILENAME).write_text(json.dumps(meta), encoding="utf-8")


@pytest.fixture
def make_client(tmp_path, monkeypatch):
    def _make(user=None, cm_tool_row=[("ansible",)], meta=None, allowed=True):
        monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
        cache_clear = getattr(tofu_mod.get_runner, "cache_clear", None)
        if cache_clear is not None:
            cache_clear()
        _write_meta(
            tmp_path,
            "sess1",
            meta if meta is not None else {"user_id": OWNER_UID, "project_id": "proj-1"},
        )
        monkeypatch.setattr(tofu_mod, "get_runner", lambda: SimpleNamespace(workspace_root=str(tmp_path)))

        stage_limiter = StubLimiter(allowed=allowed)
        status_limiter = StubLimiter()
        monkeypatch.setattr(tofu_mod, "stage_limiter", stage_limiter)
        monkeypatch.setattr(tofu_mod, "status_limiter", status_limiter)

        fake_db = FakeDb(cm_tool_row)
        provider_double = SimpleNamespace(adapter=fake_db)
        monkeypatch.setattr(tofu_mod, "db_provider", provider_double)
        monkeypatch.setattr(ws_mod, "db_provider", provider_double)
        tofu_mod._last_results.clear()

        app = FastAPI()
        app.include_router(tofu_mod.router)
        app.dependency_overrides[verify_access_token] = lambda: dict(user or DEFAULT_USER)
        client = TestClient(app)
        return SimpleNamespace(
            client=client, db=fake_db, stage_limiter=stage_limiter, tmp_path=tmp_path
        )

    return _make


def _stub_run_cm_stage(monkeypatch, result=None, exc: Optional[Exception] = None, calls=None):
    async def fake(adapter, *, session_id, project_id, tool, stage, created_by=None, on_event=None):
        if calls is not None:
            calls.append(
                {"session_id": session_id, "project_id": project_id, "tool": tool, "stage": stage}
            )
        if exc is not None:
            raise exc
        body = {
            "run_id": "run-1",
            "status": "succeeded" if (result or {}).get("ok", True) else "failed",
            "ok": True,
            "exit_code": 0,
            "duration_ms": 12,
            "stdout_tail": "",
            "stderr_tail": "",
            "stage": stage,
            "tool": tool,
            "timed_out": False,
            "error": None,
            "diagnostics": [],
            "artifacts": {},
        }
        body.update(result or {})
        return body

    monkeypatch.setattr(cm_stages, "run_cm_stage", fake)


# ---------------------------------------------------------------------------
# Guard order
# ---------------------------------------------------------------------------


def test_unknown_cm_stage_rejected_with_valid_list(make_client):
    env = make_client()
    resp = env.client.post("/api/tofu/sess1/cm/teleport", json={})
    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert "teleport" in detail
    for stage in ("syntax-check", "cookstyle", "apply"):
        assert stage in detail
    # Hostile ids/stages must not burn rate-limit budget.
    assert env.stage_limiter.calls == 0


def test_hostile_session_id_never_burns_quota(make_client):
    env = make_client()
    resp = env.client.post("/api/tofu/bad!!id/cm/lint", json={})
    assert resp.status_code == 400
    assert env.stage_limiter.calls == 0


def test_stage_of_another_tool_rejected(make_client, monkeypatch):
    env = make_client(cm_tool_row=[("ansible",)])
    calls: List[Dict[str, Any]] = []
    _stub_run_cm_stage(monkeypatch, calls=calls)
    resp = env.client.post("/api/tofu/sess1/cm/cookstyle", json={})
    assert resp.status_code == 400
    assert "ansible" in resp.json()["detail"]
    assert "syntax-check" in resp.json()["detail"]
    assert calls == []


def test_unauthorised_session_rejected(make_client, monkeypatch):
    env = make_client(user=MALORY_USER)
    calls: List[Dict[str, Any]] = []
    _stub_run_cm_stage(monkeypatch, calls=calls)
    resp = env.client.post("/api/tofu/sess1/cm/lint", json={})
    assert resp.status_code == 403
    assert calls == []


def test_rate_limit_invoked_and_denied(make_client, monkeypatch):
    env = make_client(allowed=False)
    calls: List[Dict[str, Any]] = []
    _stub_run_cm_stage(monkeypatch, calls=calls)
    resp = env.client.post("/api/tofu/sess1/cm/lint", json={})
    assert resp.status_code == 429
    assert env.stage_limiter.calls == 1
    assert env.stage_limiter.endpoints == ["cm_stage"]
    assert calls == []


def test_project_resolution_body_fallback_and_422(make_client, monkeypatch):
    # Meta WITHOUT project_id + body fallback works.
    env = make_client(meta={"user_id": OWNER_UID})
    calls: List[Dict[str, Any]] = []
    _stub_run_cm_stage(monkeypatch, calls=calls)
    resp = env.client.post("/api/tofu/sess1/cm/lint", json={"project_id": "proj-body"})
    assert resp.status_code == 200
    assert calls == [
        {"session_id": "sess1", "project_id": "proj-body", "tool": "ansible", "stage": "lint"}
    ]

    # Neither meta nor body -> honest 422.
    env2 = make_client(meta={"user_id": OWNER_UID})
    resp2 = env2.client.post("/api/tofu/sess1/cm/lint", json={})
    assert resp2.status_code == 422
    assert resp2.json()["detail"]["reason"] == "PROJECT_UNRESOLVED"


def test_no_cm_tool_elected_is_a_structured_409(make_client, monkeypatch):
    env = make_client(cm_tool_row=[])
    calls: List[Dict[str, Any]] = []
    _stub_run_cm_stage(monkeypatch, calls=calls)
    resp = env.client.post("/api/tofu/sess1/cm/lint", json={})
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["gate"] == "cm_tool"
    assert detail["reason"] == "NO_CM_TOOL_ELECTED"
    assert calls == []


# ---------------------------------------------------------------------------
# The chef test wall (server side, via the REAL availability gate)
# ---------------------------------------------------------------------------


def test_chef_test_answers_structured_409_cli_unavailable_inspec(make_client, monkeypatch):
    env = make_client(cm_tool_row=[("chef",)])
    # Current adapter exists but the gate must fire BEFORE it is touched.
    adapter = SimpleNamespace(execute_query=None, execute_command=None)
    monkeypatch.setattr(cm_stages, "current_adapter", lambda: adapter)
    # run_cm_stage stays REAL - this is the pre-execution image-inventory gate.
    resp = env.client.post("/api/tofu/sess1/cm/test", json={})
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["gate"] == "cm_cli_availability"
    assert detail["reason"] == "cli_unavailable:inspec"
    assert "LICENSE-README" in detail["message"]
    assert detail["remedy"]


# ---------------------------------------------------------------------------
# Execution outcome contract (200 + ok:false, never synthesized success)
# ---------------------------------------------------------------------------


def test_execution_failure_travels_as_200_ok_false(make_client, monkeypatch):
    env = make_client()
    _stub_run_cm_stage(
        monkeypatch,
        result={"ok": False, "status": "failed", "exit_code": 1, "error": "exit_1"},
    )
    resp = env.client.post("/api/tofu/sess1/cm/check", json={"attempt": 2})
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert body["error"] == "exit_1"
    assert body["exit_code"] == 1
    assert body["session_id"] == "sess1"
    assert body["cm_tool"] == "ansible"
    assert body["attempt"] == 2
    # Cached under the cm_ label with FIFO eviction bound.
    assert tofu_mod._last_results.get("sess1:cm_check") is body or (
        tofu_mod._last_results.get("sess1:cm_check", {}).get("ok") is False
    )


def test_response_shape_matches_the_frontend_parser(make_client, monkeypatch):
    env = make_client()
    _stub_run_cm_stage(monkeypatch)
    resp = env.client.post("/api/tofu/sess1/cm/syntax-check", json={})
    assert resp.status_code == 200
    assert FRONTEND_PARSED_KEYS.issubset(resp.json().keys())
    for key in ("run_id", "timed_out", "error", "tool"):
        assert key in resp.json()


def test_files_sent_are_disclosed_not_flushed(make_client, monkeypatch):
    env = make_client()
    _stub_run_cm_stage(monkeypatch)
    resp = env.client.post(
        "/api/tofu/sess1/cm/lint",
        json={"files": [{"path": "site.yml", "content": "- hosts: all\n"}]},
    )
    assert resp.status_code == 200
    assert resp.json()["files_ignored"] is True
    # Nothing was written into the session workspace (v1 ignores files).
    assert not (env.tmp_path / "sess1" / "site.yml").exists()


def test_audit_carries_the_cm_stage_label(make_client, monkeypatch):
    env = make_client()
    _stub_run_cm_stage(monkeypatch)
    resp = env.client.post("/api/tofu/sess1/cm/lint", json={})
    assert resp.status_code == 200
    assert env.db.audit_calls, "no audit row was written"
    log = env.db.audit_calls[-1]["log"]
    assert log["action"] == "tofu.cm/lint"
    assert log["resource_id"] == "sess1"


def test_runtime_unavailable_maps_to_503(make_client, monkeypatch):
    from services import cm_runner

    env = make_client()
    _stub_run_cm_stage(monkeypatch, exc=cm_runner.CmRuntimeError("docker CLI not found"))
    resp = env.client.post("/api/tofu/sess1/cm/lint", json={})
    assert resp.status_code == 503
    assert resp.json()["detail"]["code"] == "RUNTIME_UNAVAILABLE"


def test_sandbox_policy_refusal_propagates_verbatim(make_client, monkeypatch):
    env = make_client()
    _stub_run_cm_stage(
        monkeypatch,
        exc=cm_stages.CmStageRefused(409, "SANDBOX_DISABLED", "The deployment sandbox is not enabled."),
    )
    resp = env.client.post("/api/tofu/sess1/cm/deploy", json={})
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["error"] == "SANDBOX_DISABLED"
    assert detail["code"] == "SANDBOX_DISABLED"
