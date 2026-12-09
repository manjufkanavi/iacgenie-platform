"""Real OpenTofu stage endpoints (VFY-0.4, repaired-loop extensions VFY-1.4).

POST /api/tofu/{session_id}/{fmt|init|validate|plan|apply|destroy}
POST /api/tofu/{session_id}/revert
GET  /api/tofu/{session_id}/status
GET  /api/tofu/{session_id}/file/{file_path}
GET  /api/tofu/{session_id}/snapshots/{snapshot_name}/files
GET  /api/tofu/{session_id}/plan
GET  /api/tofu/{session_id}/sim-report
GET  /api/tofu/{session_id}/sim-templates
POST /api/tofu/{session_id}/sim-template
POST /api/tofu/{session_id}/sim-verify
GET  /api/tofu/{session_id}/sim-status
POST /api/tofu/{session_id}/sim-destroy
POST /api/tofu/{session_id}/sim-policy
POST /api/tofu/{session_id}/plan/approve
POST /api/tofu/{session_id}/plan/revoke

Human gate (VFY-2.2): ``apply`` — here and in the orchestrator's ``applying`` node — is
REFUSED with HTTP 409 unless a ``plan_approvals`` row (migration 012) binds this session
to the semantic sha256 of the plan that is currently on disk. A successful ``plan`` run
additionally carries a ``plan`` descriptor (resource summary, sha256, MinIO keys).

Simulated lifecycle (VFY-3.3): ``GET /{session_id}/sim-templates`` lists the curated
Floci-ready pack, ``POST /{session_id}/sim-template`` materializes one variant into the
sandbox (names pinned to ``iacgenie-<session>`` for attribution/GC), ``POST
/{session_id}/sim-verify`` re-probes the created resources against Floci, ``GET
/{session_id}/sim-status`` reports the retention descriptor and ``POST
/{session_id}/sim-destroy`` tears the stack down and proves the namespace empty. A
successful simulated ``apply`` additionally carries ``sim.lifecycle`` (verification
checklist + destruction deadline); an automatic sweeper destroys expired stacks.

Simulated apply (VFY-3.2): ``apply`` is REFUSED with HTTP 409 unless
``services.sim_profiles.apply_guard`` approves it (``IACGENIE_SIM_ENABLED=true`` plus
``sim_target='floci'`` plus a profile that permits apply). Under the ``transform``
profile the deterministic provider-overrides transformer runs first and its output must
pass ``tofu validate`` before the apply is allowed to execute; the response then carries
a ``sim`` descriptor and ``GET /{session_id}/sim-report`` exposes the skip report.
Nothing is ever faked: resources Floci cannot emulate are commented out and reported.

Contract: docs/TOFU_VERIFY_LOOP_PLAN.md §4.1 / §4.1.1 / §5.
Execution is delegated exclusively to services.tofu_runner.TofuRunner
(argv-only, no shell). Authorization: workspace meta file or project RBAC.
Every stage invocation writes an audit_logs entry (best effort).

Repair-loop support (§5: "each attempt = new tofu_runs row + workspace snapshot
dir; revert = restore snapshot"):

  * every stage run copies the PRE-flush ``*.tf`` / ``*.tfvars`` tree of the
    session into an immutable snapshot dir below
    ``<workspace_root>/_snapshots/<session_id>/<snapname>/`` so the UI can show
    the before/after of an AI repair and roll it back;
  * stage outcomes are mirrored into the ``tofu_runs`` table (best effort);
  * ``POST /{session_id}/revert`` restores a snapshot over the live sandbox.

Snapshots, run persistence and run history are STRICTLY best effort: none of
them may ever turn a healthy stage execution into an HTTP error, and file
CONTENTS are never logged (paths and counts only).
"""

import asyncio
import json
import logging
import re
import shutil
import time
import uuid
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field

from middleware.auth_middleware import verify_access_token
from middleware.rate_limiting import RateLimiter
from db.db_provider import db_provider
from human_loop.approval_service import ApprovalService
from services import plan_pipeline
from services import sim_lifecycle
from services import sim_profiles
from services import sim_templates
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

# --- workspace snapshots (VFY-1.4) -----------------------------------------
#: Snapshot roots live UNDER the runner workspace root, i.e. siblings of the
#: session sandboxes: ``<workspace_root>/_snapshots/<session_id>/<snapname>/``.
SNAPSHOT_DIRNAME = "_snapshots"
#: Number of snapshot dirs kept per session; older ones are garbage collected.
SNAPSHOT_KEEP = 10
#: Glob set deciding which sandbox files end up inside a snapshot.
SNAPSHOT_CAPTURE_GLOBS = ("*.tf", "*.tfvars")
#: Ceilings so a pathological sandbox can never exhaust disk / memory.
SNAPSHOT_MAX_FILES = 200
SNAPSHOT_MAX_FILE_BYTES = 1024 * 1024
#: Metadata document written into every snapshot dir.
SNAPSHOT_MANIFEST_FILENAME = "manifest.json"
#: Allow-list for user supplied snapshot directory names (no separators).
SNAPSHOT_NAME_RE = re.compile(r"[A-Za-z0-9._-]{1,128}")
#: Bounds for the read-side APIs (history panel + diff UI).
SNAPSHOT_LIST_LIMIT = 10
SNAPSHOT_DIFF_MAX_FILES = 100
RUN_HISTORY_LIMIT = 20
MAX_FILE_READ_BYTES = 1024 * 1024

#: Upper bound on the in-memory last-results cache (VFY-4.1): two keys per
#: stage run ("<sid>:<stage>" plus "<sid>"); oldest entries are evicted FIFO
#: so a long-lived process cannot accumulate unbounded dictionaries.
MAX_CACHED_RESULTS = 2000

