# SPDX-License-Identifier: MPL-2.0
"""Self-contained tests for routers/tofu.py (VFY-0.4).

No database, no redis, no container runtime and no real ``tofu`` binary are
required: the runner, the rate limiters, the db provider and the auth
dependency are all replaced with lightweight doubles. Run with::

    cd platform/backend && python3 -m pytest tests/test_tofu_router.py -q
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # platform/backend

import routers.tofu as tofu_mod  # noqa: E402
import utils.workspace_security as ws_mod  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services.tofu_runner import StageResult  # noqa: E402
from utils.workspace_security import (  # noqa: E402
    check_edit_permissions,
    validate_path,
)

#: Pristine (cached) accessor captured before any test replaces it.
_PRISTINE_GET_RUNNER = tofu_mod.get_runner

OWNER_UID = "uid-alice"
DEFAULT_USER = {"uid": OWNER_UID, "email": "alice@example.com", "role": "user"}
MALORY_USER = {"uid": "uid-mallory", "email": "mallory@example.com", "role": "user"}

REQUIRED_STAGE_KEYS = {
    "stage",
    "attempt",
    "exit_code",
    "ok",
    "stdout_tail",
    "stderr_tail",
    "duration_ms",
    "diagnostics",
    "artifacts",
    "log_ref",
}


# ---------------------------------------------------------------------------
# doubles
# ---------------------------------------------------------------------------


def _run(coro):
    """Drive a coroutine to completion without pulling in pytest-asyncio."""
    import asyncio

    return asyncio.new_event_loop().run_until_complete(coro)


class FakeRunner:
    """Stand-in for TofuRunner: records calls, returns canned StageResults."""

    def __init__(self, workspace_root, max_concurrency=4, failing=False):
        self.workspace_root = str(workspace_root)
        self.max_concurrency = max_concurrency
        self.failing = failing
        self.calls = []

    async def run(self, session_id, command, attempt=1, timeout=None, extra_env=None):
        self.calls.append(
            {"session_id": session_id, "command": command, "attempt": attempt}
        )
        if self.failing:
            return StageResult(
                stage=command,
                attempt=attempt,
                exit_code=1,
                ok=False,
                stdout_tail="",
                stderr_tail="╷\n│ Error: Reference to undeclared input variable\n╵",
                duration_ms=7,
                diagnostics=[
                    {
                        "severity": "error",
                        "message": "Reference to undeclared input variable",
                        "file": "main.tf",
                        "line": 2,
                        "column": 11,
                        "snippet": "x",
                    }
                ],
                artifacts={},
                log_ref=None,
            )
        return StageResult(
            stage=command,
            attempt=attempt,
            exit_code=0,
            ok=True,
            stdout_tail="",
            stderr_tail="",
            duration_ms=5,
            diagnostics=[],
            artifacts={},
            log_ref=None,
        )


class StubLimiter:
    """Records invocations and answers with a fixed decision."""

    def __init__(self, allowed=True, retry_after=0):
        self.allowed = allowed
        self.retry_after = retry_after
        self.calls = 0
        self.endpoints = []

    def check_rate_limit(self, request, endpoint=None):
        self.calls += 1
        self.endpoints.append(endpoint)
        return {
            "allowed": self.allowed,
            "limit": 10,
            "remaining": 9 if self.allowed else 0,
            "reset_time": 0,
            "retry_after": self.retry_after,
            "window": 60,
        }


class FakeAdapter:
    """Minimal db adapter double (deliberately lacks team-member helpers)."""

    def __init__(self, project=None):
        self._project = project
        self.audit_calls = []

    async def get_project(self, user_id, project_id):
        return self._project

    async def create_audit_log(self, user_id, log):
        self.audit_calls.append({"user_id": user_id, "log": log})
        return "audit-1"


def _write_meta(workspace_root: Path, session_id: str, meta: dict) -> Path:
    sess = workspace_root / session_id
    sess.mkdir(parents=True, exist_ok=True)
    (sess / tofu_mod.META_FILENAME).write_text(json.dumps(meta), encoding="utf-8")
    return sess


# ---------------------------------------------------------------------------
# fixture factory
# ---------------------------------------------------------------------------


@pytest.fixture
def make_client(tmp_path, monkeypatch):
    """Build an authenticated TestClient wired to doubles."""

    def _make(user=None, adapter=None, allowed=True, failing=False):
        monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
        cache_clear = getattr(_PRISTINE_GET_RUNNER, "cache_clear", None)
        if cache_clear is not None:
            cache_clear()
        _write_meta(tmp_path, "sess1", {"user_id": OWNER_UID, "project_id": "proj-1"})

        runner = FakeRunner(tmp_path, failing=failing)
        monkeypatch.setattr(tofu_mod, "get_runner", lambda: runner)

        stage_limiter = StubLimiter(allowed=allowed)
        status_limiter = StubLimiter(allowed=True)
        monkeypatch.setattr(tofu_mod, "stage_limiter", stage_limiter)
        monkeypatch.setattr(tofu_mod, "status_limiter", status_limiter)

        # Rebinding the module-level NAMES keeps the real singleton untouched.
        # Both bindings are swapped: routers.tofu uses db_provider for auditing
        # while utils.workspace_security uses it for the RBAC lookup.
        provider_double = SimpleNamespace(adapter=adapter)
        monkeypatch.setattr(tofu_mod, "db_provider", provider_double)
        monkeypatch.setattr(ws_mod, "db_provider", provider_double)
        tofu_mod._last_results.clear()

        app = FastAPI()
        app.include_router(tofu_mod.router)
        app.dependency_overrides[verify_access_token] = lambda: dict(user or DEFAULT_USER)
        client = TestClient(app)
        return SimpleNamespace(
            client=client,
            tmp_path=tmp_path,
            runner=runner,
            stage_limiter=stage_limiter,
            status_limiter=status_limiter,
        )

    return _make


# ---------------------------------------------------------------------------
# happy path / schema
# ---------------------------------------------------------------------------


def test_fmt_happy_path_returns_4_1_schema(make_client):
    env = make_client()
    resp = env.client.post("/api/tofu/sess1/fmt", json={"attempt": 2})

    assert resp.status_code == 200
    body = resp.json()
    assert REQUIRED_STAGE_KEYS.issubset(body.keys())
    assert body["session_id"] == "sess1"
    assert body["files_saved"] == 0
    assert body["stage"] == "fmt"
    assert body["attempt"] == 2
    assert body["ok"] is True and body["exit_code"] == 0
    assert env.runner.calls == [
        {"session_id": "sess1", "command": "fmt", "attempt": 2}
    ]
    assert env.stage_limiter.calls == 1
    assert env.stage_limiter.endpoints == ["tofu_stage"]


def test_flush_save_writes_files_before_run(make_client):
    env = make_client()
    content = 'resource "null_resource" "a" {}\n'
    resp = env.client.post(
        "/api/tofu/sess1/validate",
        json={"files": [{"path": "main.tf", "content": content}]},
    )

    assert resp.status_code == 200
    assert resp.json()["files_saved"] == 1
    saved = env.tmp_path / "sess1" / "main.tf"
    assert saved.exists()
    assert saved.read_text(encoding="utf-8") == content
    assert env.runner.calls[0]["command"] == "validate"


def test_nested_flush_creates_directories(make_client):
    env = make_client()
    resp = env.client.post(
        "/api/tofu/sess1/init",
        json={
            "files": [
                {"path": "modules/net/main.tf", "content": "# net\n"},
                {"path": "main.tf", "content": "# root\n"},
            ]
        },
    )
    assert resp.status_code == 200
    assert resp.json()["files_saved"] == 2
    assert (env.tmp_path / "sess1" / "modules" / "net" / "main.tf").exists()


def test_path_traversal_in_files_rejected(make_client):
    env = make_client()
    resp = env.client.post(
        "/api/tofu/sess1/fmt",
        json={"files": [{"path": "../../etc/passwd", "content": "pwned"}]},
    )
    assert resp.status_code == 400
    assert not (env.tmp_path.parent.parent / "etc" / "passwd").exists()
    assert env.runner.calls == []


def test_too_many_files_rejected(make_client):
    env = make_client()
    files = [{"path": f"f{i}.tf", "content": ""} for i in range(tofu_mod.MAX_FILES + 1)]
    resp = env.client.post("/api/tofu/sess1/fmt", json={"files": files})
    assert resp.status_code == 413
    assert env.runner.calls == []


# ---------------------------------------------------------------------------
# input validation / transport errors
# ---------------------------------------------------------------------------


def test_invalid_session_id_rejected(make_client):
    env = make_client()
    resp = env.client.post("/api/tofu/bad!!id/fmt", json={})
    assert resp.status_code == 400
    assert "session_id" in resp.text.lower()
    # Hostile ids must not consume quota nor reach the runner.
    assert env.stage_limiter.calls == 0
    assert env.runner.calls == []


def test_unknown_stage_rejected(make_client):
    env = make_client()
    resp = env.client.post("/api/tofu/sess1/teleport", json={})
    assert resp.status_code == 400
    assert "teleport" in resp.text
    assert env.runner.calls == []


def test_payload_too_large_413(make_client):
    env = make_client()
    resp = env.client.post(
        "/api/tofu/sess1/fmt",
        json={"attempt": 1},
        headers={"Content-Length": str(tofu_mod.MAX_PAYLOAD_BYTES + 1)},
    )
    assert resp.status_code == 413
    assert env.runner.calls == []


def test_rate_limit_429(make_client):
    env = make_client(allowed=False)
    resp = env.client.post("/api/tofu/sess1/fmt", json={})
    assert resp.status_code == 429
    assert "too many" in resp.json()["detail"].lower()
    assert env.runner.calls == []


# ---------------------------------------------------------------------------
# authorization
# ---------------------------------------------------------------------------


def test_unauthorized_meta_owner_denied_403(make_client):
    env = make_client(user=MALORY_USER)
    resp = env.client.post("/api/tofu/sess1/fmt", json={})
    assert resp.status_code == 403
    assert env.runner.calls == []


def test_no_meta_falls_back_to_project_rbac(make_client):
    # No meta file for sess9 and no adapter => nobody is authorized.
    denied = make_client()
    resp = denied.client.post("/api/tofu/sess9/fmt", json={})
    assert resp.status_code == 403
    assert denied.runner.calls == []

    # Owner-scoped get_project hits => allowed, and the audit row is written.
    adapter = FakeAdapter(project={"id": "proj-9", "user_id": OWNER_UID})
    granted = make_client(adapter=adapter)
    ok = granted.client.post("/api/tofu/sess9/validate", json={})
    assert ok.status_code == 200
    assert ok.json()["session_id"] == "sess9"
    assert len(adapter.audit_calls) == 1
    entry = adapter.audit_calls[0]
    assert entry["user_id"] == OWNER_UID
    assert entry["log"]["action"] == "tofu.validate"
    assert entry["log"]["resource_type"] == "tofu_session"
    assert entry["log"]["resource_id"] == "sess9"
    assert entry["log"]["details"]["exit_code"] == 0
    assert entry["log"]["details"]["files_saved"] == 0


def test_meta_project_id_grants_via_rbac(make_client):
    env = make_client(adapter=FakeAdapter(project={"id": "proj-1", "user_id": OWNER_UID}))
    # Rewrite the meta so only the project link authorizes the caller.
    (env.tmp_path / "sess1" / tofu_mod.META_FILENAME).write_text(
        json.dumps({"user_id": "someone-else", "project_id": "proj-1"}), encoding="utf-8"
    )
    # Plan eligibility gate (t_a57ecf02): seed passed-validate evidence.
    tofu_mod._last_results["sess1:validate"] = {"ok": True}
    resp = env.client.post("/api/tofu/sess1/plan", json={})
    assert resp.status_code == 200
    assert resp.json()["stage"] == "plan"


def test_corrupt_meta_is_not_a_bypass(make_client):
    env = make_client()
    (env.tmp_path / "sess1" / tofu_mod.META_FILENAME).write_text("{not-json", encoding="utf-8")
    resp = env.client.post("/api/tofu/sess1/fmt", json={})
    assert resp.status_code == 403
    assert env.runner.calls == []


# ---------------------------------------------------------------------------
# status endpoint
# ---------------------------------------------------------------------------


def test_status_endpoint_reports_workspace_and_last_stage(make_client):
    env = make_client()
    post = env.client.post(
        "/api/tofu/sess1/validate",
        json={"files": [{"path": "main.tf", "content": "x = 1\n"}]},
    )
    assert post.status_code == 200

    resp = env.client.get("/api/tofu/sess1/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["session_id"] == "sess1"
    assert body["workspace_exists"] is True
    assert "main.tf" in body["files"]
    assert body["file_count"] >= 1
    assert body["last_stage"]["stage"] == "validate"
    assert body["runner"]["workspace_root"] == str(env.tmp_path)
    assert env.status_limiter.calls == 1
    assert env.status_limiter.endpoints == ["tofu_status"]


def test_status_endpoint_missing_workspace(make_client):
    # Authorized through the project-RBAC fallback (no meta file needed) while
    # the sandbox directory simply does not exist yet.
    adapter = FakeAdapter(project={"id": "sess-none", "user_id": OWNER_UID})
    env = make_client(adapter=adapter)
    resp = env.client.get("/api/tofu/sess-none/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["workspace_exists"] is False
    assert body["files"] == []
    assert body["file_count"] == 0
    assert body["last_stage"] is None

    # Meta-only session: authorized, directory present, but no visible files
    # (dot-files such as the meta file are filtered out of the listing).
    _write_meta(env.tmp_path, "sess-empty", {"user_id": OWNER_UID, "project_id": "proj-1"})
    empty = env.client.get("/api/tofu/sess-empty/status")
    assert empty.status_code == 200
    assert empty.json()["workspace_exists"] is True
    assert empty.json()["files"] == []


# ---------------------------------------------------------------------------
# failure propagation (never a silent success)
# ---------------------------------------------------------------------------


def test_validate_failure_body_carries_diagnostics(make_client):
    env = make_client(failing=True)
    resp = env.client.post("/api/tofu/sess1/validate", json={})

    # The stage DID execute, so the transport answer stays 200 …
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is False
    assert body["exit_code"] == 1
    assert len(body["diagnostics"]) == 1
    assert body["diagnostics"][0]["message"] == "Reference to undeclared input variable"


def test_audit_failures_never_break_the_call(monkeypatch, tmp_path):
    class ExplodingAdapter(FakeAdapter):
        async def create_audit_log(self, user_id, log):
            raise RuntimeError("audit store down")

    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    _PRISTINE_GET_RUNNER.cache_clear()
    _write_meta(tmp_path, "sess1", {"user_id": OWNER_UID, "project_id": "proj-1"})
    runner = FakeRunner(tmp_path)
    monkeypatch.setattr(tofu_mod, "get_runner", lambda: runner)
    monkeypatch.setattr(tofu_mod, "stage_limiter", StubLimiter())
    monkeypatch.setattr(tofu_mod, "status_limiter", StubLimiter())
    monkeypatch.setattr(
        tofu_mod, "db_provider", SimpleNamespace(adapter=ExplodingAdapter())
    )
    app = FastAPI()
    app.include_router(tofu_mod.router)
    app.dependency_overrides[verify_access_token] = lambda: dict(DEFAULT_USER)
    client = TestClient(app)

    resp = client.post("/api/tofu/sess1/fmt", json={})
    assert resp.status_code == 200
    assert resp.json()["ok"] is True


# ---------------------------------------------------------------------------
# shared security helpers
# ---------------------------------------------------------------------------


def test_workspace_security_unit(monkeypatch):
    with pytest.raises(HTTPException) as excinfo:
        validate_path("../x")
    assert excinfo.value.status_code == 400

    with pytest.raises(HTTPException):
        validate_path("/etc/passwd")

    assert validate_path("a/b.tf") == "a/b.tf"

    monkeypatch.setattr(ws_mod, "db_provider", SimpleNamespace(adapter=None))
    assert not _run(check_edit_permissions("proj-1", DEFAULT_USER))

    monkeypatch.setattr(
        ws_mod, "db_provider", SimpleNamespace(adapter=FakeAdapter(project={"id": "p"}))
    )
    assert _run(check_edit_permissions("proj-1", DEFAULT_USER))


# ---------------------------------------------------------------------------
# legacy router surface (regression guards for routers/code.py)
# ---------------------------------------------------------------------------


def test_code_router_keeps_backward_compatible_surface():
    import routers.code as code_mod
    import utils.workspace_security as ws

    assert code_mod.validate_path is ws.validate_path
    assert code_mod.check_edit_permissions is ws.check_edit_permissions
    assert not hasattr(code_mod, "docker")
    sid = code_mod._adhoc_session_id('resource "a" {}')
    assert sid.startswith(code_mod.ADHOC_PREFIX)
    assert sid == code_mod._adhoc_session_id('resource "a" {}')
    assert sid != code_mod._adhoc_session_id('resource "b" {}')

    routes = {getattr(route, "path", "") for route in code_mod.router.routes}
    assert "/api/code/save" in routes
    assert "/api/code/format" in routes
    assert "/api/code/validate" in routes
    # VFY-0.4 removed the docker-backed language-server websocket entirely.
    assert not [route for route in code_mod.router.routes if "lsp" in route.path]
