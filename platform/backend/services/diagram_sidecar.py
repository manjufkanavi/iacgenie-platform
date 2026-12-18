# SPDX-License-Identifier: MPL-2.0
"""T3: diagrammer sidecar client — prompt building, SSE parsing, HTTP call.

Pure logic lives here (mirroring the ``services/cm_runner.py`` precedent) so it
is directly unit-testable; the thin Celery task wrapper lives in
``celery_worker.py``.

The diagrammer (T1/T2) is a Next.js next-ai-draw-io fork exposing
``POST /api/chat`` (Vercel AI UI message shape -> SSE stream). The produced
diagram arrives as a tool call named ``display_diagram`` whose input JSON has
an ``xml`` field containing an mxGraphModel document.

Env-var consumption pattern mirrors ``services/sim_profiles.py``
(``DEFAULT_FLOCI_ENDPOINT`` / ``FLOCI_ENDPOINT_ENV``): the container DNS name
only resolves on the shared ``iacgenie-diagram-net`` network, and prod stacks
without the dev profile simply take the error path.
"""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from typing import Any, Optional

# Sibling pure module (stdlib-only deps; no cycle) — card P0.2.
from services.spec_components import CM_TOOLS, has_cm_component

logger = logging.getLogger(__name__)

#: Compose-default in-network address of the diagrammer sidecar; overridden by
#: the ``DIAGRAMMER_URL`` env var (same pattern as FLOCI_ENDPOINT).
DEFAULT_DIAGRAMMER_URL = "http://iacgenie-diagrammer:3000"

#: Hard bound on the serialised spec embedded in the prompt. Specs are KB-scale
#: but a bounded prompt keeps the sidecar call cheap and predictable.
PROMPT_MAX_CHARS = 12_000

_TRUNCATION_MARKER = "\n...[truncated]...\n"


def diagrammer_url() -> str:
    """Resolve the diagrammer base URL (env override, compose default)."""
    raw = str(os.getenv("DIAGRAMMER_URL") or "").strip()
    return (raw or DEFAULT_DIAGRAMMER_URL).rstrip("/")


#: Cap on enumerated components inside the CM-layer prompt block so the
#: wrapper headroom stays bounded regardless of spec size.
_CM_PROMPT_COMPONENT_CAP = 6


def _cm_layer_instructions(spec: Any) -> str:
    """CM-layer rendering guidance for composite specs (card P0.2).

    Returns ``""`` unless ``spec`` declares at least one configuration-
    management component (:func:`services.spec_components.has_cm_component`),
    which keeps legacy prompts byte-identical. Pure/never-raises.
    """
    cm_components = has_cm_component(spec)
    if not cm_components:
        return ""
    raw_components: list = []
    if isinstance(spec, dict):
        components = spec.get("components")
        if isinstance(components, list):
            raw_components = [c for c in components if isinstance(c, dict)]
    lines = [
        "CONFIGURATION-MANAGEMENT LAYER (mandatory \u2014 this stack is provisioned AND "
        "configured):",
        "The specification declares configuration-management component(s) alongside "
        "the infrastructure. These are software stacks converged ON the provisioned "
        "nodes after provisioning \u2014 NEVER draw them as AWS service icons.",
        "- Annotate each targeted host/host group with a small dashed rectangle "
        "(rounded=1;dashed=1;dotted=1;fillColor=#dae8fc;strokeColor=#6c8ebf;) "
        'labelled "<tool>: <short intent>" (<= 40 chars, abbreviate), attached to '
        "the target instance icon by a dotted edge (endArrow=none;dashed=1;dotted=1).",
        "- Component plan:",
    ]
    listed = 0
    total = len(raw_components)
    for comp in raw_components:
        tool = comp.get("tool")
        comp_id = comp.get("id")
        cid = comp_id if isinstance(comp_id, str) and comp_id.strip() else "comp"
        ctool = tool if isinstance(tool, str) and tool else "unknown"
        if tool == "opentofu":
            names: list[str] = []
            resources = comp.get("resources")
            if isinstance(resources, list):
                for entry in resources:
                    if not isinstance(entry, dict):
                        continue
                    rtype = entry.get("type")
                    if not isinstance(rtype, str) or not rtype:
                        continue
                    name = entry.get("name")
                    names.append(
                        f"{rtype}.{name}" if isinstance(name, str) and name else rtype
                    )
            cap = _CM_PROMPT_COMPONENT_CAP
            summary = ", ".join(names[:cap])
            if len(names) > cap:
                summary += f" (+{len(names) - cap} more)"
            lines.append(f"  - {cid} [{ctool}]: {summary or '(no resources declared)'}")
        elif tool in CM_TOOLS:
            intent = comp.get("intent")
            text = " ".join(str(intent).split()) if isinstance(intent, str) else ""
            if len(text) > 120:
                text = text[:117].rstrip() + "..."
            line = f"  - {cid} [{ctool}]: {text or '(no intent stated)'}"
            targets = comp.get("targets")
            if isinstance(targets, dict):
                bits: list[str] = []
                selector = targets.get("selector")
                if isinstance(selector, str) and selector:
                    bits.append(selector)
                origin = targets.get("from_component")
                if isinstance(origin, str) and origin:
                    bits.append(f"(from {origin})")
                if bits:
                    line += " -> targets: " + " ".join(bits)
            lines.append(line)
        else:
            continue
        listed += 1
        if listed >= _CM_PROMPT_COMPONENT_CAP:
            break
    if total > listed:
        lines.append(f"  (+{total - listed} more)")
    return "\n".join(lines) + "\n\n"


