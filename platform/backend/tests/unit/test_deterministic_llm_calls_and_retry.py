# SPDX-License-Identifier: MPL-2.0
"""Regression pins for the 2026-12-09 E2E micro-fixes (three proven-live bugs).

M1 - deterministic LLM calls must not burn their budget *thinking*: the inline
     coder payload and the ClarifyAgent request body both ship
     ``chat_template_kwargs={"enable_thinking": False}``.  Live symptom: the
     Qwen4 thinking phase consumed max_tokens=16384, ``finish_reason`` came
     back ``length`` and locals.tf was cut at ``quarantine =`` -> ``tofu fmt``
     rejection -> avoidable repair rounds.
M2 - the transient-error branch retried via ``self.RetriableError``, an
     attribute no Celery Task defines, so every retryable CODING failure died
     with ``AttributeError: ... has no attribute RetriableError`` instead of
     retrying.
M3 - the coder HTTP deadline floors at ``CODER_TIMEOUT_FLOOR``: a stale
     model-config row (timeout=120) produced ReadTimeouts on healthy
     multi-file generations.

Offline discipline copied from tests/unit/test_celery_model_config_fallback.py:
no Redis, no Postgres, no broker, no LLM.
"""

import ast
import asyncio
import contextlib
import sys
import types
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from celery.exceptions import Retry as CeleryRetry

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # platform/backend

import celery_worker  # noqa: E402

_TASK_NAME = "celery_worker.generate_code_as_celery_task"
JOB_ID = "job-microfix"
PROJECT_ID = "proj-microfix"
USER_ID = "user-microfix"

TRANIENT_ERROR = "upstream LLM connection refused while streaming completion"

CODER_BODY = 'FILE: main.tf\nresource "null_resource" "a" {}\n'


# ---------------------------------------------------------------------------
# M1a - inline coder executor sends enable_thinking=False (+ M3 wiring)
# ---------------------------------------------------------------------------


class _FakeCompletion:
    """Stand-in for the httpx response of the OpenAI-shaped llm_tool endpoint."""

    status_code = 200

    def raise_for_status(self) -> None:
        return None

    def json(self) -> Dict[str, Any]:
        return {
            "choices": [
                {"finish_reason": "stop", "message": {"content": CODER_BODY}}
            ]
        }


class _CapturingHttpClient:
    """httpx.AsyncClient double recording the exact bytes-on-the-wire payload."""

    calls: List[Dict[str, Any]] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.client_kwargs = kwargs

    async def __aenter__(self) -> "_CapturingHttpClient":
        return self

    async def __aexit__(self, *exc_info: Any) -> bool:
        return False

    async def post(self, url: str, json: Any = None, timeout: Any = None):
        type(self).calls.append({"url": url, "payload": json, "timeout": timeout})
        return _FakeCompletion()


def _drive_inline_coder(model_config: Dict[str, Any]) -> Dict[str, Any]:
    """Run the SHIPPED _direct_run_agent_task body and return the last POST."""
    _CapturingHttpClient.calls.clear()

    async def _inject_tools(self: Any, agent_type: Any) -> Dict[str, Any]:
        return {"llm_tool": {}}

    with patch("modules.agent_executor.main.AgentExecutor", MagicMock()), patch(
        "modules.agent_executor.tool_injector.ToolInjector.inject_tools", _inject_tools
    ):
        executor = celery_worker._make_direct_executor()
        outcome = asyncio.run(
            executor.run_agent_task(
                agent_type="coder",
                session_id="sess-microfix",
                build_id="build-microfix",
                context={
                    "prompt": "Provision a VPC with Terraform",
                    "refined_spec": "VPC + subnet, tf layout",
                    # Stale row straight from the live incident.
                    "model_config": model_config,
                },
            )
        )
    assert outcome["status"] == "completed"
    assert _CapturingHttpClient.calls, "the coder call never left the process"
    return _CapturingHttpClient.calls[-1]


LIVE_STALE_MODEL_CONFIG = {
    "base_url": "http://10.0.0.9:18000/v1",
    "model_name": "Qwen4-Coder",
    "api_key": "sk-local",
    "max_tokens": 4000,
    "timeout": 120,
}


def test_inline_coder_payload_disables_server_side_thinking(
    tmp_path, monkeypatch
) -> None:
    import httpx

    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(httpx, "AsyncClient", _CapturingHttpClient)

    call = _drive_inline_coder(dict(LIVE_STALE_MODEL_CONFIG))
    payload = call["payload"]

    # M1a - the thinking phase must be switched off for this deterministic call.
    assert payload["chat_template_kwargs"] == {"enable_thinking": False}
    # Budget/deadline guards from the same incident stay intact.
    assert payload["max_tokens"] == celery_worker.CODER_MAX_TOKENS_FLOOR
    # M3 - the stale 120s row must not shrink the HTTP deadline below the floor.
    assert call["timeout"] == celery_worker.CODER_TIMEOUT_FLOOR


