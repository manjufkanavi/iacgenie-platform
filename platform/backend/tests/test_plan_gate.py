# SPDX-License-Identifier: MPL-2.0
"""VFY-2.2 router-level tests: plan pipeline hook + the human apply gate.

Mirrors tests/test_tofu_router.py's double pattern (FakeRunner / StubLimiter /
FakeAdapter / meta-file auth / overridden ``verify_access_token``). Nothing external is
contacted: the MinIO persister, the ``tofu_artifacts`` repository and the approval
repository are recording doubles swapped in at their LAZY IMPORT SOURCES.
"""

import copy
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
from human_loop.approval_service import ApprovalService  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services import plan_pipeline as pp  # noqa: E402
from services.plan_pipeline import plan_sha256  # noqa: E402
from tests.test_plan_pipeline import FIXTURE_SHOW  # noqa: E402
from tests.test_tofu_router import (  # noqa: E402
    DEFAULT_USER,
    OWNER_UID,
    FakeAdapter,
    FakeRunner as _BaseFakeRunner,
    StubLimiter,
    _write_meta,
)

#: Pristine (cached) accessor captured before any test replaces it.
_PRISTINE_GET_RUNNER = tofu_mod.get_runner

TFPLAN_BYTES = b"\x00fake-tfplan-binary"


# ---------------------------------------------------------------------------
# doubles
# ---------------------------------------------------------------------------


class FakeRunner(_BaseFakeRunner):
    """Adds the VFY-2.2 plan inspector on top of the router-test runner."""

    def __init__(self, workspace_root, max_concurrency=4, failing=False, plan_enabled=True):
        super().__init__(workspace_root, max_concurrency=max_concurrency, failing=failing)
        self._plan_enabled = plan_enabled
        self.shows = []

    async def show_plan_json(self, session_id):
        self.shows.append(session_id)
        return copy.deepcopy(FIXTURE_SHOW) if self._plan_enabled else None


class FakeApprovalRepo:
    """In-memory stand-in for PlanApprovalRepository (one row per session)."""

    def __init__(self):
        self.rows = {}

    def upsert_approval(self, session_id, plan_sha256, approved_by=None, comment=None,
                        plan_run_id=None):
        row = {
            "session_id": session_id,
            "plan_sha256": plan_sha256,
            "approved_by": approved_by,
            "comment": comment,
            "plan_run_id": plan_run_id,
        }
        self.rows[session_id] = row
        return dict(row)

    def get_approval(self, session_id):
        row = self.rows.get(session_id)
        return dict(row) if row else None

    def revoke(self, session_id):
        return bool(self.rows.pop(session_id, None))


class FakePersister:
    """Records uploads and answers with the production-shaped storage path."""

    def __init__(self):
        self.uploads = []

    async def upload_artifact(self, **kwargs):
        self.uploads.append(kwargs)
        return {
            "storage_path": f"artifacts/sessions/{kwargs['session_id']}"
            f"/iter_{kwargs['iteration_num']}/{kwargs['filename']}",
            "url": "https://minio.invalid/x",
            "artifact_id": "art-1",
            "expires_at": None,
        }


class FakeTofuRepo:
    """Records artifact rows; never claims a prior run (cold-start friendly)."""

    def __init__(self):
        self.artifacts = []
        self.runs = []

    def create_run(self, **kwargs):
        self.runs.append(kwargs)
        return {"id": "run-router-1", "created_at": "2026-12-08T12:00:00"}

    def finish_run(self, run_id, **kwargs):
        return True

    def latest_run(self, session_id, stage, status="success"):
        return None

    def add_artifact(self, run_id, kind, minio_key, size=None, sha256=None):
        self.artifacts.append(
            {"run_id": run_id, "kind": kind, "minio_key": minio_key,
             "size": size, "sha256": sha256}
        )
        return {"id": f"artifact-{len(self.artifacts)}"}

    def list_artifacts(self, run_id):
        return [a for a in self.artifacts if a["run_id"] == run_id]


class RecordingBroadcaster:
    def __init__(self):
        self.events = []

    def broadcast_plan_ready(self, session_id, resource_summary, **extra):
        self.events.append({"session_id": session_id, "resource_summary": resource_summary, **extra})
        return 1


# ---------------------------------------------------------------------------
# fixture factory
# ---------------------------------------------------------------------------


