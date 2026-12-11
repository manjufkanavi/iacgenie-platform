# SPDX-License-Identifier: MPL-2.0
"""T3 — diagram task wiring: sidecar client, Celery task, event, approve stamp,
re-export endpoint, and the clarify trigger.

Everything is mocked: no live DB, Redis, broker, MinIO or HTTP. Style copied
from ``tests/unit/test_approve_skip_clarify_wiring.py`` (asyncio_mode=auto,
unittest.mock, ExitStack stub helpers, direct function invocation).

Covers plan items (a)-(f):
  (a) pure helpers in services.diagram_sidecar (prompt bound, SSE parsing);
  (b) generate_diagram_task happy path (MinIO key + metadata stamp + broadcast);
  (c) failure paths — never raises, stamps diagram_status=error;
  (d) approve route snapshots approved_diagram_key (read-modify-write);
  (e) POST /{session_id}/diagram/re-export endpoint contract;
  (f) _node_clarify enqueues the task; enqueue failure never breaks clarify.
"""

import contextlib
import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Dict, Iterator, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import celery_worker
import routers.workflow as workflow_router
from services import diagram_sidecar

SID = "diag-sess-t3"
USER_ID = "user-diag-t3"
DIAGRAM_XML = "<mxGraphModel><root><mxCell id='0'/></root></mxGraphModel>"
ARTIFACT_KEY = f"artifacts/diagrams/{SID}/design.drawio"
OBJECT_NAME = f"diagrams/{SID}/design.drawio"


# ============================================================================
# (a) Pure helpers — services/diagram_sidecar.py
# ============================================================================


class TestBuildDiagramPrompt:
    def test_dict_spec_is_serialised_and_instructions_present(self):
        prompt = diagram_sidecar.build_diagram_prompt({"stack": "vpc", "nats": True})
        assert '"stack": "vpc"' in prompt or '"stack":"vpc"' in prompt
        # AWS-official-icons instruction + single consolidated mxGraphModel.
        assert "official AWS" in prompt
        assert "mxGraphModel" in prompt
        assert "display_diagram" in prompt

    def test_string_spec_used_as_is(self):
        prompt = diagram_sidecar.build_diagram_prompt("Provision a VPC.")
        assert "Provision a VPC." in prompt

    def test_prompt_bounded_at_prompt_max_chars(self):
        huge = {"blob": "x" * (diagram_sidecar.PROMPT_MAX_CHARS * 2)}
        prompt = diagram_sidecar.build_diagram_prompt(huge)
        # The fixed instruction wrapper is a few hundred chars; the spec part
        # itself is capped at PROMPT_MAX_CHARS (incl. truncation marker).
        assert len(prompt) < diagram_sidecar.PROMPT_MAX_CHARS + 1_000
        assert "[truncated]" in prompt
        assert "x" * diagram_sidecar.PROMPT_MAX_CHARS not in prompt

    def test_junk_spec_does_not_crash(self):
        prompt = diagram_sidecar.build_diagram_prompt(object())
        assert "Infrastructure specification:" in prompt


def sse_line(payload: Any) -> str:
    if payload == "[DONE]":
        return "data: [DONE]"
    return f"data: {json.dumps(payload)}"


