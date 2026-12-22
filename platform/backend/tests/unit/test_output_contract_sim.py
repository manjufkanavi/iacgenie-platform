# SPDX-License-Identifier: MPL-2.0
"""Sim-aware output-contract verdict tests (dead-loop fix).

Root cause (session c7483945): the floci transform comments out resources it
cannot emulate and cascade-prunes their referencing blocks — including every
``output`` block — so ``contract:outputs`` saw ZERO outputs and routed an
UNWINNABLE failure to LLM repair (the next transform pass re-prunes anything
repair writes). Marker strings below are copied VERBATIM from the templates in
services/sim_profiles.py (_SKIP_MARKER_TEMPLATE and the _comment_out "SIM
PRUNED" line). Orchestrator-level coverage follows tests/unit/test_contract_stage.py;
the repair-node sim-owned guard follows tests/test_orchestrator_verify_loop.py.
"""

import json
from pathlib import Path

import pytest

from services.tofu_runner import StageResult
from modules.workflow_engine.orchestrator import (
    CONTRACT_OUTPUTS_STAGE,
    WorkflowOrchestrator,
)
from modules.workflow_engine.event_broadcast import EventBroadcastService
from modules.workflow_engine.state_machine import SessionState
import services.component_validator as cv_mod
import services.output_contract as oc_mod
from services.component_validator import ComponentCheckResult
from services.output_contract import check_output_contract

SESSION_ID = "sess-simfix"

COMPS = [{"id": "webcfg", "tool": "ansible", "selector": "aws_instance.caddy"}]

# Verbatim from services/sim_profiles.py::_SKIP_MARKER_TEMPLATE
SKIP_MARKER_CADDY = (
    "# [iacgenie-sim] SKIPPED (not emulated by Floci): aws_instance.caddy — "
    "see sim_report.json"
)
# Verbatim from the _comment_out cascade-prune line in transform_stack
PRUNED_EIP = "# SIM PRUNED: referenced unavailable resource (aws_eip.caddy)"

PRUNED_EC2_TF = (
    SKIP_MARKER_CADDY + "\n"
    '# resource "aws_instance" "caddy" {\n'
    '#   ami = "ami-123"\n'
    '# }\n'
)
PRUNED_OUTPUTS_TF = (
    PRUNED_EIP + "\n"
    '# output "web_public_ips" {\n'
    '#   value = aws_eip.caddy.public_ip\n'
    '# }\n'
)


def _write_ws(tmp_path, files):
    for rel, content in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    return tmp_path


# ---------------------------------------------------------------------------
# 1. ALL violations sim-caused → verdict "skip", never repair fuel
# ---------------------------------------------------------------------------


def test_all_sim_pruned_verdict_skip(tmp_path):
    ws = _write_ws(tmp_path, {
        "tofu/ec2.tf": PRUNED_EC2_TF,
        "tofu/outputs.tf": PRUNED_OUTPUTS_TF,
    })
    res = check_output_contract(ws, COMPS)
    assert res.verdict == "skip"
    assert res.violations == []
    assert len(res.sim_suppressed) == 1
    assert res.sim_suppressed[0].selector == "aws_instance.caddy"
    assert res.warning and ("Floci" in res.warning or "simulation" in res.warning)
    assert "Environment constraint, not a code defect" in res.warning
    # A skip must NEVER broadcast error-severity repair-fuel frames.
    assert res.diagnostics() == []
    rec = res.records()
    assert rec["ok"] is True and rec["verdict"] == "skip"
    assert len(rec["sim_suppressed"]) == 1


# ---------------------------------------------------------------------------
# 2. MIXED: real violation stays fail; sim one is suppressed from violations
# ---------------------------------------------------------------------------


