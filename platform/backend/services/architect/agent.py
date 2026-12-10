# SPDX-License-Identifier: MPL-2.0
"""Architect agent: prompt -> shortlist -> constrained render -> validated options.

EVOLUTION-PLAN F3.3 (the WRITE half of the architect surface).

===============================================
THE ONE RULE THAT SHAPES EVERYTHING BELOW
===============================================
The agent SELECTS AND PARAMETERIZES from the curated catalog
(:mod:`services.architect.catalog`). It NEVER free-authors HCL. Every byte of
Infrastructure-as-Code in a proposal comes out of ``render_variant`` - reviewed
templates expanded through ``@@token@@`` substitution - so a proposal is
byte-reproducible from ``(prompt, params)`` and reviewable at the speed of a diff
rather than the speed of a token stream.

===============================================
THE PIPELINE
===============================================
1. **Intent** (:mod:`services.architect.intent`) - keyword-scored, LLM-assisted
   when a client is injected, never raising. ``unknown`` widens the shortlist to
   the whole catalog instead of betting on a guess.
2. **Shortlist** - recipes whose ``intent_class`` matches; every candidate scored
   by deterministic token overlap against the recipe title, description and
   variant titles.
3. **Instantiate** - for each surviving (recipe, variant) pair, parameters are
   extracted from the prompt with REGEX HEURISTICS (region codes, quoted names,
   "production" -> ``prod``, instance shapes, capacities, ports) and MERGED OVER
   the schema defaults. No model is required for this step.
4. **Constrain** - ``render_variant`` validates params and expands templates; a
   parameter fault marks THAT OPTION invalid instead of killing the proposal.
5. **Validate** - structural checks by default (brace balance, ``provider "aws"``,
   no leftover ``@@`` tokens, ``terraform {}`` block). Real ``tofu validate`` is
   available through :func:`validate_with_tofu` when the binary exists, and is
   opt-in because spawning a subprocess per option is not something a proposal
   endpoint should do reflexively.
6. **Price** - best effort through ``services.pricing.service``. Missing pricing
   service, unmappable spec or a throwing resolver all yield
   ``est_monthly_usd=None`` with LOW confidence and an explanatory note. Cost is
   never allowed to veto an architectural proposal.
7. **Rank and annotate (F3.4)** - :mod:`services.architect.ranking` re-orders
   COPIES of the options by real monthly cost (unpriced sinks last, flagged
   ``unpriced — fail-closed``), projects the annual figure and hangs the
   computed saving levers off each card. Enrichment is wrapped so that a broken
   heuristic degrades to ``levers_error`` on one option instead of killing the
   proposal.
8. **Persist** - ``architect_sessions`` + ``architect_options`` rows through the
   DB adapter when one exists, otherwise an in-process store. Responses SAY which
   happened (``persisted``), because pretending a write occurred is the kind of
   small lie that erodes trust in everything else the agent reports.

===============================================
DETERMINISM IS A FEATURE, NOT A NICETY
===============================================
Identical prompts produce identically ordered options (ties broken by slug then
variant key), identical params and byte-identical files. Downstream stages -
comparison grids, cost gates, approval audit trails - depend on being able to say
"this proposal is the same proposal tomorrow".
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from services.architect import catalog as _catalog
from services.architect.catalog import CatalogError, ParamValidationError
from services.architect.intent import (
    INTENT_CLASSES,
    aclassify_intent,
    resolve_llm,
    tokenize as _tokenize_words,
)
from services.architect.ranking import enrich_option, rank_options

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------

#: Hard ceiling on presented options. More cards than a human can compare is not
#: a richer proposal, it is noise dressed as choice.
MAX_OPTIONS: int = 6

#: Badge awarded to the single highest-ranked option.
BEST_MATCH_BADGE: str = "best-match"

#: Badge added to every option when the intent could not be established.
GENERAL_FIT_BADGE: str = "general-fit"

#: Binary probed by :func:`validate_with_tofu`. Overridable for environments that
#: ship OpenTofu under a different name.
TOFU_BINARY: str = os.getenv("TOFU_BINARY", "tofu")

#: Wall-clock budget for a real ``tofu init``/``validate`` run.
TOFU_TIMEOUT_SECONDS: float = 120.0

#: Option lifecycle markers surfaced to clients.
STATUS_READY: str = "ready"
STATUS_INVALID: str = "invalid"


def render_variant(slug: str, variant_key: str, params: Mapping[str, Any]) -> Dict[str, Any]:
    """Constrained render, delegated to the catalog AT CALL TIME.

    Indirection is deliberate and load-bearing: the agent must never bake in a
    stale reference to the renderer. Looking ``services.architect.catalog`` up on
    every call means a test double (or a future swappable renderer) is honoured
    immediately, and it keeps ONE render code path shared by preview, proposal
    and materialisation.
    """
    renderer = getattr(_catalog, "render_variant", None)
    if not callable(renderer):  # pragma: no cover - catalog defect
        raise CatalogError("the catalog exposes no render_variant callable")
    return renderer(slug, variant_key, dict(params or {}))


# ---------------------------------------------------------------------------
# Prompt text utilities (scoring)
# ---------------------------------------------------------------------------

#: Words that carry no architectural signal. Kept small on purpose: stripping too
#: aggressively empties short prompts, and an empty token set scores everything 0.
_STOPWORDS = frozenset(
    {
        "the", "and", "for", "with", "our", "we", "need", "needs", "please",
        "want", "would", "like", "some", "any", "into", "onto", "that", "this",
        "those", "these", "have", "has", "been", "were", "are", "was", "can",
        "could", "should", "shall", "will", "just", "very", "really", "also",
        "then", "than", "from", "about", "above", "over", "under", "again",
        "there", "their", "them", "they", "you", "your", "his", "her", "its",
        "let", "lets", "make", "makes", "made", "put", "set", "setup", "build",
        "building", "deploy", "deploys", "deploying", "deployment", "deployments",
        "create", "creates", "running", "run", "runs", "using", "use", "uses",
        "based", "way", "ways", "thing", "things", "stuff", "help", "me", "am",
    }
)

_MIN_TOKEN_LENGTH = 3


def significant_tokens(text: str) -> List[str]:
    """Alphanumeric tokens minus stopwords and fragments, in original order."""
    tokens: List[str] = []
    for token in _tokenize_words(text):
        if len(token) < _MIN_TOKEN_LENGTH or token in _STOPWORDS:
            continue
        tokens.append(token)
    return tokens


def _token_set(text: str) -> set:
    return set(significant_tokens(text))


def recipe_search_text(recipe: Mapping[str, Any]) -> str:
    """Everything a prompt could plausibly echo about one recipe."""
    chunks = [str(recipe.get("title") or ""), str(recipe.get("description") or "")]
    for variant in recipe.get("variants") or []:
        chunks.append(str(variant.get("title") or ""))
        notes = str(variant.get("notes") or "")
        chunks.append(notes[:160])
    chunks.append(str(recipe.get("slug") or "").replace("-", " "))
    return " ".join(chunks)


def score_recipe(prompt: str, recipe: Mapping[str, Any]) -> float:
    """Overlap between the prompt and a recipe's searchable text.

    Plain set intersection of significant tokens: no embeddings, no learned
    weights, no variance between runs. Crude, transparent and - crucially - the
    same answer today and next Tuesday, which is what makes a proposal auditable.
    """
    prompt_tokens = _token_set(prompt)
    if not prompt_tokens:
        return 0.0
    return float(len(prompt_tokens & _token_set(recipe_search_text(recipe))))


def variant_fit_bonus(prompt: str, variant: Mapping[str, Any]) -> float:
    """Extra credit when the prompt echoes a VARIANT's own wording.

    Weighted above the recipe-level overlap because a user who writes "Athena"
    has expressed a preference finer than "analytics".
    """
    prompt_tokens = _token_set(prompt)
    if not prompt_tokens:
        return 0.0
    title_tokens = _token_set(str(variant.get("title") or ""))
    notes_tokens = _token_set(str(variant.get("notes") or "")[:200])
    return 2.0 * float(len(prompt_tokens & title_tokens)) + float(
        len(prompt_tokens & notes_tokens)
    )


# ---------------------------------------------------------------------------
# Parameter hints (regex, no model)
# ---------------------------------------------------------------------------

_REGION_PATTERN = re.compile(
    r"\b((?:us|eu|ap|ca|sa|af|me|cn|il|ae)"
    r"-(?:north|south|east|west|central|northeast|southeast|northwest|northeast)"
    r"-[0-9][a-z]?)\b",
    re.IGNORECASE,
)
_QUOTED_NAME_PATTERN = re.compile(r"[\"'\u201c\u2018`]([^\"'\u201d\u2019`]{2,64})[\"'\u201d\u2019`]")
_INSTANCE_SHAPE_PATTERN = re.compile(
    r"\b((?:db\.)?(?:t|m|r|c|i|a|g|im|inf|mac)[0-9][a-z0-9]*"
    r"\.(?:nano|micro|small|medium|large|xlarge|[0-9]+xlarge))\b",
    re.IGNORECASE,
)
_CAPACITY_PATTERN = re.compile(
    r"\b([0-9]{1,3})\s+(?:instances?|replicas?|nodes?|hosts?|tasks?|machines?)\b",
    re.IGNORECASE,
)
_STORAGE_PATTERN = re.compile(r"\b([0-9]{2,5})\s*(?:gib|gb)\b", re.IGNORECASE)
_PORT_PATTERN = re.compile(r"\bports?\s+([0-9]{2,5})\b", re.IGNORECASE)
_TLS_REQUEST_PATTERN = re.compile(r"\b(https|tls|ssl|certificate)\b", re.IGNORECASE)
#: Explicit refusal wins over a stray mention of "HTTPS" somewhere in the sentence.
_TLS_REFUSAL_PATTERN = re.compile(
    r"\b(no|without|disable[sd]?|skip|drop|remove)\s+(the\s+)?"
    r"(https|tls|ssl|certificates?)\b",
    re.IGNORECASE,
)
_TLS_PLAINTEXT_PATTERN = re.compile(r"\b(insecure|plaintext|plain\s+http|http\s+only)\b", re.IGNORECASE)

#: Environment lanes, most specific first.
_ENVIRONMENT_WORDS: Tuple[Tuple[Tuple[str, ...], str], ...] = (
    (("production", "prod", "live", "prd"), "prod"),
    (("staging", "stage", "uat", "preprod", "pre-production"), "staging"),
    (("development", "develop", "sandbox", "scratch"), "dev"),
)

#: Property-name preferences per semantic slot. Ordered: first match wins, so the
#: most specific spellings come first and the loose suffix checks come last.
_SLOT_PROPERTY_NAMES: Dict[str, Tuple[str, ...]] = {
    "name": ("app_name", "org_name", "project_name", "stack_name", "service_name", "name"),
    "region": ("region", "aws_region", "primary_region"),
    "instance_type": ("instance_type", "compute_shape", "node_type", "worker_type"),
    "instance_class": ("db_instance_class", "instance_class", "database_instance_class"),
    "capacity": ("desired_capacity", "replica_count", "capacity", "worker_count"),
    "storage": ("allocated_storage", "storage_gb", "disk_gb"),
    "port": ("container_port", "app_port", "listener_port", "port"),
    "https": ("enable_https", "tls_enabled", "https"),
    "environment": ("environment", "stage", "deployment_lane", "lane"),
    "warehouse": ("warehouse_size", "size"),
}


def _slot_candidates(slot: str, schema: Mapping[str, Any]) -> List[str]:
    """Schema property names eligible for ``slot``, most-preferred first."""
    properties = schema.get("properties") or {}
    if not isinstance(properties, Mapping):
        return []
    names = list(properties.keys())
    preferred = [name for name in _SLOT_PROPERTY_NAMES.get(slot, ()) if name in names]
    leftovers: List[str] = []
    for name in names:
        if name in preferred:
            continue
        lowered = name.lower()
        if slot == "name" and (lowered.endswith("_name") or lowered == "name"):
            leftovers.append(name)
        elif slot == "region" and lowered.endswith("region"):
            leftovers.append(name)
        elif slot == "instance_type" and ("instance_type" in lowered or "shape" in lowered):
            leftovers.append(name)
        elif slot == "instance_class" and "instance_class" in lowered:
            leftovers.append(name)
        elif slot == "capacity" and (
            "capacity" in lowered or "replica" in lowered or "desired" in lowered
        ):
            leftovers.append(name)
        elif slot == "storage" and "storage" in lowered:
            leftovers.append(name)
        elif slot == "port" and lowered.endswith("port"):
            leftovers.append(name)
        elif slot == "https" and ("https" in lowered or "tls" in lowered):
            leftovers.append(name)
        elif slot == "environment" and lowered in ("environment", "stage", "lane"):
            leftovers.append(name)
        elif slot == "warehouse" and "warehouse" in lowered:
            leftovers.append(name)
    return preferred + leftovers


def _required_names(schema: Mapping[str, Any]) -> List[str]:
    required = schema.get("required") or []
    if not isinstance(required, (list, tuple)):
        return []
    return [str(name) for name in required]


def _preferred_name_slots(schema: Mapping[str, Any]) -> List[str]:
    """Properties eligible to carry the stack/application name, best first.

    REQUIRED string properties lead the list: if a recipe insists on ``org_name``
    then that - not some optional ``display_name`` - is the slot a prompt-derived
    name has to fill, or the render fails on a missing required field.
    """
    properties = schema.get("properties") or {}
    ordered: List[str] = []
    for name in _required_names(schema):
        subschema = properties.get(name) if isinstance(properties, Mapping) else None
        if isinstance(subschema, Mapping) and str(subschema.get("type") or "string") == "string":
            ordered.append(name)
    for name in _slot_candidates("name", schema):
        if name not in ordered:
            ordered.append(name)
    return ordered


def _sanitize_dns_name(raw: str, fallback: str = "app") -> str:
    """Force an arbitrary string into a lowercase, DNS-friendly identifier."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", str(raw or "").lower()).strip("-")
    cleaned = re.sub(r"-{2,}", "-", cleaned)[:24].strip("-")
    if len(cleaned) < 2:
        cleaned = f"{cleaned}{fallback}"[:24].strip("-") or fallback
    return cleaned


