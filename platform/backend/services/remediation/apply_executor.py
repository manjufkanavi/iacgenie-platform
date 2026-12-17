# SPDX-License-Identifier: MPL-2.0
"""The proposal APPLY executor and its rollback sibling (kanban t_a741618b, B-1).

Until this module existed nothing in the repository ever executed an approved
remediation proposal: the lifecycle vocabulary carried ``applied``/
``rolled_back`` but no code path could reach them. This file closes that gap
with one testable policy core per verb; ``celery_worker.remediation_apply`` is
a thin contained wrapper around :func:`execute_proposal_apply`, and
``routers.remediation`` delegates its rollback route to
:func:`rollback_proposal`.

THE SEQUENCE IS THE SAFETY STORY (execute_proposal_apply)
---------------------------------------------------------
Load -> status gate -> resolve target -> validate sandbox -> parse diff ->
CAPTURE pre-apply triad -> verified two-pass diff write -> guarded tofu apply
-> guarded status flip + audit. Every step after the status gate is FAIL-CLOSED:
a fault leaves ``status='approved'`` untouched and audits
``remediation.proposal.apply_failed``, because a half-executed proposal that
still LOOKS approved is retryable by hand, while one that silently moved on is
not. The pre_apply triad captured at step six is the operator's undo button;
this module NEVER auto-restores on failure (partial tofu failures need human
judgement - Risks #4).

WHY A TWO-PASS DIFF WRITE
-------------------------
The proposal's ``diff_files[].after`` contents must physically land in the
sandbox or the apply executes stale code. Pass one verifies every path resolves
inside the sandbox AND the current content equals ``before`` (or the file is
absent while ``before == ""``); pass two writes all ``after`` contents. A
mismatch aborts BEFORE any byte is written; a mid-write fault leaves the
sandbox dirty but the just-captured triad can restore it - which is exactly
what the pre_apply code member exists for.

WHAT THIS MODULE DELIBERATELY DOES NOT DO
-----------------------------------------
* No unified-diff applier. A proposal carrying only ``diff_unified`` is
  REFUSED (Risks #2): inventing a patcher is scope creep and a wrong patch is
  worse than a refusal.
* No automatic retry or restore (Risks #4). Re-enqueue is manual.
* No plan-approval revocation on rollback (unlike routers/tofu.py): drift
  workspaces have no cached plan approval to revoke.
* No FastAPI imports. Everything returns a disclosed summary dict and never
  raises - the worker containment doctrine, copied verbatim from
  ``celery_worker.remediation_draft``.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Mapping, Optional, Sequence

from services.audit import AUDIT_INSERT_SQL_PSYCOPG
from services.drift.scheduler import SAFE_NAME_RE
from services.remediation.drift_event_lookup import load_drift_event

logger = logging.getLogger(__name__)

#: Audit action vocabulary (parallel to routers/approvals.py and autonomy.py).
ACTION_APPLIED = "remediation.proposal.applied"
ACTION_APPLY_FAILED = "remediation.proposal.apply_failed"
ACTION_ROLLED_BACK = "remediation.proposal.rolled_back"

#: Fallback attribution when the row carries no approver (auto-approvals stamp
#: their own engine id; a NULL here means a legacy/hand-stamped row).
DEFAULT_ACTOR = "remediation_apply"

#: Sandbox root resolution, identical to TofuRunner.__init__ (:255-257).
WORKSPACE_ROOT_ENV = "WORKSPACE_ROOT"
DEFAULT_WORKSPACE_ROOT = "/workspace/sandboxes"

_PROPOSAL_COLUMNS_FOR_APPLY = (
    "id",
    "project_id",
    "drift_event_id",
    "status",
    "title",
    "diff_files_json",
    "approved_by",
    "approved_at",
    "updated_at",
)

_FIND_PROPOSAL_FOR_APPLY_SQL = (
    "SELECT " + ", ".join(_PROPOSAL_COLUMNS_FOR_APPLY) + " FROM remediation_proposals"
    " WHERE id = %(proposal_id)s"
)

#: GUARDED transitions (race-safe, mirrors _UPDATE_DECISION_SQL's precondition
#: style): only an ``approved`` row may become ``applied``, only an ``applied``
#: row may become ``rolled_back``. A rowcount of zero is disclosed, never fought.
_UPDATE_APPLIED_SQL = (
    "UPDATE remediation_proposals SET status = 'applied', updated_at = %(now)s"
    " WHERE id = %(id)s AND status = 'approved'"
)
_MARK_ROLLED_BACK_SQL = (
    "UPDATE remediation_proposals SET status = 'rolled_back', updated_at = %(now)s"
    " WHERE id = %(id)s AND status = 'applied'"
)

# F8.8: canonical audit INSERT from services/audit.py (carries org_id); stamped
# NULL here until callers grow tenancy awareness - identical posture to
# approvals.py and autonomy.py.
_INSERT_AUDIT_FALLBACK_SQL = AUDIT_INSERT_SQL_PSYCOPG


# ---------------------------------------------------------------------------
# Driver plumbing (tolerant, named-parameter, never SELECT *)
# ---------------------------------------------------------------------------


def _rows(result: Any) -> List[Any]:
    """Normalize whatever the driver returned into a list of rows."""
    if result is None:
        return []
    if isinstance(result, (list, tuple)):
        return list(result)
    fetch_all = getattr(result, "fetchall", None)
    if callable(fetch_all):
        try:
            return list(fetch_all())
        except TypeError:
            return []
    return [result]


def _row_map(row: Any, columns: Sequence[str]) -> Dict[str, Any]:
    """Map one driver row onto ``columns`` whatever shape arrived (mappings,
    ``_mapping``, ``keys()``, positional tuples); short rows yield ``None``."""
    if row is None:
        return {column: None for column in columns}
    if isinstance(row, Mapping):
        return {column: row.get(column) for column in columns}
    mapping = getattr(row, "_mapping", None)
    if isinstance(mapping, dict) or callable(getattr(mapping, "get", None)):
        return {column: mapping.get(column) for column in columns}
    keys = getattr(row, "keys", None)
    if callable(keys):
        try:
            as_dict = {str(key): row[key] for key in keys()}
            return {column: as_dict.get(column) for column in columns}
        except Exception:  # noqa: BLE001 - fall through to positional handling
            pass
    if isinstance(row, (list, tuple)):
        return {
            column: (row[position] if position < len(row) else None)
            for position, column in enumerate(columns)
        }
    return {column: None for column in columns}


async def _query(adapter: Any, sql: str, params: Dict[str, Any], *, write: bool = False) -> Any:
    runner = getattr(adapter, "execute_query", None) or getattr(adapter, "execute_command", None)
    if write:
        runner = getattr(adapter, "execute_command", None) or getattr(adapter, "execute_query", None)
    if runner is None:
        raise RuntimeError("adapter exposes neither execute_query nor execute_command")
    result = runner(sql, params)
    if hasattr(result, "__await__"):
        result = await result
    return result


def _naive_utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


async def _write_audit(
    adapter: Any,
    *,
    user_id: str,
    action: str,
    resource_type: str,
    resource_id: Optional[str],
    details: Dict[str, Any],
) -> bool:
    """Typed ``create_audit_log`` when present, raw INSERT otherwise. Never raises.

    Clone of the autonomy.py precedent (importing routers.approvals._write_audit
    would drag FastAPI routers into the worker process).
    """
    try:
        creator: Any = getattr(adapter, "create_audit_log", None)
        if callable(creator):
            result = creator(
                user_id,
                {
                    "action": action,
                    "resource_type": resource_type,
                    "resource_id": resource_id,
                    "details": details,
                },
            )
            if hasattr(result, "__await__"):
                await result
            return True
        await _query(
            adapter,
            _INSERT_AUDIT_FALLBACK_SQL,
            {
                "id": str(uuid.uuid4()),
                "user_id": user_id,
                "org_id": None,  # F8.8: org context arrives with tenancy-aware callers
                "action": action,
                "resource_type": resource_type,
                "resource_id": resource_id,
                "details": json.dumps(details, default=str),
                "ip_address": None,
                "user_agent": None,
                "created_at": _naive_utc_now(),
            },
            write=True,
        )
        return True
    except Exception as exc:  # noqa: BLE001 - audit failure is a fact to report
        logger.error("apply_executor: failed to write audit entry %s for %s: %s", action, resource_id, exc)
        return False


# ---------------------------------------------------------------------------
# Path + workspace validation
# ---------------------------------------------------------------------------


def _safe_relative(raw_path: Any) -> Optional[PurePosixPath]:
    """Sanitize one diff-file path against sandbox escape, or ``None``.

    Local mirror of the ``utils.workspace_security.validate_path`` rules
    (empty / ``.`` / absolute / ``..`` segments rejected) WITHOUT importing
    FastAPI's HTTPException into the worker path. Windows-style backslashes are
    treated as literal filename characters, never separators.
    """
    text = str(raw_path or "").strip()
    if not text or text == ".":
        return None
    candidate = PurePosixPath(text)
    if candidate.is_absolute() or text.startswith("/"):
        return None
    for part in candidate.parts:
        if part in ("", ".", ".."):
            return None
    return candidate


def _resolve_workspace_root(explicit: Any) -> str:
    """Same resolution chain as ``TofuRunner.__init__``: arg > env > default."""
    return str(explicit or os.getenv(WORKSPACE_ROOT_ENV, "") or DEFAULT_WORKSPACE_ROOT)


def _valid_workspace_id(workspace_id: str) -> bool:
    """Fullmatch the drift scheduler's traversal defence (read-only import)."""
    return bool(workspace_id) and SAFE_NAME_RE.fullmatch(workspace_id) is not None


