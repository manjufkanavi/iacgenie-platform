# SPDX-License-Identifier: MPL-2.0
"""Approval flow for the guarded remediation loop (EVOLUTION-PLAN F7.8).

The four verbs the loop was missing, and the ledger its disputes live in:

=====================================================================================  =====================================
``POST /api/remediation/proposals/{id}/approve``                                        Decide (owner/admin, gated, windowed).
``POST /api/remediation/proposals/{id}/reject``                                         Decide (owner/admin).
``POST /api/remediation/proposals/{id}/escalate`` + ``POST /escalations/{id}/resolve``  Contested cases.
``GET/POST /api/remediation/change-windows`` + ``DELETE /change-windows/{id}``          The allow-list administrators curate.
``GET  /api/remediation/proposals/{id}/approval-context``                               Everything the Proposal Card needs.
=====================================================================================  =====================================

Mounted UNDER ``routers.remediation`` (one ``include_router`` at the bottom of
that module) so the public API stays a single ``/api/remediation`` surface and
this file shares no import cycle with its neighbour.

THE FOUR RULES THIS MODULE ENFORCES (design step 5, verbatim spirit)
--------------------------------------------------------------------
1. **Approver != detector/author.** The approver must be project owner/admin
   AND must not be the identity recorded in ``remediation_proposals.requested_by``
   (nor ``created_by_agent``). Legacy rows with ``requested_by IS NULL`` cannot
   prove independence; they are allowed through but the audit entry says
   ``independence_verified: false`` rather than pretending otherwise.
2. **Gates before humans.** A proposal with NO gate results, or with any latest
   verdict ``fail``/``error``, is not approvable (409 ``GATES_PENDING`` /
   ``GATES_FAILED``). Gates fail CLOSED: an ERROR verdict never counts as
   passed (doctrine in ``services/gates/models.py``).
3. **Time-boxed change windows.** Enabled ``change_windows`` rows for the
   project are evaluated at the decision instant by the pure evaluator in
   :mod:`services.approvals.windows`. No rows => unrestricted. Outside a
   configured window => only a caller whose effective role appears in the
   UNION of the windows' ``emergency_roles`` may approve (``window_ok=false``,
   audited); anybody else gets 409 ``CHANGE_WINDOW_CLOSED`` and an escalation
   row is raised automatically (deduped) so the contest reaches a human.
4. **audit_logs records every decision — and every policy denial.** Writes go
   through the adapter's ``create_audit_log`` when present (typed JSON handling)
   and fall back to a raw parameterised INSERT. On the approve path an audit
   failure COMPENSATES: the status update is reverted, because a decision
   without a record is exactly the unauditable change this wave exists to
   prevent.

STRUCTURED REFUSALS, FROZEN ENVELOPES
-------------------------------------
Errors mirror :mod:`routers.remediation` oath for oath: no adapter => 503
``DATABASE_UNAVAILABLE``; refusals are structured codes (never prose to be
regex-ed); request/response bodies match
``platform/frontend/services/remediationService.ts`` (``{comment}`` /
``{reason}``) field for field. Decision responses carry ``{"item": ...,
"decision": {...}}``; the frontend client ignores the body, so the envelope is
free to be informative.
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
# F8.4: ability floors (policy in services/permissions.py; endpoint map and
# exemptions in routers/abilities.py).
from routers.abilities import require_ability
# The DECISION verbs (/approve, /reject, /escalate) are deliberately NOT
# decorated: standing there is a domain rule (roster, emergency roles, change
# windows, self-approval) with its own error taxonomy - see the exemptions
# list in routers/abilities.py.
from services.approvals import windows as cw
from services.audit import AUDIT_INSERT_SQL_PSYCOPG

logger = logging.getLogger(__name__)

# NO prefix here on purpose: this router is INCLUDED underneath
# routers.remediation (whose prefix is /api/remediation), and FastAPI
# CONCATENATES parent+child prefixes — a second prefix here would double it
# into /api/remediation/api/remediation/.... Paths below are relative; the
# production mount point supplies the surface.
router = APIRouter(tags=["remediation"])


#: Roles allowed to decide (mirrors routers.remediation.MANAGER_ROLES).
MANAGER_ROLES = ("owner", "admin")

#: Lifecycle states from which a decision may still be taken. 'gated' is the
#: state the loop intends post-gates; 'drafted' rows that reached a human
#: anyway (gates optional per project) remain decidable — the GATE CHECK below,
#: not the status spelling, is what keeps ungated proposals out.
DECIDABLE_STATUSES = ("drafted", "gated")

#: Latest verdicts that block approval outright. 'skip' neither blocks nor
#: satisfies: a proposal whose every verdict is 'skip' has no substantive
#: judgement and is treated as GATES_PENDING.
BLOCKING_GATE_VERDICTS = ("fail", "error")
SUBSTANTIVE_GATE_VERDICTS = ("pass", "warn", "fail", "error")

#: Audit action vocabulary (resource_type is always 'remediation_proposal'
#: except for the change-window administration entries).
ACTION_APPROVED = "remediation.proposal.approved"
ACTION_REJECTED = "remediation.proposal.rejected"
ACTION_DENIED = "remediation.decision.denied"
ACTION_ESCALATION_RAISED = "remediation.escalation.raised"
ACTION_ESCALATION_RESOLVED = "remediation.escalation.resolved"
ACTION_WINDOW_CREATED = "remediation.change_window.created"
ACTION_WINDOW_DELETED = "remediation.change_window.deleted"

#: contested_action markers for the escalation ledger.
CONTEST_WINDOW_DENIAL = "approve.change_window_closed"
CONTEST_MANUAL = "manual.contest"

DEFAULT_DURATION_MINUTES = 120
MAX_DURATION_MINUTES = 7 * 24 * 60  # a week; beyond this it is not a window

DEFAULT_LIMIT = 50
MIN_LIMIT = 1
MAX_LIMIT = 100


# ---------------------------------------------------------------------------
# Seams (lazy + duck-typed, exactly like routers.remediation)
# ---------------------------------------------------------------------------


def _current_adapter() -> Optional[Any]:
    """Live DB adapter, or ``None`` when this process has no database."""
    try:
        from app_factory import db_provider
    except Exception as exc:  # noqa: BLE001 - import-time failures are absence
        logger.debug("approvals: app_factory/db_provider unavailable: %s", exc)
        return None

    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        return None
    if not any(hasattr(adapter, verb) for verb in ("execute_query", "execute_command")):
        return None
    return adapter


async def get_approvals_adapter() -> Optional[Any]:
    """Injectable DB seam (override in tests so nothing touches a socket)."""
    return _current_adapter()


def _utc_now() -> datetime:
    """Single clock seam — tests monkeypatch THIS, never ``datetime``."""
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Error helpers (verbatim family from routers.remediation)
# ---------------------------------------------------------------------------


def _rejected(message: str, code: str, extra: Optional[Dict[str, Any]] = None) -> HTTPException:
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
    detail: Dict[str, Any] = {"error": code, "message": message, "code": code}
    if extra:
        detail.update(extra)
    return HTTPException(status_code=status_code, detail=detail)


def _requires_database() -> HTTPException:
    return _http(
        503,
        "DATABASE_UNAVAILABLE",
        "No database adapter is connected; approval decisions cannot be recorded.",
    )


def _user_id(user: Optional[Dict[str, Any]]) -> str:
    return str((user or {}).get("uid") or (user or {}).get("sub") or "")


def _user_email(user: Optional[Dict[str, Any]]) -> str:
    return str((user or {}).get("email") or "").lower()


# ---------------------------------------------------------------------------
# Statement shapes (column-explicit so positional driver rows stay readable)
# ---------------------------------------------------------------------------

_APPROVAL_PROPOSAL_COLUMNS = (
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
    "requested_by",
)

_FIND_PROPOSAL_SQL = (
    "SELECT " + ", ".join(_APPROVAL_PROPOSAL_COLUMNS) + " FROM remediation_proposals"
    " WHERE id = %(proposal_id)s"
)

_UPDATE_DECISION_SQL = (
    "UPDATE remediation_proposals SET status = %(status)s, approved_by = %(approved_by)s, "
    "approved_at = %(approved_at)s, window_ok = %(window_ok)s, updated_at = %(updated_at)s "
    "WHERE id = %(id)s AND status IN ('drafted', 'gated')"
)

# The COMPENSATING revert: deliberately UNCONDITIONAL. It runs only after the
# decision write succeeded but its audit entry failed, i.e. the row is already
# in the decided state — a status precondition here would veto the very repair
# it exists to perform (caught by test_audit_failure_compensates_the_approval).
_UPDATE_REVERT_SQL = (
    "UPDATE remediation_proposals SET status = %(status)s, approved_by = NULL, "
    "approved_at = NULL, window_ok = NULL, updated_at = %(updated_at)s "
    "WHERE id = %(id)s"
)

_GATE_READ_SQL = (
    "SELECT gate, verdict, ran_at FROM gate_results "
    "WHERE proposal_id = %(proposal_id)s ORDER BY ran_at ASC"
)

#: T14 — the per-proposal audit trail. Column-explicit like every sibling;
#: `details` is decoded through _decode_json in the view (JSON column arrives
#: as dict/str/bytes depending on driver).
_TIMELINE_AUDIT_COLUMNS = ("id", "user_id", "action", "details", "created_at")

_FIND_PROPOSAL_TIMELINE_SQL = (
    "SELECT id, user_id, action, details, created_at FROM audit_logs"
    " WHERE resource_type = 'remediation_proposal' AND resource_id = %(proposal_id)s"
    " ORDER BY created_at ASC"
)

_WINDOW_COLUMNS = (
    "id",
    "project_id",
    "label",
    "schedule_type",
    "days_json",
    "start_time",
    "end_time",
    "cron_expr",
    "duration_minutes",
    "timezone",
    "emergency_roles_json",
    "enabled",
    "created_at",
    "created_by",
)

_SELECT_WINDOWS_SQL = "SELECT " + ", ".join(_WINDOW_COLUMNS) + " FROM change_windows"

_FIND_WINDOW_SQL = _SELECT_WINDOWS_SQL + " WHERE id = %(window_id)s"

_INSERT_WINDOW_SQL = (
    "INSERT INTO change_windows (id, project_id, label, schedule_type, days_json, "
    "start_time, end_time, cron_expr, duration_minutes, timezone, emergency_roles_json, "
    "enabled, created_at, created_by) VALUES (%(id)s, %(project_id)s, %(label)s, "
    "%(schedule_type)s, %(days_json)s, %(start_time)s, %(end_time)s, %(cron_expr)s, "
    "%(duration_minutes)s, %(timezone)s, %(emergency_roles_json)s, %(enabled)s, "
    "%(created_at)s, %(created_by)s)"
)

_DELETE_WINDOW_SQL = "DELETE FROM change_windows WHERE id = %(window_id)s"

# F8.8: the raw fallback now consumes the CANONICAL audit INSERT from
# services/audit.py (which carries org_id). This writer has no org context
# yet - the column is stamped NULL until its callers grow tenancy awareness
# (nullable by design, migration 044). One SQL definition, many dialects.
_INSERT_AUDIT_FALLBACK_SQL = AUDIT_INSERT_SQL_PSYCOPG

_ESCALATION_COLUMNS = (
    "id",
    "proposal_id",
    "project_id",
    "raised_by",
    "reason",
    "contested_action",
    "status",
    "created_at",
    "resolved_at",
    "resolved_by",
    "resolution_note",
)

_INSERT_ESCALATION_SQL = (
    "INSERT INTO proposal_escalations (id, proposal_id, project_id, raised_by, reason, "
    "contested_action, status, created_at) VALUES (%(id)s, %(proposal_id)s, %(project_id)s, "
    "%(raised_by)s, %(reason)s, %(contested_action)s, %(status)s, %(created_at)s)"
)

_FIND_ESCALATION_SQL = (
    "SELECT " + ", ".join(_ESCALATION_COLUMNS) + " FROM proposal_escalations WHERE id = %(escalation_id)s"
)

#: P4.3 - chain marker lookup for apply-retry. The chain-approval audit lives
#: under resource_type='remediation_chain', but the DECISION audit
#: (resource_type='remediation_proposal') carries chain_id in its details in
#: chain mode ONLY, so scanning the proposal's own audit trail finds it with
#: zero legacy exposure.
_FIND_CHAIN_MARKER_SQL = (
    "SELECT details FROM audit_logs"
    " WHERE resource_type = 'remediation_proposal' AND resource_id = %(proposal_id)s"
    " ORDER BY created_at DESC"
)

_FIND_OPEN_ESCALATION_SQL = (
    "SELECT " + ", ".join(_ESCALATION_COLUMNS) + " FROM proposal_escalations "
    "WHERE proposal_id = %(proposal_id)s AND contested_action = %(contested_action)s "
    "AND status = 'open'"
)

_LIST_ESCALATIONS_SQL = (
    "SELECT " + ", ".join(_ESCALATION_COLUMNS) + " FROM proposal_escalations "
    "WHERE project_id = %(project_id)s ORDER BY created_at DESC LIMIT %(limit)s"
)

_RESOLVE_ESCALATION_SQL = (
    "UPDATE proposal_escalations SET status = 'resolved', resolved_at = %(resolved_at)s, "
    "resolved_by = %(resolved_by)s, resolution_note = %(resolution_note)s "
    "WHERE id = %(escalation_id)s AND status = 'open'"
)


# ---------------------------------------------------------------------------
# Row shaping (tolerant of every row type this platform meets)
# ---------------------------------------------------------------------------


def _row_map(row: Any, columns: tuple) -> Dict[str, Any]:
    """Map one driver row onto ``columns`` whatever its shape (mappings,
    SQLAlchemy Row, sqlite3 Row, positional tuples). Short rows yield None."""
    blank = {column: None for column in columns}
    if row is None:
        return blank
    if isinstance(row, dict):
        return {column: row.get(column) for column in columns}
    mapping = getattr(row, "_mapping", None)
    if isinstance(mapping, dict) or callable(getattr(mapping, "get", None)):
        return {column: mapping.get(column) for column in columns}
    keys: Any = getattr(row, "keys", None)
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
    return blank


def _timestamp(value: Any) -> Optional[str]:
    if value in (None, ""):
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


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
            logger.warning("approvals: JSON cell is not parsable")
            return None
    return None


def _decoded_list(value: Any) -> List[Any]:
    decoded = _decode_json(value)
    return decoded if isinstance(decoded, list) else []


def _bool_cell(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("t", "true", "1", "yes")
    return bool(value)


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------


def _proposal_view(row: Any, *, detail: bool = False) -> Dict[str, Any]:
    """Contract view of a proposal row (superset keys are tolerated by TS).

    ``requested_by`` joins the detail payload: it is the lineage the
    independence rule reads, and reviewers deserve to see who commissioned
    what they are judging.
    """
    record = _row_map(row, _APPROVAL_PROPOSAL_COLUMNS)
    blast_radius = _decode_json(record.get("blast_radius_json"))
    view: Dict[str, Any] = {
        "id": str(record.get("id") or ""),
        "project_id": str(record.get("project_id") or ""),
        "drift_event_id": record.get("drift_event_id"),
        "status": str(record.get("status") or "drafted"),
        "title": str(record.get("title") or ""),
        "summary": str(record.get("summary") or ""),
        "diff_files": _decoded_list(record.get("diff_files_json")),
        "impacted_resources": [],
        "gates": [],
        "blast_radius": blast_radius if isinstance(blast_radius, dict) else None,
        "rollback_plan": None,
        "change_windows": None,
        "emergency_roles": [],
        "created_by_agent": str(record.get("created_by_agent") or "remediation-agent"),
        "created_at": _timestamp(record.get("created_at")) or "",
        "approved_by": record.get("approved_by"),
        "approved_at": _timestamp(record.get("approved_at")),
        "window_ok": record.get("window_ok"),
    }
    if detail:
        view["requested_by"] = record.get("requested_by")
        view["expected_outcome"] = record.get("expected_outcome")
        view["diff_unified"] = record.get("diff_unified")
        view["reasoning"] = record.get("reasoning")
        view["context_manifest"] = _decode_json(record.get("context_manifest_json"))
        view["draft_error"] = record.get("draft_error")
        view["updated_at"] = _timestamp(record.get("updated_at"))
    return view


def _window_view(row: Any) -> Dict[str, Any]:
    record = _row_map(row, _WINDOW_COLUMNS)
    schedule_type = str(record.get("schedule_type") or "interval")
    if schedule_type == "cron":
        schedule: Dict[str, Any] = {
            "type": "cron",
            "cron_expr": record.get("cron_expr"),
            "duration_minutes": record.get("duration_minutes"),
        }
    else:
        schedule = {
            "type": "interval",
            "days": _decoded_list(record.get("days_json")),
            "start": record.get("start_time"),
            "end": record.get("end_time"),
        }
    return {
        "id": str(record.get("id") or ""),
        "project_id": str(record.get("project_id") or ""),
        "label": record.get("label"),
        "schedule_type": schedule_type,
        "schedule": schedule,
        "timezone": str(record.get("timezone") or "UTC"),
        "emergency_roles": [str(r) for r in _decoded_list(record.get("emergency_roles_json"))],
        "enabled": _bool_cell(record.get("enabled")),
        "created_at": _timestamp(record.get("created_at")),
        "created_by": record.get("created_by"),
    }


def _escalation_view(row: Any) -> Dict[str, Any]:
    record = _row_map(row, _ESCALATION_COLUMNS)
    return {
        "id": str(record.get("id") or ""),
        "proposal_id": str(record.get("proposal_id") or ""),
        "project_id": str(record.get("project_id") or ""),
        "raised_by": record.get("raised_by"),
        "reason": record.get("reason"),
        "contested_action": record.get("contested_action"),
        "status": str(record.get("status") or "open"),
        "created_at": _timestamp(record.get("created_at")),
        "resolved_at": _timestamp(record.get("resolved_at")),
        "resolved_by": record.get("resolved_by"),
        "resolution_note": record.get("resolution_note"),
    }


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
    fetch_all: Any = getattr(result, "fetchall", None)
    if callable(fetch_all):
        try:
            return list(fetch_all())
        except TypeError:
            return []
    return [result]


# ---------------------------------------------------------------------------
# Authorisation
# ---------------------------------------------------------------------------


async def _caller_effective_role(
    uid: str, email: str, project_id: str, adapter: Any
) -> Optional[str]:
    """Ownership => 'owner'; otherwise the team-roster role; else None.

    Both probes go through the INJECTED adapter (zero driver imports), mirroring
    ``routers.remediation._require_remediation_manager`` — but this variant
    RETURNS the role instead of raising, because the emergency-override check
    needs the role as data, not just as a door.
    """
    try:
        getter = getattr(adapter, "get_project", None)
        if getter is not None:
            project = await getter(uid, project_id)
            if project:
                return "owner"
    except Exception as exc:  # noqa: BLE001 - fall through to the roster check
        logger.debug("approvals RBAC ownership probe failed for %s: %s", project_id, exc)
    try:
        lister = getattr(adapter, "list_team_members", None)
        if lister is not None:
            members: List[Dict[str, Any]] = list(await lister(uid, project_id)) or []
            for member in members:
                if not isinstance(member, dict):
                    continue
                role = str(member.get("role") or "").lower()
                if not role:
                    continue
                if str(member.get("user_id") or member.get("userId") or "") == uid:
                    return role
                if email and str(member.get("email") or "").lower() == email:
                    return role
    except Exception as exc:  # noqa: BLE001
        logger.debug("approvals RBAC roster probe failed for %s: %s", project_id, exc)
    return None


def _require_manager(role: Optional[str]) -> None:
    if role not in MANAGER_ROLES:
        raise _http(
            403,
            "REMEDIATION_MANAGER_REQUIRED",
            "Only project owners and admins can take remediation decisions.",
        )


# ---------------------------------------------------------------------------
# Gate verdicts
# ---------------------------------------------------------------------------


def _latest_gate_verdicts(gate_rows: List[Any]) -> Dict[str, str]:
    """Fold ``gate_results`` (ordered oldest-first) into latest-verdict-per-gate."""
    latest: Dict[str, str] = {}
    for row in gate_rows:
        record = _row_map(row, ("gate", "verdict", "ran_at"))
        gate = str(record.get("gate") or "")
        verdict = str(record.get("verdict") or "")
        if gate and verdict:
            latest[gate] = verdict
    return latest


def _gate_blocking_reason(verdicts: Dict[str, str]) -> Optional[tuple]:
    """Return ``(code, message, extra)`` when the gates forbid approval."""
    if not verdicts:
        return (
            "GATES_PENDING",
            "No gate results exist for this proposal; approval would bypass the "
            "guard rails. Run the gates (F7.4-F7.7) first.",
            {"failed_gates": []},
        )
    blocking = sorted(gate for gate, verdict in verdicts.items() if verdict in BLOCKING_GATE_VERDICTS)
    if blocking:
        return (
            "GATES_FAILED",
            f"Gates forbade approval: {', '.join(blocking)} returned a blocking "
            "verdict (fail/error). Gates fail closed.",
            {"failed_gates": blocking, "latest_verdicts": verdicts},
        )
    if not any(verdict in SUBSTANTIVE_GATE_VERDICTS for verdict in verdicts.values()):
        return (
            "GATES_PENDING",
            "Every gate verdict for this proposal is 'skip' — no substantive "
            "judgement exists yet.",
            {"failed_gates": [], "latest_verdicts": verdicts},
        )
    return None


# ---------------------------------------------------------------------------
# Change-window loading
# ---------------------------------------------------------------------------


async def _load_window_rows(
    adapter: Any, project_id: str, *, enabled_only: bool = True
) -> List[Dict[str, Any]]:
    conditions = ["project_id = %(project_id)s"]
    params: Dict[str, Any] = {"project_id": project_id}
    if enabled_only:
        conditions.append("enabled = TRUE")
    sql = f"{_SELECT_WINDOWS_SQL} WHERE {' AND '.join(conditions)} ORDER BY created_at ASC"
    rows = _rows(await _query(adapter, sql, params))
    # Map to DICTIONARIES before the pure evaluator sees them: parse_window_row
    # reads by key, and a positional tuple row would silently vanish from the
    # evaluation — a fail-OPEN hole dressed up as a storage quirk.
    return [_row_map(row, _WINDOW_COLUMNS) for row in rows]


# ---------------------------------------------------------------------------
# Audit writes
# ---------------------------------------------------------------------------


async def _write_audit(
    adapter: Any,
    *,
    user_id: str,
    action: str,
    resource_type: str,
    resource_id: Optional[str],
    details: Dict[str, Any],
) -> bool:
    """Record one decision fact. True when SOMEWHERE durable took it.

    Preferred path is the adapter's typed ``create_audit_log`` (proper JSON
    column handling); the raw parameterised INSERT is the fallback for adapters
    without it. Failure is returned, never raised: callers decide whether a
    missing audit entry may stand (denials: no; an approved decision: no —
    they compensate).
    """
    stamp = _utc_now()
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
                "created_at": stamp,
            },
            write=True,
        )
        return True
    except Exception as exc:  # noqa: BLE001 - audit failure is a fact to report
        logger.error("failed to write audit entry %s for %s: %s", action, resource_id, exc)
        return False


async def _audit_denial(
    adapter: Any, *, uid: str, code: str, message: str, proposal: Dict[str, Any], extra: Dict[str, Any]
) -> None:
    """Best-effort audit of a STRUCTURED DENIAL (decisions include refusals)."""
    await _write_audit(
        adapter,
        user_id=uid,
        action=ACTION_DENIED,
        resource_type="remediation_proposal",
        resource_id=str(proposal.get("id") or ""),
        details={
            "code": code,
            "message": message,
            "project_id": proposal.get("project_id"),
            "proposal_status": proposal.get("status"),
            **extra,
        },
    )


# ---------------------------------------------------------------------------
# Escalation ledger
# ---------------------------------------------------------------------------


async def _find_open_escalation(
    adapter: Any, proposal_id: str, contested_action: str
) -> Optional[Dict[str, Any]]:
    rows = _rows(
        await _query(
            adapter,
            _FIND_OPEN_ESCALATION_SQL,
            {"proposal_id": proposal_id, "contested_action": contested_action},
        )
    )
    if not rows:
        return None
    return _row_map(rows[0], _ESCALATION_COLUMNS)


async def _raise_escalation(
    adapter: Any,
    *,
    proposal: Dict[str, Any],
    raised_by: str,
    reason: Optional[str],
    contested_action: str,
) -> Dict[str, Any]:
    """Insert an OPEN escalation row (caller dedupes). Raises on persistence failure."""
    escalation_id = str(uuid.uuid4())
    params = {
        "id": escalation_id,
        "proposal_id": str(proposal.get("id") or ""),
        "project_id": str(proposal.get("project_id") or ""),
        "raised_by": raised_by,
        "reason": reason,
        "contested_action": contested_action,
        "status": "open",
        "created_at": _utc_now(),
    }
    await _query(adapter, _INSERT_ESCALATION_SQL, params, write=True)
    return params


# ---------------------------------------------------------------------------
# Request models (bodies match remediationService.ts field for field)
# ---------------------------------------------------------------------------


class ApproveRequest(BaseModel):
    comment: Optional[str] = Field(default=None, description="Reviewer comment.")
    # P4.3 (card wobbly-coral): minimal ADDITIVE opt-in contract. Absent or
    # False => today's single-lane path byte-for-byte (the frontend never
    # sends the field). True => execute the ordered cross-layer chain
    # (infra apply -> CM re-converge -> CM re-verify) under this ONE approval.
    ordered_chain: Optional[bool] = Field(
        default=None,
        description=(
            "Opt in to ordered cross-layer remediation (P4.3). When the anchor "
            "drift event correlates with the opposite remediation layer, the "
            "approved proposal executes as a deterministic ordered chain "
            "(infra_apply -> cm_converge -> cm_verify) under one approval. "
            "Absent/false keeps the legacy single-lane apply."
        ),
    )


class RejectRequest(BaseModel):
    reason: Optional[str] = Field(default=None, description="Why the proposal is rejected.")


class EscalateRequest(BaseModel):
    reason: Optional[str] = Field(default=None, description="What is contested and why.")


class ResolveEscalationRequest(BaseModel):
    note: Optional[str] = Field(default=None, description="How the contest was resolved.")


class CreateChangeWindowRequest(BaseModel):
    project_id: str = Field(..., description="Project the window governs.")
    label: Optional[str] = Field(default=None, description="Human name for the rule.")
    schedule_type: str = Field(
        default="interval", description="'interval' (days+start+end) or 'cron'."
    )
    days: Optional[List[int]] = Field(
        default=None, description="Interval: JS day numbers 0(Sunday)..6(Saturday)."
    )
    start: Optional[str] = Field(default=None, description="Interval: 'HH:MM' local clock.")
    end: Optional[str] = Field(
        default=None, description="Interval: 'HH:MM'; end <= start crosses midnight."
    )
    cron_expr: Optional[str] = Field(
        default=None, description="Cron: five-field expression (minute hour dom month dow)."
    )
    duration_minutes: Optional[int] = Field(
        default=DEFAULT_DURATION_MINUTES,
        description="Cron: how long each fire keeps the window open.",
    )
    timezone: Optional[str] = Field(default="UTC", description="IANA zone for evaluation.")
    emergency_roles: Optional[List[str]] = Field(
        default=None, description="Roles allowed to approve OUTSIDE the window."
    )
    enabled: Optional[bool] = Field(default=True)


# ---------------------------------------------------------------------------
# Change-window administration
# ---------------------------------------------------------------------------


@router.get("/change-windows")
async def list_change_windows(
    project: Optional[str] = Query(default=None, description="Restrict to one project."),
    limit: int = Query(default=DEFAULT_LIMIT, description="Page size (clamped 1..100)."),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_approvals_adapter),
) -> Dict[str, Any]:
    """Configured windows (any authenticated caller — a window list is not a secret)."""
    if adapter is None:
        raise _requires_database()
    page_size = max(MIN_LIMIT, min(int(limit), MAX_LIMIT))
    params: Dict[str, Any] = {"limit": page_size}
    where = ""
    project_filter = str(project or "").strip()
    if project_filter:
        where = " WHERE project_id = %(project_id)s"
        params["project_id"] = project_filter
    sql = f"{_SELECT_WINDOWS_SQL}{where} ORDER BY created_at DESC LIMIT %(limit)s"
    try:
        rows = _rows(await _query(adapter, sql, params))
    except Exception as exc:  # noqa: BLE001
        logger.error("failed to list change windows: %s", exc)
        raise _http(500, "WINDOWS_QUERY_FAILED", "Could not read change windows.") from exc
    return {"items": [_window_view(row) for row in rows]}


@router.post(
    "/change-windows", status_code=201,
    dependencies=[Depends(require_ability("change-window:create"))],
)
async def create_change_window(
    body: CreateChangeWindowRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_approvals_adapter),
) -> Dict[str, Any]:
    """Curate the allow-list (owner/admin only). Validated eagerly: a window
    that cannot be READ must never be WRITTEN, because the evaluator fails
    closed and an unreadable window silently locks the project."""
    pid = str(body.project_id or "").strip()
    if not pid:
        raise _rejected("'project_id' is required.", "PROJECT_REQUIRED")
    if adapter is None:
        raise _requires_database()

    uid = _user_id(user)
    role = await _caller_effective_role(uid, _user_email(user), pid, adapter)
    _require_manager(role)

    schedule_type = str(body.schedule_type or "interval").strip().lower()
    if schedule_type not in ("interval", "cron"):
        raise _rejected(
            f"Unknown schedule_type '{schedule_type}'. Known types: interval, cron.",
            "INVALID_SCHEDULE",
        )

    tz_name = str(body.timezone or "UTC").strip() or "UTC"
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo(tz_name)
    except Exception as exc:  # noqa: BLE001
        raise _rejected(
            f"Unknown timezone '{tz_name}'. Use an IANA zone name (e.g. 'Europe/Berlin').",
            "INVALID_TIMEZONE",
        ) from exc

    duration = int(body.duration_minutes if body.duration_minutes is not None else DEFAULT_DURATION_MINUTES)
    if not 1 <= duration <= MAX_DURATION_MINUTES:
        raise _rejected(
            f"'duration_minutes' must be between 1 and {MAX_DURATION_MINUTES}.",
            "INVALID_SCHEDULE",
        )

    days_json: Optional[str] = None
    start_time: Optional[str] = None
    end_time: Optional[str] = None
    cron_expr: Optional[str] = None
    if schedule_type == "interval":
        days = cw.normalize_days(body.days)
        start = cw.parse_clock(body.start)
        end = cw.parse_clock(body.end)
        if not days or start is None or end is None:
            raise _rejected(
                "Interval schedules need 'days' (0=Sunday..6=Saturday), "
                "'start' and 'end' as HH:MM clocks.",
                "INVALID_SCHEDULE",
            )
        days_json = json.dumps(days)
        start_time = cw.format_clock(start)
        end_time = cw.format_clock(end)
    else:
        try:
            cw.CronPattern.compile(str(body.cron_expr or ""))
        except cw.CronSyntaxError as exc:
            raise _rejected(
                f"Cron expression is not usable: {exc}", "INVALID_SCHEDULE"
            ) from exc
        cron_expr = str(body.cron_expr).strip()

    emergency_roles: List[str] = []
    for raw in body.emergency_roles or []:
        if not isinstance(raw, str):
            continue
        candidate = raw.strip().lower()
        if candidate and candidate not in emergency_roles:
            emergency_roles.append(candidate)

    window_id = str(uuid.uuid4())
    params: Dict[str, Any] = {
        "id": window_id,
        "project_id": pid,
        "label": (str(body.label).strip() or None) if body.label else None,
        "schedule_type": schedule_type,
        "days_json": days_json,
        "start_time": start_time,
        "end_time": end_time,
        "cron_expr": cron_expr,
        "duration_minutes": duration if schedule_type == "cron" else DEFAULT_DURATION_MINUTES,
        "timezone": tz_name,
        "emergency_roles_json": json.dumps(emergency_roles),
        "enabled": bool(body.enabled if body.enabled is not None else True),
        "created_at": _utc_now(),
        "created_by": uid,
    }
    try:
        await _query(adapter, _INSERT_WINDOW_SQL, params, write=True)
    except Exception as exc:  # noqa: BLE001
        logger.error("failed to insert change window for %s: %s", pid, exc)
        raise _http(500, "WINDOW_PERSIST_FAILED", "Could not create the change window.") from exc

    await _write_audit(
        adapter,
        user_id=uid,
        action=ACTION_WINDOW_CREATED,
        resource_type="change_window",
        resource_id=window_id,
        details={"project_id": pid, "schedule_type": schedule_type, "label": params["label"]},
    )
    logger.info("change window %s created for project %s (%s)", window_id, pid, schedule_type)
    return {"item": _window_view(params)}


# F8.4: removing a window re-opens change control - destructive.
@router.delete(
    "/change-windows/{window_id}",
    dependencies=[Depends(require_ability("change-window:delete"))],
)
async def delete_change_window(
    window_id: str,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_approvals_adapter),
) -> Dict[str, Any]:
    """Remove a window (owner/admin of ITS project). Deleting a restriction is
    as consequential as adding one, so it clears the same bar and is audited."""
    ident = str(window_id or "").strip()
    if not ident:
        raise _http(404, "WINDOW_NOT_FOUND", "No change window with that id.")
    if adapter is None:
        raise _requires_database()

    rows = _rows(await _query(adapter, _FIND_WINDOW_SQL, {"window_id": ident}))
    if not rows:
        raise _http(404, "WINDOW_NOT_FOUND", f"No change window with id '{ident}'.")
    record = _row_map(rows[0], _WINDOW_COLUMNS)
    project_id = str(record.get("project_id") or "")

    uid = _user_id(user)
    role = await _caller_effective_role(uid, _user_email(user), project_id, adapter)
    _require_manager(role)

    try:
        await _query(adapter, _DELETE_WINDOW_SQL, {"window_id": ident}, write=True)
    except Exception as exc:  # noqa: BLE001
        logger.error("failed to delete change window %s: %s", ident, exc)
        raise _http(500, "WINDOW_DELETE_FAILED", "Could not delete the change window.") from exc

    await _write_audit(
        adapter,
        user_id=uid,
        action=ACTION_WINDOW_DELETED,
        resource_type="change_window",
        resource_id=ident,
        details={"project_id": project_id, "removed": _window_view(rows[0])},
    )
    return {"deleted": ident}


# ---------------------------------------------------------------------------
# Decisions
# ---------------------------------------------------------------------------


async def _load_decidable_proposal(adapter: Any, proposal_id: str) -> Dict[str, Any]:
    """Fetch + status-check shared by approve/reject. Raises structured errors."""
    ident = str(proposal_id or "").strip()
    if not ident:
        raise _http(404, "PROPOSAL_NOT_FOUND", "A proposal id is required.")
    rows = _rows(await _query(adapter, _FIND_PROPOSAL_SQL, {"proposal_id": ident}))
    if not rows:
        raise _http(404, "PROPOSAL_NOT_FOUND", f"No remediation proposal with id '{ident}'.")
    record = _row_map(rows[0], _APPROVAL_PROPOSAL_COLUMNS)
    status = str(record.get("status") or "")
    if status not in DECIDABLE_STATUSES:
        raise _http(
            409,
            "INVALID_TRANSITION",
            f"A proposal in status '{status}' cannot be decided; decisions are "
            f"taken from: {', '.join(DECIDABLE_STATUSES)}.",
            {"current_status": status, "decidable_statuses": list(DECIDABLE_STATUSES)},
        )
    return record


@router.post("/proposals/{proposal_id}/approve")
async def approve_proposal(
    proposal_id: str,
    body: ApproveRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_approvals_adapter),
) -> Dict[str, Any]:
    """Approve a proposal — the hardest door in the platform.

    Ordered gates-before-doors: existence, decidability, standing,
    independence, gate verdicts, change window, THEN the write. Every refusal
    is audited; the write itself is compensated if the audit entry cannot be
    recorded (an approved decision without a record is the exact failure mode
    this wave exists to prevent).
    """
    if adapter is None:
        raise _requires_database()
    record = await _load_decidable_proposal(adapter, proposal_id)
    pid = str(record.get("project_id") or "")
    uid = _user_id(user)
    email = _user_email(user)

    role = await _caller_effective_role(uid, email, pid, adapter)

    # -- Rule 3 prep: windows FIRST, because they help DEFINEd standing -----
    # The evolution plan routes approvals to "admin/owner OR designated
    # approvers" — the designated ones ARE the emergency_roles list. Loading
    # the windows before the standing check is what lets an emergency-role
    # holder through the door at all (a manager-only check would lock them
    # out exactly when the window is closed and they are needed).
    window_rows = await _load_window_rows(adapter, pid, enabled_only=True)
    now = _utc_now()
    evaluation = cw.evaluate_rules(now, window_rows)
    emergency_union = cw.emergency_roles_of(window_rows)
    designated = bool(role) and role.lower() in emergency_union

    if role not in MANAGER_ROLES and not designated:
        raise _http(
            403,
            "REMEDIATION_MANAGER_REQUIRED",
            "Only project owners/admins or designated emergency approvers can "
            "approve remediation proposals.",
        )

    # -- Rule 1: approver != detector/author -------------------------------
    requested_by = record.get("requested_by")
    author = record.get("created_by_agent")
    independence_verified = requested_by is not None
    conflicted = False
    if requested_by is not None:
        requester = str(requested_by)
        conflicted = uid == requester or (bool(email) and email == requester.lower())
    if not conflicted and author is not None:
        agent_name = str(author)
        conflicted = uid == agent_name or (bool(email) and email == agent_name.lower())
    if conflicted:
        message = (
            "Self-approval is forbidden: the approver must not be the requester/"
            "author of the proposal (design step 5)."
        )
        await _audit_denial(
            adapter, uid=uid, code="SELF_APPROVAL_FORBIDDEN", message=message,
            proposal=record, extra={"attempted_by": uid},
        )
        raise _http(403, "SELF_APPROVAL_FORBIDDEN", message, {"proposal_id": str(record.get("id") or "")})

    # -- Rule 2: gates before humans ----------------------------------------
    gate_rows = _rows(await _query(adapter, _GATE_READ_SQL, {"proposal_id": str(record.get("id") or "")}))
    verdicts = _latest_gate_verdicts(gate_rows)
    blocked = _gate_blocking_reason(verdicts)
    if blocked:
        code, message, extra = blocked
        await _audit_denial(
            adapter, uid=uid, code=code, message=message, proposal=record,
            extra={"latest_verdicts": verdicts},
        )
        raise _http(409, code, message, {"proposal_id": str(record.get("id") or ""), **extra})

    # -- Rule 3: change-window enforcement (rows/evaluation preloaded) -------
    window_ok = True
    emergency_override = False
    if evaluation.configured and not evaluation.in_window:
        if designated:
            window_ok = False
            emergency_override = True
        else:
            message = (
                evaluation.label
                + " Approving now requires a role from the project's emergency list: "
                + (", ".join(sorted(emergency_union)) if emergency_union else "<none configured>")
                + "."
            )
            escalation_id = None
            try:
                existing = await _find_open_escalation(adapter, str(record.get("id") or ""), CONTEST_WINDOW_DENIAL)
                if existing is None:
                    raised = await _raise_escalation(
                        adapter,
                        proposal=record,
                        raised_by=uid,
                        reason=message,
                        contested_action=CONTEST_WINDOW_DENIAL,
                    )
                    escalation_id = str(raised.get("id") or "")
                    await _write_audit(
                        adapter,
                        user_id=uid,
                        action=ACTION_ESCALATION_RAISED,
                        resource_type="remediation_proposal",
                        resource_id=str(record.get("id") or ""),
                        details={
                            "escalation_id": escalation_id,
                            "contested_action": CONTEST_WINDOW_DENIAL,
                            "auto": True,
                        },
                    )
                elif existing is not None:
                    escalation_id = str(existing.get("id") or "")
            except Exception as exc:  # noqa: BLE001 - the denial stands regardless
                logger.error("auto-escalation for window denial failed: %s", exc)
            await _audit_denial(
                adapter, uid=uid, code="CHANGE_WINDOW_CLOSED", message=message,
                proposal=record,
                extra={"evaluation": evaluation.as_dict(), "escalation_id": escalation_id},
            )
            raise _http(
                409,
                "CHANGE_WINDOW_CLOSED",
                message,
                {
                    "proposal_id": str(record.get("id") or ""),
                    "escalation_id": escalation_id,
                    "emergency_roles": emergency_union,
                },
            )

    # -- P4.3: ordered cross-layer chain (ADDITIVE opt-in) ---------------------
    # Absent/False => the legacy path below runs VERBATIM (zero-diff by
    # construction). True => derive the chain NOW, before any write: a chain
    # that no longer derives is a structured 409 denial (never a silent
    # degrade when a chain was explicitly requested), and nothing is written.
    chain_plan: Optional[Dict[str, Any]] = None
    chain_id: Optional[str] = None
    if body.ordered_chain:
        from services.remediation.chain_executor import CHAIN_STEPS, plan_chain

        chain_plan = await plan_chain(adapter, record)
        if chain_plan is None:
            message = (
                "An ordered chain was requested, but the anchor drift event "
                "does not correlate with the opposite remediation layer - "
                "there is no cross-layer chain to execute."
            )
            await _audit_denial(
                adapter, uid=uid, code="ORDERED_CHAIN_UNAVAILABLE", message=message,
                proposal=record, extra={"requested": "ordered_chain"},
            )
            raise _http(
                409,
                "ORDERED_CHAIN_UNAVAILABLE",
                message,
                {"proposal_id": str(record.get("id") or "")},
            )
        chain_id = uuid.uuid4().hex

    # -- The write ------------------------------------------------------------
    decision_stamp = now
    update_params = {
        "id": str(record.get("id") or ""),
        "status": "approved",
        "approved_by": uid,
        "approved_at": decision_stamp,
        "window_ok": window_ok,
        "updated_at": decision_stamp,
    }
    try:
        await _query(adapter, _UPDATE_DECISION_SQL, update_params, write=True)
    except Exception as exc:  # noqa: BLE001
        logger.error("failed to approve proposal %s: %s", proposal_id, exc)
        raise _http(500, "APPROVAL_PERSIST_FAILED", "Could not record the approval.") from exc

    # Race guard: the UPDATE carries a status precondition; re-read tells us
    # whether WE decided or somebody got there first.
    stored = _rows(await _query(adapter, _FIND_PROPOSAL_SQL, {"proposal_id": str(record.get("id") or "")}))
    stored_record = _row_map(stored[0], _APPROVAL_PROPOSAL_COLUMNS) if stored else {}
    if str(stored_record.get("status") or "") != "approved":
        raise _http(
            409,
            "INVALID_TRANSITION",
            "The proposal changed under this request (another decision landed first).",
            {"current_status": stored_record.get("status")},
        )

    audit_ok = await _write_audit(
        adapter,
        user_id=uid,
        action=ACTION_APPROVED,
        resource_type="remediation_proposal",
        resource_id=str(record.get("id") or ""),
        details={
            "project_id": pid,
            "comment": body.comment,
            "window_ok": window_ok,
            "emergency_override": emergency_override,
            "independence_verified": independence_verified,
            "latest_gate_verdicts": verdicts,
            "window_label": evaluation.label,
            # P4.3: chain mode ONLY - lets chain-aware apply-retry find the
            # chain after a halt without a dedicated status endpoint (Q6).
            **({"chain_id": chain_id} if chain_id else {}),
        },
    )
    if not audit_ok:
        # Compensate: undo the status write so no UNAUDITED approval survives.
        logger.error("audit write failed for approval of %s — compensating", proposal_id)
        try:
            await _query(
                adapter,
                _UPDATE_REVERT_SQL,
                {
                    "id": str(record.get("id") or ""),
                    "status": str(record.get("status") or "drafted"),
                    "updated_at": _utc_now(),
                },
                write=True,
            )
        except Exception as exc:  # noqa: BLE001
            raise _http(
                500,
                "APPROVAL_AUDIT_FAILED",
                "The approval could not be audited and the compensating revert "
                "FAILED TOO — inspect proposal state manually.",
                {"proposal_id": str(record.get("id") or "")},
            ) from exc
        raise _http(
            500,
            "APPROVAL_AUDIT_FAILED",
            "The approval was reverted because no audit entry could be recorded.",
            {"proposal_id": str(record.get("id") or "")},
        )

    # P4.3: the chain-approval audit - ONE entry per approval, carrying the
    # authorized step list + matched config events. Same compensating doctrine
    # as the decision audit above: a chain approval without a record is
    # reverted exactly like an unaudited decision.
    if chain_id:
        from services.remediation.chain_executor import (
            ACTION_CHAIN_APPROVED,
            CHAIN_STEPS,
            RESOURCE_TYPE_CHAIN,
        )

        chain_audited = await _write_audit(
            adapter,
            user_id=uid,
            action=ACTION_CHAIN_APPROVED,
            resource_type=RESOURCE_TYPE_CHAIN,
            resource_id=chain_id,
            details={
                "proposal_id": str(record.get("id") or ""),
                "project_id": pid,
                "steps": list(CHAIN_STEPS),
                "config_event_ids": (chain_plan or {}).get("config_event_ids") or [],
                "infra_event_id": (chain_plan or {}).get("infra_event_id"),
                "workspace_id": (chain_plan or {}).get("workspace_id"),
            },
        )
        if not chain_audited:
            logger.error("chain audit write failed for approval of %s - compensating", proposal_id)
            try:
                await _query(
                    adapter,
                    _UPDATE_REVERT_SQL,
                    {
                        "id": str(record.get("id") or ""),
                        "status": str(record.get("status") or "drafted"),
                        "updated_at": _utc_now(),
                    },
                    write=True,
                )
            except Exception as exc:  # noqa: BLE001
                raise _http(
                    500,
                    "APPROVAL_AUDIT_FAILED",
                    "The approval could not be audited and the compensating revert "
                    "FAILED TOO - inspect proposal state manually.",
                    {"proposal_id": str(record.get("id") or "")},
                ) from exc
            raise _http(
                500,
                "APPROVAL_AUDIT_FAILED",
                "The approval was reverted because no audit entry could be recorded.",
                {"proposal_id": str(record.get("id") or "")},
            )

    logger.info("proposal %s approved by %s (window_ok=%s)", proposal_id, uid, window_ok)

    # F7.10: bookkeep the earned-trust streak for this proposal's class (when
    # classified). Best effort — the human decision above is already durable
    # and audited; the ledger that FOLLOWs it must never spoil it.
    try:
        from services.remediation import autonomy as autonomy_engine

        await autonomy_engine.record_human_decision_for_proposal(adapter, str(proposal_id), approved=True)
    except Exception as exc:  # noqa: BLE001
        logger.warning("streak bookkeeping degraded for approved proposal %s: %s", proposal_id, exc)

    # B-1 (kanban t_a741618b): hand the DURABLE approval to the apply executor.
    # Best effort BY DEFINITION and only on this path - the compensating revert
    # above raises before reaching here, so an UNAUDITED approval can never
    # trigger execution. A broker fault must not 500 the approval: the decision
    # is durable, a missed enqueue is fail-closed (no apply happens), and the
    # response discloses it via ``apply_queued``.
    apply_queued = False
    try:
        import celery_worker

        if chain_id:
            # ONE approval = ONE chain: the chain task REPLACES the single
            # apply task (queuing both would double-apply the infra step).
            celery_worker.remediation_chain_apply.delay(str(record.get("id") or ""), chain_id)
        else:
            celery_worker.remediation_apply.delay(str(record.get("id") or ""))
        apply_queued = True
    except Exception as exc:  # noqa: BLE001 - see above; fail-closed, disclosed
        logger.warning("apply not queued for approved proposal %s: %s", proposal_id, exc)

    response = {
        "item": _proposal_view(stored_record or record, detail=True),
        "apply_queued": apply_queued,
        "decision": {
            "approved_by": uid,
            "approved_at": _timestamp(decision_stamp),
            "window_ok": window_ok,
            "emergency_override": emergency_override,
            "independence_verified": independence_verified,
            "comment": body.comment,
        },
    }
    if chain_id:
        # Additive key, chain mode ONLY - legacy responses keep their exact
        # {item, apply_queued, decision} shape.
        from services.remediation.chain_executor import CHAIN_STEPS

        response["chain"] = {"chain_id": chain_id, "steps": list(CHAIN_STEPS)}
    return response


async def _find_chain_for_proposal(adapter: Any, proposal_id: str) -> Optional[str]:
    """P4.3: chain_id from this proposal's decision audits, or None (legacy).

    Tolerant: a query fault or junk rows degrade to None (= legacy single
    apply) - a retry must never sink on bookkeeping.
    """
    try:
        rows = _rows(await _query(adapter, _FIND_CHAIN_MARKER_SQL, {"proposal_id": proposal_id}))
    except Exception as exc:  # noqa: BLE001 - degradation is disclosed, not fatal
        logger.warning("chain lookup degraded for proposal %s: %s", proposal_id, exc)
        return None
    for row in rows:
        raw = _row_map(row, ("details",)).get("details")
        details = raw if isinstance(raw, dict) else _decode_json(raw)
        if isinstance(details, dict) and details.get("chain_id"):
            return str(details["chain_id"])
    return None


@router.post("/proposals/{proposal_id}/apply-retry")
async def retry_apply_proposal(
    proposal_id: str,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_approvals_adapter),
) -> Dict[str, Any]:
    """Re-queue the apply for an ALREADY-approved proposal (kanban T2).

    Approve hands the durable decision to the Celery executor best-effort; when
    that hand-off is missed (broker fault) or the apply stalled, the operator
    needs to try again WITHOUT re-deciding - 'approved' rows are past the
    decision door. Standing is therefore the plain manager bar (owner/admin,
    via _require_manager): this verb re-attempts a queue, it does not judge.
    Status must be exactly 'approved'; anything else is refused with the
    current status disclosed. Authz runs BEFORE the status check so a
    non-manager never learns the row's state. A broker fault answers 200 with
    ``apply_queued:false`` - fail-closed but DISCLOSED, mirroring approve: the
    retry's whole job is re-attempting the queue, so a 503 would hide the
    actionable half. Re-publishing is safe by construction: the executor
    gates on status=='approved' and skips anything else (no double-apply).
    """
    if adapter is None:
        raise _requires_database()
    ident = str(proposal_id or "").strip()
    if not ident:
        raise _http(404, "PROPOSAL_NOT_FOUND", "A proposal id is required.")
    rows = _rows(await _query(adapter, _FIND_PROPOSAL_SQL, {"proposal_id": ident}))
    if not rows:
        raise _http(404, "PROPOSAL_NOT_FOUND", f"No remediation proposal with id '{ident}'.")
    record = _row_map(rows[0], _APPROVAL_PROPOSAL_COLUMNS)
    pid = str(record.get("project_id") or "")

    role = await _caller_effective_role(_user_id(user), _user_email(user), pid, adapter)
    _require_manager(role)

    status = str(record.get("status") or "")
    if status != "approved":
        raise _http(
            409,
            "INVALID_STATUS",
            f"A proposal in status '{status}' cannot be re-queued for apply; "
            "only approved proposals can.",
            {"current_status": status, "required_status": "approved"},
        )

    # P4.3: chain-aware retry - a post-halt infra retry of a CHAIN-approved
    # proposal must re-queue the whole chain, never drop the converge/verify
    # follow-ups. Legacy proposals carry no chain marker and take today's path.
    chain_id = await _find_chain_for_proposal(adapter, ident)

    apply_queued = False
    try:
        import celery_worker

        if chain_id:
            celery_worker.remediation_chain_apply.delay(str(record.get("id") or ""), chain_id)
        else:
            celery_worker.remediation_apply.delay(str(record.get("id") or ""))
        apply_queued = True
    except Exception as exc:  # noqa: BLE001 - fail-closed, disclosed (mirrors approve)
        logger.warning("apply retry not queued for proposal %s: %s", ident, exc)

    return {"item": _proposal_view(record, detail=True), "apply_queued": apply_queued}


@router.post("/proposals/{proposal_id}/reject")
async def reject_proposal(
    proposal_id: str,
    body: RejectRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_approvals_adapter),
) -> Dict[str, Any]:
    """Reject a proposal (owner/admin). Rejection needs no independence check —
    withdrawing one's own proposal is always allowed — and no window check:
    saying NO is never the dangerous direction."""
    if adapter is None:
        raise _requires_database()
    record = await _load_decidable_proposal(adapter, proposal_id)
    pid = str(record.get("project_id") or "")
    uid = _user_id(user)

    role = await _caller_effective_role(uid, _user_email(user), pid, adapter)
    _require_manager(role)

    stamp = _utc_now()
    try:
        await _query(
            adapter,
            _UPDATE_DECISION_SQL,
            {
                "id": str(record.get("id") or ""),
                "status": "rejected",
                "approved_by": None,
                "approved_at": None,
                "window_ok": None,
                "updated_at": stamp,
            },
            write=True,
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("failed to reject proposal %s: %s", proposal_id, exc)
        raise _http(500, "REJECTION_PERSIST_FAILED", "Could not record the rejection.") from exc

    stored = _rows(await _query(adapter, _FIND_PROPOSAL_SQL, {"proposal_id": str(record.get("id") or "")}))
    stored_record = _row_map(stored[0], _APPROVAL_PROPOSAL_COLUMNS) if stored else {}
    if str(stored_record.get("status") or "") != "rejected":
        raise _http(
            409,
            "INVALID_TRANSITION",
            "The proposal changed under this request (another decision landed first).",
            {"current_status": stored_record.get("status")},
        )

    audit_ok = await _write_audit(
        adapter,
        user_id=uid,
        action=ACTION_REJECTED,
        resource_type="remediation_proposal",
        resource_id=str(record.get("id") or ""),
        details={"project_id": pid, "reason": body.reason},
    )
    if not audit_ok:
        try:
            await _query(
                adapter,
                _UPDATE_REVERT_SQL,
                {
                    "id": str(record.get("id") or ""),
                    "status": str(record.get("status") or "drafted"),
                    "updated_at": _utc_now(),
                },
                write=True,
            )
        except Exception as exc:  # noqa: BLE001
            raise _http(
                500,
                "REJECTION_AUDIT_FAILED",
                "The rejection could not be audited and the compensating revert "
                "FAILED TOO — inspect proposal state manually.",
                {"proposal_id": str(record.get("id") or "")},
            ) from exc
        raise _http(
            500,
            "REJECTION_AUDIT_FAILED",
            "The rejection was reverted because no audit entry could be recorded.",
            {"proposal_id": str(record.get("id") or "")},
        )

    logger.info("proposal %s rejected by %s", proposal_id, uid)

    # F7.10: a rejection RESETS the class's earned-trust streak (trust is
    # re-earned, not averaged). Best effort, same doctrine as the approve hook.
    try:
        from services.remediation import autonomy as autonomy_engine

        await autonomy_engine.record_human_decision_for_proposal(adapter, str(proposal_id), approved=False)
    except Exception as exc:  # noqa: BLE001
        logger.warning("streak bookkeeping degraded for rejected proposal %s: %s", proposal_id, exc)

    return {
        "item": _proposal_view(stored_record or record, detail=True),
        "decision": {"rejected_by": uid, "rejected_at": _timestamp(stamp), "reason": body.reason},
    }


# ---------------------------------------------------------------------------
# Escalation (contested cases)
# ---------------------------------------------------------------------------


@router.post("/proposals/{proposal_id}/escalate", status_code=201)
async def escalate_proposal(
    proposal_id: str,
    body: EscalateRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_approvals_adapter),
) -> Dict[str, Any]:
    """Raise a contested case into the escalation ledger.

    Standing: project owner/admin OR the proposal's requester (the person most
    motivated to contest a rejection). Deduped per proposal+contest: an open
    escalation for the same action answers 409 with its id instead of piling up.
    """
    if adapter is None:
        raise _requires_database()
    ident = str(proposal_id or "").strip()
    if not ident:
        raise _http(404, "PROPOSAL_NOT_FOUND", "A proposal id is required.")
    rows = _rows(await _query(adapter, _FIND_PROPOSAL_SQL, {"proposal_id": ident}))
    if not rows:
        raise _http(404, "PROPOSAL_NOT_FOUND", f"No remediation proposal with id '{ident}'.")
    record = _row_map(rows[0], _APPROVAL_PROPOSAL_COLUMNS)
    pid = str(record.get("project_id") or "")
    uid = _user_id(user)

    role = await _caller_effective_role(uid, _user_email(user), pid, adapter)
    requested_by = str(record.get("requested_by") or "")
    if role not in MANAGER_ROLES and not (requested_by and uid == requested_by):
        raise _http(
            403,
            "ESCALATION_STANDING_REQUIRED",
            "Only project owners/admins or the proposal's requester can escalate.",
        )

    existing = await _find_open_escalation(adapter, ident, CONTEST_MANUAL)
    if existing is not None:
        raise _http(
            409,
            "ALREADY_ESCALATED",
            "An open escalation already exists for this proposal.",
            {"escalation_id": str(existing.get("id") or "")},
        )

    try:
        raised = await _raise_escalation(
            adapter,
            proposal=record,
            raised_by=uid,
            reason=body.reason,
            contested_action=CONTEST_MANUAL,
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("failed to raise escalation for %s: %s", ident, exc)
        raise _http(500, "ESCALATION_PERSIST_FAILED", "Could not record the escalation.") from exc

    await _write_audit(
        adapter,
        user_id=uid,
        action=ACTION_ESCALATION_RAISED,
        resource_type="remediation_proposal",
        resource_id=ident,
        details={
            "escalation_id": str(raised.get("id") or ""),
            "contested_action": CONTEST_MANUAL,
            "reason": body.reason,
            "auto": False,
        },
    )
    logger.info("proposal %s escalated by %s", ident, uid)
    return {"escalation": _escalation_view(raised)}


@router.get("/escalations")
async def list_escalations(
    project: Optional[str] = Query(default=None, description="Restrict to one project."),
    limit: int = Query(default=DEFAULT_LIMIT, description="Page size (clamped 1..100)."),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_approvals_adapter),
) -> Dict[str, Any]:
    """The escalation inbox (any authenticated caller; newest first)."""
    if adapter is None:
        raise _requires_database()
    pid = str(project or "").strip()
    if not pid:
        raise _rejected("'project' is required to scope the escalation inbox.", "PROJECT_REQUIRED")
    page_size = max(MIN_LIMIT, min(int(limit), MAX_LIMIT))
    try:
        rows = _rows(await _query(adapter, _LIST_ESCALATIONS_SQL, {"project_id": pid, "limit": page_size}))
    except Exception as exc:  # noqa: BLE001
        logger.error("failed to list escalations for %s: %s", pid, exc)
        raise _http(500, "ESCALATIONS_QUERY_FAILED", "Could not read escalations.") from exc
    return {"items": [_escalation_view(row) for row in rows]}


@router.post(
    "/escalations/{escalation_id}/resolve",
    dependencies=[Depends(require_ability("remediation:resolve-escalation"))],
)
async def resolve_escalation(
    escalation_id: str,
    body: ResolveEscalationRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_approvals_adapter),
) -> Dict[str, Any]:
    """Close a contested case (owner/admin of the escalation's project)."""
    ident = str(escalation_id or "").strip()
    if not ident:
        raise _http(404, "ESCALATION_NOT_FOUND", "An escalation id is required.")
    if adapter is None:
        raise _requires_database()

    rows = _rows(await _query(adapter, _FIND_ESCALATION_SQL, {"escalation_id": ident}))
    if not rows:
        raise _http(404, "ESCALATION_NOT_FOUND", f"No escalation with id '{ident}'.")
    record = _row_map(rows[0], _ESCALATION_COLUMNS)
    if str(record.get("status") or "") != "open":
        raise _http(
            409,
            "ALREADY_RESOLVED",
            f"Escalation '{ident}' is already '{record.get('status')}'.",
            {"escalation_id": ident, "current_status": str(record.get("status") or "")},
        )

    pid = str(record.get("project_id") or "")
    uid = _user_id(user)
    role = await _caller_effective_role(uid, _user_email(user), pid, adapter)
    _require_manager(role)

    stamp = _utc_now()
    try:
        await _query(
            adapter,
            _RESOLVE_ESCALATION_SQL,
            {
                "escalation_id": ident,
                "resolved_at": stamp,
                "resolved_by": uid,
                "resolution_note": body.note,
            },
            write=True,
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("failed to resolve escalation %s: %s", ident, exc)
        raise _http(500, "ESCALATION_RESOLVE_FAILED", "Could not resolve the escalation.") from exc

    stored = _rows(await _query(adapter, _FIND_ESCALATION_SQL, {"escalation_id": ident}))
    stored_record = _row_map(stored[0], _ESCALATION_COLUMNS) if stored else dict(record)
    await _write_audit(
        adapter,
        user_id=uid,
        action=ACTION_ESCALATION_RESOLVED,
        resource_type="remediation_proposal",
        resource_id=str(record.get("proposal_id") or ""),
        details={
            "escalation_id": ident,
            "note": body.note,
            "contested_action": record.get("contested_action"),
        },
    )
    return {"escalation": _escalation_view(stored_record)}


# ---------------------------------------------------------------------------
# Approval context (the Proposal Card's feed)
# ---------------------------------------------------------------------------


@router.get("/proposals/{proposal_id}/approval-context")
async def approval_context(
    proposal_id: str,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_approvals_adapter),
) -> Dict[str, Any]:
    """Everything the approval screen needs in ONE read: latest gate verdicts,
    the project's display-ready window rules, the emergency-role union, the
    window evaluation AT THIS INSTANT, and any open escalations.

    Read-only and open to any authenticated caller (the inbox philosophy: the
    context is not a secret; the DECISION is).
    """
    if adapter is None:
        raise _requires_database()
    ident = str(proposal_id or "").strip()
    if not ident:
        raise _http(404, "PROPOSAL_NOT_FOUND", "A proposal id is required.")
    rows = _rows(await _query(adapter, _FIND_PROPOSAL_SQL, {"proposal_id": ident}))
    if not rows:
        raise _http(404, "PROPOSAL_NOT_FOUND", f"No remediation proposal with id '{ident}'.")
    record = _row_map(rows[0], _APPROVAL_PROPOSAL_COLUMNS)
    pid = str(record.get("project_id") or "")

    gate_rows = _rows(await _query(adapter, _GATE_READ_SQL, {"proposal_id": ident}))
    verdicts = _latest_gate_verdicts(gate_rows)
    window_rows = await _load_window_rows(adapter, pid, enabled_only=True)
    evaluation = cw.evaluate_rules(_utc_now(), window_rows)
    display_rules = [
        rule
        for rule in (
            cw.synthesize_display_rule(parsed)
            for parsed in (cw.parse_window_row(row) for row in window_rows)
            if parsed is not None
        )
        if rule is not None
    ]

    # P4.3: show the reviewer the derived chain BEFORE they approve (additive,
    # read-only; enrichment never sinks the context read).
    ordered_chain_plan: Optional[Dict[str, Any]] = None
    try:
        from services.remediation.chain_executor import plan_chain

        ordered_chain_plan = await plan_chain(adapter, record)
    except Exception as exc:  # noqa: BLE001 - context enrichment is advisory
        logger.debug("ordered chain preview degraded for %s: %s", ident, exc)

    return {
        "proposal": _proposal_view(record, detail=True),
        "ordered_chain": ordered_chain_plan,
        "gates": {
            "latest_verdicts": verdicts,
            "blocking": _gate_blocking_reason(verdicts) is not None,
        },
        "change_windows": display_rules,
        "emergency_roles": cw.emergency_roles_of(window_rows),
        "evaluation": evaluation.as_dict(),
        "open_escalations": [
            _escalation_view(row)
            for row in _rows(
                await _query(
                    adapter,
                    "SELECT " + ", ".join(_ESCALATION_COLUMNS) + " FROM proposal_escalations "
                    "WHERE proposal_id = %(proposal_id)s AND status = 'open'",
                    {"proposal_id": ident},
                )
            )
        ],
    }


@router.get("/proposals/{proposal_id}/timeline")
async def proposal_timeline(
    proposal_id: str,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_approvals_adapter),
) -> Dict[str, Any]:
    """The audit trail of ONE proposal, oldest first (kanban T14).

    Read-only and open to any authenticated caller — the inbox philosophy of
    approval-context above: the history is not a secret, the DECISION is.
    Covers the PROPOSAL side of the lifecycle only; drift triage verbs write
    no audit rows (routers/drift.py::_transition), so the workspace merges
    event-column milestones client-side.
    """
    if adapter is None:
        raise _requires_database()
    ident = str(proposal_id or "").strip()
    if not ident:
        raise _http(404, "PROPOSAL_NOT_FOUND", "A proposal id is required.")
    rows = _rows(await _query(adapter, _FIND_PROPOSAL_SQL, {"proposal_id": ident}))
    if not rows:
        raise _http(404, "PROPOSAL_NOT_FOUND", f"No remediation proposal with id '{ident}'.")
    try:
        audit_rows = _rows(
            await _query(adapter, _FIND_PROPOSAL_TIMELINE_SQL, {"proposal_id": ident})
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("failed to read proposal timeline for %s: %s", ident, exc)
        raise _http(500, "TIMELINE_QUERY_FAILED", "Could not read the proposal timeline.") from exc
    items = [
        {
            "id": str(record.get("id") or ""),
            "action": str(record.get("action") or ""),
            "actor_user_id": record.get("user_id"),
            "created_at": _timestamp(record.get("created_at")),
            "details": _decode_json(record.get("details")),
        }
        for record in (_row_map(row, _TIMELINE_AUDIT_COLUMNS) for row in audit_rows)
    ]
    return {"items": items}
