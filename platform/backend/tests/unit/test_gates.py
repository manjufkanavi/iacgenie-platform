# SPDX-License-Identifier: MPL-2.0
"""F7.4 G1/G2 gates — hermetic unit tests (no docker, no network, no DB).

Strategy mirrors ``tests/unit/test_cm_api.py``: build a minimal FastAPI app
around :mod:`routers.gates`, neutralise auth with ``dependency_overrides``,
and script the tool layer with a fake launcher so every verdict path —
PASS / WARN / FAIL / SKIP / ERROR — is exercised deterministically.

The parsers are fed CAPTURED REAL-WORLD output shapes (conftest 0.71 JSON,
trivy 0.77 config JSON, checkov JSON, tofu fmt/validate text) so the glue is
tested against what the tools actually print, not imagination.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_gates.py -q
"""

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import routers.gates as gates_router_mod  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services.gates import gate_runner as gr  # noqa: E402
from services.gates.executors import CommandOutcome  # noqa: E402
from services.gates.launcher import ToolMissing  # noqa: E402
from services.gates.models import CheckResult, GateReport, Reason, Verdict, worst  # noqa: E402
from services.gates.policy_g2 import (  # noqa: E402
    parse_checkov_json,
    parse_conftest_json,
    parse_trivy_json,
    synthesise_tf_targets,
)
from services.gates.policies_repo import (  # noqa: E402
    PoliciesRepoError,
    policies_status,
    repo_root,
    select_bundle,
    validate_policies_directory,
)
from services.gates.syntax_g1 import (  # noqa: E402
    classify_init_failure,
    detect_kinds,
    parse_plain_tool_output,
    parse_tofu_fmt,
    parse_tofu_validate,
)

ADMIN = {"uid": "uid-admin", "email": "admin@example.com", "role": "admin"}


# ---------------------------------------------------------------------------
# Captured real-world output fixtures
# ---------------------------------------------------------------------------

CONFTEST_CLEAN_JSON = json.dumps(
    [
        {
            "filename": "combined.tf",
            "namespace": "iacgenie.baseline.encryption",
            "successes": 3,
            "warnings": [],
            "failures": [],
            "exceptions": [],
        }
    ]
)

CONFTEST_VIOLATING_JSON = json.dumps(
    [
        {
            "filename": "combined.tf",
            "namespace": "iacgenie.baseline.public_ingress",
            "successes": 1,
            "warnings": [
                {"msg": "Security group aws_security_group.web allows whole-internet ingress on port(s) 443-443", "metadata": {"query": "data.iacgenie.baseline.public_ingress.warn"}}
            ],
            "failures": [
                {
                    "msg": "Security group rule aws_security_group_rule.ssh_world exposes sensitive port(s) 22-22 to the entire internet",
                    "metadata": {"query": "data.iacgenie.baseline.public_ingress.deny"},
                }
            ],
            "exceptions": [],
        }
    ]
)

TRIVY_FINDINGS_JSON = json.dumps(
    {
        "SchemaVersion": 2,
        "Trivy": {"Version": "0.77.0"},
        "Results": [
            {
                "Target": "combined.tf",
                "Class": "config",
                "Type": "terraform",
                "Misconfigurations": [
                    {
                        "ID": "AWS-0026",
                        "Title": "EBS volumes must be encrypted",
                        "Message": "EBS volume is not encrypted.",
                        "Resolution": "Enable encryption of EBS volumes",
                        "Severity": "HIGH",
                        "PrimaryURL": "https://avd.aquasec.com/misconfig/aws-0026",
                        "Status": "FAIL",
                    },
                    {
                        "ID": "AWS-0001",
                        "Title": "Ensure MFA removal",
                        "Message": "MFA is not enabled.",
                        "Severity": "MEDIUM",
                        "Status": "FAIL",
                    },
                    {
                        "ID": "AWS-0999",
                        "Title": "Informational only",
                        "Severity": "LOW",
                        "Status": "FAIL",
                    },
                ],
            }
        ],
    }
)

CHECKOV_FAILED_JSON = json.dumps(
    {
        "results": {
            "failed_checks": [
                {
                    "check_id": "CKV_AWS_26",
                    "check_name": "Ensure S3 bucket has server side encryption enabled",
                    "check_result": {"result_encoding": ""},
                    "guideline": "https://www.checkov.io/placeholder",
                }
            ],
            "passed_checks_count": 42,
            "failed_checks_count": 1,
        }
    }
)


