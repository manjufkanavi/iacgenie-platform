# SPDX-License-Identifier: MPL-2.0
"""T5: approved-diagram context for the CODING agent.

After the user approves the architecture diagram, the approve route stamps
``approved_diagram_key`` onto the generation-job row and re-enqueues coding.
This module turns that artifact into a bounded prompt block so the generated
Terraform matches the reviewed design. For composite specs (card P0.2) the
block also carries a ``### Component plan`` section describing both the
provisioning and configuration-management components.

Failure mode is hard-bounded: no key / any download or parse problem -> the
coder runs spec-only exactly as before; coding must never break. Module
conventions copied from ``services/diagram_sidecar.py`` (light top-level
imports; ``app_factory.db_provider`` and the MinIO client are lazy-imported
inside the async loader so tests can patch the source-module attributes,
matching the T3 precedent in ``celery_worker.py``).
"""

from __future__ import annotations

import json
import logging
import xml.etree.ElementTree as ET
from typing import Any, Dict, Optional

# Sibling reuse: _Cell/_sanitize_label model drawio cells identically here,
# so the summary can never drift from the SVG renderer's label handling.
from services.diagram_render import _Cell, _sanitize_label
# Sibling pure module (card P0.2): composite-spec awareness, never raises.
from services.spec_components import component_plan_text, has_cm_component

logger = logging.getLogger(__name__)

#: Compact architecture-summary bound (components + connections bullets).
SUMMARY_MAX_CHARS = 4_000

#: Ground-truth raw-XML bound inside the fenced block.
RAW_XML_MAX_CHARS = 8_000

#: Vertex list cap.
MAX_COMPONENTS = 60

#: Edge list cap.
MAX_CONNECTIONS = 120

#: Mirrors diagram_sidecar._TRUNCATION_MARKER.
TRUNCATION_MARKER = "\n...[truncated]...\n"

#: Prompt header shared by BOTH coder executors (single insertion format).
CODER_PROMPT_HEADER = (
    "Approved Architecture Diagram (authoritative design — "
    "generated Terraform MUST match this):"
)


def _mx_cells(root: ET.Element) -> list:
    """All mxCell elements under root in document order (namespace-tolerant)."""
    cells = []
    for elem in root.iter():
        tag = elem.tag
        if isinstance(tag, str) and tag.split("}")[-1] == "mxCell":
            cells.append(elem)
    return cells


def _one_line(text: str) -> str:
    """Collapse remaining internal newlines/whitespace: one item per line."""
    return " ".join(text.split())


def extract_architecture_summary(xml: str) -> str:
    """Compact, bounded components/connections summary of a drawio diagram.

    Parses with ElementTree; on ParseError retries wrapped as a
    ``<root>...</root>`` fragment (sidecar captures arrive un-wrapped); on
    second failure returns ``""`` so the caller emits a raw-only block.
    """
    s = (xml or "").strip()
    if not s:
        return ""
    try:
        parsed = ET.fromstring(s)
    except ET.ParseError:
        try:
            parsed = ET.fromstring("<root>" + s + "</root>")
        except ET.ParseError:
            return ""

    cells = [_Cell(elem) for elem in _mx_cells(parsed)]
    by_id = {cell.id: cell for cell in cells if cell.id}

    # Components: non-edge cells with a non-empty sanitized label, document
    # order, deduped by label. Containers ("VPC 10.0.0.0/16", subnets) ARE
    # kept — they carry topology information.
    components: list[str] = []
    seen_labels: set[str] = set()
    for cell in cells:
        if cell.is_edge:
            continue
        label = _one_line(_sanitize_label(cell.value))
        if not label or label in seen_labels:
            continue
        seen_labels.add(label)
        components.append(label)
        if len(components) >= MAX_COMPONENTS:
            break

    # Connections: edges whose endpoints resolve in the id->cell map; fall
    # back to raw ids when an endpoint label is missing/unresolvable.
    connections: list[str] = []
    seen_edges: set[str] = set()
    for cell in cells:
        if not cell.is_edge or not (cell.source and cell.target):
            continue
        src = by_id.get(cell.source)
        dst = by_id.get(cell.target)
        src_label = _one_line(_sanitize_label(src.value)) if src else ""
        dst_label = _one_line(_sanitize_label(dst.value)) if dst else ""
        edge_label = _one_line(_sanitize_label(cell.value))
        line = f"- {src_label or cell.source} -> {dst_label or cell.target}"
        if edge_label:
            line += f": {edge_label}"
        if line in seen_edges:
            continue
        seen_edges.add(line)
        connections.append(line)
        if len(connections) >= MAX_CONNECTIONS:
            break

    lines = ["### Approved architecture summary", "- Components:"]
    lines.extend(f"  - {item}" for item in components)
    lines.append("- Connections:")
    lines.extend(f"  {item}" for item in connections)
    text = "\n".join(lines)

    if len(text) <= SUMMARY_MAX_CHARS:
        return text
    cut = text.rfind("\n", 0, SUMMARY_MAX_CHARS)
    if cut <= 0:
        cut = SUMMARY_MAX_CHARS
    return text[:cut].rstrip() + TRUNCATION_MARKER


