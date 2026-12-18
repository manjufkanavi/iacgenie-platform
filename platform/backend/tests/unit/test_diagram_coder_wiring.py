# SPDX-License-Identifier: MPL-2.0
"""T5 — approved-diagram injection into the coder prompt: loader, block
formatter, node wiring, executor prompt assembly, and the pool whitelist.

Style copied from ``tests/unit/test_diagram_task_wiring.py`` (asyncio_mode=auto,
unittest.mock, ExitStack stub helpers, direct function invocation). Offline
discipline: no DB, Redis, broker, MinIO or HTTP anywhere.

Covers plan sections (a)-(d):
  (a) extract_architecture_summary — pure extractor over the real fixture,
      normalized documents, HTML labels, garbage input, dedupe, caps;
  (b) load_approved_diagram_context — job-row read path, metadata fast path,
      fixed-path fallback, coercion, never raises;
  (c) _node_coding — context["approved_diagram"] injection + regression pin
      on the existing context keys; loader failure never breaks coding;
  (d) executor prompt assembly — direct executor + process pool append the
      diagram section (with header-absent CONTROL cases) and the
      AgentExecutor whitelist pins approved_diagram through while keeping
      model_config (secrets) out of the queued task_data.
"""

import asyncio
import contextlib
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # platform/backend

from modules.workflow_engine import orchestrator
from modules.workflow_engine.state_machine import SessionState
from services import diagram_context, diagram_render

SID = "diag-sess-t5"
ARTIFACT_KEY = f"artifacts/diagrams/{SID}/design.drawio"
OBJECT_NAME = f"diagrams/{SID}/design.drawio"
MARKER = "DIAGRAM-BLOCK-MARKER"

FIXTURE_PATH = (
    Path(__file__).resolve().parents[1] / "fixtures" / "diagram" /
    "real_sample_fragment.xml"
)
FIXTURE_XML = FIXTURE_PATH.read_text(encoding="utf-8")


# ============================================================================
# (a) Pure extractor — TestExtractArchitectureSummary
# ============================================================================


class TestExtractArchitectureSummary:
    def test_fixture_labels_and_connections(self) -> None:
        summary = diagram_context.extract_architecture_summary(FIXTURE_XML)
        for label in ("Internet", "VPC 10.0.0.0/16", "EC2 Instance A"):
            assert label in summary
        assert "Internet -> Internet Gateway" in summary
        assert "Internet Gateway -> VPC 10.0.0.0/16: HTTPS" in summary
        assert "EC2 Instance A -> NAT Gateway" in summary

    def test_normalized_full_document_same_content(self) -> None:
        document = diagram_render.normalize_drawio_document(FIXTURE_XML)
        summary = diagram_context.extract_architecture_summary(document)
        for label in ("Internet", "VPC 10.0.0.0/16", "EC2 Instance A"):
            assert label in summary
        assert "Internet Gateway -> VPC 10.0.0.0/16: HTTPS" in summary

    def test_html_label_sanitized_to_single_line(self) -> None:
        xml = (
            '<root><mxCell id="alb" value="&lt;div&gt;&lt;b&gt;ALB&lt;/b&gt;'
            '&lt;br&gt;layer 7&lt;/div&gt;" vertex="1" parent="1"/></root>'
        )
        summary = diagram_context.extract_architecture_summary(xml)
        assert "ALB layer 7" in summary
        item_lines = [ln for ln in summary.splitlines() if "ALB" in ln]
        assert len(item_lines) == 1
        assert "<" not in item_lines[0] and ">" not in item_lines[0].replace("->", "")

    def test_garbage_input_returns_empty(self) -> None:
        assert diagram_context.extract_architecture_summary("<<<not xml>>>") == ""
        assert diagram_context.extract_architecture_summary("") == ""

    def test_duplicate_labels_deduped(self) -> None:
        xml = (
            '<root><mxCell id="a" value="Gateway"/>'
            '<mxCell id="b" value="Gateway"/>'
            '<mxCell id="c" value="Router"/></root>'
        )
        summary = diagram_context.extract_architecture_summary(xml)
        assert summary.count("- Gateway") == 1
        assert "- Router" in summary

    def test_oversized_doc_truncated_within_bound(self) -> None:
        cells = [f'<mxCell id="v{i}" value="Component-{i}"/> '
                 for i in range(200)]
        edges = [f'<mxCell id="e{i}" source="v{i}" target="v{i + 1}"/>'
                 for i in range(199)]
        xml = "<root>" + " ".join(cells + edges) + "</root>"
        summary = diagram_context.extract_architecture_summary(xml)
        slack = len(diagram_context.TRUNCATION_MARKER) + 10
        assert len(summary) <= diagram_context.SUMMARY_MAX_CHARS + slack
        assert diagram_context.TRUNCATION_MARKER in summary


