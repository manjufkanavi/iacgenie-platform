# SPDX-License-Identifier: MPL-2.0
"""Composite spec schema helpers (card P0.1 — components[] decomposition).

Pure functions only: no I/O, no DB, no LLM. Every function is tolerant of
``None``, plain-string legacy specs (several consumers feed strings like
``"VPC + 2 subnets"``) and junk payloads — they NEVER raise.

The composite contract rides INSIDE the existing ``refined_spec`` JSON:

    {
      "provider": "aws",                      # legacy projection (kept)
      "resources": [ ... ],                   # legacy projection (kept)
      "tags": { ... },                        # legacy projection (kept)
      "components": [
        {"id": "infra", "tool": "opentofu", "resources": [ ... ]},
        {"id": "webcfg", "tool": "ansible",
         "intent": "install & enable nginx",
         "targets": {"from_component": "infra", "selector": "aws_instance.web"}}
      ],
      ...
    }

Zero-behavior-change guarantee: top-level ``provider`` / ``resources`` /
``tags`` are ALWAYS the *legacy projection* — copied from the first
``tool == "opentofu"`` component when one exists, otherwise the original
top-level values. Existing consumers that read ``spec.get("provider")`` or
iterate ``resources`` therefore see byte-identical values.

Card P0.2 adds :func:`component_plan_text` — a pure renderer for a
bounded plain-text plan of every component (provisioning +
configuration), consumed by the diagram/coder gates.
"""

import json
import logging
from typing import Any

logger = logging.getLogger(__name__)

#: Tools a component may declare. Mirrors the platform's execution lanes.
COMPONENT_TOOLS = ("opentofu", "ansible", "chef", "puppet")

#: Configuration-management subset of :data:`COMPONENT_TOOLS`. Kept local on
#: purpose (mirror of ``services.cm_runner.SUPPORTED_CM_TYPES``) so light
#: processes importing this module never drag the runner in.
CM_TOOLS = ("ansible", "chef", "puppet")

#: Top-level keys whose presence marks a dict as a (legacy flat) spec worth
#: wrapping into the composite form. Junk dicts without any of them pass
#: through untouched.
_SPEC_MARKER_KEYS = ("resources", "provider", "tags")


def _is_cm(tool: Any) -> bool:
    return tool in CM_TOOLS


def _canonicalize_components(components: list[Any]) -> list[dict[str, Any]]:
    """Canonicalize a raw ``components`` list; drop unusable entries, log.

    Each surviving component gets a unique ``id`` (defaulted to
    ``comp_<index>`` when missing/invalid/duplicate), a ``tool`` validated
    against :data:`COMPONENT_TOOLS` (unknown tools drop the component with a
    warning — never crash). Deterministic by POSITION so the result is
    idempotent under repeated normalization.
    """
    canonical: list[dict[str, Any]] = []
    used_ids: set[str] = set()
    for idx, comp in enumerate(components):
        if not isinstance(comp, dict):
            logger.warning(
                "spec_components: dropping non-dict component %r", comp
            )
            continue
        tool = comp.get("tool")
        if tool not in COMPONENT_TOOLS:
            logger.warning(
                "spec_components: dropping component with unsupported tool %r",
                tool,
            )
            continue
        comp = dict(comp)
        comp_id = comp.get("id")
        if not isinstance(comp_id, str) or not comp_id.strip() or comp_id in used_ids:
            comp_id = f"comp_{idx}"
            suffix = 0
            while comp_id in used_ids:
                suffix += 1
                comp_id = f"comp_{idx}_{suffix}"
        comp["id"] = comp_id
        used_ids.add(comp_id)
        if tool == "opentofu" and not isinstance(comp.get("resources"), list):
            comp["resources"] = []
        canonical.append(comp)
    return canonical


def _apply_projection(base: dict[str, Any], components: list[dict[str, Any]]) -> dict[str, Any]:
    """Overwrite top-level provider/resources/tags from the first opentofu component."""
    projected = dict(base)
    for comp in components:
        if comp.get("tool") == "opentofu":
            if isinstance(comp.get("resources"), list):
                projected["resources"] = comp["resources"]
            if "provider" in comp:
                projected["provider"] = comp["provider"]
            if "tags" in comp:
                projected["tags"] = comp["tags"]
            break
    return projected


def normalize_spec(spec: Any) -> Any:
    """Return the composite (+ legacy projection) form of ``spec``.

    * ``None`` / non-dict (incl. legacy plain-string specs) → unchanged.
    * dict WITH a ``components`` list → canonicalized copy with the legacy
      projection rebuilt from the first opentofu component.
    * dict WITHOUT ``components`` but carrying spec marker keys → wrapped:
      ``components = [{"id": "infra", "tool": "opentofu", "resources": [...]}]``
      with every other top-level key preserved verbatim.
    * junk dict (no marker keys, no components) → unchanged copy.

    Idempotent: ``normalize_spec(normalize_spec(x)) == normalize_spec(x)``.
    """
    if not isinstance(spec, dict):
        return spec

    components = spec.get("components")
    if isinstance(components, list):
        canonical = _canonicalize_components(components)
        base = {k: v for k, v in spec.items() if k != "components"}
        projected = _apply_projection(base, canonical)
        projected["components"] = canonical
        return projected

    if any(key in spec for key in _SPEC_MARKER_KEYS):
        result = dict(spec)
        result["components"] = [
            {
                "id": "infra",
                "tool": "opentofu",
                "resources": spec.get("resources", []),
            }
        ]
        return result

    return dict(spec)


