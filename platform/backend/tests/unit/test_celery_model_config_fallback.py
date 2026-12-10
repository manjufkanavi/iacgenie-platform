# SPDX-License-Identifier: MPL-2.0
"""VFY-1.7d - the Celery worker must never hand litellm an empty base_url.

Live incident (2026-12-08): ``routers/workflow.approve_review`` replays the
generation-job row into ``generate_code_as_celery_task``.  When the client
omitted provider/model at ``/api/workflow/start`` both arrive as ``""``, the
strict ``provider``+``model_name`` lookup misses even though the project owns a
usable ``model_configs`` row, and the synthesis branch shipped
``base_url=""`` -> litellm raised ``BadRequestError: LLM Provider NOT
provided``.

Covered here (all with the DB adapter mocked - no live DB, Redis or LLM):

(a) empty provider+model adopts the project's first available config, with
    ``base_url`` lifted from the nested ``metadata.config.base_url``;
(b) with no rows at all the synthesised config still carries a non-empty
    ``base_url`` (honouring a ``CUSTOM_API_BASE`` override when present).

Every scenario drives the REAL task body so the exercised branches are the
shipped ones.
"""

import contextlib
import logging
from typing import Any, Dict, List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import celery_worker
from llm.model_config import FALLBACK_BASE_URL

PROJECT_ID = "proj-vfy-1.7d"
USER_ID = "user-vfy-1.7d"

# Verbatim shape of db/adapters/postgres_adapter.list_model_configs()[i]:
# base_url lives under metadata.config, nowhere at the top level.
AVAILABLE_ROW = {
    "id": "mc-77",
    "provider": "lmstudio",
    "model": "Qwen3-Coder-30B",
    "model_name": "Qwen3-Coder-30B",
    "api_key": "sk-local",
    "metadata": {"config": {"base_url": "http://10.0.0.9:18000/v1"}},
}

UNRELATED_ROW = {
    "id": "mc-01",
    "provider": "openai",
    "model": "gpt-4o-mini",
    "model_name": "gpt-4o-mini",
    "api_key": "sk-unrelated",
    "metadata": {"config": {"base_url": "https://api.openai.com/v1"}},
}

MATCHING_ROW = {
    "id": "mc-02",
    "provider": "anthropic",
    "model": "claude-sonnet-4",
    "model_name": "claude-sonnet-4",
    "api_key": "sk-match",
    "metadata": {"config": {"base_url": "https://proxy.internal/v1"}},
}

ENV_VARS_TO_SCRUB = (
    "CUSTOM_API_BASE",
    "LMSTUDIO_API_BASE",
    "OLLAMA_API_BASE",
    "MISTRAL_API_BASE",
    "OPENAI_API_BASE",
    "ANTHROPIC_API_BASE",
)


class AdapterStub:
    """Minimal stand-in for db_provider_singleton.adapter."""

    def __init__(
        self,
        rows: Optional[List[Dict[str, Any]]] = None,
        error: Optional[Exception] = None,
    ) -> None:
        self.rows: List[Dict[str, Any]] = list(rows or [])
        self.error = error
        self.list_calls: List[tuple] = []

    async def list_model_configs(self, user_id: str, project_id: str):
        self.list_calls.append((user_id, project_id))
        if self.error is not None:
            raise self.error
        return list(self.rows)

    async def get_model_config(self, user_id: str, project_id: str, config_id: str):
        return None


@contextlib.contextmanager
def stubbed_worker(adapter: AdapterStub):
    """Patch away Redis/DB/webhooks/orchestrator; capture orchestrator input."""
    captured: Dict[str, Any] = {}

    class FakeOrchestrator:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.init_kwargs = kwargs

        async def run(self, **kwargs: Any) -> Dict[str, Any]:
            captured["metadata"] = kwargs.get("metadata")
            return {"state": {"status": "completed", "generated_files": []}}

        async def _finalize(self, session_id: str, state: Dict[str, Any]) -> None:
            return None

    singleton = MagicMock(name="db_provider_singleton")
    singleton._is_initialized = True
    singleton.adapter = adapter
    singleton.update_generation_job = AsyncMock(return_value={"updated": True})
    singleton.get_generation_job = AsyncMock(return_value=None)

    persistence = MagicMock(name="persistence_adapter")
    persistence.is_initialized = True

    webhook_service = MagicMock(name="webhook_service")
    webhook_service.send_webhook = AsyncMock(return_value={"queued": True})

    patches = [
        patch("utils.metrics.GENERATION_COUNT", MagicMock()),
        patch("utils.metrics.GENERATION_DURATION", MagicMock()),
        patch("utils.metrics.ACTIVE_GENERATIONS", MagicMock()),
        patch("utils.tracing.get_tracer", MagicMock(return_value=MagicMock())),
        patch("modules.workflow_engine.config.WorkflowConfig", MagicMock()),
        patch("modules.workflow_engine.redis_client.RedisClient", MagicMock()),
        patch(
            "modules.workflow_engine.event_broadcast.EventBroadcastService",
            MagicMock(),
        ),
        patch(
            "modules.workflow_engine.orchestrator.WorkflowOrchestrator",
            FakeOrchestrator,
        ),
        patch(
            "modules.workflow_engine.checkpoint_saver.resolve_checkpoint_postgres_url",
            MagicMock(return_value=""),
        ),
        patch("modules.agent_executor.main.AgentExecutor", MagicMock()),
        patch("db.db_provider.db_provider", singleton),
        patch("db.adapters.persistence_adapter.persistence_adapter", persistence),
        patch(
            "services.webhook_service.get_webhook_service",
            AsyncMock(return_value=webhook_service),
        ),
        patch.object(celery_worker, "_make_direct_executor", MagicMock()),
    ]

    with contextlib.ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        yield captured


