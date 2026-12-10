# SPDX-License-Identifier: MPL-2.0
"""F7.5 G3 semantic plan check — hermetic unit tests (no docker, no network, no DB).

Mirrors ``tests/unit/test_gates.py``: a scripted fake launcher stands in for
:class:`~services.gates.launcher.ToolLauncher` so every verdict path — PASS /
WARN / FAIL / SKIP / ERROR — is exercised deterministically, and the router is
tested through a minimal FastAPI app with auth overridden.

The plan documents fed to :func:`classify_plan` use the shapes ``tofu show -json``
really emits (legacy ``add`` AND modern OpenTofu ``create``, ``delete``+``create``
pairs for replaces, ``no-op``/``read`` inert entries).

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_gates_g3.py -q
"""

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import routers.gates as gates_router_mod  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services.gates import gate_runner as gr  # noqa: E402
from services.gates import semantic_g3 as sg3  # noqa: E402
from services.gates.executors import CommandOutcome  # noqa: E402
from services.gates.launcher import ToolMissing  # noqa: E402
from services.gates.models import GateReport, Verdict  # noqa: E402

ADMIN = {"uid": "uid-admin", "email": "admin@example.com", "role": "admin"}
OWNER = {"uid": "uid-owner", "email": "owner@example.com", "role": "owner"}
PEASANT = {"uid": "uid-dev", "email": "dev@example.com", "role": "developer"}


# ---------------------------------------------------------------------------
# Helpers: outcomes + captured-shape plan documents
# ---------------------------------------------------------------------------


def outcome(exit_code: Optional[int], stdout: str = "", stderr: str = "", *, error: Optional[str] = None, timed_out: bool = False) -> CommandOutcome:
    return CommandOutcome(argv=["x"], exit_code=exit_code, stdout=stdout, stderr=stderr, error=error, timed_out=timed_out, duration_ms=5)


def change(address: str, resource_type: str, actions: List[str], after: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """One ``resource_changes`` entry in the shape ``tofu show -json`` emits."""
    return {"address": address, "type": resource_type, "name": address.rsplit(".", 1)[-1], "change": {"actions": actions, "before": None, "after": after}}


def show_document(*changes: Dict[str, Any]) -> str:
    return json.dumps({"format_version": "1.2", "terraform_version": "1.9.0", "resource_changes": list(changes)})


ADD_ONLY = show_document(change("aws_s3_bucket.logs", "aws_s3_bucket", ["create"]))
UPDATE_ONLY = show_document(change("aws_instance.web", "aws_instance", ["update"], {"instance_type": "t3.micro"}))
WITH_DESTROY = show_document(
    change("aws_instance.old", "aws_instance", ["delete"]),
    change("aws_instance.new", "aws_instance", ["create"], {"instance_type": "m5.large"}),
)
REPLACE_PAIR = show_document(change("aws_instance.web", "aws_instance", ["delete", "create"], {"instance_type": "t3.micro"}))
INERT_ONLY = show_document(
    change("aws_iam_role.idle", "aws_iam_role", ["no-op"]),
    change("data.aws_ami.kernel", "aws_ami", ["read"]),
)


# ---------------------------------------------------------------------------
# Fake launcher (dispatches on tool + subcommand, queues repeated outcomes)
# ---------------------------------------------------------------------------


def _key(tool: str, argv: List[str]) -> Tuple[str, str]:
    return tool, (argv[1] if len(argv) > 1 else "")


class FakeLauncher:
    """Stand-in for :class:`ToolLauncher`: scripts outcomes per ``(tool, subcmd)``.

    A scripted value is either an :class:`CommandOutcome`, a callable ``(argv,
    timeout_s)`` (used to inspect the ephemeral clone mid-run), or an exception
    instance — which is how ``ToolMissing`` (unprovisioned tool) reaches the
    engine. Anything unscripted is an error, so a stray tool call can never pass
    unnoticed.
    """

    def __init__(self, workspace, *, allow_local: bool = True, policies=None, script: Optional[Dict[Any, Any]] = None):
        self.workspace = Path(workspace)
        self.allow_local = allow_local
        self.policies = policies
        self.script: Dict[Tuple[str, str], Any] = {_normalise_key(k): v for k, v in (script or {}).items()}
        self.calls: List[Dict[str, Any]] = []
        self.snapshots: Dict[str, List[str]] = {}

    def launch(self, *, tool: str, image, argv, timeout_s: float, **kwargs) -> CommandOutcome:
        self.calls.append({"tool": tool, "image": image, "argv": list(argv), "timeout_s": timeout_s, **kwargs})
        behaviour = self.script.get(_key(tool, list(argv)))
        if behaviour is None:
            raise AssertionError(f"unexpected launch: {tool} {' '.join(str(slot) for slot in argv[1:])}")
        if isinstance(behaviour, BaseException):
            raise behaviour
        if callable(behaviour):
            return behaviour(list(argv), timeout_s)  # type: ignore[misc]
        return behaviour

    def snapshot(self, label: str) -> List[str]:
        """Record the visible contents of the ephemeral workspace (test hook)."""
        self.snapshots[label] = sorted(path.name for path in self.workspace.iterdir())
        return self.snapshots[label]


def _normalise_key(key: Any) -> Tuple[str, str]:
    if isinstance(key, str):
        return key, ""
    parts = tuple(key)
    return parts[0], (parts[1] if len(parts) > 1 else "")


SCRIPT_OK = {
    ("tofu", "init"): outcome(0, "Initializing provider plugins..."),
    ("tofu", "plan"): outcome(2, "Plan: 1 to add, 0 to change, 0 to destroy."),
    ("tofu", "show"): outcome(0, ADD_ONLY),
}


def _script(overrides: Dict[Any, Any]) -> Dict[Any, Any]:
    """SCRIPT_OK with per-test overrides (tuple keys cannot travel via ``**``)."""
    return {**SCRIPT_OK, **overrides}


#: Every launcher the engine has built during the current test (probes bind to
#: the newest one, which lets a script be assembled BEFORE the run starts).
_INSTANTIATED: List[FakeLauncher] = []


def _install(monkeypatch, script: Dict[Any, Any]) -> Dict[str, FakeLauncher]:
    """Point the engine at a fake launcher; returns the holder of the instance."""
    holder: Dict[str, FakeLauncher] = {}
    _INSTANTIATED.clear()

    def factory(workspace, *, allow_local: bool = True, policies=None) -> FakeLauncher:
        launcher = FakeLauncher(workspace, allow_local=allow_local, policies=policies, script=script)
        holder["launcher"] = launcher
        _INSTANTIATED.append(launcher)
        return launcher

    monkeypatch.setattr(sg3, "ToolLauncher", factory)
    monkeypatch.setattr(sg3, "runner_images", lambda: {"base": "iacgenie-runner-base:test"})
    return holder


@pytest.fixture()
def tf_workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "main.tf").write_text('provider "aws" {\n  region = "us-east-1"\n}\n')
    return workspace


