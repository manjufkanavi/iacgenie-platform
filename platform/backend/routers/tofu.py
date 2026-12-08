"""Real OpenTofu stage endpoints (VFY-0.4).

POST /api/tofu/{session_id}/{fmt|init|validate|plan|apply|destroy}
GET  /api/tofu/{session_id}/status

Contract: docs/TOFU_VERIFY_LOOP_PLAN.md §4.1 / §4.1.1.
Execution is delegated exclusively to services.tofu_runner.TofuRunner
(argv-only, no shell). Authorization: workspace meta file or project RBAC.
Every stage invocation writes an audit_logs entry (best effort).
"""

import asyncio
import json
import logging
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from middleware.auth_middleware import verify_access_token
from middleware.rate_limiting import RateLimiter
from db.db_provider import db_provider
from services.tofu_runner import TofuRunner, VALID_COMMANDS
from utils.workspace_security import check_edit_permissions, validate_path

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/tofu", tags=["Tofu Stages"])

# 10 stage executions / minute / user; status reads are cheaper: 60/min.
stage_limiter = RateLimiter(default_limit=10, default_window=60)
status_limiter = RateLimiter(default_limit=60, default_window=60)

META_FILENAME = ".iacgenie-tofu.json"
SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
MAX_PAYLOAD_BYTES = 5 * 1024 * 1024
MAX_FILES = 500
MAX_LISTED_FILES = 200
AUDIT_TIMEOUT_S = 2.0

#: Latest StageResult dicts keyed by "<session_id>:<stage>" and by session id.
_last_results: Dict[str, Dict[str, Any]] = {}


@lru_cache(maxsize=1)
def get_runner() -> TofuRunner:
    """Process-wide runner bound to WORKSPACE_ROOT / TOFU_BIN from the env."""
    return TofuRunner()


class FileIn(BaseModel):
    path: str = Field(..., min_length=1, max_length=512)
    content: str = ""


class TofuStageRequest(BaseModel):
    files: Optional[List[FileIn]] = None
    attempt: int = Field(default=1, ge=1, le=10)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _check_session_id(session_id: str) -> str:
    """Reject anything that is not an allow-listed identifier (cheap, early)."""
    if not isinstance(session_id, str) or not SESSION_ID_RE.fullmatch(session_id):
        raise HTTPException(status_code=400, detail="Invalid session_id")
    return session_id


def _enforce_rate_limit(request: Request, limiter: RateLimiter, endpoint: str) -> None:
    info = limiter.check_rate_limit(request, endpoint=endpoint)
    if not info.get("allowed", False):
        raise HTTPException(
            status_code=429,
            detail="Too many tofu requests",
            headers={"Retry-After": str(int(info.get("retry_after", 0) or 0))},
        )


async def _authorize_session(session_id: str, user: Dict[str, Any]) -> None:
    """Raise HTTPException(403) unless the user may operate this session.

    Access grants, in order:
      1. workspace meta file <root>/<sid>/.iacgenie-tofu.json with
         {"user_id": <uid>} matching the caller, or
         {"project_id": <pid>} for which check_edit_permissions passes;
      2. fallback: check_edit_permissions(session_id, user) — treats the
         session id as a project/workspace id.
    """
    meta_path = Path(get_runner().workspace_root) / session_id / META_FILENAME
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        if isinstance(meta, dict):
            if meta.get("user_id") and meta.get("user_id") == user.get("uid"):
                return
            pid = meta.get("project_id")
            if pid and await check_edit_permissions(str(pid), user):
                return
        raise HTTPException(status_code=403, detail="Not authorized for this tofu session")
    if await check_edit_permissions(session_id, user):
        return
    raise HTTPException(status_code=403, detail="Not authorized for this tofu session")