@pytest.fixture(autouse=True)
def scrub_provider_env(monkeypatch):
    """Never inherit a stray *_API_BASE from the developer shell / .env."""
    for var in ENV_VARS_TO_SCRUB:
        monkeypatch.delenv(var, raising=False)


def run_generation(**overrides: Any) -> Dict[str, Any]:
    """Invoke the real task and return (task_result, captured_metadata)."""
    kwargs: Dict[str, Any] = {
        "job_id": "job-vfy-1.7d",
        "prompt": "Provision a VPC with Terraform",
        "model": "",
        "provider": "",
        "project_id": PROJECT_ID,
        "user_id": USER_ID,
    }
    kwargs.update(overrides)
    return celery_worker.generate_code_as_celery_task.run(**kwargs)


def test_empty_provider_and_model_adopts_project_config(caplog):
    """(a) Strict match impossible -> adopt the project's available row."""
    adapter = AdapterStub(rows=[AVAILABLE_ROW])

    with caplog.at_level(logging.INFO, logger="celery_worker"):
        with stubbed_worker(adapter) as captured:
            result = run_generation()

    assert result["status"] == "completed"
    # The fallback consulted the project scope (twice at worst: the strict
    # scan above plus this dedicated lookup).
    assert adapter.list_calls
    assert set(adapter.list_calls) == {(USER_ID, PROJECT_ID)}

    model_config = (captured["metadata"] or {}).get("model_config")
    assert model_config is not None
    # Normalised through llm.model_config.normalize_db_model_config: the nested
    # metadata.config.base_url is lifted onto the top level.
    assert model_config["base_url"] == "http://10.0.0.9:18000/v1"
    assert model_config["provider"] == "lmstudio"
    assert model_config["model_name"] == "Qwen3-Coder-30B"
    assert model_config["api_key"] == "sk-local"
    assert "Adopted project model config mc-77" in caplog.text


def test_no_rows_synthesises_non_empty_base_url(caplog):
    """(b) No config anywhere -> synthesis must not ship base_url=''."""
    adapter = AdapterStub(rows=[])

    with caplog.at_level(logging.WARNING, logger="celery_worker"):
        with stubbed_worker(adapter) as captured:
            result = run_generation()

    assert result["status"] == "completed"
    model_config = (captured["metadata"] or {}).get("model_config")
    assert model_config is not None
    assert model_config["base_url"], "synthesised config must carry a base_url"
    assert model_config["base_url"] == FALLBACK_BASE_URL
    assert model_config["provider"] == "custom"
    assert "adopting fallback" in caplog.text


def test_custom_api_base_env_override_respected(monkeypatch):
    """The shared resolver keeps CUSTOM_API_BASE ahead of the default chain."""
    monkeypatch.setenv("CUSTOM_API_BASE", "http://lm.internal:9999/v1")
    adapter = AdapterStub(rows=[])

    with stubbed_worker(adapter) as captured:
        run_generation()

    model_config = (captured["metadata"] or {}).get("model_config")
    assert model_config["base_url"] == "http://lm.internal:9999/v1"


def test_strict_match_still_beats_the_fallback_row():
    """Ordering guard: an exact provider/model match is preferred."""
    adapter = AdapterStub(rows=[UNRELATED_ROW, MATCHING_ROW])

    with stubbed_worker(adapter) as captured:
        run_generation(model="claude-sonnet-4", provider="anthropic")

    model_config = (captured["metadata"] or {}).get("model_config")
    assert model_config["base_url"] == "https://proxy.internal/v1"
    assert model_config["model_name"] == "claude-sonnet-4"


def test_listing_failure_degrades_to_synthesis_with_real_base_url():
    """A broken adapter must not resurrect the empty-base_url bug."""
    adapter = AdapterStub(error=RuntimeError("database is down"))

    with stubbed_worker(adapter) as captured:
        result = run_generation()

    assert result["status"] == "completed"
    model_config = (captured["metadata"] or {}).get("model_config")
    assert model_config["base_url"] == FALLBACK_BASE_URL
