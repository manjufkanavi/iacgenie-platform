# SPDX-License-Identifier: MPL-2.0
"""Budget policy surfaces (EVOLUTION-PLAN F3.6).

Three thin HTTP verbs over :mod:`services.policy.budget_gate` - the same evaluator
the apply path uses, so a dashboard preview and the eventual refusal can never
disagree about the arithmetic:

=====================================================  ==========================
``PUT  /api/projects/{project_id}/budget``             Set (or clear) the ceiling.
``GET  /api/projects/{project_id}/budget``             Ceiling + last 10 decisions.
``GET  /api/cost/budget-status?project_id=``           Would an apply pass RIGHT NOW?
=====================================================  ==========================

WHY A SEPARATE ROUTER MODULE
----------------------------
``routers/crud.py`` owns project CRUD, but it imports ``db.db_provider`` at module
scope, which drags the whole driver stack into any process that merely wants to
read a budget. This module follows the discipline proven by :mod:`routers.cost`
and :mod:`routers.architect`: the adapter is resolved LAZILY behind an injectable
dependency, so the module imports - and tests - on a machine with no database
drivers installed. Routes are grouped here (rather than sprinkled across two
existing files) so the entire budget surface can be reasoned about in one read.

THREE RULES THIS MODULE REFUSES TO BREAK
----------------------------------------
1. NEVER CLAIM A WRITE THAT DID NOT HAPPEN. Without an adapter the PUT answers
   ``"persisted": false`` and echoes the validated value; it does not invent a
   committed row (house rule inherited from ``routers/cost.py``).
2. MUTATIONS NEED AN OWNER. Setting a ceiling changes what other people are able
   to deploy, so ``PUT`` reuses the ownership/team-role logic of
   ``routers.crud.check_admin_or_owner``. Reads stay open to any authenticated
   caller, exactly like ``GET /api/cost/assumptions``.
3. STATUS IS A PREVIEW, NOT A LEDGER ENTRY. ``budget-status`` evaluates with
   ``persist=False``: browsing a dashboard must not litter the audit trail with
   phantom decisions.

House style: request/response models live here, auth is the shared
:func:`~middleware.auth_middleware.verify_access_token` dependency, and validation
faults answer a STRUCTURED 422 (machine-readable ``code``) rather than prose.
"""

from __future__ import annotations

import logging
import math
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from middleware.auth_middleware import verify_access_token
from services.policy.budget_gate import (
    check_project_budget,
    fetch_project_limit,
    latest_project_estimate,
    normalise_rows,
    recent_budget_decisions,
    row_cell,
    verdict_to_card,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["budget"])


#: How many audit rows ``GET /api/projects/{id}/budget`` replays.
RECENT_DECISIONS_LIMIT = 10

#: Roles that may manage a project's budget (mirrors routers.crud.check_admin_or_owner).
MANAGER_ROLES = ("owner", "admin")


# ---------------------------------------------------------------------------
# Adapter plumbing (lazy + duck-typed, exactly like routers.cost / routers.architect)
# ---------------------------------------------------------------------------


def _current_adapter() -> Optional[Any]:
    """Live DB adapter, or ``None`` when this process has no database.

    Defensive on purpose: a missing driver, an uninitialised pool and a unit test
    all legitimately land on ``None``, which here means "answer honestly about
    what could not be persisted" instead of exploding at import time.
    """
    try:
        from db.db_provider import db_provider  # imported lazily on purpose
    except Exception:  # noqa: BLE001 - any import fault degrades to "no db"
        logger.debug("db_provider unavailable - budget API runs without persistence")
        return None

    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        return None
    if not any(hasattr(adapter, verb) for verb in ("execute_query", "execute_command")):
        return None
    return adapter


async def get_budget_adapter() -> Optional[Any]:
    """Injectable DB seam (override in tests so nothing touches a socket)."""
    return _current_adapter()


# ---------------------------------------------------------------------------
# Validation helpers
# ---------------------------------------------------------------------------


def _rejected(message: str, code: str, extra: Optional[Dict[str, Any]] = None) -> HTTPException:
    """Structured 422 - the shape every consumer of this API already parses."""
    detail: Dict[str, Any] = {
        "error": "VALIDATION_ERROR",
        "message": message,
        "code": code,
    }
    if extra:
        detail.update(extra)
    return HTTPException(status_code=422, detail=detail)


