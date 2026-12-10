# SPDX-License-Identifier: MPL-2.0
"""VFY-1.1 regression tests: LangGraph verify/repair loop wiring and behaviour.

Offline by design: every external collaborator (Redis, OpenTofu, LLM coder)
is replaced by an in-process fake, and the workspace root is redirected into
pytest's tmp_path so repair writes never touch a real sandbox.
"""

import inspect
import json

import pytest

from services.tofu_runner import StageResult
from modules.workflow_engine import orchestrator as orch_mod
from modules.workflow_engine.orchestrator import WorkflowOrchestrator
from modules.workflow_engine.event_broadcast import EventBroadcastService, EventType
from modules.workflow_engine.state_machine import SessionState
from models.error_classes import ErrorClass


class FakeRedis:
    def __init__(self):
        self.published = []  # list[(channel, payload_dict)]

    def is_connected(self):
        return True

    def publish(self, channel, payload):
        self.published.append((channel, payload))
        return 1


def make_service():
    fr = FakeRedis()
    return EventBroadcastService(redis_client=fr), fr


@pytest.fixture(autouse=True)
def isolate_workspace(monkeypatch, tmp_path):
    """Never write into a real sandbox: redirect WORKSPACE_ROOT into tmp_path."""
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))


@pytest.fixture(autouse=True)
def _allow_apply_gate(monkeypatch):
    """VFY-2.2: these loops predate the plan gate, so let apply through.

    The gate itself is covered by tests/test_orchestrator_plan_gate.py; here it would
    only divert every happy-path walk into human_review.
    """
    from human_loop.approval_service import ApprovalService

    async def _always_ok(self, session_id, latest_plan_sha256):
        return (True, "")

    monkeypatch.setattr(ApprovalService, "check_apply_gate", _always_ok)


@pytest.fixture(autouse=True)
def _allow_sim_guard(monkeypatch):
    """VFY-3.2: these loops predate the sim guard, so let simulated apply through.

    The guard matrix has its own suites (tests/test_sim_profiles.py,
    tests/test_tofu_router_sim.py); here it would only divert every happy-path
    walk into human_review. ``floci-native`` keeps the transform machinery out
    of the walk so the assertions stay about the verify/repair loop.
    """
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


def fail_result(stage, message, attempt=1, file="main.tf", line=2):
    return StageResult(stage=stage, attempt=attempt, exit_code=1, ok=False,
                       stdout_tail="", stderr_tail=message, duration_ms=9,
                       diagnostics=[{"severity": "error", "message": message,
                                     "file": file, "line": line, "column": 1,
                                     "snippet": f"# {message}"}],
                       artifacts={}, log_ref=None)


class ScriptedRunner:
    """Queued failures per stage (consumed FIFO); default = ok result."""

    def __init__(self, failures=None):
        self.failures = {k: list(v) for k, v in (failures or {}).items()}
        self.calls = []  # (session_id, command, attempt)

    async def run(self, session_id, command, attempt=1, timeout=None, extra_env=None):
        self.calls.append((session_id, command, attempt))
        q = self.failures.get(command)
        if q:
            return q.pop(0)
        return ok_result(command, attempt)

    def commands(self):
        return [cmd for _, cmd, _ in self.calls]

    def count_of(self, command):
        return self.commands().count(command)


class FakeExecutor:
    def __init__(self, files=None):
        self.files = files if files is not None else [
            {"name": "main.tf", "content": 'variable "foo" {\n  type = string\n}\n', "language": "hcl"}
        ]
        self.calls = []

    async def run_agent_task(self, agent_type, session_id, build_id, iteration=1, context=None):
        self.calls.append({"session_id": session_id, "iteration": iteration, "context": context})
        return {"success": True, "status": "completed", "result": {"files": self.files}}

    def repair_calls(self):
        return [c for c in self.calls if (c.get("context") or {}).get("repair")]


