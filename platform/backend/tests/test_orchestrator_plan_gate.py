"""VFY-2.2 orchestrator tests: the applying-node human gate + best-effort planning.

Same offline discipline as tests/test_orchestrator_verify_loop.py: no Redis, no OpenTofu,
no database. Nodes are exercised directly (``_make_stage_node``) so the assertions stay
about the gate rather than about graph wiring.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # platform/backend

from human_loop.approval_service import ApprovalService  # noqa: E402
from modules.workflow_engine.orchestrator import WorkflowOrchestrator  # noqa: E402
from modules.workflow_engine.state_machine import SessionState  # noqa: E402
from services import plan_pipeline as pp  # noqa: E402
from services.tofu_runner import StageResult  # noqa: E402


class FakeRecorder:
    """Event-broadcast double recording only what the gate cares about."""

    def __init__(self):
        self.started = []
        self.finished = []
        self.plans = []

    def broadcast_stage_started(self, session_id, stage, attempt=1):
        self.started.append((session_id, stage, attempt))
        return 1

    def broadcast_stage_finished(self, session_id, stage, ok, duration_ms, exit_code=None):
        self.finished.append((session_id, stage, ok))
        return 1

    def broadcast_diagnostics(self, session_id, stage, found, items=None):
        return 1

    def broadcast_plan_ready(self, session_id, resource_summary, **extra):
        self.plans.append((session_id, resource_summary, extra))
        return 1

    def broadcast_phase_transition(self, session_id, frm, to):
        return 1

    def broadcast_session_failed(self, session_id, error):
        return 1


class FakeOkRunner:
    """Always-succeeding runner recording every stage it was asked to run."""

    def __init__(self, workspace_root="/tmp/vfy22-workspace", plan_supported=False):
        self.workspace_root = workspace_root
        self.calls = []
        self._plan_supported = plan_supported

    async def run(self, session_id, command, attempt=1, timeout=None, extra_env=None):
        self.calls.append((session_id, command, attempt))
        return StageResult(
            stage=command, attempt=attempt, exit_code=0, ok=True,
            stdout_tail="", stderr_tail="", duration_ms=3,
            diagnostics=[], artifacts={}, log_ref=None,
        )

    async def show_plan_json(self, session_id):
        if not self._plan_supported:
            return None
        return {"format_version": "1.2", "resource_changes": []}


@pytest.fixture(autouse=True)
def clean_cache():
    pp.clear_plan_cache()
    yield
    pp.clear_plan_cache()


def build_orch(runner):
    recorder = FakeRecorder()
    orch = WorkflowOrchestrator(
        postgres_url=None,
        event_broadcast=recorder,
        agent_executor=None,
        tofu_runner=runner,
    )
    return orch, recorder


def patch_gate(monkeypatch, verdict):
    """Force ``check_apply_gate`` to a fixed (ok, reason) verdict."""

    async def _gate(self, session_id, latest_plan_sha256):
        return verdict

    monkeypatch.setattr(ApprovalService, "check_apply_gate", _gate)


DENY = (False, "Plan approval required before apply. Review the plan and approve it.")


async def test_applying_node_blocked_without_approval(monkeypatch):
    patch_gate(monkeypatch, DENY)
    runner = FakeOkRunner()
    orch, _ = build_orch(runner)

    node = orch._make_stage_node("applying", ("apply",), True)
    result = await node({"id": "sess-gate"})

    assert result["route_hint"] == "human_review"
    assert result["status"] == SessionState.HUMAN_REVIEW.value
    assert "plan gate" in result["escalation_reason"]
    assert runner.calls == []


async def test_applying_node_passes_with_approval(monkeypatch):
    patch_gate(monkeypatch, (True, ""))
    runner = FakeOkRunner()
    orch, _ = build_orch(runner)

    node = orch._make_stage_node("applying", ("apply",), True)
    result = await node({"id": "sess-ok"})

    assert result["route_hint"] == "advance"
    assert runner.calls == [("sess-ok", "apply", 1)]


async def test_planning_node_survives_missing_show_support():
    """A runner without ``show_plan_json`` must not disturb the planning node."""
    runner = FakeOkRunner(plan_supported=False)
    orch, recorder = build_orch(runner)

    node = orch._make_stage_node("planning", ("plan",), True)
    result = await node({"id": "sess-p"})

    assert result["route_hint"] == "advance"
    assert result["status"] == SessionState.PLANNING.value
    assert runner.calls == [("sess-p", "plan", 1)]
    assert recorder.plans == []