def format_diagram_block(xml: str) -> str:
    """Full prompt block: optional summary + fenced ground-truth XML.

    Returns ``""`` for blank input. Total block stays ~12.5 KB max
    (input-side only; coder ``max_tokens`` floors are output-side and
    unaffected).
    """
    if not xml or not xml.strip():
        return ""
    parts: list[str] = []
    summary = extract_architecture_summary(xml)
    if summary:
        parts.append(summary)
    raw = xml[:RAW_XML_MAX_CHARS]
    if len(xml) > RAW_XML_MAX_CHARS:
        raw += TRUNCATION_MARKER
    parts.append(
        f"### Raw draw.io XML (ground truth; truncated to {RAW_XML_MAX_CHARS} chars)\n"
        f"```xml\n{raw}\n```"
    )
    return "\n\n".join(parts)


def render_coder_diagram_section(block: Optional[str]) -> str:
    """Single source of the insertion format shared by BOTH executors.

    ``""`` when no block (byte-identical prompt to today), otherwise the
    header plus the block appended after a blank line.
    """
    if not block:
        return ""
    return f"\n\n{CODER_PROMPT_HEADER}\n{block}"


def _coerce_metadata_map(raw_metadata: Any) -> Dict[str, Any]:
    """Local replica of celery_worker._coerce_metadata_map (dict / json-str /
    bytes / junk -> {}). Kept local so the loader has zero worker imports."""
    if isinstance(raw_metadata, dict):
        return raw_metadata
    if isinstance(raw_metadata, (bytes, bytearray)):
        try:
            raw_metadata = bytes(raw_metadata).decode("utf-8", "replace")
        except Exception:
            return {}
    if isinstance(raw_metadata, str):
        text = raw_metadata.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _coerce_spec(raw: Any) -> Optional[Dict[str, Any]]:
    """Tolerant spec coercion: dict -> as-is; str/bytes -> json.loads; else None.

    Mirrors the tolerant parse pattern used elsewhere (never raises); returns
    ``None`` for junk or non-dict JSON so callers can fall back.
    """
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = bytes(raw).decode("utf-8", "replace")
        except Exception:
            return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            parsed = json.loads(text)
        except Exception:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


async def load_approved_diagram_context(
    session_id: str, metadata: Optional[Dict[str, Any]] = None
) -> Optional[str]:
    """Load + format the approved diagram block for ``session_id``.

    NEVER raises: every exit logs at info (mission mandate). Read path is the
    generation-job row (stamped by the approve route) because the resume
    metadata dict does not carry ``approved_diagram_key``; the optional
    ``metadata`` kwarg is a caller-driven fast path.
    """
    try:
        spec = _coerce_spec((metadata or {}).get("refined_spec"))
        key = (metadata or {}).get("approved_diagram_key")
        if not key:
            try:
                from app_factory import db_provider

                job = await db_provider.get_generation_job(session_id)
                meta = _coerce_metadata_map((job or {}).get("metadata"))
                key = meta.get("approved_diagram_key")
                # Card P0.2: piggyback ONLY on this already-happening read —
                # the metadata fast path must stay DB-free (pinned by
                # test_metadata_fast_path_skips_db).
                if spec is None:
                    spec = _coerce_spec((job or {}).get("refined_spec"))
                    if spec is None:
                        spec = _coerce_spec(meta.get("refined_spec"))
            except Exception as e:
                logger.info(
                    "approved diagram: job-row lookup failed for session %s: %s",
                    session_id,
                    e,
                )
                key = None
        if not key:
            logger.info(
                "no approved_diagram_key for session %s — coder runs spec-only",
                session_id,
            )
            return None

        from modules.artifact_store.minio_client import minio_client

        data: Optional[bytes] = None
        bucket, _, object_name = str(key).partition("/")
        try:
            data = await minio_client.download_artifact(
                bucket_name=bucket, object_name=object_name
            )
        except Exception as e:
            logger.info(
                "approved diagram: stamped-key download failed for session %s "
                "(key=%s): %s — trying fixed path",
                session_id,
                key,
                e,
            )
        if data is None:
            from config.storage_config import storage_config

            try:
                data = await minio_client.download_artifact(
                    bucket_name=storage_config.MINIO_ARTIFACTS_BUCKET,
                    object_name=f"diagrams/{session_id}/design.drawio",
                )
            except Exception as e:
                logger.info(
                    "approved diagram: download failed for session %s "
                    "(key=%s and fixed-path fallback): %s",
                    session_id,
                    key,
                    e,
                )
                return None

        xml = data.decode("utf-8", "replace")
        logger.info(
            "approved diagram loaded for session %s: key=%s bytes=%d",
            session_id,
            key,
            len(data),
        )
        block = format_diagram_block(xml)
        if block and has_cm_component(spec):
            plan = component_plan_text(spec)
            if plan:
                block = f"{block}\n\n{plan}"
        return block
    except Exception as e:
        logger.info(
            "approved diagram: unexpected error for session %s: %s", session_id, e
        )
        return None


__all__ = [
    "SUMMARY_MAX_CHARS",
    "RAW_XML_MAX_CHARS",
    "MAX_COMPONENTS",
    "MAX_CONNECTIONS",
    "TRUNCATION_MARKER",
    "CODER_PROMPT_HEADER",
    "extract_architecture_summary",
    "format_diagram_block",
    "render_coder_diagram_section",
    "load_approved_diagram_context",
]
