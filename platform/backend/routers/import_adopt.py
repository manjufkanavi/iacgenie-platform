# SPDX-License-Identifier: MPL-2.0
"""F6.4 — the ADOPT step's HTTP face (EVOLUTION-PLAN F6, design step 5).

One verb joins the F6.1/F6.3 surface under the SAME ``/api/import`` prefix (a
third router on one prefix is legal FastAPI, and keeping F6.4's endpoint in its
own module keeps the collision radius with the other two at zero -- the same
justification :mod:`routers.import_generate` documents):

=============================================  ===============================
``POST   /api/import/sessions/{id}/adopt``     Commit + import into state.
=============================================  ===============================

CONFIRMATION IS THE POINT. Adoption is the first wizard step that APPLIES: the
declarative ``import`` blocks make ``apply`` mutate state bookkeeping for live
resources, and a mistaken adoption is recovered by hand. So the body carries
``confirm`` and anything else -- 422 ``ADOPT_CONFIRM_REQUIRED`` -- because a
button mash must never import infrastructure. The refusal precedes authorization
checks: telling an unauthorized caller "you may not adopt" would advertise that
an endpoint exists which can do damage.

AUTHORIZATION MIRRORS routers.import_/import_generate EXACTLY (helpers copied
into this module -- house rule: routers stay self-contained, no cross-router
imports): project owner/admin only, ownership probed through
``adapter.get_project`` then the team roster, 403 ``IMPORT_MANAGER_REQUIRED``
otherwise. A missing database adapter is 503 ``DATABASE_UNAVAILABLE``.

REFUSALS ARRIVE READY-MADE. The machinery raises :class:`AdoptError` carrying
(http_status, code, message); this router only TRANSLATES it into the house
error envelope (``{"error": CODE, "message": ..., "code": CODE}``). Anything
else that escapes is a 500 ``ADOPTION_INTERNAL`` logged WITH the session id --
never a phantom success, never prose.

SUCCESS ANSWERS TWICE: the adoption receipt (camelCase, guards and guard report
included so the operator can SEE what was protected) and the REFRESHED session
row in the F6.1 camelCase shape, because the wizard's next screen reads
``session.status === 'adopted'``. The re-read degrades rather than fails: a flaky
SELECT must not turn a completed adoption into an error.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from middleware.auth_middleware import verify_access_token
from services import import_adopt as adopt_svc
from services.import_adopt import AdoptError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/import", tags=["import"])

#: Roles allowed to ADOPT (mirrors routers.import_ / routers.import_generate).
MANAGER_ROLES = ("owner", "admin")


# ---------------------------------------------------------------------------
# Seams (lazy + duck-typed, exactly like routers.import_)
# ---------------------------------------------------------------------------


def _current_adapter() -> Optional[Any]:
    """Live DB adapter, or ``None`` when this process has no database."""
    try:
        from app_factory import db_provider
    except Exception as exc:  # noqa: BLE001 - import-time failures are absence
        logger.debug("import_adopt router: app_factory/db_provider unavailable: %s", exc)
        return None
    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        return None
    if not any(hasattr(adapter, verb) for verb in ("execute_query", "execute_command")):
        return None
    return adapter


async def get_adopt_adapter() -> Optional[Any]:
    """Injectable DB seam (overridden in tests so nothing touches a socket)."""
    return _current_adapter()


# ---------------------------------------------------------------------------
# Error helpers (family copied from routers.import_, codes adjusted)
# ---------------------------------------------------------------------------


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
        "No database adapter is connected; brownfield adoption cannot run.",
    )


def _user_id(user: Optional[Dict[str, Any]]) -> str:
    return str((user or {}).get("uid") or (user or {}).get("sub") or "")


def _user_email(user: Optional[Dict[str, Any]]) -> str:
    return str((user or {}).get("email") or "").lower()


async def _caller_effective_role(
    uid: str, email: str, project_id: str, adapter: Any
) -> Optional[str]:
    """Ownership => 'owner'; otherwise the team-roster role; else None.

    Copied in SPIRIT from routers.import_ (house pattern: routers stay
    self-contained, no cross-router imports).
    """
    try:
        getter = getattr(adapter, "get_project", None)
        if getter is not None:
            project = await getter(uid, project_id)
            if project:
                return "owner"
    except Exception as exc:  # noqa: BLE001 - fall through to the roster check
        logger.debug("adopt RBAC ownership probe failed for %s: %s", project_id, exc)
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
        logger.debug("adopt RBAC roster probe failed for %s: %s", project_id, exc)
    return None


def _require_manager(role: Optional[str]) -> None:
    if role not in MANAGER_ROLES:
        raise _http(
            403,
            "IMPORT_MANAGER_REQUIRED",
            "Only project owners and admins can adopt brownfield infrastructure.",
        )


# ---------------------------------------------------------------------------
# Statements this router issues directly (the service issues the rest)
# ---------------------------------------------------------------------------

_PROBE_SESSION_SQL = (
    "SELECT id, project_id, status FROM import_sessions WHERE id = %(id)s"
)

_REFRESH_SESSION_SQL = (
    "SELECT id, project_id, cloud_account_ref, cloud, region, status, "
    "services_requested, tag_filters, summary_counts, total_resources, errors, "
    "created_by, created_at, updated_at FROM import_sessions WHERE id = %(id)s"
)

_SESSION_COLUMNS = (
    "id",
    "project_id",
    "cloud_account_ref",
    "cloud",
    "region",
    "status",
    "services_requested",
    "tag_filters",
    "summary_counts",
    "total_resources",
    "errors",
    "created_by",
    "created_at",
    "updated_at",
)


def _maybe_json(value: Any) -> Any:
    """Tolerant JSON-column decoder (delegates to the F6.1 helper)."""
    return adopt_svc._maybe_json(value)  # noqa: SLF001 - intra-family reuse


def _timestamp(value: Any) -> Optional[str]:
    if value in (None, ""):
        return None
    return str(value)


def _session_row_to_api(row: Any) -> Dict[str, Any]:
    """One ``import_sessions`` row -> the F6.1 camelCase API shape (copied).

    Rendered HERE rather than imported from :mod:`routers.import_` because the
    house rule forbids cross-router imports; the wizard reads this exact shape
    after every F6 verb, so a divergence would be a UI bug wearing a backend hat.
    """
    record = adopt_svc._row_map(row, _SESSION_COLUMNS)  # noqa: SLF001 - intra-family reuse
    return {
        "id": record.get("id"),
        "projectId": record.get("project_id"),
        "cloudAccountRef": record.get("cloud_account_ref"),
        "cloud": record.get("cloud") or "aws",
        "region": record.get("region"),
        "status": record.get("status"),
        "servicesRequested": _maybe_json(record.get("services_requested")),
        "tagFilters": _maybe_json(record.get("tag_filters")) or {},
        "summaryCounts": _maybe_json(record.get("summary_counts")) or {},
        "totalResources": int(record.get("total_resources") or 0),
        "errors": _maybe_json(record.get("errors")) or [],
        "createdBy": record.get("created_by"),
        "createdAt": _timestamp(record.get("created_at")),
        "updatedAt": _timestamp(record.get("updated_at")),
    }


# ---------------------------------------------------------------------------
# Request model
# ---------------------------------------------------------------------------


class AdoptRequest(BaseModel):
    """Body of ``POST /api/import/sessions/{id}/adopt``."""

    confirm: bool = Field(
        default=False,
        description=(
            "Must be true. Adoption APPLIES infrastructure changes: the import "
            "blocks make apply mutate state bookkeeping for live resources."
        ),
    )
    branch: Optional[str] = Field(
        default=None,
        description="Override for the migration branch name (default iacgenie/import-<sid>).",
    )
    repo_ref: Optional[str] = Field(
        default=None,
        description="Override for the destination repository ('owner/name' slug).",
    )
    skip_repo_commit: bool = Field(
        default=False,
        description=(
            "Development/demo escape hatch: import into state WITHOUT committing "
            "code. Audited, and echoed as repoCommitted=false."
        ),
    )


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------


def _adoption_to_api(adoption: Dict[str, Any]) -> Dict[str, Any]:
    """Snake_case adoption dict -> the camelCase wire shape."""
    guards = adoption.get("guards") or {}
    stripped = adoption.get("stripped") or {}
    drift = adoption.get("drift_baseline") or {}
    return {
        "id": adoption.get("id"),
        "sessionId": adoption.get("session_id"),
        "projectId": adoption.get("project_id"),
        "status": adoption.get("status"),
        "repoRef": adoption.get("repo_ref"),
        "branch": adoption.get("branch"),
        "repoCommitted": bool(adoption.get("repo_committed")),
        "commits": [
            {
                "path": commit.get("path"),
                "created": bool(commit.get("created")),
                "message": commit.get("message"),
            }
            for commit in (adoption.get("commits") or [])
            if isinstance(commit, dict)
        ],
        "stateKey": adoption.get("state_key"),
        "workspaceId": adoption.get("workspace_id"),
        "stateVersionBefore": adoption.get("state_version_before"),
        "stateVersionAfter": adoption.get("state_version_after"),
        "guards": {
            "preventDestroy": bool(guards.get("prevent_destroy")),
            "ignoreChanges": guards.get("ignore_changes"),
        },
        "guardReport": [
            {
                "address": verdict.get("address"),
                "preventDestroy": bool(verdict.get("prevent_destroy")),
                "ignoreChanges": bool(verdict.get("ignore_changes")),
            }
            for verdict in (adoption.get("guard_report") or [])
            if isinstance(verdict, dict)
        ],
        "stripped": {
            "removedBlocks": int(stripped.get("removedBlocks") or 0),
            "strippedFiles": list(stripped.get("strippedFiles") or []),
            "deletedFiles": list(stripped.get("deletedFiles") or []),
        },
        "driftBaseline": {
            "registered": bool(drift.get("registered")),
            "existed": bool(drift.get("existed")),
        },
        "errors": list(adoption.get("errors") or []),
        "warnings": list(adoption.get("warnings") or []),
        "createdAt": _timestamp(adoption.get("created_at")),
        "updatedAt": _timestamp(adoption.get("updated_at")),
    }


async def _refresh_session(adapter: Any, session_id: str) -> Optional[Dict[str, Any]]:
    """Re-read the session so the answer reflects the DATABASE, not memory."""
    try:
        rows = adopt_svc._rows(  # noqa: SLF001 - intra-family reuse
            await adopt_svc._query(adapter, _REFRESH_SESSION_SQL, {"id": session_id})  # noqa: SLF001
        )
    except Exception as exc:  # noqa: BLE001 - the adoption succeeded; degrade
        logger.warning("import_adopt router: could not re-read session %s: %s", session_id, exc)
        return None
    if not rows:
        return None
    return _session_row_to_api(rows[0])


# ---------------------------------------------------------------------------
# Endpoint
# ---------------------------------------------------------------------------


@router.post("/sessions/{session_id}/adopt", status_code=200)
async def adopt_session(
    session_id: str,
    body: Optional[AdoptRequest] = None,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_adopt_adapter),
) -> Dict[str, Any]:
    """Adopt a reviewed generation: commit code, import into project state.

    Order of gates: CONFIRM (cheapest, loudest) -> database present -> session
    exists (404) -> project owner/admin (403) -> delegate. Everything past that
    is :mod:`services.import_adopt`'s business, including the state-backend gate
    and the guards-default-on lint; this module never re-derives their policy.
    """
    request = body or AdoptRequest()
    ident = str(session_id or "").strip()
    if not request.confirm:
        raise _http(
            422,
            "ADOPT_CONFIRM_REQUIRED",
            "Adoption is never automatic; resend with confirm=true. Applying "
            "import blocks mutates state bookkeeping for live resources.",
        )
    if adapter is None:
        raise _requires_database()

    probe_rows = adopt_svc._rows(  # noqa: SLF001 - intra-family reuse
        await adopt_svc._query(adapter, _PROBE_SESSION_SQL, {"id": ident})  # noqa: SLF001
    )
    if not probe_rows:
        raise _http(404, "IMPORT_SESSION_NOT_FOUND", f"No import session with id '{ident}'.")
    probe = adopt_svc._row_map(probe_rows[0], ("id", "project_id", "status"))  # noqa: SLF001
    pid = str(probe.get("project_id") or "")

    uid = _user_id(user)
    role = await _caller_effective_role(uid, _user_email(user), pid, adapter)
    _require_manager(role)

    try:
        adoption = await adopt_svc.run_adoption(
            adapter,
            session_id=ident,
            user_id=uid,
            user_email=_user_email(user),
            branch=request.branch,
            repo_ref=request.repo_ref,
            skip_repo_commit=bool(request.skip_repo_commit),
        )
    except AdoptError as exc:
        raise _http(exc.http_status, exc.code, exc.message) from exc
    except Exception as exc:  # noqa: BLE001 - contained body, always
        logger.exception("import_adopt router: adoption crashed for session %s", ident)
        raise _http(
            500,
            "ADOPTION_INTERNAL",
            f"Brownfield adoption failed unexpectedly: {exc}",
        ) from exc

    refreshed = await _refresh_session(adapter, ident)
    if refreshed is None:
        # Degrade, do not fail: the adoption HAPPENED and its receipt is the
        # valuable half of this response.
        refreshed = {
            "id": ident,
            "projectId": pid,
            "status": adopt_svc.STATUS_ADOPTED,
        }
    return {"adoption": _adoption_to_api(adoption), "session": refreshed}


__all__ = ["AdoptRequest", "MANAGER_ROLES", "adopt_session", "get_adopt_adapter", "router"]
