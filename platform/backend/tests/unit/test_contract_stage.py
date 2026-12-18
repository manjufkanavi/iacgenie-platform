# SPDX-License-Identifier: MPL-2.0
"""Card P3.1 orchestrator tests: contract:outputs pseudo-stage + repair walk.

Offline by design (same fake pattern as tests/unit/test_cm_validate_stage):
TofuRunner scripted, LLM executor fake, output-contract checker patched at
its module seam (the orchestrator lazy-imports it). Includes the LEGACY
ZERO-DIFF characterization proofs (flat / single-opentofu specs never see a
contract: stage and never invoke the checker).
"""

import json

import pytest

from services.tofu_runner import StageResult
from modules.workflow_engine.orchestrator import (
    CONTRACT_OUTPUTS_STAGE,
    VERIFY_SEQUENCE,
    WorkflowOrchestrator,
)
from modules.workflow_engine.event_broadcast import EventBroadcastService
from modules.workflow_engine.state_machine import SessionState
import services.component_validator as cv_mod
import services.output_contract as oc_mod
from services.component_validator import ComponentCheckResult
from services.coder_prompt_packs import (
    NAMED_OUTPUTS_CONVENTION_RULE,
    OPENTOFU_SYSTEM_PROMPT,
)

SESSION_ID = "sess-p31"

FLAT_SPEC = {"provider": "aws", "resources": [{"type": "aws_vpc", "name": "main"}]}

COMPOSITE_SPEC = {
    "provider": "aws",
    "resources": [{"type": "aws_instance", "name": "web"}],
    "components": [
        {"id": "infra", "tool": "opentofu",
         "resources": [{"type": "aws_instance", "name": "web"}]},
        {"id": "webcfg", "tool": "ansible", "intent": "install & enable nginx",
         "targets": {"from_component": "infra", "selector": "aws_instance.web"}},
    ],
}

MAIN_TF = 'resource "aws_instance" "web" {\n  ami = "ami-123"\n}\n'
OUTPUTS_TF = 'output "web_public_ips" {\n  value = aws_instance.web[*].public_ip\n}\n'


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


@pytest.fixture(autouse=True)
def _allow_apply_gate(monkeypatch):
    from human_loop.approval_service import ApprovalService

    async def _always_ok(self, session_id, latest_plan_sha256):
        return (True, "")

    monkeypatch.setattr(ApprovalService, "check_apply_gate", _always_ok)