def _codes(report: GateReport) -> List[str]:
    return [reason.code for check in report.checks for reason in check.reasons]


# ---------------------------------------------------------------------------
# 1. classify_plan — pure classification vocabulary
# ---------------------------------------------------------------------------


class TestClassifyPlan:
    def test_pure_addition_converges(self):
        result = sg3.classify_plan(json.loads(ADD_ONLY))
        assert result["classification"] == "converges_to_code"
        assert result["counts"]["adds"] == 1
        assert result["destroyed_addresses"] == []
        assert result["changed_addresses"] == ["aws_s3_bucket.logs"]

    def test_legacy_add_spelling_also_counts(self):
        result = sg3.classify_plan(json.loads(show_document(change("aws_iam_role.x", "aws_iam_role", ["add"]))))
        assert result["classification"] == "converges_to_code"
        assert result["counts"]["adds"] == 1

    def test_update_only_converges(self):
        result = sg3.classify_plan(json.loads(UPDATE_ONLY))
        assert result["classification"] == "converges_to_code"
        assert result["counts"]["updates"] == 1
        assert result["changed_addresses"] == ["aws_instance.web"]

    def test_delete_introduces_destroys(self):
        result = sg3.classify_plan(json.loads(WITH_DESTROY))
        assert result["classification"] == "introduces_destroys"
        assert result["counts"]["destroys"] == 1
        assert result["destroyed_addresses"] == ["aws_instance.old"]

    def test_replace_pair_charged_as_one_destroy(self):
        result = sg3.classify_plan(json.loads(REPLACE_PAIR))
        assert result["classification"] == "introduces_destroys"
        assert result["counts"]["replacements"] == 1
        assert result["counts"]["destroys"] == 1
        assert result["destroyed_addresses"] == ["aws_instance.web"]

    def test_noop_and_read_only_is_no_effect(self):
        result = sg3.classify_plan(json.loads(INERT_ONLY))
        assert result["classification"] == "no_effect"
        assert result["counts"] == {
            "adds": 0,
            "updates": 0,
            "destroys": 0,
            "replacements": 0,
            "no_ops": 1,
            "reads": 1,
            "total": 2,
        }

    def test_empty_plan_is_no_effect(self):
        result = sg3.classify_plan({"format_version": "1.2", "resource_changes": []})
        assert result["classification"] == "no_effect"
        assert result["counts"]["total"] == 0

    @pytest.mark.parametrize("garbage", [None, "not-a-document", 42, [], {"resource_changes": "nope"}, {"resource_changes": [None, 7]}, {}])
    def test_garbage_degrades_without_raising(self, garbage):
        result = sg3.classify_plan(garbage)
        assert result["classification"] == "no_effect"
        assert result["counts"]["total"] == 0
        assert result["cost_delta"]["estimated"] is False

    def test_changed_addresses_are_capped(self):
        document = show_document(*[change(f"aws_s3_bucket.b{i}", "aws_s3_bucket", ["create"]) for i in range(250)])
        result = sg3.classify_plan(json.loads(document))
        assert len(result["changed_addresses"]) == sg3.MAX_CHANGED_ADDRESSES
        assert result["changed_addresses"] == sorted(result["changed_addresses"])

    def test_unpriceable_resource_type_declines_the_estimate(self):
        result = sg3.classify_plan(json.loads(ADD_ONLY))
        cost = result["cost_delta"]
        assert cost["estimated"] is False
        assert cost["monthly_estimate"] is None
        assert "aws_s3_bucket" in cost["unavailable_reason"]
        assert cost["affected_resource_types"] == ["aws_s3_bucket"]

    def test_cost_estimation_never_raises_when_pricing_breaks(self, monkeypatch):
        # The pricing seam blowing up must degrade to "no estimate", not to a
        # traceback escaping a pure classifier. Both the cached parent attribute
        # AND the module table are poisoned: either shortcut would hide the fault.
        import services.pricing as pricing_package

        monkeypatch.delattr(pricing_package, "levers", raising=False)
        monkeypatch.setitem(sys.modules, "services.pricing.levers", None)
        result = sg3.classify_plan(json.loads(UPDATE_ONLY))
        cost = result["cost_delta"]
        assert cost["estimated"] is False
        assert cost["monthly_estimate"] is None
        assert cost["unavailable_reason"]

    def test_cost_estimation_survives_a_raising_rate_table(self, monkeypatch):
        from services.pricing import levers

        def boom(*_args, **_kwargs):
            raise RuntimeError("rate table exploded")

        monkeypatch.setattr(levers, "build_rate_table", boom)
        cost = sg3.classify_plan(json.loads(UPDATE_ONLY))["cost_delta"]
        assert cost["estimated"] is False
        assert "RuntimeError" in cost["unavailable_reason"]

    def test_priceable_resources_get_a_disclosed_basis(self):
        cost = sg3.classify_plan(json.loads(UPDATE_ONLY))["cost_delta"]
        if not cost["estimated"]:  # pricing package absent on this install
            assert cost["unavailable_reason"]
            return
        assert cost["currency"] == "USD"
        assert cost["monthly_estimate"] > 0
        assert "LOWER BOUND" in cost["basis"]


