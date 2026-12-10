# SPDX-License-Identifier: MPL-2.0
"""Shared normalisation of ``model_configs`` rows coming from the DB providers.

``db_provider`` adapters do not agree on shape:

* ``postgres_adapter.get_model_config()`` nests provider settings under
  ``cfg["config"]`` (sourced from ``metadata.config``) and repeats them under
  ``cfg["metadata"]["config"]``;
* ``supabase_adapter`` returns a flat ``base_url``.

Historically ``routers/workflow.py`` lifted the nested ``base_url`` while
``celery_worker.py`` only inspected the top level, so the worker silently fell
back to ``http://127.0.0.1:1234/v1`` and litellm answered
``OpenAIException - Connection error`` (QA VFY-1.7 FINDING B).  Both call sites
now share this single normaliser.

Deliberately dependency-light: stdlib only, importable from the API, the Celery
worker and unit tests alike.
"""

import logging
import os
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

DEFAULT_PROVIDER = "custom"
DEFAULT_MODEL_NAME = ""
DEFAULT_API_KEY = "dummy"
DEFAULT_MAX_TOKENS = 8192
DEFAULT_TIMEOUT = 120
# Stored as a percentage (70 => 0.7); mirrors the /start handler historically.
DEFAULT_TEMPERATURE_PERCENT = 70
FALLBACK_BASE_URL = "http://127.0.0.1:1234/v1"
OLLAMA_FALLBACK_BASE_URL = "http://localhost:1234"


def _lookup_container(raw: Dict[str, Any], key: str, default: Any) -> Any:
    value = raw.get(key, default)
    return default if value is None else value


def extract_base_url(raw: Dict[str, Any]) -> Optional[str]:
    """Find ``base_url`` wherever an adapter chose to hide it.

    Checked in order: top level, ``config``, ``metadata.config``.
    """
    candidates = [raw.get("base_url")]

    nested = raw.get("config")
    if isinstance(nested, dict):
        candidates.append(nested.get("base_url"))

    metadata = raw.get("metadata")
    if isinstance(metadata, dict):
        inner = metadata.get("config")
        if isinstance(inner, dict):
            candidates.append(inner.get("base_url"))

    for candidate in candidates:
        if candidate:
            return str(candidate)
    return None


def provider_upper_safe(provider: str) -> str:
    """Upper-case provider name suitable for an environment variable prefix."""
    return "".join(ch if ch.isalnum() else "_" for ch in provider).upper()


def resolve_fallback_base_url(provider: Any) -> str:
    """Provider-scoped default, honouring ``<PROVIDER>_API_BASE`` overrides.

    Order: ``{PROVIDER}_API_BASE`` env var, then the historical per-provider
    localhost defaults, then the generic LM Studio style endpoint.
    """
    provider_lower = (provider or DEFAULT_PROVIDER).lower()
    env_value = os.getenv(f"{provider_upper_safe(provider_lower)}_API_BASE", "")
    if env_value:
        return env_value
    if provider_lower == "ollama":
        return OLLAMA_FALLBACK_BASE_URL
    return FALLBACK_BASE_URL


def scale_temperature(value: Any) -> float:
    """Convert the stored percentage into the 0.0-1.0 fraction litellm wants.

    Keeps the ``/start`` handler's arithmetic verbatim (``percent / 100``).
    NOTE: some adapters already return a fraction (e.g. ``0.7``); dividing that
    again is pre-existing behaviour and intentionally left untouched here.
    """
    if value is None:
        value = DEFAULT_TEMPERATURE_PERCENT
    try:
        return float(value) / 100.0
    except (TypeError, ValueError):
        logger.warning(
            "Non-numeric temperature %r; falling back to %s%%",
            value,
            DEFAULT_TEMPERATURE_PERCENT,
        )
        return DEFAULT_TEMPERATURE_PERCENT / 100.0


def normalize_db_model_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Normalise a DB model-config row into orchestrator/LLM-client kwargs.

    Output keys mirror the ``/start`` handler's mapping: ``provider``,
    ``model_name``, ``api_key``, ``base_url``, ``max_tokens``, ``temperature``,
    ``timeout``.
    """
    cfg: Dict[str, Any] = raw if isinstance(raw, dict) else {}

    provider = _lookup_container(cfg, "provider", DEFAULT_PROVIDER)
    base_url = extract_base_url(cfg)
    if not base_url:
        base_url = resolve_fallback_base_url(provider)
        logger.debug(
            "No base_url in model config (flat/nested/metadata.config); "
            "using provider fallback %s",
            base_url,
        )

    return {
        "provider": provider,
        # Adapters spell it "model" (postgres) or "model_name" (supabase).
        "model_name": cfg.get("model") or cfg.get("model_name") or DEFAULT_MODEL_NAME,
        "api_key": cfg.get("api_key") or DEFAULT_API_KEY,
        "base_url": base_url,
        "max_tokens": _lookup_container(cfg, "max_tokens", DEFAULT_MAX_TOKENS),
        "temperature": scale_temperature(cfg.get("temperature")),
        "timeout": _lookup_container(cfg, "timeout", DEFAULT_TIMEOUT),
    }
