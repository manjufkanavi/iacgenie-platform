# SPDX-License-Identifier: MPL-2.0
"""BUG 6 — approve idempotency + dispatch-failure safety.

Pins:
  * a second approve for an approved+dispatched session is an idempotent 200
    (NO duplicate Celery dispatch, NO re-transition);
  * re-approve is allowed when the session is back in HUMAN_REVIEW
    (escalation) or the dispatch marker is missing (broker-failure recovery);
  * .delay() blowing up yields 503 RESUME_DISPATCH_FAILED and leaves the
    session recoverable (marker NOT written);
  * the happy path writes resume_dispatched_at and broadcasts the
    HUMAN_REVIEW -> CODING phase transition (best-effort).

Pattern follows test_spec_approval_gate.py: fake session_manager + db_provider.
"""

import contextlib
import json
from types import SimpleNamespace
from typing import Any, Dict, Iterator, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

import routers.workflow as workflow_router
from modules.workflow_engine.state_machine import SessionState

JOB_ID = "job-bug6-idem"
USER_ID = "user-bug6"
PROJECT_ID = "proj-bug6"

LEGACY_FLAT_SPEC = {
    "provider": "aws",
    "resources": [{"type": "aws_instance", "name": "web", "count": 1, "settings": {}}],
    "tags": {},
}

BASE_JOB = {
    "id": JOB_ID,
    "prompt": "Deploy an EC2 instance",
    "model": "claude-sonnet-4",
    "provider": "anthropic",
    "project_id": PROJECT_ID,
    "model_config_id": "mc-1",
    "refined_spec": json.dumps(LEGACY_FLAT_SPEC),
}

DISPATCHED_META = {
    "human_review_decision": "approved",
    "human_review_decided_at": "2026-12-19T00:00:00+00:00",
    "human_review_action": "approve",
    "resume_dispatched_at": "2026-12-19T00:00:01+00:00",
}


class FakeSession:
    def __init__(self, status: Any = SessionState.HUMAN_REVIEW):
        self.user_id = USER_ID
        self.status = status

    def to_dict(self) -> Dict[str, Any]:
        return {"id": JOB_ID, "state": getattr(self.status, "value", self.status), "user_id": USER_ID}


@contextlib.contextmanager
def stubbed_approve_deps(
    job: Optional[Any], session_status: Any = SessionState.HUMAN_REVIEW
) -> Iterator[SimpleNamespace]:
    provider = MagicMock(name="db_provider")
    provider.get_generation_job = AsyncMock(return_value=job)
    provider.merge_generation_job_metadata = AsyncMock(return_value=True)

    celery_task = MagicMock(name="generate_code_as_celery_task")
    celery_task.delay = MagicMock()

    session_manager = MagicMock(name="session_manager")
    session_manager.get_session = AsyncMock(return_value=FakeSession(session_status))
    session_manager.transition_session = AsyncMock(
        return_value=FakeSession(SessionState.CODING)
    )

    global_broadcast = MagicMock(name="global_broadcast")

    resolve_cm_tool = AsyncMock(name="_resolve_project_cm_tool", return_value="none")

    with contextlib.ExitStack() as stack:
        stack.enter_context(patch.object(workflow_router, "session_manager", session_manager))
        stack.enter_context(patch("app_factory.db_provider", provider))
        stack.enter_context(patch("celery_worker.generate_code_as_celery_task", celery_task))
        stack.enter_context(patch("main.global_broadcast", global_broadcast))
        stack.enter_context(patch("routers.pipeline._resolve_project_cm_tool", resolve_cm_tool))
        yield SimpleNamespace(
            provider=provider,
            celery_task=celery_task,
            session_manager=session_manager,
            global_broadcast=global_broadcast,
        )


async def post_approve(action: str = "approve", comment: str = "LGTM"):
    return await workflow_router.approve_review(
        session_id=JOB_ID,
        request=MagicMock(name="request"),
        body=workflow_router.HumanReviewResponse(action=action, comment=comment),
        user={"uid": USER_ID},
    )


