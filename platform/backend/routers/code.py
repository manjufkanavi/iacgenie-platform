# SPDX-License-Identifier: MPL-2.0
"""Editor-facing code workspace endpoints (legacy Monaco surface).

VFY-0.4 notes:
    * Formatting/validation are executed through ``services.tofu_runner``
      (argv only, no shell, no container orchestration).
    * The shared security helpers live in ``utils.workspace_security`` and are
      re-imported here purely for backward compatibility.
    * ``/format`` and ``/validate`` keep their historical response shapes
      because ``platform/frontend/ui/MonacoWorkspacePanel.tsx`` still consumes
      them; the modern contract is ``/api/tofu/*`` (see routers/tofu.py and
      docs/TOFU_VERIFY_LOOP_PLAN.md §4.1.1).
"""

from fastapi import (
    APIRouter,
    HTTPException,
    Depends,
    Request,
)
import logging
import hashlib
import re
import shutil
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Tuple

from middleware.auth_middleware import verify_access_token
from middleware.rate_limiting import RateLimiter
from services.tofu_runner import StageResult, TofuRunner
from utils.workspace_security import (  # noqa: F401  (re-exported for backward compat)
    check_edit_permissions,
    validate_path,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/code", tags=["Code Workspace"])

rate_limiter = RateLimiter(default_limit=10, default_window=60)

# State locking using ETags (Optimistic Locking)
FILE_VERSIONS: Dict[str, str] = {}

#: Prefix used for throw-away single file workspaces served by /format,/validate.
ADHOC_PREFIX = "adhoc-"

#: Strict allow-list for workspace/project identifiers used in filesystem
#: paths (VFY-4.1: /save previously interpolated an unvalidated workspace_id
#: into /tmp/workspace/<id>/<path>).
WORKSPACE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

#: Upper bound on tracked ETag entries so the in-memory map cannot grow
#: without limit (VFY-4.1).
MAX_TRACKED_FILE_VERSIONS = 10000

#: Legacy Monaco marker severities (monaco-marker-data protocol).
SEVERITY_LEGACY = {"error": 8, "warning": 4, "notice": 4}


@lru_cache(maxsize=1)
def get_tofu_runner() -> TofuRunner:
    """Process wide runner (reads WORKSPACE_ROOT / TOFU_BIN from the environment)."""
    return TofuRunner()


def _adhoc_session_id(content: str) -> str:
    """Deterministic, allow-list-safe session id derived from the payload."""
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
    return f"{ADHOC_PREFIX}{digest}"


async def _run_single_file(content: str, command: str) -> Tuple[StageResult, Any]:
    """Write ``content`` to main.tf in an ad-hoc workspace and run ``command``.

    Returns ``(StageResult, formatted_or_none)`` where ``formatted_or_none`` is
    the post-run content of ``main.tf`` (captured *before* cleanup) when
    ``command == "fmt"``, otherwise ``None``. Cleanup is unconditional: the
    ephemeral workspace is removed in the ``finally`` block below, while the
    runner's own logs survive under ``<root>/_logs/<sid>``.
    """
    runner = get_tofu_runner()
    sid = _adhoc_session_id(content)
    ws = Path(runner.workspace_root) / sid
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "main.tf").write_text(content, encoding="utf-8")
    try:
        result = await runner.run(sid, command)
        formatted = None
        if command == "fmt":
            main_tf = ws / "main.tf"
            if main_tf.is_file():
                try:
                    formatted = main_tf.read_text(encoding="utf-8")
                except OSError as exc:  # pragma: no cover - defensive
                    logger.warning("could not read formatted file: %s", exc)
                    formatted = None
        return result, formatted
    finally:
        # Best effort hygiene: the ad-hoc sandbox never outlives one request.
        shutil.rmtree(ws, ignore_errors=True)