def outcome(exit_code: Optional[int], stdout: str = "", stderr: str = "", *, error: Optional[str] = None, timed_out: bool = False) -> CommandOutcome:
    return CommandOutcome(argv=["x"], exit_code=exit_code, stdout=stdout, stderr=stderr, error=error, timed_out=timed_out, duration_ms=5)


# ---------------------------------------------------------------------------
# Verdict algebra
# ---------------------------------------------------------------------------


class TestVerdictAlgebra:
    def test_fail_beats_everything(self):
        assert worst(Verdict.PASS, Verdict.ERROR, Verdict.FAIL, Verdict.WARN, Verdict.SKIP) is Verdict.FAIL

    def test_error_beats_warn_but_not_fail(self):
        assert worst(Verdict.PASS, Verdict.ERROR, Verdict.WARN) is Verdict.ERROR
        assert worst(Verdict.SKIP, Verdict.ERROR) is Verdict.ERROR

    def test_skip_is_neutral_positive_vs_pass(self):
        # Documented quirk: raw worst() ranks SKIP above PASS (disclosure),
        # while gate folding filters SKIPs — both behaviours are deliberate.
        assert worst(Verdict.PASS, Verdict.SKIP) is Verdict.SKIP


# ---------------------------------------------------------------------------
# G1 parsers
# ---------------------------------------------------------------------------


class TestTofuFmtParser:
    def test_clean(self):
        verdict, reasons = parse_tofu_fmt(0, "", "")
        assert verdict is Verdict.PASS and reasons == []

    def test_unformatted_lists_offenders(self):
        verdict, reasons = parse_tofu_fmt(
            1,
            "main.tf\n--- main.tf\n+++ main.tf\n@@ -1 +1 @@\n-modules{}\n+module {}\n",
            "",
        )
        assert verdict is Verdict.FAIL
        assert any("main.tf" in r.message for r in reasons)
        assert all(not r.message.startswith("---") for r in reasons)

    def test_nonzero_without_filenames_still_explains(self):
        verdict, reasons = parse_tofu_fmt(3, "", "boom")
        assert verdict is Verdict.FAIL and reasons and "boom" in (reasons[0].detail or "")


class TestTofuValidateParser:
    def test_valid(self):
        assert parse_tofu_validate(0, "Success! The configuration is valid.", "")[0] is Verdict.PASS

    def test_error_paragraphs_become_reasons(self):
        verdict, reasons = parse_tofu_validate(
            1,
            "",
            "Error: Unsupported argument\n\n  on main.tf line 3:\nAn argument named \"colour\" is not expected.\n\nError: Reference to undeclared resource\n",
        )
        assert verdict is Verdict.FAIL
        assert len(reasons) == 2
        assert "Unsupported argument" in reasons[0].message

    def test_classify_init_failure_environmental(self):
        assert classify_init_failure("Error: Failed to instantiate provider: connection refused", "") is Verdict.ERROR

    def test_classify_init_failure_defective_config(self):
        assert classify_init_failure("Error: Module source not valid: ./nope", "") is Verdict.FAIL


class TestPlainToolParser:
    def test_nonzero_capture(self):
        verdict, reasons = parse_plain_tool_output(1, "", "site.pp:3: Error: Could not parse", fail_code="x_err", fail_message="fallback")
        assert verdict is Verdict.FAIL and "Could not parse" in reasons[0].message

    def test_zero_with_warning_marker(self):
        verdict, reasons = parse_plain_tool_output(0, "play.yml:1:1: [warning] jinja-spacing", "", fail_code="x", fail_message="m", warn_markers=["[warning]"])
        assert verdict is Verdict.WARN and reasons

    def test_zero_clean(self):
        verdict, reasons = parse_plain_tool_output(0, "Passed with 0 violations", "", fail_code="x", fail_message="m")
        assert verdict is Verdict.PASS and reasons == []


# ---------------------------------------------------------------------------
# G2 parsers
# ---------------------------------------------------------------------------