@pytest.fixture
def make_client(tmp_path, monkeypatch):
    """Authenticated TestClient wired to doubles + a clean plan cache."""

    def _make(user=None, adapter=None, plan_enabled=True):
        monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
        cache_clear = getattr(_PRISTINE_GET_RUNNER, "cache_clear", None)
        if cache_clear is not None:
            cache_clear()
        sess = _write_meta(tmp_path, "sess1", {"user_id": OWNER_UID, "project_id": "proj-1"})
        (sess / "tfplan").write_bytes(TFPLAN_BYTES)
        pp.clear_plan_cache()

        runner = FakeRunner(tmp_path, plan_enabled=plan_enabled)
        monkeypatch.setattr(tofu_mod, "get_runner", lambda: runner)

        stage_limiter = StubLimiter(allowed=True)
        status_limiter = StubLimiter(allowed=True)
        monkeypatch.setattr(tofu_mod, "stage_limiter", stage_limiter)
        monkeypatch.setattr(tofu_mod, "status_limiter", status_limiter)

        provider_double = SimpleNamespace(adapter=adapter if adapter is not None else FakeAdapter())
        monkeypatch.setattr(tofu_mod, "db_provider", provider_double)
        monkeypatch.setattr(ws_mod, "db_provider", provider_double)
        tofu_mod._last_results.clear()

        # Lazy-import sources used by services/plan_pipeline.py.
        import modules.artifact_store.artifact_persister as ap_mod
        import repositories.tofu_repository as tr_mod

        persister = FakePersister()
        repo = FakeTofuRepo()
        monkeypatch.setattr(ap_mod, "artifact_persister", persister)
        monkeypatch.setattr(tr_mod, "get_tofu_repository", lambda: repo)

        # Broadcast + approval gate doubles.
        broadcaster = RecordingBroadcaster()
        approvals = FakeApprovalRepo()
        monkeypatch.setattr(tofu_mod, "_get_broadcaster", lambda: broadcaster)
        monkeypatch.setattr(
            tofu_mod, "plan_approval_service", ApprovalService(repository=approvals)
        )

        # VFY-3.2: the sim guard would refuse every apply in these pre-VFY-3.2
        # plan-gate tests (default policy: target 'none', disabled). Grant it
        # explicitly; the guard matrix has its own suite (test_tofu_router_sim.py).
        from services import sim_profiles

        async def _sim_floci_native(session_id):
            return sim_profiles.SimPolicy(
                sim_target="floci", sim_profile_id="floci-native", sim_enabled=True
            )

        monkeypatch.setattr(sim_profiles, "resolve_policy", _sim_floci_native)

        app = FastAPI()
        app.include_router(tofu_mod.router)
        app.dependency_overrides[verify_access_token] = lambda: dict(user or DEFAULT_USER)
        client = TestClient(app)
        return SimpleNamespace(
            client=client,
            tmp_path=tmp_path,
            runner=runner,
            persister=persister,
            repo=repo,
            approvals=approvals,
            broadcaster=broadcaster,
        )

    yield _make
    pp.clear_plan_cache()


# ---------------------------------------------------------------------------
# the gate
# ---------------------------------------------------------------------------


def test_apply_without_plan_is_409(make_client):
    env = make_client()
    resp = env.client.post("/api/tofu/sess1/apply", json={"attempt": 1})

    assert resp.status_code == 409
    assert "No tofu plan recorded" in resp.json()["detail"]
    # The rejection must be inert: no stage ever reached the runner.
    assert env.runner.calls == []


def test_approve_without_plan_is_409(make_client):
    env = make_client()
    resp = env.client.post("/api/tofu/sess1/plan/approve", json={"comment": "ship it"})

    assert resp.status_code == 409
    assert "No plan to approve" in resp.json()["detail"]
    assert env.approvals.rows == {}


def test_stale_plan_blocks_apply(make_client):
    env = make_client()
    # Plan eligibility gate (t_a57ecf02): seed passed-validate evidence.
    tofu_mod._last_results["sess1:validate"] = {"ok": True}
    assert env.client.post("/api/tofu/sess1/plan", json={"attempt": 1}).status_code == 200
    assert env.client.post("/api/tofu/sess1/plan/approve", json={}).status_code == 200

    stale = dict(pp.get_cached_plan("sess1"))
    stale["sha256"] = "f" * 64
    pp.cache_plan("sess1", stale)

    resp = env.client.post("/api/tofu/sess1/apply", json={"attempt": 1})
    assert resp.status_code == 409
    assert "Plan changed since approval" in resp.json()["detail"]
    assert [c["command"] for c in env.runner.calls] == ["plan"]


def test_revoke_blocks_apply(make_client):
    env = make_client()
    # Plan eligibility gate (t_a57ecf02): seed passed-validate evidence.
    tofu_mod._last_results["sess1:validate"] = {"ok": True}
    env.client.post("/api/tofu/sess1/plan", json={"attempt": 1})
    env.client.post("/api/tofu/sess1/plan/approve", json={})

    revoked = env.client.post("/api/tofu/sess1/plan/revoke")
    assert revoked.status_code == 200
    assert revoked.json() == {"session_id": "sess1", "approved": False, "revoked": True}

    resp = env.client.post("/api/tofu/sess1/apply", json={"attempt": 1})
    assert resp.status_code == 409
    assert "Plan approval required" in resp.json()["detail"]
    assert [c["command"] for c in env.runner.calls] == ["plan"]


