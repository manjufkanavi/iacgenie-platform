# SPDX-License-Identifier: MPL-2.0
"""Router-level tests for the F7.9 rollback surface in ``routers/tofu.py``.

Companion to ``tests/test_tofu_router.py`` (whose doubles + fixture pattern are
cloned here): the apply-time safety-net capture and the two rollback endpoints,
exercised WITHOUT a database, redis, container runtime or real ``tofu`` binary.

Covered:
  * the pre-apply capture hook: descriptor disclosed on success, FAIL-CLOSED
    503 when the capture faults (runner never invoked, run row closed), and
    honest degradation-with-disclosure when the process has no database;
  * ``GET  /{session_id}/rollback-artifacts`` shape;
  * ``POST /{session_id}/rollback``: default/explicit target selection, the
    pre_restore safety backup taken FIRST (with ``restored_from_id`` binding),
    verified state restore, wipe-first code restore, approval revocation,
    consumption marking, and every refusal path (404 wrong session, 409 no
    state bytes, 404 no candidates, 503 safety-backup fault, 409 state-restore
    fault changing nothing, partial code restore disclosed as such);
  * authorization: a stranger to the session gets 403 on both endpoints.

Run with::

    cd platform/backend && env -u PYTHONPATH python3 -m pytest tests/test_tofu_rollback.py -q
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
from services.rollback_artifacts import CaptureError, RestoreError  # noqa: E402
from services.tofu_runner import StageResult  # noqa: E402

OWNER_UID = "***"
DEFAULT_USER = {"uid": OWNER_UID, "email": "alice@example.com", "role": "user"}
MALORY_USER = {"uid": "uid-mallory", "email": "mallory@example.com", "role": "user"}

SESSION = "sess1"


# ---------------------------------------------------------------------------
# doubles (clones of test_tofu_router.py's, extended for the F7.9 seams)
# ---------------------------------------------------------------------------


class FakeRunner:
    """Stand-in for TofuRunner: records calls, returns a canned success."""

    def __init__(self, workspace_root, max_concurrency=4):
        self.workspace_root = str(workspace_root)
        self.max_concurrency = max_concurrency
        self.calls = []

    async def run(self, session_id, command, attempt=1, timeout=None, extra_env=None):
        self.calls.append({"session_id": session_id, "command": command, "attempt": attempt})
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
    def __init__(self, allowed=True):
        self.allowed = allowed
        self.calls = 0

    def check_rate_limit(self, request, endpoint=None):
        self.calls += 1
        return {
            "allowed": self.allowed,
            "limit": 10,
            "remaining": 9 if self.allowed else 0,
            "reset_time": 0,
            "retry_after": 0,
            "window": 60,
        }


class RecordingAdapter:
    """Truth-y stand-in for the DB adapter (presence is what the policy keys on),
    with the two RBAC/audit verbs ``utils.workspace_security`` may call."""

    def __init__(self, project=None):
        self._project = project
        self.audit_calls = []

    async def get_project(self, user_id, project_id):
        return self._project

    async def create_audit_log(self, user_id, log):
        self.audit_calls.append({"user_id": user_id, "log": log})
        return "audit-1"


class CaptureRecorder:
    """Async double for ``rollback_artifacts.capture_snapshot``."""

    def __init__(self, result=None, raises=None):
        self.result = result if result is not None else {"artifact_id": "cap-1"}
        self.raises = raises
        self.calls = []

    async def __call__(self, **kwargs):
        self.calls.append(kwargs)
        if self.raises is not None:
            raise self.raises
        return dict(self.result)


class CallableRecorder:
    """Async double for the restore/mark/revoke seams."""

    def __init__(self, result=None, raises=None):
        self.result = result
        self.raises = raises
        self.calls = []

    async def __call__(self, *args, **kwargs):
        self.calls.append({"args": args, "kwargs": kwargs})
        if self.raises is not None:
            raise self.raises
        return self.result


def _ledger_row(**overrides):
    row = {
        "id": "art-1",
        "project_id": "proj-1",
        "session_id": SESSION,
        "artifact_seq": 3,
        "purpose": "pre_apply",
        "storage": "fs",
        "locator": "_rollbacks/proj-1/20261210-000000-abcd1234",
        "state_bucket": None,
        "state_sha256": "ab" * 32,
        "state_size_bytes": 128,
        "state_present": True,
        "code_sha256": "cd" * 32,
        "code_size_bytes": 64,
        "code_file_count": 2,
        "plan_sha256": "ef" * 32,
        "plan_size_bytes": 32,
        "approved_plan_sha256": "12" * 32,
        "apply_run_id": "run-9",
        "actor_uid": None,
        "rolled_back_at": None,
        "rolled_back_by": None,
        "restored_from_id": None,
        "retained_until": None,
        "created_at": "2026-12-10T00:00:00",
    }
    row.update(overrides)
    return row


def _write_meta(workspace_root: Path, session_id: str, meta: dict) -> Path:
    sess = workspace_root / session_id
    sess.mkdir(parents=True, exist_ok=True)
    (sess / tofu_mod.META_FILENAME).write_text(json.dumps(meta), encoding="utf-8")
    return sess


# ---------------------------------------------------------------------------
# fixture factory (cloned from test_tofu_router.py, apply-gate seams neutralised)
# ---------------------------------------------------------------------------


@pytest.fixture
def make_client(tmp_path, monkeypatch):
    """Authenticated TestClient + every F7.9 seam replaced by a recorder."""

    def _make(user=None, adapter=None):
        monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
        getter = getattr(tofu_mod.get_runner, "cache_clear", None)
        if getter is not None:
            getter()
        _write_meta(tmp_path, SESSION, {"user_id": OWNER_UID, "project_id": "proj-1"})

        runner = FakeRunner(tmp_path)
        monkeypatch.setattr(tofu_mod, "get_runner", lambda: runner)
        monkeypatch.setattr(tofu_mod, "stage_limiter", StubLimiter())
        monkeypatch.setattr(tofu_mod, "status_limiter", StubLimiter())

        provider_double = SimpleNamespace(adapter=adapter)
        monkeypatch.setattr(tofu_mod, "db_provider", provider_double)
        monkeypatch.setattr(ws_mod, "db_provider", provider_double)
        tofu_mod._last_results.clear()

        # --- apply-gate seams: everything the hook sits behind answers YES -----
        async def _gate_ok(session_id, latest_sha):
            return (True, "")

        async def _budget_noop(*args, **kwargs):
            return None

        async def _plan_entry_none(session_id):
            return None

        async def _audit_noop(user, request, session_id, stage, result_dict, files_saved):
            return None

        def _run_start(session_id, stage, attempt):
            return "run-1"

        finished = []

        def _run_finish(run_id, result_dict):
            finished.append({"run_id": run_id, "result": result_dict})

        async def _approval_sha(session_id):
            return {"plan_sha256": "12" * 32, "approved_by": OWNER_UID}

        async def _revoke_true(session_id):
            return True

        monkeypatch.setattr(tofu_mod.plan_approval_service, "check_apply_gate", _gate_ok)
        monkeypatch.setattr(tofu_mod.plan_approval_service, "get_plan_approval", _approval_sha)
        monkeypatch.setattr(tofu_mod.plan_approval_service, "revoke_plan_approval", _revoke_true)
        monkeypatch.setattr(tofu_mod, "_enforce_budget_gate", _budget_noop)
        monkeypatch.setattr(tofu_mod, "_latest_plan_entry", _plan_entry_none)
        monkeypatch.setattr(tofu_mod, "_audit", _audit_noop)
        monkeypatch.setattr(tofu_mod, "_persist_run_start", _run_start)
        monkeypatch.setattr(tofu_mod, "_persist_run_finish", _run_finish)

        # Neighbouring post-run seams (F2.3 state ledger, plan pipeline hook) are
        # OUT of F7.9's scope and reach for repositories/MinIO: neutralise them so
        # these tests exercise MY hook and nothing else.
        async def _state_version_noop(session_id_, user_):
            return None

        async def _plan_hook_noop(*args, **kwargs):
            return None

        monkeypatch.setattr(tofu_mod, "_capture_state_version", _state_version_noop)
        monkeypatch.setattr(tofu_mod, "_plan_pipeline_hook", _plan_hook_noop)

        async def _lifecycle_noop(*args, **kwargs):
            return {}

        monkeypatch.setattr(
            tofu_mod.sim_lifecycle, "record_apply_lifecycle", _lifecycle_noop
        )

        # sim guard: permissive native profile, no transform (skips validate)
        monkeypatch.setattr(
            tofu_mod.sim_profiles, "analyze_stack", lambda ws_dir: {"resources": []}
        )

        async def _resolve_policy(session_id):
            return SimpleNamespace(sim_target="none", floci_endpoint="http://floci.invalid")

        monkeypatch.setattr(tofu_mod.sim_profiles, "resolve_policy", _resolve_policy)
        monkeypatch.setattr(
            tofu_mod.sim_profiles, "decide_profile", lambda policy, analysis: SimpleNamespace(id="native", transform=False)
        )
        monkeypatch.setattr(tofu_mod.sim_profiles, "apply_guard", lambda policy, profile: None)

        # --- F7.9 service seams -------------------------------------------------
        capture = CaptureRecorder()
        monkeypatch.setattr(tofu_mod.rollback_artifacts, "capture_snapshot", capture)
        seamy = {
            "list_artifacts": CallableRecorder(result=[]),
            "get_artifact": CallableRecorder(result=None),
            "restore_state": CallableRecorder(result={"target": "local", "sha256_verified": True, "size_bytes": 128}),
            "restore_code": CallableRecorder(result={"restored": ["main.tf"], "skipped": [], "wiped": 1}),
            "mark_rolled_back": CallableRecorder(result=True),
        }
        for name, double in seamy.items():
            monkeypatch.setattr(tofu_mod.rollback_artifacts, name, double)

        app = FastAPI()
        app.include_router(tofu_mod.router)
        app.dependency_overrides[verify_access_token] = lambda: dict(user or DEFAULT_USER)
        client = TestClient(app)
        return SimpleNamespace(
            client=client,
            tmp_path=tmp_path,
            runner=runner,
            capture=capture,
            finished=finished,
            **seamy,
        )

    return _make


# ---------------------------------------------------------------------------
# the apply-time capture hook
# ---------------------------------------------------------------------------


def test_apply_captures_triad_and_discloses_descriptor(make_client):
    env = make_client(adapter=RecordingAdapter())
    resp = env.client.post(f"/api/tofu/{SESSION}/apply", json={"attempt": 1})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["rollback_artifact"]["captured"] is True
    assert len(env.capture.calls) == 1
    kwargs = env.capture.calls[0]
    assert kwargs["session_id"] == SESSION
    assert kwargs["purpose"] == "pre_apply"
    assert kwargs["workspace_root"] == str(env.tmp_path)
    assert kwargs["apply_run_id"] == "run-1"
    assert kwargs["approved_plan_sha256"] == "12" * 32
    assert kwargs["actor_uid"] == OWNER_UID
    assert [c["command"] for c in env.runner.calls] == ["apply"]


def test_apply_refused_503_when_capture_faults(make_client):
    env = make_client(adapter=RecordingAdapter())
    env.capture.raises = CaptureError("MinIO transport exploded")
    resp = env.client.post(f"/api/tofu/{SESSION}/apply", json={"attempt": 1})
    assert resp.status_code == 503, resp.text
    detail = resp.json()["detail"]
    assert detail["gate"] == "rollback_artifact"
    assert "MinIO transport exploded" in detail["reason"]
    # The apply stayed INERT and the started run row was closed honestly.
    assert env.runner.calls == []
    assert env.finished and env.finished[0]["result"]["ok"] is False


def test_apply_degrades_with_disclosure_without_database(make_client):
    env = make_client(adapter=None)  # no DB in this process
    resp = env.client.post(f"/api/tofu/{SESSION}/apply", json={"attempt": 1})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["rollback_artifact"]["captured"] is False
    assert "no database" in body["rollback_artifact"]["reason"]
    assert env.capture.calls == []  # the seam was never reached
    assert [c["command"] for c in env.runner.calls] == ["apply"]


def test_non_apply_stages_never_capture(make_client):
    env = make_client(adapter=RecordingAdapter())
    # Plan eligibility gate (t_a57ecf02): seed passed-validate evidence.
    tofu_mod._last_results[f"{SESSION}:validate"] = {"ok": True}
    resp = env.client.post(f"/api/tofu/{SESSION}/plan", json={"attempt": 1})
    assert resp.status_code == 200, resp.text
    assert "rollback_artifact" not in resp.json()
    assert env.capture.calls == []


# ---------------------------------------------------------------------------
# GET /{session_id}/rollback-artifacts
# ---------------------------------------------------------------------------


def test_list_rollback_artifacts_shape(make_client):
    env = make_client(adapter=RecordingAdapter())
    env.list_artifacts.result = [_ledger_row(), _ledger_row(id="art-0", artifact_seq=2)]
    resp = env.client.get(f"/api/tofu/{SESSION}/rollback-artifacts")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["session_id"] == SESSION
    assert body["count"] == 2
    assert [row["id"] for row in body["artifacts"]] == ["art-1", "art-0"]
    assert env.list_artifacts.calls[0]["kwargs"] == {"session_id": SESSION}


# ---------------------------------------------------------------------------
# POST /{session_id}/rollback
# ---------------------------------------------------------------------------


def test_rollback_defaults_to_newest_usable_and_backs_up_first(make_client):
    env = make_client(adapter=RecordingAdapter())
    env.list_artifacts.result = [
        _ledger_row(id="art-1", artifact_seq=3),  # newest usable (list is DESC)
        _ledger_row(id="art-old", artifact_seq=1),
        _ledger_row(id="art-pre", purpose="pre_restore"),  # never a target
        _ledger_row(id="art-used", rolled_back_at="2026-12-09T00:00:00"),  # consumed
    ]
    env.capture.result = {"artifact_id": "safety-1", "purpose": "pre_restore"}
    resp = env.client.post(f"/api/tofu/{SESSION}/rollback", json={})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["rolled_back"] is True
    assert body["partial"] is False
    assert body["artifact"]["id"] == "art-1"
    assert body["safety_backup"]["artifact_id"] == "safety-1"
    assert body["approval_revoked"] is True
    assert "Re-run plan" in body["notice"]
    # The safety backup was captured BEFORE anything was restored, bound to the target.
    safety_call = env.capture.calls[0]
    assert safety_call["purpose"] == "pre_restore"
    assert safety_call["restored_from_id"] == "art-1"
    assert env.restore_state.calls[0]["args"][0]["id"] == "art-1"
    assert env.restore_code.calls
    assert env.mark_rolled_back.calls[0]["args"][0] == "art-1"


def test_rollback_explicit_artifact(make_client):
    env = make_client(adapter=RecordingAdapter())
    env.get_artifact.result = _ledger_row(id="art-x", artifact_seq=7)
    resp = env.client.post(f"/api/tofu/{SESSION}/rollback", json={"artifact_id": "art-x"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["artifact"]["id"] == "art-x"
    assert env.get_artifact.calls[0]["args"][0] == "art-x"


def test_rollback_foreign_artifact_404(make_client):
    env = make_client(adapter=RecordingAdapter())
    env.get_artifact.result = _ledger_row(session_id="someone-elses-session")
    resp = env.client.post(f"/api/tofu/{SESSION}/rollback", json={"artifact_id": "art-x"})
    assert resp.status_code == 404
    assert env.restore_state.calls == []


def test_rollback_stateless_artifact_409(make_client):
    env = make_client(adapter=RecordingAdapter())
    env.get_artifact.result = _ledger_row(state_present=False, state_sha256=None)
    resp = env.client.post(f"/api/tofu/{SESSION}/rollback", json={"artifact_id": "art-x"})
    assert resp.status_code == 409
    assert "no state bytes" in resp.json()["detail"]
    assert env.restore_state.calls == []


def test_rollback_no_candidates_404(make_client):
    env = make_client(adapter=RecordingAdapter())
    env.list_artifacts.result = []
    resp = env.client.post(f"/api/tofu/{SESSION}/rollback", json={})
    assert resp.status_code == 404
    assert "No rollback point" in resp.json()["detail"]
    assert env.capture.calls == []  # inert: no safety backup even attempted


def test_rollback_safety_backup_fault_503_changes_nothing(make_client):
    env = make_client(adapter=RecordingAdapter())
    env.list_artifacts.result = [_ledger_row()]
    env.capture.raises = CaptureError("disk on fire")
    resp = env.client.post(f"/api/tofu/{SESSION}/rollback", json={})
    assert resp.status_code == 503
    detail = resp.json()["detail"]
    assert detail["gate"] == "rollback_artifact"
    assert "NOTHING was changed" in detail["reason"]
    assert env.restore_state.calls == []
    assert env.restore_code.calls == []


def test_rollback_state_fault_409_changes_nothing(make_client):
    env = make_client(adapter=RecordingAdapter())
    env.list_artifacts.result = [_ledger_row()]
    env.restore_state.raises = RestoreError("checksum mismatch after write")
    resp = env.client.post(f"/api/tofu/{SESSION}/rollback", json={})
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert "NOT changed" in detail["error"]
    assert detail["safety_backup_id"] == "cap-1"  # the backup exists; undo-the-undo works
    assert env.restore_code.calls == []


def test_rollback_partial_code_restore_is_disclosed(make_client):
    env = make_client(adapter=RecordingAdapter())
    env.list_artifacts.result = [_ledger_row()]
    env.restore_code.raises = RestoreError("tar member escaped")
    resp = env.client.post(f"/api/tofu/{SESSION}/rollback", json={})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["partial"] is True
    assert "PARTIAL" in body["notice"]
    assert body["state"]["sha256_verified"] is True  # state DID come back


def test_rollback_without_database_503(make_client):
    env = make_client(adapter=None)
    resp = env.client.post(f"/api/tofu/{SESSION}/rollback", json={})
    assert resp.status_code == 503
    assert resp.json()["detail"]["gate"] == "rollback_artifact"


# ---------------------------------------------------------------------------
# authorization
# ---------------------------------------------------------------------------


def test_stranger_gets_403_on_both_endpoints(make_client):
    env = make_client(user=MALORY_USER, adapter=RecordingAdapter())
    assert env.client.get(f"/api/tofu/{SESSION}/rollback-artifacts").status_code == 403
    assert env.client.post(f"/api/tofu/{SESSION}/rollback", json={}).status_code == 403
    assert env.capture.calls == []