# ============================================================================
# (b) Async loader — TestLoadApprovedDiagramContext
# ============================================================================


@contextlib.contextmanager
def stubbed_loader_deps(job_record: Any = None) -> Iterator[SimpleNamespace]:
    """Patch the lazy-import sources exactly like T3's stubbed_diagram_deps."""
    provider = MagicMock(name="db_provider")
    provider._is_initialized = True
    provider.get_generation_job = AsyncMock(return_value=job_record)

    minio = MagicMock(name="minio_client")
    minio.download_artifact = AsyncMock(return_value=FIXTURE_XML.encode())

    with contextlib.ExitStack() as stack:
        stack.enter_context(patch("app_factory.db_provider", provider))
        stack.enter_context(patch(
            "modules.artifact_store.minio_client.minio_client", minio
        ))
        yield SimpleNamespace(provider=provider, minio=minio)


class TestLoadApprovedDiagramContext:
    async def test_job_row_key_downloads_and_formats_block(self) -> None:
        job = {"metadata": {"approved_diagram_key": ARTIFACT_KEY}}
        with stubbed_loader_deps(job) as deps:
            block = await diagram_context.load_approved_diagram_context(SID)
        assert block is not None
        assert "### Approved architecture summary" in block
        assert "Internet" in block
        assert "```xml" in block
        args, kwargs = deps.minio.download_artifact.await_args
        assert kwargs.get("bucket_name") == args[0] if args else True
        assert kwargs["bucket_name"] == "artifacts"
        assert kwargs["object_name"] == OBJECT_NAME

    async def test_metadata_fast_path_skips_db(self) -> None:
        with stubbed_loader_deps(None) as deps:
            block = await diagram_context.load_approved_diagram_context(
                SID, metadata={"approved_diagram_key": ARTIFACT_KEY}
            )
        assert block is not None
        deps.provider.get_generation_job.assert_not_awaited()

    async def test_no_key_anywhere_returns_none_without_download(self) -> None:
        with stubbed_loader_deps({"metadata": {}}) as deps:
            assert await diagram_context.load_approved_diagram_context(SID) is None
            assert await diagram_context.load_approved_diagram_context(
                SID, metadata={}
            ) is None
        # Job row was consulted but carried no key -> nothing to download.
        deps.minio.download_artifact.assert_not_awaited()

    async def test_missing_job_row_returns_none(self) -> None:
        with stubbed_loader_deps(None) as deps:
            assert await diagram_context.load_approved_diagram_context(SID) is None
        deps.minio.download_artifact.assert_not_awaited()

    async def test_stamped_key_failure_falls_back_to_fixed_path(self) -> None:
        job = {"metadata": {"approved_diagram_key": "wrong/bucket/key.drawio"}}
        with stubbed_loader_deps(job) as deps:
            deps.minio.download_artifact.side_effect = [
                RuntimeError("no such object"),
                FIXTURE_XML.encode(),
            ]
            block = await diagram_context.load_approved_diagram_context(SID)
        assert block is not None
        assert deps.minio.download_artifact.await_count == 2
        second = deps.minio.download_artifact.await_args_list[1]
        assert second.kwargs["bucket_name"] == "artifacts"
        assert second.kwargs["object_name"] == OBJECT_NAME

    async def test_both_downloads_fail_returns_none_never_raises(self) -> None:
        job = {"metadata": {"approved_diagram_key": ARTIFACT_KEY}}
        with stubbed_loader_deps(job) as deps:
            deps.minio.download_artifact.side_effect = RuntimeError("minio down")
            assert await diagram_context.load_approved_diagram_context(SID) is None

    async def test_db_failure_returns_none_never_raises(self) -> None:
        with stubbed_loader_deps(None) as deps:
            deps.provider.get_generation_job.side_effect = RuntimeError(
                "Database not initialized"
            )
            assert await diagram_context.load_approved_diagram_context(SID) is None

    @pytest.mark.parametrize(
        "raw",
        [
            '{"approved_diagram_key": "%s"}',  # JSON string column
        ],
    )
    async def test_metadata_column_coercion(self, raw: str) -> None:
        json_str = raw % ARTIFACT_KEY
        for column in (json_str, json_str.encode()):
            with stubbed_loader_deps({"metadata": column}) as deps:
                block = await diagram_context.load_approved_diagram_context(SID)
            assert block is not None
            deps.minio.download_artifact.assert_awaited_once()

    async def test_unparseable_xml_yields_raw_only_block(self) -> None:
        junk = b"<mxGraphModel>unclosed <<<"
        with stubbed_loader_deps({"metadata": {"approved_diagram_key": ARTIFACT_KEY}}) as deps:
            deps.minio.download_artifact.return_value = junk
            block = await diagram_context.load_approved_diagram_context(SID)
        assert block is not None
        assert "### Raw draw.io XML" in block
        assert "### Approved architecture summary" not in block