#: Words that describe the SHAPE of the request rather than the THING being built.
#: They are excluded from derived names because "https-stack" or "docker-app"
#: tells a reviewer nothing they could not read off the prompt itself.
_NAME_BLOCKLIST = frozenset(
    {
        "https", "http", "tls", "ssl", "aws", "cloud", "server", "servers",
        "service", "services", "application", "applications", "app", "apps",
        "website", "websites", "internet", "online", "offline", "infra",
        "infrastructure", "platform", "solution", "solutions", "system",
        "systems", "environment", "environments", "production", "prod",
        "staging", "stage", "dev", "develop", "development", "sandbox",
        "today", "tomorrow", "soon", "guys", "team", "teams", "company",
        "customer", "customers", "user", "users", "traffic", "workload",
        "workloads", "stack", "thing", "things", "stuff", "good", "nice",
        "better", "quick", "fast", "cheap", "simple", "easy", "please",
        "thanks", "thank", "hello", "hi", "hey", "yes", "yeah", "okay",
    }
)


def derive_stack_name(prompt: str) -> str:
    """Deterministic stand-in name when the prompt quotes nothing.

    A proposal must render SOMETHING, and rendering demands the schema's required
    name parameter. Rather than leaving the option invalid (technically correct,
    useless to the reader) a word lifted from the prompt becomes the name: stable
    for a given prompt, obviously synthetic, trivially renamed later. Jargon and
    filler ("docker", "https", "please") are DEPRIORITISED in favour of whatever
    the author actually called the thing.
    """
    tokens = significant_tokens(prompt)
    if not tokens:
        return "iacgenie-stack"

    pools = (
        [token for token in tokens if token not in _NAME_BLOCKLIST and len(token) >= 4],
        [token for token in tokens if token not in _NAME_BLOCKLIST],
        tokens,
    )
    for pool in pools:
        if pool:
            best = max(range(len(pool)), key=lambda idx: (len(pool[idx]), -idx))
            return _sanitize_dns_name(pool[best], fallback="stack")
    return "iacgenie-stack"


def _detect_environment(prompt: str) -> Optional[str]:
    lowered = str(prompt or "").lower()
    for needles, lane in _ENVIRONMENT_WORDS:
        for needle in needles:
            if re.search(rf"(?<![a-z0-9]){re.escape(needle)}(?![a-z0-9])", lowered):
                return lane
    return None


