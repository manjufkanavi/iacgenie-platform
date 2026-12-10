# SPDX-License-Identifier: MPL-2.0
"""Router-level tests for the VFY-3.2 simulated-apply gate (routers/tofu.py).

Doubling strategy mirrors tests/test_tofu_router.py: no database, no Redis, no real
``tofu`` binary. Beyond the usual runner/limiter/auth doubles this module additionally
neutralises the VFY-2.2 plan gate (``check_apply_gate``) and the sim-policy resolver
(:func:`services.sim_profiles.resolve_policy`) so the VFY-3.2 decision matrix can be
driven directly from constructed :class:`~services.sim_profiles.SimPolicy` objects.

Run with::

    cd platform/backend && python3 -m pytest tests/test_tofu_router_sim.py -q
"""

import json
import shutil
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
from services.tofu_runner import StageResult  # noqa: E402

#: Pristine (cached) accessor captured before any test replaces it.
_PRISTINE_GET_RUNNER = tofu_mod.get_runner

TESTS_DIR = Path(__file__).resolve().parent
FIXTURE_A = TESTS_DIR / "fixtures" / "sim" / "fixture_a"
FIXTURE_B = TESTS_DIR / "fixtures" / "sim" / "fixture_b"

OWNER_UID = "uid-alice"
DEFAULT_USER = {"uid": OWNER_UID, "email": "alice@example.com", "role": "user"}

FLOCI_EP = "http://floci.invalid:4566"


# ---------------------------------------------------------------------------
# doubles
# ---------------------------------------------------------------------------


class FakeRunner:
    """Stand-in for TofuRunner: records calls, honours a set of failing stages."""

    def __init__(self, workspace_root, max_concurrency=4, failing_stages=()):
        self.workspace_root = str(workspace_root)
        self.max_concurrency = max_concurrency
        self.failing_stages = set(failing_stages)
        self.calls = []

    @property
    def commands(self):
        return [c["command"] for c in self.calls]

    async def run(self, session_id, command, attempt=1, timeout=None, extra_env=None):
        self.calls.append(
            {"session_id": session_id, "command": command, "attempt": attempt}
        )
        if command in self.failing_stages:
            return StageResult(
                stage=command,
                attempt=attempt,
                exit_code=1,
                ok=False,
                stdout_tail="",
                stderr_tail="╭\n│ Error: unsupported transformed configuration\n╵",
                duration_ms=7,
                diagnostics=[],
                artifacts={},
                log_ref=None,
            )
        return StageResult(
            stage=command,
            attempt=attempt,
            exit_code=0,
            ok=True,
            stdout_tail="Apply complete!",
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
            "limit": 60,
            "remaining": 59 if self.allowed else 0,
            "reset_time": 0,
            "retry_after": self.retry_after,
            "window": 60,
        }


class FakeAdapter:
    """Minimal db adapter double (audit sink only)."""

    def __init__(self):
        self.audit_calls = []

    async def create_audit_log(self, user_id, log):
        self.audit_calls.append({"user_id": user_id, "log": log})
        return "audit-1"


class BroadcasterRecorder:
    """Captures ``sim_update`` broadcasts instead of publishing them."""

    def __init__(self):
        self.sim_updates = []

    def broadcast_sim_update(self, session_id, payload, **extra):
        self.sim_updates.append({"session_id": session_id, "payload": payload})
        return 1


def _write_meta(workspace_root: Path, session_id: str, meta: dict) -> Path:
    sess = workspace_root / session_id
    sess.mkdir(parents=True, exist_ok=True)
    (sess / tofu_mod.META_FILENAME).write_text(json.dumps(meta), encoding="utf-8")
    return sess


def _seed_fixture(workspace_root: Path, session_id: str, fixture: Path) -> Path:
    """Populate a session sandbox with one of the checked-in sim fixtures."""
    sess = _write_meta(
        workspace_root, session_id, {"user_id": OWNER_UID, "project_id": "proj-1"}
    )
    shutil.copyfile(fixture / "main.tf", sess / "main.tf")
    return sess


# ---------------------------------------------------------------------------
# fixture factory
# ---------------------------------------------------------------------------