# ---------------------------------------------------------------------------
# 2 + 3. Engine orchestration with a scripted launcher
# ---------------------------------------------------------------------------


class TestEngine:
    def test_converging_plan_passes_and_records_meta(self, monkeypatch, tf_workspace):
        holder = _install(monkeypatch, SCRIPT_OK)
        report = sg3.run_g3(tf_workspace)
        assert report.gate == "g3"
        assert report.verdict is Verdict.PASS
        assert report.meta["classification"]["classification"] == "converges_to_code"
        assert report.meta["plan_exit_code"] == 2
        assert report.meta["state_source"] == "none"
        assert report.checks[0].meta["classification"]["counts"]["adds"] == 1
        assert set(report.meta["durations_ms"]) >= {"init", "plan", "show", "total"}
        assert holder["launcher"].calls[0]["image"] == "iacgenie-runner-base:test"

    def test_plan_vector_uses_detailed_exitcode_and_saved_plan(self, monkeypatch, tf_workspace):
        holder = _install(monkeypatch, SCRIPT_OK)
        sg3.run_g3(tf_workspace)
        argvs = [call["argv"] for call in holder["launcher"].calls]
        assert ["tofu", "init", "-backend=false", "-input=false", "-no-color"] in argvs
        assert ["tofu", "plan", "-detailed-exitcode", "-input=false", "-no-color", "-out", sg3.PLAN_FILE] in argvs
        assert ["tofu", "show", "-json", sg3.PLAN_FILE] in argvs
        # Planning writes next to the code, so every tofu call must be writable.
        assert all(call.get("workspace_rw") for call in holder["launcher"].calls if call["tool"] == "tofu")

    def test_destroys_hard_stop_without_confirmation(self, monkeypatch, tf_workspace):
        script = _script({("tofu", "plan"): outcome(2, "Plan: 1 to add, 0 to change, 1 to destroy."), ("tofu", "show"): outcome(0, WITH_DESTROY)})
        _install(monkeypatch, script)
        report = sg3.run_g3(tf_workspace)
        assert report.verdict is Verdict.FAIL
        assert sg3.CODE_HARD_STOP in _codes(report)
        message = report.checks[0].reasons[0].message
        assert "aws_instance.old" in message

    def test_named_addresses_are_truncated(self, monkeypatch, tf_workspace):
        many = show_document(*[change(f"aws_instance.victim{i}", "aws_instance", ["delete"]) for i in range(30)])
        script = _script({("tofu", "show"): outcome(0, many)})
        _install(monkeypatch, script)
        report = sg3.run_g3(tf_workspace)
        assert report.verdict is Verdict.FAIL
        message = report.checks[0].reasons[0].message
        assert "...and 10 more" in message

    def test_confirmed_destroys_disclose_instead_of_blocking(self, monkeypatch, tf_workspace):
        script = _script({("tofu", "show"): outcome(0, WITH_DESTROY)})
        _install(monkeypatch, script)
        report = sg3.run_g3(tf_workspace, destroy_confirmed=True)
        assert report.verdict is Verdict.WARN
        assert sg3.CODE_ADMIN_CONFIRMED in _codes(report)
        assert report.meta["destroy_confirmed"] is True

    def test_no_effect_plan_passes(self, monkeypatch, tf_workspace):
        script = _script({("tofu", "plan"): outcome(0, "No changes. Infrastructure is up-to-date."), ("tofu", "show"): outcome(0, INERT_ONLY)})
        _install(monkeypatch, script)
        report = sg3.run_g3(tf_workspace)
        assert report.verdict is Verdict.PASS
        assert sg3.CODE_NO_CHANGES in _codes(report)

    def test_empty_state_limitation_is_disclosed(self, monkeypatch, tf_workspace):
        _install(monkeypatch, SCRIPT_OK)
        report = sg3.run_g3(tf_workspace)
        assert sg3.CODE_EMPTY_STATE in _codes(report)
        assert report.meta["state_source"] == "none"

    def test_state_snapshot_is_staged_and_recorded(self, monkeypatch, tf_workspace, tmp_path):
        snapshot = tmp_path / "prod.tfstate"
        snapshot.write_text(json.dumps({"version": 4, "resources": []}))
        holder = _install(monkeypatch, _script({("tofu", "plan"): _snapshot_behaviour(outcome(0, "Plan: 0 to add."))}))
        report = sg3.run_g3(tf_workspace, state_file=snapshot)
        assert report.meta["state_source"] == "prod.tfstate"
        assert sg3.CODE_EMPTY_STATE not in _codes(report)
        assert "terraform.tfstate" in holder["launcher"].snapshots["during-plan"]

    def test_state_source_survives_a_later_phase_failure(self, monkeypatch, tf_workspace, tmp_path):
        snapshot = tmp_path / "prod.tfstate"
        snapshot.write_text("{}")
        script = _script({("tofu", "init"): outcome(1, "", "Error: Unsupported block type")})
        _install(monkeypatch, script)
        report = sg3.run_g3(tf_workspace, state_file=snapshot)
        assert report.verdict is Verdict.FAIL
        assert report.meta["state_source"] == "prod.tfstate"

    def test_patch_phase_is_timed_when_a_diff_arrives(self, monkeypatch, tf_workspace):
        script = _script({("git", "apply"): outcome(0, "")})
        _install(monkeypatch, script)
        report = sg3.run_g3(tf_workspace, diff="--- a/main.tf\n+++ b/main.tf\n@@ -1 +1 @@\n-a\n+b\n")
        assert "patch" in report.meta["durations_ms"]

    def test_missing_workspace_raises_input_error(self, tmp_path):
        with pytest.raises(gr.GateInputError):
            sg3.run_g3(tmp_path / "ghost")

    def test_workspace_that_is_not_a_directory_raises(self, tmp_path):
        stray = tmp_path / "plain.txt"
        stray.write_text("hi")
        with pytest.raises(gr.GateInputError):
            sg3.run_g3(stray)

    def test_workspace_without_tofu_skips(self, monkeypatch, tmp_path):
        plain = tmp_path / "ansible-only"
        plain.mkdir()
        (plain / "site.yml").write_text("- hosts: all\n")
        _install(monkeypatch, SCRIPT_OK)
        report = sg3.run_g3(plain)
        assert report.verdict is Verdict.SKIP
        assert sg3.CODE_NO_ARTEFACTS in _codes(report)

    def test_ephemeral_workspace_is_removed_afterwards(self, monkeypatch, tf_workspace):
        holder = _install(monkeypatch, _script({("tofu", "init"): _snapshot_behaviour(outcome(0, "Initializing..."), "during-init")}))
        report = sg3.run_g3(tf_workspace)
        ephemeral = holder["launcher"].workspace
        assert ephemeral.name.startswith(sg3.EPHEMERAL_PREFIX)
        assert ephemeral.exists() is False  # the clone existed to be destroyed
        assert report.verdict is Verdict.PASS

    def test_clone_strips_caches_state_and_vcs_metadata(self, monkeypatch, tmp_path):
        workspace = tmp_path / "dirty"
        (workspace / ".terraform").mkdir(parents=True)
        (workspace / ".git").mkdir()
        workspace.joinpath("main.tf").write_text("{}\n")
        workspace.joinpath("terraform.tfstate").write_text("{}\n")
        workspace.joinpath("terraform.tfstate.backup").write_text("{}\n")
        workspace.joinpath("tfplan.bin").write_text("binary")
        (workspace / ".terraform" / "providers.tar.gz").write_text("big")
        (workspace / ".git" / "HEAD").write_text("ref")
        holder = _install(monkeypatch, _script({("tofu", "init"): _snapshot_behaviour(outcome(0, "Initializing..."), "during-init")}))
        sg3.run_g3(workspace)
        cloned = holder["launcher"].snapshots["during-init"]
        assert cloned == ["main.tf"]
        # The SOURCE tree is never mutated by a judgement.
        assert (workspace / "terraform.tfstate").exists()
        assert (workspace / ".terraform" / "providers.tar.gz").exists()

    def test_diff_is_applied_inside_the_clone_before_planning(self, monkeypatch, tf_workspace):
        holder = _install(monkeypatch, _script({("git", "apply"): outcome(0, "")}))
        report = sg3.run_g3(tf_workspace, diff="--- a/main.tf\n+++ b/main.tf\n@@ -1 +1 @@\n-a\n+b\n")
        assert report.meta["patch"] == {"applied": True, "mechanism": "git"}
        argvs = [call["argv"] for call in holder["launcher"].calls]
        assert list(sg3.GIT_APPLY_ARGV) in argvs
        assert argvs.index(list(sg3.GIT_APPLY_ARGV)) < argvs.index(["tofu", "init", "-backend=false", "-input=false", "-no-color"])

    def test_patch_falls_back_to_gnu_patch_when_git_refuses(self, monkeypatch, tf_workspace):
        script = _script({("git", "apply"): outcome(1, "", "error: corrupt patch at line 3"), ("patch", "-p1"): outcome(0, "patching file main.tf")})
        holder = _install(monkeypatch, script)
        report = sg3.run_g3(tf_workspace, diff="--- a/main.tf\n+++ b/main.tf\n@@ -1 +1 @@\n-a\n+b\n")
        assert report.meta["patch"]["mechanism"] == "patch"
        tools = [call["tool"] for call in holder["launcher"].calls]
        assert tools[:2] == ["git", "patch"]

    def test_patch_failure_blocks_the_gate(self, monkeypatch, tf_workspace):
        script = _script({("git", "apply"): outcome(1, "", "error: patch does not apply"), ("patch", "-p1"): outcome(1, "", "Hunk #1 FAILED")})
        holder = _install(monkeypatch, script)
        report = sg3.run_g3(tf_workspace, diff="--- a/main.tf\n+++ b/main.tf\n@@ -1 +1 @@\n-a\n+b\n")
        assert report.verdict is Verdict.FAIL
        assert sg3.CODE_PATCH_FAILED in _codes(report)
        assert "FAILED" in report.checks[0].reasons[0].detail
        assert not any(call["tool"] == "tofu" for call in holder["launcher"].calls)

    def test_patch_tools_absent_is_an_honest_failure(self, monkeypatch, tf_workspace):
        script = _script({("git", "apply"): ToolMissing("git not provisioned"), ("patch", "-p1"): ToolMissing("patch not provisioned")})
        _install(monkeypatch, script)
        report = sg3.run_g3(tf_workspace, diff="--- a/main.tf\n+++ b/main.tf\n@@ -1 +1 @@\n-a\n+b\n")
        assert report.verdict is Verdict.FAIL
        assert sg3.CODE_PATCH_FAILED in _codes(report)

    @pytest.mark.parametrize(
        ("stderr", "expected_verdict", "expected_code"),
        [
            ("Error downloading hashicorp/aws: dial tcp: lookup registry.opentofu.org", Verdict.ERROR, sg3.CODE_INIT_ENVIRONMENTAL),
            ("Invalid legacy version constraint for module", Verdict.FAIL, sg3.CODE_INIT_DEFECTIVE),
        ],
    )
    def test_init_failure_is_classified(self, monkeypatch, tf_workspace, stderr, expected_verdict, expected_code):
        script = _script({("tofu", "init"): outcome(1, "", stderr)})
        _install(monkeypatch, script)
        report = sg3.run_g3(tf_workspace)
        assert report.verdict is expected_verdict
        assert expected_code in _codes(report)

    def test_init_spawn_failure_is_inconclusive(self, monkeypatch, tf_workspace):
        script = _script({("tofu", "init"): outcome(None, "", "", error="spawn failed: no such file")})
        _install(monkeypatch, script)
        report = sg3.run_g3(tf_workspace)
        assert report.verdict is Verdict.ERROR
        assert sg3.CODE_INIT_ENVIRONMENTAL in _codes(report)

    def test_tofu_unavailable_skips(self, monkeypatch, tf_workspace):
        _install(monkeypatch, _script({("tofu", "init"): ToolMissing("docker unavailable and binary 'tofu' not on PATH")}))
        report = sg3.run_g3(tf_workspace)
        assert report.verdict is Verdict.SKIP
        assert sg3.CODE_TOOL_UNAVAILABLE in _codes(report)

    def test_plan_exit_one_is_an_error_not_a_pass(self, monkeypatch, tf_workspace):
        script = _script({("tofu", "plan"): outcome(1, "", "Error: Failed to read state")})
        _install(monkeypatch, script)
        report = sg3.run_g3(tf_workspace)
        assert report.verdict is Verdict.ERROR
        assert sg3.CODE_PLAN_ERROR in _codes(report)

    def test_plan_wall_clock_timeout_is_an_error(self, monkeypatch, tf_workspace):
        script = _script({("tofu", "plan"): outcome(None, "", "", error="wall-clock timeout", timed_out=True)})
        _install(monkeypatch, script)
        report = sg3.run_g3(tf_workspace)
        assert report.verdict is Verdict.ERROR
        assert sg3.CODE_PLAN_ERROR in _codes(report)

    def test_zero_exit_plan_still_shows(self, monkeypatch, tf_workspace):
        script = _script({("tofu", "plan"): outcome(0, "No changes."), ("tofu", "show"): outcome(0, INERT_ONLY)})
        holder = _install(monkeypatch, script)
        report = sg3.run_g3(tf_workspace)
        assert report.verdict is Verdict.PASS
        assert report.meta["plan_exit_code"] == 0
        assert ["tofu", "show", "-json", sg3.PLAN_FILE] in [call["argv"] for call in holder["launcher"].calls]

    @pytest.mark.parametrize("payload", ["not json at all", "[1,2,3]", '"a string"', ""])
    def test_unparseable_show_is_an_error(self, monkeypatch, tf_workspace, payload):
        script = _script({("tofu", "show"): outcome(0, payload)})
        _install(monkeypatch, script)
        report = sg3.run_g3(tf_workspace)
        assert report.verdict is Verdict.ERROR
        assert sg3.CODE_SHOW_UNPARSEABLE in _codes(report)

    def test_show_render_failure_is_an_error(self, monkeypatch, tf_workspace):
        script = _script({("tofu", "show"): outcome(1, "", "The plan file was not found")})
        _install(monkeypatch, script)
        report = sg3.run_g3(tf_workspace)
        assert report.verdict is Verdict.ERROR
        assert sg3.CODE_SHOW_ERROR in _codes(report)

    def test_unexpected_exception_becomes_an_error_report(self, monkeypatch, tf_workspace):
        _install(monkeypatch, SCRIPT_OK)

        def explode(*_args, **_kwargs):
            raise RuntimeError("disk on fire")

        monkeypatch.setattr(sg3, "_clone_into", explode)
        report = sg3.run_g3(tf_workspace)
        assert report.verdict is Verdict.ERROR
        assert sg3.CODE_INTERNAL in _codes(report)

    def test_temporary_root_can_be_pinned(self, monkeypatch, tf_workspace, tmp_path):
        custom = tmp_path / "g3-scratch"
        custom.mkdir()
        monkeypatch.setenv("IACGENIE_G3_TMPROOT", str(custom))
        holder = _install(monkeypatch, SCRIPT_OK)
        sg3.run_g3(tf_workspace)
        assert holder["launcher"].workspace.parent == custom

    def test_reports_serialise_cleanly(self, monkeypatch, tf_workspace):
        _install(monkeypatch, _script({("tofu", "show"): outcome(0, WITH_DESTROY)}))
        payload = gr.serialise_reports([sg3.run_g3(tf_workspace)])
        assert payload["overall_verdict"] == "fail"
        json.dumps(payload)  # must survive the JSON encoder on the way to the UI