def build_diagram_prompt(refined_spec: Any) -> str:
    """Build the sidecar prompt from a refined spec, bounded at PROMPT_MAX_CHARS.

    Normalises the spec (dict -> JSON, str used as-is, junk -> ``str()``),
    truncates with an explicit marker, then wraps in fixed instructions: an
    AWS architecture diagram using official AWS icons, one consolidated
    mxGraphModel XML, emitted via the ``display_diagram`` tool. The wrapper
    also mandates exhaustive connections (one edge per interaction) and
    short labels -- both measured root causes of missing-link and
    overlapping-label diagrams when left to model discretion.
    """
    if isinstance(refined_spec, dict) or isinstance(refined_spec, (list, tuple)):
        try:
            spec_text = json.dumps(refined_spec, ensure_ascii=False, indent=2)
        except Exception:
            spec_text = str(refined_spec)
    elif isinstance(refined_spec, str):
        spec_text = refined_spec
    else:
        spec_text = str(refined_spec)

    if len(spec_text) > PROMPT_MAX_CHARS:
        keep = PROMPT_MAX_CHARS - len(_TRUNCATION_MARKER)
        spec_text = spec_text[:keep] + _TRUNCATION_MARKER

    return (
        "You are an AWS architecture diagram generator. Produce an AWS "
        "architecture diagram using official AWS service icons for every "
        "component. Output exactly ONE consolidated mxGraphModel XML document "
        "(a single <mxGraphModel> root element) and emit it via the "
        "display_diagram tool.\n\n"
        "AWS ICON STYLE RULES (mandatory — icons will NOT render otherwise):\n"
        "1. NEVER write shape=mxgraph.aws4.<service> directly. draw.io only "
        "registers the wrapper classes (group, groupCenter, productIcon, "
        "resourceIcon); a bare service name renders as a plain rectangle.\n"
        "2. Every service icon MUST use this exact style template (swap "
        "<service> and <fillColor>):\n"
        "sketch=0;points=[[0,0,0],[0.25,0,0],[0.5,0,0],[0.75,0,0],[1,0,0],"
        "[0,1,0],[0.25,1,0],[0.5,1,0],[0.75,1,0],[1,1,0],[0,0.25,0],"
        "[0,0.5,0],[0,0.75,0],[1,0.25,0],[1,0.5,0],[1,0.75,0]];outlineConnect=0;"
        "fontColor=#232F3E;fillColor=<fillColor>;strokeColor=#ffffff;dashed=0;"
        "verticalLabelPosition=bottom;verticalAlign=top;align=center;html=1;"
        "fontSize=14;fontStyle=0;aspect=fixed;"
        "shape=mxgraph.aws4.resourceIcon;resIcon=mxgraph.aws4.<service>;rounded=1;\n"
        "3. Tile colors: compute (ec2, lambda_function, ecs_service, eks, "
        "fargate)=#ED7100; storage (s3, elastic_block_store, "
        "elastic_file_system)=#7AA116; databases (dynamodb, rds, aurora, "
        "elasticache_for_redis)=#C925D1; security/identity (cognito, role, "
        "waf, shield, secrets_manager, certificate_manager)=#DD344C; "
        "monitoring/management (cloudwatch, cloudwatch_logs, cloudtrail)=#E7157B; "
        "integration/messaging (api_gateway, sqs, sns, eventbridge, "
        "step_functions)=#E7157B; ML (bedrock, sagemaker, comprehend, "
        "rekognition)=#01A88D; networking (cloudfront, route_53, vpc, "
        "internet_gateway, nat_gateway, application_load_balancer)=#8C4FFF; "
        "people/places (user, client, internet, office_building)=#232F3D.\n"
        "4. Valid <service> values include: ec2, lambda_function, api_gateway, "
        "dynamodb, s3, rds, rds_postgresql_instance, aurora, elasticache_for_redis, "
        "application_load_balancer, elastic_load_balancing, route_53, cloudfront, "
        "cloudwatch, cloudwatch_logs, cognito, user, users, client, internet, "
        "internet_gateway, nat_gateway, vpc, subnet, ecs_service, ecs_task, eks, "
        "fargate, sqs, sns, kinesis_data_streams, eventbridge, step_functions, "
        "secrets_manager, certificate_manager, waf, shield, guardduty, iam_roles, "
        "bedrock, sagemaker, elastic_beanstalk, ecr, container_registry_image.\n"
        "5. Region/VPC containers keep the registered group form, e.g.:\n"
        "shape=mxgraph.aws4.group;grIcon=mxgraph.aws4.group_region;strokeColor=#00A4A6;"
        "fillColor=none;fontColor=#147EBA;dashed=1;verticalAlign=top;align=left;"
        "spacingLeft=30;container=1;collapsible=0;pointerEvents=0;\n"
        "6. Give every icon vertex width=78 height=78 (icons are square); "
        "labels render below the icon automatically.\n\n"
        "CONNECTION AND LABEL RULES (mandatory):\n"
        '7. CONNECTIONS ARE MANDATORY: emit an edge (mxCell edge="1" with '
        "source/target referencing vertex ids) for EVERY interaction in the "
        "specification: data flows, API calls, auth/JWT validation, triggers, "
        "subscriptions, alerting fan-out, and routing (IGW/NAT/route tables). "
        "Infer connections from service roles and spec details when not stated "
        "explicitly (stream -> consumer lambda -> search index; ALB -> targets; "
        "SNS/SQS -> subscribers; CloudWatch alarms -> SNS; Lambda -> DLQ). "
        "A diagram whose icons are mostly unconnected is WRONG even if every "
        "icon looks right. Edge style template: "
        "edgeStyle=orthogonalEdgeStyle;rounded=0;html=1;strokeWidth=2;fontSize=10;"
        "endArrow=classic;\n"
        "8. LABELS MUST BE SHORT: icon label = service name only, optionally "
        "ONE parenthetical of <= 25 characters, maximum 2 lines (at most one "
        "<br>). Never put instance counts, sizes, retention periods, or "
        "version details in labels.\n\n"
        + _cm_layer_instructions(refined_spec)
        + f"Infrastructure specification:\n{spec_text}\n"
    )