def test_mixed_real_and_sim_violations_fail_with_suppression(tmp_path):
    ws = _write_ws(tmp_path, {
        "tofu/ec2.tf": PRUNED_EC2_TF,
        "tofu/outputs.tf": PRUNED_OUTPUTS_TF,
    })
    comps = [
        {"id": "webcfg", "tool": "ansible", "selector": "aws_instance.caddy"},
        {"id": "dbcfg", "tool": "ansible", "selector": "aws_db_instance.main"},
    ]
    res = check_output_contract(ws, comps)
    assert res.verdict == "fail"
    # ONLY the genuinely-missing selector remains a violation.
    assert [v.selector for v in res.violations] == ["aws_db_instance.main"]
    assert [v.selector for v in res.sim_suppressed] == ["aws_instance.caddy"]
    assert res.warning and "suppressed" in res.warning
    assert "aws_instance.caddy" in res.warning
    # Repair fuel still carries only the REAL violation.
    diags = res.diagnostics()
    assert len(diags) == 1 and "aws_db_instance.main" in diags[0]["message"]


# ---------------------------------------------------------------------------
# 3. LEGACY REGRESSION: no sim markers → byte-identical legacy behavior
# ---------------------------------------------------------------------------


def test_legacy_no_markers_zero_diff(tmp_path):
    ws = _write_ws(tmp_path, {
        "tofu/main.tf": 'resource "aws_instance" "web" { ami = "x" }\n',
        "tofu/other.tf": 'output "instance_ids" { value = var.ids }\n',
    })
    comps = [{"id": "webcfg", "tool": "ansible", "selector": "aws_instance.web"}]
    res = check_output_contract(ws, comps)
    assert res.verdict == "fail"
    assert res.sim_suppressed == []
    v = res.violations[0]
    assert "aws_instance.web" in v.message
    assert "instance_ids" in v.message
    assert v.file == "tofu/main.tf"
    assert "never invents addresses" in v.message
    rec = res.records()
    assert rec["ok"] is False and rec["sim_suppressed"] == []
    assert len(res.diagnostics()) == 1


# ---------------------------------------------------------------------------
# 4. NO OVER-SUPPRESSION: pruned addr must MATCH the selector
# ---------------------------------------------------------------------------


def test_no_over_suppression_on_selector_mismatch(tmp_path):
    other_skip = (
        "# [iacgenie-sim] SKIPPED (not emulated by Floci): aws_instance.other — "
        "see sim_report.json"
    )
    ws = _write_ws(tmp_path, {
        "tofu/ec2.tf": other_skip + '\n# resource "aws_instance" "other" {}\n',
        "tofu/outputs.tf": "# SIM PRUNED: referenced unavailable resource (aws_eip.other)\n",
    })
    res = check_output_contract(ws, COMPS)  # selector targets caddy, NOT other
    assert res.verdict == "fail"
    assert res.sim_suppressed == []
    assert [v.selector for v in res.violations] == ["aws_instance.caddy"]


# ---------------------------------------------------------------------------
# 5. data.-prefixed address form normalizes like _normalize_selector
# ---------------------------------------------------------------------------


def test_data_prefixed_pruned_addr_matches_selector(tmp_path):
    ws = _write_ws(tmp_path, {
        "tofu/data.tf": (
            "# SIM PRUNED: referenced unavailable resource (data.aws_ami.ubuntu)\n"
            '# data "aws_ami" "ubuntu" {\n'
            '#   most_recent = true\n'
            '# }\n'
        ),
    })
    comps = [{"id": "webcfg", "tool": "ansible", "selector": "aws_ami.ubuntu"}]
    res = check_output_contract(ws, comps)
    assert res.verdict == "skip"
    assert res.violations == []
    assert [v.selector for v in res.sim_suppressed] == ["aws_ami.ubuntu"]
    assert res.diagnostics() == []


# ---------------------------------------------------------------------------
# Orchestrator harness (pattern copied from tests/unit/test_contract_stage.py)
# ---------------------------------------------------------------------------

FLAT_SPEC = {"provider": "aws", "resources": [{"type": "aws_vpc", "name": "main"}]}

