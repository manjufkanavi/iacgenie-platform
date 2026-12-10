# SPDX-License-Identifier: MPL-2.0
"""SCIM 2.0 provisioning HTTP surface (P5.4 / EVOLUTION-PLAN F8.10).

``users_router`` (``/scim/v2/Users``) and ``groups_router`` (``/scim/v2/Groups``)::

    GET    /scim/v2/Users?startIndex=&count=&filter=   list (paged, filterable)
    GET    /scim/v2/Users/{id}                         one principal
    POST   /scim/v2/Users                              create (admit or HOLD)
    PUT    /scim/v2/Users/{id}                         replace
    PATCH  /scim/v2/Users/{id}                         Operations (active=false = leaver)
    GET    /scim/v2/Groups?startIndex=&count=&filter=  list
    GET    /scim/v2/Groups/{id}                        one group
    POST   /scim/v2/Groups                             create
    PUT    /scim/v2/Groups/{id}                        replace

The provisioning logic lives in :mod:`scim.provisioning`; this module is HTTP
glue ONLY (routing, content negotiation, status codes), which is what keeps the
``scim/`` package liftable into ``ee/`` - see the boundary note below.

AUTHENTICATION IS NOT THE PLATFORM'S JWT PATH - HANDLE IT DISTINCTLY
--------------------------------------------------------------------
Every other router authenticates with ``Depends(verify_token)`` (local HS256
JWT, Keycloak-backed, carries ``uid``/``role``). A SCIM connector has no user
session: it presents a LONG-LIVED ORG-SCOPED BEARER TOKEN issued by an admin
(``POST /api/orgs/{org_id}/scim-token``) and stored hashed in ``scim_tokens``
(migration 046). Therefore:

* :func:`require_scim_principal` replaces ``verify_token`` on every route here.
  It answers 401 ``invalidAuth`` for a missing/unknown/revoked credential and
  publishes ``request.state.scim_org_id`` - the ONLY tenant source for these
  routes. Nothing in a path, query or body may nominate an organisation.
* ``middleware.org_context`` exempts ``/scim`` (it cannot resolve a tenant from
  a non-JWT credential and must not guess one); the SCIM routes bring their own.
* ``middleware.rate_limiting`` still applies - SCIM syncs are bursty but finite.
* Responses carry ``application/scim+json`` and errors use the SCIM Error
  envelope (:mod:`scim.errors`), never the house ``{"error","message","code"}``
  shape: a connector parses one dialect and chokes on the other.

EE BOUNDARY (where the premium extractor cuts)
----------------------------------------------
This module and the whole ``platform/backend/scim/`` package are CORE today and
stay MPL-2.0. Moving SCIM behind the BUSL paywall is meant to be mechanical:

    1. copy ``platform/backend/scim/`` -> ``ee/scim/`` and this file's routers;
    2. re-point the lazy imports inside ``scim/provisioning.py`` and
       ``scim/tokens.py`` (``repositories.org_repository``,
       ``services.idp_group_mapping``, ``services.audit``,
       ``services.email_service``, ``routers.orgs``) at their core homes - they
       are function-local precisely so nothing else has to move;
    3. swap the ``app_factory`` include for the ee one behind the licence guard.

No core module imports FROM ``ee/``, and nothing in ``scim/`` imports FastAPI,
so the cut is a directory move plus two import edits.
"""

from __future__ import annotations

import json
import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from scim.constants import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    SCIM_CONTENT_TYPE,
    scim_enabled,
)
from scim.errors import (
    ERR_INVALID_AUTH_Z,
    ERR_INVALID_SYNTAX,
    ScimApiError,
    err_invalid_auth,
    scim_error,
)
from scim.filters import parse_filter
from scim.protocol import clamp_paging
from scim.provisioning import (
    GROUP_LOCATION_BASE,
    USER_LOCATION_BASE,
    ScimProvisioningService,
)
from scim.tokens import ScimPrincipal, ScimTokenRepository

logger = logging.getLogger(__name__)

users_router = APIRouter(prefix="/scim/v2/Users", tags=["scim"])
groups_router = APIRouter(prefix="/scim/v2/Groups", tags=["scim"])


# ---------------------------------------------------------------------------
# Dependency seams (tests override these, production resolves lazily)
# ---------------------------------------------------------------------------


def get_scim_token_repository() -> ScimTokenRepository:
    """FastAPI dependency: the credential store (test seam)."""
    return ScimTokenRepository()