class TestParseDisplayDiagramXml:
    def test_tool_input_available_part_extracts_xml(self):
        body = "\n".join(
            [
                sse_line({"type": "text-start", "id": "t1"}),
                sse_line(
                    {
                        "type": "tool-input-available",
                        "toolCallId": "c1",
                        "toolName": "display_diagram",
                        "input": {"xml": DIAGRAM_XML},
                    }
                ),
                sse_line("[DONE]"),
            ]
        )
        assert diagram_sidecar.parse_display_diagram_xml(body) == DIAGRAM_XML

    def test_tool_call_variant_and_args_key_accepted(self):
        body = sse_line(
            {
                "type": "tool-call",
                "tool_name": "display_diagram",
                "args": {"xml": DIAGRAM_XML},
            }
        )
        assert diagram_sidecar.parse_display_diagram_xml(body) == DIAGRAM_XML

    def test_unrelated_tools_are_ignored(self):
        body = "\n".join(
            [
                sse_line(
                    {
                        "type": "tool-input-available",
                        "toolName": "fetch_cost_estimate",
                        "input": {"q": "pricing"},
                    }
                ),
                sse_line("[DONE]"),
            ]
        )
        assert diagram_sidecar.parse_display_diagram_xml(body) is None

    def test_done_and_malformed_lines_are_skipped(self):
        body = "\n".join(
            [
                "data: [DONE]",
                "data: {not-json",
                "",
                ": keep-alive comment",
                sse_line(
                    {
                        "type": "tool-input-available",
                        "toolName": "display_diagram",
                        "input": {"xml": DIAGRAM_XML},
                    }
                ),
            ]
        )
        assert diagram_sidecar.parse_display_diagram_xml(body) == DIAGRAM_XML

    def test_missing_diagram_returns_none(self):
        assert diagram_sidecar.parse_display_diagram_xml("") is None
        assert diagram_sidecar.parse_display_diagram_xml("data: [DONE]") is None
        assert (
            diagram_sidecar.parse_display_diagram_xml(
                sse_line({"type": "text-delta", "delta": "hello"})
            )
            is None
        )

    def test_substring_fallback_on_drifted_payload(self):
        """A format the structured parser does not recognise still yields xml."""
        # Hand-built drifted line: unknown part type; structured parse finds
        # nothing, the raw-substring fallback must rescue the xml.
        drifted_line = (
            'data: {"type":"some-future-drift-part",'
            '"nested":{"payload":{"xml":"<mxGraphModel><root/></mxGraphModel>"}}}'
        )
        out = diagram_sidecar.parse_display_diagram_xml(drifted_line)
        assert out is not None
        assert out == "<mxGraphModel><root/></mxGraphModel>"

    def test_substring_fallback_unescapes_json_strings(self):
        """Escaped quotes inside the captured xml are JSON-unescaped."""
        esc = chr(92) + chr(34)  # a JSON-escaped double quote
        drifted_line = (
            'data: {"weird":1,"xml":"<m ' + esc + 'q' + esc + '/>"}'
        )
        out = diagram_sidecar.parse_display_diagram_xml(drifted_line)
        assert out is not None
        assert out == '<m "q"/>'



class TestDiagrammerUrl:
    def test_env_override_and_default(self, monkeypatch):
        monkeypatch.delenv("DIAGRAMMER_URL", raising=False)
        assert diagram_sidecar.diagrammer_url() == (
            diagram_sidecar.DEFAULT_DIAGRAMMER_URL
        )
        monkeypatch.setenv("DIAGRAMMER_URL", "http://example.test:9999/")
        assert diagram_sidecar.diagrammer_url() == "http://example.test:9999"


# ============================================================================
# (b)/(c) The Celery task — celery_worker.generate_diagram_task
# ============================================================================


@contextlib.contextmanager
def stubbed_diagram_deps(job_record: Optional[Dict[str, Any]] = None) -> Iterator[SimpleNamespace]:
    """Run the shipped task body with everything external mocked out."""
    provider = MagicMock(name="db_provider")
    provider._is_initialized = True
    provider.get_generation_job = AsyncMock(return_value=job_record)
    provider.update_generation_job = AsyncMock(return_value=True)

    minio = MagicMock(name="minio_client")
    minio.upload_artifact = AsyncMock(return_value=ARTIFACT_KEY)

    redis_cls = MagicMock(name="RedisClient")
    bc_cls = MagicMock(name="EventBroadcastService")

    patches = [
        patch("app_factory.db_provider", provider),
        patch("modules.artifact_store.minio_client.minio_client", minio),
        patch("modules.workflow_engine.redis_client.RedisClient", redis_cls),
        patch(
            "modules.workflow_engine.event_broadcast.EventBroadcastService", bc_cls
        ),
    ]
    with contextlib.ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        yield SimpleNamespace(
            provider=provider,
            minio=minio,
            broadcast=bc_cls.return_value,
        )


def written_metadata(deps: SimpleNamespace) -> Dict[str, Any]:
    args, _kwargs = deps.provider.update_generation_job.await_args
    assert args[0] == SID
    return args[1]["metadata"]


