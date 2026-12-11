# SPDX-License-Identifier: MPL-2.0
"""

Projects Router

Handles project-related operations with Keycloak authentication

"""

from fastapi import APIRouter, HTTPException, Request, Body, Depends

from fastapi.responses import JSONResponse

from typing import Dict, Any


import logging

import traceback

from middleware.auth_middleware import verify_access_token
# F8.4: ability floors - the policy lives in services/permissions.py.
from routers.abilities import require_ability

from db.db_provider import db_provider

from middleware.validation import ProjectCreate, ProjectUpdate

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["Projects"])

# Mock database for testing (replace with actual PostgreSQL)

projects_db: Dict[str, Any] = {}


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
        return {"projects": projects}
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
        project = await db.create_project(user["uid"], body.dict())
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
        return {"project": project}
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