# ---------------------------------------------------------------------------
# M1b - ClarifyAgent request body sends enable_thinking=False
# ---------------------------------------------------------------------------


async def test_clarify_request_body_disables_server_side_thinking(
    monkeypatch,
) -> None:
    from agents.clarify_agent import ClarifyAgent

    sent: Dict[str, Any] = {}

    class _Choice:
        def __init__(self, content: str) -> None:
            self.message = types.SimpleNamespace(content=content)

    async def _acompletion(**kwargs: Any):
        sent.update(kwargs)
        return types.SimpleNamespace(choices=[_Choice('{"is_complete": true}')])

    fake_litellm = types.ModuleType("litellm")
    fake_litellm.acompletion = _acompletion

    agent = ClarifyAgent()
    with patch.dict(sys.modules, {"litellm": fake_litellm}), patch(
        "modules.llm_proxy.service.get_llm_service",
        MagicMock(side_effect=RuntimeError("no proxy in CI")),
    ):
        text = await agent._llm_chat(
            [{"role": "user", "content": "analyse this request"}],
            {
                "provider": "lmstudio",
                "model_name": "Qwen4-Coder",
                "api_key": "sk-local",
                "base_url": "http://10.0.0.9:18000/v1",
            },
        )

    assert text == '{"is_complete": true}'
    assert sent["chat_template_kwargs"] == {"enable_thinking": False}


# ---------------------------------------------------------------------------
# M2 - transient failures retry through Celery, not through AttributeError
# ---------------------------------------------------------------------------


class _AdapterStub:
    """Minimal stand-in for db_provider_singleton.adapter.

    Returns ONE usable config row so the task reaches the orchestrator under
    the fail-loud base_url contract (a project with no configured model is a
    hard configuration error, not a transient failure). The row mirrors the
    shape postgres_adapter.list_model_configs() emits.
    """

    async def list_model_configs(self, user_id: str, project_id: str):
        return [
            {
                "id": "cfg-stub-1",
                "provider": "custom",
                "model_name": "stub-model",
                "model": "stub-model",
                "api_key": "***",
                "max_tokens": 8192,
                "temperature": 0.1,
                "timeout": 120,
                "retry_attempts": 3,
                "retry_delay": 1,
                "config": {"base_url": "http://host.docker.internal:8000/v1"},
                "metadata": {"config": {"base_url": "http://host.docker.internal:8000/v1"}},
            }
        ]

    async def get_model_config(self, user_id: str, project_id: str, config_id: str):
        return None


@contextlib.contextmanager
def _stubbed_worker():
    """Patch away Redis/DB/webhooks; make the orchestrator fail transiently."""

    class _FailingOrchestrator:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def run(self, **kwargs: Any) -> Dict[str, Any]:
            raise RuntimeError(TRANIENT_ERROR)

    singleton = MagicMock(name="db_provider_singleton")
    singleton._is_initialized = True
    singleton.adapter = _AdapterStub()
    singleton.update_generation_job = AsyncMock(return_value={"updated": True})
    # The transient-retry path stamps retry metadata via the atomic merge
    # helper (kanban t_4a784ef9) — the double must be awaitable.
    singleton.merge_generation_job_metadata = AsyncMock(return_value=True)
    singleton.get_generation_job = AsyncMock(return_value=None)

    persistence = MagicMock(name="persistence_adapter")
    persistence.is_initialized = True

    webhook_service = MagicMock(name="webhook_service")
    webhook_service.send_webhook = AsyncMock(return_value={"queued": True})

    redis_double = MagicMock(name="RedisClient")

    with contextlib.ExitStack() as stack:
        stack.enter_context(patch("utils.metrics.GENERATION_COUNT", MagicMock()))
        stack.enter_context(patch("utils.metrics.GENERATION_DURATION", MagicMock()))
        stack.enter_context(patch("utils.metrics.ACTIVE_GENERATIONS", MagicMock()))
        stack.enter_context(patch("utils.tracing.get_tracer", MagicMock()))
        stack.enter_context(
            patch("modules.workflow_engine.config.WorkflowConfig", MagicMock())
        )
        stack.enter_context(
            patch("modules.workflow_engine.redis_client.RedisClient", redis_double)
        )
        stack.enter_context(
            patch(
                "modules.workflow_engine.event_broadcast.EventBroadcastService",
                MagicMock(),
            )
        )
        stack.enter_context(
            patch(
                "modules.workflow_engine.orchestrator.WorkflowOrchestrator",
                _FailingOrchestrator,
            )
        )
        stack.enter_context(
            patch(
                "modules.workflow_engine.checkpoint_saver.resolve_checkpoint_postgres_url",
                MagicMock(return_value=""),
            )
        )
        stack.enter_context(patch("modules.agent_executor.main.AgentExecutor", MagicMock()))
        stack.enter_context(patch("db.db_provider.db_provider", singleton))
        stack.enter_context(
            patch("db.adapters.persistence_adapter.persistence_adapter", persistence)
        )
        stack.enter_context(
            patch(
                "services.webhook_service.get_webhook_service",
                AsyncMock(return_value=webhook_service),
            )
        )
        stack.enter_context(
            patch.object(celery_worker, "_make_direct_executor", MagicMock())
        )
        yield types.SimpleNamespace(db=singleton, redis=redis_double)