#: Latest StageResult dicts keyed by "<session_id>:<stage>" and by session id.
_last_results: Dict[str, Dict[str, Any]] = {}


@lru_cache(maxsize=1)
def get_runner() -> TofuRunner:
    """Process-wide runner bound to WORKSPACE_ROOT / TOFU_BIN from the env."""
    return TofuRunner()


#: VFY-2.2 plan approval gate (module-level singleton; tests rebind the NAME).
plan_approval_service = ApprovalService()


def _get_broadcaster() -> Any:
    """Latest global broadcast service, or None when it is not wired up.

    Imported lazily and defensively: ``main`` pulls the whole application in, and a
    missing/disconnected broadcaster must never affect a tofu answer.
    """
    try:
        from main import global_broadcast

        return global_broadcast
    except Exception:  # noqa: BLE001 - offline/import-light contexts
        return None


class FileIn(BaseModel):
    path: str = Field(..., min_length=1, max_length=512)
    content: str = ""


class TofuStageRequest(BaseModel):
    files: Optional[List[FileIn]] = None
    attempt: int = Field(default=1, ge=1, le=10)


class TofuRevertRequest(BaseModel):
    snapshot: str = Field(..., min_length=1, max_length=128)


class TofuPlanApproveRequest(BaseModel):
    comment: Optional[str] = Field(None, max_length=2000)


class SimTemplateRequest(BaseModel):
    variant: str = Field(..., min_length=1, max_length=64)


class SimPolicyRequest(BaseModel):
    sim_target: str = Field(..., description="'floci' to enable simulated apply, 'none' to disable")
    sim_profile_id: Optional[str] = Field(default=None, description="floci-native | transform | plan-only")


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


def _record_sim_apply_metric(outcome: str) -> None:
    """VFY-4.2: best-effort ``sim_apply_total`` counter (never breaks the request).

    NOTE: only router-driven (interactive/UI) applies flow through here;
    orchestrator-autonomous applies are a known recording gap
    (docs/QA-VFY-ACCEPTANCE-REPORT.md) and remain visible via
    ``tofu_stage_duration_seconds{stage="apply"}``.
    """
    try:
        from utils.metrics import record_sim_apply

        record_sim_apply(outcome)
    except Exception:  # pragma: no cover - metrics must never bite
        pass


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


# ---------------------------------------------------------------------------
# Workspace snapshots (pre-stage state capture, retention, discovery)
# ---------------------------------------------------------------------------


def _gc_snapshots(session_snapshot_root: Path) -> None:
    """Delete all but the newest :data:`SNAPSHOT_KEEP` snapshot dirs.

    Names start with a UTC ``YYYYmmdd-HHMMSS`` prefix, so lexical order IS
    chronological order. Purely cosmetic housekeeping: failures are logged.
    """
    try:
        names = sorted(p.name for p in session_snapshot_root.iterdir() if p.is_dir())
    except OSError as e:
        logger.warning("tofu snapshot gc skipped (%s): %s", session_snapshot_root, e)
        return
    stale_count = max(len(names) - max(SNAPSHOT_KEEP, 0), 0)
    for stale in names[:stale_count]:
        try:
            shutil.rmtree(session_snapshot_root / stale)
        except OSError as e:
            logger.warning("tofu snapshot gc failed for %s (non-fatal): %s", stale, e)


def _capture_snapshot(workspace_root: str, session_id: str, stage: str, attempt: int) -> Optional[str]:
    """Copy the session's current .tf/.tfvars files into a timestamped snapshot dir.

    Returns the snapshot NAME (dir basename) or None when there is nothing to
    snapshot / the workspace does not exist. Never raises: any OSError is logged
    as a warning and returns None (snapshots are best-effort and must never
    break a stage run). Writes manifest.json = {"session_id", "stage", "attempt",
    "created_at" (ISO-8601 UTC), "files": [rel paths captured],
    "skipped_large": [rel paths over the byte cap], "truncated": bool}.
    Dir name: f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{stage}-a{attempt}-{uuid.uuid4().hex[:6]}".
    Skip dotfiles/dirs (anything whose path has a component starting with '.'),
    enforce SNAPSHOT_MAX_FILES (mark truncated) and per-file byte cap
    (listed in skipped_large, not copied). Afterwards garbage-collect: keep only
    the newest SNAPSHOT_KEEP snapshot dirs for the session (sort by name — the
    timestamp prefix sorts chronologically — delete the rest, best effort).
    """
    try:
        ws = Path(workspace_root) / session_id
        if not ws.is_dir():
            return None

        candidates: List[Tuple[str, Path]] = []
        skipped_large: List[str] = []
        for path in sorted(ws.rglob("*")):
            if not path.is_file():
                continue
            rel_obj = path.relative_to(ws)
            if any(part.startswith(".") for part in rel_obj.parts):
                continue
            if not any(rel_obj.match(pattern) for pattern in SNAPSHOT_CAPTURE_GLOBS):
                continue
            rel = rel_obj.as_posix()
            try:
                size = path.stat().st_size
            except OSError:
                continue
            if size > SNAPSHOT_MAX_FILE_BYTES:
                skipped_large.append(rel)
                continue
            candidates.append((rel, path))
        if not candidates:
            return None

        truncated = len(candidates) > SNAPSHOT_MAX_FILES
        if truncated:
            candidates = candidates[:SNAPSHOT_MAX_FILES]

        name = (
            f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}"
            f"-{stage}-a{attempt}-{uuid.uuid4().hex[:6]}"
        )
        snap_dir = Path(workspace_root) / SNAPSHOT_DIRNAME / session_id / name
        snap_dir.mkdir(parents=True, exist_ok=True)

        captured: List[str] = []
        for rel, src in candidates:
            dest = snap_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
            captured.append(rel)

        manifest = {
            "session_id": session_id,
            "stage": stage,
            "attempt": attempt,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "files": captured,
            "skipped_large": skipped_large,
            "truncated": truncated,
        }
        (snap_dir / SNAPSHOT_MANIFEST_FILENAME).write_text(
            json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8"
        )
        _gc_snapshots(Path(workspace_root) / SNAPSHOT_DIRNAME / session_id)
        return name
    except Exception as e:  # snapshots are best effort, never fatal
        logger.warning("tofu snapshot capture failed (non-fatal): %s", e)
        return None