@router.post("/save")
async def save_code(
    request: Request,
    user: dict = Depends(verify_access_token),
) -> Dict[str, Any]:
    """Save code endpoint with rate limiting, RBAC, path traversal protection, payload limit, and ETag locking"""
    # 1. Rate Limiting
    limit_info = rate_limiter.check_rate_limit(request, endpoint="code_save")
    if limit_info["remaining"] < 0:
        raise HTTPException(status_code=429, detail="Too many save requests")

    # 2. Payload Limit (e.g. 5MB limit for exhaustion protection)
    content_length = request.headers.get("Content-Length")
    if content_length and int(content_length) > 5 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Payload too large")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    workspace_id = body.get("workspace_id")
    filepath = body.get("filepath", "")
    content = body.get("content", "")
    etag = body.get("etag")

    if not workspace_id or not filepath:
        raise HTTPException(status_code=400, detail="Missing workspace_id or filepath")

    # VFY-4.1: workspace_id is interpolated into a filesystem path — validate
    # it against the same allow-list as session ids BEFORE any use.
    if not isinstance(workspace_id, str) or not WORKSPACE_ID_RE.fullmatch(workspace_id):
        raise HTTPException(status_code=400, detail="Invalid workspace_id")

    # 3. RBAC Enforcement
    has_perm = await check_edit_permissions(workspace_id, user)
    if not has_perm:
        raise HTTPException(
            status_code=403, detail="Insufficient edit permissions for workspace"
        )

    # 4. Path Traversal Protection
    safe_path = validate_path(filepath)

    # 5. File Locking (Optimistic Conflict Resolution)
    file_key = f"{workspace_id}:{safe_path}"
    current_etag = FILE_VERSIONS.get(file_key)

    if current_etag and etag and current_etag != etag:
        raise HTTPException(
            status_code=409, detail="Conflict: File has been modified by another user"
        )

    new_etag = hashlib.md5(f"{time.time()}-{content}".encode()).hexdigest()
    FILE_VERSIONS[file_key] = new_etag
    # Bound the ETag cache (VFY-4.1): evict oldest-inserted beyond the cap.
    while len(FILE_VERSIONS) > MAX_TRACKED_FILE_VERSIONS:
        FILE_VERSIONS.popitem(last=False)

    # Save simulation (VFY-4.1: resolved-path containment double-check, the
    # same defence-in-depth pattern routers/tofu.py uses).
    root = Path("/tmp/workspace").resolve()
    full_path = root / workspace_id / safe_path
    try:
        full_path.resolve().relative_to(root)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid path: traversal detected")
    full_path.parent.mkdir(parents=True, exist_ok=True)
    with open(full_path, "w", encoding="utf-8") as f:
        f.write(content)

    return {"status": "success", "etag": new_etag, "message": "File saved successfully"}


@router.post("/format")
async def format_code(
    request: Request,
    user: dict = Depends(verify_access_token),
) -> Dict[str, Any]:
    """Format HCL through ``tofu fmt`` (legacy response shape preserved)."""
    content_length = request.headers.get("Content-Length")
    if content_length and int(content_length) > 2 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Payload too large")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    code = body.get("content", "")
    if not str(code).strip():
        return {"status": "error", "message": "Empty content"}

    # Command sandboxing: the argv-only TofuRunner spawns tofu directly inside a
    # dedicated per-payload workspace (no shell, no container orchestration).
    try:
        result, formatted = await _run_single_file(code, "fmt")
    except Exception as e:
        logger.error(f"Format error: {e}")
        return {"status": "error", "message": f"Formatting failed: {e}"}

    if result.ok and result.exit_code == 0 and formatted is not None:
        return {"status": "success", "formatted_content": formatted}

    message = (result.stderr_tail or "").strip()
    if not message:
        message = "; ".join(
            str(d.get("message", "")) for d in result.diagnostics if d.get("message")
        )
    if not message:
        message = f"tofu fmt exited {result.exit_code}"
    return {"status": "error", "message": message or "Formatting tool failed"}


@router.post("/validate")
async def validate_code(
    request: Request,
    user: dict = Depends(verify_access_token),
) -> Dict[str, Any]:
    """Semantic validation through ``tofu validate -json`` (legacy shape preserved).

    VFY-0.4 fix: ``status`` is only ``success`` when the runner really succeeded.
    Previously any internal exception collapsed into a silent success, hiding
    broken configurations from the operator.

    Note: tflint is intentionally absent — it previously ran as a separate
    container and its binary is not shipped in the backend image. VFY-1.x may
    reintroduce it behind the runner sidecar.
    """
    content_length = request.headers.get("Content-Length")
    if content_length and int(content_length) > 2 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Payload too large")

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    code = body.get("content", "")
    if not str(code).strip():
        return {"status": "error", "message": "Empty content", "diagnostics": []}

    try:
        result, _ = await _run_single_file(code, "validate")
    except Exception as e:
        logger.error(f"Validation error: {e}")
        return {
            "status": "error",
            "message": f"Validation failed: {e}",
            "diagnostics": [],
        }

    diagnostics = []
    for d in result.diagnostics:
        sev = SEVERITY_LEGACY.get(str(d.get("severity")), 8)
        line = d.get("line") or 1
        col = d.get("column") or 1
        diagnostics.append(
            {
                "severity": sev,
                "message": d.get("message", ""),
                "startLineNumber": line,
                "startColumn": col,
                "endLineNumber": line,
                "endColumn": col,
                "source": "tofu",
            }
        )

    status = "success" if (result.ok and result.exit_code == 0) else "error"

    # Never hand the UI an empty-handed failure: synthesize one marker from
    # stderr when the tool complained but produced no structured diagnostics.
    if status == "error" and not diagnostics:
        diagnostics.append(
            {
                "severity": 8,
                "message": ((result.stderr_tail or "").strip() or "Validation failed")[:500],
                "startLineNumber": 1,
                "startColumn": 1,
                "endLineNumber": 1,
                "endColumn": 1,
                "source": "tofu",
            }
        )

    return {"status": status, "diagnostics": diagnostics}