def run_diagram_task(**overrides: Any) -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {"session_id": SID, "refined_spec": {"stack": "vpc"}}
    kwargs.update(overrides)
    return celery_worker.generate_diagram_task.run(**kwargs)


class TestGenerateDiagramTaskHappyPath:
    def test_success_stores_minio_object_stamps_metadata_and_broadcasts(self):
        job = {"id": SID, "refined_spec": None, "metadata": {"foo": 1}}
        with stubbed_diagram_deps(job) as deps:
            with patch.object(
                diagram_sidecar,
                "request_diagram",
                MagicMock(return_value=DIAGRAM_XML),
            ) as rd:
                result = run_diagram_task()

        assert result == {
            "status": "success",
            "session_id": SID,
            "artifact_key": ARTIFACT_KEY,
        }
        # Sidecar was asked with a prompt built from the payload spec.
        prompt_arg = rd.call_args.args[0]
        assert '"stack": "vpc"' in prompt_arg or '"stack":"vpc"' in prompt_arg

        # MinIO object: fixed key, application/xml, raw XML bytes.
        upload_kwargs = deps.minio.upload_artifact.await_args.kwargs
        from config.storage_config import storage_config

        assert upload_kwargs["bucket_name"] == storage_config.MINIO_ARTIFACTS_BUCKET
        assert upload_kwargs["object_name"] == OBJECT_NAME
        assert upload_kwargs["content_type"] == "application/xml"
        assert upload_kwargs["data"] == DIAGRAM_XML.encode("utf-8")

        # Metadata stamp: read-modify-write preserves prior keys.
        metadata = written_metadata(deps)
        assert metadata["foo"] == 1
        assert metadata["diagram_status"] == "ready"
        assert metadata["diagram_artifact_key"] == ARTIFACT_KEY
        stamp = datetime.fromisoformat(metadata["diagram_generated_at"])
        assert stamp.tzinfo is not None, "diagram_generated_at must be tz-aware UTC"
        assert "diagram_error" not in metadata

        # WS event fired.
        deps.broadcast.broadcast_diagram_ready.assert_called_once()
        call = deps.broadcast.broadcast_diagram_ready.call_args
        assert call.args[0] == SID
        assert call.kwargs["status"] == "ready"
        assert call.kwargs["artifact_key"] == ARTIFACT_KEY

    def test_ready_stamp_pops_previous_diagram_error(self):
        job = {
            "id": SID,
            "refined_spec": None,
            "metadata": {"diagram_status": "error", "diagram_error": "old boom"},
        }
        with stubbed_diagram_deps(job) as deps:
            with patch.object(
                diagram_sidecar, "request_diagram", MagicMock(return_value=DIAGRAM_XML)
            ):
                run_diagram_task()
        metadata = written_metadata(deps)
        assert "diagram_error" not in metadata
        assert metadata["diagram_status"] == "ready"

    def test_payload_spec_absent_falls_back_to_job_row(self):
        job = {"id": SID, "refined_spec": '{"stack": "eks"}', "metadata": None}
        with stubbed_diagram_deps(job) as deps:
            with patch.object(
                diagram_sidecar, "request_diagram", MagicMock(return_value=DIAGRAM_XML)
            ) as rd:
                result = run_diagram_task(refined_spec=None)
        assert result["status"] == "success"
        assert '"stack": "eks"' in rd.call_args.args[0] or '"stack":"eks"' in (
            rd.call_args.args[0]
        )


