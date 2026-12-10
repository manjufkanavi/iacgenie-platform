# SPDX-License-Identifier: MPL-2.0
"""Outbound connectivity probe behind the AI model-config "Test Connection" button.

Two entry points funnel through :func:`test_connection`:

* ``POST /api/model-configs/{project_id}/test-body`` - the wizard probing an
  UNSAVED form. The body arrives raw from the browser, so nothing is written to
  the database and nothing is decrypted;
* ``db/adapters/postgres_adapter.test_model_config()`` - the saved-config card,
  which loads the row, decrypts the key and forwards the rebuilt config here.

WHY LIST ``/models`` RATHER THAN ASK FOR A COMPLETION
-----------------------------------------------------
It is free, side-effect free and answers the question the operator actually
asked ("can THIS box reach THAT gateway WITH THIS key?"). A chat completion
costs money and fills a context window to prove the very same thing.

NORMALISATION: operators paste either ``https://gw/v1`` or the full
``https://gw/v1/chat/completions``; both have to land on ``.../models``.

HONESTY: every branch returns a verdict - a refused handshake, an unreachable
host and a mistyped path each say what happened and propose the next move.
Nothing escapes as an exception: the wizard renders outcomes, it does not crash
on them.
"""

import logging
import time
from typing import Any

import httpx

from utils.gateway_host import effective_base_url, gateway_host_override

logger = logging.getLogger(__name__)

#: Used when a config carries no usable timeout (seconds).
DEFAULT_TIMEOUT_SECONDS = 30.0

CHAT_COMPLETIONS_SUFFIX = "/chat/completions"

KEY_AUTH_SUGGESTION = (
    "Check API key / gateway auth (some gateways reject unknown Host headers)"
)
BASE_PATH_SUGGESTION = (
    "Base URL path wrong — must end with /v1 for OpenAI-compatible servers"
)
REACHABILITY_SUGGESTION = (
    "Is the endpoint reachable from the SERVER "
    "(containers cannot use 127.0.0.1 of the host)"
)


def models_url_for(base_url: Any) -> str:
    """Normalize a configured base URL into the models-listing URL.

    Trailing slashes are dropped; a ``/chat/completions`` suffix is swapped for
    ``/models``. Returns ``""`` when there is no endpoint to probe.
    """
    base = str(base_url or "").strip().rstrip("/")
    if not base:
        return ""
    if base.endswith(CHAT_COMPLETIONS_SUFFIX):
        base = base[: -len(CHAT_COMPLETIONS_SUFFIX)].rstrip("/")
    return f"{base}/models"


def request_headers(
    cfg: dict[str, Any], effective_url: str | None = None
) -> dict[str, str]:
    """Build the probe headers: identity first, operator overrides LAST.

    Merging ``cfg["headers"]`` last is deliberate - a gateway that inspects the
    ``Host`` header (virtual-host routing, some corporate proxies) must be able
    to win over the value httpx derived from the URL. Comparison ignores case so
    an ``authorization`` override REPLACES ours instead of shipping two copies.

    Underneath all of it sits the Docker host-gateway shim
    (:mod:`utils.gateway_host`): a config pointing at ``host.docker.internal``
    needs ``Host: 127.0.0.1:<port>`` or the host daemon replies 403. The same
    module turns a host-side ``http://127.0.0.1:<port>`` into that alias first,
    because loopback inside the container is the container itself.

    Args:
        cfg: the model config being probed.
        effective_url: base URL already translated by the caller; omitted means
            translate ``cfg["base_url"]`` here (kept equal to what gets dialed).
    """
    # loopback→gateway + Host shim (user types host-side URL)
    eff_url = (
        effective_base_url(str(cfg.get("base_url") or ""))
        if effective_url is None
        else effective_url
    )
    headers = gateway_host_override(eff_url, cfg.get("headers"))
    headers = {"Content-Type": "application/json", **headers}
    api_key = cfg.get("api_key") or ""
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    overrides = cfg.get("headers")
    if isinstance(overrides, dict):
        claimed = {str(key).lower() for key in overrides}
        merged = {key: value for key, value in headers.items() if key.lower() not in claimed}
        merged.update({str(key): str(value) for key, value in overrides.items()})
        headers = merged
    return headers