@pytest.fixture
def make_client(tmp_path, monkeypatch):
    """Authenticated TestClient wired to doubles + a controllable sim policy."""

    def _make(
        fixture=None,
        session_id="sess1",
        policy=None,
        failing_stages=(),
        broadcaster=None,
        user=None,
        allowed=True,
    ):
        monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
        cache_clear = getattr(_PRISTINE_GET_RUNNER, "cache_clear", None)
        if cache_clear is not None:
            cache_clear()
        if fixture is not None:
            _seed_fixture(tmp_path, session_id, fixture)
        else:
            _write_meta(
                tmp_path, session_id, {"user_id": OWNER_UID, "project_id": "proj-1"}
            )

        runner = FakeRunner(tmp_path, failing_stages=failing_stages)
        monkeypatch.setattr(tofu_mod, "get_runner", lambda: runner)

        stage_limiter = StubLimiter(allowed=allowed)
        status_limiter = StubLimiter(allowed=True)
        monkeypatch.setattr(tofu_mod, "stage_limiter", stage_limiter)
        monkeypatch.setattr(tofu_mod, "status_limiter", status_limiter)

        adapter = FakeAdapter()
        provider_double = SimpleNamespace(adapter=adapter)
        monkeypatch.setattr(tofu_mod, "db_provider", provider_double)
        monkeypatch.setattr(ws_mod, "db_provider", provider_double)
        tofu_mod._last_results.clear()

        # VFY-2.2 plan gate is orthogonal here: pretend the plan is approved so the
        # VFY-3.2 sim guard is what decides the answer.
        async def _open_gate(session_id_, sha_):
            return (True, "")

        monkeypatch.setattr(
            tofu_mod.plan_approval_service, "check_apply_gate", _open_gate
        )

        # Sim policy comes from the test, never from a database.
        resolved = policy or sp.SimPolicy()

        async def _resolve_policy(sid):
            return resolved

        monkeypatch.setattr(sp, "resolve_policy", _resolve_policy)
        monkeypatch.setattr(tofu_mod, "_get_broadcaster", lambda: broadcaster)

        app = FastAPI()
        app.include_router(tofu_mod.router)
        app.dependency_overrides[verify_access_token] = lambda: dict(user or DEFAULT_USER)
        client = TestClient(app)
        return SimpleNamespace(
            client=client,
            tmp_path=tmp_path,
            runner=runner,
            adapter=adapter,
            broadcaster=broadcaster,
            stage_limiter=stage_limiter,
            status_limiter=status_limiter,
            session_dir=tmp_path / session_id,
            session_id=session_id,
        )

    return _make


# ---------------------------------------------------------------------------
# refusals (the apply must stay inert)
# ---------------------------------------------------------------------------


def test_apply_refused_when_sim_target_none(make_client):
    env = make_client(
        fixture=FIXTURE_A,
        policy=sp.SimPolicy(sim_target="none", sim_enabled=True),
    )
    resp = env.client.post("/api/tofu/sess1/apply", json={})

    assert resp.status_code == 409
    assert "sim_target" in resp.json()["detail"]
    assert env.runner.commands == []  # completely inert


def test_apply_refused_when_sim_disabled(make_client):
    env = make_client(
        fixture=FIXTURE_A,
        policy=sp.SimPolicy(sim_target="floci", sim_enabled=False),
    )
    resp = env.client.post("/api/tofu/sess1/apply", json={})

    assert resp.status_code == 409
    assert sp.SIM_ENABLED_ENV in resp.json()["detail"]
    assert env.runner.commands == []
    # Nothing was rewritten either: a refused apply leaves the sandbox untouched.
    assert not (env.session_dir / sp.PROVIDER_OVERRIDES_FILENAME).exists()
    assert not (env.session_dir / sp.SIM_REPORT_FILENAME).exists()


def test_apply_plan_only_profile_refuses(make_client):
    env = make_client(
        fixture=FIXTURE_B,
        policy=sp.SimPolicy(
            sim_target="floci", sim_enabled=True, sim_profile_id="plan-only"
        ),
    )
    resp = env.client.post("/api/tofu/sess1/apply", json={})

    assert resp.status_code == 409
    assert "plan-only" in resp.json()["detail"]
    assert env.runner.commands == []


def test_apply_auto_downgrades_eks_stack_to_plan_only(make_client):
    # No explicit profile: an EKS-class stack must degrade on its own.
    env = make_client(
        fixture=FIXTURE_B,
        policy=sp.SimPolicy(sim_target="floci", sim_enabled=True),
    )
    resp = env.client.post("/api/tofu/sess1/apply", json={})

    assert resp.status_code == 409
    assert "plan-only" in resp.json()["detail"]
    assert env.runner.commands == []


# ---------------------------------------------------------------------------
# happy path: transform -> validate -> apply
# ---------------------------------------------------------------------------