COMPOSITE_SPEC = {
    "provider": "aws",
    "resources": [{"type": "aws_instance", "name": "web"}],
    "components": [
        {"id": "infra", "tool": "opentofu",
         "resources": [{"type": "aws_instance", "name": "web"}]},
        {"id": "webcfg", "tool": "ansible", "intent": "install & enable caddy",
         "targets": {"from_component": "infra", "selector": "aws_instance.caddy"}},
    ],
}


class FakeRedis:
    def __init__(self):
        self.published = []

    def is_connected(self):
        return True

    def publish(self, channel, payload):
        self.published.append((channel, payload))
        return 1


def make_service():
    return EventBroadcastService(redis_client=FakeRedis()), FakeRedis()


@pytest.fixture(autouse=True)
def isolate_workspace(monkeypatch, tmp_path):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    return tmp_path


@pytest.fixture(autouse=True)
def _allow_apply_gate(monkeypatch):
    from human_loop.approval_service import ApprovalService

    async def _always_ok(self, session_id, latest_plan_sha256):
        return (True, "")

    monkeypatch.setattr(ApprovalService, "check_apply_gate", _always_ok)


@pytest.fixture(autouse=True)
def _p21_cm_legs_succeed(monkeypatch):
    from agents import cm_stage_agent
    from services import cm_stages

    async def _ok_run(adapter, project_id, session_id, cm_tool, work_dir, kind, **kwargs):
        return (
            {"id": "binding-simfix", "cm_type": cm_tool},
            {"id": "run-simfix", "status": "succeeded", "exit_code": 0, "error": None},
        )

    monkeypatch.setattr(cm_stage_agent, "run_cm_stage", _ok_run)
    monkeypatch.setattr(cm_stages, "current_adapter", lambda: object())


@pytest.fixture(autouse=True)
def _allow_sim_guard(monkeypatch):
    from services import sim_profiles

    async def _always_floci_native(session_id):
        return sim_profiles.SimPolicy(
            sim_target="floci", sim_profile_id="floci-native", sim_enabled=True
        )

    monkeypatch.setattr(sim_profiles, "resolve_policy", _always_floci_native)


@pytest.fixture(autouse=True)
def _cm_validator_passes(monkeypatch):
    res = ComponentCheckResult(component_id="webcfg", tool="ansible",
                               namespace="cm/webcfg", verdict="pass",
                               mode="ansible-lint", exit_code=0, output_tail="",
                               diagnostics=[], warning=None, duration_ms=1)
    monkeypatch.setattr(cv_mod, "validate_component", lambda *a, **k: res)


def ok_result(stage, attempt=1):
    return StageResult(stage=stage, attempt=attempt, exit_code=0, ok=True,
                       stdout_tail="", stderr_tail="", duration_ms=7,
                       diagnostics=[], artifacts={}, log_ref=None)


class ScriptedRunner:
    def __init__(self, failures=None):
        self.failures = {k: list(v) for k, v in (failures or {}).items()}
        self.calls = []

    async def run(self, session_id, command, attempt=1, timeout=None, extra_env=None):
        self.calls.append((session_id, command, attempt))
        q = self.failures.get(command)
        if q:
            return q.pop(0)
        return ok_result(command, attempt)

    def commands(self):
        return [cmd for _, cmd, _ in self.calls]


class FakeExecutor:
    def __init__(self, files=None):
        self.files = files if files is not None else []
        self.calls = []

    async def run_agent_task(self, agent_type, session_id, build_id, iteration=1, context=None):
        self.calls.append({"session_id": session_id, "iteration": iteration, "context": context})
        return {"success": True, "status": "completed", "result": {"files": self.files}}

    def repair_calls(self):
        return [c for c in self.calls if (c.get("context") or {}).get("repair")]


BASE_STATE = {
    "messages": [],
    "id": SESSION_ID,
    "prompt": "deploy ec2 and caddy server",
    "status": "CREATED",
    "current_iteration": 0,
    "max_iterations": 5,
    "retry_count": 0,
    "generated_code": "",
    "metadata": {"skip_clarify": True},
}


def build_orch(runner, executor=None):
    svc, fr = make_service()
    o = WorkflowOrchestrator(event_broadcast=svc, agent_executor=executor, tofu_runner=runner)
    return o, svc, fr


