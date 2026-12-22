# SPDX-License-Identifier: MPL-2.0
"""Card 1 — gate-aware pause stamping (approve\u2192spec-loop fix).

Pins:
  * the applying node's plan-gate escalation carries pending_human_gate =
    "plan_approval" (the finalizer needs it to label the pause);
  * escalations WITHOUT an explicit gate keep their legacy shape (no new key)
    \u2014 clarify/human_review node behaviour is untouched;
  * the finalizer stamps generation_jobs.metadata with pending_human_gate
    (explicit label wins; escalation reason \u21d2 "other"; bare pause \u21d2
    "spec_approval") plus a best-effort pending_plan_sha256 for plan gates.

Offline by design: stage-node closure invoked directly (SC1 pattern from
tests/unit/test_cm_validate_stage.py); the finalizer runs against fake
db_provider / session_manager / persistence_adapter seams.
"""

import contextlib
from types import SimpleNamespace
from typing import Any, Dict
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from human_loop.approval_service import ApprovalService
from modules.workflow_engine.event_broadcast import EventBroadcastService
from modules.workflow_engine.orchestrator import WorkflowOrchestrator
from modules.workflow_engine.state_machine import SessionState
import services.plan_pipeline as plan_pipeline_mod

SESSION_ID = "sess-gate-pause"


class FakeRedis:
    def is_connected(self):
        return True

    def publish(self, channel, payload):
        return 1


def build_orch() -> WorkflowOrchestrator:
    svc = EventBroadcastService(redis_client=FakeRedis())
    return WorkflowOrchestrator(event_broadcast=svc, agent_executor=None, tofu_runner=None)


BASE_STATE: Dict[str, Any] = {
    "messages": [],
    "id": SESSION_ID,
    "metadata": {},
    "stage_attempts": {},
    "diagnostic_hashes": {},
    "stage_cursor": {},
}


class TestApplyingNodePlanGateLabel:
    async def test_plan_gate_block_stamps_plan_approval_gate(self, monkeypatch):
        """The applying node's plan-gate rejection labels the pause."""
        monkeypatch.setattr(plan_pipeline_mod, "get_cached_plan", lambda sid: None)

        async def _sha(sid):
            return "a1b2c3d4e5f6"

        monkeypatch.setattr(plan_pipeline_mod, "latest_plan_sha_from_db", _sha)

        async def _gate_fail(self, session_id, latest_plan_sha256):
            return (False, "Plan approval required before apply")

        monkeypatch.setattr(ApprovalService, "check_apply_gate", _gate_fail)

        orch = build_orch()
        node = orch._make_stage_node("applying", ("apply",), True)
        update = await node(dict(BASE_STATE))

        assert update["status"] == SessionState.HUMAN_REVIEW.value
        assert update["pending_human_gate"] == "plan_approval"
        assert "plan gate" in update["escalation_reason"].lower()

    async def test_gate_check_error_also_labels_plan_approval(self, monkeypatch):
        """FAIL-CLOSED gate-check exceptions still identify the plan gate."""
        monkeypatch.setattr(plan_pipeline_mod, "get_cached_plan", lambda sid: None)

        async def _boom(sid):
            raise RuntimeError("db down")

        monkeypatch.setattr(plan_pipeline_mod, "latest_plan_sha_from_db", _boom)

        orch = build_orch()
        node = orch._make_stage_node("applying", ("apply",), True)
        update = await node(dict(BASE_STATE))

        assert update["status"] == SessionState.HUMAN_REVIEW.value
        assert update["pending_human_gate"] == "plan_approval"

    async def test_unlabelled_escalation_keeps_legacy_shape(self, monkeypatch):
        """Escalations without an explicit gate carry NO gate label.

        The key is always WRITTEN (stale-checkpoint clearance): an empty
        string means "no explicit label" so the finalizer derives "other"
        from the escalation reason instead of reusing a stale label.
        """
        import services.sim_profiles as sim_mod

        async def _refuse(policy, profile):
            return "sim_target must be floci to apply"

        monkeypatch.setattr(sim_mod, "apply_guard", _refuse)
        monkeypatch.setattr(
            ApprovalService, "check_apply_gate",
            lambda self, sid, sha: _ok_gate(),
        )
        monkeypatch.setattr(plan_pipeline_mod, "get_cached_plan", lambda sid: {"sha256": "s"})

        async def _ok_gate():
            return (True, "")

        async def _enabled():
            return False

        monkeypatch.setattr(sim_mod, "sim_enabled", _enabled)

        orch = build_orch()
        node = orch._make_stage_node("applying", ("apply",), True)
        update = await node(dict(BASE_STATE))
        # sim guard refuses ⇒ HUMAN_REVIEW, label cleared to "".
        assert update["status"] == SessionState.HUMAN_REVIEW.value
        assert update["pending_human_gate"] == ""

    async def test_unlabelled_escalation_clears_stale_checkpoint_label(self, monkeypatch):
        """RESUME regression: a stale plan_approval in the incoming state must
        NOT survive an unlabelled escalation (live bug: after a post-approval
        sim-guard refusal the UI re-showed the plan-approval panel)."""
        import services.sim_profiles as sim_mod

        async def _refuse(policy, profile):
            return "sim_target must be floci to apply"

        monkeypatch.setattr(sim_mod, "apply_guard", _refuse)
        monkeypatch.setattr(
            ApprovalService, "check_apply_gate",
            lambda self, sid, sha: _ok_gate(),
        )
        monkeypatch.setattr(plan_pipeline_mod, "get_cached_plan", lambda sid: {"sha256": "s"})

        async def _ok_gate():
            return (True, "")

        async def _enabled():
            return False

        monkeypatch.setattr(sim_mod, "sim_enabled", _enabled)

        orch = build_orch()
        node = orch._make_stage_node("applying", ("apply",), True)
        stale_state = dict(BASE_STATE)
        stale_state["pending_human_gate"] = "plan_approval"  # checkpoint carry-over
        update = await node(stale_state)
        assert update["status"] == SessionState.HUMAN_REVIEW.value
        assert update["pending_human_gate"] == ""


