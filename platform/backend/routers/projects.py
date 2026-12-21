# SPDX-License-Identifier: MPL-2.0
"""

Projects Router

Handles project-related operations with Keycloak authentication

"""

from fastapi import APIRouter, HTTPException, Request, Body, Depends

from fastapi.responses import JSONResponse

from typing import Dict, Any, Optional


import logging

import traceback

from middleware.auth_middleware import verify_access_token
# F8.4: ability floors - the policy lives in services/permissions.py.
from routers.abilities import require_ability

from db.db_provider import db_provider

from typing import get_args

from middleware.validation import (
    CM_DRIFT_CHANNELS,
    CM_DRIFT_INTERVAL_MAX_MINUTES,
    CM_SIM_PROFILES,
    CLOUD_PROVIDERS,
    CmToolValue,
    ProjectCreate,
    ProjectUpdate,
)

#: CM-tool vocabulary mirrored by the request models (migration 019) and the
#: DB CHECK projects_cmToolAllowed. Derived from the Literal so the two can
#: never drift apart.
CM_TOOL_VALUES = tuple(get_args(CmToolValue))

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["Projects"])

# Mock database for testing (replace with actual PostgreSQL)

projects_db: Dict[str, Any] = {}


def validate_cm_settings(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Validate the five CM sandbox/drift knobs (migration 057) in a request body.

    Args:
        payload: Raw or pydantic-dumped request dict. Keys that are absent (or
            None) are left untouched - partial-update semantics, mirroring
            routers/crud._resolve_project_cm_tool.

    Returns:
        The payload with ``cm_sim_profile`` normalised (stripped, lower-cased).

    Raises:
        HTTPException: 422 in the house shape
            (``{error: VALIDATION_ERROR, message, code}``, cf.
            routers/pipeline.py) when a supplied value violates the vocabulary
            pinned by migration 057's CHECK constraints or the card spec:
            UNSUPPORTED_CM_SIM_PROFILE, INVALID_CM_DRIFT_INTERVAL,
            UNSUPPORTED_CM_DRIFT_CHANNEL.
    """
    updates = dict(payload)

    # An explicit null means "no opinion" here, same as an omitted key: drop it
    # so the adapter never writes NULL into the NOT NULL boolean columns and
    # the DB defaults keep applying.
    for key in (
        "cm_sim_enabled",
        "cm_sim_profile",
        "cm_drift_enabled",
        "cm_drift_interval_minutes",
        "cm_drift_channels",
    ):
        if key in updates and updates[key] is None:
            del updates[key]

    if updates.get("cm_sim_profile") is not None:
        profile = str(updates["cm_sim_profile"]).strip().lower()
        if profile not in CM_SIM_PROFILES:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "VALIDATION_ERROR",
                    "message": (
                        f"Unsupported cm_sim_profile '{updates['cm_sim_profile']}'. "
                        f"Supported profiles: {', '.join(CM_SIM_PROFILES)}."
                    ),
                    "code": "UNSUPPORTED_CM_SIM_PROFILE",
                    "supported_cm_sim_profiles": list(CM_SIM_PROFILES),
                },
            )
        updates["cm_sim_profile"] = profile

    if updates.get("cm_drift_interval_minutes") is not None:
        interval = updates["cm_drift_interval_minutes"]
        # bool is a subclass of int in Python - refuse True/False explicitly.
        if (
            isinstance(interval, bool)
            or not isinstance(interval, int)
            or not (1 <= interval <= CM_DRIFT_INTERVAL_MAX_MINUTES)
        ):
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "VALIDATION_ERROR",
                    "message": (
                        f"cm_drift_interval_minutes must be an integer between 1 "
                        f"and {CM_DRIFT_INTERVAL_MAX_MINUTES} (7 days); got "
                        f"'{interval}'."
                    ),
                    "code": "INVALID_CM_DRIFT_INTERVAL",
                    "min_minutes": 1,
                    "max_minutes": CM_DRIFT_INTERVAL_MAX_MINUTES,
                },
            )

    if updates.get("cm_drift_channels") is not None:
        channels = updates["cm_drift_channels"]
        if not isinstance(channels, list) or any(
            not isinstance(channel, str) or channel not in CM_DRIFT_CHANNELS
            for channel in channels
        ):
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "VALIDATION_ERROR",
                    "message": (
                        f"cm_drift_channels must be a list drawn from "
                        f"{', '.join(CM_DRIFT_CHANNELS)}; got '{channels}'."
                    ),
                    "code": "UNSUPPORTED_CM_DRIFT_CHANNEL",
                    "supported_cm_drift_channels": list(CM_DRIFT_CHANNELS),
                },
            )

    return updates


def validate_workspace_combination(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Validate the T4 workspace elections (``cloud_provider`` x ``cm_tool``).

    Vocabulary-only boundary (migration 060 decision): ALL 12 cloud x CM-tool
    pairs are supported - infra is always OpenTofu regardless of provider and
    the CM tools are cloud-neutral config layers - so NO cross-field combo is
    ever rejected; only an out-of-vocabulary word dies here.

    Args:
        payload: Raw or pydantic-dumped request dict. Absent keys are left
            untouched (partial-update semantics). Explicit nulls are dropped
            (same convention as validate_cm_settings) so the DB defaults keep
            applying instead of poisoning the NOT NULL columns.

    Raises:
        HTTPException: 422 in the house shape
            (``{error: VALIDATION_ERROR, message, code}``) with codes
            UNSUPPORTED_CLOUD_PROVIDER / UNSUPPORTED_CM_TOOL when a value
            slips past the pydantic Literals (e.g. via a raw dict body) or
            needs normalization (strip/lower, like cm_sim_profile).
    """
    updates = dict(payload)

    for key in ("cloud_provider", "cm_tool"):
        if key in updates and updates[key] is None:
            del updates[key]

    if updates.get("cloud_provider") is not None:
        provider = str(updates["cloud_provider"]).strip().lower()
        if provider not in CLOUD_PROVIDERS:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "VALIDATION_ERROR",
                    "message": (
                        f"Unsupported cloud_provider '{updates['cloud_provider']}'. "
                        f"Supported providers: {', '.join(CLOUD_PROVIDERS)}."
                    ),
                    "code": "UNSUPPORTED_CLOUD_PROVIDER",
                    "supported_cloud_providers": list(CLOUD_PROVIDERS),
                },
            )
        updates["cloud_provider"] = provider

    if updates.get("cm_tool") is not None:
        tool = str(updates["cm_tool"]).strip().lower()
        if tool not in CM_TOOL_VALUES:
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "VALIDATION_ERROR",
                    "message": (
                        f"Unsupported cm_tool '{updates['cm_tool']}'. "
                        f"Supported tools: {', '.join(CM_TOOL_VALUES)}."
                    ),
                    "code": "UNSUPPORTED_CM_TOOL",
                    "supported_cm_tools": list(CM_TOOL_VALUES),
                },
            )
        updates["cm_tool"] = tool

    return updates