@pytest.fixture(autouse=True)
def _p21_cm_legs_succeed(monkeypatch):
    """Composite sessions detour through the CM legs after APPLY; double the
    shared helper here (its machinery has its own suite)."""
    from agents import cm_stage_agent
    from services import cm_stages

    async def _ok_run(adapter, project_id, session_id, cm_tool, work_dir, kind, **kwargs):
        return (
            {"id": "binding-p31", "cm_type": cm_tool},
            {"id": "run-p31", "status": "succeeded", "exit_code": 0, "error": None},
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
    """The cm:<id> static-validation leg passes so tests focus on the
    contract stage (validator machinery has its own suites)."""
    res = ComponentCheckResult(component_id="webcfg", tool="ansible",
                               namespace="cm/webcfg", verdict="pass",
                               mode="ansible-lint", exit_code=0, output_tail="",
                               diagnostics=[], warning=None, duration_ms=1)
    monkeypatch.setattr(cv_mod, "validate_component", lambda *a, **k: res)


def ok_result(stage, attempt=1):
    return StageResult(stage=stage, attempt=attempt, exit_code=0, ok=True,
                       stdout_tail="", stderr_tail="", duration_ms=7,
                       diagnostics=[], artifacts={}, log_ref=None)


def fail_result(stage, attempt=1, tail="Error: syntax error at line 3"):
    return StageResult(stage=stage, attempt=attempt, exit_code=1, ok=False,
                       stdout_tail="", stderr_tail=tail, duration_ms=5,
                       diagnostics=[{"severity": "error", "message": tail,
                                     "file": None, "line": None, "column": None,
                                     "snippet": None}],
                       artifacts={}, log_ref=None)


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
    "prompt": "create a web server and configure nginx",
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


@pytest.fixture
def patch_checker(monkeypatch):
    """Patch the module-seam the orchestrator imports at call time."""
    class Patched:
        def __init__(self, results):
            self.results = list(results) if isinstance(results, list) else None
            self.single = None if isinstance(results, list) else results
            self.calls = []  # (workspace, components)

        def __call__(self, workspace, components, **kwargs):
            self.calls.append((str(workspace), components))
            if self.results is not None:
                return self.results.pop(0) if len(self.results) > 1 else self.results[0]
            return self.single

    def _patch(results):
        p = Patched(results)
        monkeypatch.setattr(oc_mod, "check_output_contract", p)
        return p

    return _patch


def contract_fail():
    msg = oc_mod._violation_message("webcfg", "ansible", "aws_instance.web",
                                    ["instance_ids"])
    v = oc_mod.ContractViolation(component_id="webcfg", tool="ansible",
                                 selector="aws_instance.web",
                                 outputs_available=["instance_ids"],
                                 file="tofu/main.tf", message=msg)
    return oc_mod.ContractCheckResult(verdict="fail", violations=[v],
                                      outputs_found=["instance_ids"],
                                      outputs_matched={}, files_scanned=1,
                                      duration_ms=3, warning=None)


def contract_pass(matched=("web_public_ips",)):
    return oc_mod.ContractCheckResult(verdict="pass", violations=[],
                                      outputs_found=list(matched),
                                      outputs_matched={"webcfg": list(matched)},
                                      files_scanned=2, duration_ms=2, warning=None)


def contract_error():
    return oc_mod.ContractCheckResult(verdict="error", warning="unreadable: disk gone",
                                      duration_ms=1)


def write_tofu(tmp_path, files):
    d = tmp_path / SESSION_ID / "tofu"
    d.mkdir(parents=True, exist_ok=True)
    for name, content in files.items():
        (d / name).write_text(content)
    return tmp_path / SESSION_ID


# ---------------------------------------------------------------------------
# 1. Legacy characterization (zero-diff)
# ---------------------------------------------------------------------------


async def test_flat_spec_validating_sequence_is_byte_identical(tmp_path, patch_checker):
    """Flat spec → validating runs EXACTLY the 6 legacy commands; NO contract
    stage, NO contract: key, checker NEVER invoked."""
    p = patch_checker(contract_pass())  # must NEVER be called for flat specs
    runner = ScriptedRunner()
    orch, _, _ = build_orch(runner)
    result = await run_graph(orch, {"metadata": {"skip_clarify": True,
                                                 "project_id": "proj-p31",
                                                 "refined_spec": FLAT_SPEC}})
    assert runner.commands() == ["fmt", "init", "validate", "plan", "apply", "validate"]
    vr = result.get("validation_results") or {}
    assert not any(str(k).startswith(CONTRACT_OUTPUTS_STAGE) for k in vr)
    assert not any("contract:" in str(k) for k in vr)
    assert p.calls == []
    assert result["status"] == SessionState.COMPLETED.value


async def test_single_opentofu_component_spec_gains_no_contract_stage(tmp_path, patch_checker):
    p = patch_checker(contract_pass())
    runner = ScriptedRunner()
    orch, _, _ = build_orch(runner)
    spec = {"provider": "aws", "resources": [{"type": "aws_vpc", "name": "main"}],
            "components": [{"id": "infra", "tool": "opentofu",
                            "resources": [{"type": "aws_vpc", "name": "main"}]}]}
    result = await run_graph(orch, {"metadata": {"skip_clarify": True,
                                                 "project_id": "proj-p31",
                                                 "refined_spec": spec}})
    assert runner.commands() == ["fmt", "init", "validate", "plan", "apply", "validate"]
    vr = result.get("validation_results") or {}
    assert not any("contract:" in str(k) for k in vr)
    assert p.calls == []


async def test_composite_without_selector_gains_no_contract_stage(tmp_path, patch_checker):
    """CM component WITHOUT a declared selector → not checked (risk note 5)."""
    p = patch_checker(contract_pass())
    runner = ScriptedRunner()
    orch, _, _ = build_orch(runner)
    spec = json.loads(json.dumps(COMPOSITE_SPEC))
    del spec["components"][1]["targets"]
    result = await run_graph(orch, {"metadata": {"skip_clarify": True,
                                                 "project_id": "proj-p31",
                                                 "refined_spec": spec}})
    vr = result.get("validation_results") or {}
    assert not any("contract:" in str(k) for k in vr)
    assert p.calls == []
    assert result["status"] == SessionState.COMPLETED.value


# ---------------------------------------------------------------------------
# 2. Happy path: composite + matching outputs on disk → pass, no repair
# ---------------------------------------------------------------------------


async def test_composite_with_outputs_passes_contract(tmp_path, patch_checker):
    write_tofu(tmp_path, {"main.tf": MAIN_TF, "outputs.tf": OUTPUTS_TF})
    p = patch_checker(contract_pass())
    runner = ScriptedRunner()
    orch, _, _ = build_orch(runner)
    result = await run_graph(orch, {"metadata": {"skip_clarify": True,
                                                 "project_id": "proj-p31",
                                                 "refined_spec": json.loads(json.dumps(COMPOSITE_SPEC))}})
    assert result["status"] == SessionState.COMPLETED.value
    vr = result["validation_results"][CONTRACT_OUTPUTS_STAGE]
    assert vr["verdict"] == "pass" and vr["ok"] is True
    assert vr["stage"] == CONTRACT_OUTPUTS_STAGE and vr["attempt"] == 1
    assert vr["outputs_matched"] == {"webcfg": ["web_public_ips"]}
    assert p.calls and all(len(c[1]) == 1 for c in p.calls)
    assert result.get("repair_count", 0) == 0
    # contract stage runs LAST in validating (after cm:<id>)
    assert runner.commands() == ["fmt", "init", "validate", "plan", "apply", "validate"]


# ---------------------------------------------------------------------------
# 3. Headline repair walk
# ---------------------------------------------------------------------------


async def test_contract_failure_routes_legacy_repair_and_resumes(tmp_path, patch_checker):
    """Composite, no matching outputs → contract fails → legacy-template repair
    writes tofu/outputs.tf → cursor resumes at contract:outputs → pass → COMPLETED."""
    write_tofu(tmp_path, {"main.tf": MAIN_TF})  # resource, NO output blocks
    p = patch_checker([contract_fail(), contract_pass()])
    runner = ScriptedRunner()
    executor = FakeExecutor(files=[
        {"name": "tofu/outputs.tf", "content": OUTPUTS_TF, "language": "hcl"},
    ])
    orch, _, _ = build_orch(runner, executor)
    result = await run_graph(orch, {"metadata": {"skip_clarify": True,
                                                 "project_id": "proj-p31",
                                                 "refined_spec": json.loads(json.dumps(COMPOSITE_SPEC))}})

    assert result["status"] == SessionState.COMPLETED.value
    assert result["repair_count"] == 1
    # Runner commands unchanged — the contract stage never touches TofuRunner.
    assert runner.commands() == ["fmt", "init", "validate", "plan", "apply", "validate"]

    repairs = executor.repair_calls()
    assert len(repairs) == 1
    ctx = repairs[0]["context"]
    prompt = ctx["prompt"]
    # Legacy OpenTofu repair template shape (NO component routing).
    assert prompt.startswith(
        "You are repairing OpenTofu code that failed the 'contract:outputs' stage.")
    assert "FILE: <relative/path.tf>" in prompt
    assert "FILE: <cm/" not in prompt
    assert "configuration-management code for component" not in prompt
    # Diagnostics name component id + selector + available outputs.
    assert "component 'webcfg'" in prompt and "aws_instance.web" in prompt
    assert "instance_ids" in prompt
    # Repair context carries the named-outputs rule (additive system_prompt).
    assert ctx["system_prompt"] == (
        OPENTOFU_SYSTEM_PROMPT + "\n\n" + NAMED_OUTPUTS_CONVENTION_RULE
    )

    # Repaired file landed under tofu/ and was merged into generated_code.
    assert (tmp_path / SESSION_ID / "tofu" / "outputs.tf").is_file()
    gc = json.loads(result["generated_code"])
    names = [f["name"] for f in gc]
    assert "tofu/outputs.tf" in names

    vr = result["validation_results"][CONTRACT_OUTPUTS_STAGE]
    assert vr["verdict"] == "pass" and vr["attempt"] == 2


async def test_legacy_stage_repair_context_has_no_new_keys(tmp_path, patch_checker):
    """A NON-contract repair keeps the exact legacy context key set."""
    patch_checker(contract_pass())  # never called (flat spec)
    runner = ScriptedRunner(failures={"validate": [fail_result("validate")]})
    executor = FakeExecutor(files=[{"name": "main.tf", "content": MAIN_TF}])
    orch, _, _ = build_orch(runner, executor)
    result = await run_graph(orch, {"metadata": {"skip_clarify": True,
                                                 "project_id": "proj-p31",
                                                 "refined_spec": FLAT_SPEC}})
    assert result["status"] == SessionState.COMPLETED.value
    repairs = executor.repair_calls()
    assert len(repairs) == 1
    ctx = repairs[0]["context"]
    assert ctx["prompt"].startswith("You are repairing OpenTofu code that failed the 'validate' stage.")
    assert "system_prompt" not in ctx  # legacy key set untouched


# ---------------------------------------------------------------------------
# 4. Stage ordering: contract:outputs runs AFTER cm:<id>
# ---------------------------------------------------------------------------


async def test_contract_stage_runs_after_cm_stages(tmp_path, patch_checker, monkeypatch):
    order = []

    def _rec_validator(*args, **kwargs):
        order.append("cm:webcfg")
        return ComponentCheckResult(component_id="webcfg", tool="ansible",
                                    namespace="cm/webcfg", verdict="pass",
                                    mode="ansible-lint", exit_code=0, output_tail="",
                                    diagnostics=[], warning=None, duration_ms=1)

    monkeypatch.setattr(cv_mod, "validate_component", _rec_validator)
    p = patch_checker(contract_pass())

    class _RecordingChecker:
        def __call__(self, workspace, components, **kwargs):
            order.append(CONTRACT_OUTPUTS_STAGE)
            p.calls.append((str(workspace), components))
            return contract_pass()

    monkeypatch.setattr(oc_mod, "check_output_contract", _RecordingChecker())
    runner = ScriptedRunner()
    orch, _, _ = build_orch(runner)
    result = await run_graph(orch, {"metadata": {"skip_clarify": True,
                                                 "project_id": "proj-p31",
                                                 "refined_spec": json.loads(json.dumps(COMPOSITE_SPEC))}})
    assert result["status"] == SessionState.COMPLETED.value
    assert order == ["cm:webcfg", CONTRACT_OUTPUTS_STAGE]


# ---------------------------------------------------------------------------
# 5. Error verdict → human_review, zero repairs
# ---------------------------------------------------------------------------


async def test_error_verdict_escalates_no_repair(tmp_path, patch_checker):
    p = patch_checker(contract_error())
    runner = ScriptedRunner()
    executor = FakeExecutor(files=[{"name": "tofu/main.tf", "content": MAIN_TF}])
    orch, _, _ = build_orch(runner, executor)
    result = await run_graph(orch, {"metadata": {"skip_clarify": True,
                                                 "project_id": "proj-p31",
                                                 "refined_spec": json.loads(json.dumps(COMPOSITE_SPEC))}})
    assert result["status"] == SessionState.HUMAN_REVIEW.value
    assert "inconclusive" in (result.get("escalation_reason") or "")
    assert executor.repair_calls() == []
    # Escalation path does not persist validation_results (shared _escalate
    # behavior, identical for cm:<id> stages) — the escalation reason carries
    # the inconclusive disclosure instead.
    assert "inconclusive" in (result.get("escalation_reason") or "")


# ---------------------------------------------------------------------------
# 6. Identical-diagnostics escalation (bounded loop)
# ---------------------------------------------------------------------------


async def test_identical_diagnostics_escalate_to_human_review(tmp_path, patch_checker):
    """Checker always fails identically → no-progress escalation, no infinite loop."""
    p = patch_checker([contract_fail(), contract_fail(), contract_fail()])
    runner = ScriptedRunner()
    executor = FakeExecutor(files=[{"name": "tofu/outputs.tf",
                                    "content": "still nothing relevant\n"}])
    orch, _, _ = build_orch(runner, executor)
    result = await run_graph(orch, {"metadata": {"skip_clarify": True,
                                                 "project_id": "proj-p31",
                                                 "refined_spec": json.loads(json.dumps(COMPOSITE_SPEC))}})
    assert result["status"] == SessionState.HUMAN_REVIEW.value
    assert "identical diagnostics" in (result.get("escalation_reason") or "")
    # Bounded: exactly one repair attempt before the no-progress escalation.
    assert result.get("repair_count", 0) <= 1
