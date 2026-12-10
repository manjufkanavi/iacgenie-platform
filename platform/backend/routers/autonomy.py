# SPDX-License-Identifier: MPL-2.0
"""Autonomy ladder + whitelist administration (EVOLUTION-PLAN F7.10).

Five verbs, all mounted UNDER ``routers.remediation`` (one ``include_router``
at the bottom of that module, same pattern as F7.8's approvals router) so the
public API stays a single ``/api/remediation`` surface:

===========================================  =========================================
``GET  /api/remediation/autonomy``                 The project's dial + whitelist + streaks.
``PUT  /api/remediation/autonomy``                 Opt in / re-tier (owner/admin, audited).
``GET  /api/remediation/whitelist``                Curated auto-remediation classes.
``POST /api/remediation/whitelist``                Admit a class (owner/admin, audited).
``DELETE /api/remediation/whitelist/{id}``         Revoke a class (owner/admin, audited).
``POST /api/remediation/proposals/{id}/classify``  Stamp a proposal's class.
===========================================  =========================================

Authorization mirrors routers.approvals: READS are open to any authenticated
caller (a level or a whitelist is not a secret — the Drift Inbox renders
them), WRITES require the project owner/admin. Every write lands an audit
entry; every refusal is a structured code, never prose to be regex-ed.

The enforcement itself lives in :mod:`services.remediation.autonomy` (the
engine consults these same tables at decision time); this router is the
ADMINISTRATION face only — it never approves anything by itself.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from middleware.auth_middleware import verify_access_token
from services.remediation import autonomy as eng

logger = logging.getLogger(__name__)

# NO prefix here on purpose: this router is INCLUDED underneath
# routers.remediation (whose prefix is /api/remediation), and FastAPI
# CONCATENATES parent+child prefixes — a second prefix here would double it.
router = APIRouter(tags=["remediation"])

#: Roles allowed to administer the ladder (mirrors routers.approvals).
MANAGER_ROLES = ("owner", "admin")


# ---------------------------------------------------------------------------
# Seams (lazy + duck-typed, exactly like routers.approvals)
# ---------------------------------------------------------------------------


def _current_adapter() -> Optional[Any]:
    """Live DB adapter, or ``None`` when this process has no database."""
    try:
        from app_factory import db_provider
    except Exception as exc:  # noqa: BLE001 - import-time failures are absence
        logger.debug("autonomy router: app_factory/db_provider unavailable: %s", exc)
        return None
    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        return None
    if not any(hasattr(adapter, verb) for verb in ("execute_query", "execute_command")):
        return None
    return adapter


async def get_autonomy_adapter() -> Optional[Any]:
    """Injectable DB seam (override in tests so nothing touches a socket)."""
    return _current_adapter()


# ---------------------------------------------------------------------------
# Error helpers (verbatim family from routers.approvals)
# ---------------------------------------------------------------------------


def _rejected(message: str, code: str, extra: Optional[Dict[str, Any]] = None) -> HTTPException:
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
    detail: Dict[str, Any] = {"error": code, "message": message, "code": code}
    if extra:
        detail.update(extra)
    return HTTPException(status_code=status_code, detail=detail)


def _requires_database() -> HTTPException:
    return _http(
        503,
        "DATABASE_UNAVAILABLE",
        "No database adapter is connected; autonomy settings cannot be read or written.",
    )


def _user_id(user: Optional[Dict[str, Any]]) -> str:
    return str((user or {}).get("uid") or (user or {}).get("sub") or "")


def _user_email(user: Optional[Dict[str, Any]]) -> str:
    return str((user or {}).get("email") or "").lower()


def _timestamp(value: Any) -> Optional[str]:
    if value in (None, ""):
        return None
    return str(value)


async def _caller_effective_role(
    uid: str, email: str, project_id: str, adapter: Any
) -> Optional[str]:
    """Ownership => 'owner'; otherwise the team-roster role; else None.

    Copied verbatim in SPIRIT from routers.approvals._caller_effective_role
    (the house pattern: routers stay self-contained, no cross-router imports).
    """
    try:
        getter = getattr(adapter, "get_project", None)
        if getter is not None:
            project = await getter(uid, project_id)
            if project:
                return "owner"
    except Exception as exc:  # noqa: BLE001 - fall through to the roster check
        logger.debug("autonomy RBAC ownership probe failed for %s: %s", project_id, exc)
    try:
        lister = getattr(adapter, "list_team_members", None)
        if lister is not None:
            members: List[Dict[str, Any]] = list(await lister(uid, project_id)) or []
            for member in members:
                if not isinstance(member, dict):
                    continue
                role = str(member.get("role") or "").lower()
                if not role:
                    continue
                if str(member.get("user_id") or member.get("userId") or "") == uid:
                    return role
                if email and str(member.get("email") or "").lower() == email:
                    return role
    except Exception as exc:  # noqa: BLE001
        logger.debug("autonomy RBAC roster probe failed for %s: %s", project_id, exc)
    return None


def _require_manager(role: Optional[str]) -> None:
    if role not in MANAGER_ROLES:
        raise _http(
            403,
            "REMEDIATION_MANAGER_REQUIRED",
            "Only project owners and admins can administer the autonomy ladder "
            "and the remediation whitelist.",
        )


async def _write_audit(
    adapter: Any,
    *,
    user_id: str,
    action: str,
    resource_type: str,
    resource_id: Optional[str],
    details: Dict[str, Any],
) -> bool:
    """Delegated to the engine's audit writer (typed path + raw fallback)."""
    return await eng._write_audit(  # noqa: SLF001 - deliberate intra-family reuse
        adapter,
        user_id=user_id,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        details=details,
    )


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class UpdateAutonomyRequest(BaseModel):
    project_id: str = Field(..., description="Project whose ladder is being set.")
    level: int = Field(..., description="0 report-only · 1 propose · 2 auto-whitelisted · 3 guarded-auto.")
    auto_after_n_approvals: Optional[int] = Field(
        default=None,
        description="Consecutive human approvals that earn a class auto-approval (1..50, default 3).",
    )