def _coerce_hint(prop_schema: Any, raw: Any) -> Optional[Any]:
    """Cast a scraped string onto the declared type, or reject it.

    Enums and ranges are ENFORCED, not advisory: a prompt saying "run us in
    eu-paris-9" must not smuggle a nonsensical region into rendered HCL. Rejected
    hints disappear silently (logged), because dropping one knob beats poisoning
    the whole proposal.
    """
    if not isinstance(prop_schema, Mapping):
        return raw
    declared = str(prop_schema.get("type") or "string")
    value: Optional[Any] = raw

    if declared == "boolean":
        if isinstance(value, bool):
            pass
        elif isinstance(value, str):
            lowered = value.strip().lower()
            if lowered in ("true", "yes", "on", "enabled", "1"):
                value = True
            elif lowered in ("false", "no", "off", "disabled", "0"):
                value = False
            else:
                return None
        else:
            return None
    elif declared == "integer":
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            pass
        elif isinstance(value, float) and float(value).is_integer():
            value = int(value)
        elif isinstance(value, str) and re.fullmatch(r"[+-]?[0-9]+", value.strip()):
            value = int(value.strip())
        else:
            return None
    elif declared == "number":
        if isinstance(value, bool):
            return None
        try:
            value = float(value)
        except (TypeError, ValueError):
            return None
    elif declared == "array":
        if isinstance(value, (list, tuple)):
            value = list(value)
        elif isinstance(value, str):
            value = [item.strip() for item in value.split(",") if item.strip()]
        else:
            return None
    else:  # string (and anything unexpected: keep text form)
        if isinstance(value, bool):
            value = "true" if value else "false"
        value = str(value)

    enum = prop_schema.get("enum")
    if isinstance(enum, (list, tuple)) and enum and value not in enum:
        logger.debug("dropping hint %r: not in enum %s", value, list(enum))
        return None
    minimum = prop_schema.get("minimum")
    if isinstance(minimum, (int, float)) and not isinstance(value, bool):
        try:
            if value < minimum:
                return None
        except TypeError:
            return None
    maximum = prop_schema.get("maximum")
    if isinstance(maximum, (int, float)) and not isinstance(value, bool):
        try:
            if value > maximum:
                return None
        except TypeError:
            return None
    return value


def extract_param_hints(recipe: Mapping[str, Any], prompt: str) -> Dict[str, Any]:
    """Regex-scraped parameter hints for one recipe, keyed by schema property.

    Deliberately conservative: a hint is emitted only when the prompt expresses
    the value UNAMBIGUOUSLY (a recognisable region code, a quoted name, an
    explicit instance shape). Everything unspecified falls through to the schema
    default, which is exactly the behaviour a reviewer expects from a template.
    """
    schema = recipe.get("param_schema") or {}
    if not isinstance(schema, Mapping):
        return {}
    text = str(prompt or "")
    lowered = text.lower()
    hints: Dict[str, Any] = {}

    def offer(slot: str, raw: Any) -> None:
        """Attach ``raw`` to the first eligible property, coercing as we go."""
        for name in _slot_candidates(slot, schema):
            if name in hints:
                continue
            coerced = _coerce_hint((schema.get("properties") or {}).get(name), raw)
            if coerced is not None:
                hints[name] = coerced
                return

    # --- region ------------------------------------------------------------
    region_match = _REGION_PATTERN.search(lowered)
    if region_match:
        offer("region", region_match.group(1).lower())

    # --- primary name (quoted first, then a derived fallback) ---------------
    name_slot = _preferred_name_slots(schema)
    if name_slot:
        quoted = _QUOTED_NAME_PATTERN.search(text)
        candidate = quoted.group(1) if quoted else derive_stack_name(text)
        sanitized = _sanitize_dns_name(candidate)
        for name in name_slot:
            coerced = _coerce_hint((schema.get("properties") or {}).get(name), sanitized)
            if coerced is not None:
                hints[name] = coerced
                break

    # --- compute shape -----------------------------------------------------
    shape = _INSTANCE_SHAPE_PATTERN.search(text)
    if shape:
        offer("instance_type", shape.group(1).lower())
        offer("instance_class", shape.group(1).lower())

    # --- capacity / storage / port ----------------------------------------
    capacity = _CAPACITY_PATTERN.search(text)
    if capacity:
        offer("capacity", int(capacity.group(1)))
    storage = _STORAGE_PATTERN.search(text)
    if storage:
        offer("storage", int(storage.group(1)))
    port = _PORT_PATTERN.search(text)
    if port:
        offer("port", int(port.group(1)))

    # --- TLS posture ------------------------------------------------------
    # Silence means NOTHING here: the schema default (encrypted) stands unless
    # the prompt positively asks for TLS or explicitly refuses it. Flipping a
    # secure default off because somebody forgot to mention certificates would
    # be the agent weakening its own guardrails.
    https_slot = _slot_candidates("https", schema)
    if https_slot:
        refusal = bool(
            _TLS_REFUSAL_PATTERN.search(text) or _TLS_PLAINTEXT_PATTERN.search(text)
        )
        requested = bool(_TLS_REQUEST_PATTERN.search(text)) and not refusal
        if refusal or requested:
            for name in https_slot:
                coerced = _coerce_hint((schema.get("properties") or {}).get(name), requested)
                if coerced is not None:
                    hints[name] = requested
                    break

    # --- environment lane --------------------------------------------------
    lane = _detect_environment(text)
    if lane:
        offer("environment", lane)

    # --- warehouse sizing --------------------------------------------------
    warehouse_sizes = {"small": "Small", "medium": "Medium", "large": "Large"}
    warehouse_match = re.search(
        r"\b(small|medium|large)\s+(?:warehouse|cluster|namespace)\b", lowered
    )
    if warehouse_match:
        offer("warehouse", warehouse_sizes[warehouse_match.group(1)])

    return hints



def build_params(recipe: Mapping[str, Any], prompt: str) -> Dict[str, Any]:
    """Normalized parameters: schema defaults UNDER scraped hints.

    Defaults come from :func:`~services.architect.schema_utils.apply_defaults` so
    the result is complete-but-honest (required fields are never invented by the
    merger - they arrive from :func:`extract_param_hints`, which always supplies a
    derived name).
    """
    schema = recipe.get("param_schema") or {}
    base = _catalog.apply_defaults(schema, {})
    merged: Dict[str, Any] = dict(base)
    merged.update(extract_param_hints(recipe, prompt))
    return merged


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _default_validate(files: Mapping[str, str]) -> Dict[str, Any]:
    """Structural sanity checks on rendered files - the default verdict.

    These are CHEAP and TOTAL: they catch the failure modes that actually bite
    (half-expanded templates, unbalanced blocks, a missing provider stanza)
    without needing a compiler. A real ``tofu validate`` needs the binary and the
    files on disk, which is :func:`validate_with_tofu`'s job.

    Returns:
        ``{"valid": bool, "checks": [str, ...], "problems": [str, ...]}``.
    """
    files = dict(files or {})
    checks: List[str] = []
    problems: List[str] = []

    if not files:
        problems.append("no files were rendered")
    checks.append(f"files_rendered: {'ok' if files else 'FAILED'} ({len(files)} file(s))")

    for relative in sorted(files):
        content = str(files[relative])
        opens = content.count("{")
        closes = content.count("}")
        if opens != closes:
            problems.append(
                f"{relative}: unbalanced braces ({opens} '{{' vs {closes} '}}')"
            )
        if "@@" in content:
            problems.append(f"{relative}: unresolved @@placeholder@@ token remains")
    checks.append(
        "brace_balance/placeholders: "
        + ("ok" if not problems else "FAILED")
    )

    blob = "\n".join(str(content) for content in files.values())
    has_provider = 'provider "aws"' in blob
    if not has_provider:
        problems.append('no \'provider "aws"\' block among rendered files')
    checks.append(f"aws_provider_block: {'ok' if has_provider else 'FAILED'}")

    has_terraform_block = "terraform {" in blob
    if not has_terraform_block:
        problems.append("no terraform {} block among rendered files")
    checks.append(
        f"terraform_required_block: {'ok' if has_terraform_block else 'FAILED'}"
    )

    return {"valid": not problems, "checks": checks, "problems": problems}


_SAFE_RELATIVE = re.compile(r"^[A-Za-z0-9_./-]+$")


def _write_files(files: Mapping[str, str], destination: pathlib.Path) -> List[str]:
    """Materialise rendered files under ``destination`` (traversal-safe)."""
    written: List[str] = []
    for relative, content in dict(files or {}).items():
        cleaned = str(relative).replace("\\", "/").strip("/")
        if not cleaned or ".." in pathlib.PurePosixPath(cleaned).parts:
            logger.warning("skipping unsafe artifact path '%s'", relative)
            continue
        target = destination / cleaned
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(content), encoding="utf-8")
        written.append(cleaned)
    return written


