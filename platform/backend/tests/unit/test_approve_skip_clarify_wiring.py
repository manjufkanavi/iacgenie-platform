# SPDX-License-Identifier: MPL-2.0
"""VFY-1.7e - complete the approve -> resume wiring (finishes QA FINDING A).

Live defect: ``POST /api/workflow/{id}/human-review/approve`` replayed the
generation job into ``generate_code_as_celery_task``, but nothing recorded that
a HUMAN had approved.  Sessions parked at the clarify *question* gate never get
a ``refined_spec``, and the worker only derived ``skip_clarify`` from that
column - so the graph re-entered CLARIFY and asked the same questions forever.

Fix under test (two seams):

(a) ``routers.workflow.approve_review`` persists
    ``metadata["human_review_decision"]="approved"`` (+ ``_decided_at`` /
    ``_action``) with a READ-MODIFY-WRITE that preserves prior metadata keys -
    and the ``.delay()`` fires even when that write blows up;
(b) ``celery_worker.normalize_skip_clarify`` flips ``skip_clarify`` on for an
    approved decision even with no ``refined_spec``, keeping the historic
    ``refined_spec`` trigger intact.

Everything is mocked: no live DB, Redis, broker or LLM.
"""

import contextlib
import json
import logging
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import celery_worker
import routers.workflow as workflow_router

JOB_ID = "job-vfy-1.7e"
USER_ID = "user-vfy-1.7e"
DECIDED_AT = "2026-12-08T19:04:11.512345+00:00"

APPROVED_DECISION_KEYS = (
    "human_review_decision",
    "human_review_decided_at",
    "human_review_action",
)


def approved_metadata(decision: str = "approved") -> Dict[str, Any]:
    return {
        "human_review_decision": decision,
        "human_review_decided_at": DECIDED_AT,
        "human_review_action": "approve",
    }


# ============================================================================
# (b-i) The pure decision helper - celery_worker.normalize_skip_clarify
# ============================================================================


class TestNormalizeSkipClarify:
    """Unit coverage of the single seam both the worker and the tests ride on."""

    def test_approved_decision_without_refined_spec_skips_clarify(self):
        """THE regression: approved at the question gate => no endless CLARIFY."""
        skip, spec = celery_worker.normalize_skip_clarify(
            {"id": JOB_ID, "refined_spec": None, "metadata": approved_metadata()}
        )
        assert skip is True
        assert spec is None

    def test_refined_spec_present_alone_skips_clarify(self):
        """Historic trigger must survive untouched."""
        skip, spec = celery_worker.normalize_skip_clarify(
            {"id": JOB_ID, "refined_spec": {"stack": "terraform"}, "metadata": None}
        )
        assert skip is True
        assert spec == {"stack": "terraform"}

    def test_refined_spec_json_string_is_decoded(self):
        skip, spec = celery_worker.normalize_skip_clarify(
            {"id": JOB_ID, "refined_spec": '{"stack": "terragrunt"}', "metadata": {}}
        )
        assert skip is True
        assert spec == {"stack": "terragrunt"}

    def test_unparsable_refined_spec_still_skips_but_passes_raw_through(self):
        """Byte-for-byte parity with the pre-VFY-1.7e block."""
        skip, spec = celery_worker.normalize_skip_clarify(
            {"id": JOB_ID, "refined_spec": "{{{not json", "metadata": None}
        )
        assert skip is True
        assert spec == "{{{not json"

    def test_either_trigger_sets_skip_clarify(self):
        skip, spec = celery_worker.normalize_skip_clarify(
            {
                "id": JOB_ID,
                "refined_spec": {"a": 1},
                "metadata": approved_metadata(),
            }
        )
        assert skip is True
        assert spec == {"a": 1}

    def test_no_signal_means_clarify_runs(self):
        """Negative control - a fresh session must still get its questions."""
        skip, spec = celery_worker.normalize_skip_clarify(
            {"id": JOB_ID, "refined_spec": None, "metadata": {"foo": 1}}
        )
        assert skip is False
        assert spec is None

    def test_missing_job_record_is_safe(self):
        assert celery_worker.normalize_skip_clarify(None) == (False, None)
        assert celery_worker.normalize_skip_clarify({}) == (False, None)

    @pytest.mark.parametrize(
        "raw_metadata",
        [
            '{"human_review_decision": "approved"}',
            '  {"human_review_decision":"approved","human_review_decided_at":"%s"}  '
            % DECIDED_AT,
            b'{"human_review_decision": "approved"}',
        ],
        ids=["json-string", "padded-json-string", "bytes"],
    )
    def test_metadata_arriving_as_serialised_text_is_understood(self, raw_metadata):
        """Drivers sometimes hand back the jsonb column as text/bytes."""
        skip, _ = celery_worker.normalize_skip_clarify(
            {"id": JOB_ID, "refined_spec": None, "metadata": raw_metadata}
        )
        assert skip is True

    @pytest.mark.parametrize(
        "raw_metadata",
        [
            "not-json-at-all",
            "",
            "   ",
            "null",
            "[]",
            '["human_review_decision"]',
            '"approved"',
            123,
            3.14,
            True,
            ["approved"],
            {"human_review_decision": "rejected"},
            {"human_review_decision": "pending"},
            {"human_review_decision": None},
            {"decision": "approved"},
            {"human_review_decision": "Approved"},  # case-sensitive by design
        ],
        ids=lambda value: repr(value)[:28],
    )
    def test_garbage_or_non_approved_metadata_never_raises_never_skips(
        self, raw_metadata
    ):
        skip, spec = celery_worker.normalize_skip_clarify(
            {"id": JOB_ID, "refined_spec": None, "metadata": raw_metadata}
        )
        assert skip is False
        assert spec is None

    def test_adoption_is_logged_with_the_decision_timestamp(self, caplog):
        with caplog.at_level(logging.INFO, logger="celery_worker"):
            celery_worker.normalize_skip_clarify(
                {
                    "id": "sess-logged",
                    "refined_spec": None,
                    "metadata": approved_metadata(),
                }
            )
        assert "human_review_decision=approved" in caplog.text
        assert DECIDED_AT in caplog.text
        assert "sess-logged" in caplog.text

    def test_quiet_when_no_approval_was_recorded(self, caplog):
        with caplog.at_level(logging.INFO, logger="celery_worker"):
            celery_worker.normalize_skip_clarify(
                {"id": "sess-silent", "refined_spec": None, "metadata": {"foo": 1}}
            )
        assert "human_review_decision=approved" not in caplog.text


