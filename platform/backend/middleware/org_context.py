# SPDX-License-Identifier: MPL-2.0
"""Org-context middleware - where ``request.state.org_id`` is born (F8.2 Phase C).

EVERYTHING DOWNSTREAM BELIEVES THIS VALUE
-----------------------------------------
``request.state.org_id`` feeds the RLS pin (``db.tenant_scope.org_scope``), the
org-prefixed cache keys (``utils.cache_keys``), the org-prefixed object-storage
paths and the notification feed. Getting it wrong is not a local bug: it decides
whose rows, whose cache entries and whose files a request may touch. So the rule
is absolute:

    The org id comes from VERIFIED JWT CLAIMS or from an APP-DB MEMBERSHIP LOOKUP.
    Never from a query parameter, a path segment, a header or a request body.

A tenant id supplied by the client is a tenant id chosen by the client - the
classic IDOR that this middleware exists to make structurally impossible. There
is deliberately NO code path here that reads ``request.query_params``,
``request.state.project_id`` or any header for the org.

PRECEDENCE
----------
1. A verified ``org_id`` / ``organization_id`` / ``orgId`` claim on the token
   (Keycloak mints it once F8.7 maps IdP groups; until then it is simply absent).
2. Otherwise the user's membership in the app DB - the authorization source of
   truth per EVOLUTION-PLAN §F8 design 1 - resolved with the SAME attribution
   rule migration 042 backfilled with, so a live request and its historical rows
   land on the same tenant.

FAILURE MODE IS "NO TENANT", NEVER "GUESSED TENANT"
---------------------------------------------------
No bearer token, an unverifiable token, a user with no membership: ``org_id``
stays ``None`` and a warning is logged. Nothing is invented, and nothing raises -
raising would turn an IdP blip into a site-wide 500. Downstream, ``None`` means
the RLS policies see no ``app.current_org_id`` and return ZERO ROWS, which is the
same fail-closed answer the application layer gives (``NO_TENANT_SENTINEL``).

EXEMPTIONS
----------
Paths that must answer before any identity exists: ``/api/auth/*`` (login,
callback, refresh), health/readiness probes, the OpenAPI/docs surfaces, the
licence endpoints (an unlicensed install still has to be able to UPLOAD a grant)
and ``/scim/*`` (machine traffic carrying its own org-scoped credential).
They are exempt from RESOLVING an org; they are not exempt from enforcing one -
a route that needs a tenant must ask for it explicitly.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import Request, Response

logger = logging.getLogger(__name__)

#: Prefixes answered without resolving a tenant (see module docstring).
EXEMPT_PATH_PREFIXES: tuple[str, ...] = (
    "/api/auth",
    # P5.4: the SCIM provisioning surface authenticates with an ORG-SCOPED
    # bearer credential (scim_tokens), not a platform JWT - so there is no
    # user identity here to resolve a tenant FROM, and guessing one would be
    # worse than none. Those routes publish request.state.scim_org_id from the
    # VERIFIED credential instead (routers/scim.require_scim_principal).
    "/scim",
    "/health",
    "/healthz",
    "/readyz",
    "/metrics",
    "/docs",
    "/redoc",
    "/openapi.json",
    "/api/license",
)

#: Claim spellings accepted on a VERIFIED token, most specific first.
ORG_CLAIM_KEYS: tuple[str, ...] = ("org_id", "organization_id", "orgId")

#: Attribute written on ``request.state`` for every downstream consumer.
STATE_ATTRIBUTE = "org_id"

#: ``request.state`` attribute carrying the P5.8 engine-routing decision.
#: Readers (db providers, repositories, diagnostics) ask THIS instead of
#: consulting the registry themselves, so one request has one routing answer.
ENGINE_TARGET_ATTRIBUTE = "engine_target"


def is_exempt(path: str) -> bool:
    """True for paths that must work before (or without) an organisational identity.

    Matching is SEGMENT-AWARE: ``/api/authentication`` is not ``/api/auth`` and
    ``/docsomething`` is not ``/docs`` - a prefix that merely SHARES LETTERS with
    an exempt route would hand an attacker a tenant-free hole.
    """
    normalised = (path or "/").strip()
    if not normalised.startswith("/"):
        normalised = "/" + normalised
    for prefix in EXEMPT_PATH_PREFIXES:
        base = prefix.rstrip("/") or "/"
        if normalised == base or normalised.startswith(base + "/"):
            return True
    return False



def org_from_claims(user_info: dict[str, Any]) -> str | None:
    """Extract the org id from VERIFIED claims, or None when the token has none."""
    for key in ORG_CLAIM_KEYS:
        value = user_info.get(key)
        if value:
            return str(value)
    return None


async def resolve_org_for_request(
    user_info: dict[str, Any],
) -> str | None:
    """Claim first, membership second - both are trusted sources.

    The membership lookup is SYNCHRONOUS (the repositories speak SQL directly),
    so it is dispatched to a worker thread rather than blocking the event loop.
    """
    from_claim = org_from_claims(user_info)
    if from_claim:
        return from_claim

    user_id = user_info.get("uid") or user_info.get("sub") or user_info.get("user_id")
    if not user_id:
        return None

    from db.tenant_scope import resolve_org_for_user

    try:
        from starlette.concurrency import run_in_threadpool

        return await run_in_threadpool(resolve_org_for_user, user_id)
    except Exception:  # pragma: no cover - threadpool unavailable in exotic runners
        logger.warning("org context: membership lookup failed for %s", user_id, exc_info=True)
        return None


def bootstrap_engine_target(org_id: str | None = None) -> Any:
    """Shared target for BOOTSTRAP surfaces, built without consulting anything.

    Health probes, docs and the licence upload screen run before (or without) a
    tenant, so there is no routing decision to make - but downstream readers must
    still FIND the attribute instead of tripping over an ``AttributeError``.
    """
    from db import engine_router

    return engine_router.shared_target(org_id, "exempt-path")


async def engine_target_for(org_id: str | None) -> Any:
    """Which database engine serves this request's org (P5.8, THIN hook).

    One delegation to :mod:`db.engine_router`, off the event loop like the
    membership lookup above it, and NEVER fatal: routing is an optimisation with
    a safe default (shared RLS), so any failure degrades to the shared target
    rather than turning a registry hiccup into a 500. Cached inside the router,
    so steady state costs a dictionary read per request, not a query.
    """
    from db import engine_router

    try:
        from starlette.concurrency import run_in_threadpool

        return await run_in_threadpool(engine_router.route_for_request, org_id)
    except Exception:  # pragma: no cover - threadpool unavailable in exotic runners
        logger.warning(
            "org context: engine routing failed for org=%s - assuming shared", org_id, exc_info=True
        )
        return engine_router.shared_target(org_id, "router-error")


async def _verified_claims(request: Request) -> dict[str, Any] | None:
    """Claims from an already-resolved state, else a FULL token verification.

    TWO ISSUERS, ONE CALLER IDENTITY
    --------------------------------
    The local HS256 session token minted by ``utils.jwt_utils.generate_token``
    is tried FIRST; ``middleware.jwt_validator.get_current_user_info`` stays the
    FALLBACK for Keycloak/SSO tokens verified against the realm JWKS. Keeping
    that second half means this middleware still cannot disagree with the
    routers about who the caller is - one verifier, one set of semantics, one
    JWKS cache.

    Dropping the local half is what broke app log-ins: the JWKS verifier speaks
    RS256 only and answers an HS256 token with "Incorrect key type. Expected:
    'oct', Received: RSA", so a perfectly authenticated local user arrived HERE
    anonymous, resolved no org, and the fail-closed RLS then hid every tenant
    row (403s and empty lists sitting behind a completely valid session).
    """
    existing = getattr(request.state, "user_info", None)
    if isinstance(existing, dict) and existing:
        return existing

    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return None

    try:
        # Local HS256 app tokens FIRST, Keycloak/JWKS as the FALLBACK:
        # one caller identity, two issuers - never a valid session discarded.
        from utils.jwt_utils import verify_token as verify_local_token

        payload: dict[str, Any] | None = None
        try:
            payload = verify_local_token(auth_header.split(" ", 1)[1])
        except Exception as exc:  # noqa: BLE001 - ANY rejection means "not our issuer"
            # Malformed, expired, wrong secret, wrong audience: none of them is
            # an incident worth shouting about, and none may abort the request -
            # the JWKS verifier below still gets its chance with the SSO token.
            logger.debug(
                "org context: local HS256 token rejected (%s) - trying the JWKS leg", exc
            )
            payload = None

        if payload:
            # NORMALISED to the exact shape the routers publish downstream
            # (cf. jwt_validator.validate_keycloak_token: uid/email/role beside
            # the raw subject), so resolve_org_for_request and every reader
            # keyed on ``uid`` treat both issuers identically.
            return {
                "uid": payload.get("sub"),
                "user_id": payload.get("sub"),
                "email": payload.get("email"),
                "role": payload.get("role"),
            }

        from middleware.jwt_validator import get_current_user_info

        return await get_current_user_info(request)
    except Exception as exc:  # noqa: BLE001 - an identity crisis is never a 500
        # Never fabricated, never raised: an unverifiable caller simply has no
        # tenant, and the data layer answers that with zero rows.
        logger.warning("org context: token verification failed: %s", exc)
        return None


async def org_context_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Attach the caller's organisation to ``request.state`` (fail-closed)."""
    if is_exempt(request.url.path):
        setattr(request.state, STATE_ATTRIBUTE, None)
        # Bootstrap surfaces have no tenant, so they have no routing decision to
        # make - but readers still find the attribute rather than an AttributeError.
        setattr(request.state, ENGINE_TARGET_ATTRIBUTE, bootstrap_engine_target())
        return await call_next(request)

    org_id: str | None = None
    user_info = await _verified_claims(request)
    if user_info:
        org_id = await resolve_org_for_request(user_info)

    setattr(request.state, STATE_ATTRIBUTE, org_id)
    setattr(request.state, ENGINE_TARGET_ATTRIBUTE, await engine_target_for(org_id))
    if org_id is None and user_info:
        logger.info(
            "org context: no membership for user=%s - request runs tenant-less",
            user_info.get("uid"),
        )
    return await call_next(request)


def current_org_id(request: Request) -> str | None:
    """Reader used by routers/services; ``None`` means "no tenant, zero rows"."""
    value = getattr(request.state, STATE_ATTRIBUTE, None)
    return str(value) if value else None