async def run_graph(o, state=None, recursion_limit=60):
    app = o._build_graph().compile()
    init = dict(BASE_STATE)
    if state:
        init.update(state)
    return await app.ainvoke(init, config={"configurable": {"thread_id": init["id"]},
                                           "recursion_limit": recursion_limit})


def write_tofu(tmp_path, files):
    d = tmp_path / SESSION_ID / "tofu"
    d.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (d / name).write_text(content)
    return tmp_path / SESSION_ID


# ---------------------------------------------------------------------------
# 6. Orchestrator-level: sim-pruned contract stage routes to ADVANCE, never repair
# ---------------------------------------------------------------------------


async def test_sim_pruned_contract_stage_advances_no_repair(tmp_path):
    """Full validating walk with the REAL checker against a pre-pruned stack:
    verdict skip → COMPLETED, zero repair calls, zero human_review."""
    write_tofu(tmp_path, {
        "ec2.tf": PRUNED_EC2_TF,
        "outputs.tf": PRUNED_OUTPUTS_TF,
    })
    runner = ScriptedRunner()
    # NO executor: pre-written fixtures ARE the generated code (mirrors
    # test_contract_stage's happy-path harness); a repair route would need one
    # and surface via status/repair_count assertions below.
    orch, _, _ = build_orch(runner)
    result = await run_graph(orch, {"metadata": {"skip_clarify": True,
                                                 "project_id": "proj-simfix",
                                                 "refined_spec": json.loads(json.dumps(COMPOSITE_SPEC))}})
    assert result["status"] == SessionState.COMPLETED.value
    vr = result["validation_results"][CONTRACT_OUTPUTS_STAGE]
    assert vr["verdict"] == "skip" and vr["ok"] is True
    assert len(vr["sim_suppressed"]) == 1
    assert result.get("repair_count", 0) == 0


# ---------------------------------------------------------------------------
# 7. Repair-node guard: sim-owned artifacts are never written by repair
# ---------------------------------------------------------------------------


async def test_repair_node_bails_on_only_sim_owned_artifacts(isolate_workspace):
    executor = FakeExecutor(files=[
        {"name": "provider_overrides.tf", "content": 'provider "aws" {}\n', "language": "hcl"},
    ])
    orch, _, _ = build_orch(None, executor)
    node = orch._make_repair_node()
    state = dict(BASE_STATE)
    state["repair_request"] = {"stage": CONTRACT_OUTPUTS_STAGE, "diagnostics": []}
    out = await node(state)
    assert out["status"] == SessionState.HUMAN_REVIEW.value
    reason = out.get("escalation_reason") or ""
    assert "only simulation-owned artifacts" in reason
    assert "provider_overrides.tf" in reason
    # Nothing was written into the workspace.
    ws = Path(isolate_workspace) / SESSION_ID
    assert not (ws / "provider_overrides.tf").exists()


async def test_repair_node_writes_non_sim_files_when_mixed(isolate_workspace):
    executor = FakeExecutor(files=[
        {"name": "provider_overrides.tf", "content": 'provider "aws" {}\n', "language": "hcl"},
        {"name": "tofu/outputs.tf",
         "content": 'output "web_public_ips" { value = aws_instance.web[*].public_ip }\n',
         "language": "hcl"},
    ])
    orch, _, _ = build_orch(None, executor)
    node = orch._make_repair_node()
    state = dict(BASE_STATE)
    state["repair_request"] = {"stage": CONTRACT_OUTPUTS_STAGE, "diagnostics": []}
    out = await node(state)
    assert out["status"] == SessionState.CODING.value  # wrote main file, route back
    meta = out.get("metadata") or {}
    assert meta["last_repair"]["files"] == ["tofu/outputs.tf"]
    ws = Path(isolate_workspace) / SESSION_ID
    assert not (ws / "provider_overrides.tf").exists()
    assert (ws / "tofu" / "outputs.tf").exists()
