# SPDX-License-Identifier: MPL-2.0
"""Real OpenTofu stage endpoints (VFY-0.4, repaired-loop extensions VFY-1.4).

POST /api/tofu/{session_id}/{fmt|init|validate|plan|apply|destroy}
POST /api/tofu/{session_id}/revert
POST /api/tofu/{session_id}/security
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
GET  /api/tofu/{session_id}/rollback-artifacts
POST /api/tofu/{session_id}/rollback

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

Budget policy gate (F3.6): ``apply`` is ALSO REFUSED with HTTP 409 when a CONFIDENT cost
estimate exceeds ``projects.max_monthly_cost`` (migration 016). The verdict comes from
:mod:`services.policy.budget_gate` - the same evaluator behind
``GET /api/cost/budget-status`` - and the refusal body is structured
(``{"gate": "budget", "card": {...}, "verdict": {...}}``) so the UI can render it without
string surgery. Owners/admins may waive it with ``?budget_override=true``; the waiver is
attributed and audited in ``budget_decisions``. Unknown estimates NEVER block (fail-open
doctrine); only a definitive over-budget arithmetic refuses the apply.

Simulated apply (VFY-3.2): ``apply`` is REFUSED with HTTP 409 unless
``services.sim_profiles.apply_guard`` approves it (``IACGENIE_SIM_ENABLED=true`` plus
``sim_target='floci'`` plus a profile that permits apply). Under the ``transform``
profile the deterministic provider-overrides transformer runs first and its output must
pass ``tofu validate`` before the apply is allowed to execute; the response then carries
a ``sim`` descriptor and ``GET /{session_id}/sim-report`` exposes the skip report.
Nothing is ever faked: resources Floci cannot emulate are commented out and reported.

F7.9 rollback artifacts: every APPROVED apply first captures a versioned triad
(the live state bytes + the ``*.tf``/``*.tfvars`` code tree + the plan a human
signed) into the ``rollback_artifacts`` ledger (migration 031) under
``_rollbacks/`` — MinIO when the F2.1 state backend is on, the sandbox
filesystem otherwise. Capture runs AFTER every refusal gate and IMMEDIATELY
BEFORE the runner executes, and is FAIL-CLOSED when a database adapter exists
(HTTP 503, structured ``{"gate": "rollback_artifact"}``) while degrading with
disclosure when the process has no database at all. ``POST /{session_id}/rollback``
is the one-click undo: it backs up the CURRENT state+code first (``pre_restore``,
so the rollback is itself reversible), restores the selected triad with read-back
SHA-256 verification, revokes the plan approval (restored code invalidates it)
and marks the artifact consumed. ``GET /{session_id}/rollback-artifacts`` lists
the rollback points.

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
import os
from datetime import datetime, timezone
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
from services import rollback_artifacts
from services import sim_lifecycle
from services import sim_policy
from services import sim_profiles
from services import sim_templates
from services.tofu_runner import TofuRunner, VALID_COMMANDS
from services import cm_runner  # card T5: CM stage substrate (argv-only)
from services import cm_stages  # card T5: CM stage catalog + orchestration
from services.gates.session_scan import run_session_security_scan
from services.gates.gate_runner import GateInputError
from utils.workspace_security import check_edit_permissions, validate_path
# F8.4: ability floors (policy in services/permissions.py; endpoint map and
# exemptions in routers/abilities.py). Session OWNERSHIP stays where it was -
# `_authorize_session` - the ability layer only sets the role floor.
from routers.abilities import require_ability

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/tofu", tags=["Tofu Stages"])


def _stage_action(request: Request) -> str:
    """Map an OpenTofu stage onto its ability id (F8.4).

    Planning/validation stages share one floor; the two stages that MUTATE real
    remote state (``apply``, ``destroy``) carry their own destructive entries so
    the audit sweep and the dashboard can name them individually.
    """
    stage = str(request.path_params.get("stage", "")).strip().lower()
    if stage == "apply":
        return "tofu:apply"
    if stage == "destroy":
        return "tofu:destroy"
    return "tofu:stage"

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
    # F3.6 budget gate inputs (both optional; additive to the historic body).
    option_id: Optional[str] = Field(
        default=None,
        max_length=128,
        description=(
            "Architect option whose est_monthly_usd prices this apply for the "
            "budget gate (falls back to the project's latest estimate)."
        ),
    )
    budget_override: Optional[bool] = Field(
        default=None,
        description=(
            "Waive the project budget ceiling (owners/admins only; audited). "
            "Equivalent to ?budget_override=true."
        ),
    )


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


async def _capture_state_version(session_id: str, user: dict) -> Optional[Dict[str, Any]]:
    """Snapshot the POST-APPLY remote state into the F2.3 ledger (best effort).

    Adjacent to - and deliberately modeled on - :func:`_capture_snapshot` above:
    that one freezes the sandbox HCL BEFORE a stage so a repair loop can revert
    it, this one freezes the AUTHORITATIVE STATE in MinIO AFTER a successful
    apply so an operator can browse, roll back or export it later. Both share the
    same contract: a failure is LOGGED and SWALLOWED, because losing a snapshot
    must never cost somebody their apply.

    The project id comes from the sandbox ownership meta (``.iacgenie-tofu.json``,
    written by ``services.session_meta``); a session without it has no project to
    attribute state to, and inventing one would poison the ledger. Projects on
    LOCAL state (no ``project_state_backends`` row, F2.1 disabled) are answered
    with ``None`` by the service - there is no remote object to copy.
    """
    try:
        from services import state_backend
        from services import state_versions

        project_id: Optional[str] = None
        try:
            workspace = Path(get_runner().workspace_root) / session_id
            project_id = state_backend._read_session_meta(workspace).get("project_id")
        except Exception as e:  # noqa: BLE001 - an unreadable meta just means no project
            logger.debug("state snapshot: cannot resolve project for %s: %s", session_id, e)
        if not project_id:
            return None
        actor = str((user or {}).get("uid") or (user or {}).get("sub") or "")
        return await state_versions.state_versions_service.capture_snapshot(
            project_id=str(project_id),
            session_id=session_id,
            triggered_by=state_versions.TRIGGER_APPLY,
            actor_uid=actor or None,
        )
    except Exception as e:  # noqa: BLE001 - snapshots never break a run
        logger.warning("state snapshot capture failed (non-fatal): %s", e)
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


@router.post(
    "/{session_id}/revert",
    dependencies=[Depends(require_ability("tofu:rollback"))],
)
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


async def _load_session_job(session_id: str) -> Optional[Dict[str, Any]]:
    """Best-effort generation-job read for the P2.1 composite review branches.

    Never raises: an unreadable job degrades to ``None`` and every caller
    falls back to the legacy (non-composite) path — the P0.1 degradation
    precedent applied at the review surface.
    """
    try:
        getter = getattr(db_provider, "get_generation_job", None)
        if getter is None:
            return None
        job = await getter(session_id)
        return job if isinstance(job, dict) else None
    except Exception as e:
        logger.warning(
            "generation-job lookup failed for %s (composite review degrades "
            "to legacy): %s",
            session_id,
            e,
        )
        return None


def _job_spec_and_project(job: Dict[str, Any]) -> Tuple[Any, Any]:
    """(refined_spec, project_id) from a generation job; tolerant of shapes."""
    spec = job.get("refined_spec")
    metadata = job.get("metadata")
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except (ValueError, TypeError):
            metadata = None
    if spec is None and isinstance(metadata, dict):
        spec = metadata.get("refined_spec")
    return spec, job.get("project_id")


def _session_workspace_dir_for_review(session_id: str) -> str:
    """Sandbox workspace dir used by the composite digest checks."""
    return str(Path(get_runner().workspace_root) / session_id)


def _composite_stamp_matches(
    job: Optional[Dict[str, Any]],
    plan_sha: Optional[str],
    preview: Optional[Dict[str, Any]],
    inputs_digest_value: Optional[str],
) -> bool:
    """True iff the metadata stamp signs THIS plan sha + THIS preview + digest."""
    if not isinstance(job, dict):
        return False
    metadata = job.get("metadata")
    if isinstance(metadata, str):
        try:
            metadata = json.loads(metadata)
        except (ValueError, TypeError):
            metadata = None
    if not isinstance(metadata, dict):
        return False
    stamp = metadata.get("composite_approval")
    from services import config_preview  # local import, file's established pattern

    ok, _code = config_preview.composite_stamp_validity(
        stamp, preview, plan_sha, inputs_digest_value
    )
    return ok


@router.get("/{session_id}/plan")
async def get_plan(
    session_id: str,
    request: Request,
    force: bool = False,
    user: dict = Depends(verify_access_token),
) -> Dict[str, Any]:
    """Parsed plan awaiting review: resource summary, semantic sha256, approval state.

    P2.1: composite sessions (spec spans infra AND configuration management)
    receive the combined review envelope (``review_mode="composite"`` with
    ``infra_plan`` mirroring today's per-key shape plus ``config_preview``);
    legacy flat specs get today's payload BYTE-IDENTICALLY (no new keys).
    ``force=1`` regenerates the CM dry-run preview instead of serving cache.
    """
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
    legacy_payload = {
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

    # ---- P2.1 composite branch (legacy above is byte-identical to today) ----
    from services.spec_components import is_composite_spec

    job = await _load_session_job(session_id)
    spec, project_id = _job_spec_and_project(job) if job else (None, None)
    if not is_composite_spec(spec):
        return legacy_payload

    from services import config_preview

    ws_dir = _session_workspace_dir_for_review(session_id)
    current_digest = config_preview.inputs_digest(ws_dir, spec)
    preview = None if force else await config_preview.cached_preview(session_id, job)
    stale = (
        not isinstance(preview, dict)
        or bool(preview.get("status"))
        or str(preview.get("inputs_digest") or "") != current_digest
    )
    if stale:
        # Lazy generation inside GET: synchronous docker in-request (bounded by
        # timeout_for_kind("verify")); the /dry-run//preview precedent. Cached
        # hits skip it entirely.
        preview = await config_preview.generate_preview(
            session_id, ws_dir, spec, project_id
        )
    both_approved = _composite_stamp_matches(
        job, entry.get("sha256"), preview, current_digest
    )
    return {
        "session_id": session_id,
        "review_mode": "composite",
        "infra_plan": {
            key: legacy_payload[key]
            for key in (
                "plan",
                "resource_summary",
                "plan_sha256",
                "approved",
                "approval",
                "artifacts",
            )
        },
        "config_preview": preview,
        "approved": bool(legacy_payload["approved"] and both_approved),
        "artifacts": legacy_payload["artifacts"],
    }


@router.post(
    "/{session_id}/plan/approve",
    dependencies=[Depends(require_ability("tofu:plan-approve"))],
)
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
    # ---- P2.1 composite branch: BOTH halves must be reviewed & stamped ----
    from services.spec_components import is_composite_spec

    job = await _load_session_job(session_id)
    spec, project_id = _job_spec_and_project(job) if job else (None, None)

    preview: Optional[Dict[str, Any]] = None
    current_digest: Optional[str] = None
    honest_status: Optional[str] = None
    if is_composite_spec(spec):
        from services import config_preview

        ws_dir = _session_workspace_dir_for_review(session_id)
        current_digest = config_preview.inputs_digest(ws_dir, spec)
        preview = await config_preview.cached_preview(session_id, job)
        # Parity with GET /plan: missing / honest / digest-stale -> generate ONCE.
        if (
            not isinstance(preview, dict)
            or bool(preview.get("status"))
            or str(preview.get("inputs_digest") or "") != current_digest
        ):
            preview = await config_preview.generate_preview(
                session_id, ws_dir, spec, project_id
            )

        honest_status = preview.get("status") if isinstance(preview, dict) else None
        if honest_status:
            # The honest doc IS the review content ("CM sandbox disabled for
            # project", rendered in the UI panel); the human signs once and owns
            # the decision. Recorded in the stamp for audit.
            logger.warning(
                "composite approval for %s signing HONEST CM preview status %r "
                "(detail=%r) - human owns this decision",
                session_id,
                honest_status,
                preview.get("detail"),
            )
        elif not isinstance(preview, dict):
            # Unreachable in practice (generate_preview never returns None);
            # defensive fail-closed.
            raise HTTPException(
                status_code=409,
                detail={
                    "error_code": "CONFIG_PREVIEW_REQUIRED",
                    "message": (
                        "Composite session: a fresh CM dry-run preview must be "
                        "reviewed before the combined approval (GET "
                        f"/api/tofu/{session_id}/plan)."
                    ),
                    "reason": "missing",
                    "config_preview": preview,
                },
            )
        elif str(preview.get("inputs_digest") or "") != current_digest:
            # Only reachable when a FRESHLY REGENERATED success doc still
            # mismatches the workspace digest.
            raise HTTPException(
                status_code=409,
                detail={
                    "error_code": "CONFIG_PREVIEW_REQUIRED",
                    "message": (
                        "Composite session: a fresh CM dry-run preview must be "
                        "reviewed before the combined approval (GET "
                        f"/api/tofu/{session_id}/plan)."
                    ),
                    "reason": "stale (generated configuration inputs changed)",
                    "config_preview": preview,
                },
            )

    if is_composite_spec(spec):
        # Dual stamp: metadata FIRST (lost-update-safe merge), then the plan
        # row. Either write failing aborts with 500; the gate requires BOTH
        # digests, so any half-written state stays INERT (fail-closed). True
        # single-transaction atomicity needs a schema change (forbidden here).
        stamp = {
            "plan_sha256": entry["sha256"],
            "config_preview_sha256": (preview or {}).get("sha256"),
            "config_preview_inputs_digest": current_digest,
            "approved_by": str(user.get("uid") or ""),
            "approved_at": datetime.now(timezone.utc).isoformat(),
            "comment": (payload.comment if payload else None),
        }
        if honest_status:
            # Audit-only key: records WHICH honest status the human signed;
            # absent for success-doc stamps.
            stamp["config_preview_status"] = honest_status
        # Fail-closed self-check: the stamp about to be written MUST be one
        # the apply gate will accept (consumer #3 of the shared predicate).
        _ok, _code = config_preview.composite_stamp_validity(
            stamp, preview, entry["sha256"], current_digest
        )
        if not _ok:
            raise HTTPException(
                status_code=500,
                detail=(
                    f"Composite approval stamp would not validate ({_code}); "
                    "nothing was approved."
                ),
            )
        try:
            merger = getattr(db_provider, "merge_generation_job_metadata", None)
            if merger is None:
                raise RuntimeError(
                    "db provider lacks merge_generation_job_metadata"
                )
            merged = await merger(session_id, {"composite_approval": stamp})
            if merged is False:
                raise RuntimeError(
                    "merge_generation_job_metadata reported failure"
                )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(
                "composite approval stamp FAILED for %s (plan row NOT written): %s",
                session_id,
                e,
            )
            raise HTTPException(
                status_code=500,
                detail=f"Composite approval stamp failed; nothing was approved: {e}",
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
    response: Dict[str, Any] = {
        "session_id": session_id,
        "approved": True,
        "plan_sha256": entry["sha256"],
        "approval": approval,
    }
    if is_composite_spec(spec):
        # Additive keys only; the legacy response shape is untouched.
        response["config_preview_sha256"] = (preview or {}).get("sha256")
        response["composite"] = True
    return response


@router.post(
    "/{session_id}/plan/revoke",
    dependencies=[Depends(require_ability("tofu:plan-revoke"))],
)
async def revoke_plan(
    session_id: str,
    request: Request,
    user: dict = Depends(verify_access_token),
) -> Dict[str, Any]:
    """Withdraw a previously granted plan approval (apply goes back to 409).

    P2.1 note: a leftover ``metadata.composite_approval`` stamp is deliberately
    NOT deleted here — it is inert once the plan row is gone, because
    ``ApprovalService.check_apply_gate`` requires a matching plan row before it
    ever consults the stamp (gate-level atomicity). One less write to fail.
    """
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


@router.post(
    "/{session_id}/sim-template",
    dependencies=[Depends(require_ability("tofu:simulate"))],
)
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


@router.post(
    "/{session_id}/sim-verify",
    dependencies=[Depends(require_ability("tofu:simulate"))],
)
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


@router.post(
    "/{session_id}/sim-destroy",
    dependencies=[Depends(require_ability("tofu:simulate"))],
)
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


@router.post(
    "/{session_id}/sim-policy",
    dependencies=[Depends(require_ability("tofu:simulate"))],
)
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

    try:
        updated = await sim_policy.write_sim_policy(
            session_id,
            payload.sim_target,
            payload.sim_profile_id,
            provider=db_provider,
        )
    except sim_policy.SimPolicyValidationError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except sim_policy.SimPolicyRowMissing as e:
        raise HTTPException(status_code=404, detail=str(e))
    except sim_policy.SimPolicyPersistError:
        raise HTTPException(status_code=500, detail="could not persist sim policy")
    except Exception as e:  # noqa: BLE001 - never leak internals to the caller
        logger.exception(
            "sim policy provisioning failed for session %s: %s", session_id, e
        )
        raise HTTPException(status_code=500, detail="could not persist sim policy")

    policy = await sim_profiles.resolve_policy(session_id)
    result = {
        "session_id": session_id,
        "updated": updated,
        "policy": {
            "sim_target": policy.sim_target,
            "sim_enabled": policy.sim_enabled,
            "sim_profile_id": policy.sim_profile_id,
            "floci_endpoint": policy.floci_endpoint,
        },
    }
    await _audit(user, request, session_id, "sim_policy", result, 0)
    return result


@router.post(
    "/{session_id}/security",
    dependencies=[Depends(require_ability("tofu:stage"))],
)
async def run_security_scan(
    session_id: str,
    request: Request,
    user: dict = Depends(verify_access_token),
) -> Dict[str, Any]:
    """P1b (card t_a57ecf02): trivy + checkov over the session sandbox.

    Scans run through the GATES service ToolLauncher against the pinned
    iacgenie-runner-base image (spike decision D1: only the gates image
    carries scanners — never the tofu sidecar). Verdict semantics:
    pass/fail/skip all answer HTTP 200; ``fail`` is disclosed via
    ``blocking: true`` and refused downstream by the plan-eligibility
    gate. ``skip`` carries an amber ``warning`` (non-blocking).
    """
    _check_session_id(session_id)
    _enforce_rate_limit(request, stage_limiter, "tofu_security")
    await _authorize_session(session_id, user)
    if not _security_stage_enabled():
        raise HTTPException(
            status_code=501,
            detail={
                "error": "SECURITY_STAGE_DISABLED",
                "message": "Security stage is disabled (GEN_SECURITY_STAGE).",
            },
        )
    workspace_path = str(Path(get_runner().workspace_root) / session_id)
    try:
        outcome = await asyncio.to_thread(run_session_security_scan, workspace_path)
    except GateInputError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:  # noqa: BLE001 - infra fault, never leak internals
        logger.exception("security scan failed for session %s: %s", session_id, e)
        raise HTTPException(
            status_code=500,
            detail={"error": "SECURITY_SCAN_ERROR", "message": "Security scan infrastructure error."},
        )
    result = outcome.to_dict()
    result["session_id"] = session_id
    result["blocking"] = outcome.verdict == "fail"
    if outcome.verdict == "skip":
        result["warning"] = (
            "Security scan skipped - no scanner produced a verdict (amber, non-blocking)."
        )
    # Mirror stage caching so the plan-eligibility gate can read the verdict.
    _last_results[f"{session_id}:security"] = result
    await _audit(user, request, session_id, "security", result, 0)
    return result


# ---------------------------------------------------------------------------
# F3.6 budget policy gate (applies to the ``apply`` stage only)
# ---------------------------------------------------------------------------
#
# DOCTRINE, STATED PLAINLY: this gate is FAIL CLOSED on money and FAIL OPEN on
# machinery. A DEFINITIVE over-budget estimate (both the ceiling and the estimate
# known, estimate > limit) refuses the apply with a structured 409. Everything
# else - unknown price, unpriced resource, missing project binding, unreachable
# database, buggy lookup - logs a warning and LETS THE APPLY THROUGH. A budget
# feature that bricks deploys because a price table is incomplete would be worse
# than no budget feature at all.
#
# Placement: immediately AFTER the VFY-2.2 plan-approval digest check and BEFORE
# any snapshot/flush/runner side effect. That ordering is deliberate - "you have
# not reviewed the plan" is the more fundamental objection, so it is answered
# first, and a budget refusal still leaves the sandbox untouched.

#: Spellings accepted for ``?budget_override=`` / body ``budget_override``.
TRUTHY_FLAGS = frozenset({"true", "t", "yes", "y", "on", "1"})

#: Token claims that identify the caller for audit purposes, in preference order.
PRINCIPAL_CLAIM_KEYS = ("uid", "sub", "user_id", "id", "email")

#: Roles allowed to waive a budget ceiling (checked before the RBAC fallback).
BUDGET_OVERRIDE_ROLES = frozenset({"admin", "owner"})


def _flag_is_true(raw: Any) -> bool:
    """Truthy parsing for query-string/body booleans (``"TRUE"``, ``1``, ``on``)."""
    if isinstance(raw, bool):
        return raw
    if raw is None:
        return False
    return str(raw).strip().lower() in TRUTHY_FLAGS


def _security_stage_enabled() -> bool:
    """GEN_SECURITY_STAGE feature flag (card t_a57ecf02, default ON).

    Read per call (never cached at import) so operators — and tests — can
    flip it via the environment. OFF => security endpoint answers 501 and
    plan gating falls back to the legacy path byte-identically.
    """
    raw = os.environ.get("GEN_SECURITY_STAGE", "true")
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def _principal_label(user: Optional[Dict[str, Any]]) -> Optional[str]:
    """Stable audit label for the caller (uid, else subject, else email)."""
    if not isinstance(user, dict):
        return None
    for key in PRINCIPAL_CLAIM_KEYS:
        value = user.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _session_meta(session_id: str) -> Dict[str, Any]:
    """Ownership meta written by ``services.session_meta`` ({} when absent)."""
    try:
        meta_path = Path(get_runner().workspace_root) / session_id / META_FILENAME
        if not meta_path.is_file():
            return {}
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        return meta if isinstance(meta, dict) else {}
    except Exception as e:  # noqa: BLE001 - metadata is advisory
        logger.debug("session meta unreadable for %s: %s", session_id, e)
        return {}


async def _session_project_id(session_id: str) -> Optional[str]:
    """Which project does this tofu session belong to? ``None`` when unbound.

    Sources, in order: the workspace ownership meta file (offline-friendly, no DB
    needed) and finally the generation-job row that shares this session id. An
    unbound session simply has no ceiling to consult - the gate says so instead
    of guessing a project.
    """
    pid = _session_meta(session_id).get("project_id")
    if isinstance(pid, str) and pid.strip():
        return pid.strip()
    try:
        adapter = getattr(db_provider, "adapter", None)
        getter = getattr(adapter, "get_generation_job", None)
        if getter is None:
            return None
        job = await getter(session_id)
        if isinstance(job, dict):
            jpid = job.get("project_id")
            if isinstance(jpid, str) and jpid.strip():
                return jpid.strip()
    except Exception as e:  # noqa: BLE001 - project discovery is best effort
        logger.warning("project lookup failed for session %s: %s", session_id, e)
    return None


async def _budget_override_principal(
    user: Optional[Dict[str, Any]], project_id: Optional[str]
) -> Optional[str]:
    """WHO may waive a ceiling: an admin/owner, else whoever RBAC already trusts.

    Returns ``None`` when the caller has no standing to override - the caller then
    gets the ordinary block, and the attempt is logged. Without a project binding
    there is no roster to consult, so the authenticated principal is recorded
    (the token claim IS the audit trail in that case).
    """
    label = _principal_label(user)
    if not label:
        return None
    if not isinstance(user, dict):
        return label

    roles = set()
    for key in ("role", "user_role"):
        value = user.get(key)
        if isinstance(value, str):
            roles.add(value.strip().lower())
    realm_roles = user.get("realm_access") or user.get("token_roles") or []
    if isinstance(realm_roles, dict):
        realm_roles = realm_roles.get("roles") or []
    if isinstance(realm_roles, (list, tuple, set)):
        roles.update(str(role).strip().lower() for role in realm_roles)
    if roles & BUDGET_OVERRIDE_ROLES:
        return label

    if not project_id:
        return label

    try:
        # The router's existing RBAC seam (utils.workspace_security) - grants
        # admin/editor/owner equivalents for this project/workspace.
        if await check_edit_permissions(project_id, user):
            return label
    except Exception as e:  # noqa: BLE001 - deny on doubt, never crash the apply
        logger.warning("budget override RBAC probe failed for %s: %s", project_id, e)
    return None


async def _resolve_budget_estimate(
    session_id: str, project_id: Optional[str], option_id: Optional[str]
) -> Tuple[Optional[float], Optional[str]]:
    """Best-known monthly figure for this apply, plus where it came from.

    Precedence (simplest robust v1): an explicitly named architect option wins;
    otherwise the newest persisted cost estimate / selected option for the
    project. ``None`` means "unknowable" and travels to the rule as a fail-open.
    """
    try:
        from services.policy import budget_gate
    except Exception as e:  # noqa: BLE001 - pricing/policy import must not bite
        logger.warning("budget policy module unavailable (apply proceeds): %s", e)
        return None, None

    adapter = getattr(db_provider, "adapter", None)
    try:
        if option_id:
            estimate = await budget_gate.option_estimate(adapter, option_id)
            if estimate is not None:
                return estimate, f"architect-option:{option_id}"
        estimate = await budget_gate.latest_project_estimate(
            adapter, project_id, session_id=session_id
        )
        if estimate is not None:
            return estimate, "project-estimate"
    except Exception as e:  # noqa: BLE001 - estimation gaps fail open
        logger.warning("budget estimate lookup failed for %s: %s", session_id, e)
    return None, None


async def _enforce_budget_gate(
    session_id: str,
    user: Optional[Dict[str, Any]],
    *,
    payload: Optional["TofuStageRequest"] = None,
    query_params: Optional[Any] = None,
) -> None:
    """F3.6: refuse an over-budget ``apply`` with a structured, renderable 409.

    Factored out of :func:`run_tofu_stage` on purpose: the whole policy lives in
    one testable function, and the handler keeps a single readable line.

    Args:
        session_id: Session about to be applied.
        user: Authenticated principal (audit + override authority).
        payload: Stage body; may carry ``option_id`` / ``budget_override``.
        query_params: Request query; ``option_id`` / ``budget_override`` honoured.

    Raises:
        HTTPException: 409 with ``{"gate": "budget", "card": {...}, "verdict": {...}}``
            when - and ONLY when - the verdict is definitively ``blocked``. Any
            other outcome (including every machinery fault) returns normally.
    """
    try:
        from services.policy import budget_gate
    except Exception as e:  # noqa: BLE001 - fail open on import faults
        logger.warning("budget gate unavailable for %s (apply proceeds): %s", session_id, e)
        return

    query = query_params if query_params is not None else {}
    project_id: Optional[str] = None

    def _query_get(name: str) -> Any:
        getter = getattr(query, "get", None)
        return getter(name) if callable(getter) else None

    try:
        override_requested = _flag_is_true(_query_get("budget_override")) or _flag_is_true(
            getattr(payload, "budget_override", None)
        )
        option_id = getattr(payload, "option_id", None) or _query_get("option_id")
        option_id = str(option_id).strip() if isinstance(option_id, str) else None

        project_id = await _session_project_id(session_id)
        override_by = (
            await _budget_override_principal(user, project_id) if override_requested else None
        )
        if override_requested and override_by is None:
            logger.warning(
                "budget override requested for session %s by a principal without "
                "override standing; ignored",
                session_id,
            )

        estimate, source = await _resolve_budget_estimate(session_id, project_id, option_id)
        if estimate is not None:
            logger.debug(
                "budget gate evaluating session %s against project %s (%s=%s)",
                session_id,
                project_id,
                source,
                estimate,
            )

        verdict = await budget_gate.check_project_budget(
            getattr(db_provider, "adapter", None),
            project_id,
            estimate,
            session_id=session_id,
            option_id=option_id,
            override=bool(override_requested),
            override_by=override_by,
        )
    except HTTPException:
        # Never swallow a deliberate refusal on the way out of this helper.
        raise
    except Exception as e:  # noqa: BLE001 - FAIL OPEN on machinery faults
        logger.warning(
            "budget gate errored for session %s; apply proceeds (fail-open): %s",
            session_id,
            e,
        )
        return

    decision = str(getattr(verdict, "decision", "") or "")
    blocked = decision == budget_gate.DECISION_BLOCKED or (
        getattr(verdict, "allowed", True) is False
    )
    if not blocked:
        return

    logger.info(
        "apply refused by budget gate for session %s (project %s): over by %s",
        session_id,
        project_id,
        getattr(verdict, "exceeded_by", None),
    )

    # Serialise defensively: the refusal must ALWAYS be a renderable structure,
    # even if a substituted verdict object is sloppier than the real one.
    try:
        card = budget_gate.verdict_to_card(verdict)
    except Exception as e:  # noqa: BLE001 - cosmetics must not mask the refusal
        logger.warning("budget card rendering failed (%s); falling back", e)
        card = {
            "title": "Apply blocked by project budget",
            "severity": "blocked",
            "message": "The estimated monthly cost exceeds the project budget.",
            "lines": [],
        }
    serializer = getattr(verdict, "to_dict", None)
    try:
        verdict_payload = serializer() if callable(serializer) else {"decision": decision}
    except Exception as e:  # noqa: BLE001
        logger.warning("budget verdict serialisation failed (%s); falling back", e)
        verdict_payload = {
            "decision": decision,
            "allowed": False,
            "reasons": [str(item) for item in (getattr(verdict, "reasons", None) or [])],
        }

    raise HTTPException(
        status_code=409,
        detail={
            "gate": "budget",
            "error": "BUDGET_EXCEEDED",
            "card": card,
            "verdict": verdict_payload,
            "override_hint": (
                "Retry with ?budget_override=true as a project owner/admin to proceed; "
                "the waiver is recorded in budget_decisions."
            ),
        },
    )


# ---------------------------------------------------------------------------
# F7.9 — rollback artifacts + one-click rollback
# ---------------------------------------------------------------------------
# Placed ABOVE the generic POST /{session_id}/{stage} route on purpose: FastAPI
# matches routes in REGISTRATION order, and the generic stage route would
# otherwise swallow POST /{session_id}/rollback as an "unknown stage". The
# apply hook further up resolves these names at CALL time, so one legible
# block beats sprinkling edits through the stage machinery.


class RollbackRequest(BaseModel):
    """Body of ``POST /{session_id}/rollback`` — every field optional."""

    artifact_id: Optional[str] = Field(
        default=None,
        max_length=64,
        description=(
            "Explicit rollback artifact to restore; when omitted the newest "
            "pre_apply artifact carrying state for this session is used."
        ),
    )


def _actor_uid(user: Optional[Dict[str, Any]]) -> Optional[str]:
    """Attribution principal, same uid-or-sub convention as the F2.3 capture."""
    actor = str((user or {}).get("uid") or (user or {}).get("sub") or "")
    return actor or None


async def _approved_plan_sha(session_id: str) -> Optional[str]:
    """Digest of the CURRENT approval for ``session_id`` (None when absent/broken)."""
    try:
        approval = await plan_approval_service.get_plan_approval(session_id)
    except Exception as e:  # noqa: BLE001 - the audit binding is advisory
        logger.debug("approval lookup failed for %s: %s", session_id, e)
        return None
    if isinstance(approval, dict):
        sha = approval.get("plan_sha256")
        return str(sha) if isinstance(sha, str) and sha.strip() else None
    return None


async def _capture_rollback_safety_net(
    session_id: str, user: Dict[str, Any], *, run_id: Optional[str]
) -> Optional[Dict[str, Any]]:
    """Capture the pre-apply triad; ``None`` means "no database — degrade".

    POLICY (F7.9): with a database adapter present a capture fault is FATAL for
    the apply (HTTPException 503, structured gate descriptor) — a silent gap in
    the safety net would void the promise the F7 loop makes ("approved apply →
    rollback artifact"). Without an adapter (bare dev, sidecar processes that
    legitimately have no DB) the apply proceeds and the RESPONSE discloses the
    gap; honesty over theatre.
    """
    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        logger.warning(
            "rollback artifact: no database adapter in this process - session %s "
            "applies WITHOUT a safety net (disclosed in the response)",
            session_id,
        )
        return None
    plan_descriptor = await _latest_plan_entry(session_id)
    try:
        descriptor = await rollback_artifacts.capture_snapshot(
            session_id=session_id,
            workspace_root=get_runner().workspace_root,
            purpose=rollback_artifacts.PURPOSE_PRE_APPLY,
            actor_uid=_actor_uid(user),
            plan_descriptor=plan_descriptor,
            apply_run_id=run_id,
            approved_plan_sha256=await _approved_plan_sha(session_id),
        )
    except rollback_artifacts.CaptureError as e:
        logger.error(
            "rollback artifact capture FAILED for session %s: %s", session_id, e
        )
        raise HTTPException(
            status_code=503,
            detail={
                "gate": "rollback_artifact",
                "reason": str(e)[:400],
                "remedy": (
                    "The pre-apply safety net could not be captured; the apply "
                    "was refused. Fix the storage/database fault and retry."
                ),
            },
        )
    descriptor["captured"] = True
    return descriptor


@router.get("/{session_id}/rollback-artifacts")
async def list_rollback_artifacts(
    session_id: str,
    request: Request,
    user: dict = Depends(verify_access_token),
) -> Dict[str, Any]:
    """Rollback points captured for this session, newest first (read-only)."""
    _check_session_id(session_id)
    _enforce_rate_limit(request, status_limiter, "rollback_artifacts_list")
    await _authorize_session(session_id, user)
    artifacts = await rollback_artifacts.list_artifacts(session_id=session_id)
    return {"session_id": session_id, "artifacts": artifacts, "count": len(artifacts)}


@router.post(
    "/{session_id}/rollback",
    dependencies=[Depends(require_ability("tofu:rollback"))],
)
async def rollback_to_artifact(
    session_id: str,
    request: Request,
    user: dict = Depends(verify_access_token),
    payload: Optional[RollbackRequest] = None,
) -> Dict[str, Any]:
    """ONE-CLICK rollback (F7.9): restore a pre-apply triad over the live session.

    Sequence (each step disclosed in the response):
      1. select the target artifact (explicit id, else newest usable pre_apply);
      2. capture a ``pre_restore`` safety backup of the CURRENT state+code — the
         rollback is itself reversible;
      3. restore the state bytes to the canonical live location and VERIFY the
         read-back SHA-256 (a mismatch refuses to claim success);
      4. restore the code tree (wipe-first fidelity, strict path validation);
      5. revoke the plan approval — restored code invalidates the old approval,
         so the next apply demands a fresh plan + approve;
      6. mark the artifact consumed and audit the whole operation.
    Mutating => stage rate-limit quota, same as any stage run.
    """
    _check_session_id(session_id)
    _enforce_rate_limit(request, stage_limiter, "tofu_rollback")
    await _authorize_session(session_id, user)
    if getattr(db_provider, "adapter", None) is None:
        raise HTTPException(
            status_code=503,
            detail={
                "gate": "rollback_artifact",
                "reason": (
                    "no database in this process - rollback artifacts cannot be "
                    "looked up or persisted"
                ),
            },
        )
    workspace_root = get_runner().workspace_root

    # -- 1) target selection --------------------------------------------------
    requested_id = (payload.artifact_id or "").strip() if payload else ""
    if requested_id:
        row = await rollback_artifacts.get_artifact(requested_id)
        if row is None or str(row.get("session_id") or "") != session_id:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"No rollback artifact {requested_id!r} belongs to session {session_id}"
                ),
            )
        if not row.get("state_present"):
            raise HTTPException(
                status_code=409,
                detail=(
                    "The requested artifact carries no state bytes (first-apply "
                    "snapshot) - nothing to roll back to"
                ),
            )
    else:
        rows = await rollback_artifacts.list_artifacts(session_id=session_id, limit=50)
        candidates = [
            r
            for r in rows
            if r.get("purpose") == rollback_artifacts.PURPOSE_PRE_APPLY
            and r.get("state_present")
            and not r.get("rolled_back_at")
        ]
        if not candidates:
            raise HTTPException(
                status_code=404,
                detail=(
                    "No rollback point available for this session - one is captured "
                    "automatically before every approved apply"
                ),
            )
        row = candidates[0]

    # -- 2) safety backup FIRST (fail-closed: no backup, no rollback) ---------
    try:
        safety = await rollback_artifacts.capture_snapshot(
            session_id=session_id,
            workspace_root=workspace_root,
            purpose=rollback_artifacts.PURPOSE_PRE_RESTORE,
            actor_uid=_actor_uid(user),
            plan_descriptor=await _latest_plan_entry(session_id),
            restored_from_id=str(row.get("id")),
        )
    except rollback_artifacts.CaptureError as e:
        raise HTTPException(
            status_code=503,
            detail={
                "gate": "rollback_artifact",
                "reason": f"safety backup failed, NOTHING was changed: {e}"[:400],
            },
        )

    # -- 3) state restore (verified; a fault here changes NOTHING) ------------
    try:
        state_result = await rollback_artifacts.restore_state(
            row, workspace_root=workspace_root
        )
    except rollback_artifacts.RestoreError as e:
        raise HTTPException(
            status_code=409,
            detail={
                "error": f"state restore failed, infrastructure state NOT changed: {e}",
                "safety_backup_id": safety.get("artifact_id"),
            },
        )

    # -- 4) code restore (state is already back; a fault here is DISCLOSED) ---
    code_partial = False
    try:
        code_result = await rollback_artifacts.restore_code(
            row, workspace_root=workspace_root
        )
    except rollback_artifacts.RestoreError as e:
        logger.error(
            "rollback: code restore PARTIAL for session %s (state restored): %s",
            session_id,
            e,
        )
        code_result = {"restored": [], "skipped": [], "wiped": 0, "error": str(e)}
        code_partial = True

    # -- 5) revoke the plan approval (restored code invalidates it) ------------
    approval_revoked = False
    try:
        approval_revoked = bool(
            await plan_approval_service.revoke_plan_approval(session_id)
        )
    except Exception as e:  # noqa: BLE001 - disclosed, never silent
        logger.warning(
            "rollback: approval revocation failed for %s: %s", session_id, e
        )

    # -- 6) consume + audit ----------------------------------------------------
    try:
        await rollback_artifacts.mark_rolled_back(
            str(row.get("id")), actor_uid=_actor_uid(user)
        )
    except Exception as e:  # noqa: BLE001 - the restore HAPPENED; bookkeeping degrades
        logger.warning(
            "rollback: marking artifact %s consumed failed: %s", row.get("id"), e
        )

    body = {
        "session_id": session_id,
        "rolled_back": True,
        "partial": code_partial,
        "artifact": row,
        "safety_backup": safety,
        "state": state_result,
        "code": code_result,
        "approval_revoked": approval_revoked,
        "notice": (
            "State and code restored. Re-run plan and approve before the next apply."
            if not code_partial
            else "State restored but CODE RESTORE WAS PARTIAL - inspect the sandbox before proceeding."
        ),
    }
    await _audit(
        user,
        request,
        session_id,
        "rollback",
        {
            "ok": not code_partial,
            "stage": "rollback",
            "exit_code": 0,
            "duration_ms": None,
            "attempt": None,
            "artifact_id": row.get("id"),
            "safety_backup_id": safety.get("artifact_id"),
            "approval_revoked": approval_revoked,
        },
        len(code_result.get("restored") or []),
    )
    return body



# F8.4: one route, THREE abilities - the selector reads the stage so an apply
# is auditable as `tofu:apply` rather than a faceless stage run.
@router.post(
    "/{session_id}/{stage}",
    dependencies=[Depends(require_ability(_stage_action))],
)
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
        # F3.6 budget policy gate. Runs IMMEDIATELY AFTER the approval-digest check
        # and BEFORE any snapshot/flush/runner side effect, so a budget refusal is
        # just as inert as an unapproved-plan refusal. Structured 409, never a bare
        # string; every machinery fault inside the helper fails OPEN (see the big
        # comment above _enforce_budget_gate).
        await _enforce_budget_gate(
            session_id, user, payload=payload, query_params=request.query_params
        )
    elif stage == "plan" and _security_stage_enabled():
        # D2 fail-closed plan eligibility (card t_a57ecf02). API-enforced,
        # not UI-only. CARD-LITERAL semantics: the gate refuses when
        #   (a) validate has not passed for this session, or
        #   (b) the latest security verdict == "fail".
        # A MISSING security verdict does NOT block (only "fail" blocks);
        # validate evidence is the in-memory stage cache (restart clears it,
        # fail-closed direction, flag can be turned off). GEN_SECURITY_STAGE
        # OFF skips this whole branch => legacy 5-stage path unchanged.
        validate_rec = _last_results.get(f"{session_id}:validate")
        if not (isinstance(validate_rec, dict) and validate_rec.get("ok")):
            raise HTTPException(
                status_code=409,
                detail={
                    "gate": "plan_eligibility",
                    "reason": "VALIDATE_NOT_PASSED",
                    "message": "Plan requires a passed validate stage for this session.",
                    "remedy": f"Run POST /api/tofu/{session_id}/validate first.",
                },
            )
        security_rec = _last_results.get(f"{session_id}:security")
        if isinstance(security_rec, dict) and security_rec.get("verdict") == "fail":
            raise HTTPException(
                status_code=409,
                detail={
                    "gate": "plan_eligibility",
                    "reason": "SECURITY_FAILED",
                    "message": "Latest security scan verdict is FAIL; plan refused.",
                    "severity_counts": security_rec.get("severity_counts", {}),
                    "remedy": (
                        f"Fix HIGH/CRITICAL findings, then re-run "
                        f"POST /api/tofu/{session_id}/security."
                    ),
                },
            )
        # verdict pass | skip | absent => proceed (only "fail" blocks).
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

    # VFY-3.2 parity for the DIRECT stage path: the orchestrator's planning/validating
    # nodes re-run the deterministic floci transform before their stages, but the REST
    # stage endpoints did not — so an editor flush (or a late code sync) could leave the
    # raw coder provider block colliding with provider_overrides.tf and tofu init dying
    # on "Duplicate provider configuration". The transform is documented idempotent /
    # convergent, so re-running it here AFTER every flush makes every stage self-healing
    # whenever the operator intent targets floci. Non-floci sessions skip untouched.
    try:
        _stage_policy = await sim_profiles.resolve_policy(session_id)
        if _stage_policy.sim_target == "floci" and sim_profiles.sim_enabled():
            _ws_dir = str(Path(get_runner().workspace_root) / session_id)
            _report = await asyncio.to_thread(
                sim_profiles.transform_stack, _ws_dir, _stage_policy.floci_endpoint
            )
            logger.info(
                "tofu %s stage: floci transform converged for session %s (kept=%d skipped=%d)",
                stage, session_id,
                len(_report.get("resources_kept", [])),
                len(_report.get("resources_skipped", [])),
            )
    except Exception as e:  # noqa: BLE001 - never block a stage on the guard itself
        logger.warning("tofu %s stage sim-guard failed for %s: %s", stage, session_id, e)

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
    # F7.9 rollback artifact: the state+code+plan triad is captured AFTER every
    # refusal gate (approval digest, budget, sim guard — refusals stay inert) and
    # IMMEDIATELY BEFORE the runner touches anything, so the snapshot describes
    # exactly the world the apply is about to change. Policy: fail-CLOSED when a
    # database adapter exists (a silent gap in the safety net would void the F7
    # promise); degrade-with-disclosure when the process has no database at all.
    rollback_descriptor: Optional[Dict[str, Any]] = None
    if stage == "apply":
        try:
            rollback_descriptor = await _capture_rollback_safety_net(
                session_id, user, run_id=run_id
            )
        except Exception as exc:
            # A STARTED run must never dangle: close the row honestly, then let
            # the refusal (503) or the fault (500) propagate.
            await asyncio.to_thread(
                _persist_run_finish,
                run_id,
                {"ok": False, "stage": stage, "error": f"rollback artifact capture failed: {exc}"},
            )
            raise
        if rollback_descriptor is None:
            rollback_descriptor = {
                "captured": False,
                "reason": "no database in this process - apply proceeded without a rollback safety net",
            }
    try:
        result = await get_runner().run(session_id, stage, attempt=attempt_from_payload)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    body = result.to_dict()
    if stage == "apply":
        # Non-apply stages keep their historical schema untouched.
        body["sim"] = sim_extra
        # F7.9: disclose the rollback safety net (captured descriptor, or the
        # honest "no database" degradation) alongside the sim descriptor.
        if rollback_descriptor is not None:
            body["rollback_artifact"] = rollback_descriptor
        # VFY-4.2: simulated-apply outcome counter (execution happened; the
        # lifecycle bookkeeping below stays best-effort as before).
        _record_sim_apply_metric("success" if body.get("ok") else "failure")
    await asyncio.to_thread(_persist_run_finish, run_id, body)
    if stage == "apply" and body.get("ok"):
        # EVOLUTION-PLAN F2.3: the state that just became authoritative is worth
        # keeping. Captured AFTER the run (a pre-run snapshot would describe the
        # world the apply was ABOUT to change) and only on success - a failed
        # apply leaves the previous state untouched, so re-snapshotting it would
        # fill the ledger with duplicates of the same bytes.
        await _capture_state_version(session_id, user)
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


# ---------------------------------------------------------------------------
# Card T5 — CONFIGURE-MANAGEMENT stage endpoint (session-scoped)
# ---------------------------------------------------------------------------


class CmStageRequest(BaseModel):
    """Body for ``POST /{session_id}/cm/{stage}`` (mirrors TofuStageRequest).

    ``files`` is ACCEPTED but IGNORED in v1: flushing editor buffers into CM
    workspaces is a follow-up card. When files are supplied the response
    discloses ``files_ignored: true`` rather than dropping them silently.
    ``project_id`` is the fallback when the session's workspace metadata does
    not name a project (bindings/runs are project-scoped; sessions are not).
    """

    files: Optional[List[FileIn]] = None
    attempt: int = Field(default=1, ge=1, le=10)
    project_id: Optional[str] = Field(default=None, max_length=128)


_GET_CM_TOOL_SQL = "SELECT cm_tool FROM projects WHERE id = %(project_id)s"


def _resolve_cm_project_id(session_id: str, payload: Optional[CmStageRequest]) -> Optional[str]:
    """Resolve the project a CM stage run belongs to.

    Order: the session's workspace metadata (``.iacgenie-tofu.json`` - the
    same file ``_authorize_session`` reads) first, then the request body.
    ``None`` when neither names one - the caller answers an honest 422.
    """
    meta_path = Path(get_runner().workspace_root) / session_id / META_FILENAME
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
        pid = meta.get("project_id") if isinstance(meta, dict) else None
        if pid and str(pid).strip():
            return str(pid).strip()
    if payload and payload.project_id and payload.project_id.strip():
        return payload.project_id.strip()
    return None


async def _lookup_elected_cm_tool(project_id: str) -> Optional[str]:
    """Best-effort read of the project's elected ``cm_tool`` (migration 019).

    Mirrors routers/cm.py's ``_lookup_project_cm_tool``: a pre-019 database or
    a driver quirk degrades to ``None`` (the caller refuses honestly with 409)
    instead of sinking the endpoint.
    """
    db = db_provider.adapter
    if db is None or not hasattr(db, "execute_query"):
        return None
    try:
        result = db.execute_query(_GET_CM_TOOL_SQL, {"project_id": project_id})
        if hasattr(result, "__await__"):
            result = await result
        rows = result if isinstance(result, (list, tuple)) else []
        fetch_all = getattr(result, "fetchall", None)
        if callable(fetch_all):
            rows = fetch_all()
    except Exception as exc:  # noqa: BLE001 - degradation beats a dead endpoint
        logger.debug("projects.cm_tool unreadable for %s: %s", project_id, exc)
        return None
    rows = list(rows or [])
    if not rows:
        return None
    record = cm_runner.row_to_dict(rows[0], ("cm_tool",))
    value = record.get("cm_tool")
    return str(value).strip().lower() if value else None


@router.post(
    "/{session_id}/cm/{stage}",
    dependencies=[Depends(require_ability("tofu:stage"))],
)
async def run_cm_stage_endpoint(
    session_id: str,
    stage: str,
    request: Request,
    user: dict = Depends(verify_access_token),
    payload: Optional[CmStageRequest] = None,
) -> Dict[str, Any]:
    """Run ONE CONFIGURE-MANAGEMENT stage inside the workspace session (T5).

    Three path segments (``/cm/{stage}``) so it cannot collide with the
    OpenTofu ``/{session_id}/{stage}`` route regardless of declaration order.
    Guard order mirrors :func:`run_tofu_stage`: identifier validation FIRST
    (hostile ids never burn rate-limit budget) -> stage vocabulary -> rate
    limit -> payload ceiling -> session ownership -> project resolution ->
    tool election. Refusals are structured HTTP errors; the EXECUTION outcome
    travels in a 200 body (``ok:false`` on failure - tofu convention, never
    a synthesized success). Chef ``test`` refuses HERE with a structured 409
    (``cli_unavailable:inspec``) even if a buggy client bypasses its own
    catalog gate - the pinned chef image ships no inspec executable by design.
    """
    # Ordering matters (same doctrine as run_tofu_stage): validation precedes
    # quota accounting.
    _check_session_id(session_id)
    if stage not in cm_stages.VALID_CM_STAGES:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown cm stage '{stage}'; valid: {sorted(cm_stages.VALID_CM_STAGES)}",
        )
    _enforce_rate_limit(request, stage_limiter, "cm_stage")
    content_length = request.headers.get("Content-Length")
    if content_length and int(content_length) > MAX_PAYLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Payload too large")
    await _authorize_session(session_id, user)

    project_id = _resolve_cm_project_id(session_id, payload)
    if not project_id:
        raise HTTPException(
            status_code=422,
            detail={
                "gate": "cm_project_resolution",
                "reason": "PROJECT_UNRESOLVED",
                "message": (
                    f"Session '{session_id}' does not name a project and the "
                    "request body carried no project_id - CM bindings and run "
                    "rows are project-scoped."
                ),
                "remedy": "Pass {\"project_id\": ...} in the request body, or open the session from a project workspace.",
            },
        )

    cm_tool = await _lookup_elected_cm_tool(project_id)
    if cm_tool not in cm_runner.SUPPORTED_CM_TYPES:
        raise HTTPException(
            status_code=409,
            detail={
                "gate": "cm_tool",
                "reason": "NO_CM_TOOL_ELECTED",
                "message": (
                    f"Project '{project_id}' has no usable CM tool elected "
                    f"(resolved: {cm_tool!r}); there is no ansible/chef/puppet "
                    "track to execute."
                ),
                "remedy": "Elect ansible, chef or puppet for the project (project settings).",
            },
        )
    if stage not in cm_stages.CM_STAGES_BY_TOOL.get(cm_tool, frozenset()):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unknown cm stage '{stage}' for tool '{cm_tool}'; valid: "
                f"{sorted(cm_stages.CM_STAGES_BY_TOOL[cm_tool])}"
            ),
        )

    adapter = cm_stages.current_adapter()
    bridge = cm_stages.make_session_bridge(
        _get_broadcaster(), session_id, stage=f"cm_{stage}"
    )
    try:
        result = await cm_stages.run_cm_stage(
            adapter,
            session_id=session_id,
            project_id=project_id,
            tool=cm_tool,
            stage=stage,
            created_by=str(user.get("uid") or user.get("sub") or ""),
            on_event=bridge,
        )
    except cm_stages.CmStageCliUnavailable as exc:
        # Structured refusal - the honest-unavailable wall (chef test/inspec).
        raise HTTPException(
            status_code=409,
            detail={
                "gate": "cm_cli_availability",
                "reason": exc.reason,
                "message": exc.message,
                "remedy": exc.remedy,
            },
        ) from exc
    except cm_stages.CmStageArgvRejected as exc:
        raise HTTPException(
            status_code=422,
            detail={"error": "ARGV_REJECTED", "message": str(exc), "code": "ARGV_REJECTED"},
        ) from exc
    except cm_stages.CmStageRefused as exc:
        # Sandbox-policy refusals propagate VERBATIM (handler parity codes).
        raise HTTPException(
            status_code=exc.status_code,
            detail={"error": exc.code, "message": exc.message, "code": exc.code},
        ) from exc
    except cm_runner.CmRuntimeError as exc:
        # Substrate outage AFTER an honest failed row (runtime_unavailable).
        raise HTTPException(
            status_code=503,
            detail={
                "error": "RUNTIME_UNAVAILABLE",
                "message": str(exc),
                "code": "RUNTIME_UNAVAILABLE",
            },
        ) from exc
    except cm_stages.CmStageUnavailable as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "gate": "cm_stage",
                "reason": "CM_STAGE_UNAVAILABLE",
                "message": str(exc),
            },
        ) from exc
    except cm_stages.CmStageRejected as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    body = dict(result)
    body["session_id"] = session_id
    body["cm_tool"] = cm_tool
    body["attempt"] = payload.attempt if payload else 1
    if payload and payload.files:
        # Explicit disclosure - v1 never flushes files into CM workspaces.
        body["files_ignored"] = True
    _last_results[f"{session_id}:cm_{stage}"] = body
    while len(_last_results) > MAX_CACHED_RESULTS:
        _last_results.pop(next(iter(_last_results)))
    await _audit(user, request, session_id, f"cm/{stage}", body, 0)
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