# ---------------------------------------------------------------------------
# Diff parsing + verified two-pass write
# ---------------------------------------------------------------------------


class _DiffWriteError(RuntimeError):
    """Internal signal: the two-pass diff write aborted; NOTHING applied."""


def _parse_diff_files(raw: Any) -> List[Dict[str, str]]:
    """Extract the executable ``{path, before, after}`` entries, or ``[]``.

    A proposal whose payload carries only ``unified_diff`` (no file-level
    entries) yields ``[]`` and the caller refuses fail-closed: a raw unified-diff
    applier does not exist and writing one is scope creep (Risks #2).
    """
    decoded = raw
    if isinstance(decoded, (bytes, bytearray)):
        decoded = decoded.decode("utf-8", "replace")
    if isinstance(decoded, str):
        try:
            decoded = json.loads(decoded)
        except (TypeError, ValueError):
            logger.warning("apply_executor: diff_files_json is not parsable")
            return []
    if not isinstance(decoded, list):
        return []
    entries: List[Dict[str, str]] = []
    for item in decoded:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "").strip()
        after = item.get("after")
        before = item.get("before")
        if not path or not isinstance(after, str):
            continue  # unified-diff-only or malformed entry: not executable
        entries.append(
            {
                "path": path,
                "before": before if isinstance(before, str) else "",
                "after": after,
            }
        )
    return entries


