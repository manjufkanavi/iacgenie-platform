# SPDX-License-Identifier: MPL-2.0
"""GT-2: session ownership meta for workflow-generated sessions.

Writing <WORKSPACE_ROOT>/<sid>/.iacgenie-tofu.json at workflow start lets
routers.tofu._authorize_session authorize the /api/tofu/* stage APIs against
the authenticated principal that started the session, instead of falling
through to check_edit_permissions(sid) (which treats the session id as a
project id and 403s every generated session).

All writes are BEST-EFFORT: failures are logged and swallowed so they can
never break pipeline start/resume (mirrors services/plan_pipeline.py).
"""

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

META_FILENAME = ".iacgenie-tofu.json"
DEFAULT_WORKSPACE_ROOT = "/workspace/sandboxes"


def session_workspace_root() -> str:
    """Workspace root, read from the environment AT CALL TIME."""
    return os.environ.get("WORKSPACE_ROOT", DEFAULT_WORKSPACE_ROOT)


def write_session_owner_meta(
    session_id: str,
    *,
    user_id: Any,
    email: Optional[str] = None,
    project_id: Optional[str] = None,
    created_from_workflow: bool = True,
    overwrite: bool = False,
) -> bool:
    """Best-effort write of the session ownership meta file.

    Args:
        session_id: Sandbox/session identifier (directory name under the root).
        user_id: AUTHENTICATED principal uid (user["uid"]) — never a
            client-supplied body field.
        email: Principal email, may be None.
        project_id: Project/workspace id the session belongs to, may be None.
        created_from_workflow: Provenance flag; True for workflow starts.
        overwrite: When False (default) an EXISTING meta file is preserved
            untouched (backward compat with manually seeded metas); returns
            True without writing.

    Returns:
        True when a meta file exists (written now or already present),
        False when it could not be written. NEVER raises.
    """
    if not session_id or not user_id:
        logger.warning(
            "GT-2: skipping session ownership meta (session_id=%r user_id=%r)",
            session_id,
            user_id,
        )
        return False
    path = Path(session_workspace_root()) / str(session_id) / META_FILENAME
    try:
        if not overwrite and path.is_file():
            return True  # preserve existing / manually seeded meta
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "user_id": str(user_id),
            "email": email,
            "project_id": project_id,
            "created_from_workflow": bool(created_from_workflow),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        logger.info("GT-2: wrote session ownership meta %s", path)
        return True
    except OSError as e:
        logger.warning(
            "GT-2: failed to write session ownership meta %s: %s", path, e
        )
        return False
