# SPDX-License-Identifier: MPL-2.0
"""Stage-fix AI loop backend (kanban card T7, t_4126b4f2).

``POST /api/tofu/{session_id}/stage-fixes`` - the synchronous half of the
failed-stage fix loop: takes (tool, stage, trimmed error log, file path +
content sha256), reads the file SERVER-SIDE from the sandbox (the client's
content is never trusted for the diff base), audits a
``remediation_proposals`` row BEFORE any LLM spend, calls the stage-fix agent
and returns HUNKS-ONLY unified diffs each bound to ``base_sha`` (the sha256 of
the exact content version the hunks were drafted against) so T8's accept flow
can bind acceptance to it.

WHY THE ROUTE LIVES ON ITS OWN ROUTER (decision D2)
---------------------------------------------------
routers/tofu.py's ``POST /{session_id}/{stage}`` is a single-segment catch-all
that would swallow ``stage-fixes`` as a *stage name* (-> 400 "Unknown stage")
if the tofu router matched first. app_factory.py therefore mounts THIS router
immediately BEFORE ``tofu_router``; requests to real stages fall through
untouched (literal path mismatch), so the order is safe both ways.

Guard order is a verbatim echo of the tofu stage-handler chain (routers/
tofu.py::run_tofu_stage), reusing its helpers by module attribute (single
source of truth): identifier validation -> tool+stage vocabulary -> rate
limit -> payload ceiling -> session ownership -> attempt cap -> stale-content
guard -> audit insert -> agent call. Structured refusals only, never prose.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from middleware.auth_middleware import verify_access_token
from middleware.rate_limiting import RateLimiter
from utils.workspace_security import validate_path

# F8.4 ability floor: drafting a fix is part of the stage lane - same dependency
# the stage-run endpoints use (D6); no new ability key invented.
from routers.abilities import require_ability

# Guard-chain helpers come from routers.tofu via MODULE ATTRIBUTE (single
# source of truth): _check_session_id, _enforce_rate_limit, _authorize_session,
# MAX_PAYLOAD_BYTES and VALID_COMMANDS stay owned by one module.
from routers import tofu as tofu_mod

# Audit conventions (structured refusals, SQL runner, INSERT statement shape)
# come from routers.remediation the same way.
from routers import remediation as remediation_mod

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/tofu", tags=["Tofu Stages"])

#: Tighter than stage runs: every call spends inference budget (card T7 plan).
stage_fix_limiter = RateLimiter(default_limit=6, default_window=60)


class StageFixRequest(BaseModel):
    """Body contract (D1): tool+stage in the body, ONE endpoint for both tools.

    Deliberately carries NO file content - the diff base is the server-read
    sandbox file at ``file_path`` (D5); ``content_sha256`` is the version the
    client last saw and the staleness probe.
    """

    tool: str = Field(..., description="'tofu' or 'cm'")
    stage: str = Field(..., min_length=1, max_length=64)
    error_log: str = Field(default="", description="Stage stderr tail (trimmed server-side).")
    file_path: str = Field(..., min_length=1, max_length=512)
    content_sha256: str = Field(..., min_length=1, max_length=128)
    attempt: int = Field(default=1, description="1-based attempt counter; cap enforced here.")


# ---------------------------------------------------------------------------
# Injectable seams (tests stub these; production resolves the real thing)
# ---------------------------------------------------------------------------


def get_stage_fix_workspace(session_id: str) -> Path:
    """Session sandbox root - the SAME resolution the tofu stage endpoint uses."""
    return Path(tofu_mod.get_runner().workspace_root) / session_id


async def get_stage_fix_adapter() -> Optional[Any]:
    """Injectable DB seam (mirrors routers.remediation.get_remediation_adapter)."""
    return await remediation_mod.get_remediation_adapter()


async def call_stage_fix_agent(request_payload: Dict[str, Any]) -> Any:
    """Agent-call indirection (lazy import keeps app boot free of agent imports).

    Mirrors the remediation.py:665 precedent: the agent module is imported at
    CALL time so importing this router never drags in the LLM stack.
    """
    from services.stage_fix_agent import generate_stage_fix

    return await generate_stage_fix(request_payload)


# ---------------------------------------------------------------------------
# Statement shapes (audit row lives in remediation_proposals - no migration)
# ---------------------------------------------------------------------------

_UPDATE_DRAFT_OK_SQL = (
    "UPDATE remediation_proposals SET diff_unified = %(diff_unified)s, "
    "draft_error = NULL, updated_at = %(updated_at)s WHERE id = %(proposal_id)s"
)

_UPDATE_DRAFT_ERROR_SQL = (
    "UPDATE remediation_proposals SET draft_error = %(draft_error)s, "
    "updated_at = %(updated_at)s WHERE id = %(proposal_id)s"
)


def _http(status_code: int, code: str, message: str, extra: Optional[Dict[str, Any]] = None):
    """Structured refusal - routers.remediation._http's shape, locally aliased."""
    return remediation_mod._http(status_code, code, message, extra)