def test_apply_transform_happy_path(make_client):
    broadcaster = BroadcasterRecorder()
    env = make_client(
        fixture=FIXTURE_A,
        policy=sp.SimPolicy(
            sim_target="floci", sim_enabled=True, floci_endpoint=FLOCI_EP
        ),
        broadcaster=broadcaster,
    )
    resp = env.client.post("/api/tofu/sess1/apply", json={"attempt": 1})

    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["sim"]["profile"] == "transform"
    assert body["sim"]["sim_target"] == "floci"
    assert body["sim"]["kept"] == 3
    assert body["sim"]["skipped"] == 0
    # Honesty gate: the transformed config validates BEFORE the apply runs.
    assert env.runner.commands == ["validate", "apply"]

    assert (env.session_dir / sp.PROVIDER_OVERRIDES_FILENAME).is_file()
    report_path = env.session_dir / sp.SIM_REPORT_FILENAME
    assert report_path.is_file()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["endpoint"] == FLOCI_EP
    assert len(report["resources_kept"]) == 3
    assert report["resources_skipped"] == []

    assert broadcaster.sim_updates and broadcaster.sim_updates[0]["payload"]["profile"] == "transform"
    assert broadcaster.sim_updates[0]["payload"]["kept_count"] == 3


def test_apply_refused_when_validate_fails_after_transform(make_client):
    env = make_client(
        fixture=FIXTURE_A,
        policy=sp.SimPolicy(
            sim_target="floci", sim_enabled=True, floci_endpoint=FLOCI_EP
        ),
        failing_stages={"validate"},
    )
    resp = env.client.post("/api/tofu/sess1/apply", json={})

    assert resp.status_code == 409
    assert "validate" in resp.json()["detail"]
    assert "apply" not in env.runner.commands  # apply NEVER executes
    assert env.runner.commands == ["validate"]


def test_non_apply_stages_are_untouched(make_client):
    # Without an approved-target policy the OTHER stages must keep working normally.
    env = make_client(fixture=FIXTURE_A, policy=sp.SimPolicy())
    resp = env.client.post("/api/tofu/sess1/validate", json={})
    assert resp.status_code == 200
    assert env.runner.commands == ["validate"]
    assert "sim" not in resp.json()


# ---------------------------------------------------------------------------
# GET /{session_id}/sim-report
# ---------------------------------------------------------------------------


def test_sim_report_endpoint(make_client):
    env = make_client(
        fixture=FIXTURE_A,
        policy=sp.SimPolicy(
            sim_target="floci", sim_enabled=True, floci_endpoint=FLOCI_EP
        ),
    )
    assert env.client.post("/api/tofu/sess1/apply", json={}).status_code == 200

    resp = env.client.get("/api/tofu/sess1/sim-report")
    assert resp.status_code == 200
    body = resp.json()
    assert body["session_id"] == "sess1"
    assert body["sim_target"] == "floci"
    assert body["sim_enabled"] is True
    assert body["report"]["resources_skipped"] == []
    assert body["report"]["endpoint"] == FLOCI_EP
    assert env.status_limiter.endpoints == ["tofu_status"]


def test_sim_report_absent_is_null_not_an_error(make_client):
    env = make_client(
        session_id="sess-no-report",
        policy=sp.SimPolicy(sim_target="none", sim_enabled=False),
    )
    resp = env.client.get("/api/tofu/sess-no-report/sim-report")

    assert resp.status_code == 200
    body = resp.json()
    assert body["report"] is None
    assert body["sim_target"] == "none"
    assert body["sim_enabled"] is False
    assert body["sim_profile_id"] is None


def test_sim_report_route_is_registered_as_get(make_client):
    make_client()
    routes = {
        (method, route.path)
        for route in tofu_mod.router.routes
        for method in getattr(route, "methods", set())
    }
    assert ("GET", "/api/tofu/{session_id}/sim-report") in routes
    # No GET route may shadow it (declaration-order hazard noted in the spec).
    get_routes = [p for m, p in routes if m == "GET"]
    assert "/api/tofu/{session_id}/plan" in get_routes
    assert "/api/tofu/{session_id}/status" in get_routes


# ===========================================================================
# VFY-3.3 — simulated-lifecycle endpoints (template pack / verify / status /
# destroy) sharing the doubling machinery established above.
# ===========================================================================

FOREIGN_USER = {"uid": "uid-mallory", "email": "mallory@example.com", "role": "user"}