def _read_manifest(snapshot_dir: Path) -> Optional[Dict[str, Any]]:
    """Parse ``manifest.json`` inside a snapshot dir; None when unusable."""
    try:
        manifest = json.loads(
            (snapshot_dir / SNAPSHOT_MANIFEST_FILENAME).read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None
    return manifest if isinstance(manifest, dict) else None


def _require_manifest(snapshot_dir: Path) -> Dict[str, Any]:
    """Like :func:`_read_manifest` but turns a missing manifest into a 404."""
    manifest = _read_manifest(snapshot_dir)
    if manifest is None:
        raise HTTPException(status_code=404, detail="Snapshot manifest not found")
    return manifest


def _checked_snapshot_name(snapshot_name: str) -> str:
    """Allow-list a user supplied snapshot dir name ('.', '..' excluded)."""
    if (
        not isinstance(snapshot_name, str)
        or not SNAPSHOT_NAME_RE.fullmatch(snapshot_name)
        or set(snapshot_name) == {"."}
    ):
        raise HTTPException(status_code=400, detail="Invalid snapshot name")
    return snapshot_name


def _resolve_snapshot_dir(session_id: str, snapshot_name: str) -> Path:
    """Resolve ``<ws>/_snapshots/<sid>/<name>`` (400 on bad names, 404 if absent)."""
    checked = _checked_snapshot_name(snapshot_name)
    root = Path(get_runner().workspace_root) / SNAPSHOT_DIRNAME
    snap_dir = root / session_id / checked
    # Defense in depth: the resolved path must stay inside the snapshot root.
    try:
        snap_dir.resolve().relative_to(root.resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid snapshot name")
    if not snap_dir.is_dir():
        raise HTTPException(status_code=404, detail="Snapshot not found")
    return snap_dir


def _manifest_paths(manifest: Dict[str, Any]) -> List[str]:
    """String-only projection of a manifest's ``files`` list (never trust it)."""
    listed = manifest.get("files")
    if not isinstance(listed, list):
        return []
    return [item for item in listed if isinstance(item, str)]


def _scan_snapshots(workspace_root: str, session_id: str) -> List[Dict[str, Any]]:
    """Newest-first snapshot index for the status endpoint (filesystem only)."""
    snapshots: List[Dict[str, Any]] = []
    root = Path(workspace_root) / SNAPSHOT_DIRNAME / session_id
    try:
        if not root.is_dir():
            return snapshots
        for child in sorted(root.iterdir(), key=lambda p: p.name, reverse=True):
            if not child.is_dir():
                continue
            manifest = _read_manifest(child)
            if manifest is None:  # missing / corrupt manifest: skip the dir
                continue
            files = manifest.get("files")
            snapshots.append(
                {
                    "name": child.name,
                    "stage": manifest.get("stage"),
                    "attempt": manifest.get("attempt"),
                    "created_at": str(manifest.get("created_at") or ""),
                    "file_count": len(files) if isinstance(files, list) else 0,
                }
            )
            if len(snapshots) >= SNAPSHOT_LIST_LIMIT:
                break
    except Exception as e:  # never let the dashboard read kill the status call
        logger.warning("tofu snapshot scan failed (non-fatal): %s", e)
    return snapshots


# ---------------------------------------------------------------------------
# Run persistence (tofu_runs) — best effort, off the event loop
# ---------------------------------------------------------------------------


def _persist_run_start(session_id: str, stage: str, attempt: int) -> Optional[str]:
    """Open a ``tofu_runs`` row for this attempt; return its id (or None).

    Blocking on purpose: callers dispatch it through :func:`asyncio.to_thread`.
    Any failure is swallowed — persistence must never affect the HTTP answer.
    """
    try:
        from repositories.tofu_repository import get_tofu_repository

        row = get_tofu_repository().create_run(
            session_id=session_id,
            stage=stage,
            attempt=attempt,
            status="running",
        )
        run_id = (row or {}).get("id")
        return str(run_id) if run_id else None
    except Exception as e:
        logger.warning("tofu run start persist failed (non-fatal): %s", e)
        return None


def _persist_run_finish(run_id: Optional[str], result_dict: Dict[str, Any]) -> None:
    """Close out the ``tofu_runs`` row opened by :func:`_persist_run_start`."""
    if not run_id:
        return
    try:
        from repositories.tofu_repository import get_tofu_repository

        get_tofu_repository().finish_run(
            run_id,
            status="success" if result_dict.get("ok") else "failed",
            exit_code=result_dict.get("exit_code"),
            duration_ms=result_dict.get("duration_ms"),
            diagnostics=result_dict.get("diagnostics"),
            stdout_ref=result_dict.get("log_ref"),
        )
    except Exception as e:
        logger.warning("tofu run finish persist failed (non-fatal): %s", e)


async def _plan_pipeline_hook(
    session_id: str,
    body: Dict[str, Any],
    run_id: Optional[str],
    attempt: int,
) -> None:
    """Attach the VFY-2.2 plan descriptor to a successful ``plan`` response.

    Best effort by contract: a missing/unusable ``show`` JSON, a storage outage or a
    database blip simply leaves ``body`` untouched (the stage already succeeded).
    """
    try:
        try:
            show = await get_runner().show_plan_json(session_id)
        except AttributeError:
            # Doubles (and older runners) may not expose the inspector at all.
            show = None
        except Exception as e:
            logger.warning("plan show lookup failed (non-fatal): %s", e)
            show = None

        if not isinstance(show, dict):
            logger.info("plan pipeline skipped: no show JSON")
            return

        tfplan = Path(get_runner().workspace_root) / session_id / "tfplan"
        desc = await plan_pipeline.persist_plan(
            session_id,
            show,
            tfplan,
            run_id,
            iteration=attempt,
            broadcaster=_get_broadcaster(),
        )
        if desc:
            body["plan"] = {
                "resource_summary": desc.get("resource_summary"),
                "plan_sha256": desc.get("plan_sha256"),
                "planned_add": desc.get("planned_add"),
                "planned_change": desc.get("planned_change"),
                "planned_destroy": desc.get("planned_destroy"),
                "plan_minio_key": desc.get("plan_minio_key"),
                "tfplan_minio_key": desc.get("tfplan_minio_key"),
            }
    except Exception as e:  # never turn a healthy plan run into an error
        logger.warning("plan pipeline hook failed (non-fatal): %s", e)


def _diagnostics_count(raw: Any) -> int:
    """Count stored diagnostics; anything unparsable simply counts as zero."""
    if raw is None:
        return 0
    try:
        parsed = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw
    except (TypeError, ValueError):
        return 0
    return len(parsed) if isinstance(parsed, (list, tuple)) else 0


async def _recent_runs(session_id: str) -> List[Dict[str, Any]]:
    """Newest-first run history for the status panel (empty on any failure)."""

    def _fetch() -> List[Dict[str, Any]]:
        # Lazy import: keeps the module import-light and lets tests swap the
        # repository accessor on the module object.
        from repositories.tofu_repository import get_tofu_repository

        return get_tofu_repository().list_runs(session_id, limit=RUN_HISTORY_LIMIT)

    try:
        rows = await asyncio.to_thread(_fetch)
        history: List[Dict[str, Any]] = []
        for row in list(rows or [])[-RUN_HISTORY_LIMIT:][::-1]:
            history.append(
                {
                    "id": str(row.get("id")),
                    "stage": row.get("stage"),
                    "attempt": row.get("attempt"),
                    "status": row.get("status"),
                    "exit_code": row.get("exit_code"),
                    "duration_ms": row.get("duration_ms"),
                    "created_at": str(row.get("created_at")),
                    "diagnostics_count": _diagnostics_count(row.get("diagnostics_json")),
                }
            )
        return history
    except Exception as e:
        logger.warning("tofu run history lookup failed (non-fatal): %s", e)
        return []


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
#
# REGISTRATION ORDER MATTERS: FastAPI matches routes in declaration order, so
# the literal-path routes below MUST sit above ``POST /{session_id}/{stage}``
# — otherwise "/revert" would be captured as a *stage* name and answered with
# the "unknown stage" 400.


@router.get("/{session_id}/file/{file_path:path}")
async def read_sandbox_file(
    session_id: str,
    file_path: str,
    request: Request,
    user: dict = Depends(verify_access_token),
) -> PlainTextResponse:
    """Read one file out of the session sandbox (plain text, 1 MiB ceiling)."""
    _check_session_id(session_id)
    _enforce_rate_limit(request, status_limiter, "tofu_file_read")
    await _authorize_session(session_id, user)
    rel = validate_path(file_path)
    ws = Path(get_runner().workspace_root) / session_id
    target = ws / rel
    # Defense in depth: the resolved path must stay inside the session sandbox.
    try:
        target.resolve().relative_to(Path(ws).resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid path: {file_path!r}")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    try:
        if target.stat().st_size > MAX_FILE_READ_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"File too large (max {MAX_FILE_READ_BYTES} bytes)",
            )
        content = target.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        content = target.read_bytes().decode("utf-8", errors="replace")
    except OSError:
        raise HTTPException(status_code=404, detail="File not found")
    return PlainTextResponse(content, media_type="text/plain; charset=utf-8")


@router.get("/{session_id}/snapshots/{snapshot_name}/files")
async def read_snapshot_files(
    session_id: str,
    snapshot_name: str,
    request: Request,
    user: dict = Depends(verify_access_token),
) -> Dict[str, Any]:
    """Snapshot contents (path + content pairs) powering the before/after diff."""
    _check_session_id(session_id)
    _enforce_rate_limit(request, status_limiter, "tofu_snapshot_read")
    await _authorize_session(session_id, user)
    snap_dir = _resolve_snapshot_dir(session_id, snapshot_name)
    manifest = _require_manifest(snap_dir)

    listed = _manifest_paths(manifest)
    truncated = len(listed) > SNAPSHOT_DIFF_MAX_FILES
    files: List[Dict[str, Any]] = []
    for rel in listed[:SNAPSHOT_DIFF_MAX_FILES]:
        try:
            safe_rel = validate_path(rel)
        except HTTPException:
            continue  # manifest authored by us, but never trust it blindly
        src = snap_dir / safe_rel
        try:
            src.resolve().relative_to(snap_dir.resolve())
            if not src.is_file():
                continue
            if src.stat().st_size > SNAPSHOT_MAX_FILE_BYTES:
                truncated = True
                continue
            content = src.read_text(encoding="utf-8")
        except (HTTPException, OSError, UnicodeDecodeError, ValueError):
            continue
        files.append({"path": safe_rel, "content": content})

    return {
        "snapshot": snapshot_name,
        "stage": manifest.get("stage"),
        "attempt": manifest.get("attempt"),
        "created_at": manifest.get("created_at"),
        "files": files,
        "truncated": truncated,
    }


@router.post("/{session_id}/revert")
async def revert_snapshot(
    session_id: str,
    request: Request,
    user: dict = Depends(verify_access_token),
    payload: Optional[TofuRevertRequest] = None,
) -> Dict[str, Any]:
    """Restore a workspace snapshot over the live sandbox (mutating => stage quota)."""
    _check_session_id(session_id)
    _enforce_rate_limit(request, stage_limiter, "tofu_revert")
    await _authorize_session(session_id, user)
    if payload is None:
        raise HTTPException(status_code=422, detail="Missing revert payload")
    snap_dir = _resolve_snapshot_dir(session_id, payload.snapshot)
    manifest = _require_manifest(snap_dir)

    ws = Path(get_runner().workspace_root) / session_id
    ws.mkdir(parents=True, exist_ok=True)
    restored: List[str] = []
    skipped: List[str] = []
    listed = _manifest_paths(manifest)
    for rel in listed:
        try:
            safe_rel = validate_path(rel)
            src = snap_dir / safe_rel
            dest = ws / safe_rel
            src.resolve().relative_to(snap_dir.resolve())
            dest.resolve().relative_to(ws.resolve())
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
        except (HTTPException, OSError, UnicodeDecodeError, ValueError):
            skipped.append(rel)
            continue
        restored.append(safe_rel)

    await _audit(
        user,
        request,
        session_id,
        "revert",
        {
            "attempt": None,
            "exit_code": 0,
            "ok": True,
            "duration_ms": None,
            "stage": "revert",
        },
        len(restored),
    )
    return {
        "session_id": session_id,
        "snapshot": payload.snapshot,
        "restored": len(restored),
        "files": restored,
        "skipped": skipped,
    }


async def _latest_plan_entry(session_id: str) -> Optional[Dict[str, Any]]:
    """Cached plan descriptor for a session, synthesised from the DB when the cache is cold.

    Falls back to the newest successful ``plan`` run plus its ``plan`` artifact row so
    approve/read still work after a container restart. Returns ``None`` when nothing is
    recorded (or the lookup fails); never raises.
    """
    cached = plan_pipeline.get_cached_plan(session_id)
    if isinstance(cached, dict):
        return cached

    def _fetch() -> Optional[Dict[str, Any]]:
        # Lazy import: keeps this module import-light and lets tests swap the accessor.
        from repositories.tofu_repository import get_tofu_repository

        repo = get_tofu_repository()
        run = repo.latest_run(session_id, "plan", status="success")
        if not isinstance(run, dict):
            return None
        run_id = run.get("id")
        sha = ""
        plan_key: Optional[str] = None
        if run_id:
            for artifact in list(repo.list_artifacts(str(run_id)) or []):
                if isinstance(artifact, dict) and artifact.get("kind") == "plan":
                    sha = str(artifact.get("sha256") or "")
                    plan_key = artifact.get("minio_key")
                    break
        return {
            "parsed": None,
            "sha256": sha,
            "run_id": str(run_id) if run_id else None,
            "plan_minio_key": plan_key,
            "tfplan_minio_key": None,
            "created_at": str(run.get("created_at") or ""),
        }

    try:
        return await asyncio.to_thread(_fetch)
    except Exception as e:
        logger.warning("plan lookup failed (non-fatal): %s", e)
        return None


@router.get("/{session_id}/plan")
async def get_plan(
    session_id: str,
    request: Request,
    user: dict = Depends(verify_access_token),
) -> Dict[str, Any]:
    """Parsed plan awaiting review: resource summary, semantic sha256, approval state."""
    _check_session_id(session_id)
    _enforce_rate_limit(request, status_limiter, "tofu_plan_read")
    await _authorize_session(session_id, user)
    entry = await _latest_plan_entry(session_id)
    if entry is None:
        raise HTTPException(
            status_code=404,
            detail=(
                "No plan recorded for this session; run "
                f"POST /api/tofu/{session_id}/plan first"
            ),
        )
    approval: Optional[Dict[str, Any]] = None
    try:
        approval = await plan_approval_service.get_plan_approval(session_id)
    except Exception as e:
        logger.warning("plan approval lookup failed (non-fatal): %s", e)
        approval = None
    parsed = entry.get("parsed") if isinstance(entry.get("parsed"), dict) else None
    approved = bool(
        approval
        and entry.get("sha256")
        and approval.get("plan_sha256") == entry["sha256"]
    )
    return {
        "session_id": session_id,
        "plan": parsed,
        "resource_summary": (parsed or {}).get("resource_summary"),
        "plan_sha256": entry.get("sha256"),
        "approved": approved,
        "approval": approval,
        "artifacts": {
            "plan_minio_key": entry.get("plan_minio_key"),
            "tfplan_minio_key": entry.get("tfplan_minio_key"),
        },
    }


@router.post("/{session_id}/plan/approve")
async def approve_plan(
    session_id: str,
    request: Request,
    user: dict = Depends(verify_access_token),
    payload: Optional[TofuPlanApproveRequest] = None,
) -> Dict[str, Any]:
    """Record human approval binding this session to the current plan sha256 (mutating)."""
    _check_session_id(session_id)
    _enforce_rate_limit(request, stage_limiter, "tofu_plan_approve")
    await _authorize_session(session_id, user)
    entry = await _latest_plan_entry(session_id)
    if entry is None or not entry.get("sha256"):
        raise HTTPException(
            status_code=409,
            detail=(
                "No plan to approve; run the plan stage "
                f"(POST /api/tofu/{session_id}/plan) first"
            ),
        )
    approval = await plan_approval_service.record_plan_approval(
        session_id,
        entry["sha256"],
        approved_by=str(user.get("uid") or ""),
        comment=(payload.comment if payload else None),
        plan_run_id=entry.get("run_id"),
    )
    await _audit(
        user,
        request,
        session_id,
        "plan_approve",
        {
            "attempt": None,
            "exit_code": 0,
            "ok": True,
            "duration_ms": None,
            "stage": "plan_approve",
            "plan_sha256": entry["sha256"],
        },
        0,
    )
    return {
        "session_id": session_id,
        "approved": True,
        "plan_sha256": entry["sha256"],
        "approval": approval,
    }


@router.post("/{session_id}/plan/revoke")
async def revoke_plan(
    session_id: str,
    request: Request,
    user: dict = Depends(verify_access_token),
) -> Dict[str, Any]:
    """Withdraw a previously granted plan approval (apply goes back to 409)."""
    _check_session_id(session_id)
    _enforce_rate_limit(request, stage_limiter, "tofu_plan_revoke")
    await _authorize_session(session_id, user)
    revoked = await plan_approval_service.revoke_plan_approval(session_id)
    await _audit(
        user,
        request,
        session_id,
        "plan_revoke",
        {
            "attempt": None,
            "exit_code": 0,
            "ok": True,
            "duration_ms": None,
            "stage": "plan_revoke",
            "revoked": bool(revoked),
        },
        0,
    )
    return {"session_id": session_id, "approved": False, "revoked": bool(revoked)}


@router.get("/{session_id}/sim-report")
async def get_sim_report(
    session_id: str,
    request: Request,
    user: dict = Depends(verify_access_token),
) -> Dict[str, Any]:
    """VFY-3.2: surface the transform skip report + resolved sim policy.

    Read-only and cheap: it never mutates the sandbox. ``report`` is ``None`` until the
    transformer has actually run for this session (i.e. after a ``transform``-profile
    apply), which is itself honest information for the UI. Declared here — after the
    ``/plan`` GET group and before the ``POST /{session_id}/{stage}`` catch-all — so no
    GET route can shadow it.
    """
    _check_session_id(session_id)
    _enforce_rate_limit(request, status_limiter, "tofu_status")
    await _authorize_session(session_id, user)
    ws_dir = str(Path(get_runner().workspace_root) / session_id)
    report = await asyncio.to_thread(sim_profiles.load_sim_report, ws_dir)
    policy = await sim_profiles.resolve_policy(session_id)
    return {
        "session_id": session_id,
        "sim_target": policy.sim_target,
        "sim_enabled": policy.sim_enabled,
        "sim_profile_id": policy.sim_profile_id,
        "report": report,
    }


@router.get("/{session_id}/sim-templates")
async def list_sim_templates(
    session_id: str,
    request: Request,
    user: dict = Depends(verify_access_token),
) -> Dict[str, Any]:
    """VFY-3.3: inventory of the curated Floci-ready template pack.

    Read-only catalogue lookup; declared above the ``POST /{session_id}/{stage}``
    catch-all so no stage name can shadow it.
    """
    _check_session_id(session_id)
    _enforce_rate_limit(request, status_limiter, "tofu_sim_templates")
    await _authorize_session(session_id, user)
    try:
        variants = await asyncio.to_thread(sim_templates.list_variants)
    except ValueError as e:  # corrupt/missing pack manifest is a server-side fault
        logger.warning("sim template pack unusable: %s", e)
        raise HTTPException(status_code=500, detail=str(e))
    return {"session_id": session_id, "variants": variants}


@router.post("/{session_id}/sim-template")
async def create_sim_template(
    session_id: str,
    request: Request,
    payload: SimTemplateRequest,
    user: dict = Depends(verify_access_token),
) -> Dict[str, Any]:
    """VFY-3.3: render one pack variant into the session sandbox.

    Overwrites ``main.tf`` / ``terraform.tfvars`` of the sandbox — the caller asked for a
    curated starter stack, so that is exactly what lands. The name prefix is pinned to the
    session id (attribution + safe garbage collection).
    """
    _check_session_id(session_id)
    _enforce_rate_limit(request, stage_limiter, "tofu_sim_template")
    await _authorize_session(session_id, user)
    try:
        desc = await asyncio.to_thread(
            sim_templates.materialize_variant,
            session_id,
            payload.variant,
            str(Path(get_runner().workspace_root) / session_id),
        )
    except ValueError as e:  # unknown variant / bad session id: the caller's mistake
        raise HTTPException(status_code=400, detail=str(e))
    except OSError as e:  # unwritable sandbox: infrastructure problem
        logger.warning("sim template materialization failed for %s: %s", session_id, e)
        raise HTTPException(status_code=500, detail="Cannot materialize sim template")
    await _audit(user, request, session_id, "sim_template", dict(desc), 0)
    return {"session_id": session_id, **desc}


@router.post("/{session_id}/sim-verify")
async def verify_sim_resources(
    session_id: str,
    request: Request,
    user: dict = Depends(verify_access_token),
) -> Dict[str, Any]:
    """VFY-3.3: re-probe every recorded resource against Floci (honesty, on demand).

    Probes are bound to the REGION DECLARED BY THE WORKSPACE (``terraform.tfvars``
    ``aws_region`` → ``provider_overrides.tf`` → ``variables.tf`` default →
    :data:`~services.sim_lifecycle.DEFAULT_REGION`), never to a global assumption.

    Cheap relative to an apply but still touches the emulator, hence the read limiter.
    When a retention descriptor exists it is refreshed with the fresh checklist
    (best effort — the answer is returned even if the rewrite fails).
    """
    _check_session_id(session_id)
    _enforce_rate_limit(request, status_limiter, "tofu_sim_verify")
    await _authorize_session(session_id, user)
    ws = Path(get_runner().workspace_root) / session_id
    if not ws.is_dir():
        raise HTTPException(status_code=404, detail="session workspace not found")
    # Probe WHERE the stack was really deployed: a hardcoded/default region would report
    # genuinely-present resources as MISSING (live evidence 2026-12-09, session 0dbe74d5).
    region = await asyncio.to_thread(sim_lifecycle.derive_workspace_region, str(ws))
    result = await asyncio.to_thread(
        sim_lifecycle.verify_checklist, str(ws), None, None, region=region
    )
    try:
        state = sim_lifecycle.read_state(str(ws))
        if state is not None:
            state["verify"] = result
            sim_lifecycle.write_state(str(ws), state)
    except Exception as e:
        logger.warning("sim verify state refresh failed (non-fatal): %s", e)
    return {"session_id": session_id, **result}


@router.get("/{session_id}/sim-status")
async def get_sim_status(
    session_id: str,
    request: Request,
    user: dict = Depends(verify_access_token),
) -> Dict[str, Any]:
    """VFY-3.3: retention descriptor for a session (``status='none'`` when never applied)."""
    _check_session_id(session_id)
    _enforce_rate_limit(request, status_limiter, "tofu_sim_status")
    await _authorize_session(session_id, user)
    ws = Path(get_runner().workspace_root) / session_id
    state = await asyncio.to_thread(sim_lifecycle.read_state, str(ws))
    return {
        "session_id": session_id,
        "status": (state or {}).get("status", "none"),
        "state": state,
    }


@router.post("/{session_id}/sim-destroy")
async def destroy_sim_resources(
    session_id: str,
    request: Request,
    user: dict = Depends(verify_access_token),
) -> Dict[str, Any]:
    """VFY-3.3: tear a retained simulated stack down and prove the namespace empty.

    Idempotent: a second call answers ``already_destroyed`` without invoking the runner.
    """
    _check_session_id(session_id)
    _enforce_rate_limit(request, stage_limiter, "tofu_sim_destroy")
    await _authorize_session(session_id, user)
    ws = Path(get_runner().workspace_root) / session_id
    if not ws.is_dir():
        raise HTTPException(status_code=404, detail="session workspace not found")
    descriptor = await sim_lifecycle.run_destroy_lifecycle(
        session_id,
        get_runner(),
        str(ws),
        reason="manual-api",
        broadcaster=_get_broadcaster(),
    )
    await _audit(user, request, session_id, "sim_destroy", descriptor, 0)
    return {"session_id": session_id, **descriptor}


@router.post("/{session_id}/sim-policy")
async def set_sim_policy(
    session_id: str,
    request: Request,
    payload: SimPolicyRequest,
    user: dict = Depends(verify_access_token),
) -> Dict[str, Any]:
    """VFY-3.4: provision the simulation policy (operator intent) for a session.

    Writes ``sim_target`` / ``sim_profile_id`` onto the generation-job row that shares
    this session id, then echoes back the EFFECTIVE policy as the resolver sees it
    (environment overlay included) so the picker never guesses. Turn-off is honoured
    strictly: ``sim_target='none'`` always clears the profile.

    Registration order is load-bearing: declared BELOW ``/sim-destroy`` and ABOVE the
    ``POST /{session_id}/{stage}`` catch-all, otherwise the catch-all would swallow the
    literal path as an unknown stage name.
    """
    _check_session_id(session_id)
    _enforce_rate_limit(request, stage_limiter, "tofu_sim_policy")
    await _authorize_session(session_id, user)

    target = payload.sim_target
    if target not in ("floci", "none"):
        raise HTTPException(
            status_code=400,
            detail=(
                f"invalid sim_target '{target}'; "
                "valid targets: ['floci', 'none']"
            ),
        )
    profile_id = payload.sim_profile_id
    if profile_id is not None and profile_id not in sim_profiles.PROFILES:
        raise HTTPException(
            status_code=400,
            detail=(
                f"unknown sim_profile_id '{profile_id}'; valid profiles: "
                f"[{', '.join(sorted(sim_profiles.PROFILES))}]"
            ),
        )
    if target == "none":
        # Disabling simulation must leave no stale profile behind.
        profile_id = None

    try:
        job = await db_provider.adapter.get_generation_job(session_id)
        if not isinstance(job, dict):
            raise HTTPException(
                status_code=404,
                detail=(
                    "no generation job row for this session — "
                    "sim policy cannot be provisioned"
                ),
            )
        persisted = await db_provider.adapter.update_generation_job(
            session_id, {"sim_target": target, "sim_profile_id": profile_id}
        )
        if not persisted:
            logger.error(
                "storage layer declined the sim policy update for session %s", session_id
            )
            raise HTTPException(status_code=500, detail="could not persist sim policy")
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 - never leak internals to the caller
        logger.exception(
            "sim policy provisioning failed for session %s: %s", session_id, e
        )
        raise HTTPException(status_code=500, detail="could not persist sim policy")

    policy = await sim_profiles.resolve_policy(session_id)
    result = {
        "session_id": session_id,
        "updated": {"sim_target": target, "sim_profile_id": profile_id},
        "policy": {
            "sim_target": policy.sim_target,
            "sim_enabled": policy.sim_enabled,
            "sim_profile_id": policy.sim_profile_id,
            "floci_endpoint": policy.floci_endpoint,
        },
    }
    await _audit(user, request, session_id, "sim_policy", result, 0)
    return result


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
    # VFY-2.2 human gate: applying infrastructure requires an approved plan record.
    # Checked BEFORE any snapshot/flush/run side effect so a rejected apply is inert.
    if stage == "apply":
        entry = plan_pipeline.get_cached_plan(session_id)
        latest_sha = entry.get("sha256") if isinstance(entry, dict) else None
        if latest_sha is None:
            latest_sha = await plan_pipeline.latest_plan_sha_from_db(session_id)
        gate_ok, gate_reason = await plan_approval_service.check_apply_gate(
            session_id, latest_sha
        )
        if not gate_ok:
            _record_sim_apply_metric("refused")
            raise HTTPException(status_code=409, detail=gate_reason)
    # The attempt counter is taken from the body BEFORE the flush so the
    # snapshot dir name can carry it; the snapshot itself must hold the
    # PRE-upload state (that is the "before the AI repaired it" picture).
    attempt_from_payload = payload.attempt if payload else 1
    try:
        snapshot_name = _capture_snapshot(
            get_runner().workspace_root, session_id, stage, attempt_from_payload
        )
    except Exception as e:  # belt and braces: snapshots never break a run
        logger.warning("tofu snapshot capture blew up (non-fatal): %s", e)
        snapshot_name = None
    files_saved = _flush_files(session_id, payload.files if payload else None)

    # VFY-3.2 simulated-apply choke point. Runs AFTER the flush (the transformer must
    # see freshly uploaded files) and BEFORE any runner invocation, so a refused apply
    # leaves the sandbox exactly as the caller left it.
    sim_extra: Dict[str, Any] = {}
    if stage == "apply":
        ws_dir = str(Path(get_runner().workspace_root) / session_id)
        analysis = await asyncio.to_thread(sim_profiles.analyze_stack, ws_dir)
        policy = await sim_profiles.resolve_policy(session_id)
        profile = sim_profiles.decide_profile(policy, analysis)
        refusal = sim_profiles.apply_guard(policy, profile)
        if refusal:
            _record_sim_apply_metric("refused")
            raise HTTPException(status_code=409, detail=refusal)
        sim_extra = {"profile": profile.id, "sim_target": policy.sim_target}
        # VFY-3.3: the lifecycle verifier must probe the SAME endpoint the apply targeted.
        sim_extra["endpoint"] = policy.floci_endpoint
        if profile.transform:
            report = await asyncio.to_thread(
                sim_profiles.transform_stack, ws_dir, policy.floci_endpoint
            )
            # Honesty gate: the rewritten config must validate before we apply anything.
            vres = await get_runner().run(
                session_id, "validate", attempt=attempt_from_payload
            )
            if not vres.ok:
                _record_sim_apply_metric("refused")
                raise HTTPException(
                    status_code=409,
                    detail="transformed config failed tofu validate; apply refused: "
                    + (vres.stderr_tail or "")[-400:],
                )
            sim_extra["skipped"] = len(report.get("resources_skipped", []))
            sim_extra["kept"] = len(report.get("resources_kept", []))
            # Best-effort event: never breaks the request.
            try:
                br = _get_broadcaster()
                if br is not None:
                    br.broadcast_sim_update(
                        session_id,
                        {
                            "profile": profile.id,
                            "skipped": report.get("resources_skipped", []),
                            "kept_count": len(report.get("resources_kept", [])),
                        },
                    )
            except Exception as e:
                logger.warning("sim_update broadcast failed (non-fatal): %s", e)

    run_id = await asyncio.to_thread(_persist_run_start, session_id, stage, attempt_from_payload)
    try:
        result = await get_runner().run(session_id, stage, attempt=attempt_from_payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    body = result.to_dict()
    if stage == "apply":
        # Non-apply stages keep their historical schema untouched.
        body["sim"] = sim_extra
        # VFY-4.2: simulated-apply outcome counter (execution happened; the
        # lifecycle bookkeeping below stays best-effort as before).
        _record_sim_apply_metric("success" if body.get("ok") else "failure")
    await asyncio.to_thread(_persist_run_finish, run_id, body)
    if stage == "apply" and body.get("ok") and sim_extra:
        try:
            lifecycle = await sim_lifecycle.record_apply_lifecycle(
                session_id,
                str(Path(get_runner().workspace_root) / session_id),
                run_id,
                body,
                endpoint=sim_extra.get("endpoint"),
                broadcaster=_get_broadcaster(),
            )
            body["sim"]["lifecycle"] = lifecycle
        except Exception as e:
            logger.exception("sim lifecycle recording failed (non-fatal): %s", e)
    if stage == "plan" and body.get("ok"):
        await _plan_pipeline_hook(session_id, body, run_id, attempt_from_payload)
    body["session_id"] = session_id
    body["files_saved"] = files_saved
    body["snapshot"] = snapshot_name
    _last_results[f"{session_id}:{stage}"] = body
    _last_results[session_id] = body  # latest wins for the status endpoint
    while len(_last_results) > MAX_CACHED_RESULTS:
        _last_results.pop(next(iter(_last_results)))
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
        "runs": await _recent_runs(session_id),
        "snapshots": _scan_snapshots(runner.workspace_root, session_id),
        "runner": {
            "workspace_root": runner.workspace_root,
            "max_concurrency": runner.max_concurrency,
        },
    }