class CreateWhitelistRequest(BaseModel):
    project_id: str = Field(..., description="Project admitting the class.")
    class_key: str = Field(..., description="Drift/violation class identifier, e.g. 'tag-drift'.")
    category: str = Field(..., description="cosmetic | operational | structural | security.")
    description: Optional[str] = Field(default=None, description="Why this class is safe to automate.")


class ClassifyRequest(BaseModel):
    class_key: str = Field(..., description="Class this proposal belongs to.")


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------


def _settings_view(settings: Any) -> Dict[str, Any]:
    view = settings.as_dict()
    view["descriptor"] = eng.describe_level(view["level"])
    return view


def _entry_view(entry: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": entry.get("id"),
        "project_id": entry.get("project_id"),
        "class_key": entry.get("class_key"),
        "category": entry.get("category"),
        "description": entry.get("description"),
        "enabled": bool(eng._cell_true(entry.get("enabled"))) if entry.get("enabled") is not None else True,
        "added_by": entry.get("added_by"),
        "created_at": _timestamp(entry.get("created_at")),
        "auto_eligible": str(entry.get("category") or "").lower()
        not in eng.PROTECTED_CATEGORIES,
    }


def _streak_view(streak: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "project_id": streak.get("project_id"),
        "class_key": streak.get("class_key"),
        "consecutive_approvals": int(streak.get("consecutive_approvals") or 0),
        "total_approvals": int(streak.get("total_approvals") or 0),
        "total_rejections": int(streak.get("total_rejections") or 0),
        "total_auto_approvals": int(streak.get("total_auto_approvals") or 0),
        "last_decision_at": _timestamp(streak.get("last_decision_at")),
        "last_auto_approved_at": _timestamp(streak.get("last_auto_approved_at")),
        "updated_at": _timestamp(streak.get("updated_at")),
    }


# ---------------------------------------------------------------------------
# Endpoints — the ladder dial
# ---------------------------------------------------------------------------


@router.get("/autonomy")
async def get_autonomy(
    project: str = Query(..., alias="project_id", description="Project to inspect."),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_autonomy_adapter),
) -> Dict[str, Any]:
    """The project's full autonomy picture: dial + whitelist + earned streaks."""
    pid = str(project or "").strip()
    if not pid:
        raise _rejected("'project_id' is required.", "PROJECT_REQUIRED")
    if adapter is None:
        raise _requires_database()
    try:
        settings = await eng.fetch_settings(adapter, pid)
        entries = await eng.list_whitelist(adapter, pid)
        streaks = await eng.list_streaks(adapter, pid)
    except Exception as exc:  # noqa: BLE001
        logger.error("failed to read autonomy state for %s: %s", pid, exc)
        raise _http(500, "AUTONOMY_QUERY_FAILED", "Could not read autonomy settings.") from exc
    return {
        "settings": _settings_view(settings),
        "items": [_entry_view(entry) for entry in entries],
        "streaks": [_streak_view(streak) for streak in streaks],
    }