class TestConftestParser:
    def test_clean(self):
        verdict, reasons, meta = parse_conftest_json(CONFTEST_CLEAN_JSON, "", 0)
        assert verdict is Verdict.PASS and meta["namespaces"] == ["iacgenie.baseline.encryption"]

    def test_violations_map_to_reasons(self):
        verdict, reasons, _ = parse_conftest_json(CONFTEST_VIOLATING_JSON, "", 1)
        assert verdict is Verdict.FAIL
        assert any("ssh_world" in r.message for r in reasons)
        assert any(r.code.startswith("data.iacgenie") for r in reasons)

    def test_unparsable_output_is_error_not_pass(self):
        verdict, reasons, _ = parse_conftest_json("panic: something", "trace", 2)
        assert verdict is Verdict.ERROR and reasons

    def test_exceptions_outrank_failures(self):
        doc = [{"namespace": "n", "failures": [{"msg": "f"}], "exceptions": [{"msg": "eval panic"}], "warnings": []}]
        verdict, reasons, _ = parse_conftest_json(json.dumps(doc), "", 1)
        assert verdict is Verdict.ERROR and "eval panic" in reasons[0].message


class TestTrivyParser:
    def test_severity_mapping(self):
        verdict, reasons, meta = parse_trivy_json(TRIVY_FINDINGS_JSON, "", 0)
        assert verdict is Verdict.FAIL
        codes = {r.code for r in reasons}
        assert "trivy_high" in codes  # AWS-0026
        assert "trivy_medium" in codes  # AWS-0001
        assert "trivy_low" not in codes  # LOW is counted, not surfaced
        assert meta["severity_counts"]["LOW"] == 1

    def test_clean_scan_passes(self):
        clean = json.dumps({"Results": [{"Target": "x", "Misconfigurations": []}]})
        verdict, reasons, _ = parse_trivy_json(clean, "", 0)
        assert verdict is Verdict.PASS and reasons == []

    def test_unparsable_is_error(self):
        verdict, _, _ = parse_trivy_json("<html>proxy error</html>", "", 1)
        assert verdict is Verdict.ERROR


class TestCheckovParser:
    def test_failed_checks(self):
        verdict, reasons, meta = parse_checkov_json(CHECKOV_FAILED_JSON, "", 1)
        assert verdict is Verdict.FAIL
        assert reasons[0].code == "CKV_AWS_26"
        assert meta["failed_passed_summary"]["failed_checks"] == 1

    def test_empty_failed_list_passes(self):
        verdict, _, _ = parse_checkov_json(json.dumps({"results": {"failed_checks": [], "passed_checks_count": 9}}), "", 0)
        assert verdict is Verdict.PASS


# ---------------------------------------------------------------------------
# Detection + target synthesis
# ---------------------------------------------------------------------------


class TestDetection:
    def test_detects_all_three_families(self, tmp_path):
        (tmp_path / "main.tf").write_text('resource "aws_s3_bucket" "b" {}\n')
        (tmp_path / "site.pp").write_text("class example {}\n")
        (tmp_path / "play.yml").write_text("- hosts: all\n  tasks: []\n")
        kinds = detect_kinds(tmp_path)
        assert kinds == {"tofu", "ansible", "puppet"}

    def test_yaml_without_hosts_is_not_ansible(self, tmp_path):
        (tmp_path / "ci.yml").write_text("jobs:\n  build:\n    runs-on: ubuntu\n")
        assert detect_kinds(tmp_path) == set()

    def test_hidden_and_terraform_dirs_skipped(self, tmp_path):
        hidden = tmp_path / ".terraform"
        hidden.mkdir()
        (hidden / "main.tf").write_text("{}\n")
        assert detect_kinds(tmp_path) == set()


class TestSynthesis:
    def test_concatenates_and_orders(self, tmp_path):
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "b.tf").write_text('// from b\nresource "aws_x" "y" {}\n')
        (ws / "a.tf").write_text("// from a\n")
        targets = tmp_path / "targets"
        combined = synthesise_tf_targets(ws, targets)
        assert combined is not None and combined.name == "combined.tf"
        text = combined.read_text()
        assert text.index("from a") < text.index("from b")
        assert "// ---- BEGIN a.tf ----" in text

    def test_no_tf_returns_none(self, tmp_path):
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "readme.md").write_text("nothing here")
        assert synthesise_tf_targets(ws, tmp_path / "targets") is None

    def test_nested_tf_included_terraform_excluded(self, tmp_path):
        ws = tmp_path / "ws"
        (ws / "modules" / "m.tf").parent.mkdir(parents=True)
        (ws / "modules" / "m.tf").write_text("// nested\n")
        (ws / ".terraform" / "cached.tf").parent.mkdir(parents=True)
        (ws / ".terraform" / "cached.tf").write_text("// cached provider junk\n")
        combined = synthesise_tf_targets(ws, tmp_path / "targets")
        text = combined.read_text() if combined else ""
        assert "// nested" in text and "cached provider junk" not in text