def legacy_projection(spec: Any) -> Any:
    """Exactly what a pre-composite spec looked like (CM components excluded).

    Non-dict → unchanged. Dict without ``components`` → unchanged copy.
    Dict with ``components`` → top-level keys minus ``components``, with
    provider/resources/tags taken from the first opentofu component. Used at
    HCL-coder prompt assembly so CM components never leak into the HCL-only
    prompt/salvage pipeline.
    """
    if not isinstance(spec, dict):
        return spec
    components = spec.get("components")
    if not isinstance(components, list):
        return dict(spec)
    base = {k: v for k, v in spec.items() if k != "components"}
    return _apply_projection(base, components)


def has_cm_component(spec: Any) -> list[dict[str, Any]]:
    """Return the configuration-management components (tool in CM_TOOLS) or [].

    Tolerant of strings/None/junk → ``[]``. Used by the fail-loud approval gate.
    """
    if not isinstance(spec, dict):
        return []
    components = spec.get("components")
    if not isinstance(components, list):
        return []
    return [c for c in components if isinstance(c, dict) and _is_cm(c.get("tool"))]


def _parse_spec(spec: Any) -> Any:
    """Coerce ``spec`` to a dict when possible; junk/strings-that-are-not-JSON -> None.

    Mirrors the tolerance contract of :func:`normalize_spec`: several consumers
    feed JSON *strings* (persisted ``refined_spec`` columns), so both shapes are
    accepted here. Never raises.
    """
    if isinstance(spec, dict):
        return spec
    if isinstance(spec, str):
        stripped = spec.strip()
        if not stripped.startswith("{"):
            return None
        try:
            parsed = json.loads(stripped)
        except (ValueError, TypeError):
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def is_composite_spec(spec: Any) -> bool:
    """True iff the spec spans BOTH tool classes (>=1 opentofu AND >=1 CM component).

    Legacy flat specs normalize to ``[infra/opentofu]`` only -> ``False``.
    Junk / ``None`` / plain-string specs -> ``False`` (never raises). Used by the
    composite review gate to decide whether the combined approval applies.
    """
    parsed = _parse_spec(spec)
    if not isinstance(parsed, dict):
        return False
    normalized = normalize_spec(parsed)
    components = normalized.get("components") if isinstance(normalized, dict) else None
    if not isinstance(components, list):
        return False
    has_infra = False
    has_cm = False
    for comp in components:
        if not isinstance(comp, dict):
            continue
        tool = comp.get("tool")
        if tool == "opentofu":
            has_infra = True
        elif _is_cm(tool):
            has_cm = True
        if has_infra and has_cm:
            return True
    return False


def resolve_cm_tool(spec: Any, elected_tool: Any = None) -> str:
    """Derive the execution CM tool: SPEC FIRST, project election as FALLBACK.

    Contract (pinned by tests/unit/test_composite_tool_selection.py):
      1. Parse ``spec`` (dict or JSON string; junk tolerated like every sibling).
      2. The FIRST component (normalized order) whose tool is in :data:`CM_TOOLS`
         wins — the approved spec outranks the static project election.
      3. Otherwise the election (lowercased) is consulted, but ONLY collapses to
         ``"none"`` when it is not a supported CM tool.

    Never raises; returns ``"none"`` when neither source carries a CM tool.
    """
    parsed = _parse_spec(spec)
    if isinstance(parsed, dict):
        normalized = normalize_spec(parsed)
        components = normalized.get("components") if isinstance(normalized, dict) else None
        if isinstance(components, list):
            for comp in components:
                if isinstance(comp, dict) and _is_cm(comp.get("tool")):
                    return str(comp.get("tool")).strip().lower()
    elected = str(elected_tool or "").strip().lower()
    return elected if elected in CM_TOOLS else "none"