# ---------------------------------------------------------------------------
# plan hook + review endpoints
# ---------------------------------------------------------------------------


def test_plan_then_get_plan_endpoint(make_client):
    env = make_client()
    # Plan eligibility gate (t_a57ecf02): seed passed-validate evidence.
    tofu_mod._last_results["sess1:validate"] = {"ok": True}
    resp = env.client.post("/api/tofu/sess1/plan", json={"attempt": 1})

    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["plan"]["resource_summary"]["add"] == 2
    assert body["plan"]["plan_sha256"] == plan_sha256(FIXTURE_SHOW)
    assert body["plan"]["planned_add"] == 2
    assert body["plan"]["planned_destroy"] == 1

    fetched = env.client.get("/api/tofu/sess1/plan")
    assert fetched.status_code == 200
    payload = fetched.json()
    assert payload["plan"]["resource_summary"]["add"] == 2
    assert payload["resource_summary"]["total"] == 5
    assert payload["plan_sha256"] == plan_sha256(FIXTURE_SHOW)
    assert payload["approved"] is False
    assert payload["approval"] is None
    assert payload["artifacts"]["plan_minio_key"].startswith("artifacts/sessions/sess1/")

    # plan_ready went out exactly once, carrying the summary.
    assert env.broadcaster.events[0]["resource_summary"]["add"] == 2


def test_approve_then_apply_succeeds(make_client):
    env = make_client()
    # Plan eligibility gate (t_a57ecf02): seed passed-validate evidence.
    tofu_mod._last_results["sess1:validate"] = {"ok": True}
    assert env.client.post("/api/tofu/sess1/plan", json={"attempt": 1}).status_code == 200

    approved = env.client.post("/api/tofu/sess1/plan/approve", json={"comment": "looks good"})
    assert approved.status_code == 200
    payload = approved.json()
    assert payload["approved"] is True
    assert payload["plan_sha256"] == plan_sha256(FIXTURE_SHOW)
    assert env.approvals.rows["sess1"]["comment"] == "looks good"

    reapplied = env.client.post("/api/tofu/sess1/apply", json={"attempt": 1})
    assert reapplied.status_code == 200
    assert reapplied.json()["ok"] is True
    assert {"session_id": "sess1", "command": "apply", "attempt": 1} in env.runner.calls

    # And the review endpoint now reports the approval as satisfied.
    assert env.client.get("/api/tofu/sess1/plan").json()["approved"] is True


def test_artifact_rows_registered(make_client):
    env = make_client()
    # Plan eligibility gate (t_a57ecf02): seed passed-validate evidence.
    tofu_mod._last_results["sess1:validate"] = {"ok": True}
    assert env.client.post("/api/tofu/sess1/plan", json={"attempt": 1}).status_code == 200

    kinds = {row["kind"] for row in env.repo.artifacts}
    assert kinds == {"plan", "tfplan"}
    plan_row = next(r for r in env.repo.artifacts if r["kind"] == "plan")
    tfplan_row = next(r for r in env.repo.artifacts if r["kind"] == "tfplan")
    assert plan_row["sha256"] == plan_sha256(FIXTURE_SHOW)
    assert tfplan_row["sha256"] is not None and len(tfplan_row["sha256"]) == 64
    assert tfplan_row["size"] == len(TFPLAN_BYTES)

    plan_upload = next(u for u in env.persister.uploads if u["artifact_type"] == "plan")
    assert plan_upload["session_id"] == "sess1"
    assert plan_upload["filename"].startswith("plan-") and plan_upload["filename"].endswith(".json")
    assert json.loads(plan_upload["content"]) == FIXTURE_SHOW
    # The MinIO key handed back by the persister lands on the artifact row + response.
    assert plan_row["minio_key"].startswith("artifacts/sessions/sess1/")


def test_plan_stage_without_inspector_stays_green(make_client):
    """A runner that cannot dump plan JSON must not spoil a healthy plan run."""
    env = make_client(plan_enabled=False)
    # Plan eligibility gate (t_a57ecf02): seed passed-validate evidence.
    tofu_mod._last_results["sess1:validate"] = {"ok": True}
    resp = env.client.post("/api/tofu/sess1/plan", json={"attempt": 1})

    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert "plan" not in resp.json()
    assert pp.get_cached_plan("sess1") is None
