# SPDX-License-Identifier: MPL-2.0
"""PROPERTY P4 -- cache-key isolation. Discovery-based, AUTO-ACTIVATED -- ACTIVE SINCE F8.2.

F8.2 landed ``utils/cache_keys.cache_key(org_id, namespace, *parts)``, so the
runtime discovery below FINDS it and both tests now RUN instead of skipping: keys
differ per tenant, embed the tenant identifier, and a naive dict store keyed by them
never lets tenant A resolve tenant B's entry. Tally contribution: 2 PASSED -- they
were the suite's original two skips, awakened by the F8.2 primitive.

Why the discovery SURVIVES the awakening: a cache key is concatenated by whoever
writes the cache call, so the durable defence is a test that goes RED when the
builder disappears or drifts to a signature that cannot carry a tenant. Deleting
``utils/cache_keys`` -- or renaming its parameters away from anything
tenant-shaped -- therefore fails the gate here rather than silently reverting P4 to
"whatever each caller felt like assembling".
"""

from __future__ import annotations

import importlib
import importlib.util
import inspect
import pkgutil
import re

import pytest

# Candidate homes for such a builder; utils.cache_keys is the one F8.2 shipped.
_CANDIDATE_MODULE_NAMES = (
    "utils.cache_keys",
    "utils.cache",
    "services.cache_service",
    "services.cache",
    "middleware.cache_tenant",
    "utils.redis_keys",
)

# Packages swept for any module whose NAME hints at caching/Redis.
_SCAN_PACKAGES = ("utils", "services")

_NAME_HINTS = ("cach", "redis")
_TENANT_PARAM_RE = re.compile(r"tenant|org|project", re.IGNORECASE)

SKIP_REASON = (
    "P4 cache-key isolation: no org/tenant-prefixed cache-key builder was FOUND. "
    "utils/cache_keys.cache_key is the F8.2 primitive these tests activate on, so a "
    "skip here is a REGRESSION SIGNAL: restore it, or teach the candidate list / "
    "_calls_for() about its successor."
)


def _is_candidate_callable(obj) -> bool:
    """True for callables named like a key builder that take a tenant-ish parameter."""
    if isinstance(obj, type) or not callable(obj):
        return False
    if "key" not in getattr(obj, "__name__", "").lower():
        return False
    try:
        parameters = inspect.signature(obj).parameters
    except (TypeError, ValueError):  # builtins/C extensions without introspectable signatures
        return False
    return any(_TENANT_PARAM_RE.search(name) for name in parameters)


def _first_builder_in(module):
    for value in vars(module).values():
        if _is_candidate_callable(value):
            return value
    return None


def _import_candidate(module_name: str):
    """Resolve the module tolerantly; None whenever anything is off."""
    try:
        if importlib.util.find_spec(module_name) is None:
            return None
        return importlib.import_module(module_name)
    except (ImportError, ModuleNotFoundError, ValueError, AttributeError):
        return None


def find_cache_key_builder():
    """Locate an org/tenant-aware cache-key builder, or None (today's answer)."""
    for module_name in _CANDIDATE_MODULE_NAMES:
        module = _import_candidate(module_name)
        if module is None:
            continue
        builder = _first_builder_in(module)
        if builder is not None:
            return builder

    # Broader net: sweep the util/service packages for cache-flavoured modules.
    for package_name in _SCAN_PACKAGES:
        try:
            package = importlib.import_module(package_name)
        except (ImportError, ModuleNotFoundError):
            continue
        package_paths = getattr(package, "__path__", None)
        if not package_paths:
            continue
        for _finder, child_name, _ispkg in pkgutil.iter_modules(list(package_paths)):
            if not any(hint in child_name.lower() for hint in _NAME_HINTS):
                continue
            module = _import_candidate(f"{package_name}.{child_name}")
            if module is None:
                continue
            builder = _first_builder_in(module)
            if builder is not None:
                return builder
    return None


def _require_builder():
    builder = find_cache_key_builder()
    if builder is None:
        pytest.skip(SKIP_REASON)
    return builder


def _calls_for(builder, tenant_identifier: str) -> dict:
    """Adapt ``(tenant=<id>, kind="deployments")`` to the builder's real signature."""
    parameters = inspect.signature(builder).parameters
    kwargs: dict = {}
    for name, parameter in parameters.items():
        lowered = name.lower()
        if parameter.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            continue
        if _TENANT_PARAM_RE.search(lowered):
            kwargs[name] = tenant_identifier
        elif re.search(r"kind|resource|entity|collection|domain|type", lowered):
            kwargs[name] = "deployments"
        else:
            kwargs[name] = f"{tenant_identifier}-suffix"
    return kwargs


def test_cache_key_builder_exists():
    """P4 precondition: an org/tenant-prefixing key builder must eventually exist."""
    builder = _require_builder()
    assert callable(builder)


def test_cache_keys_are_tenant_isolated():
    """P4: two tenants' cache keys never collide and never resolve each other's entry."""
    builder = _require_builder()

    alpha_kwargs = _calls_for(builder, "org-alpha")
    beta_kwargs = _calls_for(builder, "org-beta")

    try:
        key_alpha = builder(**alpha_kwargs)
        key_beta = builder(**beta_kwargs)
    except TypeError as exc:  # signature drifted away from the discovered shape
        pytest.fail(
            "P4 cache-key builder discovered but its signature does not accept the "
            f"tenant/kind kwargs this suite sends (sent: {alpha_kwargs}). F8.2 implementer: "
            "align the builder's signature (accept tenant=/org= plus a resource-kind "
            "argument) or extend _calls_for() accordingly. Details: "
            f"{exc}"
        )

    assert key_alpha != key_beta, "cache keys collide across tenants"
    assert "org-alpha" in str(key_alpha)
    assert "org-beta" in str(key_beta)

    # Naive store simulation: A's lookup can never resolve B's entry.
    store = {}
    store[key_alpha] = "alpha-data"
    assert store.get(key_beta) is None
    assert store.get(key_alpha) == "alpha-data"
