# SPDX-License-Identifier: MPL-2.0
"""Address-correlation API (EVOLUTION-PLAN F2.6) - tofu address <-> cloud <-> CM.

=================================================================================  ==============================
``GET  /api/addresses``                                                            The inventory, filtered.
``POST /api/addresses/refresh``                                                     Re-extract sandbox state.
``PUT  /api/addresses/cm-node``                                                     Pin/release a CM node name.
``GET  /api/addresses/drift-correlation``                                           Drift events + their identity.
``GET  /api/addresses/summary``                                                     Coverage counters.
=================================================================================  ==============================

WHY THIS ROUTER EXISTS ON ITS OWN PREFIX
----------------------------------------
Deliberately NOT mounted under ``/api/state``: :mod:`routers.state` declares
``@router.get("/{session_id}")``, so ``/api/state/addresses`` would be captured
by that session-id route depending on include order. A distinct prefix removes
the footgun instead of relying on declaration order to dodge it.

WHAT IT ANSWERS
---------------
:mod:`services.state_addresses` maintains the mapping table (migration 035);
this module is its face. The valuable question is the last one: a drift event
says WHAT changed at ``aws_instance.web[0]`` - this router can say WHICH cloud
object that is (``cloud_id``/``arn``) and WHICH configuration-management node
owns it (``cm_node``), or admit that the state never disclosed either.

REFRESH IS EXTRACTION, NOT AUTHORSHIP
-------------------------------------
``POST /refresh`` re-reads ``terraform.tfstate`` from the sandboxes on disk and
upserts what the state SAYS. It never invents identity, never deletes rows that
vanished (absence stays visible as a stale ``last_seen``), and never touches a
``cm_node`` whose ``cm_node_source`` is ``'manual'``. With no database attached
it answers 503 ``DATABASE_UNAVAILABLE`` rather than a cheerful zero-count: a
silent no-op is indistinguishable from "nothing changed".

A MANUAL NODE OUTRANKS THE STATE
--------------------------------
``PUT /cm-node`` is the only writer allowed to assert a node name. Stamping it
``manual`` makes the override permanent against future extractions; sending
``cm_node: null`` hands the name back to the extractor. The actor is taken from
the token payload - never from a body field - exactly as approvals stamps
``resolved_by`` and :mod:`routers.drift` stamps its triage columns.

FILTERS ARE VALIDATED, NEVER INTERPOLATED
-----------------------------------------
Same oath :mod:`routers.drift` swears: predicates come from a whitelisted column
map, values bind as named parameters, and an unknown ``status`` is a structured
422 rather than an empty list that reads as "nothing is wrong".

AUTHORIZATION
-------------
No adapter => 503 ``DATABASE_UNAVAILABLE``; reads are open to any authenticated
caller (an inventory is not a secret, and the drift inbox beside it is not
either); mutations stamp WHO acted.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from middleware.auth_middleware import verify_access_token
from services.drift.events import EVENT_STATUSES
from services.drift.scheduler import SAFE_NAME_RE
from services.state_addresses import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    UnknownStatus,
    correlate_drift_events,
    list_mappings,
    refresh_workspace_mappings,
    set_manual_cm_node,
    summarize_mappings,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/addresses", tags=["addresses"])


# ---------------------------------------------------------------------------
# Adapter plumbing (lazy + duck-typed, exactly like routers.drift)
# ---------------------------------------------------------------------------


def _current_adapter() -> Optional[Any]:
    """Live DB adapter, or ``None`` when this process has no database."""
    try:
        from app_factory import db_provider
    except Exception as exc:  # noqa: BLE001 - import-time failures are absence
        logger.debug("addresses: app_factory/db_provider unavailable: %s", exc)
        return None

    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        return None
    if not any(hasattr(adapter, verb) for verb in ("execute_query", "execute_command")):
        return None
    return adapter


async def get_addresses_adapter() -> Optional[Any]:
    """Injectable DB seam (overridden in tests so nothing touches a socket)."""
    return _current_adapter()


# ---------------------------------------------------------------------------
# Error helpers (structured refusals - never prose to be regex-ed)
# ---------------------------------------------------------------------------


def _rejected(message: str, code: str, extra: Optional[Dict[str, Any]] = None) -> HTTPException:
    """Structured 422 - the shape every consumer of this API already parses."""
    detail: Dict[str, Any] = {"error": "VALIDATION_ERROR", "message": message, "code": code}
    if extra:
        detail.update(extra)
    return HTTPException(status_code=422, detail=detail)


def _http(
    status_code: int,
    code: str,
    message: str,
    extra: Optional[Dict[str, Any]] = None,
) -> HTTPException:
    """Structured refusal carrying machine-readable context."""
    detail: Dict[str, Any] = {"error": code, "message": message, "code": code}
    if extra:
        detail.update(extra)
    return HTTPException(status_code=status_code, detail=detail)


def _requires_database() -> HTTPException:
    """Rule 1: without a store there is nothing to display - and nothing to trust."""
    return _http(
        503,
        "DATABASE_UNAVAILABLE",
        "No database adapter is connected; address mappings cannot be listed or refreshed.",
    )


def _user_id(user: Optional[Dict[str, Any]]) -> str:
    """Who is acting, taken from the token the same way approvals reads it."""
    return str((user or {}).get("uid") or (user or {}).get("sub") or "")


def _require_pair(workspace_id: Any, resource_address: Any) -> tuple:
    """Both halves of a mapping row's identity, or a structured 422.

    The unique index is ``(workspace_id, resource_address)``; accepting either
    one alone would address no particular row at all.
    """
    workspace = str(workspace_id or "").strip()
    address = str(resource_address or "").strip()
    missing = [
        name
        for name, value in (("workspace_id", workspace), ("resource_address", address))
        if not value
    ]
    if missing:
        raise _rejected(
            f"Missing required field(s): {', '.join(missing)}.",
            "VALIDATION_ERROR",
            {"missing": missing},
        )
    return workspace, address


def _require_safe_workspace(workspace_id: Any) -> str:
    """Sandbox id grammar check - the same traversal defence the drift lane uses."""
    workspace = str(workspace_id or "").strip()
    if not workspace:
        return ""
    if not SAFE_NAME_RE.fullmatch(workspace):
        raise _rejected(
            f"'{workspace}' is not a usable workspace id.",
            "UNSAFE_WORKSPACE_ID",
            {"workspace_id": workspace},
        )
    return workspace


# ---------------------------------------------------------------------------
# Request models (inline, per house pattern - there is no central schemas module)
# ---------------------------------------------------------------------------


class RefreshAddressesRequest(BaseModel):
    """Re-extract sandbox state into ``state_addresses``.

    ``session_id`` narrows the sweep to ONE sandbox; omitting it refreshes every
    eligible sandbox under the configured workspace root.
    """

    session_id: Optional[str] = Field(
        default=None, description="Sandbox to refresh. Must satisfy the session-id grammar."
    )


class SetCmNodeRequest(BaseModel):
    """Assert (or release) the configuration-management node for one address.

    ``cm_node`` null RELEASES the override: the row returns to ``'derived'``
    and the next extraction may fill the name from tags again.
    """

    workspace_id: str = Field(..., description="Sandbox that owns the address.")
    resource_address: str = Field(..., description="Exact state address, e.g. aws_instance.web[0].")
    cm_node: Optional[str] = Field(
        default=None, description="Node name to pin, or null to hand it back to the extractor."
    )


# ---------------------------------------------------------------------------
# Endpoints (static/literal paths first, per house ordering)
# ---------------------------------------------------------------------------


@router.get("")
async def list_address_mappings(
    workspace_id: Optional[str] = Query(default=None, description="Restrict to one sandbox."),
    project_id: Optional[str] = Query(default=None, description="Restrict to one project."),
    cloud_id: Optional[str] = Query(default=None, description="Provider id, e.g. i-0abc123."),
    cm_node: Optional[str] = Query(default=None, description="Configuration-management node name."),
    address: Optional[str] = Query(default=None, description="Exact state resource address."),
    limit: int = Query(default=DEFAULT_LIMIT, description=f"Page size (clamped 1..{MAX_LIMIT})."),
    offset: int = Query(default=0, description="Rows to skip before paging."),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_addresses_adapter),
) -> Dict[str, Any]:
    """Known addresses for a sandbox/project/object/node, alphabetically ordered.

    ``returned`` is the SIZE OF THIS PAGE, not a grand total: the service hands
    back rows, and inventing a second counting query would bill every caller for
    a number this endpoint was never asked for.
    """
    if adapter is None:
        raise _requires_database()
    workspace = _require_safe_workspace(workspace_id)

    try:
        items = await list_mappings(
            adapter,
            workspace_id=workspace or None,
            project_id=project_id,
            cloud_id=cloud_id,
            cm_node=cm_node,
            address=address,
            limit=limit,
            offset=offset,
        )
    except Exception as exc:  # noqa: BLE001 - a missing table is not a 500 to hide
        logger.error("failed to list address mappings: %s", exc)
        raise _http(500, "ADDRESSES_QUERY_FAILED", "Could not read address mappings.") from exc
    return {"items": items, "returned": len(items)}


@router.post("/refresh")
async def refresh_addresses(
    body: RefreshAddressesRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_addresses_adapter),
) -> Dict[str, Any]:
    """Extract ``terraform.tfstate`` from the sandboxes into the mapping table.

    Reports what it DID - workspaces touched, addresses upserted, sandboxes
    skipped and why, per-row errors - because a refresh that silently covered
    three quarters of the estate is worse than one that visibly failed. Needs a
    database: without one there is nowhere to write, and claiming success would
    be a lie.
    """
    if adapter is None:
        raise _requires_database()

    session_id = _require_safe_workspace(body.session_id)
    try:
        result = await refresh_workspace_mappings(session_id=session_id or None)
    except Exception as exc:  # noqa: BLE001 - never claim a refresh that failed
        logger.error("address refresh failed: %s", exc)
        raise _http(500, "ADDRESS_REFRESH_FAILED", "The address refresh did not complete.") from exc

    if isinstance(result, dict) and result.get("ok") is False:
        # The refresh leg resolves its OWN adapter (it discovers sandboxes, and
        # the plan gives it no adapter argument). Should that disagree with the
        # seam this endpoint trusted, the honest answer is the SAME 503 - not a
        # 200 carrying {"ok": false}, which a client polling for completion
        # would read as "ran, found nothing".
        logger.warning("address refresh refused by the service: %s", result.get("error"))
        raise _requires_database()
    logger.info(
        "address refresh by %s (session=%s): %s",
        _user_id(user) or "anonymous",
        session_id or "-",
        result,
    )
    return result


@router.put("/cm-node")
async def set_cm_node(
    body: SetCmNodeRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_addresses_adapter),
) -> Dict[str, Any]:
    """Pin a CM node name to an address (``cm_node: null`` releases it).

    The response is the STORED row, re-read after the write: answering with the
    REQUESTED state would let this endpoint describe an override that a racing
    refresh never committed. An address the extractor has never seen is created
    as a stub carrying only the human fact - cloud columns stay NULL.
    """
    if adapter is None:
        raise _requires_database()

    workspace, address = _require_pair(body.workspace_id, body.resource_address)
    _require_safe_workspace(workspace)

    cm_node = body.cm_node
    if cm_node is not None:
        cm_node = str(cm_node).strip() or None

    who = _user_id(user)
    try:
        return await set_manual_cm_node(
            adapter,
            workspace_id=workspace,
            resource_address=address,
            cm_node=cm_node,
            actor=who,
        )
    except Exception as exc:  # noqa: BLE001 - report the fault, never a fake success
        logger.error("failed to set cm_node for %s/%s: %s", workspace, address, exc)
        raise _http(
            500, "ADDRESS_UPDATE_FAILED", "Could not record the CM node override."
        ) from exc


@router.get("/drift-correlation")
async def drift_correlation(
    workspace_id: Optional[str] = Query(default=None, description="Restrict to one sandbox."),
    project_id: Optional[str] = Query(default=None, description="Restrict to one project."),
    status: Optional[str] = Query(
        default=None, description=f"One of: {', '.join(EVENT_STATUSES)}."
    ),
    limit: int = Query(default=DEFAULT_LIMIT, description=f"Page size (clamped 1..{MAX_LIMIT})."),
    offset: int = Query(default=0, description="Rows to skip before paging."),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_addresses_adapter),
) -> Dict[str, Any]:
    """Drift events joined to the cloud/CM identity of the address they name.

    Every row carries ``correlated``: true when the state described that exact
    address. FALSE IS USEFUL INFORMATION - it means the resource was renamed,
    removed, or its sandbox state was never extracted, and the fix is to refresh
    rather than to investigate the drift.
    """
    if adapter is None:
        raise _requires_database()
    workspace = _require_safe_workspace(workspace_id)

    try:
        rows = await correlate_drift_events(
            adapter,
            workspace_id=workspace or None,
            project_id=project_id,
            status=status,
            limit=limit,
            offset=offset,
        )
    except UnknownStatus as exc:
        raise _rejected(
            str(exc),
            "INVALID_STATUS",
            {"value": status, "known_values": list(EVENT_STATUSES)},
        ) from exc
    except Exception as exc:  # noqa: BLE001 - a dead store is a coded 500
        logger.error("failed to correlate drift events: %s", exc)
        raise _http(500, "ADDRESSES_QUERY_FAILED", "Could not correlate drift events.") from exc

    return {"items": rows, "returned": len(rows)}


@router.get("/summary")
async def address_summary(
    workspace_id: Optional[str] = Query(default=None, description="Restrict to one sandbox."),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_addresses_adapter),
) -> Dict[str, Any]:
    """How much of the inventory can actually be ACTED ON.

    Counts rows with a cloud id (reachable), an ARN, a CM node (convergeable)
    and how many of those names humans pinned. ``oldest_last_seen`` is the
    staleness signal separating "nothing changed" from "nobody refreshed this in
    weeks" - the two readings an operator must never confuse.
    """
    if adapter is None:
        raise _requires_database()
    workspace = _require_safe_workspace(workspace_id)

    try:
        return await summarize_mappings(adapter, workspace_id=workspace or None)
    except Exception as exc:  # noqa: BLE001 - counts are worthless if invented
        logger.error("failed to summarise address mappings: %s", exc)
        raise _http(500, "ADDRESSES_QUERY_FAILED", "Could not summarise address mappings.") from exc