def validate_with_tofu(files: Mapping[str, str], workdir: Any = None) -> Dict[str, Any]:
    """Real ``tofu init -backend=false`` + ``tofu validate`` over rendered files.

    Opt-in by necessity: it needs the OpenTofu binary AND writable disk, neither
    of which a proposal endpoint should assume. Where the binary is absent the
    answer is HONEST ABOUT ITS OWN BLINDNESS - ``valid=None`` (not ``False``:
    nothing was found WRONG, nothing was checked RIGHT), ``skipped=True`` and a
    check line saying exactly that.

    Args:
        files: Relative-path -> content mapping from ``render_variant``.
        workdir: Destination directory. ``None`` allocates a temporary one that
            is removed on return.

    Returns:
        ``{"valid": bool|None, "skipped": bool, "checks": [...], ...}``. Never
        raises: a missing binary or a crashed subprocess is a degraded verdict,
        not an outage.
    """
    if shutil.which(TOFU_BINARY) is None:
        return {
            "valid": None,
            "skipped": True,
            "checks": ["tofu binary not available \u2014 structural checks only"],
            "binary": TOFU_BINARY,
        }

    context: Optional[tempfile.TemporaryDirectory] = None
    if workdir is None:
        context = tempfile.TemporaryDirectory(prefix="iacgenie-architect-")
        base = pathlib.Path(context.name)
    else:
        base = pathlib.Path(str(workdir))
        base.mkdir(parents=True, exist_ok=True)

    checks: List[str] = []
    try:
        written = _write_files(files, base)
        checks.append(f"artifacts_written: ok ({len(written)} file(s))")
        steps = (
            [TOFU_BINARY, "init", "-backend=false", "-input=false", "-no-color"],
            [TOFU_BINARY, "validate", "-no-color", "-json=false"],
        )
        logs: List[str] = []
        for argv in steps:
            try:
                completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
                    argv,
                    cwd=str(base),
                    capture_output=True,
                    text=True,
                    timeout=TOFU_TIMEOUT_SECONDS,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                checks.append(f"{' '.join(argv[:2])}: FAILED ({exc})")
                return {
                    "valid": False,
                    "skipped": False,
                    "checks": checks,
                    "workdir": str(base),
                    "error": str(exc),
                }
            tail = (completed.stdout or "") + (completed.stderr or "")
            logs.append("\n".join(tail.strip().splitlines()[-20:]))
            if completed.returncode != 0:
                checks.append(f"{' '.join(argv[:2])}: FAILED (exit {completed.returncode})")
                return {
                    "valid": False,
                    "skipped": False,
                    "checks": checks,
                    "workdir": str(base),
                    "logs": logs,
                }
            checks.append(f"{' '.join(argv[:2])}: ok")
        return {
            "valid": True,
            "skipped": False,
            "checks": checks,
            "workdir": str(base),
            "logs": logs,
        }
    finally:
        if context is not None:
            context.cleanup()


def _normalise_validation(raw: Any, fallback_note: str) -> Dict[str, Any]:
    """Coerce whatever a custom validator returned into the documented shape."""
    if isinstance(raw, Mapping):
        payload = dict(raw)
        payload.setdefault("valid", bool(payload.get("valid")))
        checks = payload.get("checks")
        payload["checks"] = list(checks) if isinstance(checks, (list, tuple)) else []
        return payload
    return {"valid": bool(raw), "checks": [fallback_note]}


# ---------------------------------------------------------------------------
# Pricing (best effort, never decisive)
# ---------------------------------------------------------------------------

PRICING_UNAVAILABLE_NOTE = "pricing service unavailable"
NO_DERIVED_SPEC_NOTE = "no pricing mapping derivable from the variant parameters"
PRICING_FAILED_NOTE = "pricing lookup failed"


def _import_estimator() -> Callable[..., Any]:
    """Fetch ``estimate_from_specs`` late, so its absence is survivable."""
    module = importlib.import_module("services.pricing.service")
    estimator = getattr(module, "estimate_from_specs", None)
    if not callable(estimator):
        raise ImportError("services.pricing.service.estimate_from_specs is not callable")
    return estimator


#: Variant -> (pricing service, parameter that names its shape). A variant with a
#: ``None`` shape parameter has no single billable dimension we can honestly
#: claim, so it stays UNKNOWN rather than borrowing another variant's price.
_VARIANT_SHAPES: Dict[str, Tuple[str, Optional[str]]] = {
    "ec2-asg": ("AmazonEC2", "instance_type"),
    "ecs-fargate": ("AmazonECS", None),
    "lambda-apigw": ("AWSLambda", None),
    "rds-postgres": ("AmazonRDS", "db_instance_class"),
    "aurora-serverless-v2": ("AmazonRDS", "db_instance_class"),
    "dynamodb": ("AmazonDynamoDB", None),
    "s3-glue-athena": ("AmazonAthena", None),
    "emr-serverless": ("AmazonEMR", None),
    "redshift-serverless": ("AmazonRedshift", "warehouse_size"),
}

#: Schema parameter name -> spec key the pricing resolver understands.
_SHAPE_SPEC_KEYS: Dict[str, str] = {
    "instance_type": "instance_type",
    "db_instance_class": "instance_class",
    "warehouse_size": "warehouse_size",
}


def crude_spec(
    recipe_slug: str, variant_key: str, params: Mapping[str, Any]
) -> Optional[Dict[str, Any]]:
    """Reduce one option to a single crude, priceable resource spec.

    Honesty over completeness: only the compute/database shape the variant
    ACTUALLY parameterizes is claimed. Claiming a whole topology from one line
    item would inflate confidence in a number nobody measured, and pretending an
    unpriceable variant costs something is precisely the fabrication the
    fail-closed pricing doctrine (F3.1a/F3.2) exists to prevent.

    Returns:
        A spec dictionary, or ``None`` when no honest mapping exists.
    """
    region = str(params.get("region") or "us-east-1")
    service, shape_param = _VARIANT_SHAPES.get(str(variant_key), (None, None))

    if service and shape_param:
        value = params.get(shape_param)
        if value:
            return {
                "service": service,
                "region": region,
                _SHAPE_SPEC_KEYS.get(shape_param, shape_param): str(value),
            }
        # Known service but no shape declared: fall through to the generic
        # inference below rather than guessing a quantity.
    elif service and str(variant_key) == "ec2-asg" and params.get("instance_type"):
        return {
            "service": service,
            "region": region,
            "instance_type": str(params.get("instance_type")),
        }

    instance_class = params.get("db_instance_class")
    if instance_class:
        return {
            "service": "AmazonRDS",
            "region": region,
            "instance_class": str(instance_class),
        }
    instance_type = params.get("instance_type")
    if instance_type and str(variant_key) == "ec2-asg":
        return {"service": "AmazonEC2", "region": region, "instance_type": str(instance_type)}
    return None


async def price_options(options: List[Dict[str, Any]], adapter: Any = None) -> None:
    """Annotate prepared options with cost figures IN PLACE.

    Mutates each option's ``est_monthly_usd`` / ``confidence`` / ``note``. Every
    failure mode - no pricing module, an unmappable spec, a resolver blow-up -
    resolves to ``est_monthly_usd=None`` with LOW confidence and a note saying
    why, because a missing number is recoverable and a fabricated one is not.
    """
    if not options:
        return

    indexed: List[Tuple[int, Dict[str, Any]]] = []
    for index, option in enumerate(options):
        spec = crude_spec(
            str(option.get("recipe_slug")), str(option.get("variant_key")), option.get("params") or {}
        )
        if spec is None:
            option["est_monthly_usd"] = None
            option["confidence"] = "low"
            option["note"] = NO_DERIVED_SPEC_NOTE
            continue
        option["_spec"] = spec
        indexed.append((index, spec))

    if not indexed:
        return

    try:
        estimator = _import_estimator()
    except ImportError as exc:
        # Degraded but honest: no module, no number, and a note saying so.
        logger.info("pricing unavailable (%s); proposals carry no cost figure", exc)
        for option in options:
            option.pop("_spec", None)
            option["est_monthly_usd"] = None
            option["est_annual_usd"] = None
            option["confidence"] = "low"
            option["note"] = PRICING_UNAVAILABLE_NOTE
        return

    specs = [spec for _, spec in indexed]
    try:
        document = await _drain(estimator(specs, adapter=adapter))
    except Exception as exc:  # noqa: BLE001 - cost must never block a proposal
        logger.warning("pricing lookup failed (%s); continuing without estimates", exc)
        for option in options:
            if "_spec" in option:
                option["est_monthly_usd"] = None
                option["est_annual_usd"] = None
                option["confidence"] = "low"
                option["note"] = PRICING_FAILED_NOTE
                option.pop("_spec", None)
        return

    breakdown = document.get("breakdown") if isinstance(document, Mapping) else None
    breakdown = list(breakdown) if isinstance(breakdown, (list, tuple)) else []
    for position, (index, spec) in enumerate(indexed):
        option = options[index]
        option.pop("_spec", None)
        option["est_monthly_usd"] = None
        option["est_annual_usd"] = None
        option["confidence"] = "low"
        if position >= len(breakdown):
            option["note"] = PRICING_FAILED_NOTE
            continue
        entry = breakdown[position]
        quote = entry.get("quote") if isinstance(entry, Mapping) else None
        quote = quote if isinstance(quote, Mapping) else {}
        # Keep the line item itself: the comparison grid (F3.4) shows WHY a card
        # costs what it costs, and re-deriving that later means pricing twice.
        option["cost_breakdown"] = {"spec": dict(spec), "quote": dict(quote)}
        if str(quote.get("price_status")) == "known" and quote.get("monthly_usd") is not None:
            try:
                option["est_monthly_usd"] = round(float(quote.get("monthly_usd")), 2)
                option["est_annual_usd"] = round(option["est_monthly_usd"] * 12.0, 2)
                option["confidence"] = "medium"
                option["note"] = (
                    "crude single-line estimate from the variant's compute shape"
                )
            except (TypeError, ValueError):
                option["est_monthly_usd"] = None
                option["note"] = PRICING_FAILED_NOTE
        else:
            option["note"] = str(quote.get("note") or "no price term for this shape")
    for option in options:
        option.pop("_spec", None)