def _normalise_ceiling(raw: Any) -> Optional[float]:
    """Validate ``max_monthly_cost``: a finite non-negative float, or ``None``.

    ``None`` (explicit null or omitted) means UNLIMITED. Negatives, NaN and
    infinities are rejected here rather than trusted to the database CHECK.
    """
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise _rejected(
            "'max_monthly_cost' must be a number or null.", "INVALID_BUDGET_VALUE"
        )
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise _rejected(
            f"'max_monthly_cost' ({raw!r}) is not a number.", "INVALID_BUDGET_VALUE"
        )
    if not math.isfinite(value):
        raise _rejected(
            "'max_monthly_cost' must be a finite number.", "INVALID_BUDGET_VALUE"
        )
    if value < 0:
        raise _rejected(
            "'max_monthly_cost' must be >= 0 (use null for unlimited).",
            "NEGATIVE_BUDGET",
            {"min": 0},
        )
    return round(value, 4)


def _clean_project_id(project_id: Any) -> str:
    pid = str(project_id or "").strip()
    if not pid:
        raise _rejected("'project_id' must not be blank.", "PROJECT_ID_REQUIRED")
    return pid


# ---------------------------------------------------------------------------
# Authorisation (mutations only - reads stay open to authenticated callers)
# ---------------------------------------------------------------------------


async def _require_budget_manager(
    project_id: str, user: Dict[str, Any], adapter: Any
) -> None:
    """403 unless the caller owns the project or holds an owner/admin role on it.

    Logic mirrors :func:`routers.crud.check_admin_or_owner` (ownership first, then
    the team-member roster), rebuilt against the INJECTED adapter so this module
    keeps its zero-import guarantee. Failure to prove entitlement is a denial: an
    unverifiable budget change is refused, never waved through.
    """
    uid = str((user or {}).get("uid") or (user or {}).get("sub") or "")
    try:
        getter = getattr(adapter, "get_project", None)
        if getter is not None:
            project = await getter(uid, project_id)
            if project:
                return
    except Exception as exc:  # noqa: BLE001 - fall through to the roster check
        logger.debug("budget RBAC ownership probe failed for %s: %s", project_id, exc)
    try:
        lister = getattr(adapter, "list_team_members", None)
        if lister is not None:
            members: List[Dict[str, Any]] = list(await lister(uid, project_id)) or []
            email = str((user or {}).get("email") or "").lower()
            for member in members:
                if not isinstance(member, dict):
                    continue
                if str(member.get("role") or "").lower() not in MANAGER_ROLES:
                    continue
                if str(member.get("user_id") or member.get("userId") or "") == uid:
                    return
                if email and str(member.get("email") or "").lower() == email:
                    return
    except Exception as exc:  # noqa: BLE001
        logger.debug("budget RBAC roster probe failed for %s: %s", project_id, exc)

    raise HTTPException(
        status_code=403,
        detail={
            "error": "FORBIDDEN",
            "message": "Only project owners and admins can change the budget.",
            "code": "BUDGET_MANAGER_REQUIRED",
        },
    )


# ---------------------------------------------------------------------------
# Persistence helpers (raw SQL through the adapter - see services.policy)
# ---------------------------------------------------------------------------


_UPDATE_CEILING_SQL = (
    "UPDATE projects SET max_monthly_cost = %(max_monthly_cost)s, "
    "updated_at = CURRENT_TIMESTAMP WHERE id = %(project_id)s"
)

#: Read-back probe: proves the write landed instead of trusting a return value.
_VERIFY_CEILING_SQL = (
    "SELECT id, max_monthly_cost FROM projects WHERE id = %(project_id)s"
)


async def _persist_ceiling(adapter: Any, project_id: str, value: Optional[float]) -> bool:
    """Write the ceiling, then PROVE it stuck by reading it back.

    Drivers disagree about what an UPDATE hands back (rowcount, ``None``, or a
    result object that explodes when fetched), so success is established by
    OBSERVATION. A silent no-op - wrong project id, revoked privilege, a trigger
    that rewrote the column - reports ``False`` instead of a triumphant lie.
    """
    params = {"max_monthly_cost": value, "project_id": project_id}
    runner = getattr(adapter, "execute_command", None) or getattr(
        adapter, "execute_query", None
    )
    if runner is None:
        raise RuntimeError("adapter exposes neither execute_command nor execute_query")

    result = runner(_UPDATE_CEILING_SQL, params)
    if hasattr(result, "__await__"):
        await result

    probe = getattr(adapter, "execute_query", None) or runner
    probed = probe(_VERIFY_CEILING_SQL, params)
    if hasattr(probed, "__await__"):
        probed = await probed
    rows = normalise_rows(probed)
    for row in rows:
        stored = row_cell(row, "max_monthly_cost", 1)
        if value is None:
            if stored is None:
                return True
            continue
        try:
            if stored is not None and abs(float(stored) - float(value)) < 1e-6:
                return True
        except (TypeError, ValueError):
            continue
    return False


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class BudgetUpdateRequest(BaseModel):
    """Set - or clear - a project's monthly ceiling."""

    max_monthly_cost: Optional[float] = Field(
        default=None,
        description=(
            "Maximum monthly spend in USD. Send null to remove the ceiling "
            "entirely; OMITTING the field is a 422 (silently clearing a budget "
            "is never the intent of a 'set budget' call)."
        ),
    )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.put("/projects/{project_id}/budget")