@router.put("/autonomy")
async def update_autonomy(
    body: UpdateAutonomyRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_autonomy_adapter),
) -> Dict[str, Any]:
    """Set the project's ladder (owner/admin). Audited — moving the dial is
    itself a governance act."""
    pid = str(body.project_id or "").strip()
    if not pid:
        raise _rejected("'project_id' is required.", "PROJECT_REQUIRED")
    if adapter is None:
        raise _requires_database()
    uid = _user_id(user)
    role = await _caller_effective_role(uid, _user_email(user), pid, adapter)
    _require_manager(role)

    try:
        saved = await eng.save_settings(
            adapter,
            pid,
            level=body.level,
            auto_after_n_approvals=body.auto_after_n_approvals,
            user_id=uid,
        )
    except eng.AutonomyValidationError as exc:
        raise _rejected(str(exc), "AUTONOMY_VALIDATION") from exc
    except Exception as exc:  # noqa: BLE001
        logger.error("failed to save autonomy settings for %s: %s", pid, exc)
        raise _http(500, "AUTONOMY_PERSIST_FAILED", "Could not save autonomy settings.") from exc

    await _write_audit(
        adapter,
        user_id=uid,
        action=eng.ACTION_AUTONOMY_UPDATED,
        resource_type="project",
        resource_id=pid,
        details={
            "project_id": pid,
            "level": saved["level"],
            "level_name": saved["level_name"],
            "auto_after_n_approvals": saved["auto_after_n_approvals"],
        },
    )
    logger.info("autonomy settings for project %s set to level %d by %s", pid, saved["level"], uid)
    return {"item": saved, "descriptor": eng.describe_level(saved["level"])}


# ---------------------------------------------------------------------------
# Endpoints — the whitelist
# ---------------------------------------------------------------------------


@router.get("/whitelist")
async def list_whitelist(
    project: str = Query(..., alias="project_id", description="Project to inspect."),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_autonomy_adapter),
) -> Dict[str, Any]:
    """Curated auto-remediation classes (any authenticated caller)."""
    pid = str(project or "").strip()
    if not pid:
        raise _rejected("'project_id' is required.", "PROJECT_REQUIRED")
    if adapter is None:
        raise _requires_database()
    try:
        entries = await eng.list_whitelist(adapter, pid)
    except Exception as exc:  # noqa: BLE001
        logger.error("failed to list whitelist for %s: %s", pid, exc)
        raise _http(500, "WHITELIST_QUERY_FAILED", "Could not read the whitelist.") from exc
    return {"items": [_entry_view(entry) for entry in entries]}


@router.post("/whitelist", status_code=201)
async def create_whitelist_entry(
    body: CreateWhitelistRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_autonomy_adapter),
) -> Dict[str, Any]:
    """Admit a class (owner/admin). Protected categories are ACCEPTED for
    inventory but the engine never auto-approves them — the entry view flags
    ``auto_eligible: false`` so the UI can tell the truth at admit time."""
    pid = str(body.project_id or "").strip()
    if not pid:
        raise _rejected("'project_id' is required.", "PROJECT_REQUIRED")
    if adapter is None:
        raise _requires_database()
    uid = _user_id(user)
    role = await _caller_effective_role(uid, _user_email(user), pid, adapter)
    _require_manager(role)

    try:
        entry = await eng.add_whitelist_entry(
            adapter,
            pid,
            class_key=body.class_key,
            category=body.category,
            description=body.description,
            user_id=uid,
        )
    except eng.WhitelistDuplicateError as exc:
        raise _http(409, "WHITELIST_DUPLICATE", str(exc), {"project_id": pid}) from exc
    except eng.AutonomyValidationError as exc:
        raise _rejected(str(exc), "WHITELIST_VALIDATION") from exc
    except Exception as exc:  # noqa: BLE001
        logger.error("failed to add whitelist entry for %s: %s", pid, exc)
        raise _http(500, "WHITELIST_PERSIST_FAILED", "Could not add the whitelist entry.") from exc

    await _write_audit(
        adapter,
        user_id=uid,
        action=eng.ACTION_WHITELIST_ENTRY_ADDED,
        resource_type="remediation_whitelist",
        resource_id=str(entry.get("id")),
        details={
            "project_id": pid,
            "class_key": entry.get("class_key"),
            "category": entry.get("category"),
            "auto_eligible": str(entry.get("category")).lower() not in eng.PROTECTED_CATEGORIES,
        },
    )
    logger.info("whitelist entry %s admitted for project %s by %s", entry.get("class_key"), pid, uid)
    return {"item": _entry_view(entry)}


