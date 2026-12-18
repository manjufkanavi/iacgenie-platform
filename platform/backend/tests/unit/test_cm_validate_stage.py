# SPDX-License-Identifier: MPL-2.0
"""Card P1.2 orchestrator tests: cm:<id> pseudo-stages + repair routing.

Offline by design (same fake pattern as tests/test_orchestrator_verify_loop):
TofuRunner is scripted, the LLM executor is a FakeExecutor, and the new
component validator is patched at its module seam so no tool ever launches.
Includes the LEGACY ZERO-DIFF characterization proofs.
"""

import json

import pytest

from services.tofu_runner import StageResult
from modules.workflow_engine.orchestrator import VERIFY_SEQUENCE, WorkflowOrchestrator
from modules.workflow_engine.event_broadcast import EventBroadcastService
from modules.workflow_engine.state_machine import SessionState
import services.component_validator as cv_mod
from services.component_validator import ComponentCheckResult
from services.coder_prompt_packs import ANSIBLE_SYSTEM_PROMPT, component_namespace
from services.spec_components import CM_TOOLS, normalize_spec

SESSION_ID = "sess-p12"

COMPOSITE_SPEC = {
    "provider": "aws",
    "resources": [{"type": "aws_instance", "name": "web"}],
    "components": [
        {"id": "infra", "tool": "opentofu",
         "resources": [{"type": "aws_instance", "name": "web"}]},
        {"id": "webcfg", "tool": "ansible", "intent": "install & enable nginx"},
    ],
}

FLAT_SPEC = {"provider": "aws", "resources": [{"type": "aws_vpc", "name": "main"}]}

