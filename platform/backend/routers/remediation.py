# SPDX-License-Identifier: MPL-2.0
"""Remediation proposal API (EVOLUTION-PLAN F7.3 - design steps 2-3 only).

Three verbs, and pointedly NOT the rest of the loop:

=========================================================================  ==========================
``POST /api/remediation/proposals``                                          Queue a draft (manager).
``GET  /api/remediation/proposals?status=&project=&limit=``                  The inbox (authenticated).
``GET  /api/remediation/proposals/{proposal_id}``                             One proposal in full.
=========================================================================  ==========================

WHAT F7.3 DOES NOT OWN (UPDATED BY F7.8/F7.9)
---------------------------------------------
``POST /api/remediation/proposals/{id}/rollback`` LANDED with kanban
t_a741618b (F7.9 family): it delegates to
:mod:`services.remediation.apply_executor`, which restores the newest unused
pre_apply triad captured before the proposal was applied - no stub, because
the artefacts now exist and every restore is SHA-256 verified.
Approving and rejecting LANDED with F7.8 — but they live in
:mod:`routers.approvals`, mounted underneath this router at the bottom of this
file, because the decision path drags in role checks, change windows, gate
verdicts, the audit ledger and the escalation hookup. An ``/approve`` endpoint
that flips a status without those would be the most dangerous no-op in the
platform; keeping them apart is what makes each reviewable. Likewise there is
no "gates" writer here - the gate checklist in the UI is filled by
``services/gates/result_store`` and read back through
``GET /proposals/{id}/approval-context``.

A DRAFTED ROW IS VISIBLY UNFINISHED
-----------------------------------
``POST`` inserts ``title``/``summary``/NULL diff columns and then queues
:func:`celery_worker.remediation_draft`. The row is a promise that a draft is
COMING, not a proposal that happened to be empty: pretending completion with
blank strings would render as "the agent considered this and suggested nothing",
which is a different - and false - statement. If the queue is unreachable the
endpoint answers 503 ``REMEDIATION_ENQUEUE_FAILED`` WHILE SAYING THE ROW EXISTS,
because silently deleting it would hide an audit-relevant event and silently
keeping it would strand an operator wondering why nothing ever arrived.

AUTHORIZATION AND ERRORS
------------------------
Mirrors :mod:`routers.monitoring` oath for oath: no adapter => 503
``DATABASE_UNAVAILABLE``; reads open to any authenticated caller (an inbox is not
a secret); writes demand owner/admin of the project, proven through the injected
adapter; refusals are structured codes (``PROJECT_REQUIRED``,
``REMEDIATION_MANAGER_REQUIRED``, ``INVALID_STATUS``, ``PROPOSAL_NOT_FOUND``,
``REMEDIATION_ENQUEUE_FAILED``), never prose to be regex-ed.

RESPONSE SHAPE IS A FROZEN CONTRACT
-----------------------------------
Views match ``platform/frontend/services/remediationService.ts`` field for
field. Fields the backend cannot populate yet (``gates``, ``rollback_plan``,
``change_windows``, ``emergency_roles``, ``impacted_resources``) are returned as
empty structures rather than omitted, so the UI never has to distinguish "none"
from "not implemented" - and ``null`` where the contract says null.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from middleware.auth_middleware import verify_access_token

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/remediation", tags=["remediation"])


#: Roles allowed to commission a draft (mirrors routers.monitoring / cm / budget).
MANAGER_ROLES = ("owner", "admin")

#: Closed lifecycle vocabulary. Identical to the CHECK in migration 023 and the
#: ``ProposalStatus`` union in remediationService.ts - three spellings of one
#: concept is already the maximum this platform can bear.
PROPOSAL_STATUSES = (
    "drafted",
    "gated",
    "rejected",
    "approved",
    "applied",
    "rolled_back",
    "expired",
)

#: Listing bounds. Clamped rather than rejected: a dashboard asking for 5000 rows
#: wants "as many as you have", not a 422.
DEFAULT_LIMIT = 50
MIN_LIMIT = 1
MAX_LIMIT = 100

#: Who drafted the row. Recorded per-row (not globally) so a future second agent
#: can be distinguished in the audit trail without a migration.
DEFAULT_AGENT = "remediation-agent"


# ---------------------------------------------------------------------------
# Adapter plumbing (lazy + duck-typed, exactly like routers.monitoring)
# ---------------------------------------------------------------------------


def _current_adapter() -> Optional[Any]:
    """Live DB adapter, or ``None`` when this process has no database."""
    try:
        from app_factory import db_provider
    except Exception as exc:  # noqa: BLE001 - import-time failures are absence
        logger.debug("remediation: app_factory/db_provider unavailable: %s", exc)
        return None

    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        return None
    if not any(hasattr(adapter, verb) for verb in ("execute_query", "execute_command")):
        return None
    return adapter


async def get_remediation_adapter() -> Optional[Any]:
    """Injectable DB seam (override in tests so nothing touches a socket)."""
    return _current_adapter()


# ---------------------------------------------------------------------------
# Error helpers
# ---------------------------------------------------------------------------


def _rejected(message: str, code: str, extra: Optional[Dict[str, Any]] = None) -> HTTPException:
    """Structured 422 - the shape every consumer of this API already parses."""
    detail: Dict[str, Any] = {"error": "VALIDATION_ERROR", "message": message, "code": code}
    if extra:
        detail.update(extra)
    return HTTPException(status_code=422, detail=detail)


def _http(
    status_code: int,
    code: str,
    message: str,
    extra: Optional[Dict[str, Any]] = None,
) -> HTTPException:
    """Structured refusal. ``extra`` carries machine-readable context (an id to
    retry with, the offending value) so clients never have to scrape prose."""
    detail: Dict[str, Any] = {"error": code, "message": message, "code": code}
    if extra:
        detail.update(extra)
    return HTTPException(status_code=status_code, detail=detail)


def _requires_database() -> HTTPException:
    """Rule 1: without a store there is nothing to promise - not even a queue."""
    return _http(
        503,
        "DATABASE_UNAVAILABLE",
        "No database adapter is connected; remediation proposals cannot be listed "
        "or commissioned.",
    )


def _user_id(user: Optional[Dict[str, Any]]) -> str:
    return str((user or {}).get("uid") or (user or {}).get("sub") or "")


# ---------------------------------------------------------------------------
# Authorisation (commissioning a draft only - reads stay open to authenticated)
# ---------------------------------------------------------------------------


async def _require_remediation_manager(project_id: str, user: Dict[str, Any], adapter: Any) -> None:
    """403 unless the caller owns the project or holds owner/admin on it.

    Verbatim adaptation of :func:`routers.monitoring._require_monitoring_manager`:
    ownership probe first, team roster second, both through the INJECTED adapter so
    this module keeps its zero-driver-import guarantee. Commissioning a draft costs
    inference budget on a local model and eventually leads to an apply, so it sits
    behind the same bar as changing a monitoring schedule.
    """
    uid = _user_id(user)
    try:
        getter = getattr(adapter, "get_project", None)
        if getter is not None:
            project = await getter(uid, project_id)
            if project:
                return
    except Exception as exc:  # noqa: BLE001 - fall through to the roster check
        logger.debug("remediation RBAC ownership probe failed for %s: %s", project_id, exc)
    try:
        lister = getattr(adapter, "list_team_members", None)
        if lister is not None:
            members: List[Dict[str, Any]] = list(await lister(uid, project_id)) or []
            email = str((user or {}).get("email") or "").lower()
            for member in members:
                if not isinstance(member, dict):
                    continue
                if str(member.get("role") or "").lower() not in MANAGER_ROLES:
                    continue
                if str(member.get("user_id") or member.get("userId") or "") == uid:
                    return
                if email and str(member.get("email") or "").lower() == email:
                    return
    except Exception as exc:  # noqa: BLE001
        logger.debug("remediation RBAC roster probe failed for %s: %s", project_id, exc)

    raise _http(
        403,
        "REMEDIATION_MANAGER_REQUIRED",
        "Only project owners and admins can commission remediation proposals.",
    )


# ---------------------------------------------------------------------------
# Statement shapes (column-explicit so positional driver rows stay readable)
# ---------------------------------------------------------------------------

_PROPOSAL_COLUMNS = (
    "id",
    "project_id",
    "drift_event_id",
    "status",
    "title",
    "summary",
    "reasoning",
    "expected_outcome",
    "diff_unified",
    "diff_files_json",
    "blast_radius_json",
    "context_manifest_json",
    "draft_error",
    "created_by_agent",
    "created_at",
    "updated_at",
    "approved_by",
    "approved_at",
    "window_ok",
    # F7.8 (migration 029): WHO commissioned the draft — the lineage the
    # approver!=author rule reads. Deliberately NOT in _proposal_view: the
    # frontend contract is frozen and routers/approvals.py serves it there.
    "requested_by",
)

_SELECT_COLUMNS_SQL = "SELECT " + ", ".join(_PROPOSAL_COLUMNS) + " FROM remediation_proposals"

_FIND_PROPOSAL_SQL = _SELECT_COLUMNS_SQL + " WHERE id = %(proposal_id)s"

_INSERT_PROPOSAL_SQL = (
    "INSERT INTO remediation_proposals (id, project_id, drift_event_id, status, "
    "title, summary, reasoning, expected_outcome, diff_unified, diff_files_json, "
    "blast_radius_json, context_manifest_json, draft_error, created_by_agent, "
    "created_at, updated_at, requested_by, class_key, class_category) "
    "VALUES (%(id)s, %(project_id)s, %(drift_event_id)s, %(status)s, %(title)s, "
    "%(summary)s, %(reasoning)s, %(expected_outcome)s, %(diff_unified)s, "
    "%(diff_files_json)s, %(blast_radius_json)s, %(context_manifest_json)s, "
    "%(draft_error)s, %(created_by_agent)s, %(created_at)s, %(updated_at)s, "
    "%(requested_by)s, %(class_key)s, %(class_category)s)"
)


# ---------------------------------------------------------------------------
# Cell / row shaping
# ---------------------------------------------------------------------------


def _json_safe(value: Any) -> Any:
    """Make a DB cell JSON-serialisable without lying about its type."""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", "replace")
    return value


def _timestamp(value: Any) -> Optional[str]:
    """Defensive ISO coercion: drivers hand back datetimes, strings and ints."""
    if value in (None, ""):
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def _decoded_list(value: Any) -> List[Any]:
    """Parse a JSON ARRAY column, degrading to ``[]`` on anything unusable.

    Empty is the honest floor here: the frontend contract types these fields as
    arrays, and a malformed cell is a storage problem to investigate, not a reason
    to 500 an inbox.
    """
    decoded = _decode_json(value)
    return decoded if isinstance(decoded, list) else []


def _decoded_object(value: Any) -> Optional[Dict[str, Any]]:
    """Parse a JSON OBJECT column, degrading to ``None`` (contract: nullable)."""
    decoded = _decode_json(value)
    return decoded if isinstance(decoded, dict) else None


def _decode_json(value: Any) -> Any:
    if value in (None, ""):
        return None
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            logger.warning("remediation proposal JSON cell is not parsable")
            return None
    return None


def _row_as_dict(row: Any) -> Dict[str, Any]:
    """Map one driver row onto :data:`_PROPOSAL_COLUMNS`, whatever its shape.

    Same tolerance as :func:`routers.monitoring._row_as_dict`, widened for the row
    types this platform actually meets: mappings, SQLAlchemy ``Row`` (``_mapping``),
    sqlite3 ``Row`` (``keys()``) and positional tuples. A short row yields ``None``
    cells rather than an IndexError.
    """
    if row is None:
        return {column: None for column in _PROPOSAL_COLUMNS}
    if isinstance(row, dict):
        return {column: row.get(column) for column in _PROPOSAL_COLUMNS}
    mapping = getattr(row, "_mapping", None)
    if isinstance(mapping, dict) or callable(getattr(mapping, "get", None)):
        return {column: mapping.get(column) for column in _PROPOSAL_COLUMNS}
    keys = getattr(row, "keys", None)
    if callable(keys):
        try:
            as_dict = {str(key): row[key] for key in keys()}
            return {column: as_dict.get(column) for column in _PROPOSAL_COLUMNS}
        except Exception:  # noqa: BLE001 - fall through to positional handling
            pass
    if isinstance(row, (list, tuple)):
        return {
            column: (row[position] if position < len(row) else None)
            for position, column in enumerate(_PROPOSAL_COLUMNS)
        }
    return {column: None for column in _PROPOSAL_COLUMNS}


def _proposal_view(row: Any, *, detail: bool = False) -> Dict[str, Any]:
    """Exactly the ``RemediationProposal`` contract, plus detail-only extras.

    Placeholder structures for the fields F7.4-F7.9 will fill are returned EMPTY
    rather than omitted: the UI must not have to guess whether a missing key means
    "no gates ran" or "this backend predates gates". Titles and summaries are
    coerced to strings (the contract types them non-null) while genuinely
    nullable fields keep their ``None``.
    """
    record = _row_as_dict(row)
    view: Dict[str, Any] = {
        "id": str(record.get("id") or ""),
        "project_id": str(record.get("project_id") or ""),
        "drift_event_id": record.get("drift_event_id"),
        "status": str(record.get("status") or "drafted"),
        "title": str(record.get("title") or ""),
        "summary": str(record.get("summary") or ""),
        "diff_files": _decoded_list(record.get("diff_files_json")),
        # F7.5's classifier has not run: an empty list means "no resource-level
        # classification", which is TRUE today and will not change shape later.
        "impacted_resources": [],
        "gates": [],
        "blast_radius": _decoded_object(record.get("blast_radius_json")),
        "rollback_plan": None,
        "change_windows": None,
        "emergency_roles": [],
        "created_by_agent": str(record.get("created_by_agent") or DEFAULT_AGENT),
        "created_at": _timestamp(record.get("created_at")) or "",
        "approved_by": record.get("approved_by"),
        "approved_at": _timestamp(record.get("approved_at")),
        "window_ok": record.get("window_ok"),
    }
    if detail:
        # Single-get extras: the heavy columns nobody wants in a list payload.
        view["expected_outcome"] = record.get("expected_outcome")
        view["diff_unified"] = record.get("diff_unified")
        view["reasoning"] = record.get("reasoning")
        view["context_manifest"] = _decoded_object(record.get("context_manifest_json"))
        view["draft_error"] = record.get("draft_error")
        view["updated_at"] = _timestamp(record.get("updated_at"))
    return view


# ---------------------------------------------------------------------------
# Data-access helpers
# ---------------------------------------------------------------------------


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


def _rows(result: Any) -> List[Any]:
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


def _clamp_limit(value: Any) -> int:
    """Clamp a requested page size into 1..100 (never reject, never overflow)."""
    try:
        requested = int(value)
    except (TypeError, ValueError):
        return DEFAULT_LIMIT
    return max(MIN_LIMIT, min(requested, MAX_LIMIT))


def _validate_status(status: Optional[str]) -> Optional[str]:
    """Reject a status outside the closed vocabulary (rule 4 of the house oath)."""
    if status in (None, ""):
        return None
    candidate = str(status).strip()
    if candidate not in PROPOSAL_STATUSES:
        raise _rejected(
            f"Unknown proposal status '{candidate}'. Known statuses: "
            f"{', '.join(PROPOSAL_STATUSES)}.",
            "INVALID_STATUS",
            {"unknown_status": candidate, "known_statuses": list(PROPOSAL_STATUSES)},
        )
    return candidate


# ---------------------------------------------------------------------------
# Request model
# ---------------------------------------------------------------------------


class CreateProposalRequest(BaseModel):
    """Commission a remediation draft for a project.

    ``trigger`` and ``notes`` are accepted because the Drift Inbox will send them,
    but F7.3's table has NO column to preserve them: they are acknowledged here
    and not forwarded, because paraphrasing an operator's note into a field the
    agent then cites as evidence would be fabrication. They land properly with the
    F7.8 audit hook.
    """

    project_id: str = Field(..., description="Project the proposal targets.")
    drift_event_id: Optional[str] = Field(
        default=None,
        description="Drift event that triggered this (soft reference; F2.5 owns the table).",
    )
    trigger: Optional[str] = Field(default=None, description="Free-text trigger description.")
    notes: Optional[str] = Field(default=None, description="Operator notes for the reviewer.")
    # F7.10: OPTIONAL drift class this proposal addresses (e.g. 'tag-drift').
    # When it matches a LIVE whitelist entry, the category is snapshotted and
    # the proposal becomes a candidate for the autonomy engine's earned
    # auto-approval (level >= 2). Unlisted/unknown classes classify as NULL
    # category and stay auto-INELIGIBLE — the engine never guesses.
    class_key: Optional[str] = Field(
        default=None, description="Drift/violation class key for whitelist matching."
    )


class SecurityFindingIn(BaseModel):
    """One normalised scanner finding - exactly ``Finding.to_dict()`` shape
    (services/gates/session_scan.py), so the P1a scan output posts verbatim."""

    scanner: str = Field(..., description="Scanner id, e.g. 'trivy' or 'checkov'.")
    check_id: str = Field(..., description="Scanner check id, e.g. 'AWS-0026'.")
    severity: str = Field(..., description="Upper-case severity, e.g. 'HIGH'.")
    file: Optional[str] = Field(default=None, description="Workspace-relative path.")
    line: Optional[int] = Field(default=None, description="Line number when reported.")
    message: str = Field(..., description="The scanner's finding message.")


class SecurityFileIn(BaseModel):
    """Current content of one workspace file the fix may patch."""

    path: str = Field(..., description="Workspace-relative path.")
    content: str = Field(..., description="Current file content.")


class CreateSecurityFixProposalRequest(BaseModel):
    """Commission a security-fix draft: findings + the files to fix them in.

    A DEDICATED request shape on purpose: ``CreateProposalRequest`` is a frozen
    frontend contract keyed to drift events; bolting findings/files onto it would
    poison both shapes. The kind rides in ``context_manifest_json`` (no
    migration) alongside ``created_by_agent = 'security-fix-agent'``.
    """

    project_id: str = Field(..., description="Project the proposal targets.")
    source_session_id: Optional[str] = Field(
        default=None, description="Soft reference to the scanned tofu session."
    )
    findings: List[SecurityFindingIn] = Field(..., description="Scanner findings to remediate.")
    files: List[SecurityFileIn] = Field(..., description="Current file contents.")


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post("/proposals", status_code=201)
async def create_proposal(
    body: CreateProposalRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_remediation_adapter),
) -> Dict[str, Any]:
    """Queue a remediation draft (owner/admin only) and answer 201 with the row.

    Ordering matters: authorization BEFORE mutation (a caller without standing
    learns nothing), insertion BEFORE enqueue (the row is the durable fact; the
    queue is a hint). If the enqueue fails the row stays and the response says so
    loudly, handing back the id so an operator can retry deliberately instead of
    discovering a silent no-op.
    """
    pid = str(body.project_id or "").strip()
    if not pid:
        raise _rejected("'project_id' is required.", "PROJECT_REQUIRED")
    if adapter is None:
        raise _requires_database()
    await _require_remediation_manager(pid, user or {}, adapter)

    proposal_id = str(uuid.uuid4())
    stamp = datetime.now(timezone.utc)
    params: Dict[str, Any] = {
        "id": proposal_id,
        "project_id": pid,
        "drift_event_id": (str(body.drift_event_id).strip() or None) if body.drift_event_id else None,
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
        "context_manifest_json": None,
        "draft_error": None,
        "created_by_agent": DEFAULT_AGENT,
        "created_at": stamp,
        "updated_at": None,
        # F7.8 lineage: WHO commissioned this draft. The approval flow
        # (routers/approvals.py) enforces approver != requester against this;
        # storing it at birth is the only honest moment to know.
        "requested_by": _user_id(user) or None,
        # F7.10: optional drift class + the whitelist category snapshotted at
        # birth (NULL when unlisted — the autonomy engine fails closed on
        # unclassified proposals). Lookup failure must NOT spoil creation.
        "class_key": None,
        "class_category": None,
    }

    raw_class_key = str(body.class_key).strip() if body.class_key else ""
    if raw_class_key:
        try:
            from services.remediation import autonomy as autonomy_engine

            params["class_key"] = autonomy_engine.normalize_class_key(raw_class_key)
            entry = await autonomy_engine.find_whitelist_entry(adapter, pid, params["class_key"])
            if entry and entry.get("category"):
                params["class_category"] = str(entry["category"]).lower()
        except Exception as exc:  # noqa: BLE001 - classification is additive, never load-bearing
            logger.warning("class_key intake degraded for project %s: %s", pid, exc)
            params["class_key"] = None
            params["class_category"] = None

    try:
        await _query(adapter, _INSERT_PROPOSAL_SQL, params, write=True)
    except Exception as exc:  # noqa: BLE001 - persistence failure is an availability fact
        logger.error("failed to insert remediation proposal for %s: %s", pid, exc)
        raise _http(500, "REMEDIATION_PERSIST_FAILED", "Could not create the remediation proposal.") from exc

    # Re-read so the reply describes STORAGE rather than our intentions (the same
    # rule monitoring.py swears by); fall back to echoing the insert when a driver
    # offers no RETURNING support.
    stored = _rows(await _query(adapter, _FIND_PROPOSAL_SQL, {"proposal_id": proposal_id}))
    item = _proposal_view(stored[0] if stored else params, detail=True)

    try:
        import celery_worker  # lazy: importing this router must not need a broker

        celery_worker.remediation_draft.delay(proposal_id)
    except Exception as exc:  # noqa: BLE001 - the row exists; say so, honestly
        logger.error(
            "remediation proposal %s persisted but could not be queued: %s", proposal_id, exc
        )
        raise _http(
            503,
            "REMEDIATION_ENQUEUE_FAILED",
            f"Proposal {proposal_id} was saved but drafting was NOT queued "
            f"(broker unreachable: {type(exc).__name__}). Retry drafting for this id.",
            # The id is the actionable half of this failure: an operator (or a
            # future retry endpoint) needs it to re-queue WITHOUT duplicating the
            # row, which is why it is structured and not merely mentioned.
            {"proposal_id": proposal_id, "persisted": True},
        ) from exc

    # T4: ring the project's bell for the commission. Best effort BY DESIGN -
    # the row exists and the queue accepted it, so a dead notifier must not
    # retroactively fail the 201. The 503 path ABOVE emits NOTHING by contrast:
    # an unqueued draft must not announce itself as commissioned.
    try:
        from db.tenant_scope import lookup_org_for_project
        from services.drift.notifier import emit_proposal_notification

        org_id = await lookup_org_for_project(adapter, pid)
        await emit_proposal_notification(
            adapter,
            project_id=pid,
            proposal_id=proposal_id,
            drift_event_id=params["drift_event_id"],
            workspace_id=None,
            org_id=org_id,
        )
    except Exception as exc:  # noqa: BLE001 - a courtesy never fails the commission
        logger.warning(
            "proposal_created notification failed for %s: %s", proposal_id, exc
        )

    logger.info("remediation draft queued for project %s as %s", pid, proposal_id)
    return {"item": item}


@router.post("/proposals/security-fixes", status_code=201)
async def create_security_fix_proposal(
    body: CreateSecurityFixProposalRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_remediation_adapter),
) -> Dict[str, Any]:
    """Queue a SECURITY-FIXES draft (owner/admin only) and answer 201 with the row.

    Ordering doctrine copied from :func:`create_proposal` beat for beat:
    authorization BEFORE mutation, insertion BEFORE enqueue. The intake payload
    (findings + file contents) rides in the existing ``context_manifest_json``
    column and the row carries ``created_by_agent = 'security-fix-agent'``, so
    the SAME celery task can branch on the kind without a migration. Request-time
    faults are structured 422 codes; generation-time refusals (e.g. the model
    trying to suppress instead of fix) land in ``draft_error`` asynchronously -
    drafting is not synchronous here, and cannot be.
    """
    from agents.security_fix_agent import (  # lazy: keep app boot free of agent imports
        MAX_CONTENT_BYTES,
        PROPOSAL_KIND_SECURITY_FIXES,
        SECURITY_FIX_AGENT,
    )

    pid = str(body.project_id or "").strip()
    if not pid:
        raise _rejected("'project_id' is required.", "PROJECT_REQUIRED")
    if adapter is None:
        raise _requires_database()
    await _require_remediation_manager(pid, user or {}, adapter)

    findings = [finding.model_dump() for finding in body.findings]
    if not findings:
        raise _rejected(
            "'findings' must contain at least one scanner finding.",
            "SECURITY_FINDINGS_REQUIRED",
        )
    file_entries = [{"path": f.path.strip(), "content": f.content} for f in body.files]
    if not file_entries:
        raise _rejected(
            "'files' must contain at least one file with its current content.",
            "SECURITY_FILES_REQUIRED",
        )

    seen_paths: set = set()
    for entry in file_entries:
        path = entry["path"]
        if path in seen_paths:
            raise _rejected(
                f"Duplicate file path '{path}' in 'files'.",
                "SECURITY_DUPLICATE_FILE_PATH",
                {"path": path},
            )
        seen_paths.add(path)

    missing_files: List[str] = []
    for finding in findings:
        ref = str(finding.get("file") or "").strip()
        if ref and ref not in seen_paths and ref not in missing_files:
            missing_files.append(ref)
    if missing_files:
        raise _rejected(
            "A finding references file(s) absent from 'files': "
            + ", ".join(missing_files)
            + ".",
            "SECURITY_FILES_MISSING",
            {"missing_files": missing_files},
        )

    total_bytes = sum(len(str(entry["content"]).encode("utf-8")) for entry in file_entries)
    if total_bytes > MAX_CONTENT_BYTES:
        raise _rejected(
            f"Combined file content exceeds {MAX_CONTENT_BYTES} bytes.",
            "SECURITY_FIXES_PAYLOAD_TOO_LARGE",
            {"limit_bytes": MAX_CONTENT_BYTES},
        )

    proposal_id = str(uuid.uuid4())
    stamp = datetime.now(timezone.utc)
    manifest = {
        "kind": PROPOSAL_KIND_SECURITY_FIXES,
        "source_session_id": (str(body.source_session_id).strip() or None)
        if body.source_session_id
        else None,
        "findings": findings,
        "files": file_entries,
    }
    params: Dict[str, Any] = {
        "id": proposal_id,
        "project_id": pid,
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
        "created_by_agent": SECURITY_FIX_AGENT,
        "created_at": stamp,
        "updated_at": None,
        "requested_by": _user_id(user) or None,
        # P2a posture: no drift class exists for security fixes yet, so the row
        # is auto-INELIGIBLE for earned auto-approval (class_key/class_category
        # stay NULL; the autonomy engine fails closed on unclassified rows).
        "class_key": None,
        "class_category": None,
    }

    try:
        await _query(adapter, _INSERT_PROPOSAL_SQL, params, write=True)
    except Exception as exc:  # noqa: BLE001 - persistence failure is an availability fact
        logger.error("failed to insert security-fix proposal for %s: %s", pid, exc)
        raise _http(500, "REMEDIATION_PERSIST_FAILED", "Could not create the remediation proposal.") from exc

    # Re-read so the reply describes STORAGE rather than our intentions (the same
    # rule create_proposal swears by); fall back to echoing the insert when a
    # driver offers no RETURNING support.
    stored = _rows(await _query(adapter, _FIND_PROPOSAL_SQL, {"proposal_id": proposal_id}))
    item = _proposal_view(stored[0] if stored else params, detail=True)

    try:
        import celery_worker  # lazy: importing this router must not need a broker

        celery_worker.remediation_draft.delay(proposal_id)
    except Exception as exc:  # noqa: BLE001 - the row exists; say so, honestly
        logger.error(
            "security-fix proposal %s persisted but could not be queued: %s", proposal_id, exc
        )
        raise _http(
            503,
            "REMEDIATION_ENQUEUE_FAILED",
            f"Proposal {proposal_id} was saved but drafting was NOT queued "
            f"(broker unreachable: {type(exc).__name__}). Retry drafting for this id.",
            {"proposal_id": proposal_id, "persisted": True},
        ) from exc

    # Q8: ring the project's bell for the commission. Best effort BY DESIGN -
    # mirrors create_proposal exactly: the row exists and the queue accepted it,
    # so a dead notifier must not retroactively fail the 201.
    try:
        from db.tenant_scope import lookup_org_for_project
        from services.drift.notifier import emit_proposal_notification

        org_id = await lookup_org_for_project(adapter, pid)
        await emit_proposal_notification(
            adapter,
            project_id=pid,
            proposal_id=proposal_id,
            drift_event_id=None,
            workspace_id=None,
            org_id=org_id,
        )
    except Exception as exc:  # noqa: BLE001 - a courtesy never fails the commission
        logger.warning(
            "security_fix proposal_created notification failed for %s: %s", proposal_id, exc
        )

    logger.info("security-fix draft queued for project %s as %s", pid, proposal_id)
    return {"item": item}


@router.get("/proposals")
async def list_proposals(
    status: Optional[str] = Query(default=None, description="Filter by lifecycle status."),
    project: Optional[str] = Query(default=None, description="Restrict to one project."),
    limit: int = Query(default=DEFAULT_LIMIT, description="Page size (clamped 1..100)."),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_remediation_adapter),
) -> Dict[str, Any]:
    """The proposal inbox (any authenticated caller), newest first.

    Filters are validated rather than passed through: an unknown status would
    otherwise return an empty list that reads as "nothing pending" when the truth
    is "you asked for a state that does not exist".
    """
    if adapter is None:
        raise _requires_database()

    wanted_status = _validate_status(status)
    page_size = _clamp_limit(limit)

    conditions: List[str] = []
    params: Dict[str, Any] = {"limit": page_size}
    project_filter = str(project or "").strip()
    if project_filter:
        conditions.append("project_id = %(project_id)s")
        params["project_id"] = project_filter
    if wanted_status:
        conditions.append("status = %(status)s")
        params["status"] = wanted_status
    where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
    sql = f"{_SELECT_COLUMNS_SQL}{where} ORDER BY created_at DESC LIMIT %(limit)s"

    try:
        rows = _rows(await _query(adapter, sql, params))
    except Exception as exc:  # noqa: BLE001 - a missing table is not a 500 to hide
        logger.error("failed to list remediation proposals: %s", exc)
        raise _http(500, "REMEDIATION_QUERY_FAILED", "Could not read remediation proposals.") from exc

    return {"items": [_proposal_view(row) for row in rows]}


@router.get("/proposals/{proposal_id}")
async def get_proposal(
    proposal_id: str,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_remediation_adapter),
) -> Dict[str, Any]:
    """One proposal in full - the payload the Proposal Card renders.

    Returned BARE (not wrapped) because the frontend client casts the response
    body straight onto ``RemediationProposal``. Extra keys accompany the contract;
    TypeScript ignores what it does not declare, whereas a missing key would break
    the render.
    """
    if adapter is None:
        raise _requires_database()
    ident = str(proposal_id or "").strip()
    if not ident:
        raise _rejected("'proposal_id' is required.", "PROPOSAL_NOT_FOUND")

    rows = _rows(await _query(adapter, _FIND_PROPOSAL_SQL, {"proposal_id": ident}))
    if not rows:
        raise _http(404, "PROPOSAL_NOT_FOUND", f"No remediation proposal with id '{ident}'.")
    return _proposal_view(rows[0], detail=True)


@router.post("/proposals/{proposal_id}/rollback")
async def rollback_proposal(
    proposal_id: str,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_remediation_adapter),
) -> Dict[str, Any]:
    """Undo ONE applied proposal by restoring its pre-apply triad (F7.9).

    Proposal-scoped on purpose: the session endpoint ``/api/tofu/{session_id}/
    rollback`` is authz-bound to tofu SESSIONS and would mean reworking session
    authz for a drift workspace that is not one. The permission bar here is the
    remediation lane's own (``_require_remediation_manager`` - the same bar as
    commissioning/approving); the restore machinery is the IDENTICAL
    ``rollback_artifacts`` one the session route uses. Structured refusals:
    404 ``PROPOSAL_NOT_FOUND``, 404 ``ROLLBACK_ARTIFACT_NOT_FOUND``, 409
    ``INVALID_STATUS`` unless status == 'applied', 409 ``ROLLBACK_FAILED`` for
    capture/restore faults. Success returns the fresh proposal view plus a
    ``rollback`` disclosure block (additive shape; the TS client unwraps).
    """
    if adapter is None:
        raise _requires_database()
    ident = str(proposal_id or "").strip()
    if not ident:
        raise _rejected("'proposal_id' is required.", "PROPOSAL_NOT_FOUND")

    # Authorization BEFORE mutation, and the project comes from the ROW (not the
    # request body) so a caller cannot aim standing at somebody else's project.
    rows = _rows(await _query(adapter, _FIND_PROPOSAL_SQL, {"proposal_id": ident}))
    if not rows:
        raise _http(404, "PROPOSAL_NOT_FOUND", f"No remediation proposal with id '{ident}'.")
    record = _row_as_dict(rows[0])
    await _require_remediation_manager(str(record.get("project_id") or ""), user or {}, adapter)

    # Lazy import: this module keeps its zero-driver/storage-import guarantee.
    from services.remediation.apply_executor import rollback_proposal as _rollback_core

    result = await _rollback_core(adapter, ident, actor_uid=_user_id(user) or None)
    outcome = str(result.get("status") or "")
    if outcome == "not_found":
        raise _http(404, "PROPOSAL_NOT_FOUND", f"No remediation proposal with id '{ident}'.")
    if outcome == "wrong_status":
        raise _http(
            409,
            "INVALID_STATUS",
            "Only an 'applied' proposal can be rolled back.",
            {"current_status": result.get("current_status"), "required_status": "applied"},
        )
    if outcome == "no_artifact" or result.get("fault") == "no_artifact":
        raise _http(
            404,
            "ROLLBACK_ARTIFACT_NOT_FOUND",
            "No unused pre_apply rollback artifact exists for this proposal's workspace.",
        )
    if outcome != "rolled_back":
        raise _http(
            409,
            "ROLLBACK_FAILED",
            str(result.get("error") or "The rollback could not be completed."),
            {"fault": result.get("fault")} if result.get("fault") else None,
        )

    # Re-read so the reply describes STORAGE rather than our intentions.
    fresh = _rows(await _query(adapter, _FIND_PROPOSAL_SQL, {"proposal_id": ident}))
    item = _proposal_view(fresh[0] if fresh else rows[0], detail=True)
    rollback = {key: value for key, value in result.items() if key != "proposal_id"}
    return {"item": item, "rollback": rollback}


# ---------------------------------------------------------------------------
# F7.8 mount point
# ---------------------------------------------------------------------------
# routers.approvals carries the decision verbs (/approve, /reject), the
# escalation ledger and the change-window administration under the SAME
# /api/remediation prefix. Imported HERE (bottom of module) because approvals
# is written to stand alone — it imports nothing from this module — so the
# pair has no import cycle in either direction. app_factory keeps registering
# exactly one router: this one.
from routers.approvals import router as approvals_router  # noqa: E402

router.include_router(approvals_router)

# F7.10 mount point: routers.autonomy carries the autonomy-ladder dial, the
# whitelist administration and the proposal classification verb under the SAME
# /api/remediation prefix. Bottom-of-module import for the same cycle-free
# reason as approvals: autonomy imports nothing from this module.
from routers.autonomy import router as autonomy_router  # noqa: E402

router.include_router(autonomy_router)