# ============================================================================
# (b-ii) The REAL celery task hands skip_clarify to orchestrator.run()
# ============================================================================


class AdapterStub:
    """Minimal stand-in for db_provider_singleton.adapter (model configs)."""

    def __init__(self, rows: Optional[List[Dict[str, Any]]] = None) -> None:
        self.rows: List[Dict[str, Any]] = list(rows or [])

    async def list_model_configs(self, user_id: str, project_id: str):
        return list(self.rows)

    async def get_model_config(self, user_id: str, project_id: str, config_id: str):
        # Return a minimal valid config to satisfy WS1 fail-loud contract
        return {
            "id": config_id,
            "provider": "anthropic",
            "model_name": "claude-sonnet-4",
            "base_url": "https://api.anthropic.com/v1",
            "api_key": "test-key",
            "max_tokens": 8192,
            "temperature": 0.7,
            "timeout": 120,
        }


@contextlib.contextmanager
def stubbed_worker(job_record: Any) -> Iterator[Dict[str, Any]]:
    """Run the shipped task body with everything external mocked out."""
    captured: Dict[str, Any] = {}

    class FakeOrchestrator:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.init_kwargs = kwargs

        async def run(self, **kwargs: Any) -> Dict[str, Any]:
            captured["metadata"] = kwargs.get("metadata")
            captured["session_id"] = kwargs.get("session_id")
            return {"state": {"status": "completed", "generated_files": []}}

        async def _finalize(self, session_id: str, state: Dict[str, Any]) -> None:
            return None

    singleton = MagicMock(name="db_provider_singleton")
    singleton._is_initialized = True
    singleton.adapter = AdapterStub([])
    singleton.update_generation_job = AsyncMock(return_value={"updated": True})
    singleton.get_generation_job = AsyncMock(return_value=job_record)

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


def run_generation(**overrides: Any) -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {
        "job_id": JOB_ID,
        "prompt": "Provision a VPC with Terraform",
        "model": "claude-sonnet-4",
        "provider": "anthropic",
        "project_id": "proj-vfy-1.7e",
        "user_id": USER_ID,
        # WS1: Provide model_config_id to avoid synthesis branch that requires env vars
        "model_config_id": "test-config-id",
    }
    kwargs.update(overrides)
    return celery_worker.generate_code_as_celery_task.run(**kwargs)