def get_scim_service() -> ScimProvisioningService:
    """FastAPI dependency: the provisioning service (test seam)."""
    return ScimProvisioningService()


TokenRepoDep = Annotated[ScimTokenRepository, Depends(get_scim_token_repository)]
ServiceDep = Annotated[ScimProvisioningService, Depends(get_scim_service)]


def require_scim_principal(request: Request, tokens: TokenRepoDep) -> ScimPrincipal:
    """Authenticate the connector and return its :class:`ScimPrincipal`.

    Deliberately NOT ``verify_token``: see the module docstring. A disabled
    installation answers 403 rather than 404 - the surface exists, the operator
    switched it off, and silence would send an admin hunting for a routing bug.
    """
    if not scim_enabled():
        raise scim_error(
            ERR_INVALID_AUTH_Z,
            "SCIM provisioning is disabled on this installation (SCIM_ENABLED).",
            status_code=403,
        )
    header = request.headers.get("authorization") or request.headers.get("Authorization") or ""
    scheme, _, presented = header.partition(" ")
    if scheme.strip().lower() != "bearer" or not presented.strip():
        raise err_invalid_auth("Expected 'Authorization: Bearer <scim token>'.")
    principal = tokens.authenticate(presented.strip())
    tokens.touch(principal.token_id)
    # Published for anything downstream that wants the tenant without re-deriving
    # it (logging, future RLS pinning). NEVER read from client input.
    request.state.scim_org_id = principal.org_id
    return principal


PrincipalDep = Annotated[ScimPrincipal, Depends(require_scim_principal)]


# ---------------------------------------------------------------------------
# Rendering helpers
# ---------------------------------------------------------------------------


def _respond(
    payload: dict[str, Any], status_code: int = 200, location: str | None = None
) -> JSONResponse:
    """Every SCIM reply is ``application/scim+json`` (RFC 7644 §3.12 norm).

    The media type is set EXPLICITLY on successes too: a connector that negotiates
    ``application/scim+json`` and receives ``application/json`` may reject the
    payload outright, and "it works in curl" is not an integration test.
    """
    headers = {"Location": location} if location else {}
    return JSONResponse(
        status_code=status_code,
        content=payload,
        headers=headers,
        media_type=SCIM_CONTENT_TYPE,
    )


