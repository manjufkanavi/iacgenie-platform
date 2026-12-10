# SPDX-License-Identifier: MPL-2.0
"""Admin-configurable IdP group -> role mapping surface (EVOLUTION-PLAN §F8.7).

``idp_mapping_router`` (``/api/idp-mappings``)::

    GET    /api/idp-mappings                 list mappings (any authenticated user)
    POST   /api/idp-mappings                 add / replace a mapping (admin+)
    PUT    /api/idp-mappings/{mapping_id}    amend role / enabled / note (admin+)
    DELETE /api/idp-mappings/{mapping_id}    withdraw a mapping (admin+)
    GET    /api/idp-mappings/preview         what MY token hints at (self only)

Mounted by ``app_factory`` next to the F8.5 org routers. Distinct PREFIX on
purpose: the mapping is an INSTALLATION-level fact (the IdP realm belongs to
the whole install, not to one organisation), so hanging it under ``/api/orgs``
would imply a tenant scope migration 045 deliberately declined.

WHAT MAY AND MAY NOT HAPPEN HERE
--------------------------------
Writes reshape what the IdP may SUGGEST at login - never who is already in an
organisation. Admitting, demoting or elevating a person stays with
``routers/orgs.py`` (memberships, invites, overrides), and
``services.permissions.resolve_effective_role`` keeps ranking those ABOVE any
token-derived value. Consequently:

* READS are open to any authenticated user - seeing "group X maps to admin" is
  how an operator explains a greeting to a colleague, and the F8.4 registry
  carries no read actions to decorate anyway;
* WRITES ride ``require_ability("identity:mapping-manage")`` (canonical admin
  floor) because re-pointing the federation vocabulary is privilege shaping;
* every mutation lands an ``audit_logs`` row through the central F8.8 writer
  with ``org_id=NULL`` - an installation-level action attributed to a tenant
  would be a lie.

The rows themselves are edited by GROUP NAME (``POST``), addressed by UUID
(``PUT``/``DELETE``): Keycloak group names routinely contain spaces and slashes,
which do not belong in a path parameter.

ERROR CODING (§8 reference-coded errors)
----------------------------------------
``{"error": <LABEL>, "message": ..., "code": <CODE>}`` with codes:
``MAPPING_NOT_FOUND`` (404), ``INVALID_IDP_ROLE`` (422),
``INVALID_IDP_GROUP`` (422), ``IDP_MAPPING_STORE_UNAVAILABLE`` (503 - the
table is missing or the pool is down; an OPERATIONAL problem, not bad input).

OUT OF SCOPE BY DESIGN: SCIM provisioning (Phase 5), SAML attribute contracts,
and any automatic org join - this router configures vocabulary, nothing else.
"""

from __future__ import annotations

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from middleware.auth_middleware import verify_token
from routers.abilities import require_ability
from services.audit import log_admin_action
from services.idp_group_mapping import (
    GROUP_NAME_MAX_LENGTH,
    MAPPABLE_ROLES,
    NOTE_MAX_LENGTH,
    IdpGroupMappingError,
    IdpGroupMappingRepository,
    InvalidGroupNameError,
    configured_group_claims,
    extract_suggested_role,
    extract_token_groups,
    mapping_enabled,
    normalize_group_name,
)
from services.permissions import user_identifier

logger = logging.getLogger(__name__)

idp_mapping_router = APIRouter(prefix="/api/idp-mappings", tags=["idp-mapping"])

#: Listing bounds - §8 forbids unbounded listings even for small tables.
PAGE_SIZE_DEFAULT = 50
PAGE_SIZE_MAX = 200

#: Ability gating every mutation (registered in ``services.permissions``).
MANAGE_ABILITY = "identity:mapping-manage"


# ---------------------------------------------------------------------------
# Request/response bodies
# ---------------------------------------------------------------------------


class IdpMappingUpsert(BaseModel):
    """Body of ``POST /api/idp-mappings`` (also the create half of an edit)."""

    group: str = Field(
        ...,
        description="IdP group name as the realm spells it (path or leaf).",
        max_length=GROUP_NAME_MAX_LENGTH,
    )
    role: str = Field(..., description=f"One of {list(MAPPABLE_ROLES)}.")
    enabled: bool = Field(True, description="Disable to park a mapping without losing it.")
    note: str | None = Field(
        None, description="Free-text reminder for the next operator.", max_length=NOTE_MAX_LENGTH
    )


class IdpMappingUpdate(BaseModel):
    """Body of ``PUT /api/idp-mappings/{mapping_id}`` - every field optional."""

    role: str | None = Field(None, description=f"One of {list(MAPPABLE_ROLES)}.")
    enabled: bool | None = None
    note: str | None = Field(None, max_length=NOTE_MAX_LENGTH)


def get_idp_mapping_repository_dep() -> IdpGroupMappingRepository:
    """FastAPI dependency wrapping the DAO (the tests' seam)."""
    return IdpGroupMappingRepository()