def _looks_like_display_diagram(part: Any) -> bool:
    """True when an SSE part entry names the display_diagram tool."""
    if not isinstance(part, dict):
        return False
    part_type = str(part.get("type") or "")
    # Vercel AI UI stream parts; accept partial-stream variants defensively.
    if part_type not in (
        "tool-input-available",
        "tool-call",
        "tool-result",
        "tool_input_available",
    ):
        return False
    blob = json.dumps(
        {
            "toolName": part.get("toolName"),
            "tool_name": part.get("tool_name"),
            "name": part.get("name"),
        },
        ensure_ascii=False,
    )
    return "display_diagram" in blob


def _extract_xml_from_part(part: Any) -> Optional[str]:
    """Pull a non-empty ``xml`` string out of a tool-call part, if present."""
    for key in ("input", "args"):
        payload = part.get(key)
        if isinstance(payload, dict):
            xml = payload.get("xml")
            if isinstance(xml, str) and xml.strip():
                return xml
        if isinstance(payload, str) and payload.strip():
            # Some stream shapes inline the tool input as a JSON string.
            try:
                parsed = json.loads(payload)
            except Exception:
                continue
            if isinstance(parsed, dict):
                xml = parsed.get("xml")
                if isinstance(xml, str) and xml.strip():
                    return xml
    return None