async def _json_body(request: Request) -> dict[str, Any]:
    """Parse a request body as JSON, refusing garbage with ``invalidSyntax``."""
    raw = await request.body()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise scim_error(ERR_INVALID_SYNTAX, f"Request body is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise scim_error(ERR_INVALID_SYNTAX, "Request body must be a JSON object.")
    return parsed


def _paging(
    start_index: Annotated[int | None, Query(alias="startIndex")] = None,
    count: Annotated[int | None, Query(alias="count")] = None,
) -> tuple[int, int]:
    return clamp_paging(start_index, count or DEFAULT_PAGE_SIZE)


def _audit_context(request: Request, principal: ScimPrincipal) -> dict[str, Any]:
    client = request.client.host if request.client else None
    return {"actor": principal.actor_label, "ip": client, "ua": request.headers.get("user-agent")}


def _location(base: str, resource_id: Any) -> str:
    return f"{base}/{resource_id}"


# ---------------------------------------------------------------------------
# Error rendering - one handler for the whole prefix
# ---------------------------------------------------------------------------


def scim_http_error(error: ScimApiError) -> JSONResponse:
    """Turn a :class:`ScimApiError` into the §3.12 envelope + status."""
    return JSONResponse(
        status_code=error.status_code,
        content=error.as_dict(),
        media_type=SCIM_CONTENT_TYPE,
    )


def register_scim_error_handler(app) -> None:
    """Install the SCIM error renderer (called once from ``app_factory``).

    Handlers are app-global in FastAPI, so registering this makes it apply to
    ``ScimApiError`` everywhere - harmless, because only the SCIM stack raises it.
    """
    app.add_exception_handler(ScimApiError, lambda _request, exc: scim_http_error(exc))


# ---------------------------------------------------------------------------
# /scim/v2/Users
# ---------------------------------------------------------------------------


@users_router.get("")
async def list_users(
    request: Request,
    principal: PrincipalDep,
    service: ServiceDep,
    start_count: Annotated[tuple[int, int], Depends(_paging)],
    filter: Annotated[str | None, Query(description="RFC 7644 §3.4.2.2 filter")] = None,
) -> JSONResponse:
    """List the organisation's principals (members + outstanding holds)."""
    start_index, page_size = start_count
    node = parse_filter(filter)
    payload = service.list_users(
        principal.org_id,
        start_index=start_index,
        page_size=page_size,
        filter_node=node,
    )
    return _respond(payload)


@users_router.get("/{user_id}")
async def get_user(
    user_id: str,
    principal: PrincipalDep,
    service: ServiceDep,
) -> JSONResponse:
    """Read one principal. Another org's id is indistinguishable from a typo."""
    return _respond(service.get_user(principal.org_id, user_id))


@users_router.post("", status_code=201)
async def create_user(
    request: Request,
    principal: PrincipalDep,
    service: ServiceDep,
) -> JSONResponse:
    """Create a principal: ADMIT an existing account, or HOLD an unknown one.

    ``201 Created`` either way - a held address is a real, addressable SCIM
    resource (``active: false``) awaiting the F8.5 invitation acceptance.
    """
    body = await _json_body(request)
    ctx = _audit_context(request, principal)
    resource = service.create_user(principal.org_id, body, **ctx)
    return _respond(
        resource,
        status_code=201,
        location=_location(USER_LOCATION_BASE, resource.get("id")),
    )


@users_router.put("/{user_id}")
async def replace_user(
    user_id: str,
    request: Request,
    principal: PrincipalDep,
    service: ServiceDep,
) -> JSONResponse:
    """Replace the mutable attributes of a principal (``active: false`` deactivates)."""
    body = await _json_body(request)
    ctx = _audit_context(request, principal)
    return _respond(service.replace_user(principal.org_id, user_id, body, **ctx))


@users_router.patch("/{user_id}")
async def patch_user(
    user_id: str,
    request: Request,
    principal: PrincipalDep,
    service: ServiceDep,
) -> JSONResponse:
    """Apply RFC 7643 §3.5.1 ``Operations`` - the joiner-leaver switch lives here."""
    body = await _json_body(request)
    operations = body.get("Operations")
    if operations is None:
        operations = body.get("operations")
    ctx = _audit_context(request, principal)
    return _respond(
        service.patch_user(principal.org_id, user_id, operations or [], **ctx)
    )


# ---------------------------------------------------------------------------
# /scim/v2/Groups
# ---------------------------------------------------------------------------


@groups_router.get("")
async def list_groups(
    request: Request,
    principal: PrincipalDep,
    service: ServiceDep,
    start_count: Annotated[tuple[int, int], Depends(_paging)],
    filter: Annotated[str | None, Query(description="RFC 7644 §3.4.2.2 filter")] = None,
) -> JSONResponse:
    """List the organisation's SCIM groups (role-bearing vocabulary)."""
    start_index, page_size = start_count
    payload = service.list_groups(
        principal.org_id,
        start_index=start_index,
        page_size=page_size,
        filter_node=parse_filter(filter),
    )
    return _respond(payload)


@groups_router.get("/{group_id}")
async def get_group(
    group_id: str,
    principal: PrincipalDep,
    service: ServiceDep,
) -> JSONResponse:
    """Read one group."""
    return _respond(service.get_group(principal.org_id, group_id))


@groups_router.post("", status_code=201)
async def create_group(
    request: Request,
    principal: PrincipalDep,
    service: ServiceDep,
) -> JSONResponse:
    """Create a group and the role it confers."""
    body = await _json_body(request)
    ctx = _audit_context(request, principal)
    resource = service.create_group(principal.org_id, body, **ctx)
    return _respond(
        resource,
        status_code=201,
        location=_location(GROUP_LOCATION_BASE, resource.get("id")),
    )


@groups_router.put("/{group_id}")
async def replace_group(
    group_id: str,
    request: Request,
    principal: PrincipalDep,
    service: ServiceDep,
) -> JSONResponse:
    """Replace a group's display name, role and synced roster."""
    body = await _json_body(request)
    ctx = _audit_context(request, principal)
    return _respond(service.replace_group(principal.org_id, group_id, body, **ctx))


__all__ = [
    "MAX_PAGE_SIZE",
    "SCIM_CONTENT_TYPE",
    "get_scim_service",
    "get_scim_token_repository",
    "groups_router",
    "register_scim_error_handler",
    "require_scim_principal",
    "scim_http_error",
    "users_router",
]