async def _write_diff_files(sandbox: Path, files: List[Dict[str, str]]) -> int:
    """Verified two-pass write of ``after`` contents into ``sandbox``.

    Pass one VERIFIES (path resolves inside the sandbox, parent directory
    exists, current content equals ``before`` or the file is absent while
    ``before == ""``) so a stale/mismatched sandbox aborts BEFORE any byte is
    written. Pass two writes everything. Returns the number of files written.
    Raises :class:`_DiffWriteError` on any mismatch or missing parent.
    """
    resolved: List[Dict[str, Any]] = []
    for entry in files:
        relative = _safe_relative(entry["path"])
        if relative is None:
            raise _DiffWriteError(f"unsafe diff path {entry['path']!r}")
        target = sandbox.joinpath(*relative.parts)
        parent = target.parent
        try:
            parent.relative_to(sandbox)
        except ValueError as exc:  # pragma: no cover - _safe_relative guards this
            raise _DiffWriteError(f"diff path escapes the sandbox: {entry['path']!r}") from exc
        if not parent.is_dir():
            raise _DiffWriteError(f"missing parent directory for {entry['path']!r}")
        if target.exists():
            if not target.is_file():
                raise _DiffWriteError(f"{entry['path']!r} is not a regular file")
            try:
                current = target.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                raise _DiffWriteError(f"unreadable {entry['path']!r}: {exc}") from exc
            if current != entry["before"]:
                raise _DiffWriteError(
                    f"{entry['path']!r} does not match the proposal's 'before' content"
                )
        elif entry["before"] != "":
            raise _DiffWriteError(
                f"{entry['path']!r} is absent but the proposal expects 'before' content"
            )
        resolved.append({"target": target, "after": entry["after"]})

    for item in resolved:
        try:
            item["target"].write_text(item["after"], encoding="utf-8")
        except OSError as exc:
            # Mid-write fault: the sandbox may be dirty, but the pre_apply triad
            # captured moments ago can restore code - that is its purpose.
            raise _DiffWriteError(f"could not write {item['target'].name}: {exc}") from exc
    return len(resolved)