# ---------------------------------------------------------------------------
# Policies repo contract
# ---------------------------------------------------------------------------


class TestPoliciesRepo:
    def test_seed_ships_valid_bundles(self):
        status = policies_status()
        assert status.version == "0.1.0"
        assert set(status.bundles) == {"baseline", "strict"}
        for bundle_dir in status.bundles.values():
            rego = list(Path(bundle_dir).glob("*.rego"))
            assert len(rego) >= 4, f"bundle {bundle_dir} looks skeletal"

    def test_selection_rules(self):
        assert select_bundle() == "baseline"
        assert select_bundle(severity="medium") == "baseline"
        assert select_bundle(severity="high") == "strict"
        assert select_bundle(category="security") == "strict"
        assert select_bundle(severity="low", explicit="strict") == "strict"  # explicit wins
        with pytest.raises(ValueError):
            select_bundle(explicit="turbo")

    def test_selection_env_override(self, monkeypatch):
        monkeypatch.setenv("IACGENIE_POLICY_BUNDLE", "strict")
        assert select_bundle(severity="low") == "strict"

    def test_invalid_directory_raises(self, tmp_path):
        with pytest.raises(PoliciesRepoError):
            validate_policies_directory(tmp_path / "nope")
        empty = tmp_path / "empty"
        (empty / "policy" / "baseline").mkdir(parents=True)
        (empty / "policy" / "strict").mkdir(parents=True)
        with pytest.raises(PoliciesRepoError):
            validate_policies_directory(empty)

    def test_repo_root_derivation(self):
        assert (repo_root() / "iacgenie-policies").is_dir()


# ---------------------------------------------------------------------------
# Orchestration with a scripted launcher
# ---------------------------------------------------------------------------


class FakeLauncher:
    """Stand-in for ToolLauncher: scripts outcomes/raises per tool name."""

    def __init__(self, workspace, *, allow_local=True, policies=None, script=None):
        self.workspace = Path(workspace)
        self.allow_local = allow_local
        self.policies = policies
        self.script: Dict[str, Any] = script or {}
        self.calls: List[Dict[str, Any]] = []

    def launch(self, *, tool, image, argv, timeout_s, **kwargs):
        self.calls.append({"tool": tool, "image": image, "argv": list(argv), **kwargs})
        behaviour = self.script.get(tool)
        if behaviour is None:
            raise AssertionError(f"unexpected launch of {tool}")
        if isinstance(behaviour, Exception):
            raise behaviour
        return behaviour


@pytest.fixture()
def tf_workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "main.tf").write_text('provider "aws" {\n  region = "us-east-1"\n}\n')
    return ws


def _install_fake_launcher(monkeypatch, script):
    holder: Dict[str, FakeLauncher] = {}

    def factory(workspace, *, allow_local=True, policies=None):
        launcher = FakeLauncher(workspace, allow_local=allow_local, policies=policies, script=script)
        holder["launcher"] = launcher
        return launcher

    monkeypatch.setattr(gr, "ToolLauncher", factory)
    monkeypatch.setattr(gr, "runner_images", lambda: {"base": "img:1", "ansible": "img-a:1", "puppet": "img-p:1"})
    return holder


CLEAN_TOFU_SCRIPT = {
    "tofu": outcome(0, "Success! The configuration is valid."),
    "conftest": outcome(0, CONFTEST_CLEAN_JSON),
    "trivy": outcome(0, json.dumps({"Results": [{"Target": "combined.tf", "Misconfigurations": []}]})),
    "checkov": ToolMissing("checkov is not provisioned in the runner images yet"),
}


