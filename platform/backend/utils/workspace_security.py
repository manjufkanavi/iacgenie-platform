# SPDX-License-Identifier: MPL-2.0
"""Shared workspace security helpers (lifted from routers/code.py — VFY-0.4).

``validate_path`` blocks path traversal for user supplied relative paths.
``check_edit_permissions`` enforces project level RBAC.

Both helpers live here (instead of inside a router module) so that
``routers/tofu.py`` can reuse them WITHOUT importing ``routers/code.py``.

FIX NOTE (VFY-0.4): the original implementation compared
``project.get("ownerId")`` but the postgres adapter returns snake_case rows
(``user_id``) and ``db.get_project(uid, workspace_id)`` ALREADY scopes the
lookup to rows owned by ``uid`` (WHERE id=:pid AND user_id=:uid). Combined
with the fact that no adapter implements ``get_project_team_members``, the
original function returned False for everybody. The lifted version treats a
found project row as owner-granted, and keeps a defensive team-member path
checking BOTH camelCase and snake_case keys.
"""

import logging
import os
from typing import Any, Dict

from fastapi import HTTPException

from db.db_provider import db_provider

logger = logging.getLogger(__name__)

#: Roles that grant edit access to a project/workspace.
EDIT_ROLES = ("admin", "editor", "owner")


async def check_edit_permissions(workspace_id: str, user: Dict[str, Any]) -> bool:
    """RBAC: True if the user owns the workspace/project or is an editor+.

    ``db.get_project`` is already scoped to user-owned rows, so a returned
    project implies ownership. Falls back to a team-member lookup when the
    adapter supports it (checks userId/user_id and role variants).
    """
    try:
        db = db_provider.adapter
        if not db:
            return False

        project = await db.get_project(user["uid"], workspace_id)
        if project:
            return True

        if hasattr(db, "get_project_team_members"):
            team_members = await db.get_project_team_members(workspace_id)
            for member in team_members or []:
                uid = member.get("userId") or member.get("user_id")
                if uid == user["uid"] and member.get("role") in EDIT_ROLES:
                    return True
        return False
    except Exception as e:
        logger.error(f"Error checking permissions: {e}")
        return False


def validate_path(path: str) -> str:
    """Strict input sanitization to prevent path traversal. Raises HTTPException 400.

    VFY-4.1: the degenerate normalisations "." and "" are rejected outright —
    they denote the workspace root itself, and writing 'files' onto a
    directory raised an unhandled IsADirectoryError (HTTP 500) downstream.
    """
    if not isinstance(path, str) or not path.strip():
        raise HTTPException(status_code=400, detail="Invalid path: empty")
    normalized_path = os.path.normpath(path)
    if (
        normalized_path.startswith("..")
        or "/../" in normalized_path
        or normalized_path.startswith("/")
        or normalized_path in ("..", ".")
        or normalized_path == ""
    ):
        raise HTTPException(status_code=400, detail="Invalid path: Path traversal detected")
    return normalized_path