# ---------------------------------------------------------------------------
# Persistence (adapter when present, honest in-memory otherwise)
# ---------------------------------------------------------------------------

_INSERT_SESSION_SQL = """
            INSERT INTO architect_sessions (
                id, project_id, prompt, status, created_by, created_at
            ) VALUES (
                %(id)s, %(project_id)s, %(prompt)s, %(status)s, %(created_by)s,
                %(created_at)s
            )
            ON CONFLICT (id) DO UPDATE SET
                project_id = EXCLUDED.project_id,
                prompt = EXCLUDED.prompt,
                status = EXCLUDED.status,
                created_by = EXCLUDED.created_by
""".strip()

_INSERT_OPTION_SQL = """
            INSERT INTO architect_options (
                id, session_id, recipe_slug, variant_key, title, badges_json,
                est_monthly_usd, est_annual_usd, cost_breakdown_json, levers_json,
                confidence, rendered_artifact_path, selected_at, created_at
            ) VALUES (
                %(id)s, %(session_id)s, %(recipe_slug)s, %(variant_key)s, %(title)s,
                %(badges_json)s, %(est_monthly_usd)s, %(est_annual_usd)s,
                %(cost_breakdown_json)s, %(levers_json)s, %(confidence)s,
                %(rendered_artifact_path)s, %(selected_at)s, %(created_at)s
            )
            ON CONFLICT (session_id, recipe_slug, variant_key) DO UPDATE SET
                title = EXCLUDED.title,
                badges_json = EXCLUDED.badges_json,
                est_monthly_usd = EXCLUDED.est_monthly_usd,
                est_annual_usd = EXCLUDED.est_annual_usd,
                cost_breakdown_json = EXCLUDED.cost_breakdown_json,
                levers_json = EXCLUDED.levers_json,
                confidence = EXCLUDED.confidence,
                created_at = EXCLUDED.created_at
""".strip()

_SELECT_SESSION_SQL = (
    "SELECT id, project_id, prompt, status, created_by, created_at "
    "FROM architect_sessions WHERE id = %(id)s"
)
_SELECT_OPTIONS_SQL = (
    "SELECT id, session_id, recipe_slug, variant_key, title, badges_json, "
    "est_monthly_usd, est_annual_usd, cost_breakdown_json, levers_json, "
    "confidence, rendered_artifact_path, selected_at, created_at "
    "FROM architect_options WHERE session_id = %(session_id)s "
    "ORDER BY created_at ASC, id ASC"
)
_MARK_OPTION_SELECTED_SQL = (
    "UPDATE architect_options SET selected_at = %(selected_at)s "
    "WHERE id = %(option_id)s AND session_id = %(session_id)s"
)
_SET_SESSION_STATUS_SQL = (
    "UPDATE architect_sessions SET status = %(status)s WHERE id = %(id)s"
)

_SESSION_COLUMNS = ("id", "project_id", "prompt", "status", "created_by", "created_at")
_OPTION_COLUMNS = (
    "id", "session_id", "recipe_slug", "variant_key", "title", "badges_json",
    "est_monthly_usd", "est_annual_usd", "cost_breakdown_json", "levers_json",
    "confidence", "rendered_artifact_path", "selected_at", "created_at",
)