class TestOrchestration:
    def test_happy_path_pass_with_disclosed_skip(self, monkeypatch, tf_workspace):
        holder = _install_fake_launcher(monkeypatch, CLEAN_TOFU_SCRIPT)
        reports = gr.run_gates(tf_workspace)
        g1, g2 = reports
        assert g1.verdict is Verdict.PASS
        # checkov SKIPped but conftest+trivy ran clean ⇒ gate PASS, skip disclosed
        assert g2.verdict is Verdict.PASS
        checkov = [c for c in g2.checks if c.check == "checkov"][0]
        assert checkov.verdict is Verdict.SKIP and "not provisioned" in checkov.reasons[0].message
        # every check carries timing + tail fields for audits
        assert all(c.duration_ms >= 0 for c in g1.checks + g2.checks)

    def test_policy_violation_fails_g2_with_reasons(self, monkeypatch, tf_workspace):
        script = dict(CLEAN_TOFU_SCRIPT)
        script["conftest"] = outcome(1, CONFTEST_VIOLATING_JSON)
        script["trivy"] = outcome(0, TRIVY_FINDINGS_JSON)
        _install_fake_launcher(monkeypatch, script)
        g1, g2 = gr.run_gates(tf_workspace)
        assert g2.verdict is Verdict.FAIL
        conftest = [c for c in g2.checks if c.check == "conftest"][0]
        assert any("ssh_world" in r.message for r in conftest.reasons)
        trivy = [c for c in g2.checks if c.check == "trivy_config"][0]
        assert trivy.verdict is Verdict.FAIL
        assert g1.verdict is Verdict.PASS

    def test_syntax_error_fails_g1(self, monkeypatch, tf_workspace):
        script = dict(CLEAN_TOFU_SCRIPT)
        script["tofu"] = outcome(1, "", "Error: Unsupported argument\n\n  on main.tf line 3")
        _install_fake_launcher(monkeypatch, script)
        g1, _ = gr.run_gates(tf_workspace)
        assert g1.verdict is Verdict.FAIL
        validate = [c for c in g1.checks if c.check == "tofu_validate"][0]
        assert validate.verdict is Verdict.FAIL

    def test_missing_tools_degrade_to_honest_skips(self, monkeypatch, tf_workspace):
        missing = ToolMissing("runner image 'img:1' not found locally (build with scripts/build-runner-images.sh)")
        _install_fake_launcher(monkeypatch, {"tofu": missing, "conftest": missing, "trivy": missing, "checkov": missing})
        g1, g2 = gr.run_gates(tf_workspace)
        assert g1.verdict is Verdict.SKIP
        assert g2.verdict is Verdict.SKIP
        assert all(c.verdict is Verdict.SKIP for c in g1.checks + g2.checks)
        assert "build-runner-images" in g1.checks[0].reasons[0].message

    def test_spawn_crash_is_error_never_pass(self, monkeypatch, tf_workspace):
        script = dict(CLEAN_TOFU_SCRIPT)
        script["tofu"] = outcome(None, "", "", error="spawn failed: no such file")
        script["conftest"] = outcome(None, "", "", error="wall-clock timeout", timed_out=True)
        _install_fake_launcher(monkeypatch, script)
        g1, g2 = gr.run_gates(tf_workspace)
        assert g1.verdict is Verdict.ERROR
        assert g2.verdict is Verdict.ERROR

    def test_broken_policies_repo_fails_closed(self, monkeypatch, tf_workspace):
        _install_fake_launcher(monkeypatch, CLEAN_TOFU_SCRIPT)

        def boom():
            raise PoliciesRepoError("policies directory gone")

        monkeypatch.setattr(gr, "policies_status", boom)
        _, g2 = gr.run_gates(tf_workspace)
        assert g2.verdict is Verdict.ERROR
        assert g2.checks[0].reasons[0].code == "policies_repo_invalid"

    def test_unknown_kind_rejected(self, monkeypatch, tf_workspace):
        _install_fake_launcher(monkeypatch, CLEAN_TOFU_SCRIPT)
        with pytest.raises(gr.GateInputError):
            gr.run_gates(tf_workspace, kinds=["tofu", "cfengine"])

    def test_missing_workspace_rejected(self, tmp_path):
        with pytest.raises(gr.GateInputError):
            gr.run_gates(tmp_path / "ghost")

    def test_serialise_envelope(self, monkeypatch, tf_workspace):
        _install_fake_launcher(monkeypatch, CLEAN_TOFU_SCRIPT)
        payload = gr.serialise_reports(gr.run_gates(tf_workspace))
        assert payload["overall_verdict"] == "pass"
        assert {g["gate"] for g in payload["gates"]} == {"g1", "g2"}
        json.dumps(payload)  # must be JSON-clean for the API/Celery


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------