# ---------------------------------------------------------------------------
# Apply core
# ---------------------------------------------------------------------------


async def _load_proposal(adapter: Any, proposal_id: str) -> Optional[Dict[str, Any]]:
    rows = _rows(await _query(adapter, _FIND_PROPOSAL_FOR_APPLY_SQL, {"proposal_id": proposal_id}))
    if not rows:
        return None
    return _row_map(rows[0], _PROPOSAL_COLUMNS_FOR_APPLY)


async def execute_proposal_apply(
    adapter: Any,
    proposal_id: str,
    *,
    runner: Any = None,
    workspace_root: Optional[str] = None,
) -> Dict[str, Any]:
    """Execute ONE approved proposal end-to-end. NEVER raises.

    Ten-step sequence documented in the module docstring. Every post-gate fault
    returns a disclosed summary with ``status='failed'`` while the ROW stays
    ``approved`` (fail-closed, manually re-enqueueable). ``runner`` is the test
    seam; production lazily constructs a ``services.tofu_runner.TofuRunner``.
    """
    pid = str(proposal_id or "").strip()
    if not pid:
        logger.warning("apply_executor: no proposal_id supplied")
        return {"proposal_id": "", "status": "skipped", "error": "missing proposal_id"}

    root = _resolve_workspace_root(workspace_root)
    artifact_id: Optional[str] = None
    project_id = ""

    async def refuse(error: str) -> Dict[str, Any]:
        """Fail-closed exit: audit the refusal, leave the row APPROVED."""
        audited = await _write_audit(
            adapter,
            user_id=str(row.get("approved_by") or DEFAULT_ACTOR),
            action=ACTION_APPLY_FAILED,
            resource_type="remediation_proposal",
            resource_id=pid,
            details={
                "project_id": project_id,
                "error": str(error)[:2000],
                "artifact_id": artifact_id,
                "stage": "refused",
            },
        )
        logger.warning("apply_executor: apply refused for %s: %s", pid, error)
        out: Dict[str, Any] = {"proposal_id": pid, "status": "failed", "error": str(error)}
        if artifact_id:
            out["artifact_id"] = artifact_id
        out["audit_ok"] = audited
        return out

    try:
        # -- 1) Load ----------------------------------------------------------
        row = await _load_proposal(adapter, pid)
        if row is None:
            logger.info("apply_executor: proposal %s not found", pid)
            return {"proposal_id": pid, "status": "skipped", "error": "proposal row not found"}
        project_id = str(row.get("project_id") or "")

        # -- 2) Status gate: only an APPROVED row is ever applied --------------
        current_status = str(row.get("status") or "")
        if current_status != "approved":
            return {
                "proposal_id": pid,
                "status": "skipped",
                "error": f"proposal not approved (status={current_status or 'unknown'})",
            }

        # -- 3) Resolve the target via the drift event -------------------------
        drift_event_id = row.get("drift_event_id")
        if not drift_event_id:
            return await refuse("no drift_event_id - the apply target cannot be resolved")
        event = await load_drift_event(adapter, drift_event_id)
        if event is None:
            return await refuse(
                f"drift event {drift_event_id} not found - unlike drafting, an apply with"
                " no resolvable target must refuse, not guess"
            )
        workspace_id = str(event.get("workspace_id") or "").strip()

        # -- 4) Validate the sandbox -------------------------------------------
        if not _valid_workspace_id(workspace_id):
            return await refuse(f"unsafe or empty workspace_id {workspace_id!r}")
        sandbox = Path(root) / workspace_id
        if not sandbox.is_dir():
            return await refuse(f"sandbox '{workspace_id}' is not a directory under {root}")

        # -- 5) Parse the executable diff ---------------------------------------
        files = _parse_diff_files(row.get("diff_files_json"))
        if not files:
            return await refuse("no file-level diff to apply (unified-diff-only proposals are not executable)")

        # -- 6) CAPTURE FIRST (fail-closed) --------------------------------------
        from services import rollback_artifacts

        try:
            captured = await rollback_artifacts.capture_snapshot(
                session_id=workspace_id,
                workspace_root=root,
                purpose=rollback_artifacts.PURPOSE_PRE_APPLY,
                actor_uid=str(row.get("approved_by") or DEFAULT_ACTOR),
                adapter=adapter,
            )
        except rollback_artifacts.CaptureError as exc:
            # Policy mirrors routers/tofu.py: with an adapter present a capture
            # fault is FATAL for the apply - a silent gap voids the F7 promise.
            return await refuse(f"pre-apply capture failed, apply REFUSED: {exc}")
        artifact_id = str(captured.get("artifact_id") or "").strip() or None

        # -- 7) Verified two-pass diff write -------------------------------------
        try:
            files_written = await _write_diff_files(sandbox, files)
        except _DiffWriteError as exc:
            return await refuse(f"diff write aborted before apply: {exc}")

        # -- 8) Apply ------------------------------------------------------------
        tofu_runner = runner
        if tofu_runner is None:
            from services.tofu_runner import TofuRunner

            tofu_runner = TofuRunner(workspace_root=root)
        result = await tofu_runner.run(workspace_id, "apply")

        ok = bool(getattr(result, "ok", False))
        stdout_tail = str(getattr(result, "stdout_tail", "") or "")[-2000:]
        stderr_tail = str(getattr(result, "stderr_tail", "") or "")[-2000:]

        # -- 9/10) Success vs failure ---------------------------------------------
        if ok:
            audited = await _write_audit(
                adapter,
                user_id=str(row.get("approved_by") or DEFAULT_ACTOR),
                action=ACTION_APPLIED,
                resource_type="remediation_proposal",
                resource_id=pid,
                details={
                    "project_id": project_id,
                    "workspace_id": workspace_id,
                    "artifact_id": artifact_id,
                    "files_written": files_written,
                    "stdout_tail": stdout_tail,
                },
            )
            if not audited:
                # DELIBERATE DEVIATION (Risks #5): the physical world changed;
                # leaving 'approved' would invite a double-apply. Flip anyway
                # and disclose loudly.
                logger.error(
                    "apply_executor: apply SUCCEEDED for %s but the audit write FAILED"
                    " - flipping status anyway (double-apply risk outweighs record purity)",
                    pid,
                )
            await _query(
                adapter,
                _UPDATE_APPLIED_SQL,
                {"id": pid, "now": _naive_utc_now()},
                write=True,
            )
            fresh = await _load_proposal(adapter, pid)
            confirmed = str((fresh or {}).get("status") or "") == "applied"
            if not confirmed:
                logger.warning(
                    "apply_executor: guarded status UPDATE missed for %s"
                    " (status moved under us); not overwriting",
                    pid,
                )
            out: Dict[str, Any] = {
                "proposal_id": pid,
                "status": "applied",
                "artifact_id": artifact_id,
                "files_written": files_written,
                "status_confirmed": confirmed,
                "audit_ok": audited,
            }
            if not audited:
                out["audit_failed"] = True
            return out

        audited = await _write_audit(
            adapter,
            user_id=str(row.get("approved_by") or DEFAULT_ACTOR),
            action=ACTION_APPLY_FAILED,
            resource_type="remediation_proposal",
            resource_id=pid,
            details={
                "project_id": project_id,
                "workspace_id": workspace_id,
                "error": stderr_tail or "tofu apply did not succeed",
                "artifact_id": artifact_id,
                "stage": "apply",
            },
        )
        logger.warning(
            "apply_executor: tofu apply failed for %s (exit diagnostics recorded);"
            " status stays approved; NO automatic restore - the pre_apply triad"
            " %s is the operator's undo",
            pid,
            artifact_id,
        )
        out = {"proposal_id": pid, "status": "failed", "error": stderr_tail or "apply failed"}
        if artifact_id:
            out["artifact_id"] = artifact_id
        out["audit_ok"] = audited
        return out
    except Exception as exc:  # noqa: BLE001 - containment doctrine, verbatim
        logger.exception("apply_executor: apply crashed for %s", pid)
        return {"proposal_id": pid, "status": "failed", "error": str(exc)}