def primary_cm_component_id(spec: Any, cm_tool: Any) -> str | None:
    """The id of the FIRST CM component whose tool equals ``cm_tool``, else None.

    Card P4.1 (drift-event correlation). "Primary" is deliberate: a project with
    two ansible components correlates only the first one's events until a
    multi-CM refinement lands. Mirrors :func:`resolve_cm_tool`'s tolerance
    contract exactly (dict or JSON string; junk/None -> ``None``, never raises),
    but returns the COMPONENT ID rather than the tool name:

    * ``cm_tool`` outside :data:`CM_TOOLS` (case-insensitive) -> ``None``;
    * legacy flat specs normalize to ``[infra/opentofu]`` only -> no CM
      component -> ``None``;
    * no component declares the run's tool -> ``None``.

    ``None`` means "not derivable": callers store it ABSENT and drift events
    propagate NULL. Pure/never-raises; deterministic and idempotent.
    """
    parsed = _parse_spec(spec)
    if not isinstance(parsed, dict):
        return None
    wanted = str(cm_tool or "").strip().lower()
    if wanted not in CM_TOOLS:
        return None
    normalized = normalize_spec(parsed)
    components = normalized.get("components") if isinstance(normalized, dict) else None
    if not isinstance(components, list):
        return None
    for comp in components:
        if not isinstance(comp, dict) or not _is_cm(comp.get("tool")):
            continue
        if str(comp.get("tool")).strip().lower() != wanted:
            continue
        comp_id = comp.get("id")
        if isinstance(comp_id, str) and comp_id.strip():
            return comp_id.strip()
    return None


def coder_spec_text(spec: Any) -> str:
    """Render ``spec`` for HCL-coder prompts (legacy projection, JSON text).

    Dicts → ``json.dumps(legacy_projection(spec), indent=2)`` (identity for
    legacy flat specs); anything else → ``str(spec)`` (byte-identical for the
    plain-string specs some tests/consumers feed in).
    """
    if isinstance(spec, dict):
        return json.dumps(legacy_projection(spec), indent=2)
    return str(spec)


#: Mirrors ``services/diagram_sidecar._TRUNCATION_MARKER`` (repo convention).
_PLAN_TRUNCATION_MARKER = "\n...[truncated]...\n"

#: Cap on ``type.name`` entries per opentofu component in the plan rendering.
_PLAN_RESOURCE_CAP = 12


def _clamp_single_line(text: str, limit: int) -> str:
    """Collapse whitespace and hard-cap at ``limit`` chars with an ellipsis."""
    collapsed = " ".join(str(text).split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(0, limit - 3)].rstrip() + "..."


def _resource_summary(resources: Any, cap: int = _PLAN_RESOURCE_CAP) -> str:
    """Comma-joined ``type.name`` list for an opentofu component's resources.

    Tolerant of junk entries (skipped); appends ``(+N more)`` past ``cap``.
    """
    names: list[str] = []
    if isinstance(resources, list):
        for entry in resources:
            if not isinstance(entry, dict):
                continue
            rtype = entry.get("type")
            if not rtype or not isinstance(rtype, str):
                continue
            name = entry.get("name")
            names.append(f"{rtype}.{name}" if isinstance(name, str) and name else rtype)
    total = len(names)
    shown = ", ".join(names[:cap])
    if total > cap:
        shown += f" (+{total - cap} more)"
    return shown or "(no resources declared)"


def component_plan_text(
    spec: Any,
    max_components: int = 8,
    max_intent_chars: int = 240,
    max_chars: int = 4000,
) -> str:
    """Render a bounded plain-text plan listing EVERY component (card P0.2).

    Returns ``""`` for non-dict specs, dicts without a ``components`` list,
    or payloads with no usable component entries — callers gate on
    :func:`has_cm_component`. Pure/never-raises; deterministic and idempotent.
    """
    if not isinstance(spec, dict):
        return ""
    components = spec.get("components")
    if not isinstance(components, list):
        return ""
    usable = [c for c in components if isinstance(c, dict)]
    if not usable:
        return ""

    total = len(usable)
    lines = [
        "### Component plan (provisioning + configuration)",
        f"This generation spans {total} components. OpenTofu provisions the "
        "infrastructure;",
        "configuration-management components are converged by the platform "
        "AFTER apply",
        "(their playbooks/cookbooks are NOT generated in this coding pass).",
        "",
    ]
    for comp in usable[:max_components]:
        raw_id = comp.get("id")
        comp_id = raw_id if isinstance(raw_id, str) and raw_id.strip() else "comp"
        tool = comp.get("tool")
        ctool = tool if isinstance(tool, str) and tool else "unknown"
        if tool == "opentofu":
            lines.append(
                f"- {comp_id} [{ctool}]: {_resource_summary(comp.get('resources'))}"
            )
            continue
        intent = comp.get("intent")
        summary = (
            _clamp_single_line(intent, max_intent_chars)
            if isinstance(intent, str) and intent.strip()
            else "(no intent stated)"
        )
        lines.append(f"- {comp_id} [{ctool}]: {summary}")
        targets = comp.get("targets")
        if isinstance(targets, dict) and targets:
            rendered = " ".join(f"{k}={targets[k]}" for k in sorted(targets))
            lines.append(f"  targets: {rendered}")
    if total > max_components:
        lines.append(f"(+{total - max_components} more)")
    text = "\n".join(lines)
    if len(text) > max_chars:
        cut = text.rfind("\n", 0, max_chars)
        if cut <= 0:
            cut = max_chars
        text = text[:cut].rstrip() + _PLAN_TRUNCATION_MARKER
    return text
