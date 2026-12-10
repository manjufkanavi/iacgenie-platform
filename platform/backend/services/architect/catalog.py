# SPDX-License-Identifier: MPL-2.0
"""Curated architecture-recipe catalog (EVOLUTION-PLAN F3.2).

THE DOCTRINE
------------
The Architect agent SELECTS; it does not compose. Every deployable topology the
platform offers is a CURATED, parameterized recipe living under
:data:`CATALOG_DIR` - reviewed HCL, reviewed IAM, reviewed defaults - and the
model's only job is to pick a recipe, pick a variant and fill in a handful of
typed parameters. Free-authored HCL from a generative model is how platforms end
up applying `rm -rf` equivalent destroy plans: unconstrained output cannot be
reviewed faster than it is produced.

CURATED RECIPES ARE QUALITY INSURANCE FOR A LOCAL 35B MODEL
-----------------------------------------------------------
This product's headline deployment is a LOCAL 35B-parameter coder model, often on
hardware with no cloud reach. Such a model cannot reliably invent a coherent
multi-resource AWS topology, and it certainly cannot be trusted to remember that
an ALB listener needs a target group attached. Narrowing the agent's action space
to ``choose(recipe, variant, params)`` moves the hard engineering OFFLINE - into
these template files, where a human reviews it once - and reduces the online task
to classification plus slot filling, which a mid-size local model does well. The
same narrowing makes behaviour REPRODUCIBLE: identical inputs render byte-identical
HCL, which is what makes plan diffs, approvals and audits meaningful.

SHAPE OF THE OPTION ROWS (F3.3 - F3.6 CONTRACT)
-----------------------------------------------
Rendering produces FILES PLUS NORMALIZED PARAMS and nothing else; the caller
(F3.3 propose-options) persists each candidate into ``architect_options`` with
its cost estimate, levers and confidence. Keeping the renderer side-effect free
means preview, proposal and final materialisation share ONE code path: the bytes
shown to a reviewer in the dashboard are provably the bytes that get applied.

SAFE RENDERING - WHY ``@@name@@`` AND NOT ``${name}``
-----------------------------------------------------
OpenTofu/HCL owns ``${...}`` for its own interpolation. Substituting OUR values
through that syntax would collide spectacularly: a recipe parameter containing
``${aws_subnets[0]}`` would either break parsing or smuggle attacker-chosen HCL
into the artifact. So templates use ``@@param_name@@`` tokens for values we own
and leave genuine Terraform references as ``${var.name}``. The renderer touches
ONLY the ``@@`` tokens, escapes quotes and backslashes in string values, and
writes NOTHING to disk - it returns a mapping of relative path to content.

Errors are typed: :class:`CatalogError` for catalog defects (malformed meta.json,
unknown recipe/variant, missing template file) and :class:`ParamValidationError`
for caller-input problems, carrying the full collected error list.

OPERATING NOTES
---------------
Seeding is OPT-IN and idempotent: call :func:`seed_database` (sync contexts: CLI,
scripts, startup hooks) or :func:`seed_database_async` (inside a request or an
event loop) with a database adapter. Passing ``None`` is a supported no-op - the
API serves the file-backed catalog whether or not the ``recipes`` table exists, so
an installation can run read-only previews before migration 015 has been applied.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import pathlib
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Tuple

from services.architect.schema_utils import (
    apply_defaults,
    unsupported_keywords,
    validate_params,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Locations
# ---------------------------------------------------------------------------

#: Shipped recipe metadata (``meta.json``) live here, one directory per slug.
CATALOG_DIR: pathlib.Path = pathlib.Path(__file__).resolve().parent / "seeds"

#: ``platform/backend`` - the anchor for template paths written relative to the
#: shared ``templates/`` tree (``templates/architect/<slug>/<file>.tf.tpl``).
BACKEND_ROOT: pathlib.Path = CATALOG_DIR.parents[2]

#: Placeholder token recognised by the renderer. Deliberately unlike HCL syntax.
_TOKEN_PATTERN = re.compile(r"@@([A-Za-z_][A-Za-z0-9_]*)@@")

#: Stable namespace for deriving deterministic recipe primary keys, so re-seeding
#: updates the SAME row instead of accumulating duplicate identities.
_ID_NAMESPACE = uuid.UUID("6f1c2fb4-9f3f-5f6a-9d2a-4a1f0c8ee211")


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class CatalogError(RuntimeError):
    """The catalog itself is defective or the request names something absent.

    Raised for malformed ``meta.json``, an unknown recipe slug, an unknown variant
    key or a template file listed in the manifest that does not exist on disk.
    Distinct from :class:`ParamValidationError` so callers can map catalog faults
    to 5xx/404 and user-input faults to 422.
    """


class ParamValidationError(ValueError):
    """Caller-supplied parameters violate the recipe's parameter schema.

    Attributes:
        errors: Every collected validation/rendering complaint (never truncated -
            a form wants the whole list at once).
    """

    def __init__(self, errors: List[str]) -> None:
        self.errors: List[str] = [str(item) for item in errors] or ["invalid parameters"]
        super().__init__("; ".join(self.errors))


# ---------------------------------------------------------------------------
# Manifest loading
# ---------------------------------------------------------------------------

_REQUIRED_META_KEYS: Tuple[str, ...] = (
    "slug",
    "intent_class",
    "title",
    "description",
    "param_schema",
    "variants",
    "template_files",
)


def _safe_join(base: pathlib.Path, relative: str) -> pathlib.Path:
    """Join ``relative`` onto ``base`` refusing traversal and absolutes."""
    cleaned = str(relative).replace("\\", "/").strip()
    if not cleaned or cleaned.startswith("/") or ".." in pathlib.PurePosixPath(cleaned).parts:
        raise CatalogError(f"unsafe template path '{relative}'")
    return base / cleaned


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise CatalogError(message)


def _validate_manifest(meta: Any, origin: pathlib.Path) -> Dict[str, Any]:
    """Check one decoded ``meta.json`` and return it untouched.

    Cheap structural assertions only - the point is that a broken SHIPPED recipe
    fails loudly at load time, not halfway through a customer proposal.
    """
    _require(isinstance(meta, dict), f"{origin.name}: meta.json must be an object")
    for key in _REQUIRED_META_KEYS:
        _require(key in meta, f"{origin}: meta.json is missing '{key}'")

    slug = meta["slug"]
    _require(isinstance(slug, str) and slug.strip() != "", f"{origin}: 'slug' must be a non-empty string")
    _require(
        slug == origin.parent.name,
        f"{origin}: slug '{slug}' does not match its directory name '{origin.parent.name}'",
    )
    _require(
        isinstance(meta["intent_class"], str) and meta["intent_class"].strip() != "",
        f"{origin}: 'intent_class' must be a non-empty string",
    )
    _require(isinstance(meta["title"], str) and meta["title"].strip() != "", f"{origin}: 'title' must be non-empty")

    schema = meta["param_schema"]
    _require(isinstance(schema, dict), f"{origin}: 'param_schema' must be an object")
    _require(
        schema.get("type") == "object",
        f"{origin}: param_schema.type must be 'object'",
    )
    _require(
        isinstance(schema.get("properties"), dict) and schema["properties"],
        f"{origin}: param_schema.properties must be a non-empty object",
    )
    for name, subschema in schema["properties"].items():
        _require(
            isinstance(subschema, dict),
            f"{origin}: param_schema.properties.{name} must be an object",
        )
    dead_keywords = unsupported_keywords(schema)
    if dead_keywords:
        # Not fatal - but a constraint we silently ignore is worse than none.
        logger.warning(
            "recipe '%s': param_schema uses keywords this validator does not "
            "enforce: %s",
            slug,
            ", ".join(dead_keywords),
        )

    variants = meta["variants"]
    _require(isinstance(variants, list) and variants, f"{origin}: 'variants' must be a non-empty list")
    seen_keys: List[str] = []
    for variant in variants:
        _require(isinstance(variant, dict), f"{origin}: every variant must be an object")
        for key in ("key", "title", "badges", "notes"):
            _require(key in variant, f"{origin}: variant is missing '{key}'")
        vkey = variant["key"]
        _require(isinstance(vkey, str) and vkey.strip() != "", f"{origin}: variant 'key' must be non-empty")
        _require(
            vkey not in seen_keys,
            f"{origin}: duplicate variant key '{vkey}'",
        )
        seen_keys.append(vkey)
        _require(isinstance(variant["badges"], list), f"{origin}: variant '{vkey}'.badges must be a list")
        _require(isinstance(variant["notes"], str), f"{origin}: variant '{vkey}'.notes must be a string")

    template_files = meta["template_files"]
    _require(
        isinstance(template_files, list) and template_files,
        f"{origin}: 'template_files' must be a non-empty list",
    )
    for entry in template_files:
        _require(isinstance(entry, str) and entry.strip() != "", f"{origin}: template_files entries must be strings")
        _safe_join(BACKEND_ROOT, entry)  # traversal check happens at load time too

    # Attribution invariant: a render must be able to pick OUT the files belonging
    # to the chosen variant, so every file is named "<variant_key>.<layer>.tf.tpl"
    # and every variant owns at least one. Enforced HERE, at load time, because a
    # silently empty render is the worst possible failure mode for a proposal.
    for variant in variants:
        prefix = f"{variant['key']}."
        owned = [
            entry for entry in template_files if pathlib.PurePosixPath(entry).name.startswith(prefix)
        ]
        _require(
            bool(owned),
            f"{origin}: variant '{variant['key']}' owns no template file prefixed '{prefix}'",
        )
    for entry in template_files:
        stem = pathlib.PurePosixPath(entry).name
        _require(
            any(stem.startswith(f"{variant['key']}.") for variant in variants),
            f"{origin}: template '{entry}' cannot be attributed to any variant "
            "(expected '<variant_key>.<layer>.tf.tpl')",
        )

    return meta


def _read_manifest(path: pathlib.Path) -> Dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:  # pragma: no cover - filesystem fault
        raise CatalogError(f"cannot read {path}: {exc}") from exc
    try:
        meta = json.loads(raw)
    except ValueError as exc:
        raise CatalogError(f"{path} is not valid JSON: {exc}") from exc
    return _validate_manifest(meta, path)


def discover_recipes() -> List[pathlib.Path]:
    """Sorted manifests shipped in the catalog (deterministic ordering)."""
    if not CATALOG_DIR.is_dir():
        raise CatalogError(f"catalog directory is missing: {CATALOG_DIR}")
    manifests = sorted(CATALOG_DIR.glob("*/meta.json"))
    if not manifests:
        raise CatalogError(f"no recipes found under {CATALOG_DIR}")
    return manifests


def load_catalog() -> list:
    """Load every shipped recipe manifest, sorted by slug.

    Returns:
        The raw ``meta.json`` payloads (validated). Order is stable so the API
        response - and any screenshot diff taken against it - does not jitter.

    Raises:
        CatalogError: When a manifest is unreadable, unparsable or structurally
            invalid. A half-loaded catalog is worse than none: it would let the
            agent propose a recipe whose templates are missing.
    """
    return [_read_manifest(path) for path in discover_recipes()]


def get_recipe(slug: str) -> Optional[dict]:
    """One recipe by slug, or ``None`` when the catalog has no such recipe."""
    needle = (slug or "").strip()
    if not needle:
        return None
    for meta in load_catalog():
        if meta["slug"] == needle:
            return meta
    return None


def list_variants(slug: str) -> list:
    """Variant descriptors for a recipe ([] when the slug is unknown)."""
    recipe = get_recipe(slug)
    if recipe is None:
        return []
    return copy.deepcopy(recipe["variants"])


def find_variant(recipe: Mapping[str, Any], variant_key: str) -> Dict[str, Any]:
    """Locate one variant descriptor inside a loaded recipe manifest."""
    wanted = (variant_key or "").strip()
    for variant in recipe.get("variants", []):
        if variant.get("key") == wanted:
            return variant
    known = ", ".join(str(item.get("key")) for item in recipe.get("variants", []))
    raise CatalogError(
        f"unknown variant '{wanted}' for recipe '{recipe.get('slug')}'; known variants: {known}"
    )


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _hcl_literal(value: Any) -> str:
    """Render a Python value as text suitable for an HCL expression position.

    String values are emitted as-is apart from escaping backslashes and double
    quotes (authors place them inside quotes, e.g. name = "@@app_name@@").
    place them inside quotes: ``name = "@@app_name@@"``). Structural values become
    HCL-native literals so a list or flag parameter drops straight into an
    argument list without the author hand-writing conversions.
    """
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(round(value, 6)).rstrip("0").rstrip(".") if value else "0"
    if isinstance(value, (list, tuple)):
        inner = ", ".join(_hcl_literal(item) for item in value)
        return f"[{inner}]"
    if isinstance(value, dict):
        pairs = ", ".join(
            f'{json.dumps(str(key))} = {_hcl_literal(val)}' for key, val in value.items()
        )
        return "{" + pairs + "}"
    text = "" if value is None else str(value)
    # Neutralise anything that could terminate the enclosing HCL string literal.
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ").replace("\r", " ")


def _resolve_template_path(recipe_slug: str, relative: str) -> pathlib.Path:
    """Find a manifest-listed template on disk.

    Two locations are honoured, in order: a template COLOCATED beside the recipe
    (``seeds/<slug>/<relative>``) and a template in the shared tree anchored at
    ``platform/backend`` (``templates/architect/<slug>/...``). Colocation wins so
    a recipe can ship self-contained; the shared tree keeps the deployed layout
    familiar to operators browsing ``templates/``.
    """
    candidates = (
        _safe_join(CATALOG_DIR / recipe_slug, relative),
        _safe_join(BACKEND_ROOT, relative),
    )
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    tried = "; ".join(str(item) for item in candidates)
    raise CatalogError(
        f"template '{relative}' for recipe '{recipe_slug}' not found (looked in: {tried})"
    )


def render_template(content: str, params: Mapping[str, Any]) -> Tuple[str, List[str]]:
    """Substitute ``@@token@@`` placeholders in ``content``.

    Returns:
        ``(rendered_text, unresolved_tokens)``. Only ``@@`` tokens are touched;
        HCL's own ``${...}`` interpolations are left exactly as authored so the
        artifact stays a live Terraform configuration rather than a frozen dump.
    """
    unresolved: List[str] = []

    def repl(match: "re.Match[str]") -> str:
        name = match.group(1)
        if name not in params:
            unresolved.append(name)
            return match.group(0)
        return _hcl_literal(params[name])

    rendered = _TOKEN_PATTERN.sub(repl, content)
    return rendered, sorted(set(unresolved))


def _variant_templates(recipe: Mapping[str, Any], variant: Mapping[str, Any]) -> List[str]:
    """Manifest entries belonging to one variant, in manifest order.

    Naming-based attribution ("<variant_key>.<layer>.tf.tpl") keeps ``meta.json``
    flat - one ``template_files`` list for the whole recipe - while still letting a
    render assemble exactly the files for the selected variant. The inverse
    invariant (no orphan files, no variant without files) is asserted by
    :func:`_validate_manifest` at load time.
    """
    prefix = f"{variant['key']}."
    owned = [
        entry
        for entry in recipe["template_files"]
        if pathlib.PurePosixPath(entry).name.startswith(prefix)
    ]
    if not owned:
        raise CatalogError(
            f"variant '{variant['key']}' of recipe '{recipe['slug']}' has no template files"
        )
    return owned


def render_variant(slug: str, variant_key: str, params: dict) -> dict:
    """Validate parameters and render one variant's template files IN MEMORY.

    Args:
        slug: Recipe slug (must exist in the catalog).
        variant_key: Variant within that recipe.
        params: Caller-supplied parameters; optional ones may be omitted and are
            completed from the schema defaults.

    Returns:
        ``{"slug", "variant_key", "files": {relative_path: content},
        "params_normalized": {...}, "variant": {...}}``. Nothing is written to
        disk and no database is touched - preview and proposal flows share this
        exact function, which is why the dashboard cannot show different bytes
        than the ones eventually applied.

    Raises:
        CatalogError: Unknown slug/variant, or a manifest/template fault.
        ParamValidationError: Parameters fail the schema, or a template asks for
            a placeholder no parameter supplies.
    """
    recipe = get_recipe(slug)
    if recipe is None:
        raise CatalogError(f"unknown recipe '{slug}'")

    variant = find_variant(recipe, variant_key)

    errors = validate_params(recipe["param_schema"], params if isinstance(params, dict) else {})
    if errors:
        raise ParamValidationError(errors)

    normalized = apply_defaults(recipe["param_schema"], params if isinstance(params, dict) else {})

    owned = _variant_templates(recipe, variant)

    files: Dict[str, str] = {}
    problems: List[str] = []
    for relative in owned:
        path = _resolve_template_path(recipe["slug"], relative)
        try:
            content = path.read_text(encoding="utf-8")
        except OSError as exc:  # pragma: no cover - filesystem fault
            raise CatalogError(f"cannot read template '{relative}': {exc}") from exc
        rendered, unresolved = render_template(content, normalized)
        if unresolved:
            problems.append(
                f"template '{relative}' references undeclared parameter(s): "
                + ", ".join(f"'{name}'" for name in unresolved)
            )
        files[relative] = rendered

    if problems:
        raise ParamValidationError(problems)

    return {
        "slug": recipe["slug"],
        "variant_key": variant["key"],
        "files": files,
        "params_normalized": normalized,
        "variant": copy.deepcopy(variant),
    }


# ---------------------------------------------------------------------------
# Seeding
# ---------------------------------------------------------------------------

_UPSERT_SQL = """
            INSERT INTO recipes (
                id, slug, intent_class, title, description, param_schema_json,
                template_dir, variants_json, versions, is_active, created_at
            ) VALUES (
                %(id)s, %(slug)s, %(intent_class)s, %(title)s, %(description)s,
                %(param_schema_json)s, %(template_dir)s, %(variants_json)s,
                %(versions)s, %(is_active)s, %(created_at)s
            )
            ON CONFLICT (slug) DO UPDATE SET
                intent_class = EXCLUDED.intent_class,
                title = EXCLUDED.title,
                description = EXCLUDED.description,
                param_schema_json = EXCLUDED.param_schema_json,
                template_dir = EXCLUDED.template_dir,
                variants_json = EXCLUDED.variants_json,
                is_active = TRUE
