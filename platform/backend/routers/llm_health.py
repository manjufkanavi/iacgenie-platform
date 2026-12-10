# SPDX-License-Identifier: MPL-2.0
"""Provider health probe, relayed THROUGH the backend (zero-config reachability).

=================================================================================================== ===============================================
``GET /api/llm-health?base_url=<endpoint-as-configured>``                                            Is THAT provider reachable from WHERE we sit?
=================================================================================================== ===============================================

WHY THE PROBE MOVED SERVER-SIDE
-------------------------------
The dashboard used to fetch ``<baseUrl>/models`` from the BROWSER. That only
works when the browser shares a machine (or an equally routable network) with
the inference server. Splash / Ollama / LM Studio bind LOOPBACK on the
workstation, so any browser that is not sitting on that box - a remotely
published dashboard, a teammate's laptop, a hardened CSP refusing the
cross-origin GET - collects "connection refused" for a provider that is
perfectly healthy. The fault was filed against the user's credentials.

The backend, meanwhile, ALREADY knows how to reach those boxes: it runs the
loopback -> host-gateway rewrite from :mod:`utils.gateway_host` at five other
egress sites (services/model_connectivity.py, models/custom.py,
agents/clarify_agent.py, modules/llm_proxy/service.py,
services/architect/intent.py) and the worker's coder call shares it. This route
exposes that same knowledge on a URL the browser can certainly reach - its own
API - so the reachability pill, the first-run wizard and the generator pre-flight
stop guessing from a machine that cannot see the provider.

ZERO USER CONFIGURATION
-----------------------
Operators type the address they use ON THEIR MACHINE
(``http://127.0.0.1:8000/v1``) and nothing further is asked of them:
:func:`~utils.gateway_host.effective_base_url` dials Docker's host-gateway alias
instead, and :func:`~utils.gateway_host.gateway_host_override` presents
``Host: 127.0.0.1:<port>`` so a loopback-binding daemon that vets the header
replies 200 instead of a bare 403. Public endpoints and compose service names
(``http://vllm:8000``) pass through byte-for-byte - the shim only fires on the
reserved gateway aliases.

HONESTY RULES (unchanged from the browser-side probe this replaces)
-------------------------------------------------------------------
* No HTTP answer at all => ``reachable: false`` with copy naming the fault
  (refused / blocked / timed out). We never invent a green light.
* A LIVE server that REFUSES (401 / 403 / 404) => ``reachable: true`` WITH the
  status spelled out: the network worked, the key or the path is the problem.
* 5xx => ``reachable: false`` - up, but unhealthy.
* Nothing escapes as an exception: the caller renders verdicts, it does not
  crash on them. Like every other probe here, a bad answer is DATA.

Authentication follows the house pattern (``verify_access_token``): the route
takes an arbitrary URL from the caller, so it is not anonymous surface area.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Annotated, Any

import httpx
from fastapi import APIRouter, Depends, Query

from middleware.auth_middleware import verify_access_token
from services.model_connectivity import models_url_for
from utils.gateway_host import effective_base_url, gateway_host_override

logger = logging.getLogger(__name__)

router = APIRouter(tags=["llm-health"])

#: Seconds spent talking to the provider when nothing is configured. Doubles as
#: the CEILING: the browser gives up far sooner than this, so an operator-set
#: value may shorten the wait but never extend the probe past it.
DEFAULT_PROBE_TIMEOUT_SECONDS = 10.0
PROBE_TIMEOUT_CEIL_SECONDS = 10.0

#: Env knob for impatient installs (satellite hosts behind a slow tunnel).
PROBE_TIMEOUT_ENV_VAR = "LLM_HEALTH_PROBE_TIMEOUT_SECONDS"

#: Closing suggestion appended to a "could not dial it" verdict.
UNREACHABLE_HINT = "start the local model server, or pick another model"


def probe_timeout_seconds() -> float:
    """Budget for one probe: configured value, clamped to :data:`PROBE_TIMEOUT_CEIL_SECONDS`.

    Garbage in the environment is ignored rather than raised - a mistyped knob
    must not turn the health route into a 500.
    """
    raw = os.getenv(PROBE_TIMEOUT_ENV_VAR, "")
    try:
        configured = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_PROBE_TIMEOUT_SECONDS
    return max(0.1, min(configured, PROBE_TIMEOUT_CEIL_SECONDS))


def _elapsed_ms(started: float) -> int:
    return max(0, round((time.perf_counter() - started) * 1000))


def _verdict(
    reachable: bool,
    status_code: int | None,
    latency_ms: int,
    detail: str,
    url: str,
) -> dict[str, Any]:
    """One shape for every exit path - what the UI paints."""
    return {
        "reachable": bool(reachable),
        "status_code": status_code,
        "latency_ms": int(latency_ms),
        "detail": detail,
        "url": url,
    }


def _transport_detail(exc: Exception, target: str, timeout: float) -> str:
    """Turn a transport fault into copy a human can act on. Never raises."""
    if isinstance(exc, httpx.TimeoutException):
        return (
            f"Timed out after {timeout:g}s waiting for {target} - the provider "
            "never answered"
        )
    text = f"{type(exc).__name__} {exc}".lower()
    if "ssl" in text or "certificate" in text:
        return (
            f"TLS handshake with {target} failed ({type(exc).__name__}) - the "
            "address answered, but not with trusted certificates"
        )
    return (
        f"Cannot reach {target} - connection refused or blocked "
        f"({type(exc).__name__}). The probe ran on the SERVER, not in your "
        f"browser, so {UNREACHABLE_HINT}"
    )


async def probe_provider(base_url: Any) -> dict[str, Any]:
    """Probe ``base_url`` from the backend. Always returns a verdict dict.

    Args:
        base_url: the provider endpoint exactly as the operator configured it
            (loopback spellings included - they are translated here).

    Returns:
        ``{reachable, status_code, latency_ms, detail, url}`` where ``url`` is
        the endpoint that was ACTUALLY dialed (post loopback rewrite), so the UI
        can show the truth rather than the wish.
    """
    requested = str(base_url or "").strip()
    # Loopback means "my container", never "your GPU box": dial the gateway and
    # present the Host the daemon expects (see utils/gateway_host.py).
    effective_url = effective_base_url(requested)
    target = models_url_for(effective_url)

    if not target:
        return _verdict(
            False,
            None,
            0,
            "No provider URL configured - set a Base URL (e.g. "
            "http://127.0.0.1:8000/v1) before probing",
            effective_url,
        )

    timeout = probe_timeout_seconds()
    headers = gateway_host_override(effective_url, None)
    started = time.perf_counter()

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(target, headers=headers)
    except httpx.TimeoutException as exc:
        return _verdict(
            False, None, _elapsed_ms(started), _transport_detail(exc, target, timeout), effective_url
        )
    except Exception as exc:  # noqa: BLE001 - a refused socket is a VERDICT, not a crash
        logger.debug("LLM health probe failed for %s: %s", target, exc)
        return _verdict(
            False,
            None,
            _elapsed_ms(started),
            _transport_detail(exc, target, timeout),
            effective_url,
        )

    status_code = getattr(response, "status_code", None)
    latency_ms = _elapsed_ms(started)
    numeric_status = status_code if isinstance(status_code, int) else None

    if numeric_status is None:
        return _verdict(True, None, latency_ms, f"Reached {target}", effective_url)

    if numeric_status >= 500:
        return _verdict(
            False,
            numeric_status,
            latency_ms,
            f"{effective_url} answered HTTP {numeric_status} - the provider is "
            "up but unhealthy",
            effective_url,
        )

    refusal_note = ""
    if numeric_status in (401, 403):
        refusal_note = " - reachable, but the key/host was rejected"
    elif numeric_status == 404:
        refusal_note = " - reachable, but that path does not exist (Base URL wrong?)"

    return _verdict(
        True,
        numeric_status,
        latency_ms,
        f"Reached {effective_url} in {latency_ms}ms (HTTP {numeric_status}){refusal_note}",
        effective_url,
    )


#: The endpoint under examination, exactly as the operator configured it.
BaseUrlQuery = Annotated[
    str,
    Query(
        description=(
            "Provider endpoint as configured, e.g. http://127.0.0.1:8000/v1. "
            "Loopback spellings are dialed through Docker's host gateway."
        )
    ),
]

#: Caller identity - the route takes an arbitrary URL from the browser, so it
#: is authenticated surface (house pattern, cf. routers/orgs.py).
CurrentUser = Annotated[dict[str, Any], Depends(verify_access_token)]


@router.get("/api/llm-health")
async def llm_health(base_url: BaseUrlQuery, user: CurrentUser) -> dict[str, Any]:
    """Report whether the configured provider is reachable FROM THE BACKEND."""
    return await probe_provider(base_url)