class TestGenerateDiagramTaskFailurePaths:
    """HARD CONTRACT: a dead sidecar must NEVER raise out of the task."""

    @contextlib.contextmanager
    def exhausted_retries(self) -> Iterator[None]:
        task = celery_worker.generate_diagram_task
        # Push a request context that already burned every retry.
        task.push_request(retries=task.max_retries)
        try:
            yield
        finally:
            task.pop_request()

    def test_connect_error_exhausts_retries_then_degrades(self):
        job = {"id": SID, "refined_spec": {"stack": "vpc"}, "metadata": {}}
        with stubbed_diagram_deps(job) as deps:
            with patch.object(
                diagram_sidecar,
                "request_diagram",
                MagicMock(side_effect=httpx.ConnectError("sidecar down")),
            ):
                with self.exhausted_retries():
                    result = run_diagram_task()
        # Never raised; returned an error result.
        assert result["status"] == "error"
        metadata = written_metadata(deps)
        assert metadata["diagram_status"] == "error"
        assert "diagrammer unreachable" in metadata["diagram_error"]
        call = deps.broadcast.broadcast_diagram_ready.call_args
        assert call.kwargs["status"] == "error"
        # No artifact was uploaded.
        deps.minio.upload_artifact.assert_not_awaited()

    def test_transport_timeout_also_degrades(self):
        job = {"id": SID, "refined_spec": {"stack": "vpc"}, "metadata": {}}
        with stubbed_diagram_deps(job) as deps:
            with patch.object(
                diagram_sidecar,
                "request_diagram",
                MagicMock(side_effect=httpx.ReadTimeout("slow")),
            ):
                with self.exhausted_retries():
                    result = run_diagram_task()
        assert result["status"] == "error"
        assert written_metadata(deps)["diagram_status"] == "error"

    def test_none_result_degrades(self):
        job = {"id": SID, "refined_spec": {"stack": "vpc"}, "metadata": {}}
        with stubbed_diagram_deps(job) as deps:
            with patch.object(
                diagram_sidecar, "request_diagram", MagicMock(return_value=None)
            ):
                result = run_diagram_task()
        assert result["status"] == "error"
        metadata = written_metadata(deps)
        assert metadata["diagram_status"] == "error"
        assert "no diagram" in metadata["diagram_error"]
        deps.broadcast.broadcast_diagram_ready.assert_called_once()
        assert (
            deps.broadcast.broadcast_diagram_ready.call_args.kwargs["status"]
            == "error"
        )

    def test_empty_spec_everywhere_stamps_error_without_crash(self):
        with stubbed_diagram_deps(None) as deps:
            result = run_diagram_task(refined_spec=None)
        assert result["status"] == "error"
        metadata = written_metadata(deps)
        assert metadata["diagram_status"] == "error"
        assert metadata["diagram_error"] == "no refined_spec available"
        deps.minio.upload_artifact.assert_not_awaited()

    def test_upload_failure_degrades(self):
        job = {"id": SID, "refined_spec": {"stack": "vpc"}, "metadata": {}}
        with stubbed_diagram_deps(job) as deps:
            deps.minio.upload_artifact = AsyncMock(
                side_effect=RuntimeError("minio exploded")
            )
            with patch.object(
                diagram_sidecar, "request_diagram", MagicMock(return_value=DIAGRAM_XML)
            ):
                result = run_diagram_task()
        assert result["status"] == "error"
        assert written_metadata(deps)["diagram_status"] == "error"


# ============================================================================
# (d) Approve-route stamping — approved_diagram_key snapshot
# ============================================================================


class FakeSession:
    user_id = USER_ID

    def to_dict(self) -> Dict[str, Any]:
        return {"id": SID, "state": "CODING", "user_id": USER_ID}


@contextlib.contextmanager
def stubbed_approve_deps(job: Any) -> Iterator[SimpleNamespace]:
    provider = MagicMock(name="db_provider")
    provider.get_generation_job = AsyncMock(return_value=job)
    provider.update_generation_job = AsyncMock(return_value=True)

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
        yield SimpleNamespace(provider=provider, celery_task=celery_task)


BASE_JOB = {
    "id": SID,
    "prompt": "Provision a VPC with Terraform",
    "model": "claude-sonnet-4",
    "provider": "anthropic",
    "project_id": "proj-diag-t3",
    "model_config_id": "mc-1",
}


async def post_approve() -> Dict[str, Any]:
    return await workflow_router.approve_review(
        session_id=SID,
        request=MagicMock(name="request"),
        body=workflow_router.HumanReviewResponse(action="approve", comment="LGTM"),
        user={"uid": USER_ID},
    )


