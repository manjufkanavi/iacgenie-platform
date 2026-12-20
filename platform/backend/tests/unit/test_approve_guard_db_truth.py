# SPDX-License-Identifier: MPL-2.0
"""Card 4 — approve idempotency guard consults DB truth (SD3).

The old guard trusted a possibly-stale in-memory session status; sessions
whose session_manager row lagged the DB stalled forever on "Already
approved". The effective state now comes from generation_jobs.status WHEN
PRESENT ('HUMAN_REVIEW' AND 'pending_human' both count as re-approvable),
falling back to the in-memory session otherwise. Running/coding/completed/
failed DB rows still block duplicate dispatch.

Pattern follows test_approve_idempotency.py: fake session_manager + db_provider.
"""

import contextlib
import json
from types import SimpleNamespace
from typing import Any, Dict, Iterator, Optional
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import HTTPException

import routers.workflow as workflow_router
from modules.workflow_engine.state_machine import SessionState

JOB_ID = "job-guard-db-truth"
USER_ID = "user-guard"
PROJECT_ID = "proj-guard"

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
        return {"id": JOB_ID, "state": getattr(self.status, "value", self.status)}


@contextlib.contextmanager
def stubbed_deps(
    job: Optional[Any], mem_status: Any = SessionState.HUMAN_REVIEW
) -> Iterator[SimpleNamespace]:
    provider = MagicMock(name="db_provider")
    provider.get_generation_job = AsyncMock(return_value=job)
    provider.merge_generation_job_metadata = AsyncMock(return_value=True)

    celery_task = MagicMock(name="generate_code_as_celery_task")
    celery_task.delay = MagicMock()

    session_manager = MagicMock(name="session_manager")
    session_manager.get_session = AsyncMock(return_value=FakeSession(mem_status))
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


async def post_approve(action: str = "approve"):
    return await workflow_router.approve_review(
        session_id=JOB_ID,
        request=MagicMock(name="request"),
        body=workflow_router.HumanReviewResponse(action=action, comment="LGTM"),
        user={"uid": USER_ID},
    )


class TestGuardDbTruth:
    async def test_stale_mem_coding_db_human_review_allows_reapprove(self):
        """mem=CODING but DB says HUMAN_REVIEW \u21d2 the run escalated; approve again."""
        job = dict(BASE_JOB, status="HUMAN_REVIEW", metadata=dict(DISPATCHED_META))
        with stubbed_deps(job, SessionState.CODING) as deps:
            response = await post_approve()
        assert response["success"] is True
        assert "Already approved" not in (response.get("message") or "")
        deps.celery_task.delay.assert_called_once()
        deps.session_manager.transition_session.assert_awaited_once()

    async def test_pending_human_spelling_is_reapprovable(self):
        job = dict(BASE_JOB, status="pending_human", metadata=dict(DISPATCHED_META))
        with stubbed_deps(job, SessionState.CLARIFY) as deps:
            response = await post_approve()
        assert response["success"] is True
        deps.celery_task.delay.assert_called_once()

    async def test_db_running_blocks_even_when_mem_says_human_review(self):
        """Duplicate-dispatch protection: the DB row is authoritative."""
        job = dict(BASE_JOB, status="running", metadata=dict(DISPATCHED_META))
        with stubbed_deps(job, SessionState.HUMAN_REVIEW) as deps:
            response = await post_approve()
        assert response["success"] is True
        assert "Already approved" in response["message"]
        deps.celery_task.delay.assert_not_called()
        deps.session_manager.transition_session.assert_not_awaited()

    async def test_db_completed_and_failed_block(self):
        for db_status in ("completed", "failed"):
            job = dict(BASE_JOB, status=db_status, metadata=dict(DISPATCHED_META))
            with stubbed_deps(job, SessionState.HUMAN_REVIEW) as deps:
                response = await post_approve()
            assert "Already approved" in response["message"], db_status
            deps.celery_task.delay.assert_not_called()

    async def test_legacy_behavior_no_job_row_falls_back_to_memory(self):
        """No job row \u21d2 no dispatched marker \u21d2 legacy allow (unchanged)."""
        with stubbed_deps(None, SessionState.HUMAN_REVIEW) as deps:
            response = await post_approve()
        assert response["success"] is True
        # No job \u21d2 nothing to dispatch code-gen for; transition still happens.
        deps.celery_task.delay.assert_not_called()
        deps.session_manager.transition_session.assert_awaited_once()

    async def test_legacy_behavior_job_without_status_key_uses_memory(self):
        """Pre-existing job rows without a status key keep the mem-based rule."""
        job = dict(BASE_JOB, metadata=dict(DISPATCHED_META))  # no "status"
        with stubbed_deps(job, SessionState.CODING) as deps:
            response = await post_approve()
        assert "Already approved" in response["message"]
        deps.celery_task.delay.assert_not_called()

    async def test_dispatch_failure_503_still_preserved(self):
        """SD3: the 503-on-dispatch-failure contract survives the hardening."""
        job = dict(BASE_JOB, status="HUMAN_REVIEW", metadata=dict(DISPATCHED_META))
        with stubbed_deps(job, SessionState.CODING) as deps:
            deps.celery_task.delay.side_effect = Exception("broker unreachable")
            try:
                await post_approve()
                raised = False
            except HTTPException as exc:
                raised = True
                assert exc.status_code == 503
        assert raised