@router.delete("/whitelist/{entry_id}")
async def delete_whitelist_entry(
    entry_id: str,
    project: str = Query(..., alias="project_id", description="Owning project."),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_autonomy_adapter),
) -> Dict[str, Any]:
    """Revoke a class (owner/admin). Revocation is INSTANT: the engine reads
    the live whitelist at decision time, so a parked/removed entry disqualifies
    pending proposals immediately. Streak history is kept (ledger integrity)."""
    pid = str(project or "").strip()
    ident = str(entry_id or "").strip()
    if not pid:
        raise _rejected("'project_id' is required.", "PROJECT_REQUIRED")
    if not ident:
        raise _rejected("'entry_id' is required.", "ENTRY_REQUIRED")
    if adapter is None:
        raise _requires_database()
    uid = _user_id(user)
    role = await _caller_effective_role(uid, _user_email(user), pid, adapter)
    _require_manager(role)

    try:
        existing = await eng.find_whitelist_entry_by_id(adapter, pid, ident)
    except Exception as exc:  # noqa: BLE001
        logger.error("failed to locate whitelist entry %s: %s", ident, exc)
        raise _http(500, "WHITELIST_QUERY_FAILED", "Could not read the whitelist entry.") from exc
    if existing is None:
        raise _http(
            404,
            "WHITELIST_ENTRY_NOT_FOUND",
            f"No whitelist entry with id '{ident}' in project '{pid}'.",
        )

    try:
        await eng.delete_whitelist_entry(adapter, pid, ident)
    except Exception as exc:  # noqa: BLE001
        logger.error("failed to delete whitelist entry %s: %s", ident, exc)
        raise _http(500, "WHITELIST_PERSIST_FAILED", "Could not delete the whitelist entry.") from exc

    await _write_audit(
        adapter,
        user_id=uid,
        action=eng.ACTION_WHITELIST_ENTRY_REMOVED,
        resource_type="remediation_whitelist",
        resource_id=ident,
        details={"project_id": pid, "class_key": existing.get("class_key")},
    )
    logger.info("whitelist entry %s revoked from project %s by %s", ident, pid, uid)
    return {"deleted": ident}


# ---------------------------------------------------------------------------
# Endpoint — proposal classification
# ---------------------------------------------------------------------------


@router.post("/proposals/{proposal_id}/classify")
async def classify_proposal(
    proposal_id: str,
    body: ClassifyRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_autonomy_adapter),
) -> Dict[str, Any]:
    """Stamp a proposal with its drift class (owner/admin of the project).

    Authorization comes FIRST (the proposal's project is probed before any
    mutation); the category is snapshotted from the LIVE whitelist entry — an
    unlisted class classifies with ``class_category: null`` and stays
    auto-INELIGIBLE until it is whitelisted (fails closed by design).
    """
    ident = str(proposal_id or "").strip()
    if not ident:
        raise _rejected("'proposal_id' is required.", "PROPOSAL_NOT_FOUND")
    if adapter is None:
        raise _requires_database()
    uid = _user_id(user)

    # Probe the owning project for the role check BEFORE mutating anything.
    proj_rows = eng._rows(  # noqa: SLF001 - deliberate intra-family reuse
        await eng._query(  # noqa: SLF001
            adapter,
            "SELECT project_id FROM remediation_proposals WHERE id = %(proposal_id)s",
            {"proposal_id": ident},
        )
    )
    if not proj_rows:
        raise _http(404, "PROPOSAL_NOT_FOUND", f"No remediation proposal with id '{ident}'.")
    pid = str(eng._row_map(proj_rows[0], ("project_id",)).get("project_id") or "")  # noqa: SLF001
    role = await _caller_effective_role(uid, _user_email(user), pid, adapter)
    _require_manager(role)

    try:
        result = await eng.classify_proposal(adapter, ident, body.class_key)
    except eng.AutonomyValidationError as exc:
        raise _rejected(str(exc), "CLASSIFY_VALIDATION") from exc
    except Exception as exc:  # noqa: BLE001
        logger.error("failed to classify proposal %s: %s", ident, exc)
        raise _http(500, "CLASSIFY_PERSIST_FAILED", "Could not classify the proposal.") from exc
    if not result.get("classified"):
        raise _http(404, "PROPOSAL_NOT_FOUND", f"No remediation proposal with id '{ident}'.")

    await _write_audit(
        adapter,
        user_id=uid,
        action=eng.ACTION_PROPOSAL_CLASSIFIED,
        resource_type="remediation_proposal",
        resource_id=ident,
        details={
            "project_id": pid,
            "class_key": result.get("class_key"),
            "class_category": result.get("class_category"),
            "whitelisted": bool(result.get("whitelisted")),
        },
    )
    return {"item": result}