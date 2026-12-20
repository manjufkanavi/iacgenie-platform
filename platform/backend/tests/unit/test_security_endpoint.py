# SPDX-License-Identifier: MPL-2.0
"""Card P1b (t_a57ecf02): security scan endpoint + fail-closed plan gating.

Router-level TestClient over ``routers/tofu.py`` following the doubles in
``tests/test_tofu_router.py`` (FakeRunner, StubLimiter, _write_meta) plus the
import strategy of ``tests/unit/test_composite_review_gate.py``. The scan
service itself is mocked with ``patch("routers.tofu.run_session_security_scan")``
returning REAL :class:`SecurityOutcome` objects — NO docker anywhere.

Covered:
  * POST /{session_id}/security: authz (403), verdict pass/skip/fail all 200
    with ``blocking`` disclosure, GateInputError -> 400, infra fault -> 500,
    GEN_SECURITY_STAGE off -> 501, stage-cache mirroring.
  * Plan eligibility gate (D2, flag ON): missing/failed validate -> 409
    VALIDATE_NOT_PASSED; security fail -> 409 SECURITY_FAILED; validate ok +
    pass/skip/absent scan -> 200; flag OFF restores the legacy path.
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND_ROOT))

import db.db_provider as db_provider_mod  # noqa: E402,F401  (swap target parity)
import routers.tofu as tofu_mod  # noqa: E402
import utils.workspace_security as ws_mod  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services.gates.gate_runner import GateInputError  # noqa: E402
from services.gates.session_scan import Finding, SecurityOutcome  # noqa: E402
from tests.test_tofu_router import (  # noqa: E402
    DEFAULT_USER,
    MALORY_USER,
    OWNER_UID,
    FakeAdapter,
    StubLimiter,
    _write_meta,
)

_PRISTINE_GET_RUNNER = tofu_mod.get_runner


# ---------------------------------------------------------------------------
# doubles (copied from tests/test_tofu_router.py::make_client)
# ---------------------------------------------------------------------------


def _fake_runner_factory(tmp_path):
    from services.tofu_runner import StageResult

    class FakeRunner:
        def __init__(self, workspace_root, max_concurrency=4, failing=False):
            self.workspace_root = str(workspace_root)
            self.max_concurrency = max_concurrency
            self.failing = failing
            self.calls = []

        async def run(self, session_id, command, attempt=1, timeout=None, extra_env=None):
            self.calls.append(
                {"session_id": session_id, "command": command, "attempt": attempt}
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

    return FakeRunner


@pytest.fixture
def make_client(tmp_path, monkeypatch):
    """Build an authenticated TestClient wired to doubles (flag default ON)."""
    monkeypatch.setenv("GEN_SECURITY_STAGE", "true")

    def _make(user=None, adapter=None, allowed=True):
        monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
        cache_clear = getattr(_PRISTINE_GET_RUNNER, "cache_clear", None)
        if cache_clear is not None:
            cache_clear()
        _write_meta(tmp_path, "sess1", {"user_id": OWNER_UID, "project_id": "proj-1"})

        runner = _fake_runner_factory(tmp_path)(tmp_path)
        monkeypatch.setattr(tofu_mod, "get_runner", lambda: runner)

        stage_limiter = StubLimiter(allowed=allowed)
        status_limiter = StubLimiter(allowed=True)
        monkeypatch.setattr(tofu_mod, "stage_limiter", stage_limiter)
        monkeypatch.setattr(tofu_mod, "status_limiter", status_limiter)

        provider_double = SimpleNamespace(adapter=adapter or FakeAdapter())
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
# outcome builders
# ---------------------------------------------------------------------------


def _pass_outcome():
    return SecurityOutcome(verdict="pass", severity_counts={}, meta={"trivy": "0.58"})


def _skip_outcome():
    return SecurityOutcome(
        verdict="skip", warnings=["trivy unavailable"], meta={"trivy": "missing"}
    )


def _fail_outcome():
    finding = Finding(
        scanner="checkov",
        check_id="CKV_AWS_26",
        severity="HIGH",
        file="main.tf",
        line=3,
        message="S3 bucket without TLS-only policy",
    )
    return SecurityOutcome(
        verdict="fail", findings=[finding], severity_counts={"HIGH": 1}
    )


# ---------------------------------------------------------------------------
# security endpoint
# ---------------------------------------------------------------------------


def test_security_non_owner_denied_403(make_client):
    env = make_client(user=MALORY_USER)
    resp = env.client.post("/api/tofu/sess1/security")
    assert resp.status_code == 403


def test_security_verdict_pass_200_full_shape(make_client):
    env = make_client()
    with patch(
        "routers.tofu.run_session_security_scan", return_value=_pass_outcome()
    ):
        resp = env.client.post("/api/tofu/sess1/security")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    for key in ("stage", "verdict", "findings", "severity_counts", "meta", "warnings", "reasons"):
        assert key in body
    assert body["stage"] == "security"
    assert body["verdict"] == "pass"
    assert body["session_id"] == "sess1"
    assert body["blocking"] is False


def test_security_verdict_skip_200_with_warning(make_client):
    env = make_client()
    with patch(
        "routers.tofu.run_session_security_scan", return_value=_skip_outcome()
    ):
        resp = env.client.post("/api/tofu/sess1/security")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["verdict"] == "skip"
    assert body["blocking"] is False
    assert "warning" in body


def test_security_verdict_fail_200_blocking_true(make_client):
    env = make_client()
    with patch(
        "routers.tofu.run_session_security_scan", return_value=_fail_outcome()
    ):
        resp = env.client.post("/api/tofu/sess1/security")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["verdict"] == "fail"
    assert body["blocking"] is True
    assert body["severity_counts"] == {"HIGH": 1}
    assert body["findings"][0]["severity"] == "HIGH"


def test_security_gate_input_error_400(make_client):
    env = make_client()
    with patch(
        "routers.tofu.run_session_security_scan",
        side_effect=GateInputError("workspace missing"),
    ):
        resp = env.client.post("/api/tofu/sess1/security")
    assert resp.status_code == 400
    assert "workspace missing" in resp.text


def test_security_infra_fault_500(make_client):
    env = make_client()
    with patch(
        "routers.tofu.run_session_security_scan",
        side_effect=RuntimeError("launcher exploded"),
    ):
        resp = env.client.post("/api/tofu/sess1/security")
    assert resp.status_code == 500
    detail = resp.json()["detail"]
    assert detail["error"] == "SECURITY_SCAN_ERROR"
    assert "launcher exploded" not in resp.text


def test_security_flag_off_501(make_client, monkeypatch):
    env = make_client()
    monkeypatch.setenv("GEN_SECURITY_STAGE", "false")
    resp = env.client.post("/api/tofu/sess1/security")
    assert resp.status_code == 501
    assert resp.json()["detail"]["error"] == "SECURITY_STAGE_DISABLED"


def test_security_result_cached_under_stage_key(make_client):
    env = make_client()
    with patch(
        "routers.tofu.run_session_security_scan", return_value=_skip_outcome()
    ):
        resp = env.client.post("/api/tofu/sess1/security")
    assert resp.status_code == 200
    cached = tofu_mod._last_results.get("sess1:security")
    assert isinstance(cached, dict)
    assert cached["verdict"] == "skip"


def test_security_invalid_session_id_400(make_client):
    env = make_client()
    resp = env.client.post("/api/tofu/bad!!id/security")
    assert resp.status_code == 400


# ---------------------------------------------------------------------------
# plan eligibility gate (D2, flag ON)
# ---------------------------------------------------------------------------


def _seed_validate(env, ok=True):
    tofu_mod._last_results["sess1:validate"] = {"ok": ok, "stage": "validate"}


def test_plan_without_validate_record_409(make_client):
    env = make_client()
    resp = env.client.post("/api/tofu/sess1/plan", json={"attempt": 1})
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["gate"] == "plan_eligibility"
    assert detail["reason"] == "VALIDATE_NOT_PASSED"
    # Refusal stays inert: the runner never executed.
    assert [c["command"] for c in env.runner.calls] == []


def test_plan_with_failed_validate_409(make_client):
    env = make_client()
    _seed_validate(env, ok=False)
    resp = env.client.post("/api/tofu/sess1/plan", json={"attempt": 1})
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["gate"] == "plan_eligibility"
    assert detail["reason"] == "VALIDATE_NOT_PASSED"


def test_plan_validate_ok_no_security_record_200(make_client):
    env = make_client()
    _seed_validate(env)
    resp = env.client.post("/api/tofu/sess1/plan", json={"attempt": 1})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["stage"] == "plan"
    assert body["ok"] is True


def test_plan_security_fail_409(make_client):
    env = make_client()
    _seed_validate(env)
    tofu_mod._last_results["sess1:security"] = {
        "verdict": "fail",
        "severity_counts": {"HIGH": 2},
    }
    resp = env.client.post("/api/tofu/sess1/plan", json={"attempt": 1})
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert detail["gate"] == "plan_eligibility"
    assert detail["reason"] == "SECURITY_FAILED"
    assert detail["severity_counts"] == {"HIGH": 2}
    # Refusal stays inert: the runner never executed.
    assert [c["command"] for c in env.runner.calls] == []


def test_plan_security_pass_200(make_client):
    env = make_client()
    _seed_validate(env)
    tofu_mod._last_results["sess1:security"] = {"verdict": "pass"}
    resp = env.client.post("/api/tofu/sess1/plan", json={"attempt": 1})
    assert resp.status_code == 200, resp.text
    assert resp.json()["stage"] == "plan"


def test_plan_security_skip_200(make_client):
    env = make_client()
    _seed_validate(env)
    tofu_mod._last_results["sess1:security"] = {"verdict": "skip"}
    resp = env.client.post("/api/tofu/sess1/plan", json={"attempt": 1})
    assert resp.status_code == 200, resp.text
    assert resp.json()["stage"] == "plan"


def test_plan_flag_off_legacy_path_200(make_client, monkeypatch):
    # legacy path: security gating off — no validate, no security evidence.
    monkeypatch.setenv("GEN_SECURITY_STAGE", "false")
    env = make_client()
    monkeypatch.setenv("GEN_SECURITY_STAGE", "false")
    resp = env.client.post("/api/tofu/sess1/plan", json={"attempt": 1})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["stage"] == "plan"
    assert body["ok"] is True
    assert {"session_id": "sess1", "command": "plan", "attempt": 1} in env.runner.calls


def test_security_endpoint_flag_off_still_needs_authz(make_client, monkeypatch):
    env = make_client(user=MALORY_USER)
    monkeypatch.setenv("GEN_SECURITY_STAGE", "false")
    resp = env.client.post("/api/tofu/sess1/security")
    assert resp.status_code == 403


# ---------------------------------------------------------------------------
# misc invariants
# ---------------------------------------------------------------------------


def test_security_stage_enabled_reads_env_live(monkeypatch):
    monkeypatch.setenv("GEN_SECURITY_STAGE", "true")
    assert tofu_mod._security_stage_enabled() is True
    for off in ("false", "0", "off", "no", "FALSE", "Off"):
        monkeypatch.setenv("GEN_SECURITY_STAGE", off)
        assert tofu_mod._security_stage_enabled() is False
    monkeypatch.delenv("GEN_SECURITY_STAGE")
    assert tofu_mod._security_stage_enabled() is True


def test_security_route_declared_above_catch_all():
    paths = [getattr(r, "path", "") for r in tofu_mod.router.routes]
    assert "/api/tofu/{session_id}/security" in paths
    assert paths.index("/api/tofu/{session_id}/security") < paths.index(
        "/api/tofu/{session_id}/{stage}"
    )
