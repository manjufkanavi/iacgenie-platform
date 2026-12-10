# SPDX-License-Identifier: MPL-2.0
"""Router-level tests for VFY-3.4 ``POST /api/tofu/{session_id}/sim-policy``.

Doubling strategy cloned from tests/test_tofu_router_sim.py: no database, no Redis, no
real ``tofu`` binary. Three seams are neutralised the same way the sibling sim suite does
it:

  * authentication - ``app.dependency_overrides[verify_access_token]`` returns a canned user;
  * rate limiting - ``tofu_mod.stage_limiter`` / ``status_limiter`` become recording stubs;
  * the sim policy resolver - ``services.sim_profiles.resolve_policy`` returns a crafted
    :class:`~services.sim_profiles.SimPolicy` so the effective-posture half of the answer is
    dictated by the test, never by a database round trip.

On top of that the db adapter double grows the two methods this endpoint owns
(``get_generation_job`` / ``update_generation_job``) and RECORDS every call, so the tests can
pin the exact persisted dictionary. Session authorization rides on the workspace meta file
(``_write_meta``), exactly like the neighbour suite.

Run with::

    cd platform/backend && python3 -m pytest tests/test_sim_policy_endpoint.py -q
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # platform/backend

import routers.tofu as tofu_mod  # noqa: E402
import utils.workspace_security as ws_mod  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services import sim_profiles as sp  # noqa: E402

OWNER_UID = "uid-alice"
OTHER_UID = "uid-bob"
DEFAULT_USER = {"uid": OWNER_UID, "email": "alice@example.com", "role": "user"}

FLOCI_EP = "http://floci.invalid:4566"

#: Sentinel meaning "hand back no generation-job row at all".
_MISSING_ROW = "__missing__"
#: Sentinel meaning "build a plausible generation-job row from the session id".
_AUTO_JOB_ROW = "__auto__"


# ---------------------------------------------------------------------------
# doubles
# ---------------------------------------------------------------------------


class RunnerStub:
    """Only ``workspace_root`` matters here: it feeds session authorization."""

    def __init__(self, workspace_root):
        self.workspace_root = str(workspace_root)
        self.commands = []


class StubLimiter:
    """Records invocations and answers with a fixed decision (as in the sim suite)."""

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
    """Generation-job store double + audit sink; every call is recorded."""

    def __init__(self, job_row=_MISSING_ROW, update_result=True, update_exc=None, read_exc=None):
        #: Row returned by get_generation_job (None => "no such row").
        self.job_row = None if job_row is _MISSING_ROW else job_row
        self.update_result = update_result
        self.update_exc = update_exc
        self.read_exc = read_exc
        self.job_reads = []
        self.updates = []
        self.audit_calls = []

    async def get_generation_job(self, job_id):
        self.job_reads.append(job_id)
        if self.read_exc is not None:
            raise self.read_exc
        return self.job_row

    async def update_generation_job(self, job_id, updates):
        self.updates.append({"session_id": job_id, "updates": updates})
        if self.update_exc is not None:
            raise self.update_exc
        return self.update_result

    async def create_audit_log(self, user_id, log):
        self.audit_calls.append({"user_id": user_id, "log": log})
        return "audit-1"

    # -- convenience assertions helpers ------------------------------------
    @property
    def last_update(self):
        return self.updates[-1]["updates"] if self.updates else None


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
    """Authenticated TestClient + recording adapter double + canned sim policy."""

    def _make(
        *,
        session_id="sess1",
        job_row=_AUTO_JOB_ROW,
        update_result=True,
        update_exc=None,
        read_exc=None,
        policy=None,
        user=None,
        allowed=True,
        owner_uid=OWNER_UID,
    ):
        monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
        runner = RunnerStub(tmp_path)
        monkeypatch.setattr(tofu_mod, "get_runner", lambda: runner)
        _write_meta(tmp_path, session_id, {"user_id": owner_uid, "project_id": "proj-1"})

        stage_limiter = StubLimiter(allowed=allowed)
        status_limiter = StubLimiter(allowed=True)
        monkeypatch.setattr(tofu_mod, "stage_limiter", stage_limiter)
        monkeypatch.setattr(tofu_mod, "status_limiter", status_limiter)

        if job_row == _AUTO_JOB_ROW:
            job_row = {"id": session_id, "sim_target": "none", "sim_profile_id": None}

        adapter = FakeAdapter(
            job_row=job_row,
            update_result=update_result,
            update_exc=update_exc,
            read_exc=read_exc,
        )
        provider_double = SimpleNamespace(adapter=adapter)
        monkeypatch.setattr(tofu_mod, "db_provider", provider_double)
        monkeypatch.setattr(ws_mod, "db_provider", provider_double)
        tofu_mod._last_results.clear()

        # The effective policy is dictated by the test, never looked up for real.
        resolved = policy or sp.SimPolicy(
            sim_target="floci",
            sim_enabled=True,
            sim_profile_id="transform",
            floci_endpoint=FLOCI_EP,
        )

        async def _resolve_policy(sid):
            return resolved

        monkeypatch.setattr(sp, "resolve_policy", _resolve_policy)

        app = FastAPI()
        app.include_router(tofu_mod.router)
        app.dependency_overrides[verify_access_token] = lambda: dict(user or DEFAULT_USER)
        client = TestClient(app)
        return SimpleNamespace(
            client=client,
            tmp_path=tmp_path,
            adapter=adapter,
            runner=runner,
            stage_limiter=stage_limiter,
            status_limiter=status_limiter,
            session_id=session_id,
        )

    return _make


def _post(env, body, session_id=None):
    sid = session_id or env.session_id
    return env.client.post(f"/api/tofu/{sid}/sim-policy", json=body)


# ---------------------------------------------------------------------------
# happy path
# ---------------------------------------------------------------------------


def test_sim_policy_happy_path_persists_intent_and_echoes_effective_policy(make_client):
    env = make_client()

    resp = _post(env, {"sim_target": "floci", "sim_profile_id": "transform"})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body == {
        "session_id": "sess1",
        "updated": {"sim_target": "floci", "sim_profile_id": "transform"},
        "policy": {
            "sim_target": "floci",
            "sim_enabled": True,
            "sim_profile_id": "transform",
            "floci_endpoint": FLOCI_EP,
        },
    }

    # Exactly the documented write: both keys, nothing else sneaking along.
    assert env.adapter.job_reads == ["sess1"]
    assert env.adapter.updates == [
        {"session_id": "sess1", "updates": {"sim_target": "floci", "sim_profile_id": "transform"}}
    ]

    # Best-effort audit trail fired (shared _audit projection: stage + subject only).
    assert len(env.adapter.audit_calls) == 1
    log = env.adapter.audit_calls[0]["log"]
    assert log["action"] == "tofu.sim_policy"
    assert log["resource_type"] == "tofu_session"
    assert log["resource_id"] == "sess1"
    assert log["details"]["stage"] == "sim_policy"
    assert log["details"]["session_id"] == "sess1"
    assert log["details"]["files_saved"] == 0

    # Rate limited under the dedicated bucket name.
    assert env.stage_limiter.endpoints == ["tofu_sim_policy"]


def test_sim_policy_without_profile_stores_null_profile(make_client):
    env = make_client()

    resp = _post(env, {"sim_target": "floci"})

    assert resp.status_code == 200, resp.text
    assert env.adapter.last_update == {"sim_target": "floci", "sim_profile_id": None}
    assert resp.json()["updated"] == {"sim_target": "floci", "sim_profile_id": None}


@pytest.mark.parametrize("profile_id", sorted(sp.PROFILES))
def test_sim_policy_accepts_every_known_profile(make_client, profile_id):
    env = make_client()

    resp = _post(env, {"sim_target": "floci", "sim_profile_id": profile_id})

    assert resp.status_code == 200, resp.text
    assert env.adapter.last_update["sim_profile_id"] == profile_id


def test_sim_policy_turn_off_forces_null_profile(make_client):
    """``sim_target='none'`` must never leave a stale profile behind."""
    env = make_client()

    resp = _post(env, {"sim_target": "none", "sim_profile_id": "transform"})

    assert resp.status_code == 200, resp.text
    assert env.adapter.updates == [
        {"session_id": "sess1", "updates": {"sim_target": "none", "sim_profile_id": None}}
    ]
    assert resp.json()["updated"] == {"sim_target": "none", "sim_profile_id": None}


def test_sim_policy_reports_resolver_view_even_when_db_disagrees(make_client):
    """The echoed ``policy`` is whatever the resolver says (env overlay wins)."""
    env = make_client(
        policy=sp.SimPolicy(
            sim_target="floci",
            sim_enabled=False,
            sim_profile_id="plan-only",
            floci_endpoint=FLOCI_EP,
        )
    )

    resp = _post(env, {"sim_target": "floci", "sim_profile_id": "plan-only"})

    assert resp.status_code == 200, resp.text
    assert resp.json()["policy"] == {
        "sim_target": "floci",
        "sim_enabled": False,
        "sim_profile_id": "plan-only",
        "floci_endpoint": FLOCI_EP,
    }
    # Intent and effective posture are separate facts: both travel together.
    assert resp.json()["updated"] == {"sim_target": "floci", "sim_profile_id": "plan-only"}


# ---------------------------------------------------------------------------
# validation refusals (nothing is written)
# ---------------------------------------------------------------------------


def test_sim_policy_rejects_unknown_sim_target(make_client):
    env = make_client()

    resp = _post(env, {"sim_target": "aws", "sim_profile_id": "transform"})

    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert "floci" in detail and "none" in detail  # quotable guidance
    assert env.adapter.job_reads == []
    assert env.adapter.updates == []
    assert env.adapter.audit_calls == []


def test_sim_policy_rejects_empty_sim_target(make_client):
    env = make_client()

    resp = _post(env, {"sim_target": ""})

    assert resp.status_code == 400
    assert env.adapter.updates == []


def test_sim_policy_requires_sim_target_field(make_client):
    env = make_client()

    resp = _post(env, {})

    assert resp.status_code == 422  # pydantic rejects a missing required field
    assert env.adapter.updates == []


def test_sim_policy_rejects_unknown_profile_and_quotes_valid_ids(make_client):
    env = make_client()

    resp = _post(env, {"sim_target": "floci", "sim_profile_id": "enterprise"})

    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert "enterprise" in detail
    for known in sp.PROFILES:
        assert known in detail  # every valid id is quoted back to the caller
    assert env.adapter.job_reads == []
    assert env.adapter.updates == []


# ---------------------------------------------------------------------------
# persistence failures
# ---------------------------------------------------------------------------


def test_sim_policy_missing_job_row_is_404(make_client):
    env = make_client(job_row=None)

    resp = _post(env, {"sim_target": "floci", "sim_profile_id": "transform"})

    assert resp.status_code == 404
    detail = resp.json()["detail"]
    assert "no generation job row" in detail
    assert "cannot be provisioned" in detail
    assert env.adapter.updates == []  # no blind write against a missing row
    assert env.adapter.audit_calls == []


def test_sim_policy_non_dict_job_row_is_404(make_client):
    env = make_client(job_row=["surprise", "shape"])

    resp = _post(env, {"sim_target": "floci"})

    assert resp.status_code == 404
    assert env.adapter.updates == []


def test_sim_policy_declined_write_is_500(make_client):
    env = make_client(update_result=False)

    resp = _post(env, {"sim_target": "floci", "sim_profile_id": "transform"})

    assert resp.status_code == 500
    assert "persist" in resp.json()["detail"].lower()
    assert env.adapter.audit_calls == []


def test_sim_policy_storage_exception_is_generic_500(make_client):
    env = make_client(update_exc=RuntimeError("pool exhausted dsn=postgres://pw@host"))

    resp = _post(env, {"sim_target": "floci", "sim_profile_id": "transform"})

    assert resp.status_code == 500
    body = resp.text
    # Internals never leak: no driver noise, no DSN, no traceback.
    assert "postgres://" not in body
    assert "pool exhausted" not in body
    assert "Traceback" not in body


def test_sim_policy_lookup_exception_is_generic_500(make_client):
    env = make_client(read_exc=RuntimeError("relation generation_jobs does not exist"))

    resp = _post(env, {"sim_target": "floci"})

    assert resp.status_code == 500
    assert "does not exist" not in resp.text
    assert env.adapter.updates == []


# ---------------------------------------------------------------------------
# guards inherited from the neighbourhood pattern
# ---------------------------------------------------------------------------


def test_sim_policy_enforces_the_rate_limit(make_client):
    env = make_client(allowed=False)

    resp = _post(env, {"sim_target": "floci"})

    assert resp.status_code == 429
    assert env.adapter.updates == []


def test_sim_policy_authorizes_the_session_owner_only(make_client):
    env = make_client(owner_uid=OTHER_UID)  # sandbox belongs to somebody else

    resp = _post(env, {"sim_target": "floci"})

    assert resp.status_code == 403
    assert env.adapter.job_reads == []
    assert env.adapter.updates == []


def test_sim_policy_rejects_hostile_session_id(make_client):
    env = make_client()

    # Survives routing but breaks the SESSION_ID_RE allow-list -> refused up front.
    resp = _post(env, {"sim_target": "floci"}, session_id="bad$id.with.punctuation!")

    assert resp.status_code == 400
    assert resp.json()["detail"] == "Invalid session_id"
    assert env.adapter.job_reads == []
    assert env.adapter.updates == []


def test_sim_policy_is_not_swallowed_by_the_stage_catch_all(make_client):
    """Ordering regression guard: the literal path must beat ``POST /{stage}``."""
    env = make_client()

    resp = _post(env, {"sim_target": "floci", "sim_profile_id": "transform"})

    assert "Unknown stage" not in resp.text
    assert resp.status_code == 200
    # Had the catch-all won, the runner would have been invoked instead of the DB.
    assert env.runner.commands == []