""".strip()


def recipe_row_id(slug: str) -> str:
    """Deterministic primary key for a recipe slug (uuid5 hex)."""
    return str(uuid.uuid5(_ID_NAMESPACE, f"iacgenie:recipe:{slug}"))


def build_seed_statements(metas: Optional[List[Mapping[str, Any]]] = None) -> List[Tuple[str, Dict[str, Any]]]:
    """Idempotent UPSERT statements, one per shipped recipe.

    Idempotency rides on ``UNIQUE (slug)`` plus ``ON CONFLICT DO UPDATE``: the
    catalog is CODE, so re-running seeding after a release must refresh titles,
    schemas and variant lists in place rather than fork duplicate recipes.
    """
    manifests = load_catalog() if metas is None else list(metas)
    stamped = datetime.now(timezone.utc)
    statements: List[Tuple[str, Dict[str, Any]]] = []
    for meta in manifests:
        slug = str(meta["slug"])
        statements.append(
            (
                _UPSERT_SQL,
                {
                    "id": recipe_row_id(slug),
                    "slug": slug,
                    "intent_class": str(meta["intent_class"]),
                    "title": str(meta["title"]),
                    "description": str(meta.get("description") or ""),
                    "param_schema_json": json.dumps(meta["param_schema"], sort_keys=False),
                    "template_dir": f"architect/{slug}",
                    "variants_json": json.dumps(meta["variants"], sort_keys=False),
                    "versions": int(meta.get("versions", 1)),
                    "is_active": True,
                    "created_at": stamped,
                },
            )
        )
    return statements


def _pick_verbs(adapter: Any) -> Optional[str]:
    for verb in ("execute_command", "execute_query"):
        if callable(getattr(adapter, verb, None)):
            return verb
    return None


def _running_loop() -> Optional[asyncio.AbstractEventLoop]:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


async def _drain(awaitable: Any) -> Any:
    """Await something that may or may not be a coroutine."""
    if hasattr(awaitable, "__await__"):
        return await awaitable
    return awaitable


async def seed_database_async(adapter: Any) -> dict:
    """Async flavour of :func:`seed_database` (correct choice inside a request).

    Returns:
        ``{"seeded": n, "slugs": [...], "failures": [...]}``. Best-effort by
        design - a seeding blip must not take the API down - but every failure is
        REPORTED rather than swallowed, because claiming recipes are present when
        the upsert threw would be a lie the agent acts on.
    """
    if adapter is None:
        return {"seeded": 0, "slugs": [], "failures": [], "reason": "no-adapter"}

    verb = _pick_verbs(adapter)
    if verb is None:
        return {
            "seeded": 0,
            "slugs": [],
            "failures": [],
            "reason": "unsupported-adapter",
        }

    runner = getattr(adapter, verb)
    seeded: List[str] = []
    failures: List[Dict[str, str]] = []
    for sql, params in build_seed_statements():
        slug = str(params["slug"])
        try:
            await _drain(runner(sql, params))
            seeded.append(slug)
        except Exception as exc:  # noqa: BLE001 - report, never propagate
            logger.warning("recipe seeding failed for '%s': %s", slug, exc)
            failures.append({"slug": slug, "error": str(exc)})

    return {"seeded": len(seeded), "slugs": seeded, "failures": failures}


def seed_database(adapter: Any) -> dict:
    """Upsert the shipped catalog into ``recipes`` (idempotent by slug).

    Args:
        adapter: Any object exposing ``execute_command``/``execute_query`` taking
            ``(sql, params)``. ``None`` is a LEGITIMATE operating mode: the API
            serves the file-backed catalog regardless, so this reports the no-op
            instead of pretending a write happened.

    Returns:
        ``{"seeded": 0, "reason": "no-adapter"}`` when there is nothing to write;
        otherwise ``{"seeded": n, "slugs": [...], "failures": [...]}``.

    Raises:
        CatalogError: When called from inside a running event loop with a real
            adapter - driving a coroutine there belongs to
            :func:`seed_database_async`, and guessing (blocking the loop) would
            deadlock the server.
    """
    if adapter is None:
        return {"seeded": 0, "slugs": [], "failures": [], "reason": "no-adapter"}

    statements = build_seed_statements()
    if _running_loop() is not None and _pick_verbs(adapter) is not None:
        raise CatalogError(
            "seed_database() was called inside a running event loop; "
            "await seed_database_async(adapter) instead"
        )

    _ = statements  # statement count is asserted implicitly by the async twin
    return asyncio.run(seed_database_async(adapter))


def catalog_summary() -> Dict[str, Any]:
    """Small self-description used by health probes and the API envelope."""
    recipes = load_catalog()
    return {
        "recipes": len(recipes),
        "variants": sum(len(item["variants"]) for item in recipes),
        "slugs": [item["slug"] for item in recipes],
        "catalog_dir": str(CATALOG_DIR),
    }