class TestCeleryResumePath:
    def test_approved_decision_resumes_into_coding_not_clarify(self, caplog):
        """End of the story: run() receives skip_clarify=True, spec-less."""
        job_record = {
            "id": JOB_ID,
            "refined_spec": None,
            "metadata": approved_metadata(),
        }
        with caplog.at_level(logging.INFO, logger="celery_worker"):
            with stubbed_worker(job_record) as captured:
                result = run_generation()

        assert result["status"] == "completed"
        assert captured["session_id"] == JOB_ID
        metadata = captured["metadata"] or {}
        assert metadata["skip_clarify"] is True
        assert metadata["refined_spec"] is None
        assert "human_review_decision=approved" in caplog.text

    def test_rejected_decision_still_allows_clarify(self):
        with stubbed_worker(
            {
                "id": JOB_ID,
                "refined_spec": None,
                "metadata": approved_metadata("rejected"),
            }
        ) as captured:
            run_generation()
        assert (captured["metadata"] or {})["skip_clarify"] is False

    def test_historic_refined_spec_resume_path_unchanged(self):
        with stubbed_worker(
            {"id": JOB_ID, "refined_spec": '{"stack": "tofu"}', "metadata": None}
        ) as captured:
            run_generation()
        metadata = captured["metadata"] or {}
        assert metadata["skip_clarify"] is True
        assert metadata["refined_spec"] == {"stack": "tofu"}

    def test_plain_restart_keeps_clarifying(self):
        with stubbed_worker(
            {"id": JOB_ID, "refined_spec": None, "metadata": {}}
        ) as captured:
            run_generation()
        assert (captured["metadata"] or {})["skip_clarify"] is False

    def test_absent_job_row_keeps_clarifying(self):
        with stubbed_worker(None) as captured:
            run_generation()
        assert (captured["metadata"] or {})["skip_clarify"] is False


# ============================================================================
# (a) The approve route persists the decision without changing its contract
# ============================================================================


class FakeSession:
    user_id = USER_ID

    def to_dict(self) -> Dict[str, Any]:
        return {"id": JOB_ID, "state": "CODING", "user_id": USER_ID}


@contextlib.contextmanager
def stubbed_approve_deps(
    job: Any, update_side_effect: Optional[Exception] = None
) -> Iterator[SimpleNamespace]:
    provider = MagicMock(name="db_provider")
    provider.get_generation_job = AsyncMock(return_value=job)
    provider.update_generation_job = AsyncMock(return_value=True)
    # The approve stamp rides the atomic merge (kanban t_4a784ef9);
    # failure-injection rides on THAT call now.
    provider.merge_generation_job_metadata = AsyncMock(
        return_value=True, side_effect=update_side_effect
    )

    celery_task = MagicMock(name="generate_code_as_celery_task")
    celery_task.delay = MagicMock()

    session_manager = MagicMock(name="session_manager")
    session_manager.get_session = AsyncMock(return_value=FakeSession())
    session_manager.transition_session = AsyncMock(return_value=FakeSession())

    with contextlib.ExitStack() as stack:
        stack.enter_context(
            patch.object(workflow_router, "session_manager", session_manager)
        )
        stack.enter_context(patch("app_factory.db_provider", provider))
        stack.enter_context(
            patch("celery_worker.generate_code_as_celery_task", celery_task)
        )
        yield SimpleNamespace(
            provider=provider,
            celery_task=celery_task,
            session_manager=session_manager,
        )


async def post_approve(action: str = "approve", comment: str = "LGTM"):
    return await workflow_router.approve_review(
        session_id=JOB_ID,
        request=MagicMock(name="request"),
        body=workflow_router.HumanReviewResponse(action=action, comment=comment),
        user={"uid": USER_ID},
    )


def written_payload(deps: SimpleNamespace) -> Dict[str, Any]:
    """The atomic-merge PATCH the approve route stamped (kanban t_4a784ef9).

    The merge happens SQL-side, so the patch carries ONLY the writer's own
    keys — pre-existing row keys survive without being resent.

    BUG 6 note: the approve route now performs TWO atomic merges — the
    decision stamp, then the resume_dispatched_at marker after a successful
    .delay(). Pin the DECISION-STAMP patch rather than the last call.
    """
    stamp_calls = [
        c for c in deps.provider.merge_generation_job_metadata.await_args_list
        if "human_review_decision" in c.args[1]
    ]
    assert len(stamp_calls) == 1
    args, _kwargs = stamp_calls[0]
    assert args[0] == JOB_ID
    return args[1]


BASE_JOB = {
    "id": JOB_ID,
    "prompt": "Provision a VPC with Terraform",
    "model": "claude-sonnet-4",
    "provider": "anthropic",
    "project_id": "proj-vfy-1.7e",
    "model_config_id": "mc-1",
}