def _snapshot_behaviour(reply: CommandOutcome, label: str = "during-plan"):
    """Behaviour factory: freeze the clone's contents at this phase, then reply.

    Lets a test inspect the ephemeral workspace WHILE the engine is still inside
    it — the only honest way to assert what got cloned, staged and removed.
    """

    def behaviour(_argv, _timeout):
        if _INSTANTIATED:
            _INSTANTIATED[-1].snapshot(label)
        return reply

    return behaviour


# ---------------------------------------------------------------------------
# 4. Router — confirmation contract, roles, confinement
# ---------------------------------------------------------------------------


def _stub_engine(monkeypatch, report: GateReport) -> Dict[str, Any]:
    """Replace the engine with a spy; returns the dict of captured kwargs."""
    captured: Dict[str, Any] = {}

    def fake_run(workspace_path, **kwargs):
        captured["workspace_path"] = workspace_path
        captured.update(kwargs)
        return report

    monkeypatch.setattr(gates_router_mod, "run_g3", fake_run)
    return captured


def _pass_report() -> GateReport:
    return GateReport(gate="g3", verdict=Verdict.PASS, checks=[], started_at="t0", finished_at="t1", meta={"classification": {"classification": "converges_to_code"}})


def _client(monkeypatch, tmp_path: Path, user: Dict[str, Any] = ADMIN) -> TestClient:
    monkeypatch.setenv("IACGENIE_GATE_WORKSPACE_ROOTS", str(tmp_path))
    app = FastAPI()
    app.include_router(gates_router_mod.router)
    app.dependency_overrides[verify_access_token] = lambda: user
    return TestClient(app)


