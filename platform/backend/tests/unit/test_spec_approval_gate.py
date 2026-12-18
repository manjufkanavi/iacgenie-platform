# SPDX-License-Identifier: MPL-2.0
"""Card P0.1 - fail-loud CM gate on the human-review approve route.

Pattern follows test_approve_skip_clarify_wiring.py: fake session_manager +
db_provider, assert generate_code_as_celery_task.delay NOT called when the
gate rejects (HTTP 409 CM_TOOL_REQUIRED) and that the session never leaves
human review. Everything mocked: no live DB, broker or LLM.
"""

import contextlib
import json
import logging
from types import SimpleNamespace
from typing import Any, Dict, Iterator, Optional

import pytest
from fastapi import HTTPException
from unittest.mock import AsyncMock, MagicMock, patch

import routers.workflow as workflow_router

JOB_ID = "job-p01-gate"
USER_ID = "user-p01-gate"
PROJECT_ID = "proj-p01-gate"

INFRA_RESOURCES = [
    {"type": "aws_instance", "name": "web", "count": 1, "settings": {}}
]
COMPOSITE_SPEC = {
    "provider": "aws",
    "resources": INFRA_RESOURCES,
    "tags": {},
    "components": [
        {"id": "infra", "tool": "opentofu", "resources": INFRA_RESOURCES},
        {
            "id": "webcfg",
            "tool": "ansible",
            "intent": "install & enable nginx",
            "targets": {"from_component": "infra", "selector": "aws_instance.web"},
        },
    ],
}
LEGACY_FLAT_SPEC = {
    "provider": "aws",
    "resources": INFRA_RESOURCES,
    "tags": {},
}

BASE_JOB = {
    "id": JOB_ID,
    "prompt": "Deploy an EC2 instance and set up nginx inside it",
    "model": "claude-sonnet-4",
    "provider": "anthropic",
    "project_id": PROJECT_ID,
    "model_config_id": "mc-1",
}


class FakeSession:
    user_id = USER_ID

    def to_dict(self) -> Dict[str, Any]:
        return {"id": JOB_ID, "state": "CODING", "user_id": USER_ID}


@contextlib.contextmanager
def stubbed_approve_deps(job: Optional[Any]) -> Iterator[SimpleNamespace]:
    provider = MagicMock(name="db_provider")
    provider.get_generation_job = AsyncMock(return_value=job)
    provider.update_generation_job = AsyncMock(return_value=True)
    provider.merge_generation_job_metadata = AsyncMock(return_value=True)

    celery_task = MagicMock(name="generate_code_as_celery_task")
    celery_task.delay = MagicMock()

    session_manager = MagicMock(name="session_manager")
    session_manager.get_session = AsyncMock(return_value=FakeSession())
    session_manager.transition_session = AsyncMock(return_value=FakeSession())

    resolve_cm_tool = AsyncMock(name="_resolve_project_cm_tool", return_value="none")

    with contextlib.ExitStack() as stack:
        stack.enter_context(
            patch.object(workflow_router, "session_manager", session_manager)
        )
        stack.enter_context(patch("app_factory.db_provider", provider))
        stack.enter_context(
            patch("celery_worker.generate_code_as_celery_task", celery_task)
        )
        stack.enter_context(
            patch("routers.pipeline._resolve_project_cm_tool", resolve_cm_tool)
        )
        yield SimpleNamespace(
            provider=provider,
            celery_task=celery_task,
            session_manager=session_manager,
            resolve_cm_tool=resolve_cm_tool,
        )


async def post_approve(action: str = "approve", comment: str = "LGTM"):
    return await workflow_router.approve_review(
        session_id=JOB_ID,
        request=MagicMock(name="request"),
        body=workflow_router.HumanReviewResponse(action=action, comment=comment),
        user={"uid": USER_ID},
    )


def composite_job(spec: Any = COMPOSITE_SPEC) -> Dict[str, Any]:
    return dict(BASE_JOB, refined_spec=json.dumps(spec))


class TestCmGateRejection:
    async def test_cm_component_with_none_election_is_409(self):
        with stubbed_approve_deps(composite_job()) as deps:
            with pytest.raises(HTTPException) as excinfo:
                await post_approve()

        exc = excinfo.value
        assert exc.status_code == 409
        error = exc.detail["error"]
        assert error["code"] == "CM_TOOL_REQUIRED"
        assert error["statusCode"] == 409
        # actionable message names the tool/component and the remedies
        assert "ansible" in error["message"]
        assert "webcfg" in error["message"]
        assert "cm_tool='none'" in error["message"]
        assert "chef" in error["message"] and "puppet" in error["message"]
        # NO Celery dispatch, session stays in human review
        deps.celery_task.delay.assert_not_called()
        deps.session_manager.transition_session.assert_not_awaited()
        deps.resolve_cm_tool.assert_awaited_once_with(PROJECT_ID)

    async def test_rejection_reads_spec_from_metadata_when_column_empty(self):
        job = dict(BASE_JOB, refined_spec=None)
        job["metadata"] = {"refined_spec": json.dumps(COMPOSITE_SPEC)}
        with stubbed_approve_deps(job) as deps:
            with pytest.raises(HTTPException) as excinfo:
                await post_approve()
        assert excinfo.value.status_code == 409
        deps.celery_task.delay.assert_not_called()

    async def test_unsupported_stored_cm_tool_surfaces_422(self):
        unsupported = HTTPException(
            status_code=422,
            detail={"code": "UNSUPPORTED_CM_TOOL", "message": "bad election"},
        )
        with stubbed_approve_deps(composite_job()) as deps:
            deps.resolve_cm_tool.side_effect = unsupported
            with pytest.raises(HTTPException) as excinfo:
                await post_approve()
        assert excinfo.value.status_code == 422
        deps.celery_task.delay.assert_not_called()
        deps.session_manager.transition_session.assert_not_awaited()


class TestCmGatePassThrough:
    async def test_cm_component_with_ansible_proceeds(self):
        with stubbed_approve_deps(composite_job()) as deps:
            deps.resolve_cm_tool.return_value = "ansible"
            response = await post_approve()
        assert response["success"] is True
        deps.celery_task.delay.assert_called_once()
        deps.session_manager.transition_session.assert_awaited_once()

    async def test_legacy_flat_spec_proceeds_unchanged_with_none(self):
        """Zero-regression proof: pre-composite specs never hit the gate."""
        job = dict(BASE_JOB, refined_spec=json.dumps(LEGACY_FLAT_SPEC))
        with stubbed_approve_deps(job) as deps:
            response = await post_approve()
        assert response["success"] is True
        deps.celery_task.delay.assert_called_once()
        # the election is not even consulted for pure-provisioning specs
        deps.resolve_cm_tool.assert_not_awaited()

    async def test_tool_mismatch_proceeds_and_logs_info(self, caplog):
        with caplog.at_level(logging.INFO, logger="routers.workflow"):
            with stubbed_approve_deps(composite_job()) as deps:
                deps.resolve_cm_tool.return_value = "chef"
                response = await post_approve()
        assert response["success"] is True
        deps.celery_task.delay.assert_called_once()
        assert "cm_tool='chef'" in caplog.text

    async def test_absent_job_row_still_approves(self):
        with stubbed_approve_deps(None) as deps:
            response = await post_approve()
        assert response["success"] is True
        deps.celery_task.delay.assert_not_called()
        deps.session_manager.transition_session.assert_awaited_once()