def _flush_files(session_id: str, files: Optional[List[FileIn]]) -> int:
    """Write uploaded files into the session workspace BEFORE the stage runs.

    Returns the number of files written. Every destination path is sanitized
    (traversal -> 400) and double-checked against the workspace root.
    """
    if not files:
        return 0
    if len(files) > MAX_FILES:
        raise HTTPException(status_code=413, detail=f"Too many files (max {MAX_FILES})")
    ws = Path(get_runner().workspace_root) / session_id
    ws.mkdir(parents=True, exist_ok=True)
    written = 0
    for f in files:
        rel = validate_path(f.path)
        dest = ws / rel
        # Defense in depth: the resolved path must stay inside the workspace.
        try:
            dest.resolve().relative_to(Path(ws).resolve())
        except ValueError:
            raise HTTPException(status_code=400, detail=f"Invalid path: {f.path!r}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(f.content or "", encoding="utf-8")
        written += 1
    return written


async def _audit(user, request, session_id, stage, result_dict, files_saved) -> None:
    """Best-effort audit_logs entry; never breaks the request."""
    try:
        db = db_provider.adapter
        if not db or not hasattr(db, "create_audit_log"):
            return
        details = {
            "stage": stage,
            "session_id": session_id,
            "attempt": result_dict.get("attempt"),
            "exit_code": result_dict.get("exit_code"),
            "ok": result_dict.get("ok"),
            "duration_ms": result_dict.get("duration_ms"),
            "files_saved": files_saved,
        }
        coro = db.create_audit_log(
            user.get("uid", ""),
            {
                "action": f"tofu.{stage}",
                "resource_type": "tofu_session",
                "resource_id": session_id,
                "details": details,
                "ip_address": request.client.host if request.client else None,
                "user_agent": request.headers.get("user-agent"),
            },
        )
        await asyncio.wait_for(coro, timeout=AUDIT_TIMEOUT_S)
    except Exception as e:  # audit must never fail the API call
        logger.warning("tofu audit log failed (non-fatal): %s", e)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post("/{session_id}/{stage}")
async def run_tofu_stage(
    session_id: str,
    stage: str,
    request: Request,
    user: dict = Depends(verify_access_token),
    payload: Optional[TofuStageRequest] = None,
) -> Dict[str, Any]:
    """Run one OpenTofu stage inside the session sandbox (flush-save aware)."""
    # Ordering matters: identifier validation precedes quota accounting so
    # hostile ids can never burn someone else's rate-limit budget.
    _check_session_id(session_id)
    if stage not in VALID_COMMANDS:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown stage '{stage}'; valid: {sorted(VALID_COMMANDS)}",
        )
    _enforce_rate_limit(request, stage_limiter, "tofu_stage")
    content_length = request.headers.get("Content-Length")
    if content_length and int(content_length) > MAX_PAYLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Payload too large")
    await _authorize_session(session_id, user)
    files_saved = _flush_files(session_id, payload.files if payload else None)
    attempt = payload.attempt if payload else 1
    try:
        result = await get_runner().run(session_id, stage, attempt=attempt)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    body = result.to_dict()
    body["session_id"] = session_id
    body["files_saved"] = files_saved
    _last_results[f"{session_id}:{stage}"] = body
    _last_results[session_id] = body  # latest wins for the status endpoint
    await _audit(user, request, session_id, stage, body, files_saved)
    return body


@router.get("/{session_id}/status")
async def tofu_status(
    session_id: str,
    request: Request,
    user: dict = Depends(verify_access_token),
) -> Dict[str, Any]:
    """Cheap read-only introspection of a session sandbox and last stage."""
    _check_session_id(session_id)
    _enforce_rate_limit(request, status_limiter, "tofu_status")
    await _authorize_session(session_id, user)
    runner = get_runner()
    ws = Path(runner.workspace_root) / session_id
    files: List[str] = []
    if ws.is_dir():
        for p in sorted(ws.rglob("*")):
            if p.is_file() and not p.name.startswith("."):
                files.append(str(p.relative_to(ws)))
            if len(files) >= MAX_LISTED_FILES:
                break
    return {
        "session_id": session_id,
        "workspace_exists": ws.is_dir(),
        "file_count": len(files),
        "files": files,
        "last_stage": _last_results.get(session_id),
        "runner": {
            "workspace_root": runner.workspace_root,
            "max_concurrency": runner.max_concurrency,
        },
    }