@contextlib.contextmanager
def stubbed_finalize_deps():
    provider = MagicMock(name="db_provider")
    provider.update_generation_job = AsyncMock()
    provider.merge_generation_job_metadata = AsyncMock(return_value=True)

    session_manager = MagicMock(name="session_manager")
    session_manager.get_session = AsyncMock(return_value=None)
    session_manager.set_error = AsyncMock()

    persistence = MagicMock(name="persistence_adapter")
    persistence.update_session_status = MagicMock()

    with contextlib.ExitStack() as stack:
        stack.enter_context(patch("db.db_provider.db_provider", provider))
        stack.enter_context(
            patch("modules.workflow_engine.session_manager.session_manager", session_manager)
        )
        stack.enter_context(
            patch("db.adapters.persistence_adapter.persistence_adapter", persistence)
        )
        yield SimpleNamespace(
            provider=provider,
            session_manager=session_manager,
            persistence=persistence,
        )


def _merged_meta(deps) -> Dict[str, Any]:
    assert deps.provider.merge_generation_job_metadata.await_count >= 1
    return deps.provider.merge_generation_job_metadata.await_args.args[1]


class TestFinalizerGateStamping:
    async def test_plan_gate_pause_stamps_gate_and_sha(self, monkeypatch):
        async def _sha(sid):
            assert sid == SESSION_ID
            return "deadbeef1234"

        monkeypatch.setattr(plan_pipeline_mod, "latest_plan_sha_from_db", _sha)

        orch = build_orch()
        final_state: Dict[str, Any] = {
            "status": SessionState.HUMAN_REVIEW.value,
            "pending_human_gate": "plan_approval",
            "escalation_reason": "apply blocked by plan gate: Plan approval required",
            "metadata": {},
            "generated_code": "",
        }
        with stubbed_finalize_deps() as deps:
            await orch._finalize(SESSION_ID, final_state)

        meta = _merged_meta(deps)
        assert meta["pending_human_gate"] == "plan_approval"
        assert meta["pending_plan_sha256"] == "deadbeef1234"
        assert "plan gate" in meta["escalation_reason"]

    async def test_bare_pause_defaults_to_spec_approval(self):
        """Question-less HUMAN_REVIEW finalize with no reason = spec gate."""
        orch = build_orch()
        final_state: Dict[str, Any] = {
            "status": SessionState.HUMAN_REVIEW.value,
            "metadata": {},
            "generated_code": "",
        }
        with stubbed_finalize_deps() as deps:
            await orch._finalize(SESSION_ID, final_state)
        assert _merged_meta(deps)["pending_human_gate"] == "spec_approval"

    async def test_escalation_without_label_is_other(self):
        orch = build_orch()
        final_state: Dict[str, Any] = {
            "status": SessionState.HUMAN_REVIEW.value,
            "escalation_reason": "sim guard failed: boom",
            "metadata": {},
            "generated_code": "",
        }
        with stubbed_finalize_deps() as deps:
            await orch._finalize(SESSION_ID, final_state)
        assert _merged_meta(deps)["pending_human_gate"] == "other"

    async def test_cleared_empty_label_with_reason_is_other(self):
        """_escalate now ALWAYS writes the key; "" + reason must derive
        "other" (stale-label clearance path), never re-stamp plan_approval."""
        orch = build_orch()
        final_state: Dict[str, Any] = {
            "status": SessionState.HUMAN_REVIEW.value,
            "pending_human_gate": "",
            "escalation_reason": "simulated apply blocked: apply refused: sim_target='none'",
            "metadata": {},
            "generated_code": "",
        }
        with stubbed_finalize_deps() as deps:
            await orch._finalize(SESSION_ID, final_state)
        meta = _merged_meta(deps)
        assert meta["pending_human_gate"] == "other"
        assert "simulated apply blocked" in meta["escalation_reason"]

    async def test_sha_lookup_failure_is_non_fatal(self, monkeypatch):
        async def _boom(sid):
            raise RuntimeError("repo down")

        monkeypatch.setattr(plan_pipeline_mod, "latest_plan_sha_from_db", _boom)

        orch = build_orch()
        final_state: Dict[str, Any] = {
            "status": SessionState.HUMAN_REVIEW.value,
            "pending_human_gate": "plan_approval",
            "metadata": {},
            "generated_code": "",
        }
        with stubbed_finalize_deps() as deps:
            await orch._finalize(SESSION_ID, final_state)
        meta = _merged_meta(deps)
        assert meta["pending_human_gate"] == "plan_approval"
        assert "pending_plan_sha256" not in meta

    async def test_completed_run_gets_no_gate_stamp(self):
        orch = build_orch()
        final_state: Dict[str, Any] = {
            "status": SessionState.COMPLETED.value,
            "metadata": {},
            "generated_code": "",
        }
        with stubbed_finalize_deps() as deps:
            await orch._finalize(SESSION_ID, final_state)
        calls = deps.provider.merge_generation_job_metadata.await_args_list
        for call in calls:
            assert "pending_human_gate" not in call.args[1]
