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
  (g) POST /api/clarify/answer (primary chat path) enqueues the task;
      broker failure degrades gracefully; services.diagram_trigger units.
"""

import contextlib
import json
import logging
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import celery_worker
import routers.workflow as workflow_router
from services import diagram_render, diagram_sidecar

SID = "diag-sess-t3"
USER_ID = "user-diag-t3"
DIAGRAM_XML = "<mxGraphModel><root><mxCell id='0'/></root></mxGraphModel>"
ARTIFACT_KEY = f"artifacts/diagrams/{SID}/design.drawio"
SVG_KEY = f"artifacts/diagrams/{SID}/design.svg"
OBJECT_NAME = f"diagrams/{SID}/design.drawio"
SVG_OBJECT_NAME = f"diagrams/{SID}/design.svg"

# Real fragment captured from the live sidecar (2 mxStyle defs + 12 mxCells).
FIXTURE_PATH = (
    Path(__file__).resolve().parents[1] / "fixtures" / "diagram" /
    "real_sample_fragment.xml"
)
FIXTURE_XML = FIXTURE_PATH.read_text(encoding="utf-8")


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
        # The fixed instruction wrapper carries the AWS icon style guide
        # plus the mandatory CONNECTION AND LABEL rules (~4.1k chars:
        # canonical resourceIcon template, tile colors, valid service
        # names, edge template); the spec part itself is capped at
        # PROMPT_MAX_CHARS (incl. truncation marker). Bound = cap +
        # wrapper headroom.
        assert len(prompt) < diagram_sidecar.PROMPT_MAX_CHARS + 6_000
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
# Pure render module — services/diagram_render.py
# ============================================================================


class TestNormalizeDrawioDocument:
    def test_fragment_gets_wrapped_and_named_styles_expanded(self):
        result = diagram_render.normalize_drawio_document(FIXTURE_XML)
        assert "<mxfile" in result
        assert '<mxCell id="0"' in result
        assert '<mxCell id="1" parent="0"' in result
        # The named "icon" style was expanded inline (definition contains
        # the AWS resourceIcon shape), never left as a bare reference.
        assert "shape=mxgraph.aws4.resourceIcon" in result
        assert 'style="icon;' not in result

    def test_idempotent_on_fragments_and_documents(self):
        once = diagram_render.normalize_drawio_document(FIXTURE_XML)
        assert diagram_render.normalize_drawio_document(once) == once
        # An already-complete document passes through unchanged.
        assert diagram_render.normalize_drawio_document(DIAGRAM_XML) == DIAGRAM_XML

    def test_empty_input_raises(self):
        with pytest.raises(ValueError):
            diagram_render.normalize_drawio_document("")

    def test_unparseable_fragment_raises(self):
        with pytest.raises(ValueError):
            diagram_render.normalize_drawio_document("<not xml at all")

    def test_broken_fragment_is_repaired_not_rejected(self):
        # T7 E2E drift: mxCell fragment with an unclosed tag — repair must
        # wrap it instead of raising.
        broken = (
            '<mxCell id="2" value="Lambda" style="rounded=1">'
            '<mxCell id="3" edge="1" source="2" target="4"/>'
        )
        result = diagram_render.normalize_drawio_document(broken)
        assert "<mxfile" in result
        assert 'value="Lambda"' in result
        ET.fromstring(result)  # full document parses

    def test_broken_full_document_is_repaired(self):
        broken = '<mxGraphModel><root><mxCell id="0"/><mxCell id="1"></root>'
        result = diagram_render.normalize_drawio_document(broken)
        ET.fromstring(result)  # must parse now

    def test_bare_ampersand_document_is_repaired(self):
        broken = (
            '<mxGraphModel><root>'
            '<mxCell id="1" value="Requests & Responses"/>'
            "</root></mxGraphModel>"
        )
        result = diagram_render.normalize_drawio_document(broken)
        assert "Requests &amp; Responses" in result

    def test_unrepairable_garbage_still_raises_unparseable(self):
        with pytest.raises(ValueError, match="unparseable diagram xml"):
            diagram_render.normalize_drawio_document("<mxGraphModel is not really xml")


class TestRenderSvg:
    def test_fixture_renders_parseable_preview_svg(self):
        svg = diagram_render.render_svg(FIXTURE_XML)
        assert isinstance(svg, bytes)
        root = ET.fromstring(svg)
        assert root.tag.endswith("svg")
        rects = [el for el in root.iter() if el.tag.endswith("rect")]
        assert len(rects) >= 8  # inet/igw/vpc/subnets/ec2s + background
        lines = [el for el in root.iter() if el.tag.endswith("line")]
        assert len(lines) >= 4  # the four edges
        text = svg.decode("utf-8")
        assert "EC2 Instance A" in text
        assert "VPC" in text
        assert root.get("viewBox") is not None

    def test_empty_input_raises(self):
        with pytest.raises(ValueError):
            diagram_render.render_svg("")

    def test_no_cells_renders_placeholder(self):
        svg = diagram_render.render_svg(
            "<mxGraphModel><root><mxCell id='0'/></root></mxGraphModel>"
        )
        assert b"empty diagram" in svg

    def test_output_is_deterministic(self):
        assert diagram_render.render_svg(FIXTURE_XML) == (
            diagram_render.render_svg(FIXTURE_XML)
        )


class TestRepairMxgraphXml:
    def test_unclosed_tags_are_closed(self):
        broken = '<mxCell id="2" value="Lambda"><mxCell id="3" edge="1"/>'
        fixed = diagram_render.repair_mxgraph_xml(broken)
        root = ET.fromstring("<root>" + fixed + "</root>")
        assert [c.get("id") for c in root.iter("mxCell")] == ["2", "3"]

    def test_mismatched_close_implicitly_closes_intermediates(self):
        assert diagram_render.repair_mxgraph_xml("<a><b></a>") == "<a><b></b></a>"

    def test_stray_close_tag_is_dropped(self):
        assert diagram_render.repair_mxgraph_xml("<a></b></a>") == "<a></a>"

    def test_markdown_fences_are_stripped(self):
        fixed = diagram_render.repair_mxgraph_xml("```xml\n<a><b>\n```")
        assert fixed == "<a><b></b></a>"

    def test_trailing_partial_tag_and_prose_are_dropped(self):
        assert diagram_render.repair_mxgraph_xml('<a><b/></a> Hope this helps!') == "<a><b/></a>"
        # Truncated at the final '>': the incomplete <b ...> tail is junk.
        assert diagram_render.repair_mxgraph_xml('<a><b id="x"') == "<a></a>"

    def test_leading_prose_is_dropped(self):
        assert diagram_render.repair_mxgraph_xml('Sure!\n<a><b/></a>') == "<a><b/></a>"

    def test_bare_ampersand_is_escaped(self):
        fixed = diagram_render.repair_mxgraph_xml('<a v="R&D">x & y</a>')
        root = ET.fromstring(fixed)
        assert root.get("v") == "R&D"
        assert root.text == "x & y"

    def test_existing_entities_are_not_double_escaped(self):
        doc = '<a v="A &amp; B">&#38;</a>'
        assert diagram_render.repair_mxgraph_xml(doc) == doc

    def test_quoted_gt_in_attribute_survives(self):
        doc = '<a t="x>y"><b/></a>'
        assert diagram_render.repair_mxgraph_xml(doc) == doc

    def test_wellformed_input_passes_through_unchanged(self):
        doc = '<mxGraphModel><root><mxCell id="0"/></root></mxGraphModel>'
        assert diagram_render.repair_mxgraph_xml(doc) == doc

    def test_no_xml_content_raises(self):
        with pytest.raises(ValueError):
            diagram_render.repair_mxgraph_xml("sorry, I cannot draw that")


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
    # Atomic merge stamp path (kanban t_4a784ef9) — diagram stamps go here.
    provider.merge_generation_job_metadata = AsyncMock(return_value=True)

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
    """The metadata PATCH shipped to the atomic merge call (kanban t_4a784ef9).

    The merge happens SQL-side, so the patch carries ONLY this writer's own
    keys — pre-existing row keys survive without being resent.
    """
    args, _kwargs = deps.provider.merge_generation_job_metadata.await_args
    assert args[0] == SID
    return args[1]


def written_pops(deps: SimpleNamespace) -> tuple:
    """Stale keys removed by the same atomic merge call."""
    args, _kwargs = deps.provider.merge_generation_job_metadata.await_args
    return args[2] if len(args) > 2 else ()


def run_diagram_task(**overrides: Any) -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {"session_id": SID, "refined_spec": {"stack": "vpc"}}
    kwargs.update(overrides)
    return celery_worker.generate_diagram_task.run(**kwargs)


class TestGenerateDiagramTaskHappyPath:
    def test_success_stores_minio_object_stamps_metadata_and_broadcasts(self):
        job = {"id": SID, "refined_spec": None, "metadata": {"foo": 1}}
        with stubbed_diagram_deps(job) as deps:
            deps.minio.upload_artifact = AsyncMock(
                side_effect=[ARTIFACT_KEY, SVG_KEY]
            )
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
            "svg_key": SVG_KEY,
            # Additive observability keys from the under-connected backstop
            # (DIAGRAM_XML has no cells -> 0 components / 0 edges) and from
            # the edge-overlap audit (no edges -> 0 violations).
            "edges": 0,
            "components": 0,
            "edge_violations": 0,
        }
        # Sidecar was asked with a prompt built from the payload spec.
        prompt_arg = rd.call_args.args[0]
        assert '"stack": "vpc"' in prompt_arg or '"stack":"vpc"' in prompt_arg

        # Two uploads: drawio artifact, then the SVG preview.
        calls = deps.minio.upload_artifact.await_args_list
        assert len(calls) == 2
        from config.storage_config import storage_config

        drawio_kwargs = calls[0].kwargs
        assert drawio_kwargs["bucket_name"] == (
            storage_config.MINIO_ARTIFACTS_BUCKET
        )
        assert drawio_kwargs["object_name"] == OBJECT_NAME
        assert drawio_kwargs["content_type"] == "application/xml"
        # DIAGRAM_XML is already a full mxGraphModel document, so the
        # normalizer passes it through unchanged.
        assert drawio_kwargs["data"] == DIAGRAM_XML.encode("utf-8")

        svg_kwargs = calls[1].kwargs
        assert svg_kwargs["object_name"] == SVG_OBJECT_NAME
        assert svg_kwargs["content_type"] == "image/svg+xml"
        assert isinstance(svg_kwargs["data"], bytes)
        assert svg_kwargs["data"].startswith(b"<?xml") or (
            svg_kwargs["data"].startswith(b"<svg")
        )

        # Metadata stamp: the atomic merge patch carries only this writer's
        # keys; prior keys (foo) survive SQL-side without being resent.
        metadata = written_metadata(deps)
        assert "foo" not in metadata
        assert metadata["diagram_status"] == "ready"
        assert metadata["diagram_artifact_key"] == ARTIFACT_KEY
        assert metadata["diagram_svg_key"] == SVG_KEY
        stamp = datetime.fromisoformat(metadata["diagram_generated_at"])
        assert stamp.tzinfo is not None, "diagram_generated_at must be tz-aware UTC"
        assert "diagram_error" in written_pops(deps)

        # WS event fired.
        deps.broadcast.broadcast_diagram_ready.assert_called_once()
        call = deps.broadcast.broadcast_diagram_ready.call_args
        assert call.args[0] == SID
        assert call.kwargs["status"] == "ready"
        assert call.kwargs["artifact_key"] == ARTIFACT_KEY
        assert call.kwargs["svg_key"] == SVG_KEY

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
        assert "diagram_error" in written_pops(deps)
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

    def test_error_path_pops_stale_artifact_keys(self):
        """A failed regeneration must not leave artifact keys behind —
        approve snapshots approved_diagram_key from metadata."""
        job = {
            "id": SID,
            "refined_spec": {"stack": "vpc"},
            "metadata": {
                "diagram_artifact_key": ARTIFACT_KEY,
                "diagram_svg_key": SVG_KEY,
            },
        }
        with stubbed_diagram_deps(job) as deps:
            with patch.object(
                diagram_sidecar, "request_diagram", MagicMock(return_value=None)
            ):
                result = run_diagram_task()
        assert result["status"] == "error"
        metadata = written_metadata(deps)
        assert metadata["diagram_status"] == "error"
        pops = written_pops(deps)
        assert "diagram_artifact_key" in pops
        assert "diagram_svg_key" in pops


class TestGenerateDiagramTaskContentRetry:
    """CONTENT failures (missing/malformed diagram) get one inline retry
    with a fresh sidecar request before degrading (kanban t_23bc199b)."""

    # Duplicate attribute: structurally balanced, so the repair pass cannot
    # save it — exercises the retry ladder end to end.
    UNREPAIRABLE_XML = (
        '<mxGraphModel><root><mxCell id="0"/><mxCell id="1" id="2"/>'
        "</root></mxGraphModel>"
    )

    def test_unrepairable_then_valid_succeeds_with_two_calls(self):
        job = {"id": SID, "refined_spec": {"stack": "vpc"}, "metadata": {}}
        with stubbed_diagram_deps(job) as deps:
            deps.minio.upload_artifact = AsyncMock(
                side_effect=[ARTIFACT_KEY, SVG_KEY]
            )
            with patch.object(
                diagram_sidecar,
                "request_diagram",
                MagicMock(side_effect=[self.UNREPAIRABLE_XML, DIAGRAM_XML]),
            ) as rd:
                result = run_diagram_task()
        assert result["status"] == "success"
        assert rd.call_count == 2
        metadata = written_metadata(deps)
        assert metadata["diagram_status"] == "ready"

    def test_unrepairable_twice_stamps_error_without_upload(self):
        job = {"id": SID, "refined_spec": {"stack": "vpc"}, "metadata": {}}
        with stubbed_diagram_deps(job) as deps:
            with patch.object(
                diagram_sidecar,
                "request_diagram",
                MagicMock(side_effect=[self.UNREPAIRABLE_XML, self.UNREPAIRABLE_XML]),
            ) as rd:
                result = run_diagram_task()
        assert result["status"] == "error"
        assert rd.call_count == 2
        metadata = written_metadata(deps)
        assert metadata["diagram_status"] == "error"
        assert "unparseable diagram xml" in metadata["diagram_error"]
        deps.minio.upload_artifact.assert_not_awaited()

    def test_none_then_valid_recovers(self):
        job = {"id": SID, "refined_spec": {"stack": "vpc"}, "metadata": {}}
        with stubbed_diagram_deps(job) as deps:
            deps.minio.upload_artifact = AsyncMock(
                side_effect=[ARTIFACT_KEY, SVG_KEY]
            )
            with patch.object(
                diagram_sidecar,
                "request_diagram",
                MagicMock(side_effect=[None, DIAGRAM_XML]),
            ) as rd:
                result = run_diagram_task()
        assert result["status"] == "success"
        assert rd.call_count == 2

    def test_repairable_garbage_never_hits_the_retry_ladder(self):
        """Unclosed-tag drift is FIXED by the repair pass — one call only."""
        job = {"id": SID, "refined_spec": {"stack": "vpc"}, "metadata": {}}
        broken = '<mxGraphModel><root><mxCell id="0"/><mxCell id="1">'
        with stubbed_diagram_deps(job) as deps:
            deps.minio.upload_artifact = AsyncMock(
                side_effect=[ARTIFACT_KEY, SVG_KEY]
            )
            with patch.object(
                diagram_sidecar,
                "request_diagram",
                MagicMock(return_value=broken),
            ) as rd:
                result = run_diagram_task()
        assert result["status"] == "success"
        assert rd.call_count == 1

    def test_raw_xml_is_logged_for_prompt_tuning(self, caplog):
        job = {"id": SID, "refined_spec": {"stack": "vpc"}, "metadata": {}}
        with stubbed_diagram_deps(job):
            with patch.object(
                diagram_sidecar,
                "request_diagram",
                MagicMock(return_value=None),
            ):
                with caplog.at_level(logging.WARNING):
                    run_diagram_task()
        # Card ask #4: rejected/missing output must be visible in the log.
        assert "content attempt 2/2" in caplog.text


class TestGenerateDiagramTaskSvgDegradation:
    """SVG render/upload failure degrades to drawio-only, never fails."""

    def test_render_failure_leaves_drawio_only_and_pops_stale_svg(self):
        job = {
            "id": SID,
            "refined_spec": {"stack": "vpc"},
            "metadata": {"diagram_svg_key": "artifacts/diagrams/old/design.svg"},
        }
        with stubbed_diagram_deps(job) as deps:
            with patch.object(
                diagram_sidecar, "request_diagram", MagicMock(return_value=DIAGRAM_XML)
            ):
                with patch(
                    "services.diagram_render.render_svg",
                    side_effect=RuntimeError("render boom"),
                ):
                    result = run_diagram_task()
        assert result["status"] == "success"
        assert result["svg_key"] is None
        # Exactly one upload (the drawio); the svg upload never happened.
        assert len(deps.minio.upload_artifact.await_args_list) == 1
        metadata = written_metadata(deps)
        assert metadata["diagram_status"] == "ready"
        assert metadata["diagram_artifact_key"] == ARTIFACT_KEY
        # Stale-svg guard: the old key was popped, not left dangling.
        assert "diagram_svg_key" in written_pops(deps)
        call = deps.broadcast.broadcast_diagram_ready.call_args
        assert call.kwargs["artifact_key"] == ARTIFACT_KEY
        assert "svg_key" not in call.kwargs


# ============================================================================
# (c2) Worker-process DB loop failures — the async_to_sync stale-pool mode
# ============================================================================


class TestGenerateDiagramTaskDbLoopFailures:
    """Regression for the probe-confirmed FAIL/OK/FAIL/OK pattern: in Celery
    sync-task processes every OTHER async_to_sync DB call raises
    "Future attached to a different loop". The task must (a) retry past it
    and (b) keep stamping safely even when the row read failed — since
    kanban t_4a784ef9 the stamp is an atomic SQL-side merge, so writing
    without a successful read can NEVER clobber refined_spec/
    human_review_decision (the old VFY-1.7e refuse-to-write contract)."""

    LOOP_ERROR = RuntimeError(
        "Task <Task pending ...> got Future <Future pending ...> attached "
        "to a different loop"
    )

    def test_unreadable_job_row_still_merges_stamp_safely(self):
        with stubbed_diagram_deps(None) as deps:
            deps.provider.get_generation_job = AsyncMock(
                side_effect=self.LOOP_ERROR
            )
            with patch.object(
                diagram_sidecar, "request_diagram", MagicMock(return_value=DIAGRAM_XML)
            ):
                result = run_diagram_task()
        # Artifacts + broadcast still happen ...
        assert result["status"] == "success"
        assert deps.minio.upload_artifact.await_count == 2
        deps.broadcast.broadcast_diagram_ready.assert_called_once()
        # ... and the stamp STILL goes out: the SQL-side merge cannot clobber
        # an unread row (kanban t_4a784ef9), so refusing to write was only
        # necessary under the old read-modify-write contract.
        deps.provider.merge_generation_job_metadata.assert_awaited_once()
        assert written_metadata(deps)["diagram_status"] == "ready"

    def test_read_retry_recovers_and_preserves_existing_keys(self):
        job = {"id": SID, "refined_spec": None, "metadata": {"foo": 1}}
        with stubbed_diagram_deps(job) as deps:
            deps.provider.get_generation_job = AsyncMock(
                side_effect=[self.LOOP_ERROR, job]
            )
            with patch.object(
                diagram_sidecar, "request_diagram", MagicMock(return_value=DIAGRAM_XML)
            ):
                result = run_diagram_task()
        assert result["status"] == "success"
        deps.provider.merge_generation_job_metadata.assert_awaited_once()
        metadata = written_metadata(deps)
        # foo survives SQL-side (atomic merge) — NOT via a resent snapshot.
        assert "foo" not in metadata
        assert metadata["diagram_status"] == "ready"
        assert metadata["diagram_artifact_key"] == ARTIFACT_KEY

    def test_write_retry_exhaustion_never_fails_the_task(self):
        job = {"id": SID, "refined_spec": None, "metadata": {}}
        with stubbed_diagram_deps(job) as deps:
            deps.provider.merge_generation_job_metadata = AsyncMock(
                side_effect=self.LOOP_ERROR
            )
            with patch.object(
                diagram_sidecar, "request_diagram", MagicMock(return_value=DIAGRAM_XML)
            ):
                result = run_diagram_task()
        assert result["status"] == "success"
        # Three attempts, then give up quietly.
        assert deps.provider.merge_generation_job_metadata.await_count == 3
        deps.broadcast.broadcast_diagram_ready.assert_called_once()

    def test_error_stamp_still_merges_when_row_unreadable(self):
        with stubbed_diagram_deps(None) as deps:
            deps.provider.get_generation_job = AsyncMock(
                side_effect=self.LOOP_ERROR
            )
            with patch.object(
                diagram_sidecar, "request_diagram", MagicMock(return_value=None)
            ):
                result = run_diagram_task()
        assert result["status"] == "error"
        # The atomic merge is safe without a successful read (t_4a784ef9).
        deps.provider.merge_generation_job_metadata.assert_awaited_once()
        assert written_metadata(deps)["diagram_status"] == "error"
        call = deps.broadcast.broadcast_diagram_ready.call_args
        assert call.kwargs["status"] == "error"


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
    # Approve stamp rides the atomic merge (kanban t_4a784ef9).
    provider.merge_generation_job_metadata = AsyncMock(return_value=True)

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
        # BUG 6 note: the route now ALSO writes a resume_dispatched_at marker
        # after dispatch — pin the decision-stamp merge call, not the last one.
        stamp_calls = [
            c for c in deps.provider.merge_generation_job_metadata.await_args_list
            if "human_review_decision" in c.args[1]
        ]
        assert len(stamp_calls) == 1
        args, _kwargs = stamp_calls[0]
        stamp_patch = args[1]
        assert stamp_patch["approved_diagram_key"] == ARTIFACT_KEY
        # The atomic merge never resends pre-existing keys — diagram_artifact_key
        # stays in the row untouched (kanban t_4a784ef9).
        assert "diagram_artifact_key" not in stamp_patch
        assert stamp_patch["human_review_decision"] == "approved"
        assert response["success"] is True

    async def test_no_diagram_key_means_no_approved_key(self):
        job = dict(BASE_JOB, metadata={"foo": 1})
        with stubbed_approve_deps(job) as deps:
            await post_approve()
        # BUG 6 note: pin the decision-stamp merge call (the route now also
        # writes a resume_dispatched_at marker after dispatch).
        stamp_calls = [
            c for c in deps.provider.merge_generation_job_metadata.await_args_list
            if "human_review_decision" in c.args[1]
        ]
        assert len(stamp_calls) == 1
        args, _kwargs = stamp_calls[0]
        stamp_patch = args[1]
        assert "approved_diagram_key" not in stamp_patch
        # Atomic-merge contract: pre-existing keys survive SQL-side, never
        # resent by this writer (kanban t_4a784ef9).
        assert "foo" not in stamp_patch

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
    # Re-export stamp rides the atomic merge (kanban t_4a784ef9).
    provider.merge_generation_job_metadata = AsyncMock(return_value=True)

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
            deps.minio.upload_artifact = AsyncMock(
                side_effect=[ARTIFACT_KEY, SVG_KEY]
            )
            response = await post_reexport()
        assert response["success"] is True
        assert response["message"] == "Diagram re-exported"
        assert response["data"]["artifact_key"] == ARTIFACT_KEY

        # First call = drawio artifact (second is the svg preview).
        calls = deps.minio.upload_artifact.await_args_list
        assert len(calls) == 2
        kwargs = calls[0].kwargs
        from config.storage_config import storage_config

        assert kwargs["bucket_name"] == storage_config.MINIO_ARTIFACTS_BUCKET
        assert kwargs["object_name"] == OBJECT_NAME
        assert kwargs["content_type"] == "application/xml"
        assert kwargs["data"] == DIAGRAM_XML.encode("utf-8")

        args, _kw = deps.provider.merge_generation_job_metadata.await_args
        stamp_patch = args[1]
        # foo survives SQL-side (atomic merge), never resent (t_4a784ef9).
        assert "foo" not in stamp_patch
        assert stamp_patch["diagram_artifact_key"] == ARTIFACT_KEY
        assert stamp_patch["diagram_status"] == "ready"
        stamp = datetime.fromisoformat(stamp_patch["diagram_generated_at"])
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
            deps.provider.merge_generation_job_metadata = AsyncMock(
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


# ============================================================================
# Re-export v2 — PATCH registration + SVG preview pipeline
# ============================================================================


class TestReexportSvgAndPatch:
    def test_route_registered_for_post_and_patch(self):
        methods = set()
        for route in workflow_router.router.routes:
            path = getattr(route, "path", "")
            if path.endswith("/diagram/re-export"):
                methods.update(getattr(route, "methods", set()) or set())
        assert {"POST", "PATCH"} <= methods

    async def test_reexport_uploads_svg_and_stamps_key(self):
        job = {"id": SID, "metadata": {"foo": 1}}
        with stubbed_reexport_deps(job) as deps:
            deps.minio.upload_artifact = AsyncMock(
                side_effect=[ARTIFACT_KEY, SVG_KEY]
            )
            response = await post_reexport()
        assert response["success"] is True
        assert response["data"] == {"artifact_key": ARTIFACT_KEY, "svg_key": SVG_KEY}

        calls = deps.minio.upload_artifact.await_args_list
        assert len(calls) == 2
        svg_kwargs = calls[1].kwargs
        assert svg_kwargs["object_name"].endswith("design.svg")
        assert svg_kwargs["content_type"] == "image/svg+xml"

        args, _kw = deps.provider.merge_generation_job_metadata.await_args
        stamp_patch = args[1]
        assert "foo" not in stamp_patch
        assert stamp_patch["diagram_svg_key"] == SVG_KEY

        deps.global_broadcast.broadcast_diagram_ready.assert_called_once()
        call = deps.global_broadcast.broadcast_diagram_ready.call_args
        assert call.kwargs["svg_key"] == SVG_KEY

    async def test_render_failure_degrades_to_drawio_only(self):
        job = {"id": SID, "metadata": {}}
        with stubbed_reexport_deps(job) as deps:
            with patch(
                "services.diagram_render.render_svg",
                side_effect=ValueError("bad"),
            ):
                response = await post_reexport()
        assert response["success"] is True
        assert len(deps.minio.upload_artifact.await_args_list) == 1
        args, _kw = deps.provider.merge_generation_job_metadata.await_args
        assert "diagram_svg_key" not in args[1]
        assert "diagram_svg_key" in (args[2] if len(args) > 2 else ())
        assert response["data"]["svg_key"] is None

    async def test_unparseable_xml_gets_400_validation_error(self):
        with stubbed_reexport_deps({"id": SID, "metadata": {}}):
            with pytest.raises(Exception) as excinfo:
                await post_reexport(xml="<not xml at all")
        from fastapi import HTTPException

        assert isinstance(excinfo.value, HTTPException)
        assert excinfo.value.status_code == 400


# ============================================================================
# (g) Trigger wiring — POST /api/clarify/answer (the PRIMARY chat UI path)
# ============================================================================


class FakeClarifyAgentNoSpec:
    """Success result WITHOUT a refined spec."""

    async def initialize(self, acs: Any, model_config: Any = None) -> None:
        return None

    async def execute(self) -> Dict[str, Any]:
        return {"success": True, "result": {}}

    async def cleanup(self) -> None:
        return None


class TestClarifyAnswerTrigger:
    """BUG(t_e554d388): the chat endpoint saved the spec and broadcast
    clarify_complete/human_review but NEVER enqueued generate_diagram_task —
    only _node_clarify (send-back loop) did — so DesignReviewPanel stayed
    pending forever on the primary UI path."""

    SID_CHAT = "diag-sess-chat"

    async def _post_clarify_answer(
        self, monkeypatch, delay_mock, agent_cls=FakeClarifyAgent
    ):
        import agents.clarify_agent as clarify_agent_module
        import main as main_module

        job = {
            "id": self.SID_CHAT,
            "prompt": "Provision a VPC",
            "user_id": USER_ID,
            "metadata": {},
            "refined_spec": None,
        }
        provider = MagicMock(name="db_provider")
        provider.get_generation_job = AsyncMock(return_value=job)
        provider.update_generation_job = AsyncMock(return_value=True)
        # The clarify path stamps clarification_history via the atomic merge
        # helper (kanban t_4a784ef9) — the double must be awaitable.
        provider.merge_generation_job_metadata = AsyncMock(return_value=True)
        monkeypatch.setattr(main_module, "db_provider", provider)
        broadcast = MagicMock(name="global_broadcast")
        monkeypatch.setattr(main_module, "global_broadcast", broadcast)
        monkeypatch.setattr(clarify_agent_module, "ClarifyAgent", agent_cls)
        monkeypatch.setattr(
            celery_worker.generate_diagram_task, "delay", delay_mock
        )

        request = main_module.ClarifyAnswerRequest(
            job_id=self.SID_CHAT, message="add NAT"
        )
        response = await main_module.submit_clarify_answer(
            request, MagicMock(name="background_tasks"), {"uid": USER_ID}
        )
        return response, provider, broadcast

    async def test_clarify_answer_enqueues_diagram_task(self, monkeypatch):
        """THE regression: spec complete via chat => diagram task enqueued."""
        delay_mock = MagicMock(name="generate_diagram_task.delay")
        response, provider, broadcast = await self._post_clarify_answer(
            monkeypatch, delay_mock
        )

        delay_mock.assert_called_once_with(
            session_id=self.SID_CHAT, refined_spec={"stack": "vpc"}
        )
        assert response["success"] is True
        assert response["data"]["status"] == "review"
        # Unchanged behaviour: spec persisted, both broadcasts fired.
        final_update = provider.update_generation_job.await_args_list[-1].args[1]
        assert json.loads(final_update["refined_spec"]) == {"stack": "vpc"}
        broadcast.broadcast_clarify_complete.assert_called_once_with(
            self.SID_CHAT, has_spec=True
        )
        assert broadcast.broadcast_human_review.called

    async def test_clarify_answer_enqueue_failure_still_returns_review(
        self, monkeypatch
    ):
        """A dead broker must never break the clarify endpoint."""
        delay_mock = MagicMock(name="generate_diagram_task.delay")
        delay_mock.side_effect = RuntimeError("broker down")
        response, _, _ = await self._post_clarify_answer(monkeypatch, delay_mock)
        assert response["success"] is True
        assert response["data"]["status"] == "review"

    async def test_clarify_answer_without_spec_does_not_enqueue(
        self, monkeypatch
    ):
        delay_mock = MagicMock(name="generate_diagram_task.delay")
        response, _, _ = await self._post_clarify_answer(
            monkeypatch, delay_mock, agent_cls=FakeClarifyAgentNoSpec
        )
        delay_mock.assert_not_called()
        assert response["success"] is True
        assert response["data"]["status"] == "review"


class TestDiagramTriggerHelper:
    """Unit coverage of services.diagram_trigger.maybe_enqueue_diagram."""

    def test_no_spec_is_a_noop(self, monkeypatch):
        from services import diagram_trigger

        delay_mock = MagicMock(name="generate_diagram_task.delay")
        monkeypatch.setattr(
            celery_worker.generate_diagram_task, "delay", delay_mock
        )
        assert diagram_trigger.maybe_enqueue_diagram(SID) is False
        assert diagram_trigger.maybe_enqueue_diagram(SID, None) is False
        assert diagram_trigger.maybe_enqueue_diagram(SID, {}) is False
        delay_mock.assert_not_called()

    def test_spec_enqueues_and_reports_success(self, monkeypatch):
        from services import diagram_trigger

        delay_mock = MagicMock(name="generate_diagram_task.delay")
        monkeypatch.setattr(
            celery_worker.generate_diagram_task, "delay", delay_mock
        )
        assert (
            diagram_trigger.maybe_enqueue_diagram(SID, {"stack": "vpc"}) is True
        )
        delay_mock.assert_called_once_with(
            session_id=SID, refined_spec={"stack": "vpc"}
        )

    def test_broker_failure_is_swallowed(self, monkeypatch):
        from services import diagram_trigger

        delay_mock = MagicMock(name="generate_diagram_task.delay")
        delay_mock.side_effect = RuntimeError("broker down")
        monkeypatch.setattr(
            celery_worker.generate_diagram_task, "delay", delay_mock
        )
        assert (
            diagram_trigger.maybe_enqueue_diagram(SID, {"stack": "vpc"}) is False
        )