async def put_project_budget(
    project_id: str,
    body: BudgetUpdateRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_budget_adapter),
) -> Dict[str, Any]:
    """Set or clear the project's maximum monthly cost.

    Returns the updated fragment ``{"project_id", "max_monthly_cost"}`` plus an
    honest ``persisted`` flag. ``null`` lifts the ceiling (unlimited spend).
    """
    pid = _clean_project_id(project_id)
    # An OMITTED field must not silently lift a ceiling: asking to "set the
    # budget" without saying to what is a mistake, not a deletion.
    if "max_monthly_cost" not in body.model_fields_set:
        raise _rejected(
            "'max_monthly_cost' is required; send null to remove the ceiling.",
            "BUDGET_FIELD_REQUIRED",
        )
    ceiling = _normalise_ceiling(body.max_monthly_cost)

    if adapter is None:
        # Rule 1: never claim a write that did not happen.
        return {
            "project_id": pid,
            "max_monthly_cost": ceiling,
            "persisted": False,
            "note": "No database adapter is connected; the value was validated but not stored.",
        }

    await _require_budget_manager(pid, user or {}, adapter)

    try:
        persisted = await _persist_ceiling(adapter, pid, ceiling)
    except Exception as exc:  # noqa: BLE001 - details logged, never leaked
        logger.error("Failed to persist budget for project %s: %s", pid, exc)
        raise HTTPException(
            status_code=500,
            detail={
                "error": "STORAGE_ERROR",
                "message": "Could not persist the project budget.",
                "code": "BUDGET_PERSIST_FAILED",
            },
        )

    if not persisted:
        # Rule 1 again: the value was validated and SENT, but not confirmed.
        logger.warning("budget ceiling for %s could not be confirmed in storage", pid)
        return {
            "project_id": pid,
            "max_monthly_cost": ceiling,
            "persisted": False,
            "note": "The ceiling could not be confirmed in storage; nothing was changed.",
        }

    return {"project_id": pid, "max_monthly_cost": ceiling, "persisted": True}


@router.get("/projects/{project_id}/budget")
async def get_project_budget(
    project_id: str,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_budget_adapter),
) -> Dict[str, Any]:
    """Current ceiling plus the last ten gate decisions for this project."""
    pid = _clean_project_id(project_id)

    limit = await fetch_project_limit(adapter, pid) if adapter is not None else None
    decisions = (
        await recent_budget_decisions(adapter, pid, limit=RECENT_DECISIONS_LIMIT)
        if adapter is not None
        else []
    )
    return {
        "project_id": pid,
        "max_monthly_cost": limit,
        "unlimited": limit is None,
        "recent_decisions": decisions,
        # Honesty flag: without an adapter there is no history to show.
        "db_connected": adapter is not None,
    }


@router.get("/cost/budget-status")
async def budget_status(
    project_id: str = Query(..., min_length=1, description="Project to evaluate."),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_budget_adapter),
) -> Dict[str, Any]:
    """Would an apply for this project pass the budget gate right now?

    Read-only: the verdict is computed with ``persist=False`` so browsing a
    dashboard never writes audit rows. ``card`` is ``null`` when the project has
    no ceiling at all - there is genuinely nothing to display.
    """
    pid = _clean_project_id(project_id)

    limit = await fetch_project_limit(adapter, pid) if adapter is not None else None
    estimate = (
        await latest_project_estimate(adapter, pid) if adapter is not None else None
    )
    verdict = await check_project_budget(
        adapter, pid, estimate, persist=False
    )
    card = verdict_to_card(verdict) if limit is not None else None

    return {
        "project_id": pid,
        "limit": limit,
        "latest_estimate": estimate,
        "allowed": bool(verdict.allowed),
        "decision": verdict.decision,
        "card": card,
        "reasons": list(verdict.reasons),
        "persisted": False,
        "db_connected": adapter is not None,
    }
