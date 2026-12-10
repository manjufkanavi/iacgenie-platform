# SPDX-License-Identifier: MPL-2.0
"""GT-2: session ownership meta written at workflow start (fix 403 on generated sessions).

Defect under test
-----------------
``POST /api/workflow/start`` handed the generator a sandbox
``<WORKSPACE_ROOT>/<sid>`` but never wrote ``.iacgenie-tofu.json``.
``routers.tofu._authorize_session`` therefore fell through to
``check_edit_permissions(sid)`` - which treats the SESSION id as a PROJECT id -
and answered HTTP 403 for every freshly generated session, so the tofu stage
rail could not run on brand-new code.

Covered behaviour
-----------------
A. ``services.session_meta.write_session_owner_meta`` (pure unit level).
B. ``start_session`` writes the meta owned by the AUTHENTICATED principal.
C. A broken filesystem degrades to a WARNING, never a failed start.
D. ``resume_session`` HEALS orphan sessions without clobbering real owners.
E. Round trip: the file written by the START path alone is sufficient for
   ``_authorize_session`` (this is the actual acceptance criterion).

No database, no redis, no container runtime and no real ``tofu`` binary.
Doubles are reused/mirrored from ``tests/test_tofu_router.py``; router
functions are awaited directly (pattern from
``tests/unit/test_approve_skip_clarify_wiring.py``, ``asyncio_mode=auto``).
"""

import asyncio
import contextlib
import inspect
import json
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # platform/backend

import routers.tofu as tofu_mod  # noqa: E402
import routers.workflow as workflow_router  # noqa: E402
import utils.workspace_security as ws_mod  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services import session_meta  # noqa: E402
from services.tofu_runner import StageResult  # noqa: E402

SID = "gt2-session-0001"
UID = "uid-gt2-owner"
EMAIL = "owner@example.com"
PROJECT_ID = "proj-gt2"
OTHER_UID = "uid-gt2-other"
ROUNDTRIP_UID = "uid-gt2-roundtrip"

#: Doubles copied from tests/test_tofu_router.py so the acceptance tests speak
#: the exact same dialect as the existing tofu-router suite.
OWNER_UID = UID
DEFAULT_USER = {"uid": OWNER_UID, "email": EMAIL, "role": "user"}


# ---------------------------------------------------------------------------
# doubles
# ---------------------------------------------------------------------------


class FakeRunner:
    """Stand-in for TofuRunner bound to a temporary workspace root."""

    def __init__(self, workspace_root, max_concurrency=4):
        self.workspace_root = str(workspace_root)
        self.max_concurrency = max_concurrency
        self.calls = []

    async def run(self, session_id, command, attempt=1, timeout=None, extra_env=None):
        self.calls.append({"session_id": session_id, "command": command})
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
    """Rate-limiter double: always allows, records the endpoint seen."""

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
            "limit": 60,
            "remaining": 59,
            "reset_time": 0,
            "retry_after": self.retry_after,
            "window": 60,
        }


def _fake_session(session_id: str, user_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        id=session_id,
        build_id=session_id,
        user_id=user_id,
        status="CREATED",
        to_dict=lambda: {
            "id": session_id,
            "build_id": session_id,
            "user_id": user_id,
            "status": "CREATED",
        },
    )


async def _dag_never_runs(**kwargs):
    """Awaitable placeholder standing in for orchestrator.run(...)."""
    return {"state": "CAPTURED_NOT_RUN"}


def _meta_path(root: Path, session_id: str) -> Path:
    return Path(root) / session_id / session_meta.META_FILENAME


def _read_meta(root: Path, session_id: str) -> dict:
    return json.loads(_meta_path(root, session_id).read_text(encoding="utf-8"))