class TestIdempotencyGuard:
    async def test_second_approve_is_an_idempotent_noop(self):
        job = dict(BASE_JOB, metadata=dict(DISPATCHED_META))
        with stubbed_approve_deps(job, SessionState.CODING) as deps:
            response = await post_approve()
        assert response["success"] is True
        assert "Already approved" in response["message"]
        deps.celery_task.delay.assert_not_called()
        deps.session_manager.transition_session.assert_not_awaited()
        deps.provider.merge_generation_job_metadata.assert_not_awaited()

    async def test_reapprove_allowed_when_back_in_human_review(self):
        """Escalation after a dispatched run must be re-approvable."""
        job = dict(BASE_JOB, metadata=dict(DISPATCHED_META))
        with stubbed_approve_deps(job, SessionState.HUMAN_REVIEW) as deps:
            response = await post_approve()
        assert response["success"] is True
        deps.celery_task.delay.assert_called_once()
        deps.session_manager.transition_session.assert_awaited_once()

    async def test_missing_marker_allows_recovery_dispatch(self):
        """Approved stamp WITHOUT resume_dispatched_at = previous .delay() failed."""
        meta = {k: v for k, v in DISPATCHED_META.items() if k != "resume_dispatched_at"}
        job = dict(BASE_JOB, metadata=meta)
        with stubbed_approve_deps(job, SessionState.CODING) as deps:
            response = await post_approve()
        assert response["success"] is True
        deps.celery_task.delay.assert_called_once()


class TestDispatchFailureSafety:
    async def test_broker_failure_is_503_and_leaves_no_marker(self):
        with stubbed_approve_deps(dict(BASE_JOB)) as deps:
            deps.celery_task.delay.side_effect = Exception("broker unreachable")
            with pytest.raises(HTTPException) as excinfo:
                await post_approve()
        exc = excinfo.value
        assert exc.status_code == 503
        error = exc.detail["error"]
        assert error["code"] == "RESUME_DISPATCH_FAILED"
        assert "Approve again" in error["message"]
        # The decision stamp MAY have been written, but NEVER the dispatch
        # marker — that absence is what makes re-approve safe.
        for call in deps.provider.merge_generation_job_metadata.await_args_list:
            assert "resume_dispatched_at" not in call.args[1]

    async def test_recoverable_after_broker_failure(self):
        """Second approve (broker healed) dispatches exactly once more."""
        with stubbed_approve_deps(dict(BASE_JOB)) as deps:
            deps.celery_task.delay.side_effect = [Exception("broker down"), None]
            with pytest.raises(HTTPException):
                await post_approve()
            response = await post_approve()
        assert response["success"] is True
        assert deps.celery_task.delay.call_count == 2


class TestHappyPath:
    async def test_writes_marker_and_broadcasts_coding_transition(self):
        with stubbed_approve_deps(dict(BASE_JOB), SessionState.HUMAN_REVIEW) as deps:
            response = await post_approve()
        assert response["success"] is True
        deps.celery_task.delay.assert_called_once()
        kwargs = deps.celery_task.delay.call_args.kwargs
        assert kwargs["job_id"] == JOB_ID
        # Marker written after dispatch.
        marker_calls = [
            c for c in deps.provider.merge_generation_job_metadata.await_args_list
            if "resume_dispatched_at" in c.args[1]
        ]
        assert len(marker_calls) == 1
        # Best-effort transition broadcast so clients leave the review screen.
        deps.global_broadcast.broadcast_phase_transition.assert_called_once_with(
            JOB_ID, "HUMAN_REVIEW", "CODING"
        )

    async def test_absent_job_row_still_approves_without_marker(self):
        with stubbed_approve_deps(None) as deps:
            response = await post_approve()
        assert response["success"] is True
        deps.celery_task.delay.assert_not_called()
        deps.session_manager.transition_session.assert_awaited_once()