class TestRouter:
    def test_route_is_registered_and_authenticated(self):
        routes = {getattr(route, "path", None) for route in gates_router_mod.router.routes}
        assert "/api/gates/g3" in routes

    def test_invalid_confirmation_is_rejected_before_compute(self, monkeypatch, tmp_path):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        captured = _stub_engine(monkeypatch, _pass_report())
        client = _client(monkeypatch, tmp_path)
        response = client.post(
            "/api/gates/g3",
            json={"workspace_path": str(workspace), "destroy_confirmation": "yeah sure, destroy everything"},
        )
        assert response.status_code == 422
        assert gates_router_mod.DESTROY_CONFIRMATION_PHRASE in response.json()["detail"]
        assert captured == {}  # no runner compute burned on a typo

    def test_confirmation_matching_is_case_sensitive(self):
        presented, valid = gates_router_mod._destroy_confirmation_state(gates_router_mod.DESTROY_CONFIRMATION_PHRASE.lower())
        assert (presented, valid) == (True, False)
        assert gates_router_mod._destroy_confirmation_state(None) == (False, False)
        assert gates_router_mod._destroy_confirmation_state(f"  {gates_router_mod.DESTROY_CONFIRMATION_PHRASE}\n") == (True, True)

    def test_valid_confirmation_from_non_admin_is_forbidden(self, monkeypatch, tmp_path):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        captured = _stub_engine(monkeypatch, _pass_report())
        client = _client(monkeypatch, tmp_path, user=PEASANT)
        response = client.post(
            "/api/gates/g3",
            json={"workspace_path": str(workspace), "destroy_confirmation": gates_router_mod.DESTROY_CONFIRMATION_PHRASE},
        )
        assert response.status_code == 403
        assert captured == {}

    def test_owner_role_may_confirm(self, monkeypatch, tmp_path):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        captured = _stub_engine(monkeypatch, _pass_report())
        client = _client(monkeypatch, tmp_path, user=OWNER)
        response = client.post(
            "/api/gates/g3",
            json={"workspace_path": str(workspace), "destroy_confirmation": gates_router_mod.DESTROY_CONFIRMATION_PHRASE},
        )
        assert response.status_code == 200
        assert captured["destroy_confirmed"] is True

    def test_admin_confirmation_flows_into_the_engine(self, monkeypatch, tmp_path):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        captured = _stub_engine(monkeypatch, _pass_report())
        client = _client(monkeypatch, tmp_path)
        response = client.post(
            "/api/gates/g3",
            json={"workspace_path": str(workspace), "destroy_confirmation": gates_router_mod.DESTROY_CONFIRMATION_PHRASE},
        )
        assert response.status_code == 200
        assert captured["destroy_confirmed"] is True
        assert captured["diff"] is None
        assert captured["state_file"] is None

    def test_no_confirmation_still_answers_with_the_hard_stop(self, monkeypatch, tmp_path):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        hard_stop = GateReport(
            gate="g3",
            verdict=Verdict.FAIL,
            checks=[],
            started_at="t0",
            finished_at="t1",
            meta={"classification": {"classification": "introduces_destroys"}},
        )
        captured = _stub_engine(monkeypatch, hard_stop)
        client = _client(monkeypatch, tmp_path)
        response = client.post("/api/gates/g3", json={"workspace_path": str(workspace)})
        assert response.status_code == 200
        body = response.json()
        assert body["overall_verdict"] == "fail"
        assert body["classification"]["classification"] == "introduces_destroys"
        assert captured["destroy_confirmed"] is False

    def test_response_echoes_inputs_but_never_the_phrase(self, monkeypatch, tmp_path):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        _stub_engine(monkeypatch, _pass_report())
        client = _client(monkeypatch, tmp_path)
        response = client.post(
            "/api/gates/g3",
            json={"workspace_path": str(workspace), "diff": "--- a/x\n+++ b/x\n", "destroy_confirmation": gates_router_mod.DESTROY_CONFIRMATION_PHRASE},
        )
        body = response.json()
        assert body["requested"] == {
            "workspace_path": str(workspace),
            "diff_supplied": True,
            "state_file_supplied": False,
            "destroy_confirmation_supplied": True,
            "destroy_confirmation_accepted": True,
        }
        assert gates_router_mod.DESTROY_CONFIRMATION_PHRASE not in json.dumps(body)

    def test_workspace_escape_is_forbidden(self, monkeypatch, tmp_path):
        outside = tmp_path.parent / "outside"
        outside.mkdir(exist_ok=True)
        _stub_engine(monkeypatch, _pass_report())
        client = _client(monkeypatch, tmp_path)
        response = client.post("/api/gates/g3", json={"workspace_path": str(outside)})
        assert response.status_code == 403
        assert "escapes" in response.json()["detail"]

    def test_state_file_escape_is_forbidden(self, monkeypatch, tmp_path):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        outsider = tmp_path.parent / "prod.tfstate"
        outsider.write_text("{}")
        _stub_engine(monkeypatch, _pass_report())
        client = _client(monkeypatch, tmp_path)
        response = client.post("/api/gates/g3", json={"workspace_path": str(workspace), "state_file": str(outsider)})
        assert response.status_code == 403
        assert "state_file" in response.json()["detail"]

    def test_state_file_inside_roots_is_passed_through(self, monkeypatch, tmp_path):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        snapshot = tmp_path / "prod.tfstate"
        snapshot.write_text("{}")
        captured = _stub_engine(monkeypatch, _pass_report())
        client = _client(monkeypatch, tmp_path)
        response = client.post("/api/gates/g3", json={"workspace_path": str(workspace), "state_file": str(snapshot)})
        assert response.status_code == 200
        assert captured["state_file"] == snapshot

    def test_engine_input_error_maps_to_422(self, monkeypatch, tmp_path):
        workspace = tmp_path / "ws"
        workspace.mkdir()

        def reject(*_args, **_kwargs):
            raise gr.GateInputError("workspace path is not a directory")

        monkeypatch.setattr(gates_router_mod, "run_g3", reject)
        client = _client(monkeypatch, tmp_path)
        response = client.post("/api/gates/g3", json={"workspace_path": str(workspace)})
        assert response.status_code == 422

    def test_engine_crash_does_not_leak_a_traceback(self, monkeypatch, tmp_path):
        workspace = tmp_path / "ws"
        workspace.mkdir()

        def explode(*_args, **_kwargs):
            raise RuntimeError("boom")

        monkeypatch.setattr(gates_router_mod, "run_g3", explode)
        client = _client(monkeypatch, tmp_path)
        response = client.post("/api/gates/g3", json={"workspace_path": str(workspace)})
        assert response.status_code == 500
        assert "Traceback" not in response.text