def _seed_meta(root: Path, session_id: str, meta: dict) -> Path:
    sess = Path(root) / session_id
    sess.mkdir(parents=True, exist_ok=True)
    path = sess / session_meta.META_FILENAME
    path.write_text(json.dumps(meta), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# collaborators of routers.workflow.start_session / resume_session
# ---------------------------------------------------------------------------


@contextlib.contextmanager
def stubbed_start(monkeypatch, *, sid: str = SID, owner_uid: str = UID):
    """Patch EVERY collaborator of ``start_session``; capture the DAG task.

    The background task is captured but NEVER executed: the captured coroutine
    is closed on the way out so pytest reports no "was never awaited" noise.
    """
    captured = []

    session_manager = MagicMock(name="session_manager")
    session_manager.create_session = AsyncMock(return_value=_fake_session(sid, owner_uid))

    orchestrator_cls = MagicMock(name="WorkflowOrchestrator")
    orchestrator_cls.return_value.run = MagicMock(side_effect=_dag_never_runs)

    provider = MagicMock(name="db_provider")
    provider.create_generation_job = AsyncMock(return_value={"id": sid})
    provider.get_model_config = AsyncMock(return_value=None)
    provider.list_model_configs = AsyncMock(return_value=[])

    def fake_create_task(coro, *args, **kwargs):
        captured.append(coro)
        return MagicMock(name="background-task")

    monkeypatch.setattr(workflow_router, "session_manager", session_manager)
    monkeypatch.setattr(workflow_router, "WorkflowOrchestrator", orchestrator_cls)
    monkeypatch.setattr(
        workflow_router, "resolve_checkpoint_postgres_url", MagicMock(return_value="")
    )
    monkeypatch.setattr(asyncio, "create_task", fake_create_task)

    try:
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch("app_factory.db_provider", provider))
            # start_session does `from main import global_broadcast` INLINE.
            stack.enter_context(
                patch.dict(
                    sys.modules,
                    {"main": SimpleNamespace(global_broadcast=MagicMock())},
                )
            )
            yield SimpleNamespace(
                captured=captured,
                session_manager=session_manager,
                orchestrator=orchestrator_cls,
                provider=provider,
            )
    finally:
        for item in captured:
            if inspect.iscoroutine(item):
                item.close()


@contextlib.contextmanager
def stubbed_resume(monkeypatch, *, sid: str = SID, owner_uid: str = UID):
    """Patch the collaborators of ``resume_session`` (no graph, no checkpoints)."""
    session_manager = MagicMock(name="session_manager")
    session_manager.get_session = AsyncMock(return_value=_fake_session(sid, owner_uid))

    orchestrator_cls = MagicMock(name="WorkflowOrchestrator")
    orchestrator_cls.return_value.resume = AsyncMock(
        return_value={"session_id": sid, "state": "CODING"}
    )

    monkeypatch.setattr(workflow_router, "session_manager", session_manager)
    monkeypatch.setattr(workflow_router, "WorkflowOrchestrator", orchestrator_cls)
    monkeypatch.setattr(
        workflow_router, "resolve_checkpoint_postgres_url", MagicMock(return_value="")
    )
    yield SimpleNamespace(
        session_manager=session_manager, orchestrator=orchestrator_cls
    )