def _grant_rbac(monkeypatch):
    """Allow the RBAC fallback so a MISSING workspace reaches the 404 branch.

    Deleting a session sandbox deletes its meta file too, and without meta the router
    falls back to project RBAC (denied in these tests). Granting the fallback isolates
    the behaviour under test: "workspace absent" -> HTTP 404, not 403.
    """

    async def _always(session_id, user):
        return True

    monkeypatch.setattr(tofu_mod, "check_edit_permissions", _always)


def _drop_workspace(env) -> None:
    shutil.rmtree(env.session_dir, ignore_errors=True)


def test_sim_templates_listing_exposes_the_curated_pack(make_client):
    env = make_client()

    resp = env.client.get("/api/tofu/sess1/sim-templates")

    assert resp.status_code == 200
    body = resp.json()
    assert body["session_id"] == "sess1"
    assert [v["id"] for v in body["variants"]] == ["moderate", "simple", "workshop"]
    assert all(v["resource_count"] > 0 for v in body["variants"])
    assert env.status_limiter.endpoints == ["tofu_sim_templates"]


def test_sim_template_unknown_variant_is_a_400(make_client):
    env = make_client()

    resp = env.client.post("/api/tofu/sess1/sim-template", json={"variant": "nope"})

    assert resp.status_code == 400
    detail = resp.json()["detail"]
    for known in ("simple", "moderate", "workshop"):
        assert known in detail
    assert not (env.session_dir / "main.tf").exists()


def test_sim_template_materializes_into_the_sandbox(make_client):
    env = make_client()

    resp = env.client.post("/api/tofu/sess1/sim-template", json={"variant": "simple"})

    assert resp.status_code == 200
    body = resp.json()
    assert body["session_id"] == "sess1"
    assert body["variant"] == "simple"
    assert body["files"] == ["main.tf", "terraform.tfvars"]
    assert body["name_prefix"].startswith("iacgenie-")
    assert body["resource_count"] == 3

    main_tf = (env.session_dir / "main.tf").read_text(encoding="utf-8")
    tfvars = (env.session_dir / "terraform.tfvars").read_text(encoding="utf-8")
    assert "{ep}" not in main_tf
    assert 'name_prefix = "iacgenie-sess1"' in tfvars
    assert 'iacgenie_session = "sess1"' in tfvars
    # Mutations are audited under their own stage name.
    assert [c["log"]["action"] for c in env.adapter.audit_calls] == ["tofu.sim_template"]
    assert env.stage_limiter.endpoints == ["tofu_sim_template"]


def test_sim_status_without_any_state_reports_none(make_client):
    env = make_client()

    resp = env.client.get("/api/tofu/sess1/sim-status")

    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "none"
    assert body["state"] is None


def test_sim_verify_requires_an_existing_workspace(make_client, monkeypatch):
    env = make_client(session_id="ghost")
    _drop_workspace(env)
    _grant_rbac(monkeypatch)

    resp = env.client.post("/api/tofu/ghost/sim-verify")

    assert resp.status_code == 404
    assert "workspace" in resp.json()["detail"]


def test_sim_destroy_requires_an_existing_workspace(make_client, monkeypatch):
    env = make_client(session_id="ghost")
    _drop_workspace(env)
    _grant_rbac(monkeypatch)

    resp = env.client.post("/api/tofu/ghost/sim-destroy")

    assert resp.status_code == 404
    assert "workspace" in resp.json()["detail"]


def test_sim_verify_probes_and_refreshes_the_descriptor(make_client, monkeypatch):
    env = make_client()
    (env.session_dir / "sim_state.json").write_text(
        json.dumps({"status": "retained", "verify": {"total": 0}}), encoding="utf-8"
    )
    captured = {}

    def _fake_verify(ws_dir, endpoint=None, probers=None, region=None):
        captured["ws_dir"] = ws_dir
        captured["region"] = region
        return {
            "schema_version": 1,
            "checked_at": "2025-01-01T00:00:00+00:00",
            "endpoint": "http://floci.invalid:4566",
            "items": [{"resource": "aws_s3_bucket.assets", "expected": "x-assets", "found": True}],
            "total": 1,
            "found_count": 1,
            "missing_count": 0,
            "all_found": True,
        }

    monkeypatch.setattr(tofu_mod.sim_lifecycle, "verify_checklist", _fake_verify)

    resp = env.client.post("/api/tofu/sess1/sim-verify")

    assert resp.status_code == 200
    body = resp.json()
    assert body["session_id"] == "sess1"
    assert body["all_found"] is True
    assert body["total"] == 1
    assert captured["ws_dir"] == str(env.session_dir)
    refreshed = json.loads((env.session_dir / "sim_state.json").read_text(encoding="utf-8"))
    assert refreshed["verify"]["all_found"] is True
    assert refreshed["status"] == "retained"  # merge, never clobber