# ---------------------------------------------------------------------------
# Rollback core
# ---------------------------------------------------------------------------


async def rollback_proposal(
    adapter: Any,
    proposal_id: str,
    *,
    actor_uid: Any = None,
    workspace_root: Optional[str] = None,
) -> Dict[str, Any]:
    """Undo ONE applied proposal by restoring its newest pre_apply triad.

    Mirrors ``routers/tofu.py``'s session rollback step-for-step MINUS the plan
    approval revocation (drift workspaces have no cached plan approval).
    Linkage is DERIVED, not stored: ``rollback_artifacts`` has no ``proposal_id``
    column and editing that module is outside this card, so the rule is "newest
    unused pre_apply triad for the proposal's workspace" (Risks #6).

    Never raises. Statuses returned for the router to map:
    ``not_found`` (404), ``wrong_status`` (409), ``no_artifact`` (404),
    ``rolled_back`` (success), ``failed`` (structured refusal).
    """
    pid = str(proposal_id or "").strip()
    if not pid:
        return {"proposal_id": pid, "status": "not_found"}
    root = _resolve_workspace_root(workspace_root)
    try:
        row = await _load_proposal(adapter, pid)
        if row is None:
            return {"proposal_id": pid, "status": "not_found"}
        project_id = str(row.get("project_id") or "")
        current_status = str(row.get("status") or "")
        if current_status != "applied":
            return {
                "proposal_id": pid,
                "status": "wrong_status",
                "current_status": current_status,
            }

        def failed(error: str, **extra: Any) -> Dict[str, Any]:
            logger.warning("apply_executor: rollback refused for %s: %s", pid, error)
            out: Dict[str, Any] = {"proposal_id": pid, "status": "failed", "error": str(error)}
            out.update(extra)
            return out

        # -- 2) Resolve the workspace via the drift event ------------------------
        drift_event_id = row.get("drift_event_id")
        if not drift_event_id:
            return failed("no drift_event_id - the rollback target cannot be resolved")
        event = await load_drift_event(adapter, drift_event_id)
        if event is None:
            return failed(f"drift event {drift_event_id} not found")
        workspace_id = str(event.get("workspace_id") or "").strip()
        if not _valid_workspace_id(workspace_id):
            return failed(f"unsafe or empty workspace_id {workspace_id!r}")
        sandbox = Path(root) / workspace_id
        if not sandbox.is_dir():
            return failed(f"sandbox '{workspace_id}' is not a directory under {root}")

        # -- 3) Select the artifact: newest unused pre_apply triad ---------------
        from services import rollback_artifacts

        # NOTE: filtered by session_id ONLY. The artifact ledger's project_id is
        # the SANDBOX's namespace (services.state_backend._resolve_project_id),
        # which need not equal the proposal's project_id; combining the filters
        # could hide the very triad we must restore.
        rows = await rollback_artifacts.list_artifacts(
            session_id=workspace_id, adapter=adapter, limit=50
        )
        candidates = [
            r
            for r in rows
            if r.get("purpose") == rollback_artifacts.PURPOSE_PRE_APPLY
            and r.get("state_present")
            and not r.get("rolled_back_at")
        ]
        if not candidates:
            return failed(
                "no unused pre_apply rollback artifact for this workspace",
                fault="no_artifact",
            )
        artifact = candidates[0]
        artifact_id = str(artifact.get("id") or "")

        # -- 4) Safety backup FIRST: the rollback is itself reversible ------------
        try:
            safety = await rollback_artifacts.capture_snapshot(
                session_id=workspace_id,
                workspace_root=root,
                purpose=rollback_artifacts.PURPOSE_PRE_RESTORE,
                actor_uid=str(actor_uid or ""),
                restored_from_id=artifact_id,
                adapter=adapter,
            )
        except rollback_artifacts.CaptureError as exc:
            return failed(
                f"safety backup failed, NOTHING was changed: {exc}",
                fault="capture",
            )
        safety_backup_id = str(safety.get("artifact_id") or "") or None

        # -- 5) State restore (SHA-256 read-back verified) -------------------------
        try:
            state_result = await rollback_artifacts.restore_state(
                artifact, workspace_root=root
            )
        except rollback_artifacts.RestoreError as exc:
            return failed(
                f"state restore failed, infrastructure state NOT changed: {exc}",
                fault="restore",
                safety_backup_id=safety_backup_id,
            )

        # -- 6) Code restore (wipe-first fidelity) ----------------------------------
        code_partial = False
        try:
            code_result = await rollback_artifacts.restore_code(artifact, workspace_root=root)
        except rollback_artifacts.RestoreError as exc:
            # State is already back; a code fault is DISCLOSED, not hidden.
            logger.error(
                "apply_executor: rollback code restore PARTIAL for %s (state restored): %s",
                pid,
                exc,
            )
            code_result = {"restored": [], "skipped": [], "wiped": 0, "error": str(exc)}
            code_partial = True

        # -- 7) Mark the artifact consumed (first restoration wins) ------------------
        try:
            await rollback_artifacts.mark_rolled_back(
                artifact_id, actor_uid=str(actor_uid or "") or None, adapter=adapter
            )
        except Exception as exc:  # noqa: BLE001 - the restore HAPPENED; bookkeeping degrades
            logger.warning(
                "apply_executor: marking artifact %s consumed failed: %s", artifact_id, exc
            )

        # -- 8) Guarded status flip + audit -------------------------------------------
        await _query(
            adapter,
            _MARK_ROLLED_BACK_SQL,
            {"id": pid, "now": _naive_utc_now()},
            write=True,
        )
        fresh = await _load_proposal(adapter, pid)
        confirmed = str((fresh or {}).get("status") or "") == "rolled_back"
        if not confirmed:
            logger.warning(
                "apply_executor: guarded rolled_back UPDATE missed for %s; not overwriting", pid
            )
        audited = await _write_audit(
            adapter,
            user_id=str(actor_uid or DEFAULT_ACTOR),
            action=ACTION_ROLLED_BACK,
            resource_type="remediation_proposal",
            resource_id=pid,
            details={
                "project_id": project_id,
                "workspace_id": workspace_id,
                "artifact_id": artifact_id,
                "safety_backup_id": safety_backup_id,
                "partial": code_partial,
            },
        )
        return {
            "proposal_id": pid,
            "status": "rolled_back",
            "artifact_id": artifact_id,
            "safety_backup_id": safety_backup_id,
            "state": state_result,
            "code": code_result,
            "partial": code_partial,
            "status_confirmed": confirmed,
            "audit_ok": audited,
        }
    except Exception as exc:  # noqa: BLE001 - containment doctrine, verbatim
        logger.exception("apply_executor: rollback crashed for %s", pid)
        return {"proposal_id": pid, "status": "failed", "error": str(exc)}
