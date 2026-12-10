# SPDX-License-Identifier: MPL-2.0
"""Residency preflight: verify model is already served before firing completions.

Prevents triggering lazy-load paths on inference servers (oMLX, vLLM) that would
otherwise attempt to load a 34GB model and fail with HTTP 507 (memory ceiling).

Mechanism:
    GET {effective_base_url}/models with Host shim + configured headers
    Verify configured model ID is in the served list
    Cache verdicts briefly (30s TTL) to avoid probe storms

Failure semantics:
    - Model not in list → {"ok": False, "reason": "not_served", ...}
    - Endpoint unreachable → {"ok": False, "reason": "unreachable"}
    - HTTP 404 on /models → {"ok": True, "reason": "unsupported"} (proceed without guarantee)
    - HTTP 200 unparseable → {"ok": True, "reason": "unsupported"} (proceed, warn)
    - 401/403 → {"ok": False, "reason": "auth"}
"""

import asyncio
import logging
import time
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse

import httpx

from utils.gateway_host import effective_base_url, gateway_host_override

logger = logging.getLogger(__name__)

# Cache: {(eff_url, model_name): (monotonic_ts, result)}
# TTL 30s, max ~64 entries, simple eviction
_residency_cache: Dict[Tuple[str, str], Tuple[float, Dict[str, Any]]] = {}
_CACHE_TTL = 30.0
_CACHE_MAX_ENTRIES = 64


def _evict_cache() -> None:
    """Evict oldest entries if cache exceeds max size."""
    if len(_residency_cache) <= _CACHE_MAX_ENTRIES:
        return

    # Sort by timestamp, remove oldest half
    sorted_items = sorted(_residency_cache.items(), key=lambda x: x[1][0])
    to_remove = len(sorted_items) // 2
    for key, _ in sorted_items[:to_remove]:
        del _residency_cache[key]


def _get_cached(eff_url: str, model_name: str) -> Optional[Dict[str, Any]]:
    """Get cached residency verdict if still fresh."""
    key = (eff_url, model_name)
    if key not in _residency_cache:
        return None

    ts, result = _residency_cache[key]
    if time.monotonic() - ts > _CACHE_TTL:
        del _residency_cache[key]
        return None

    return result


def _set_cached(eff_url: str, model_name: str, result: Dict[str, Any]) -> None:
    """Cache residency verdict."""
    _evict_cache()
    _residency_cache[(eff_url, model_name)] = (time.monotonic(), result)


def models_url_for(base_url: str) -> str:
    """Derive the /models URL from a base_url.

    Handles:
        - Trailing slashes
        - /chat/completions suffix (swap to /models)
        - /v1 suffix (append /models)
    """
    cleaned = base_url.rstrip("/")

    # If it ends with /chat/completions or /completions, swap to /models
    if cleaned.endswith("/chat/completions"):
        return cleaned[: -len("/chat/completions")] + "/models"
    if cleaned.endswith("/completions"):
        return cleaned[: -len("/completions")] + "/models"

    # If it ends with /v1, append /models
    if cleaned.endswith("/v1"):
        return cleaned + "/models"

    # Otherwise append /v1/models
    return cleaned + "/v1/models"