# ============================================================================
# (c) Node wiring — TestNodeCodingInjection
# ============================================================================


class FakeExecutor:
    def __init__(self, files=None):
        self.files = files if files is not None else [
            {"name": "main.tf", "content": 'resource "null_resource" "a" {}\n'}
        ]
        self.calls: List[Dict[str, Any]] = []

    async def run_agent_task(
        self, agent_type, session_id, build_id, iteration=1, context=None
    ):
        self.calls.append(
            {"session_id": session_id, "iteration": iteration, "context": context}
        )
        return {"success": True, "status": "completed", "result": {"files": self.files}}


BASE_STATE = {
    "id": SID,
    "prompt": "provision a vpc stack",
    "generated_code": "",
    "retry_count": 0,
    "metadata": {
        "provider": "aws",
        "model": "qwen-coder",
        "refined_spec": "VPC + 2 subnets",
        "model_config": {"base_url": "http://fake/v1"},
    },
}


class TestNodeCodingInjection:
    async def test_block_injected_into_coder_context(self) -> None:
        executor = FakeExecutor()
        with patch(
            "services.diagram_context.load_approved_diagram_context",
            AsyncMock(return_value="BLOCK"),
        ) as loader:
            update = await orchestrator._node_coding(dict(BASE_STATE), executor)
        loader.assert_awaited_once_with(SID, BASE_STATE["metadata"])
        ctx = executor.calls[-1]["context"]
        assert ctx["approved_diagram"] == "BLOCK"
        # Regression pin: pre-existing context keys unchanged.
        assert ctx["prompt"] == "provision a vpc stack"
        assert ctx["provider"] == "aws"
        assert ctx["model"] == "qwen-coder"
        assert ctx["refined_spec"] == "VPC + 2 subnets"
        assert ctx["model_config"] == {"base_url": "http://fake/v1"}
        assert update["status"] == SessionState.CODING.value

    async def test_loader_crash_never_breaks_coding(self) -> None:
        executor = FakeExecutor()
        with patch(
            "services.diagram_context.load_approved_diagram_context",
            AsyncMock(side_effect=RuntimeError("loader exploded")),
        ):
            update = await orchestrator._node_coding(dict(BASE_STATE), executor)
        ctx = executor.calls[-1]["context"]
        assert ctx["approved_diagram"] is None
        assert update["status"] == SessionState.CODING.value


# ============================================================================
# (d) Executor prompt assembly
# ============================================================================


CODER_BODY = 'FILE: main.tf\nresource "null_resource" "a" {}\n'


class _FakeCompletion:
    status_code = 200

    def raise_for_status(self) -> None:
        return None

    def json(self) -> Dict[str, Any]:
        return {
            "choices": [{"finish_reason": "stop", "message": {"content": CODER_BODY}}]
        }


class _CapturingHttpClient:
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


def _user_message(call: Dict[str, Any]) -> str:
    return call["payload"]["messages"][1]["content"]