def with_cm_sandbox(project: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Make sure a project payload always advertises the migration-057 knobs.

    Rows written before migration 057 (or served by an adapter whose replica
    lags the DDL) can come back without the columns at all, so a missing value
    is normalised to the documented DB default rather than surfaced as
    ``undefined`` to a frontend that branches on it. Mirrors the cm_tool
    enrichment in routers/crud._with_cm_tool.
    """
    if not project:
        return project
    enriched = dict(project)
    defaults: Dict[str, Any] = {
        # T4 (migration 060): every response advertises both workspace
        # elections, so a lagging-replica row normalizes to the documented
        # defaults instead of surfacing `undefined`.
        "cloud_provider": "aws",
        "cm_tool": "none",
        "cm_sim_enabled": False,
        "cm_sim_profile": "container-native",
        "cm_drift_enabled": False,
        "cm_drift_interval_minutes": 1440,
        "cm_drift_channels": ["in-app"],
    }
    for key, default in defaults.items():
        if enriched.get(key) is None:
            # Copy list defaults so no two responses share one mutable object.
            enriched[key] = list(default) if isinstance(default, list) else default
    return enriched


async def ensure_unique_project_name(
    db: Any,
    user_id: str,
    name: Any,
    *,
    exclude_project_id: str | None = None,
) -> None:
    """P0.5: one project per name per owner.

    Raises HTTPException 409 with a structured detail
    ({"error": "CONFLICT", "message": ..., "code": "DUPLICATE_PROJECT_NAME"})
    when a trimmed, case-sensitive exact match of ``name`` already exists among
    ``db.list_projects(user_id)`` rows. ``exclude_project_id`` lets the rename
    path skip the project being renamed (so PUTting onto its own name passes).
    Scope is owner (user_id), matching what the dropdown renders; org-scoped
    uniqueness was rejected because the create path never stamps org_id.
    """
    requested = (name or "").strip()
    existing = await db.list_projects(user_id)
    for p in existing:
        if exclude_project_id is not None and p.get("id") == exclude_project_id:
            continue
        if (p.get("name") or "").strip() == requested:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "CONFLICT",
                    "message": (
                        f"A project named '{requested}' already exists. "
                        "Project names must be unique."
                    ),
                    "code": "DUPLICATE_PROJECT_NAME",
                },
            )


@router.get("/projects")
async def list_projects(request: Request) -> Dict[str, Any]:
    """List projects for authenticated user"""
    print("DEBUG: list_projects endpoint called")
    logging.info("DEBUG: list_projects endpoint called")
    try:
        # Get user from token using PostgreSQL authentication
        user = await verify_access_token(request)
        if not user:
            raise HTTPException(status_code=401, detail="Invalid token")
        db = db_provider.adapter
        if db is None:
            raise HTTPException(status_code=500, detail="Database not configured")
        projects = await db.list_projects(user["uid"])
        # Return projects in the format expected by frontend
        return {"projects": [with_cm_sandbox(project) for project in projects]}
    except HTTPException:
        # Re-raise HTTP exceptions as-is
        raise
    except Exception as e:
        logger.error(f"Error listing projects: {str(e)}")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post(
    "/projects",
    dependencies=[Depends(require_ability("project:create"))],
)
async def create_project(request: Request, body: ProjectCreate = Body(...)) -> Any:
    """Create a new project for authenticated user"""
    print("DEBUG: create_project endpoint called")
    logging.info("DEBUG: create_project endpoint called")
    try:
        # Get user from token using PostgreSQL authentication
        user = await verify_access_token(request)
        if not user or "uid" not in user:
            raise HTTPException(status_code=401, detail="Invalid token or user")
        db = db_provider.adapter
        if db is None:
            raise HTTPException(status_code=500, detail="Database not configured")
        # P0.5: one project per name per owner — the dropdown cannot tell apart
        # two rows literally named "prod-aws-platform".
        await ensure_unique_project_name(db, user["uid"], body.name)
        # CM sandbox/drift knobs (migration 057): validated before the write so
        # a bad vocabulary value is a structured 422, never a poisoned row or a
        # CHECK-constraint 500 from the database.
        create_payload = validate_workspace_combination(validate_cm_settings(body.dict()))
        project = await db.create_project(user["uid"], create_payload)
        if project and project.get("id"):
            # Auto-assign creator as owner in team_members so hasProjectEditAccess works
            try:
                await db.create_team_member(
                    user["uid"],
                    project["id"],
                    {
                        "email": user.get("email", ""),
                        "role": "owner",
                        "is_active": True,
                    },
                )
            except Exception as tm_err:
                logging.warning(
                    f"Could not add creator as team member (non-critical): {tm_err}"
                )
        # Return project in the format expected by frontend
        return {"project": project}
    except HTTPException:
        # Re-raise HTTP exceptions as-is
        raise
    except Exception as e:
        logging.error(f"Error in create_project: {e}")
        logging.error(f"Error type: {type(e)}")
        logging.error(f"Error args: {e.args}")
        logging.error(traceback.format_exc())
        return JSONResponse(
            status_code=500, content={"detail": f"Internal server error: {str(e)}"}
        )


@router.get("/projects/test")
async def test_projects() -> Dict[str, Any]:
    """Test endpoint to verify the router is working"""
    return {"message": "Projects router is working!", "status": "success"}


@router.get("/projects/{project_id}")
async def get_project(project_id: str, request: Request) -> Dict[str, Any]:
    """Get a specific project"""
    try:
        # Get user from token using PostgreSQL authentication
        user = await verify_access_token(request)
        if not user:
            raise HTTPException(status_code=401, detail="Invalid token")
        db = db_provider.adapter
        if db is None:
            raise HTTPException(status_code=500, detail="Database not configured")
        project = await db.get_project(user["uid"], project_id)
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")
        # Return project in the format expected by frontend
        return {"project": with_cm_sandbox(project)}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting project: {str(e)}")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.put(
    "/projects/{project_id}",
    dependencies=[Depends(require_ability("project:update"))],
)
async def update_project(
    project_id: str, request: Request, body: ProjectUpdate = Body(...)
) -> Dict[str, Any]:
    """Update a project (owner or admin only)"""
    try:
        # Get user from token using PostgreSQL authentication
        user = await verify_access_token(request)
        if not user:
            raise HTTPException(status_code=401, detail="Invalid token")
        db = db_provider.adapter
        if db is None:
            raise HTTPException(status_code=500, detail="Database not configured")
        # Check if project exists and user owns it or is admin
        project = await db.get_project(user["uid"], project_id)
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")
        # Check project-level RBAC: owner or admin
        if not hasattr(db, "get_project_team_members"):
            raise NotImplementedError(
                "get_project_team_members is not implemented on db adapter"
            )
        team_members = await db.get_project_team_members(project_id)
        user_role = None
        for member in team_members:
            uid = member.get("userId") or member.get("user_id")
            if uid == user["uid"]:
                user_role = member.get("role")
                break
        # P0.6: the mounted postgres adapter returns raw snake_case rows
        # (get_project -> dict(row._mapping), owner column is user_id); older
        # fakes/mocks seeded camelCase ownerId. Accept either so the ownership
        # check cannot KeyError into a 500 (mirrors the member uid lookup above
        # and utils/workspace_security.py).
        owner = (
            project.get("ownerId")
            or project.get("owner_id")
            or project.get("user_id")
        )
        if owner != user["uid"] and user_role != "admin":
            raise HTTPException(
                status_code=403,
                detail="Insufficient permissions: must be owner or admin",
            )
        # P0.5: close the rename hole — only when the caller actually sent a
        # name, excluding the project being renamed (self-rename must pass).
        updates = body.dict(exclude_unset=True)
        # CM sandbox/drift knobs (migration 057): structured 422 before any
        # write; exclude_unset already keeps omitted fields out of the update.
        updates = validate_cm_settings(updates)
        # T4: cloud_provider x cm_tool vocabulary check (structured 422 before
        # any write); no cross-field rejection - all 12 combos are supported.
        updates = validate_workspace_combination(updates)
        if (
            "name" in updates
            and (updates["name"] or "").strip() != (project.get("name") or "").strip()
        ):
            await ensure_unique_project_name(
                db, user["uid"], updates["name"], exclude_project_id=project_id
            )
        # Update project
        updated_project = await db.update_project(user["uid"], project_id, updates)
        return {"project": updated_project}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating project: {str(e)}")
        raise HTTPException(status_code=500, detail="Internal server error")


# F8.4: deletion used to admit ANY authenticated caller - the single largest
# hole the ability sweep closed. Destructive => admin floor.
@router.delete(
    "/projects/{project_id}",
    dependencies=[Depends(require_ability("project:delete"))],
)
async def delete_project(project_id: str, request: Request) -> Dict[str, Any]:
    """Delete a project"""
    try:
        # Get user from token using PostgreSQL authentication
        user = await verify_access_token(request)
        if not user:
            raise HTTPException(status_code=401, detail="Invalid token")
        db = db_provider.adapter
        if db is None:
            raise HTTPException(status_code=500, detail="Database not configured")
        # Check if project exists and user owns it
        project = await db.get_project(user["uid"], project_id)
        if not project:
            raise HTTPException(status_code=404, detail="Project not found")
        # Delete project
        await db.delete_project(user["uid"], project_id)
        return {"message": "Project deleted successfully"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting project: {str(e)}")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/projects/{project_id}/roles")
async def get_user_project_role(project_id: str, request: Request) -> Dict[str, Any]:
    """Get the current user's role for a given project and their global role"""
    user = await verify_access_token(request)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid token")
    roles = user.get("roles", {})
    project_role = roles.get("projects", {}).get(project_id, "viewer")
    global_role = roles.get("global", "user")
    return {
        "project_id": project_id,
        "project_role": project_role,
        "global_role": global_role,
    }
