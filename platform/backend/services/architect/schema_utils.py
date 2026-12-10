# SPDX-License-Identifier: MPL-2.0
"""Dependency-free JSON-Schema SUBSET validator for recipe parameters (F3.2).

WHY HAND-ROLLED INSTEAD OF ``jsonschema``
-----------------------------------------
The Architect selects from curated recipes; it never free-authors HCL. Parameter
documents therefore travel through a SMALL, well-understood vocabulary of schema
keywords - types, ``required``, ``properties``, ``enum``, ``minimum``/``maximum``
and ``default``. Pulling a general-purpose validation library in for that subset
would mean shipping a large transitive dependency (plus its regex engine and
format checker) into air-gapped installations to describe seven keywords. This
module implements exactly the subset the catalog uses, in pure Python, with no
third-party imports at all.

WHAT IT DELIBERATELY DOES NOT DO
--------------------------------
No ``$ref`` resolution, no ``pattern``/``format`` regular expressions, no
``oneOf``/``anyOf`` combinators, no draft selection logic, no remote fetching.
Anything outside the supported keyword set is reported as an ERROR rather than
silently waved through, so a schema author who reaches for ``pattern`` learns
about it immediately instead of discovering that production stopped enforcing
their constraint.

FAIL-TOTAL, COLLECT-ALL ERRORS
------------------------------
Validation returns a LIST of human-readable messages (an empty list meaning
"valid") instead of raising on the first problem. An operator filling in a form
wants every mistake at once - fixing five fields one round-trip at a time is how
people give up on forms. Messages always quote the offending JSON pointer-ish
path (``app_name``, ``limits.max_replicas``, ``regions[2]``) so a UI can attach
them to the right widget.

DEFAULTS ARE APPLIED IN A COPY
------------------------------
:func:`apply_defaults` never mutates its input: it returns a NORMALIZED copy
with declared defaults filled in for missing OPTIONAL properties. Callers render
templates from that copy, so a rendered artifact is always fully determined even
when the caller only named the required fields. Required properties are never
invented - a missing required field stays missing and surfaces as a validation
error.
"""

from __future__ import annotations

import copy
from typing import Any, Dict, Iterable, List, Mapping, Sequence

#: Keyword vocabulary understood by :func:`validate_params`. Anything else in a
#: shipped schema is treated as a schema defect (see module docstring).
SUPPORTED_KEYWORDS: frozenset = frozenset(
    {
        "type",
        "properties",
        "required",
        "enum",
        "minimum",
        "maximum",
        "default",
        "items",
        "description",
        "title",
    }
)

#: JSON type names this module maps onto Python predicates.
SUPPORTED_TYPES: frozenset = frozenset(
    {"object", "string", "number", "integer", "boolean", "array"}
)


def _type_matches(declared: str, value: Any) -> bool:
    """Does ``value`` satisfy the declared JSON type ``declared``?

    ``bool`` is excluded from the numeric branches on purpose: in Python
    ``True`` is an ``int``, and accepting booleans wherever a port number or a
    replica count is expected produces nonsense plans far downstream.
    """
    if declared == "object":
        return isinstance(value, dict)
    if declared == "array":
        return isinstance(value, (list, tuple))
    if declared == "string":
        return isinstance(value, str)
    if declared == "boolean":
        return isinstance(value, bool)
    if declared == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if declared == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    # Unsupported declaration: refuse rather than pretend.
    return False


def _pretty(value: Any) -> str:
    """Short, readable rendering of a value for inclusion in an error message."""
    text = repr(value)
    if len(text) > 60:
        text = text[:57] + "..."
    return text


def _child_path(parent: str, key: str) -> str:
    return f"{parent}.{key}" if parent else key


def _indexed_path(parent: str, index: int) -> str:
    return f"{parent}[{index}]"


def _walk_object(
    schema: Mapping[str, Any],
    value: Any,
    path: str,
    errors: List[str],
) -> None:
    """Validate the members of an object-shaped value against its schema."""
    properties: Mapping[str, Any] = schema.get("properties") or {}
    if isinstance(properties, Mapping):
        declared_names = list(properties.keys())
    else:  # malformed schema fragment - caught earlier, defend anyway
        declared_names = []

    for key in declared_names:
        child_schema = properties[key]
        if not isinstance(child_schema, Mapping):
            errors.append(
                f"'{_child_path(path, key)}': schema fragment is not an object"
            )
            continue
        if key not in value:
            continue
        _check_node(child_schema, value[key], _child_path(path, key), errors)

    required = schema.get("required") or []
    if isinstance(required, Sequence) and not isinstance(required, str):
        for key in required:
            if key not in value:
                errors.append(
                    f"missing required parameter '{key}'"
                    if not path
                    else f"missing required property '{_child_path(path, key)}'"
                )