def _http_request(path: str = "/api/workflow/start") -> Request:
    """A REAL starlette Request: slowapi rejects anything else for `request`."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.1"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"host", b"testserver")],
        "client": ("127.0.0.1", 5555),
        "server": ("testserver", 80),
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request(scope, receive)


def _start_body(**overrides):
    kwargs = {"prompt": "Provision an S3 bucket", "build_id": SID, "project_id": PROJECT_ID}
    kwargs.update(overrides)
    return workflow_router.StartSessionRequest(**kwargs)


async def _call_start(user=None, **body_overrides):
    return await workflow_router.start_session(
        request=_http_request("/api/workflow/start"),
        body=_start_body(**body_overrides),
        user=dict(user or {"uid": UID, "email": EMAIL}),
    )


async def _call_resume(user=None, sid: str = SID):
    return await workflow_router.resume_session(
        session_id=sid,
        request=_http_request(f"/api/workflow/{sid}/resume"),
        body=workflow_router.ResumeRequest(thread_id=None),
        user=dict(user or {"uid": UID, "email": EMAIL}),
    )


@pytest.fixture
def make_tofu_client(tmp_path, monkeypatch):
    """Authenticated TestClient over routers.tofu (mirrors test_tofu_router)."""

    def _make(user=None):
        monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
        runner = FakeRunner(tmp_path)
        monkeypatch.setattr(tofu_mod, "get_runner", lambda: runner)

        stage_limiter = StubLimiter()
        status_limiter = StubLimiter()
        monkeypatch.setattr(tofu_mod, "stage_limiter", stage_limiter)
        monkeypatch.setattr(tofu_mod, "status_limiter", status_limiter)

        # BOTH bindings are swapped: routers.tofu audits through db_provider
        # while utils.workspace_security resolves RBAC through the same name.
        provider_double = SimpleNamespace(adapter=None)
        monkeypatch.setattr(tofu_mod, "db_provider", provider_double)
        monkeypatch.setattr(ws_mod, "db_provider", provider_double)
        tofu_mod._last_results.clear()

        app = FastAPI()
        app.include_router(tofu_mod.router)
        app.dependency_overrides[verify_access_token] = lambda: dict(user or DEFAULT_USER)
        return SimpleNamespace(
            client=TestClient(app),
            tmp_path=tmp_path,
            runner=runner,
            status_limiter=status_limiter,
        )

    return _make


# ===========================================================================
# Group A - unit tests of services.session_meta.write_session_owner_meta
# ===========================================================================


def test_meta_happy_path_payload_and_return(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))

    ok = session_meta.write_session_owner_meta(
        SID, user_id=UID, email=EMAIL, project_id=PROJECT_ID
    )

    assert ok is True
    path = _meta_path(tmp_path, SID)
    assert path.is_file()
    meta = json.loads(path.read_text(encoding="utf-8"))
    assert meta["user_id"] == UID
    assert meta["email"] == EMAIL
    assert meta["project_id"] == PROJECT_ID
    assert meta["created_from_workflow"] is True
    stamp = datetime.fromisoformat(meta["created_at"])
    assert stamp.tzinfo is not None


def test_null_email_and_project_are_serialized_as_null(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))

    assert session_meta.write_session_owner_meta(SID, user_id=UID) is True

    meta = _read_meta(tmp_path, SID)
    assert "email" in meta and meta["email"] is None
    assert "project_id" in meta and meta["project_id"] is None
    assert meta["user_id"] == UID


def test_existing_meta_is_preserved_when_not_overwriting(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    path = _seed_meta(tmp_path, SID, {"user_id": "other", "project_id": "proj-old"})
    before = path.read_text(encoding="utf-8")

    ok = session_meta.write_session_owner_meta(SID, user_id=UID, email=EMAIL)

    assert ok is True
    assert path.read_text(encoding="utf-8") == before
    assert _read_meta(tmp_path, SID)["user_id"] == "other"


def test_overwrite_true_replaces_the_existing_meta(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    _seed_meta(tmp_path, SID, {"user_id": "other", "project_id": "proj-old"})

    ok = session_meta.write_session_owner_meta(
        SID, user_id=UID, email=EMAIL, project_id=PROJECT_ID, overwrite=True
    )

    assert ok is True
    meta = _read_meta(tmp_path, SID)
    assert meta["user_id"] == UID
    assert meta["project_id"] == PROJECT_ID
    assert meta["created_from_workflow"] is True


@pytest.mark.parametrize(
    "session_id,user_id",
    [("missing-user", ""), ("missing-user", None), ("", UID), ("", "")],
    ids=["empty-uid", "none-uid", "empty-sid", "blank-both"],
)
def test_missing_identity_writes_nothing(tmp_path, monkeypatch, session_id, user_id):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))

    ok = session_meta.write_session_owner_meta(session_id, user_id=user_id, email=EMAIL)

    assert ok is False
    assert list(tmp_path.iterdir()) == []


def test_oserror_while_writing_is_swallowed(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))

    def raiser(self, *args, **kwargs):
        raise OSError("sandbox mounted read-only")

    monkeypatch.setattr(Path, "write_text", raiser)

    assert session_meta.write_session_owner_meta(SID, user_id=UID) is False
    assert not _meta_path(tmp_path, SID).exists()


# ===========================================================================
# Group B - workflow start writes the meta for the AUTHENTICATED principal
# ===========================================================================


async def test_start_session_writes_meta_for_authenticated_principal(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    # The request model exposes NO identity field at all: the owner can only
    # come from the verified principal.
    assert not hasattr(_start_body(), "user_id")

    with stubbed_start(monkeypatch):
        resp = await _call_start()

    assert resp["success"] is True
    meta = _read_meta(tmp_path, SID)
    assert meta["user_id"] == UID
    assert meta["email"] == EMAIL
    assert meta["project_id"] == PROJECT_ID
    assert meta["created_from_workflow"] is True
    assert datetime.fromisoformat(meta["created_at"]).tzinfo is not None


async def test_start_session_meta_follows_a_different_principal(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    other = {"uid": OTHER_UID, "email": "mallory@example.com"}

    with stubbed_start(monkeypatch, owner_uid=OTHER_UID):
        resp = await _call_start(user=other)

    assert resp["success"] is True
    meta = _read_meta(tmp_path, SID)
    assert meta["user_id"] == OTHER_UID
    assert meta["email"] == "mallory@example.com"
    assert meta["user_id"] != UID


# ===========================================================================
# Group C - a failing meta write must never break the start
# ===========================================================================


async def test_meta_write_failure_does_not_break_start(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))

    def raiser(self, *args, **kwargs):
        raise OSError("sandbox mounted read-only")

    monkeypatch.setattr(Path, "write_text", raiser)

    with stubbed_start(monkeypatch):
        resp = await _call_start()

    assert resp["success"] is True
    assert not _meta_path(tmp_path, SID).exists()


# ===========================================================================
# Group D - resume heals orphans without clobbering real owners
# ===========================================================================


async def test_resume_heals_orphan_session(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    assert not _meta_path(tmp_path, SID).exists()

    with stubbed_resume(monkeypatch):
        resp = await _call_resume()

    assert resp["success"] is True
    assert _meta_path(tmp_path, SID).is_file()
    assert _read_meta(tmp_path, SID)["user_id"] == UID


async def test_resume_does_not_clobber_an_existing_owner(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    path = _seed_meta(tmp_path, SID, {"user_id": "other-owner", "project_id": "proj-old"})

    with stubbed_resume(monkeypatch):
        resp = await _call_resume()

    assert resp["success"] is True
    assert _read_meta(tmp_path, SID)["user_id"] == "other-owner"
    assert "created_from_workflow" not in _read_meta(tmp_path, SID)
    assert path.is_file()


async def test_resume_enforces_ownership_and_writes_no_meta(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))

    with stubbed_resume(monkeypatch, owner_uid=OTHER_UID):
        with pytest.raises(HTTPException) as excinfo:
            await _call_resume()

    assert excinfo.value.status_code == 403
    assert not _meta_path(tmp_path, SID).exists()
    assert list(tmp_path.iterdir()) == []


# ===========================================================================
# Group E - THE acceptance behaviour: stage API authorization round trip
# ===========================================================================


def test_stage_api_accepts_the_meta_written_by_hand(make_tofu_client):
    env = make_tofu_client()
    session_meta.write_session_owner_meta(
        SID, user_id=OWNER_UID, email="alice@example.com", project_id=None
    )

    resp = env.client.get(f"/api/tofu/{SID}/status")

    assert resp.status_code == 200
    body = resp.json()
    assert body["session_id"] == SID
    assert body["workspace_exists"] is True
    assert env.status_limiter.endpoints == ["tofu_status"]


def test_stage_api_rejects_an_unrelated_principal(make_tofu_client):
    env = make_tofu_client(
        user={"uid": "totally-unrelated-uid", "email": "x@example.com", "role": "user"}
    )
    session_meta.write_session_owner_meta(
        SID, user_id=OWNER_UID, email="alice@example.com", project_id=None
    )

    resp = env.client.get(f"/api/tofu/{SID}/status")

    assert resp.status_code == 403


async def test_full_round_trip_start_then_stage_api(
    tmp_path, monkeypatch, make_tofu_client
):
    """The file written by POST /api/workflow/start alone authorizes /api/tofu/*."""
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    rt_user = {"uid": ROUNDTRIP_UID, "email": "rt@example.com", "role": "user"}
    env = make_tofu_client(user=rt_user)

    with stubbed_start(monkeypatch, owner_uid=ROUNDTRIP_UID):
        resp = await _call_start(user={"uid": ROUNDTRIP_UID, "email": rt_user["email"]})

    assert resp["success"] is True
    assert _meta_path(tmp_path, SID).is_file()

    status = env.client.get(f"/api/tofu/{SID}/status")
    assert status.status_code == 200
    assert status.json()["runner"]["workspace_root"] == str(tmp_path)

    # ... and someone else still cannot drive the stages of that session.
    nosy = make_tofu_client(
        user={"uid": "totally-unrelated-uid", "email": "x@example.com", "role": "user"}
    ).client.get(f"/api/tofu/{SID}/status")
    assert nosy.status_code == 403