RepoDep = Annotated[IdpGroupMappingRepository, Depends(get_idp_mapping_repository_dep)]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _http_error(status_code: int, label: str, code: str, message: str) -> HTTPException:
    """Reference-coded envelope (same shape ``routers/orgs.py`` answers with)."""
    return HTTPException(
        status_code=status_code,
        detail={"error": label, "message": message, "code": code},
    )


def _mapping_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row.get("id")),
        "group": row.get("idp_group"),
        "role": row.get("role"),
        "enabled": bool(row.get("enabled", True)),
        "note": row.get("note"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def _validate_role(role: str | None) -> str:
    if role is None:
        raise _http_error(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "VALIDATION_ERROR",
            "INVALID_IDP_ROLE",
            f"role is required and must be one of {list(MAPPABLE_ROLES)}",
        )
    normalized = normalize_group_name(role).lower()
    if normalized not in MAPPABLE_ROLES:
        raise _http_error(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "VALIDATION_ERROR",
            "INVALID_IDP_ROLE",
            f"role must be one of {list(MAPPABLE_ROLES)}, got {role!r}",
        )
    return normalized


def _store_unavailable(operation: str) -> HTTPException:
    """The operational 503 this router promises when the table/pool is unusable.

    Returned rather than raised so the call site keeps its ``raise ... from exc``
    chaining (the traceback names the failing query, the client gets a code).
    """
    logger.exception("idp_mapping: %s failed", operation)
    return _http_error(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "SERVICE_UNAVAILABLE",
        "IDP_MAPPING_STORE_UNAVAILABLE",
        "The IdP group mapping store is unavailable - has migration 045 been applied?",
    )


def _write_audit(
    repo: IdpGroupMappingRepository,
    *,
    actor: str,
    action: str,
    resource_id: str | None,
    details: dict[str, Any],
    request: Request | None = None,
) -> None:
    """Best-effort audit row via the central F8.8 writer. NEVER raises.

    ``org_id`` is NULL BY DESIGN: the mapping is installation-wide, so no
    tenant owns the change (044's documented legacy-null rule keeps it visible
    to platform operators, which is exactly who may make it).
    """
    try:
        engine = repo.engine
    except Exception:  # noqa: BLE001 - auditing must never sink the mutation
        logger.debug("idp_mapping: no engine for the audit row", exc_info=True)
        engine = None
    log_admin_action(
        actor,
        None,
        action,
        "idp_group_mapping",
        resource_id,
        details,
        ip=(request.client.host if request and request.client else None),
        ua=(request.headers.get("user-agent") if request else None),
        engine=engine,
    )


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@idp_mapping_router.get("")
async def list_mappings(
    repo: RepoDep,
    _principal: Annotated[dict[str, Any], Depends(verify_token)],
    limit: int = Query(PAGE_SIZE_DEFAULT, ge=1, le=PAGE_SIZE_MAX),
    offset: int = Query(0, ge=0),
    include_disabled: bool = Query(True),
) -> dict[str, Any]:
    """Mappings as configured, plus the claim names the resolver consults.

    The claim names ride along because they are the answer to "I added the
    group and nothing happened": if the realm emits a third spelling, the
    operator needs to SEE which claims are being read before hunting further.
    """
    try:
        rows = repo.list_mappings(include_disabled=include_disabled)
    except Exception as exc:  # noqa: BLE001 - surfaced as an operational 503
        raise _store_unavailable("listing mappings") from exc

    items = [_mapping_view(row) for row in rows]
    return {
        "items": items[offset : offset + limit],
        "total": len(items),
        "limit": limit,
        "offset": offset,
        "consulted_claims": list(configured_group_claims()),
        "mapping_enabled": mapping_enabled(),
        "assignable_roles": list(MAPPABLE_ROLES),
    }


@idp_mapping_router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_ability(MANAGE_ABILITY))],
)
async def upsert_mapping(
    body: IdpMappingUpsert,
    repo: RepoDep,
    request: Request,
    principal: Annotated[dict[str, Any], Depends(verify_token)],
) -> dict[str, Any]:
    """Add a mapping, or REPLACE the row for an equivalent group spelling."""
    role = _validate_role(body.role)
    try:
        row = repo.upsert_mapping(
            body.group, role, enabled=bool(body.enabled), note=body.note
        )
    except IdpGroupMappingError as exc:
        # The DAO owns the vocabulary checks; this only CODES the refusal.
        code = "INVALID_IDP_GROUP" if isinstance(exc, InvalidGroupNameError) else "INVALID_IDP_ROLE"
        raise _http_error(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "VALIDATION_ERROR", code, str(exc)
        ) from exc
    except Exception as exc:  # noqa: BLE001 - surfaced as an operational 503
        raise _store_unavailable("saving mapping") from exc

    _write_audit(
        repo,
        actor=user_identifier(principal),
        action="idp.group_mapping.saved",
        resource_id=row.get("id") and str(row["id"]),
        details={"group": row.get("idp_group"), "role": role, "enabled": bool(body.enabled)},
        request=request,
    )
    return _mapping_view(row)