BROKEN_PLAYBOOK = "---\n- hosts: all\n  tasks:\n    - name: broken(\n      bad: [\n"
FIXED_PLAYBOOK = "---\n- hosts: all\n  tasks:\n    - name: ok\n      ansible.builtin.debug:\n        msg: hi\n"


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
    """P2.1: composite sessions now detour through the configuring/verifying
    graph legs after APPLY. These P1.2 tests target the VALIDATING repair
    routing, so the shared CM helper is doubled here (the leg machinery itself
    has its own suite: tests/unit/test_orchestrator_cm_legs.py)."""
    from agents import cm_stage_agent
    from services import cm_stages

    async def _ok_run(adapter, project_id, session_id, cm_tool, work_dir, kind, **kwargs):
        return (
            {"id": "binding-p12", "cm_type": cm_tool},
            {"id": "run-p12", "status": "succeeded", "exit_code": 0, "error": None},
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
    "prompt": "create an s3 bucket and configure nginx",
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


def cm_pass(comp_id="webcfg", tool="ansible", ns="cm/webcfg"):
    return ComponentCheckResult(component_id=comp_id, tool=tool, namespace=ns,
                                verdict="pass", mode="ansible-lint", exit_code=0,
                                output_tail="Playbook OK", diagnostics=[], warning=None,
                                duration_ms=11)


def cm_fail(comp_id="webcfg", tool="ansible", ns="cm/webcfg"):
    return ComponentCheckResult(
        component_id=comp_id, tool=tool, namespace=ns, verdict="fail",
        mode="ansible-lint", exit_code=2,
        output_tail=f"{ns}/site.yml:3: syntax error while parsing",
        diagnostics=[{"severity": "error",
                      "message": f"[{tool}:{comp_id}] {ns}/site.yml:3: syntax error while parsing",
                      "file": f"{ns}/site.yml", "line": 3, "column": None, "snippet": None}],
        warning=None, duration_ms=13,
    )


def cm_skip(comp_id="webcfg", tool="ansible", ns="cm/webcfg",
            warning="runner image not found locally; binary not on PATH either"):
    return ComponentCheckResult(component_id=comp_id, tool=tool, namespace=ns,
                                verdict="skip", mode="none", exit_code=None,
                                output_tail="", diagnostics=[], warning=warning,
                                duration_ms=1)


def cm_error(comp_id="webcfg", tool="ansible", ns="cm/webcfg"):
    return ComponentCheckResult(component_id=comp_id, tool=tool, namespace=ns,
                                verdict="error", mode="error", exit_code=None,
                                output_tail="", diagnostics=[],
                                warning="validation inconclusive: spawn failed",
                                duration_ms=2)


@pytest.fixture
def patch_validator(monkeypatch):
    """Patch the module-seam the orchestrator imports at call time."""
    class Patched:
        def __init__(self, results):
            # results: list of ComponentCheckResult (consumed FIFO) or single value
            self.results = list(results) if isinstance(results, list) else None
            self.single = None if isinstance(results, list) else results
            self.calls = []  # (workspace, component, namespace)

        def __call__(self, workspace, component, namespace, **kwargs):
            self.calls.append((str(workspace), component, namespace))
            if self.results is not None:
                return self.results.pop(0) if len(self.results) > 1 else self.results[0]
            return self.single

    def _patch(results):
        p = Patched(results)
        monkeypatch.setattr(cv_mod, "validate_component", p)
        return p

    return _patch


def write_playbook(tmp_path, content=BROKEN_PLAYBOOK):
    d = tmp_path / SESSION_ID / "cm" / "webcfg"
    d.mkdir(parents=True, exist_ok=True)
    (d / "site.yml").write_text(content)
    return d


# ---------------------------------------------------------------------------
# 1. Legacy characterization (zero-diff)
# ---------------------------------------------------------------------------


async def test_flat_spec_validating_sequence_is_byte_identical(tmp_path, patch_validator):
    """Flat spec → validating runs EXACTLY fmt/init/validate, zero cm stages."""
    p = patch_validator(cm_pass())  # must NEVER be called for flat specs
    runner = ScriptedRunner()
    orch, _, _ = build_orch(runner)
    result = await run_graph(orch, {"metadata": {"skip_clarify": True, "refined_spec": FLAT_SPEC}})
    assert runner.commands() == ["fmt", "init", "validate", "plan", "apply", "validate"]
    assert not any(str(k).startswith("cm:") for k in (result.get("validation_results") or {}))
    assert p.calls == []
    assert result["status"] == SessionState.COMPLETED.value


async def test_single_opentofu_component_spec_gains_no_cm_stages(tmp_path, patch_validator):
    p = patch_validator(cm_pass())
    runner = ScriptedRunner()
    orch, _, _ = build_orch(runner)
    spec = {"provider": "aws", "resources": [{"type": "aws_vpc", "name": "main"}],
            "components": [{"id": "infra", "tool": "opentofu",
                            "resources": [{"type": "aws_vpc", "name": "main"}]}]}
    result = await run_graph(orch, {"metadata": {"skip_clarify": True,
                                                 "project_id": "proj-p12",
                                                 "refined_spec": spec}})
    assert runner.commands() == ["fmt", "init", "validate", "plan", "apply", "validate"]
    assert not any(str(k).startswith("cm:") for k in (result.get("validation_results") or {}))
    assert p.calls == []


def test_legacy_repair_prompt_golden_unchanged(tmp_path):
    """_build_repair_prompt WITHOUT req['component'] == today's golden template."""
    from modules.workflow_engine.orchestrator import _build_repair_prompt

    spec = {"provider": "aws", "resources": [{"type": "aws_vpc", "name": "main"}]}
    state = {"metadata": {"refined_spec": spec}}
    req = {"stage": "validate", "stderr_tail": "boom", "diagnostics": []}
    prompt = _build_repair_prompt(state, req, str(tmp_path))
    expected = (
        "You are repairing OpenTofu code that failed the 'validate' stage.\n"
        "\n"
        "## Original specification\n"
        f"{json.dumps(spec, indent=2)}\n"
        "\n"
        "## Stage diagnostics (JSON)\n"
        f"{json.dumps([{'severity': 'error', 'message': 'boom'}], indent=2)}\n"
        "\n"
        "## stderr tail\n"
        "boom\n"
        "\n"
        "## Current contents of implicated files\n"
        "(no file references in diagnostics — use the stderr tail above)\n"
        "\n"
        "## Instructions\n"
        "- Change ONLY what the diagnostics implicate. Do not restructure, rename, or regenerate unrelated resources.\n"
        "- Respond with the corrected files using this STRICT contract — one block per CHANGED file, full content:\n"
        "\n"
        "FILE: <relative/path.tf>\n"
        "<full corrected file content>\n"
        "END_FILE\n"
        "\n"
        "- Include every file you changed, in full. Put NOTHING outside the FILE:/END_FILE blocks."
    )
    assert prompt == expected


# ---------------------------------------------------------------------------
# 2. Headline repair-routing walk
# ---------------------------------------------------------------------------


async def test_composite_cm_failure_routes_tool_correct_repair(tmp_path, patch_validator):
    """Headline test: cm:webcfg fails → repair carries ansible pack + namespaced files."""
    write_playbook(tmp_path)
    p = patch_validator([cm_fail(), cm_pass()])
    runner = ScriptedRunner()
    executor = FakeExecutor(files=[
        {"name": "cm/webcfg/site.yml", "content": FIXED_PLAYBOOK, "language": "yaml"},
    ])
    orch, _, _ = build_orch(runner, executor)
    spec = json.loads(json.dumps(COMPOSITE_SPEC))
    result = await run_graph(orch, {"metadata": {"skip_clarify": True,
                                                 "project_id": "proj-p12",
                                                 "refined_spec": spec}})

    assert result["status"] == SessionState.COMPLETED.value
    assert result["repair_count"] == 1

    # Tofu lane untouched; validating resumed at cm:webcfg after repair.
    assert runner.commands() == ["fmt", "init", "validate", "plan", "apply", "validate"]

    # Validator ran exactly twice (fail then pass), scoped to the component.
    assert len(p.calls) == 2
    ws_root, comp, ns = p.calls[0]
    assert ns == "cm/webcfg"
    assert comp["id"] == "webcfg" and comp["tool"] == "ansible"
    assert ws_root.endswith(SESSION_ID)

    # Enriched validation record persisted for the passing leg.
    vr = result["validation_results"]["cm:webcfg"]
    assert vr["verdict"] == "pass" and vr["ok"] is True
    assert vr["component_id"] == "webcfg" and vr["namespace"] == "cm/webcfg"

    # Repaired file landed under the namespace; generated_code merged by name.
    fixed = tmp_path / SESSION_ID / "cm" / "webcfg" / "site.yml"
    assert fixed.read_text() == FIXED_PLAYBOOK
    files = json.loads(result["generated_code"])
    assert any(f["name"] == "cm/webcfg/site.yml" and f["content"] == FIXED_PLAYBOOK
               for f in files)

    # The repair prompt carries the ANSIBLE pack rules, the component JSON,
    # the namespaced FILE instruction, and ONLY webcfg's implicated file.
    repair_calls = executor.repair_calls()
    assert len(repair_calls) == 1
    ctx = repair_calls[0]["context"]
    prompt = ctx["prompt"]
    assert ANSIBLE_SYSTEM_PROMPT in prompt
    assert "repairing ansible configuration-management code for component 'webcfg'" in prompt
    assert '"id": "webcfg"' in prompt
    assert "FILE: <cm/webcfg/relative/path>" in prompt
    assert BROKEN_PLAYBOOK in prompt          # implicated content injected
    assert "aws_vpc" not in prompt            # no tofu spec bleed
    # Additive system-prompt override reaches the executor context.
    assert ctx["system_prompt"] == ANSIBLE_SYSTEM_PROMPT


async def test_stage_node_sets_repair_request_component(tmp_path, patch_validator):
    """Unit-level: the validating node stamps repair_request.component."""
    patch_validator([cm_fail()])
    runner = ScriptedRunner()
    orch, _, _ = build_orch(runner)
    node = orch._make_stage_node("validating", VERIFY_SEQUENCE, True)
    state = {
        "id": SESSION_ID,
        "metadata": {"refined_spec": json.loads(json.dumps(COMPOSITE_SPEC))},
        "stage_attempts": {}, "diagnostic_hashes": {}, "stage_cursor": {},
        "validation_results": {}, "repair_count": 0,
    }
    update = await node(state)
    assert update["route_hint"] == "repair"
    assert update["stage_cursor"] == {"node": "validating", "stage": "cm:webcfg"}
    assert update["repair_request"]["component"] == {
        "id": "webcfg", "tool": "ansible", "namespace": "cm/webcfg",
    }
    assert update["repair_request"]["stage"] == "cm:webcfg"
    vr = update["validation_results"]["cm:webcfg"]
    assert vr["verdict"] == "fail" and vr["mode"] == "ansible-lint"
    assert vr["diagnostics"][0]["file"] == "cm/webcfg/site.yml"


# ---------------------------------------------------------------------------
# 3. Skip / error verdict flows
# ---------------------------------------------------------------------------


async def test_skip_verdict_flows_through_and_advances(tmp_path, patch_validator):
    patch_validator([cm_skip()])
    runner = ScriptedRunner()
    orch, _, _ = build_orch(runner)
    result = await run_graph(orch, {"metadata": {"skip_clarify": True,
                                                 "project_id": "proj-p12",
                                                 "refined_spec": json.loads(json.dumps(COMPOSITE_SPEC))}})
    assert result["status"] == SessionState.COMPLETED.value
    vr = result["validation_results"]["cm:webcfg"]
    assert vr["verdict"] == "skip" and vr["ok"] is True
    assert vr["warning"] and "not found" in vr["warning"]
    assert vr["mode"] == "none"
    # Never hard-failed, never repaired.
    assert result.get("repair_count", 0) == 0


async def test_error_verdict_escalates_to_human_review(tmp_path, patch_validator):
    patch_validator([cm_error()])
    runner = ScriptedRunner()
    orch, _, _ = build_orch(runner)
    result = await run_graph(orch, {"metadata": {"skip_clarify": True,
                                                 "refined_spec": json.loads(json.dumps(COMPOSITE_SPEC))}})
    assert result["status"] == SessionState.HUMAN_REVIEW.value
    reason = result.get("escalation_reason") or ""
    assert "inconclusive" in reason and "webcfg" in reason


# ---------------------------------------------------------------------------
# 4. Namespace parity (coder run vs validator recomputation)
# ---------------------------------------------------------------------------


def test_component_namespace_mapping_parity():
    """The validator's recomputed mapping equals the coder run's mapping."""
    comps = normalize_spec(COMPOSITE_SPEC)["components"]

    # Validator/orchestrator side (extension algorithm): fresh seen, ALL
    # components iterated in normalized order, CM ones keyed by "cm:<id>".
    seen_v = {}
    validator_map = {}
    for c in comps:
        ns = component_namespace(c, seen_v)
        if c.get("tool") in CM_TOOLS:
            validator_map[f"cm:{c['id']}"] = ns

    # Coder dispatch side (celery_worker composite loop): fresh seen, same order.
    seen_c = {}
    coder_map = {}
    for c in comps:
        coder_map[c["id"]] = component_namespace(c, seen_c)

    assert validator_map == {f"cm:{cid}": coder_map[cid] for cid in coder_map
                             if cid != "infra"}
    assert validator_map == {"cm:webcfg": "cm/webcfg"}


def test_namespace_parity_duplicate_ids_suffixed():
    """Duplicate-id suffixed cases map identically across both algorithms."""
    comps = [
        {"id": "webcfg", "tool": "ansible"},
        {"id": "webcfg", "tool": "ansible"},
        {"id": "dbcfg", "tool": "puppet"},
    ]
    seen_v, seen_c = {}, {}
    validator_map, coder_map = {}, {}
    for c in comps:
        ns_v = component_namespace(c, seen_v)
        ns_c = component_namespace(dict(c), seen_c)
        assert ns_v == ns_c
        validator_map.setdefault(f"cm:{c['id']}_{len(validator_map)}", ns_v)
        coder_map[len(coder_map)] = ns_c
    assert sorted(validator_map.values()) == sorted(coder_map.values())
    assert set(validator_map.values()) == {"cm/webcfg", "cm/webcfg_2", "cm/dbcfg"}