class TestDirectExecutorPrompt:
    def _run(self, tmp_path, monkeypatch, extra_context: Dict[str, Any]) -> Dict[str, Any]:
        import httpx

        import celery_worker

        _CapturingHttpClient.calls.clear()
        monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
        monkeypatch.setattr(httpx, "AsyncClient", _CapturingHttpClient)

        async def _inject_tools(self: Any, agent_type: Any) -> Dict[str, Any]:
            # Endpoint satisfies _resolve_coder_llm_target's fail-loud check;
            # empty model_config keeps the residency preflight skipped.
            return {"llm_tool": {"endpoint": "http://fake.test/v1"}}

        context: Dict[str, Any] = {
            "prompt": "Provision a VPC with Terraform",
            "refined_spec": "VPC + subnet",
            "model_config": {},  # empty -> residency preflight skipped
        }
        context.update(extra_context)
        with patch("modules.agent_executor.main.AgentExecutor", MagicMock()), patch(
            "modules.agent_executor.tool_injector.ToolInjector.inject_tools",
            _inject_tools,
        ):
            executor = celery_worker._make_direct_executor()
            outcome = asyncio.run(
                executor.run_agent_task(
                    agent_type="coder",
                    session_id=SID,
                    build_id=SID,
                    context=context,
                )
            )
        assert outcome["status"] == "completed"
        assert _CapturingHttpClient.calls, "the coder call never left the process"
        return _CapturingHttpClient.calls[-1]

    def test_diagram_section_appended(self, tmp_path, monkeypatch) -> None:
        call = self._run(tmp_path, monkeypatch, {"approved_diagram": MARKER})
        content = _user_message(call)
        assert diagram_context.CODER_PROMPT_HEADER in content
        assert MARKER in content

    def test_control_without_diagram_header_absent(self, tmp_path, monkeypatch) -> None:
        call = self._run(tmp_path, monkeypatch, {})
        content = _user_message(call)
        assert diagram_context.CODER_PROMPT_HEADER not in content
        assert MARKER not in content


class TestProcessPoolCoderPrompt:
    # SYNC on purpose: _execute_coder_task calls asyncio.run internally and
    # cannot run inside an auto-mode event loop.
    def _run(self, tmp_path, extra_context: Dict[str, Any]) -> Dict[str, Any]:
        import httpx

        from modules.agent_executor.process_pool import _execute_coder_task

        _CapturingHttpClient.calls.clear()
        task_data: Dict[str, Any] = {
            "task_id": "task-t5",
            "session_id": SID,
            "context": {
                "prompt": "Provision a VPC with Terraform",
                "refined_spec": "VPC + subnet",
            },
        }
        task_data["context"].update(extra_context)
        tools = {
            "filesystem_tool": {"workspace_root": str(tmp_path)},
            "llm_tool": {"endpoint": "http://fake.test/v1"},
        }
        with patch("httpx.AsyncClient", _CapturingHttpClient):
            result = _execute_coder_task(task_data, tools)
        assert result["status"] == "completed"
        assert _CapturingHttpClient.calls, "the coder call never left the process"
        return _CapturingHttpClient.calls[-1]

    def test_diagram_section_appended(self, tmp_path) -> None:
        call = self._run(tmp_path, {"approved_diagram": MARKER})
        content = _user_message(call)
        assert diagram_context.CODER_PROMPT_HEADER in content
        assert MARKER in content
        assert (tmp_path / "main.tf").exists()

    def test_control_without_diagram_header_absent(self, tmp_path) -> None:
        call = self._run(tmp_path, {})
        content = _user_message(call)
        assert diagram_context.CODER_PROMPT_HEADER not in content
        assert MARKER not in content


class TestPoolWhitelistSecretHygiene:
    async def test_approved_diagram_passes_model_config_dropped(self) -> None:
        from modules.agent_executor.main import AgentExecutor
        from modules.agent_executor.models import AgentType

        executor = AgentExecutor()
        executor.task_router.route_task = AsyncMock()
        executor.process_pool.submit_task = AsyncMock(
            return_value={"status": "queued"}
        )
        submitted: List[Dict[str, Any]] = []

        async def _capture(task_data: Dict[str, Any]) -> Dict[str, Any]:
            submitted.append(task_data)
            return {"status": "queued"}

        executor.process_pool.submit_task.side_effect = _capture
        with patch("modules.agent_executor.main.create_session_workspace"):
            await executor.submit_agent_task(
                agent_type=AgentType.CODER,
                session_id=SID,
                build_id=SID,
                context={
                    "prompt": "p",
                    "approved_diagram": "B",
                    "model_config": {"api_key": "SECRET"},
                },
            )
        assert submitted, "submit_task was never called"
        ctx = submitted[0]["context"]
        assert ctx["approved_diagram"] == "B"
        assert ctx["prompt"] == "p"
        # Secret-hygiene pin: model_config (may carry api_key) must NOT ride
        # along into the Redis-published task_data.
        assert "model_config" not in ctx


# ============================================================================
# (b2) Card P0.2 — composite-component awareness in the coder diagram block
# ============================================================================


import json as _json