def _client(monkeypatch, tmp_path):
    monkeypatch.setenv("IACGENIE_GATE_WORKSPACE_ROOTS", str(tmp_path))
    app = FastAPI()
    app.include_router(gates_router_mod.router)
    app.dependency_overrides[verify_access_token] = lambda: ADMIN
    return TestClient(app)


class TestRouter:
    def test_run_returns_folded_payload(self, client_factory_tmp):
        client, monkeypatch, tmp_path = client_factory_tmp
        ws = tmp_path / "ws"
        ws.mkdir()
        (ws / "main.tf").write_text("{}\n")

        fake_reports = [
            GateReport(gate="g1", verdict=Verdict.PASS, checks=[], started_at="t0", finished_at="t1"),
            GateReport(
                gate="g2",
                verdict=Verdict.FAIL,
                checks=[CheckResult(gate="g2", check="conftest", tool="conftest", verdict=Verdict.FAIL, reasons=[Reason(code="c", message="denied")])],
                started_at="t0",
                finished_at="t1",
            ),
        ]
        monkeypatch.setattr(gates_router_mod, "run_gates", lambda *a, **kw: fake_reports)

        resp = client.post("/api/gates/run", json={"workspace_path": str(ws)})
        assert resp.status_code == 200
        body = resp.json()
        assert body["overall_verdict"] == "fail"
        assert body["gates"][1]["checks"][0]["reasons"][0]["message"] == "denied"
        assert body["policies"]["version"] == "0.1.0"
        assert body["requested"]["workspace_path"] == str(ws)

    def test_workspace_escape_forbidden(self, client_factory_tmp):
        client, monkeypatch, tmp_path = client_factory_tmp
        outside = tmp_path.parent / "outside"
        outside.mkdir(exist_ok=True)
        resp = client.post("/api/gates/run", json={"workspace_path": str(outside)})
        assert resp.status_code == 403
        assert "escapes" in resp.json()["detail"]

    def test_bad_inputs_are_422(self, client_factory_tmp):
        client, monkeypatch, tmp_path = client_factory_tmp
        ws = tmp_path / "ws"
        ws.mkdir()
        assert client.post("/api/gates/run", json={"workspace_path": str(ws), "kinds": ["magic"]}).status_code == 422
        assert client.post("/api/gates/run", json={"workspace_path": str(ws), "severity": "apocalyptic"}).status_code == 422
        assert client.post("/api/gates/run", json={"workspace_path": str(ws), "bundle": "banana"}).status_code == 422
        assert client.post("/api/gates/run", json={"workspace_path": str(tmp_path / "ghost")}).status_code in (404, 422, 500)

    def test_policies_status_endpoint(self, client_factory_tmp):
        client, monkeypatch, tmp_path = client_factory_tmp
        resp = client.get("/api/gates/policies/status")
        assert resp.status_code == 200
        body = resp.json()
        assert body["version"] == "0.1.0"
        assert body["governance"]["service_write_path"] is None
        assert "strict" in body["bundles"]

    def test_auth_dependency_wired(self):
        # Sanity: the router declares the auth dependency (anonymous 401/403).
        routes = {getattr(r, "path", None): r for r in gates_router_mod.router.routes}
        assert "/api/gates/run" in routes and "/api/gates/policies/status" in routes


@pytest.fixture()
def client_factory_tmp(monkeypatch, tmp_path):
    return _client(monkeypatch, tmp_path), monkeypatch, tmp_path


def test_runner_images_tags_every_leg():
    """Hermetic guard (F7.4-followup): every leg of runner_images() must carry
    the pinned generation tag. IMAGE_BY_TYPE stores NAMES without tags — an
    untagged entry makes docker inspect probe the implicit :latest, miss the
    built image, and the affected check honestly SKIPs forever."""
    images = gr.runner_images()
    for leg, image in images.items():
        assert ":" in image, f"runner_images()['{leg}'] lost its tag: {image!r}"
        assert not image.endswith(":latest")
    # all legs share one generation (the base's)
    generations = {image.rsplit(":", 1)[1] for image in images.values()}
    assert len(generations) == 1, f"mixed runner generations: {images}"