class TestApproveDiagramStamping:
    async def test_diagram_key_is_snapshotted_on_approval(self):
        job = dict(
            BASE_JOB,
            metadata={"diagram_artifact_key": ARTIFACT_KEY, "diagram_status": "ready"},
        )
        with stubbed_approve_deps(job) as deps:
            response = await post_approve()
        args, _kwargs = deps.provider.update_generation_job.await_args
        metadata = args[1]["metadata"]
        assert metadata["approved_diagram_key"] == ARTIFACT_KEY
        assert metadata["diagram_artifact_key"] == ARTIFACT_KEY
        assert metadata["human_review_decision"] == "approved"
        assert response["success"] is True

    async def test_no_diagram_key_means_no_approved_key(self):
        job = dict(BASE_JOB, metadata={"foo": 1})
        with stubbed_approve_deps(job) as deps:
            await post_approve()
        args, _kwargs = deps.provider.update_generation_job.await_args
        metadata = args[1]["metadata"]
        assert "approved_diagram_key" not in metadata
        # Read-modify-write contract: pre-existing keys survive untouched.
        assert metadata["foo"] == 1

    async def test_original_metadata_object_not_mutated(self):
        original = {"diagram_artifact_key": ARTIFACT_KEY}
        job = dict(BASE_JOB, metadata=original)
        with stubbed_approve_deps(job):
            await post_approve()
        assert original == {"diagram_artifact_key": ARTIFACT_KEY}


# ============================================================================
# (e) Re-export endpoint — POST /{session_id}/diagram/re-export
# ============================================================================


@contextlib.contextmanager
def stubbed_reexport_deps(
    job: Optional[Dict[str, Any]] = None, owner_id: str = USER_ID
) -> Iterator[SimpleNamespace]:
    session = FakeSession()
    session.user_id = owner_id

    provider = MagicMock(name="db_provider")
    provider.get_generation_job = AsyncMock(return_value=job)
    provider.update_generation_job = AsyncMock(return_value=True)

    minio = MagicMock(name="minio_client")
    minio.upload_artifact = AsyncMock(return_value=ARTIFACT_KEY)

    global_broadcast = MagicMock(name="global_broadcast")

    session_manager = MagicMock(name="session_manager")
    session_manager.get_session = AsyncMock(return_value=session)

    with contextlib.ExitStack() as stack:
        stack.enter_context(
            patch.object(workflow_router, "session_manager", session_manager)
        )
        stack.enter_context(patch("app_factory.db_provider", provider))
        stack.enter_context(
            patch("modules.artifact_store.minio_client.minio_client", minio)
        )
        stack.enter_context(patch("main.global_broadcast", global_broadcast))
        yield SimpleNamespace(
            provider=provider,
            minio=minio,
            global_broadcast=global_broadcast,
        )


async def post_reexport(xml: str = DIAGRAM_XML) -> Dict[str, Any]:
    return await workflow_router.reexport_diagram(
        session_id=SID,
        body=workflow_router.DiagramReexportRequest(xml=xml),
        user={"uid": USER_ID},
    )