async def check_model_residency(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """Verify the configured model is ALREADY served at base_url. Never loads.

    Args:
        cfg: Model config dict with keys:
            - base_url: Required endpoint URL
            - model_name: Required model identifier
            - api_key: Optional bearer token
            - headers: Optional extra headers
            - timeout: Optional request timeout (default 10s, max 10s)

    Returns:
        {
            "ok": bool,  # True = proceed, False = fail fast
            "reason": str,  # "served", "not_served", "unreachable", "unsupported", "auth", "missing_base_url"
            "message": str,  # Human-readable explanation
            "warning": Optional[str],  # Non-blocking warning (for "unsupported")
        }
    """
    base_url = cfg.get("base_url")
    model_name = cfg.get("model_name")

    if not base_url:
        return {
            "ok": False,
            "reason": "missing_base_url",
            "message": "No base_url in model config — configure it in AI Models → Base URL",
        }

    if not model_name:
        return {
            "ok": False,
            "reason": "missing_model_name",
            "message": "No model_name in config — configure it in AI Models → Model",
        }

    # Translate loopback → gateway alias + apply Host shim
    eff_url = effective_base_url(base_url)
    models_url = models_url_for(eff_url)

    # Check cache
    cached = _get_cached(eff_url, model_name)
    if cached:
        logger.debug(f"Residency cache hit for {model_name} at {eff_url}: {cached['reason']}")
        return cached

    # Build headers (mirror model_connectivity.request_headers semantics)
    headers = gateway_host_override(eff_url, cfg.get("headers")) or {}
    api_key = cfg.get("api_key")
    if api_key and api_key != "dummy":
        headers["Authorization"] = f"Bearer {api_key}"

    # Short timeout (max 10s) — this is a quick probe, not a completion
    timeout = min(float(cfg.get("timeout", 10)), 10.0)

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(models_url, headers=headers)

            # 401/403 → auth failure
            if response.status_code in (401, 403):
                result = {
                    "ok": False,
                    "reason": "auth",
                    "message": f"Authentication failed ({response.status_code}) at {eff_url} — check API key in AI Models",
                }
                _set_cached(eff_url, model_name, result)
                return result

            # 404 → provider lacks /models endpoint (proceed without guarantee)
            if response.status_code == 404:
                result = {
                    "ok": True,
                    "reason": "unsupported",
                    "warning": f"Endpoint {eff_url} does not support GET /models — cannot verify residency",
                }
                _set_cached(eff_url, model_name, result)
                return result

            # Other HTTP errors → unreachable
            if response.status_code >= 400:
                result = {
                    "ok": False,
                    "reason": "unreachable",
                    "message": f"Endpoint {eff_url} returned HTTP {response.status_code} — server may be down or misconfigured",
                }
                _set_cached(eff_url, model_name, result)
                return result

            # 200 OK — parse response
            try:
                data = response.json()
            except Exception as e:
                logger.warning(f"Unparseable /models response from {eff_url}: {e}")
                result = {
                    "ok": True,
                    "reason": "unsupported",
                    "warning": f"Endpoint {eff_url} returned unparseable /models response — cannot verify residency",
                }
                _set_cached(eff_url, model_name, result)
                return result

            # Collect all served model IDs/names
            served_ids = set()

            # OpenAI shape: {"data": [{"id": ...}, ...]}
            if isinstance(data.get("data"), list):
                for item in data["data"]:
                    if isinstance(item, dict) and "id" in item:
                        served_ids.add(str(item["id"]))

            # Splash shape: {"models": [{"name": ...}, ...]}
            if isinstance(data.get("models"), list):
                for item in data["models"]:
                    if isinstance(item, dict) and "name" in item:
                        served_ids.add(str(item["name"]))

            # Exact match first
            if model_name in served_ids:
                result = {
                    "ok": True,
                    "reason": "served",
                    "message": f"Model '{model_name}' is resident at {eff_url}",
                }
                _set_cached(eff_url, model_name, result)
                return result

            # Case-insensitive match
            model_lower = model_name.lower()
            for served_id in served_ids:
                if served_id.lower() == model_lower:
                    result = {
                        "ok": True,
                        "reason": "served",
                        "message": f"Model '{model_name}' is resident at {eff_url} (case-insensitive match)",
                    }
                    _set_cached(eff_url, model_name, result)
                    return result

            # Last-resort alias check: strip ONE leading provider-ish segment
            # (mirrors oMLX behavior: "unsloth/Qwen4" → "Qwen4")
            if "/" in model_name:
                stripped = model_name.split("/", 1)[1]
                if stripped in served_ids or stripped.lower() in [s.lower() for s in served_ids]:
                    result = {
                        "ok": True,
                        "reason": "served",
                        "message": f"Model '{model_name}' is resident at {eff_url} (alias match: '{stripped}')",
                        "warning": f"Matched via stripped name '{stripped}' — server may serve different model under this alias",
                    }
                    _set_cached(eff_url, model_name, result)
                    return result

            # Not found → fail fast
            result = {
                "ok": False,
                "reason": "not_served",
                "message": (
                    f"Model '{model_name}' is not served by {eff_url} — "
                    f"load it on the server or fix the model config (AI Models → Base URL/Model). "
                    f"Served models: {', '.join(sorted(served_ids)[:5])}"
                ),
            }
            _set_cached(eff_url, model_name, result)
            return result

    except httpx.TimeoutException:
        result = {
            "ok": False,
            "reason": "unreachable",
            "message": f"Timeout probing {eff_url}/models after {timeout}s — server may be overloaded or down",
        }
        _set_cached(eff_url, model_name, result)
        return result

    except httpx.RequestError as e:
        result = {
            "ok": False,
            "reason": "unreachable",
            "message": f"Cannot reach {eff_url}/models: {type(e).__name__}: {e}",
        }
        _set_cached(eff_url, model_name, result)
        return result

    except Exception as e:
        logger.exception(f"Unexpected error probing residency at {eff_url}")
        result = {
            "ok": False,
            "reason": "unreachable",
            "message": f"Unexpected error probing {eff_url}: {type(e).__name__}: {e}",
        }
        _set_cached(eff_url, model_name, result)
        return result