class TestApproveRoutePersistence:
    async def test_decision_is_merged_over_existing_metadata(self):
        job = dict(BASE_JOB, metadata={"foo": 1})
        with stubbed_approve_deps(job) as deps:
            response = await post_approve(comment="ship it")

        patch = written_payload(deps)
        # atomic merge SQL-side: pre-existing keys survive WITHOUT being resent
        assert "foo" not in patch
        # the new decision trio
        assert patch["human_review_decision"] == "approved"
        assert patch["human_review_action"] == "approve"
        stamp = datetime.fromisoformat(patch["human_review_decided_at"])
        assert stamp.tzinfo is not None, "decision timestamp must be tz-aware UTC"
        # contract + dispatch untouched
        assert response["success"] is True
        assert response["message"] == "Session approved \u2014 resuming workflow"
        deps.celery_task.delay.assert_called_once()
        assert deps.celery_task.delay.call_args.kwargs["job_id"] == JOB_ID

    async def test_original_metadata_object_is_not_mutated(self):
        original = {"foo": 1}
        job = dict(BASE_JOB, metadata=original)
        with stubbed_approve_deps(job):
            await post_approve()
        assert original == {"foo": 1}

    async def test_dispatch_still_fires_when_metadata_write_explodes(self, caplog):
        job = dict(BASE_JOB, metadata={"foo": 1})
        boom = RuntimeError("database is down")
        with caplog.at_level(logging.WARNING, logger="routers.workflow"):
            with stubbed_approve_deps(job, update_side_effect=boom) as deps:
                response = await post_approve()

        # The approve must NOT abort: task dispatched, 2xx-shaped answer kept.
        deps.celery_task.delay.assert_called_once()
        assert response["success"] is True
        assert response["message"] == "Session approved \u2014 resuming workflow"
        assert "persist human review decision" in caplog.text

    async def test_json_string_metadata_column_is_parsed_then_merged(self):
        job = dict(
            BASE_JOB,
            metadata=json.dumps(
                {"diagram_artifact_key": "dk-1", "progress": {"stage": "clarify"}}
            ),
        )
        with stubbed_approve_deps(job) as deps:
            await post_approve()

        patch = written_payload(deps)
        # The parsed column feeds the T3 approved-diagram snapshot; other
        # keys survive SQL-side and are never resent (kanban t_4a784ef9).
        assert patch["approved_diagram_key"] == "dk-1"
        assert patch["human_review_decision"] == "approved"
        assert "progress" not in patch

    @pytest.mark.parametrize(
        "existing",
        [None, "", "not-json", [], 7, {"nested": {"deep": True}}],
        ids=["none", "empty-str", "bad-json", "list", "int", "dict"],
    )
    async def test_odd_metadata_values_do_not_break_the_approve(self, existing):
        job = dict(BASE_JOB, metadata=existing)
        with stubbed_approve_deps(job) as deps:
            response = await post_approve(action="approve")

        patch = written_payload(deps)
        assert patch["human_review_decision"] == "approved"
        if isinstance(existing, dict):
            # nested content survives SQL-side; the patch never resends it
            assert "nested" not in patch
        deps.celery_task.delay.assert_called_once()
        assert response["success"] is True

    async def test_missing_metadata_column_starts_from_empty_dict(self):
        job = {k: v for k, v in BASE_JOB.items() if k != "metadata"}
        with stubbed_approve_deps(job) as deps:
            await post_approve()

        patch = written_payload(deps)
        assert sorted(patch) == sorted(APPROVED_DECISION_KEYS)

    async def test_unknown_action_is_recorded_verbatim(self):
        with stubbed_approve_deps(dict(BASE_JOB, metadata={})) as deps:
            await post_approve(action="approve-with-comments")
        assert written_payload(deps)["human_review_action"] == (
            "approve-with-comments"
        )

    async def test_no_job_row_means_no_write_and_no_dispatch(self):
        with stubbed_approve_deps(None) as deps:
            response = await post_approve()

        deps.provider.merge_generation_job_metadata.assert_not_awaited()
        deps.celery_task.delay.assert_not_called()
        assert response["success"] is True

    async def test_transition_to_coding_still_requested(self):
        with stubbed_approve_deps(dict(BASE_JOB, metadata={})) as deps:
            await post_approve(comment="looks great")

        kwargs = deps.session_manager.transition_session.await_args.kwargs
        assert kwargs["session_id"] == JOB_ID
        assert kwargs["reason"].startswith("Approved:")
        assert "looks great" in kwargs["reason"]


# ============================================================================
# The two halves meet: what the router writes is what the worker honours
# ============================================================================


async def test_route_written_metadata_drives_the_workers_skip_decision():
    """Round-trip proof of the wiring (still fully mocked)."""
    job = dict(BASE_JOB, metadata={"foo": 1})
    with stubbed_approve_deps(job) as deps:
        await post_approve()
    written = written_payload(deps)

    # Emulate the SQL-side merge landing: row = pre-existing + patch. Feed
    # exactly what the DB row now holds back into the worker's decision.
    row_metadata = {"foo": 1}
    row_metadata.update(written)
    skip, spec = celery_worker.normalize_skip_clarify(
        {"id": JOB_ID, "refined_spec": None, "metadata": row_metadata}
    )
    assert skip is True
    assert spec is None