class TestReexportEndpoint:
    async def test_owner_upload_stamps_and_broadcasts(self):
        job = {"id": SID, "metadata": {"foo": 1}}
        with stubbed_reexport_deps(job) as deps:
            response = await post_reexport()
        assert response["success"] is True
        assert response["message"] == "Diagram re-exported"
        assert response["data"]["artifact_key"] == ARTIFACT_KEY

        kwargs = deps.minio.upload_artifact.await_args.kwargs
        from config.storage_config import storage_config

        assert kwargs["bucket_name"] == storage_config.MINIO_ARTIFACTS_BUCKET
        assert kwargs["object_name"] == OBJECT_NAME
        assert kwargs["content_type"] == "application/xml"
        assert kwargs["data"] == DIAGRAM_XML.encode("utf-8")

        args, _kw = deps.provider.update_generation_job.await_args
        metadata = args[1]["metadata"]
        assert metadata["foo"] == 1  # read-modify-write preserved
        assert metadata["diagram_artifact_key"] == ARTIFACT_KEY
        assert metadata["diagram_status"] == "ready"
        stamp = datetime.fromisoformat(metadata["diagram_generated_at"])
        assert stamp.tzinfo is not None

        deps.global_broadcast.broadcast_diagram_ready.assert_called_once()
        call = deps.global_broadcast.broadcast_diagram_ready.call_args
        assert call.args[0] == SID
        assert call.kwargs["status"] == "ready"
        assert call.kwargs["artifact_key"] == ARTIFACT_KEY

    async def test_non_owner_gets_403(self):
        with stubbed_reexport_deps(owner_id="someone-else"):
            with pytest.raises(Exception) as excinfo:
                await post_reexport()
        from fastapi import HTTPException

        assert isinstance(excinfo.value, HTTPException)
        assert excinfo.value.status_code == 403

    async def test_empty_xml_gets_400(self):
        with stubbed_reexport_deps({"id": SID, "metadata": {}}):
            with pytest.raises(Exception) as excinfo:
                await post_reexport(xml="   ")
        from fastapi import HTTPException

        assert isinstance(excinfo.value, HTTPException)
        assert excinfo.value.status_code == 400

    async def test_oversized_xml_gets_400(self):
        from config.storage_config import storage_config

        with stubbed_reexport_deps({"id": SID, "metadata": {}}):
            with pytest.raises(Exception) as excinfo:
                await post_reexport(xml="x" * (storage_config.ARTIFACT_MAX_SIZE + 1))
        from fastapi import HTTPException

        assert isinstance(excinfo.value, HTTPException)
        assert excinfo.value.status_code == 400

    async def test_metadata_write_failure_does_not_abort_export(self):
        provider_fails = RuntimeError("db down")
        with stubbed_reexport_deps({"id": SID, "metadata": {}}) as deps:
            deps.provider.update_generation_job = AsyncMock(
                side_effect=provider_fails
            )
            response = await post_reexport()
        assert response["success"] is True


# ============================================================================
# (f) Trigger wiring — _node_clarify enqueues generate_diagram_task
# ============================================================================


class FakeClarifyAgent:
    """Success result carrying a refined spec."""

    last_instance: Optional["FakeClarifyAgent"] = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        FakeClarifyAgent.last_instance = self

    async def initialize(self, acs: Any, model_config: Any = None) -> None:
        return None

    async def execute(self) -> Dict[str, Any]:
        return {"success": True, "result": {"refined_spec": {"stack": "vpc"}}}

    async def cleanup(self) -> None:
        return None


def clarify_state() -> Dict[str, Any]:
    # A real api_key short-circuits the model-config DB lookup.
    return {
        "id": SID,
        "prompt": "Provision a VPC",
        "user_id": USER_ID,
        "metadata": {"model_config": {"api_key": "sk-real-key"}},
    }


class TestClarifyTrigger:
    async def test_clarify_enqueues_diagram_task_with_spec(self, monkeypatch):
        import modules.workflow_engine.orchestrator as orchestrator_module

        monkeypatch.setattr(orchestrator_module, "ClarifyAgent", FakeClarifyAgent)
        delay_mock = MagicMock(name="generate_diagram_task.delay")
        monkeypatch.setattr(
            celery_worker.generate_diagram_task, "delay", delay_mock
        )

        update = await orchestrator_module._node_clarify(clarify_state())

        from modules.workflow_engine.state_machine import SessionState

        assert update["status"] == SessionState.HUMAN_REVIEW.value
        delay_mock.assert_called_once_with(
            session_id=SID, refined_spec={"stack": "vpc"}
        )

    async def test_enqueue_failure_never_breaks_clarify(self, monkeypatch):
        import modules.workflow_engine.orchestrator as orchestrator_module

        monkeypatch.setattr(orchestrator_module, "ClarifyAgent", FakeClarifyAgent)
        delay_mock = MagicMock(name="generate_diagram_task.delay")
        delay_mock.side_effect = RuntimeError("broker down")
        monkeypatch.setattr(
            celery_worker.generate_diagram_task, "delay", delay_mock
        )

        update = await orchestrator_module._node_clarify(clarify_state())

        from modules.workflow_engine.state_machine import SessionState

        # The node still returns its HUMAN_REVIEW update, spec intact.
        assert update["status"] == SessionState.HUMAN_REVIEW.value
        assert update["metadata"]["refined_spec"] == {"stack": "vpc"}