class ProposalStore:
    """Process-local session/option store with an optional SQL projection.

    WHY TWO TIERS
    -------------
    ``architect_options`` (migration 015) stores identity, badges, cost and
    confidence - but NOT the rendered files or the normalized parameters, which
    is deliberate: megabytes of HCL do not belong in a comparison-grid table.
    Until F3.6 materialises artifacts to durable storage, the bytes live here for
    the life of the process. Consequences are reported rather than hidden: a read
    served from the database alone sets ``artifacts_available=False``.

    Thread-safety note: guarded by a lock purely so concurrent requests cannot
    interleave a read-modify-write of the same session. Durability is NOT implied.
    """

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._sessions: Dict[str, Dict[str, Any]] = {}
        self._options: Dict[str, Dict[str, Any]] = {}

    # -- writes ----------------------------------------------------------
    async def save(
        self, adapter: Any, session: Mapping[str, Any], options: Sequence[Mapping[str, Any]]
    ) -> bool:
        """Record a proposal; returns True only when the DB really took it."""
        session_id = str(session["id"])
        async with self._lock:
            self._sessions[session_id] = dict(session)
            for option in options:
                self._options[str(option["id"])] = dict(option)

        if adapter is None:
            return False

        persisted = True
        try:
            await _execute(adapter, _INSERT_SESSION_SQL, _session_params(dict(session)))
            for option in options:
                await _execute(adapter, _INSERT_OPTION_SQL, _option_params(dict(option)))
        except Exception as exc:  # noqa: BLE001 - report, never fake success
            logger.warning("architect persistence failed for %s: %s", session_id, exc)
            persisted = False
        return persisted

    async def mark_selected(
        self,
        adapter: Any,
        session_id: str,
        option_id: str,
        moment: datetime,
    ) -> bool:
        """Stamp an option as chosen and flip the session to ``selected``."""
        async with self._lock:
            cached = self._options.get(str(option_id))
            session = self._sessions.get(str(session_id))
            if cached is not None:
                cached["selected_at"] = moment.isoformat()
            if session is not None:
                session["status"] = "selected"

        if adapter is None:
            return False
        try:
            await _execute(
                adapter,
                _MARK_OPTION_SELECTED_SQL,
                {
                    "option_id": str(option_id),
                    "session_id": str(session_id),
                    "selected_at": moment,
                },
            )
            await _execute(
                adapter,
                _SET_SESSION_STATUS_SQL,
                {"id": str(session_id), "status": "selected"},
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("selection persistence failed (%s/%s): %s", session_id, option_id, exc)
            return False
        return True

    # -- reads -----------------------------------------------------------
    def cached_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        return self._sessions.get(str(session_id))

    def cached_options(self, session_id: str) -> List[Dict[str, Any]]:
        return [
            dict(option)
            for option in self._options.values()
            if str(option.get("session_id")) == str(session_id)
        ]


#: Single process-wide store: the router constructs a fresh agent per request, so
#: a per-instance store would lose every previous proposal instantly.
PROPOSAL_STORE = ProposalStore()


def _session_params(session: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "id": str(session["id"]),
        "project_id": str(session.get("project_id") or ""),
        "prompt": str(session.get("prompt") or ""),
        "status": str(session.get("status") or "proposed"),
        "created_by": session.get("created_by"),
        "created_at": session.get("created_at_dt") or _utcnow(),
    }


def _option_params(option: Mapping[str, Any]) -> Dict[str, Any]:
    est = option.get("est_monthly_usd")
    annual = None
    if isinstance(est, (int, float)) and not isinstance(est, bool):
        # 12 months, 4 decimal places: the column is NUMERIC(12, 4) and the
        # projection must agree with the figure the ranking pass showed.
        annual = round(float(est) * 12.0, 4)
    return {
        "id": str(option["id"]),
        "session_id": str(option["session_id"]),
        "recipe_slug": str(option["recipe_slug"]),
        "variant_key": str(option["variant_key"]),
        "title": str(option.get("title") or ""),
        "badges_json": json.dumps(list(option.get("badges") or [])),
        "est_monthly_usd": float(est) if isinstance(est, (int, float)) and not isinstance(est, bool) else None,
        "est_annual_usd": annual,
        "cost_breakdown_json": json.dumps(option.get("cost_breakdown") or {}),
        # Levers = the concrete, quantified knobs a reviewer can turn (F3.4).
        # They are DERIVED from the rendered files + params, so persisting the
        # derived list keeps the stored row reproducible without storing HCL.
        "levers_json": json.dumps(_serialisable_levers(option.get("levers"))),
        "confidence": option.get("confidence"),
        "rendered_artifact_path": option.get("rendered_artifact_path"),
        "selected_at": option.get("selected_at_dt"),
        "created_at": option.get("created_at_dt") or _utcnow(),
    }


def _lever_rates() -> Optional[Dict[Tuple[str, str, str], float]]:
    """Rate table shared by every option in one proposal (``None`` = unavailable).

    Built ONCE per proposal so all cards are judged against the same snapshot,
    and so a missing pricing package degrades to ``None`` - which tells
    :func:`services.architect.ranking.enrich_option` to try for itself rather
    than handing it an empty table that would silently suppress every lever.
    """
    try:
        from services.pricing.levers import build_rate_table

        return build_rate_table()
    except Exception as exc:  # noqa: BLE001 - levers cope without rates
        logger.info("lever rate table unavailable (%s)", exc)
        return None


def _serialisable_levers(levers: Any) -> List[Dict[str, Any]]:
    """Keep only well-formed lever records; JSON must never see garbage."""
    cleaned: List[Dict[str, Any]] = []
    for lever in levers if isinstance(levers, (list, tuple)) else []:
        if isinstance(lever, Mapping):
            cleaned.append({str(key): value for key, value in lever.items()})
    return cleaned


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def _execute(adapter: Any, sql: str, params: Optional[Dict[str, Any]] = None) -> Any:
    """Run SQL through whichever verb the adapter exposes (sync or async)."""
    for verb in ("execute_command", "execute_query"):
        runner = getattr(adapter, verb, None)
        if runner is None:
            continue
        result = runner(sql, params or {})
        if hasattr(result, "__await__"):
            return await result
        return result
    raise RuntimeError("adapter exposes neither execute_command nor execute_query")


async def _drain(awaitable: Any) -> Any:
    if hasattr(awaitable, "__await__"):
        return await awaitable
    return awaitable


def _decode_json(raw: Any, fallback: Any) -> Any:
    """Accept JSON text (Postgres) or an already-decoded value (fake adapters)."""
    if raw is None:
        return fallback
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return fallback


def _row_to_dict(row: Any, columns: Sequence[str]) -> Dict[str, Any]:
    values = list(row) if isinstance(row, (tuple, list)) else [row]
    payload: Dict[str, Any] = {}
    for index, column in enumerate(columns):
        payload[column] = values[index] if index < len(values) else None
    return payload


def _stamp(moment: Any) -> Optional[str]:
    """Normalise timestamps coming from memory, Postgres or JSON into ISO text."""
    if moment is None:
        return None
    if isinstance(moment, datetime):
        return moment.isoformat()
    return str(moment)


# ---------------------------------------------------------------------------
# Shortlisting
# ---------------------------------------------------------------------------


def shortlist_recipes(intent: str, recipes: Optional[Sequence[Mapping[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Recipes eligible for ``intent``; ``unknown`` admits the WHOLE catalog.

    Widening on uncertainty is the safe direction: showing slightly-too-many
    recipes (each badged ``general-fit``) beats confidently presenting three
    irrelevant ones and letting a tired reviewer wave them through.
    """
    manifests = list(recipes) if recipes is not None else _catalog.load_catalog()
    wanted = str(intent or "unknown")
    if wanted == "unknown":
        return [dict(recipe) for recipe in manifests]
    return [dict(recipe) for recipe in manifests if recipe.get("intent_class") == wanted]


def rank_candidates(
    prompt: str,
    recipes: Sequence[Mapping[str, Any]],
    max_options: int = MAX_OPTIONS,
) -> List[Dict[str, Any]]:
    """Flatten (recipe x variant) into a deterministic, score-ordered shortlist.

    Tie-breaking is by slug then variant key so two identical processes - or the
    same process after a restart - agree on card order. Without that promise the
    "best match" badge would be a lottery and screenshots would never match.
    """
    candidates: List[Dict[str, Any]] = []
    for recipe in recipes:
        recipe_score = score_recipe(prompt, recipe)
        for variant in recipe.get("variants") or []:
            candidates.append(
                {
                    "recipe": recipe,
                    "variant": variant,
                    "score": recipe_score + variant_fit_bonus(prompt, variant),
                }
            )
    candidates.sort(
        key=lambda item: (
            -float(item["score"]),
            str(item["recipe"].get("slug")),
            str(item["variant"].get("key")),
        )
    )
    return candidates[: max(0, int(max_options))]


# ---------------------------------------------------------------------------
# The agent
# ---------------------------------------------------------------------------


class ArchitectAgent:
    """Turns a prompt into a small menu of vetted, priced, selectable options.

    Constructor arguments are all optional by design: ``llm=None`` selects the
    lazy local-model bridge (whose failures degrade to keywords), ``adapter=None``
    selects the in-process store, and ``validator=None`` selects the structural
    checks. Dependency injection exists so tests - and air-gapped installs - can
    pin every one of those seams explicitly.
    """

    def __init__(
        self,
        llm: Any = None,
        adapter: Any = None,
        validator: Optional[Callable[[Mapping[str, str]], Any]] = None,
        *,
        llm_param_fill: bool = False,
        max_options: int = MAX_OPTIONS,
        store: Optional[ProposalStore] = None,
    ) -> None:
        self.llm = llm
        self.adapter = adapter
        self.validator = validator
        #: Off by default: v1 fills parameters with deterministic regex heuristics.
        #: Turning this on invites a model to invent values, which deserves a
        #: deliberate switch rather than a surprise.
        self.llm_param_fill = bool(llm_param_fill)
        self.max_options = int(max_options) if int(max_options) > 0 else MAX_OPTIONS
        self.store = store if store is not None else PROPOSAL_STORE

    # -- internals -------------------------------------------------------
    @property
    def _effective_adapter(self) -> Any:
        return self.adapter

    def _run_validator(self, files: Mapping[str, str]) -> Dict[str, Any]:
        """Apply the injected validator, or the structural default."""
        if self.validator is None:
            return _default_validate(files)
        try:
            raw = self.validator(files)
            if hasattr(raw, "__await__"):  # pragma: no cover - misuse guard
                raise TypeError(
                    "validator returned an awaitable; pass a synchronous callable"
                )
            return _normalise_validation(raw, "custom validator ran")
        except Exception as exc:  # noqa: BLE001 - a broken validator is not fatal
            logger.warning("custom validator raised (%s)", exc)
            return {
                "valid": False,
                "checks": [f"custom validator errored: {exc}"],
                "problems": [str(exc)],
            }

    def _fill_params_with_llm(self, recipe: Mapping[str, Any], prompt: str) -> Dict[str, Any]:
        """Optional LLM parameter fill. Disabled unless explicitly requested."""
        if not self.llm_param_fill or self.llm is None:
            return {}
        try:
            schema = recipe.get("param_schema") or {}
            system = (
                "Fill the JSON parameters for an infrastructure recipe. Reply with "
                "STRICT JSON only, using keys from the supplied schema and nothing "
                "else."
            )
            user = json.dumps(
                {"schema": schema, "prompt": prompt}, sort_keys=True
            )
            reply = _drain_blocking(self.llm, [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ])
            payload = json.loads(reply)
            if not isinstance(payload, dict):
                return {}
            allowed = set(((schema.get("properties") or {}).keys()))
            return {key: value for key, value in payload.items() if key in allowed}
        except Exception as exc:  # noqa: BLE001 - heuristics remain authoritative
            logger.info("LLM parameter fill unavailable (%s); using heuristics", exc)
            return {}

    # -- public API ------------------------------------------------------
    async def propose(
        self,
        project_id: str,
        prompt: str,
        created_by: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Produce a proposal: intent, ranked options, validation, cost, rows.

        Args:
            project_id: Owning project (recorded verbatim on the session row).
            prompt: Free-text request. Blank prompts are rejected outright - a
                proposal from nothing is a fabrication with extra steps.
            created_by: Authenticated principal, optional.

        Returns:
            ``{"session_id", "status": "proposed", "intent", "intent_confidence",
            "intent_source", "options": [...], "persisted": bool, ...}``. Each
            option carries ``id``, ``recipe_slug``, ``variant_key``, ``title``,
            ``badges``, ``params``, ``files_count``, ``validation``,
            ``est_monthly_usd``, ``confidence`` and ``note``.

        Raises:
            ValueError: When ``prompt`` is blank.
            CatalogError: When the catalog itself cannot be read (a defect worth
                surfacing, not hiding behind an empty option list).
        """
        text = str(prompt or "")
        if not text.strip():
            raise ValueError("prompt must not be empty")

        stamp = _utcnow()
        session_id = str(uuid.uuid4())

        intent, intent_confidence, intent_source = await aclassify_intent(self.llm, text)
        if intent not in INTENT_CLASSES:
            # Defensive: an out-of-vocabulary answer must not reach the catalog.
            intent, intent_confidence, intent_source = "unknown", 0.0, "heuristic"

        recipes = shortlist_recipes(intent)
        ranked = rank_candidates(text, recipes, self.max_options)

        options: List[Dict[str, Any]] = []
        for rank, candidate in enumerate(ranked):
            options.append(
                self._instantiate_option(
                    session_id=session_id,
                    recipe=candidate["recipe"],
                    variant=candidate["variant"],
                    score=float(candidate["score"]),
                    rank=rank,
                    prompt=text,
                    stamp=stamp,
                    general_fit=(intent == "unknown"),
                )
            )

        await price_options(options, adapter=self._effective_adapter)

        # --- F3.4: cost ranking + saving levers -----------------------------
        # A nicety, never a prerequisite. Ranking works on COPIES, and every
        # step below degrades to an annotation instead of an exception: a
        # proposal must not die because a costing heuristic did.
        rates = _lever_rates()
        try:
            options = rank_options(options)
        except Exception as exc:  # noqa: BLE001 - serve the fit order instead
            logger.warning("cost ranking failed (%s); serving fit order", exc)
            options = [dict(option) for option in options]
            for index, option in enumerate(options):
                option.setdefault("rank", index + 1)
                option["ranking_error"] = str(exc)
        for option in options:
            try:
                decorated = enrich_option(option, rates)
                option.update(decorated)
            except Exception as exc:  # noqa: BLE001 - one bad card, not a dead proposal
                logger.warning("lever enrichment failed for %s: %s", option.get("id"), exc)
                option["levers"] = []
                option["levers_error"] = str(exc)

        # Crowned AFTER ranking: "best match" must land on the card a reviewer
        # actually sees first, whoever that turns out to be.
        self._award_best_match(options)

        session = {
            "id": session_id,
            "project_id": str(project_id or ""),
            "prompt": text,
            "status": "proposed",
            "created_by": created_by,
            "created_at": stamp.isoformat(),
            "created_at_dt": stamp,
            "intent": intent,
            "intent_confidence": intent_confidence,
            "intent_source": intent_source,
        }
        for option in options:
            option["session_id"] = session_id

        persisted = await self.store.save(self._effective_adapter, session, options)

        logger.info(
            "architect proposal %s: intent=%s(%s) options=%d persisted=%s",
            session_id,
            intent,
            intent_source,
            len(options),
            persisted,
        )

        payload = self.session_payload(session, options)
        payload["persisted"] = persisted
        return payload

    async def select_option(
        self,
        session_id: str,
        option_id: str,
        adapter: Any = None,
    ) -> Dict[str, Any]:
        """Choose one option and return the files + params feeding the Generator.

        Args:
            session_id: Proposal session.
            option_id: Chosen option within that session.
            adapter: Overrides the agent's adapter for this call (handy in tests
                and for workers that hold their own connection).

        Returns:
            ``{"session_id", "option_id", "status": "selected", "recipe_slug",
            "variant_key", "title", "params", "files", "selected_at",
            "persisted": bool}``.

        Raises:
            KeyError: When the session or the option does not exist. Mapped to a
                404 by the router; raising here keeps the service layer honest
                instead of inventing an empty "successful" selection.
        """
        adapter = adapter if adapter is not None else self._effective_adapter
        sid = str(session_id or "")
        oid = str(option_id or "")

        session = await self._read_session(adapter, sid)
        if session is None:
            raise KeyError(f"unknown architect session {sid!r}")

        options = await self._read_options(adapter, sid)
        chosen = next((option for option in options if str(option.get("id")) == oid), None)
        if chosen is None:
            raise KeyError(f"unknown architect option {oid!r} in session {sid!r}")

        moment = _utcnow()
        persisted = await self.store.mark_selected(adapter, sid, oid, moment)

        chosen["selected_at"] = moment.isoformat()
        session["status"] = "selected"

        return {
            "session_id": sid,
            "option_id": oid,
            "status": "selected",
            "project_id": session.get("project_id"),
            "recipe_slug": chosen.get("recipe_slug"),
            "variant_key": chosen.get("variant_key"),
            "title": chosen.get("title"),
            "badges": list(chosen.get("badges") or []),
            "params": dict(chosen.get("params") or {}),
            "files": dict(chosen.get("files") or {}),
            "files_count": len(chosen.get("files") or {}),
            "validation": chosen.get("validation") or {},
            "est_monthly_usd": chosen.get("est_monthly_usd"),
            "confidence": chosen.get("confidence"),
            "selected_at": moment.isoformat(),
            "persisted": persisted,
            "artifacts_available": bool(chosen.get("files")),
        }

    # -- composition helpers ---------------------------------------------
    def _instantiate_option(
        self,
        *,
        session_id: str,
        recipe: Mapping[str, Any],
        variant: Mapping[str, Any],
        score: float,
        rank: int,
        prompt: str,
        stamp: datetime,
        general_fit: bool,
    ) -> Dict[str, Any]:
        """One (recipe, variant) turned into a candidate option record."""
        slug = str(recipe.get("slug"))
        variant_key = str(variant.get("key"))
        option_id = str(uuid.uuid4())

        params = build_params(recipe, prompt)
        params.update(self._fill_params_with_llm(recipe, prompt))

        badges: List[str] = [str(badge) for badge in (variant.get("badges") or [])]
        if general_fit:
            badges.append(GENERAL_FIT_BADGE)

        option: Dict[str, Any] = {
            "id": option_id,
            "session_id": session_id,
            "recipe_slug": slug,
            "variant_key": variant_key,
            "recipe_title": str(recipe.get("title") or ""),
            "title": str(variant.get("title") or recipe.get("title") or slug),
            "rank": rank + 1,
            "fit_score": score,
            "badges": badges,
            "params": params,
            "files": {},
            "files_count": 0,
            "status": STATUS_READY,
            "errors": [],
            "validation": {"valid": False, "checks": [], "problems": []},
            "est_monthly_usd": None,
            "est_annual_usd": None,
            "confidence": "low",
            "note": "",
            "cost_breakdown": {},
            "selected_at": None,
            "selected_at_dt": None,
            "created_at": stamp.isoformat(),
            "created_at_dt": stamp,
            "rendered_artifact_path": None,
        }

        try:
            rendered = render_variant(slug, variant_key, params)
        except ParamValidationError as exc:
            # A parameter fault poisons ONE card, never the whole proposal.
            option["status"] = STATUS_INVALID
            option["errors"] = list(exc.errors)
            option["validation"] = {
                "valid": False,
                "checks": ["render refused: parameter validation failed"],
                "problems": list(exc.errors),
            }
            option["note"] = "parameters rejected by the recipe schema"
            return option
        except CatalogError as exc:
            option["status"] = STATUS_INVALID
            option["errors"] = [str(exc)]
            option["validation"] = {
                "valid": False,
                "checks": [f"catalog fault: {exc}"],
                "problems": [str(exc)],
            }
            option["note"] = "recipe could not be rendered"
            return option

        files = dict(rendered.get("files") or {})
        option["files"] = files
        option["files_count"] = len(files)
        option["params"] = dict(rendered.get("params_normalized") or params)
        option["validation"] = self._run_validator(files)
        if not option["validation"].get("valid"):
            option["status"] = STATUS_INVALID
            option["errors"] = list(option["validation"].get("problems") or [])
            if not option["note"]:
                option["note"] = "rendered files failed structural validation"
        return option

    @staticmethod
    def _award_best_match(options: Sequence[Dict[str, Any]]) -> None:
        """Badge exactly ONE option: the best usable candidate.

        Skips options that failed to render - recommending an unrenderable card
        as the "best match" would send reviewers somewhere they cannot go. When
        nothing rendered, nobody is crowned rather than lying about a winner.
        """
        for option in options:
            option["badges"] = [badge for badge in option.get("badges") or [] if badge != BEST_MATCH_BADGE]
        for option in options:
            if option.get("status") == STATUS_READY:
                option.setdefault("badges", []).insert(0, BEST_MATCH_BADGE)
                option["badges"] = list(option["badges"])
                break

    # -- reads -----------------------------------------------------------
    async def get_session(
        self, session_id: str, adapter: Any = None
    ) -> Optional[Dict[str, Any]]:
        """Full session + options, or ``None`` when nothing matches.

        Served from the process store when present, from the database otherwise.
        Rows recovered from the database alone carry ``artifacts_available=False``
        because the rendered files were never written durably (F3.6 owns that).
        """
        adapter = adapter if adapter is not None else self._effective_adapter
        session = await self._read_session(adapter, str(session_id))
        if session is None:
            return None
        options = await self._read_options(adapter, str(session_id))
        payload = self.session_payload(session, options)
        # Always through the public projector: cached rows carry the rendered
        # files, and an options listing that echoed megabytes of HCL per card
        # would be both slow and surprising.
        payload["options"] = [_public_option(option) for option in options]
        return payload

    async def _read_session(self, adapter: Any, session_id: str) -> Optional[Dict[str, Any]]:
        cached = self.store.cached_session(session_id)
        if cached is not None:
            return dict(cached)
        if adapter is None:
            return None
        try:
            rows = await _execute(adapter, _SELECT_SESSION_SQL, {"id": session_id})
        except Exception as exc:  # noqa: BLE001 - absence is indistinguishable
            logger.warning("session read failed (%s): %s", session_id, exc)
            return None
        for row in rows or []:
            payload = _row_to_dict(row, _SESSION_COLUMNS)
            payload["created_at"] = _stamp(payload.get("created_at"))
            payload["artifacts_available"] = False
            return payload
        return None

    async def _read_options(self, adapter: Any, session_id: str) -> List[Dict[str, Any]]:
        cached = self.store.cached_options(session_id)
        if cached:
            return cached
        if adapter is None:
            return []
        try:
            rows = await _execute(adapter, _SELECT_OPTIONS_SQL, {"session_id": session_id})
        except Exception as exc:  # noqa: BLE001
            logger.warning("option read failed (%s): %s", session_id, exc)
            return []
        options: List[Dict[str, Any]] = []
        for row in rows or []:
            payload = _row_to_dict(row, _OPTION_COLUMNS)
            stored = _decode_json(payload.get("levers_json"), [])
            if isinstance(stored, dict):
                # Legacy rows (written before F3.4) parked the normalized
                # parameters in this column. Honour them rather than discard,
                # but admit that no levers survived.
                params, levers = stored, []
            else:
                params = {}
                levers = stored if isinstance(stored, list) else []
            options.append(
                {
                    "id": payload.get("id"),
                    "session_id": payload.get("session_id"),
                    "recipe_slug": payload.get("recipe_slug"),
                    "variant_key": payload.get("variant_key"),
                    "title": payload.get("title"),
                    "badges": _decode_json(payload.get("badges_json"), []),
                    "params": params,
                    "levers": levers,
                    "est_monthly_usd": _as_float(payload.get("est_monthly_usd")),
                    "est_annual_usd": _as_float(payload.get("est_annual_usd")),
                    "cost_breakdown": _decode_json(payload.get("cost_breakdown_json"), {}),
                    "confidence": payload.get("confidence"),
                    "rendered_artifact_path": payload.get("rendered_artifact_path"),
                    "selected_at": _stamp(payload.get("selected_at")),
                    "created_at": _stamp(payload.get("created_at")),
                    "files": {},
                    "files_count": 0,
                    "validation": {},
                    "artifacts_available": False,
                }
            )
        return options

    def session_payload(
        self,
        session: Optional[Mapping[str, Any]] = None,
        options: Optional[Sequence[Mapping[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Public shape of a session (used by propose and the router alike)."""
        source_session = dict(session or {})
        source_options = [dict(option) for option in (options or [])]
        return {
            "session_id": source_session.get("id"),
            "project_id": source_session.get("project_id"),
            "prompt": source_session.get("prompt"),
            "status": source_session.get("status", "proposed"),
            "created_by": source_session.get("created_by"),
            "created_at": source_session.get("created_at"),
            "intent": source_session.get("intent"),
            "intent_confidence": source_session.get("intent_confidence"),
            "intent_source": source_session.get("intent_source"),
            "options": [_public_option(option) for option in source_options],
            "count": len(source_options),
            "persisted": False,
            "artifact_store": "process-cache",
        }


def _as_float(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _public_option(option: Mapping[str, Any]) -> Dict[str, Any]:
    """Trim an option to the wire shape (internal clocks stay internal)."""
    return {
        "id": option.get("id"),
        "session_id": option.get("session_id"),
        "rank": option.get("rank"),
        "recipe_slug": option.get("recipe_slug"),
        "recipe_title": option.get("recipe_title"),
        "variant_key": option.get("variant_key"),
        "title": option.get("title"),
        "badges": list(option.get("badges") or []),
        "params": dict(option.get("params") or {}),
        "files_count": int(option.get("files_count") or 0),
        "status": option.get("status", STATUS_READY),
        "errors": list(option.get("errors") or []),
        "validation": dict(option.get("validation") or {}),
        "est_monthly_usd": option.get("est_monthly_usd"),
        "est_annual_usd": option.get("est_annual_usd"),
        "annual_multiplier_applied": bool(option.get("annual_multiplier_applied", False)),
        "cost_rank_note": option.get("cost_rank_note"),
        "cost_breakdown": dict(option.get("cost_breakdown") or {}),
        "levers": list(option.get("levers") or []),
        "levers_error": option.get("levers_error"),
        "levers_note": option.get("levers_note"),
        "confidence": option.get("confidence"),
        "note": option.get("note", ""),
        "fit_score": option.get("fit_score"),
        "selected_at": option.get("selected_at"),
        "artifacts_available": bool(option.get("files")),
    }


def _drain_blocking(llm: Any, messages: List[Dict[str, str]]) -> str:
    """Best-effort synchronous LLM call used by the OPTIONAL param-fill path."""
    invoke = getattr(llm, "complete", None) or getattr(llm, "chat", None) or llm
    result = invoke(messages)
    if hasattr(result, "__await__"):  # pragma: no cover - unusual client
        raise RuntimeError("async LLM client cannot drive parameter fill synchronously")
    return str(result)


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def architect_config() -> Dict[str, Any]:
    """Optional environment overrides. NOTHING here is required to run."""
    return {
        "max_options": _env_int("ARCHITECT_MAX_OPTIONS", MAX_OPTIONS),
        "llm_param_fill": _env_flag("ARCHITECT_LLM_PARAM_FILL", False),
        "use_llm": _env_flag("ARCHITECT_USE_LLM", True),
    }


def get_agent(adapter: Any = None, llm: Any = None) -> ArchitectAgent:
    """Build an agent wired the way this process wants it.

    Reads optional configuration only (``ARCHITECT_MAX_OPTIONS``,
    ``ARCHITECT_LLM_PARAM_FILL``, ``ARCHITECT_USE_LLM``); with no environment and
    no arguments it still works, entirely offline, on the heuristic path.
    """
    config = architect_config()
    client = llm
    if client is None and not config["use_llm"]:
        client = None  # forces the pure-keyword path
    return ArchitectAgent(
        llm=resolve_llm(client) if client is None else client,
        adapter=adapter,
        llm_param_fill=config["llm_param_fill"],
        max_options=config["max_options"],
    )


__all__ = [
    "BEST_MATCH_BADGE",
    "GENERAL_FIT_BADGE",
    "MAX_OPTIONS",
    "PROPOSAL_STORE",
    "TOFU_BINARY",
    "ArchitectAgent",
    "ProposalStore",
    "architect_config",
    "build_params",
    "crude_spec",
    "derive_stack_name",
    "extract_param_hints",
    "get_agent",
    "price_options",
    "rank_candidates",
    "render_variant",
    "score_recipe",
    "shortlist_recipes",
    "significant_tokens",
    "validate_with_tofu",
    "_default_validate",
]