BASE_STATE = {
    "messages": [],
    "id": "sess-vfy11",
    "prompt": "create an s3 bucket",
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


def payloads_on(fr, channel):
    """Return [(type, data)] published on a channel, JSON round-tripped."""
    out = []
    for ch, payload in fr.published:
        if ch == channel:
            rt = json.loads(json.dumps(payload))
            out.append((rt["type"], rt["data"]))
    return out


def test_graph_wires_coding_to_validating_and_back_half_reachable():
    """The pipeline is walkable end-to-end and the repair half is reachable."""
    runner = ScriptedRunner()
    o, _, _ = build_orch(runner)
    app = o._build_graph().compile()
    dg = app.get_graph()
    edges = {(e.source, e.target) for e in dg.edges}

    # Happy path through the formerly-unreachable nodes.
    for pair in [("coding", "validating"), ("validating", "planning"),
                 ("planning", "applying"), ("applying", "testing"),
                 ("testing", "end")]:
        assert pair in edges, pair

    # Repair half.
    for pair in [("validating", "repair"), ("repair", "validating"),
                 ("repair", "planning"), ("repair", "applying")]:
        assert pair in edges, pair

    # Every stage node now HAS an incoming edge (they were orphans before).
    targets = {t for _, t in edges}
    for node in ("validating", "planning", "applying", "testing"):
        assert node in targets, node

    # Parity with the declarative happy-path helper.
    assert o._default_route("coding") == "validating"
    assert o._default_route("testing") == "end"
    assert o._default_route("ci_monitor") == "end"

    # The debug print must be gone for good.
    source = inspect.getsource(orch_mod)
    assert "DEBUG EDGES" not in source


async def test_planted_failure_repairs_then_completes(monkeypatch, tmp_path):
    """Acceptance walk: planted validate failure -> LLM repair -> COMPLETED."""
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    message = 'Reference to undeclared input variable "foo"'
    runner = ScriptedRunner({"validate": [fail_result("validate", message)]})
    executor = FakeExecutor()
    orch, svc, fr = build_orch(runner, executor)

    result = await run_graph(orch)

    assert result["status"] == SessionState.COMPLETED.value
    assert result["repair_count"] == 1
    # Second validating visit RESUMES at validate (cursor); testing re-validates.
    assert runner.commands() == ["fmt", "init", "validate", "validate", "plan", "apply", "validate"]

    # Repaired file landed in the session workspace.
    repaired = tmp_path / "sess-vfy11" / "main.tf"
    assert repaired.exists()
    assert 'variable "foo"' in repaired.read_text()

    # generated_code reflects the repaired file.
    files = json.loads(result["generated_code"])
    assert any(f["name"] == "main.tf" and 'variable "foo"' in f["content"] for f in files)

    # Exactly one LLM repair call, carrying the diagnosis.
    repair_calls = executor.repair_calls()
    assert len(repair_calls) == 1
    ctx = repair_calls[0]["context"]
    assert ctx["repair"] is True
    assert "validate" in ctx["prompt"]
    assert message in ctx["prompt"]

    # Redis event stream.
    sid = "sess-vfy11"
    assert {ch for ch, _ in fr.published} == {f"workflow:{sid}", "workflow:global"}
    seen_types = {t for t, _ in payloads_on(fr, f"workflow:{sid}")}
    assert {EventType.STAGE_STARTED.value, EventType.STAGE_FINISHED.value,
            EventType.DIAGNOSTICS_FOUND.value, EventType.REPAIR_ATTEMPT.value} <= seen_types

    finished = [d for t, d in payloads_on(fr, f"workflow:{sid}")
                if t == EventType.STAGE_FINISHED.value and d["stage"] == "validate"]
    assert any(not d["ok"] for d in finished)
    assert any(d["ok"] for d in finished)

    repairs = [d for t, d in payloads_on(fr, f"workflow:{sid}")
               if t == EventType.REPAIR_ATTEMPT.value]
    assert repairs == [{"n": 1, "stage": "validate"}]

    diags = [d for t, d in payloads_on(fr, f"workflow:{sid}")
             if t == EventType.DIAGNOSTICS_FOUND.value]
    assert diags and all(d["found"] == 1 for d in diags)


async def test_three_strike_escalates_to_human_review():
    """Per-stage budget: three repairs, fourth failure escalates."""
    runner = ScriptedRunner({"validate": [fail_result("validate", f"undeclared var {i}")
                                          for i in (1, 2, 3, 4)]})
    executor = FakeExecutor()
    orch, _, _ = build_orch(runner, executor)

    result = await run_graph(orch)

    assert result["status"] == SessionState.HUMAN_REVIEW.value
    assert result["repair_count"] == 3
    assert runner.count_of("validate") == 4
    reason = result.get("escalation_reason") or ""
    assert "failed 4 times" in reason or "budget" in reason


async def test_identical_diagnostics_trip_immediate_escalation():
    """No-progress detection: repeating the same diagnostics stops the loop fast."""
    runner = ScriptedRunner({"validate": [fail_result("validate", "same error here")] * 2})
    executor = FakeExecutor()
    orch, _, _ = build_orch(runner, executor)

    result = await run_graph(orch)

    assert result["status"] == SessionState.HUMAN_REVIEW.value
    assert result["repair_count"] == 1
    assert runner.count_of("validate") == 2
    assert "identical diagnostics" in (result.get("escalation_reason") or "")


async def test_session_repair_cap_monkeypatched(monkeypatch):
    """Global repair budget is honoured and reported with a reason."""
    monkeypatch.setattr(orch_mod, "MAX_SESSION_REPAIRS", 1)
    runner = ScriptedRunner({"validate": [fail_result("validate", "bad resource type alpha"),
                                          fail_result("validate", "bad attribute beta")]})
    executor = FakeExecutor()
    orch, _, _ = build_orch(runner, executor)

    result = await run_graph(orch)

    assert result["status"] == SessionState.HUMAN_REVIEW.value
    assert result["repair_count"] == 1
    assert "budget exhausted" in (result.get("escalation_reason") or "")


async def test_retryable_classification_reruns_without_llm():
    """Transient infra failures re-run the stage; the LLM is never consulted."""
    flaky = StageResult(stage="validate", attempt=1, exit_code=1, ok=False,
                        stdout_tail="", stderr_tail="Error connecting to API: connection reset by peer",
                        duration_ms=5, diagnostics=[], artifacts={}, log_ref=None)
    runner = ScriptedRunner({"validate": [flaky]})
    executor = FakeExecutor()
    orch, _, _ = build_orch(runner, executor)

    result = await run_graph(orch)

    assert executor.repair_calls() == []
    assert result.get("repair_count", 0) == 0
    assert result["status"] == SessionState.COMPLETED.value
    # validating ran 'validate' exactly twice (failure, then the infra rerun);
    # testing performs one further post-apply re-validation.
    commands = runner.commands()
    assert commands[: commands.index("plan")] == ["fmt", "init", "validate", "validate"]
    assert commands == ["fmt", "init", "validate", "validate", "plan", "apply", "validate"]


def test_route_after_coding_respects_retry_bounds():
    """Coding routes onward, or to fail on retry exhaustion / FAILED status."""
    assert orch_mod._route_after_coding({"retry_count": 5, "max_iterations": 5}) == "fail"
    assert orch_mod._route_after_coding({"retry_count": 0, "max_iterations": 5}) == "validating"
    assert orch_mod._route_after_coding({"status": "FAILED"}) == "fail"


def test_classifier_buckets():
    """Failure classification mirrors the CommandAgent buckets."""
    assert orch_mod._classify_stage_failure("Operation timed out", []) == ErrorClass.RETRYABLE
    assert orch_mod._classify_stage_failure("", []) == ErrorClass.FATAL
    assert orch_mod._classify_stage_failure("InvalidAccessKeyId: accesskey denied", []) == ErrorClass.HUMAN_REQUIRED
    assert orch_mod._classify_stage_failure('Reference to undeclared input variable "x"', []) == ErrorClass.CLARIFICATION


def test_broadcast_stage_event_shapes():
    """New stage events publish the documented payload contracts."""
    sid = "sess-events"
    svc, fr = make_service()

    svc.broadcast_stage_started(sid, "validate", 2)
    svc.broadcast_stage_finished(sid, "validate", False, 12, 1)
    svc.broadcast_diagnostics(sid, "validate", 1, [{"message": "boom"}])
    svc.broadcast_repair_attempt(sid, 3, "plan")

    assert {ch for ch, _ in fr.published} == {f"workflow:{sid}", "workflow:global"}
    got = payloads_on(fr, f"workflow:{sid}")
    assert [t for t, _ in got] == [
        "stage_started", "stage_finished", "diagnostics", "repair_attempt",
    ]
    assert got[0][1] == {"stage": "validate", "attempt": 2}
    assert got[1][1] == {"stage": "validate", "ok": False, "duration_ms": 12, "exit_code": 1}
    assert got[2][1] == {"stage": "validate", "found": 1, "items": [{"message": "boom"}]}
    assert got[3][1] == {"n": 3, "stage": "plan"}
    assert all(isinstance(t, str) for t, _ in got)