def parse_display_diagram_xml(sse_text: str) -> Optional[str]:
    """Extract the mxGraphModel XML from a diagrammer SSE response body.

    Defensive against shape drift in the pinned fork: scans ``data:`` lines,
    parses each as JSON (skipping ``[DONE]`` and unparseable lines), matches
    part entries whose tool name contains ``display_diagram``, and returns the
    first non-empty ``input.xml`` / ``args.xml``. Fallback: raw-substring
    extraction of ``"xml":"..."`` with JSON string unescaping, so a format
    drift degrades instead of returning nothing.
    """
    if not sse_text:
        return None

    for line in sse_text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("data:"):
            continue
        payload = stripped[len("data:") :].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            parsed = json.loads(payload)
        except Exception:
            continue
        candidates = []
        if isinstance(parsed, dict):
            # Vercel AI UI message chunks carry a "parts" array.
            parts = parsed.get("parts")
            if isinstance(parts, list):
                candidates.extend(parts)
            # Flat single-part shapes.
            candidates.append(parsed)
            # Nested message envelopes.
            message = parsed.get("message")
            if isinstance(message, dict) and isinstance(
                message.get("parts"), list
            ):
                candidates.extend(message["parts"])
        elif isinstance(parsed, list):
            candidates.extend(parsed)
        for part in candidates:
            if not _looks_like_display_diagram(part):
                continue
            xml = _extract_xml_from_part(part)
            if xml:
                return xml

    # Fallback: raw substring search for "xml":"..." anywhere in the body.
    match = re.search(r'"xml"\s*:\s*"((?:[^"\\]|\\.)*)"', sse_text)
    if match:
        raw = match.group(1)
        try:
            unescaped = json.loads(f'"{raw}"')
        except Exception:
            unescaped = raw
        if isinstance(unescaped, str) and unescaped.strip():
            return unescaped
    return None


class DiagrammerError(Exception):
    """Raised when the diagrammer returns a non-successful HTTP response."""


def request_diagram(prompt: str, timeout_seconds: float) -> Optional[str]:
    """Ask the diagrammer for a diagram; return mxGraphModel XML or None.

    Synchronous httpx streaming POST to ``/api/chat`` (sync precedent:
    ``services/cloud_adapters/gcp.py``). ``httpx.TransportError`` subclasses
    propagate so the Celery task can classify them for retry; ``None`` means
    the stream completed without a diagram.
    """
    import httpx

    chat_id = f"diag-{uuid.uuid4().hex[:8]}"
    message_id = f"msg-{uuid.uuid4().hex[:8]}"
    body = {
        "id": chat_id,
        "messages": [
            {
                "id": message_id,
                "role": "user",
                "parts": [{"type": "text", "text": prompt}],
            }
        ],
        "trigger": "submit-message",
    }
    url = f"{diagrammer_url()}/api/chat"
    accumulated: list[str] = []
    with httpx.Client(timeout=timeout_seconds) as client:
        with client.stream(
            "POST",
            url,
            json=body,
            headers={"Accept": "text/event-stream"},
        ) as response:
            if response.status_code >= 400:
                raise DiagrammerError(
                    f"diagrammer returned HTTP {response.status_code}"
                )
            for line in response.iter_lines():
                if line:
                    accumulated.append(line)
    xml = parse_display_diagram_xml("\n".join(accumulated))
    if xml is None:
        logger.warning(
            "Diagrammer stream completed without a display_diagram tool call"
        )
    return xml