def timeout_seconds(cfg: dict[str, Any]) -> float:
    """Seconds httpx should give up after; falls back when unset/non-positive."""
    raw = cfg.get("timeout")
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT_SECONDS
    return seconds if seconds > 0 else DEFAULT_TIMEOUT_SECONDS


def _elapsed_ms(started: float) -> int:
    return max(0, round((time.perf_counter() - started) * 1000))


def _verdict(
    success: bool,
    message: str,
    elapsed_ms: int,
    status_code: int | None,
    suggestions: list,
) -> dict[str, Any]:
    """Single shape shared by every exit path (what the wizard renders)."""
    return {
        "success": success,
        "message": message,
        "response_time_ms": elapsed_ms,
        "status_code": status_code,
        "suggestions": suggestions,
    }


def diagnose_status(url: str, status_code: int) -> tuple[str, list[str]]:
    """Translate a non-200 answer into ``(message, suggestions)``."""
    if status_code in (401, 403):
        return (
            f"The gateway refused the credentials (HTTP {status_code}).",
            [
                KEY_AUTH_SUGGESTION,
                "Confirm the key belongs to this provider/account",
            ],
        )
    if status_code == 404:
        return (
            f"No model list at {url} (HTTP 404).",
            [
                BASE_PATH_SUGGESTION,
                "Some servers expose the catalogue at /v1/models only",
            ],
        )
    return (
        f"Unexpected answer from the gateway (HTTP {status_code}).",
        ["Inspect the gateway logs for the rejected request"],
    )


async def test_connection(cfg: dict[str, Any]) -> dict[str, Any]:
    """Probe a model configuration and report what REALLY happened.

    Args:
        cfg: config mapping - ``base_url``, ``api_key``, optional ``timeout``
            (seconds) and ``headers`` (merged last). Everything else is ignored.

    Returns:
        ``{success, message, response_time_ms, status_code, suggestions}``.
        Never raises: transport faults become ``success=False`` verdicts.
    """
    started = time.perf_counter()
    cfg = cfg if isinstance(cfg, dict) else {}

    try:
        # loopback→gateway + Host shim (user types host-side URL)
        eff_url = effective_base_url(str(cfg.get("base_url") or ""))
        url = models_url_for(eff_url)
        if not url:
            return _verdict(
                False,
                "No Base URL configured for this model.",
                _elapsed_ms(started),
                None,
                [
                    "Set the OpenAI-compatible endpoint (e.g. https://gateway.example.com/v1)",
                    BASE_PATH_SUGGESTION,
                ],
            )

        timeout = timeout_seconds(cfg)
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(url, headers=request_headers(cfg, eff_url))

        elapsed_ms = _elapsed_ms(started)
        status_code = getattr(response, "status_code", None)
        if status_code == 200:
            return _verdict(
                True,
                f"Connection verified ({elapsed_ms} ms)",
                elapsed_ms,
                status_code,
                [],
            )

        message, suggestions = diagnose_status(url, int(status_code or 0))
        return _verdict(False, message, elapsed_ms, status_code, suggestions)
    except httpx.TimeoutException as exc:
        elapsed_ms = _elapsed_ms(started)
        logger.warning("Model connectivity probe timed out: %s", exc)
        return _verdict(
            False,
            "The endpoint did not answer within the configured timeout "
            f"({exc.__class__.__name__}).",
            elapsed_ms,
            None,
            [
                "Raise the request timeout in the advanced settings",
                REACHABILITY_SUGGESTION,
            ],
        )
    except Exception as exc:  # noqa: BLE001 - the wizard renders, it never crashes
        elapsed_ms = _elapsed_ms(started)
        logger.warning("Model connectivity probe failed: %s", exc)
        return _verdict(
            False,
            f"Could not reach the endpoint: {exc}",
            elapsed_ms,
            None,
            [REACHABILITY_SUGGESTION, BASE_PATH_SUGGESTION],
        )