P02_RESOURCES = [
    {"type": "aws_vpc", "name": "main", "count": 1, "settings": {"cidr": "10.0.0.0/16"}}
]
P02_LEGACY_SPEC = {
    "provider": "aws",
    "resources": P02_RESOURCES,
    "tags": {"ManagedBy": "agentic-loop"},
}
P02_COMPOSITE_SPEC = {
    "provider": "aws",
    "resources": P02_RESOURCES,
    "tags": {"ManagedBy": "agentic-loop"},
    "components": [
        {"id": "infra", "tool": "opentofu", "resources": P02_RESOURCES},
        {
            "id": "webcfg",
            "tool": "ansible",
            "intent": "install & enable nginx serving /var/www/index.html",
            "targets": {"from_component": "infra", "selector": "aws_instance.web"},
        },
    ],
}


class TestCompositeCoderContext:
    async def test_metadata_composite_spec_appends_component_plan(self) -> None:
        with stubbed_loader_deps(None) as deps:
            block = await diagram_context.load_approved_diagram_context(
                SID,
                metadata={
                    "approved_diagram_key": ARTIFACT_KEY,
                    "refined_spec": P02_COMPOSITE_SPEC,
                },
            )
        assert block is not None
        assert "### Approved architecture summary" in block
        assert "### Component plan (provisioning + configuration)" in block
        # both components described: infra resource type + ansible intent
        assert "aws_vpc.main" in block
        assert "install & enable nginx serving /var/www/index.html" in block
        assert "targets: from_component=infra selector=aws_instance.web" in block
        # fast path stays DB-free even with the extra spec key
        deps.provider.get_generation_job.assert_not_awaited()

    async def test_legacy_spec_block_byte_identical(self) -> None:
        expected = diagram_context.format_diagram_block(FIXTURE_XML)
        with stubbed_loader_deps(None):
            block = await diagram_context.load_approved_diagram_context(
                SID,
                metadata={
                    "approved_diagram_key": ARTIFACT_KEY,
                    "refined_spec": P02_LEGACY_SPEC,
                },
            )
        assert block == expected

    async def test_json_string_spec_parsed_and_plan_appended(self) -> None:
        with stubbed_loader_deps(None):
            block = await diagram_context.load_approved_diagram_context(
                SID,
                metadata={
                    "approved_diagram_key": ARTIFACT_KEY,
                    "refined_spec": _json.dumps(P02_COMPOSITE_SPEC),
                },
            )
        assert block is not None
        assert "### Component plan (provisioning + configuration)" in block
        assert "aws_vpc.main" in block

    async def test_job_row_refined_spec_column_consulted(self) -> None:
        job = {
            "metadata": {"approved_diagram_key": ARTIFACT_KEY},
            "refined_spec": _json.dumps(P02_COMPOSITE_SPEC),
        }
        with stubbed_loader_deps(job) as deps:
            block = await diagram_context.load_approved_diagram_context(SID)
        assert block is not None
        assert "### Component plan (provisioning + configuration)" in block
        assert "nginx" in block
        deps.provider.get_generation_job.assert_awaited_once_with(SID)

    async def test_job_row_metadata_refined_spec_fallback(self) -> None:
        job = {
            "metadata": {
                "approved_diagram_key": ARTIFACT_KEY,
                "refined_spec": P02_COMPOSITE_SPEC,
            }
        }
        with stubbed_loader_deps(job):
            block = await diagram_context.load_approved_diagram_context(SID)
        assert block is not None
        assert "### Component plan (provisioning + configuration)" in block

    async def test_composite_without_diagram_key_still_none(self) -> None:
        job = {"metadata": {}, "refined_spec": P02_COMPOSITE_SPEC}
        with stubbed_loader_deps(job) as deps:
            assert await diagram_context.load_approved_diagram_context(SID) is None
            assert await diagram_context.load_approved_diagram_context(
                SID, metadata={"refined_spec": P02_COMPOSITE_SPEC}
            ) is None
        deps.minio.download_artifact.assert_not_awaited()

    async def test_junk_spec_in_metadata_degrades_to_plain_block(self) -> None:
        expected = diagram_context.format_diagram_block(FIXTURE_XML)
        for junk in ("not json at all", 42, ["x"], b"\xff\xfe broken"):
            with stubbed_loader_deps(None):
                block = await diagram_context.load_approved_diagram_context(
                    SID,
                    metadata={"approved_diagram_key": ARTIFACT_KEY, "refined_spec": junk},
                )
            assert block == expected