def test_transient_coding_failure_schedules_a_real_retry() -> None:
    """Before the fix this raised AttributeError and masked the retry.

    Exercises the shipped task body end-to-end; only Celery's broker-facing
    ``Task.retry`` is substituted (by raising the SAME exception type Celery
    raises), so the wrapper's retry-vs-crash discrimination is tested too.
    """
    scheduled: Dict[str, Any] = {}

    def _fake_retry(*args: Any, **kwargs: Any):
        """Stand in for Celery's own retry dispatch (no broker in CI)."""
        scheduled["args"] = args
        scheduled.update(kwargs)
        raise CeleryRetry("celery retry dispatched")

    # Resolve the registered task object (module-level name is a PromiseProxy).
    task = celery_worker.celery_app.tasks[_TASK_NAME]
    assert not hasattr(type(task), "RetriableError"), "sanity: attr never existed"

    with _stubbed_worker() as doubles, patch.object(task, "retry", _fake_retry):
        with pytest.raises(CeleryRetry):
            celery_worker.generate_code_as_celery_task.run(
                job_id=JOB_ID,
                prompt="Provision a VPC with Terraform",
                model="",
                provider="",
                project_id=PROJECT_ID,
                user_id=USER_ID,
            )

    # The original transient exception travels with the retry (Celery surfaces
    # it in the traceback/state) and an explicit countdown was handed over.
    exc = scheduled.get("exc")
    assert isinstance(exc, RuntimeError)
    assert TRANIENT_ERROR in str(exc)
    assert "countdown" in scheduled

    # ...and scheduling a retry must NOT also terminate the job: no FAILED
    # status write, no dead-letter message (the retry is coming).
    written_statuses = [
        call.args[1].get("status")
        for call in doubles.db.update_generation_job.call_args_list
        if len(call.args) > 1 and isinstance(call.args[1], dict)
    ]
    assert "failed" not in written_statuses
    doubles.redis.return_value.enqueue.assert_not_called()


def test_no_bogus_retriable_error_reference_survives() -> None:
    """Cheap static pin: nobody may reintroduce self.RetriableError."""
    source = Path(celery_worker.__file__).read_text(encoding="utf-8")
    attributes = {
        node.attr for node in ast.walk(ast.parse(source)) if isinstance(node, ast.Attribute)
    }
    assert "RetriableError" not in attributes


# ---------------------------------------------------------------------------
# M3 - timeout floor helper table
# ---------------------------------------------------------------------------


def test_coder_timeout_is_floored_but_still_ceiling_bound() -> None:
    from celery_worker import (
        CODER_TIMEOUT_CEILING,
        CODER_TIMEOUT_FLOOR,
        _coder_timeout,
    )

    assert CODER_TIMEOUT_FLOOR == 600.0
    assert CODER_TIMEOUT_CEILING == 900.0
    assert _coder_timeout(None) == CODER_TIMEOUT_FLOOR
    assert _coder_timeout({}) == CODER_TIMEOUT_FLOOR
    # The stale live value is raised, never honoured.
    assert _coder_timeout({"timeout": 120}) == CODER_TIMEOUT_FLOOR
    assert _coder_timeout({"timeout": 300}) == CODER_TIMEOUT_FLOOR
    # Garbage falls back to the default (still floored).
    assert _coder_timeout({"timeout": "soon"}) == CODER_TIMEOUT_FLOOR
    # Generous configurations survive, bounded by the ceiling.
    assert _coder_timeout({"timeout": 720}) == 720.0
    assert _coder_timeout({"timeout": 5000}) == CODER_TIMEOUT_CEILING