def _check_node(
    schema: Mapping[str, Any],
    value: Any,
    path: str,
    errors: List[str],
) -> None:
    """Recursively validate one value against one schema fragment."""
    where = f"'{path}'" if path else "'params'"

    declared_type = schema.get("type")
    if declared_type is not None:
        if isinstance(declared_type, (list, tuple, set)):
            names = sorted(str(item) for item in declared_type)
            if not any(_type_matches(name, value) for name in names):
                errors.append(
                    f"{where}: expected type {' or '.join(names)}, "
                    f"got {_pretty(value)}"
                )
                return
        else:
            name = str(declared_type)
            if name not in SUPPORTED_TYPES:
                errors.append(
                    f"{where}: unsupported schema type '{name}' "
                    "(supported: " + ", ".join(sorted(SUPPORTED_TYPES)) + ")"
                )
                return
            if not _type_matches(name, value):
                errors.append(
                    f"{where}: expected type '{name}', got {_pretty(value)}"
                )
                return

    # null / absent values carry no further obligations.
    if value is None:
        return

    enum_values = schema.get("enum")
    if isinstance(enum_values, (list, tuple)) and enum_values:
        if value not in enum_values:
            allowed = ", ".join(repr(item) for item in enum_values)
            errors.append(f"{where}: {_pretty(value)} is not one of [{allowed}]")

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        minimum = schema.get("minimum")
        if isinstance(minimum, (int, float)) and not isinstance(minimum, bool):
            if value < minimum:
                errors.append(f"{where}: {_pretty(value)} is less than minimum {minimum}")
        maximum = schema.get("maximum")
        if isinstance(maximum, (int, float)) and not isinstance(maximum, bool):
            if value > maximum:
                errors.append(f"{where}: {_pretty(value)} is greater than maximum {maximum}")

    if isinstance(value, dict):
        _walk_object(schema, value, path, errors)
        return

    if isinstance(value, (list, tuple)):
        items = schema.get("items")
        if isinstance(items, Mapping):
            for index, element in enumerate(value):
                _check_node(items, element, _indexed_path(path, index), errors)


def validate_params(schema: dict, params: dict) -> list:
    """Validate ``params`` against a recipe ``param_schema``.

    Args:
        schema: JSON-Schema-object fragment describing the parameter document.
        params: Caller-supplied parameters (may be partial).

    Returns:
        A list of error strings. EMPTY MEANS VALID. The list collects every
        detected problem so a form can highlight them all in one pass.

    Notes:
        Unknown EXTRA keys in ``params`` are tolerated (ignored): a client sending
        a forward-compatible field should not explode, and every value the
        templates consume is addressed by NAME from the schema, never by iterating
        over what the caller happened to send.
    """
    if not isinstance(schema, dict):
        return ["param_schema must be an object"]
    if not isinstance(params, dict):
        return [f"params must be an object, got {_pretty(params)}"]

    errors: List[str] = []
    _check_node(schema, params, "", errors)
    return errors


def _fill_defaults(
    schema: Mapping[str, Any],
    target: Dict[str, Any],
    path: str,
) -> None:
    """Mutate ``target`` (already a private copy) inserting declared defaults."""
    properties = schema.get("properties")
    if not isinstance(properties, Mapping):
        return

    for key, child_schema in properties.items():
        if not isinstance(child_schema, Mapping):
            continue
        child_path = _child_path(path, key)

        if key not in target:
            if "default" in child_schema:
                target[key] = copy.deepcopy(child_schema["default"])
            else:
                continue

        # Recurse so nested objects pick up THEIR OWN defaults too.
        child_value = target[key]
        if isinstance(child_value, dict) and str(child_schema.get("type")) == "object":
            _fill_defaults(child_schema, child_value, child_path)
        elif isinstance(child_value, (list, tuple)) and isinstance(
            child_schema.get("items"), Mapping
        ):
            items = child_schema["items"]
            for index, element in enumerate(list(child_value)):
                if isinstance(element, dict) and str(items.get("type")) == "object":
                    _fill_defaults(items, element, _indexed_path(child_path, index))


def apply_defaults(schema: dict, params: dict) -> dict:
    """Return a NORMALIZED COPY of ``params`` with declared defaults applied.

    The input mapping is never mutated. Missing OPTIONAL properties carrying a
    ``default`` are added; missing REQUIRED properties are left alone (they are a
    validation concern, not something a default may paper over).
    """
    normalized: Dict[str, Any] = copy.deepcopy(dict(params)) if isinstance(params, Mapping) else {}
    if isinstance(schema, Mapping):
        _fill_defaults(schema, normalized, "")
    return normalized


def unsupported_keywords(schema: Any) -> List[str]:
    """Names used somewhere in ``schema`` that this validator ignores.

    Surfaced by the catalog loader so a recipe author discovers dead constraints
    (``pattern``, ``minLength``, ``$ref`` ...) at load time instead of trusting a
    promise enforcement never kept.

    The walk is CONTEXT AWARE: keys beneath ``properties`` are property names
    (``app_name`` is not a keyword), while keys inside a property are keywords
    again. Losing that distinction would flag every perfectly ordinary schema.
    """
    known = SUPPORTED_KEYWORDS | {"additionalProperties", "$schema", "$id", "examples"}
    # Keywords whose VALUE is itself a schema fragment rather than a leaf value.
    subschema_containers = frozenset({"properties", "definitions", "$defs", "patternProperties"})
    found: List[str] = []

    def walk(node: Any, in_properties_map: bool = False) -> None:
        if isinstance(node, Mapping):
            for key, value in node.items():
                # Underneath ``properties`` the keys are PROPERTY NAMES, not
                # keywords - auditing them would flag every ordinary schema.
                if isinstance(key, str) and not in_properties_map and key not in known:
                    found.append(key)
                if key in subschema_containers and isinstance(value, Mapping):
                    for fragment in value.values():
                        walk(fragment)
                    continue
                if key == "items":
                    walk(value)
                    continue
                walk(value)
        elif isinstance(node, (list, tuple)):
            for item in node:
                walk(item, in_properties_map)

    walk(schema)
    seen: List[str] = []
    for name in found:
        if name not in seen:
            seen.append(name)
    return seen


def iter_property_names(schema: Any) -> Iterable[str]:
    """Top-level property names declared by ``schema`` (empty when absent)."""
    if isinstance(schema, Mapping):
        properties = schema.get("properties")
        if isinstance(properties, Mapping):
            return list(properties.keys())
    return []