# ---------------------------------------------------------------------------
# 5. run_gates wiring (opt-in third report)
# ---------------------------------------------------------------------------


def _stub_static_gates(monkeypatch) -> None:
    """Neutralise G1/G2 so the wiring test exercises ORDERING, not tool output."""
    monkeypatch.setattr(gr, "_run_g1", lambda launcher, images, *, kinds: [])
    monkeypatch.setattr(gr, "_run_g2", lambda launcher, images, **kwargs: [])


class TestGateRunnerWiring:
    def test_default_call_is_unchanged(self, monkeypatch, tf_workspace):
        _stub_static_gates(monkeypatch)
        reports = gr.run_gates(tf_workspace)
        assert [report.gate for report in reports] == ["g1", "g2"]

    def test_include_g3_appends_the_semantic_report(self, monkeypatch, tf_workspace):
        _stub_static_gates(monkeypatch)
        seen: Dict[str, Any] = {}

        def fake_run_g3(workspace_path, **kwargs):
            seen["workspace_path"] = workspace_path
            seen.update(kwargs)
            return GateReport(gate="g3", verdict=Verdict.PASS, checks=[], started_at="t0", finished_at="t1")

        monkeypatch.setattr(sg3, "run_g3", fake_run_g3)
        reports = gr.run_gates(tf_workspace, include_g3=True, destroy_confirmed=True)
        assert [report.gate for report in reports] == ["g1", "g2", "g3"]
        assert seen["destroy_confirmed"] is True
        assert seen["workspace_path"] == tf_workspace.resolve()

    def test_g3_opt_in_defaults_keep_existing_callers_untouched(self):
        import inspect

        signature = inspect.signature(gr.run_gates)
        assert signature.parameters["include_g3"].default is False
        assert signature.parameters["destroy_confirmed"].default is False