def test_sim_destroy_delegates_to_the_lifecycle(make_client, monkeypatch):
    env = make_client()
    seen = {}

    async def _fake_destroy(session_id, runner, ws_dir, **kwargs):
        seen.update({"session_id": session_id, "ws_dir": ws_dir, **kwargs})
        return {
            "session_id": session_id,
            "already_destroyed": False,
            "ok": True,
            "reason": kwargs.get("reason"),
            "resources_destroyed": 3,
            "absence": {"all_gone": True, "items": []},
            "destroyed_at": "2025-01-01T00:00:00+00:00",
            "artifacts": [],
        }

    monkeypatch.setattr(tofu_mod.sim_lifecycle, "run_destroy_lifecycle", _fake_destroy)

    resp = env.client.post("/api/tofu/sess1/sim-destroy")

    assert resp.status_code == 200
    body = resp.json()
    assert body["session_id"] == "sess1"
    assert body["ok"] is True
    assert body["absence"]["all_gone"] is True
    assert seen["reason"] == "manual-api"
    assert seen["ws_dir"] == str(env.session_dir)
    assert [c["log"]["action"] for c in env.adapter.audit_calls] == ["tofu.sim_destroy"]
    assert env.stage_limiter.endpoints == ["tofu_sim_destroy"]


def test_sim_endpoints_refuse_a_foreign_user(make_client):
    env = make_client(user=FOREIGN_USER)

    assert env.client.get("/api/tofu/sess1/sim-templates").status_code == 403
    assert env.client.post("/api/tofu/sess1/sim-template", json={"variant": "simple"}).status_code == 403
    assert env.client.post("/api/tofu/sess1/sim-verify").status_code == 403
    assert env.client.get("/api/tofu/sess1/sim-status").status_code == 403
    assert env.client.post("/api/tofu/sess1/sim-destroy").status_code == 403
    assert env.adapter.audit_calls == []


def test_sim_routes_are_declared_above_the_stage_catch_all(make_client):
    make_client()
    paths = [(getattr(r, "path"), sorted(getattr(r, "methods", set()))) for r in tofu_mod.router.routes]
    order = {p: idx for idx, (p, _) in enumerate(paths)}
    catch_all = order["/api/tofu/{session_id}/{stage}"]
    for path in (
        "/api/tofu/{session_id}/sim-templates",
        "/api/tofu/{session_id}/sim-template",
        "/api/tofu/{session_id}/sim-verify",
        "/api/tofu/{session_id}/sim-status",
        "/api/tofu/{session_id}/sim-destroy",
    ):
        assert path in order, f"{path} is not registered"
        assert order[path] < catch_all, f"{path} would be shadowed by the stage catch-all"


def test_successful_apply_carries_the_lifecycle_descriptor(make_client, monkeypatch):
    env = make_client(
        fixture=FIXTURE_A,
        policy=sp.SimPolicy(sim_target="floci", sim_enabled=True, floci_endpoint=FLOCI_EP),
    )
    seen = {}

    async def _fake_record(session_id, ws_dir, run_id, apply_result, **kwargs):
        seen.update({"session_id": session_id, "ws_dir": ws_dir, **kwargs})
        return {"status": "retained", "destroy_due_at": "2025-01-01T04:00:00+00:00"}

    monkeypatch.setattr(tofu_mod.sim_lifecycle, "record_apply_lifecycle", _fake_record)

    resp = env.client.post("/api/tofu/sess1/apply", json={})

    assert resp.status_code == 200
    body = resp.json()
    assert body["sim"]["endpoint"] == FLOCI_EP  # the verifier probes the applied endpoint
    assert body["sim"]["lifecycle"]["status"] == "retained"
    assert seen["session_id"] == "sess1"
    assert seen["endpoint"] == FLOCI_EP
    assert seen["ws_dir"] == str(env.session_dir)


def test_lifecycle_recording_failure_never_breaks_a_good_apply(make_client, monkeypatch):
    env = make_client(
        fixture=FIXTURE_A,
        policy=sp.SimPolicy(sim_target="floci", sim_enabled=True, floci_endpoint=FLOCI_EP),
    )

    async def _boom(*args, **kwargs):
        raise RuntimeError("minio exploded")

    monkeypatch.setattr(tofu_mod.sim_lifecycle, "record_apply_lifecycle", _boom)

    resp = env.client.post("/api/tofu/sess1/apply", json={})

    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert "lifecycle" not in resp.json()["sim"]