@idp_mapping_router.put(
    "/{mapping_id}",
    dependencies=[Depends(require_ability(MANAGE_ABILITY))],
)
async def update_mapping(
    mapping_id: str,
    body: IdpMappingUpdate,
    repo: RepoDep,
    request: Request,
    principal: Annotated[dict[str, Any], Depends(verify_token)],
) -> dict[str, Any]:
    """Amend an existing row (park it, unpark it, or move it to another role)."""
    try:
        existing = repo.get_mapping_by_id(mapping_id)
    except Exception as exc:  # noqa: BLE001 - surfaced as an operational 503
        raise _store_unavailable("reading mapping") from exc
    if existing is None:
        raise _http_error(
            status.HTTP_404_NOT_FOUND,
            "NOT_FOUND",
            "MAPPING_NOT_FOUND",
            f"No IdP group mapping {mapping_id!r}",
        )

    role = (
        _validate_role(body.role)
        if body.role is not None
        else str(existing.get("role") or "")
    )
    enabled = bool(existing.get("enabled", True)) if body.enabled is None else bool(body.enabled)
    note = existing.get("note") if body.note is None else (body.note or "").strip()

    try:
        row = repo.upsert_mapping(
            str(existing.get("idp_group") or ""), role, enabled=enabled, note=note
        )
    except IdpGroupMappingError as exc:
        code = "INVALID_IDP_GROUP" if isinstance(exc, InvalidGroupNameError) else "INVALID_IDP_ROLE"
        raise _http_error(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "VALIDATION_ERROR", code, str(exc)
        ) from exc
    except Exception as exc:  # noqa: BLE001 - surfaced as an operational 503
        raise _store_unavailable("updating mapping") from exc

    _write_audit(
        repo,
        actor=user_identifier(principal),
        action="idp.group_mapping.updated",
        resource_id=mapping_id,
        details={
            "group": row.get("idp_group"),
            "role": role,
            "enabled": enabled,
        },
        request=request,
    )
    return _mapping_view(row)


@idp_mapping_router.delete(
    "/{mapping_id}",
    dependencies=[Depends(require_ability(MANAGE_ABILITY))],
)
async def delete_mapping(
    mapping_id: str,
    repo: RepoDep,
    request: Request,
    principal: Annotated[dict[str, Any], Depends(verify_token)],
) -> dict[str, Any]:
    """Withdraw a mapping. Anyone already admitted KEEPS their app-DB role."""
    # Existence is settled BEFORE the DELETE so an unusable store cannot be
    # mistaken for a missing row (404 would send an operator chasing a phantom).
    try:
        existing = repo.get_mapping_by_id(mapping_id)
    except Exception as exc:  # noqa: BLE001 - surfaced as an operational 503
        raise _store_unavailable("reading mapping") from exc
    if existing is None:
        raise _http_error(
            status.HTTP_404_NOT_FOUND,
            "NOT_FOUND",
            "MAPPING_NOT_FOUND",
            f"No IdP group mapping {mapping_id!r}",
        )
    try:
        removed = repo.delete_mapping(mapping_id)
    except Exception as exc:  # noqa: BLE001 - surfaced as an operational 503
        raise _store_unavailable("deleting mapping") from exc
    if not removed:
        # Vanished between the read and the delete - same honest answer.
        raise _http_error(
            status.HTTP_404_NOT_FOUND,
            "NOT_FOUND",
            "MAPPING_NOT_FOUND",
            f"No IdP group mapping {mapping_id!r}",
        )

    _write_audit(
        repo,
        actor=user_identifier(principal),
        action="idp.group_mapping.removed",
        resource_id=mapping_id,
        details={},
        request=request,
    )
    return {"removed": True, "id": mapping_id}


@idp_mapping_router.get("/preview")
async def preview_my_mapping(
    principal: Annotated[dict[str, Any], Depends(verify_token)],
) -> dict[str, Any]:
    """What the CURRENT token hints at - the caller's own groups only.

    Answers "why does the dashboard greet me as an admin?" without handing an
    operator a token-introspection oracle: the groups echoed back are the ones
    the caller presented, never anybody else's.
    """
    claims = dict(principal)
    groups = extract_token_groups(claims)
    mapped = extract_suggested_role(claims)
    return {
        "groups": groups,
        "consulted_claims": list(configured_group_claims()),
        "mapping_enabled": mapping_enabled(),
        "suggested_role": mapped.role if mapped else None,
        "matched_group": mapped.group if mapped else None,
        "matched_groups": list(mapped.matched) if mapped else [],
    }