# ---------------------------------------------------------------------------
# Endpoint
# ---------------------------------------------------------------------------


@router.post(
    "/{session_id}/stage-fixes",
    dependencies=[Depends(require_ability("tofu:stage"))],
)
async def create_stage_fix(
    session_id: str,
    request: Request,
    payload: StageFixRequest,
    user: dict = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_stage_fix_adapter),
) -> Dict[str, Any]:
    """Draft hunks-only fix proposals for a failed stage (synchronous).

    ``hunks: []`` is a legitimate success ("the model proposed no change" -
    the frontend says so honestly); partial or malformed model output NEVER
    yields hunks - it is a structured 502 and the reason lands in the row's
    ``draft_error``. The audit row is inserted BEFORE the LLM call ("the row
    is the durable fact" doctrine); the attempt cap is refused BEFORE any LLM
    spend so a runaway retry loop can never burn inference budget.
    """
    # Lazy imports: keep boot free of agent/catalog imports (remediation.py:665).
    from services import cm_stages
    from services import state_backend
    from services.stage_fix_agent import (
        MAX_FIX_ATTEMPTS,
        PROPOSAL_KIND_STAGE_FIX,
        STAGE_FIX_AGENT,
        StageFixDraftError,
    )

    # Ordering matters (same doctrine as run_tofu_stage): identifier validation
    # precedes quota accounting so hostile ids never burn rate-limit budget.
    tofu_mod._check_session_id(session_id)

    # Tool+stage vocabulary (D1): one guard chain dispatches both tools.
    tool = str(payload.tool or "").strip().lower()
    stage = str(payload.stage or "").strip()
    if tool == "tofu":
        if stage not in tofu_mod.VALID_COMMANDS:
            raise _http(
                400,
                "UNKNOWN_STAGE",
                f"Unknown tofu stage '{stage}'; valid: {sorted(tofu_mod.VALID_COMMANDS)}",
                {"valid_stages": sorted(tofu_mod.VALID_COMMANDS)},
            )
    elif tool == "cm":
        if stage not in cm_stages.VALID_CM_STAGES:
            raise _http(
                400,
                "UNKNOWN_STAGE",
                f"Unknown cm stage '{stage}'; valid: {sorted(cm_stages.VALID_CM_STAGES)}",
                {"valid_stages": sorted(cm_stages.VALID_CM_STAGES)},
            )
    else:
        raise _http(
            400,
            "UNKNOWN_STAGE",
            f"Unknown tool '{payload.tool}'; valid: ['cm', 'tofu']",
        )

    tofu_mod._enforce_rate_limit(request, stage_fix_limiter, "stage_fix")
    content_length = request.headers.get("Content-Length")
    if content_length and int(content_length) > tofu_mod.MAX_PAYLOAD_BYTES:
        raise HTTPException(status_code=413, detail="Payload too large")

    await tofu_mod._authorize_session(session_id, user)

    # Attempt cap: refused BEFORE any LLM spend. T8 renders the hand-back state
    # from STAGE_FIX_ATTEMPT_CAP_EXCEEDED with the structured counts.
    attempt = int(payload.attempt)
    if attempt < 1:
        raise _http(
            422,
            "INVALID_ATTEMPT",
            f"'attempt' must be >= 1 (got {attempt}).",
            {"attempt": attempt},
        )
    if attempt > MAX_FIX_ATTEMPTS:
        raise _http(
            409,
            "STAGE_FIX_ATTEMPT_CAP_EXCEEDED",
            f"Attempt cap reached: {MAX_FIX_ATTEMPTS} AI fix attempts per failed stage.",
            {"attempt": attempt, "max_attempts": MAX_FIX_ATTEMPTS},
        )

    # Server-read the offending file (D5): traversal-safe resolution under the
    # session workspace, exactly like read_sandbox_file. The sha256 computed
    # HERE is the binding every returned hunk carries as base_sha.
    workspace = get_stage_fix_workspace(session_id)
    rel = validate_path(payload.file_path)
    target = workspace / rel
    try:
        target.resolve().relative_to(Path(workspace).resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid path: {payload.file_path!r}")
    if not target.is_file():
        raise _http(
            404,
            "STAGE_FIX_FILE_NOT_FOUND",
            f"File '{payload.file_path}' does not exist in session '{session_id}'.",
            {"file_path": payload.file_path},
        )
    try:
        raw_bytes = target.read_bytes()
    except OSError as exc:
        raise _http(
            404,
            "STAGE_FIX_FILE_NOT_FOUND",
            f"File '{payload.file_path}' could not be read in session '{session_id}'.",
        ) from exc
    content = raw_bytes.decode("utf-8", errors="replace")
    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    expected_sha = str(payload.content_sha256 or "").strip().lower()
    if expected_sha != actual_sha:
        # Stale-context guard: the client is drafting against an older version.
        raise _http(
            409,
            "STAGE_FIX_STALE_CONTEXT",
            "The file changed since this attempt was drafted; refetch before fixing.",
            {"expected": expected_sha, "actual": actual_sha},
        )

    # Audit row BEFORE the LLM call (D4): the row is the durable fact. Project
    # comes from the session meta - the same resolution _authorize_session uses;
    # attribution beats anonymity, so an untagged session falls back to its id.
    if adapter is None:
        raise _http(
            503,
            "DATABASE_UNAVAILABLE",
            "No database adapter is connected; stage-fix proposals cannot be audited.",
        )
    meta = state_backend._read_session_meta(Path(workspace))
    project_id = str(meta.get("project_id") or "").strip() or session_id

    proposal_id = str(uuid.uuid4())
    stamp = datetime.now(timezone.utc)
    manifest = {
        "kind": PROPOSAL_KIND_STAGE_FIX,
        "session_id": session_id,
        "tool": tool,
        "stage": stage,
        "attempt": attempt,
        "file_path": payload.file_path,
        "content_sha256": actual_sha,
        "error_log_excerpt": str(payload.error_log or "")[:2000],
    }
    params: Dict[str, Any] = {
        "id": proposal_id,
        "project_id": project_id,
        "drift_event_id": None,
        # Lifecycle starts at 'drafted' (migration 023's CHECK agrees).
        "status": "drafted",
        # Everything the agent will fill stays NULL: an unfinished proposal must
        # LOOK unfinished rather than wear a convincing blank coat.
        "title": None,
        "summary": None,
        "reasoning": None,
        "expected_outcome": None,
        "diff_unified": None,
        "diff_files_json": None,
        "blast_radius_json": None,
        "context_manifest_json": json.dumps(manifest),
        "draft_error": None,
        "created_by_agent": STAGE_FIX_AGENT,
        "created_at": stamp,
        "updated_at": None,
        "requested_by": remediation_mod._user_id(user) or None,
        # P2a posture (mirrored): no drift class exists for stage fixes yet, so
        # the row is auto-INELIGIBLE for earned auto-approval.
        "class_key": None,
        "class_category": None,
    }
    try:
        await remediation_mod._query(adapter, remediation_mod._INSERT_PROPOSAL_SQL, params, write=True)
    except Exception as exc:  # noqa: BLE001 - persistence failure is an availability fact
        logger.error("failed to insert stage-fix proposal for %s: %s", session_id, exc)
        raise _http(
            500,
            "STAGE_FIX_PERSIST_FAILED",
            "Could not create the stage-fix proposal row.",
            {"persisted": False},
        ) from exc

    # The agent call (lazy-imported behind the module seam above).
    try:
        hunks = await call_stage_fix_agent(
            {
                "tool": tool,
                "stage": stage,
                "error_log": str(payload.error_log or ""),
                "file_path": payload.file_path,
                "content": content,
            }
        )
    except StageFixDraftError as exc:
        await _record_draft_error(adapter, proposal_id, str(exc))
        reason = str(getattr(exc, "reason", "") or "")
        if reason == "transport":
            raise _http(
                503,
                "STAGE_FIX_MODEL_UNAVAILABLE",
                f"The fix model could not be reached: {exc.detail or exc}",
                {"proposal_id": proposal_id},
            ) from exc
        raise _http(
            502,
            "STAGE_FIX_MODEL_OUTPUT_INVALID",
            f"The fix model returned output that failed validation: {exc.detail or exc}",
            {"proposal_id": proposal_id},
        ) from exc
    except Exception as exc:  # noqa: BLE001 - any other fault is one story too
        await _record_draft_error(
            adapter, proposal_id, f"draft_failed: {type(exc).__name__}: {exc}"
        )
        logger.error("stage-fix agent fault for %s: %s", session_id, exc)
        raise _http(
            503,
            "STAGE_FIX_MODEL_UNAVAILABLE",
            "The fix model could not produce a validated answer.",
            {"proposal_id": proposal_id},
        ) from exc

    # Success: store the joined hunk texts on the row (status stays 'drafted').
    diff_unified = "\n".join(str(h["hunk_text"]) for h in hunks) or None
    try:
        await remediation_mod._query(
            adapter,
            _UPDATE_DRAFT_OK_SQL,
            {"proposal_id": proposal_id, "diff_unified": diff_unified, "updated_at": datetime.now(timezone.utc)},
            write=True,
        )
    except Exception as exc:  # noqa: BLE001 - the hunks exist; say so, loudly
        logger.error(
            "stage-fix proposal %s drafted but diff_unified update failed: %s",
            proposal_id,
            exc,
        )

    logger.info(
        "stage fix drafted: session=%s tool=%s stage=%s attempt=%s file=%s sha=%s proposal=%s hunks=%s",
        session_id,
        tool,
        stage,
        attempt,
        payload.file_path,
        actual_sha[:12],
        proposal_id,
        len(hunks),
    )
    return {
        "hunks": [
            {"file": str(h["file"]), "hunk_text": str(h["hunk_text"]), "base_sha": actual_sha}
            for h in hunks
        ],
        "attempt": attempt,
        "max_attempts": MAX_FIX_ATTEMPTS,
        "proposal_id": proposal_id,
    }


async def _record_draft_error(adapter: Optional[Any], proposal_id: str, message: str) -> None:
    """Best-effort draft_error store - the refusal must reach the row, and a
    failing audit UPDATE must never mask the structured 5xx being raised."""
    try:
        await remediation_mod._query(
            adapter,
            _UPDATE_DRAFT_ERROR_SQL,
            {
                "proposal_id": proposal_id,
                "draft_error": message[:4000],
                "updated_at": datetime.now(timezone.utc),
            },
            write=True,
        )
    except Exception as exc:  # noqa: BLE001 - audit gap is logged, never fatal
        logger.warning("stage-fix draft_error update failed for %s: %s", proposal_id, exc)
