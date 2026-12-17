# SPDX-License-Identifier: MPL-2.0
"""Autonomy ladder + whitelist engine (EVOLUTION-PLAN F7.10).

The ladder, verbatim from design step 7 ("opt-in per project + severity"),
encoded as executable policy:

======================  ==========================================================
Level 0 ``report_only``           (DEFAULT) system never drafts or acts on its
                                  own; detections are reported, nothing moves.
Level 1 ``propose_with_approval`` autonomous drafting allowed; EVERY proposal
                                  needs a human decision (the F7.3-F7.8 flow).
Level 2 ``auto_whitelisted``      + earned auto-approval for whitelisted
                                  COSMETIC classes after N consecutive human
                                  approvals (rejection resets the streak).
Level 3 ``guarded_auto``          + earned auto-approval extends to whitelisted
                                  OPERATIONAL classes. STRUCTURAL and SECURITY
                                  changes are NEVER auto-approved at ANY level,
                                  ever (the spec's "never auto structural-
                                  security, by default" — enforced as a hard
                                  invariant with no escape hatch).
======================  ==========================================================

THE FAIL-CLOSED DOCTRINE (why this module refuses more than it allows)
----------------------------------------------------------------------
* A MISSING ``autonomy_settings`` row means level 0 — opting in is an
  administrative act, never a default.
* An UNCLASSIFIED proposal (``class_key IS NULL``) is never auto-eligible:
  the engine does not guess classes.
* A whitelist entry that is missing, PARKED (``enabled = FALSE``) or of a
  protected category disqualifies the proposal — the LIVE entry is re-read
  at decision time, so removing/parking an entry instantly revokes
  eligibility even if the proposal carries a stale ``class_category``.
* Gates before doors: no substantive verdict => deferred; any latest
  ``fail``/``error`` => deferred (mirrors routers.approvals rule 2).
* Change windows bind the engine too: approving OUTSIDE a configured window
  is an EMERGENCY-human act (F7.8); the engine defers instead (there is no
  "emergency role" for a program).
* Auto-approvals never inflate the streak that earned them — only human
  approvals accrue trust, only rejections reset it.
* An auto-approval whose audit entry cannot be written is COMPENSATED
  (reverted), exactly like the human path in routers.approvals: a decision
  without a record is the failure mode this wave exists to prevent.

SEAMS
-----
Same house pattern as :mod:`services.gates.result_store` and
:mod:`routers.approvals`: the adapter is duck-typed (``execute_query`` /
``execute_command``, optional typed ``create_audit_log``), imported lazily,
and every DB-facing coroutine degrades to a DISCLOSED descriptor instead of
raising into callers. The pure decision core (:func:`decide_auto_approval`)
touches no I/O and is exhaustively unit-tested on its own.
"""

from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

from services.approvals import windows as cw
from services.audit import AUDIT_INSERT_SQL_PSYCOPG

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

LEVEL_REPORT_ONLY = 0
LEVEL_PROPOSE_WITH_APPROVAL = 1
LEVEL_AUTO_WHITELISTED = 2
LEVEL_GUARDED_AUTO = 3

MIN_LEVEL = LEVEL_REPORT_ONLY
MAX_LEVEL = LEVEL_GUARDED_AUTO

LEVEL_NAMES: Dict[int, str] = {
    LEVEL_REPORT_ONLY: "report_only",
    LEVEL_PROPOSE_WITH_APPROVAL: "propose_with_approval",
    LEVEL_AUTO_WHITELISTED: "auto_whitelisted",
    LEVEL_GUARDED_AUTO: "guarded_auto",
}

LEVEL_DESCRIPTIONS: Dict[int, str] = {
    LEVEL_REPORT_ONLY: (
        "Detection reports only: the system never drafts proposals or acts on "
        "its own initiative. Human-commissioned proposals still flow through "
        "the normal approval flow."
    ),
    LEVEL_PROPOSE_WITH_APPROVAL: (
        "The system may draft proposals autonomously; every proposal requires "
        "a human approval before anything moves."
    ),
    LEVEL_AUTO_WHITELISTED: (
        "Earned autonomy: whitelisted COSMETIC-class proposals are auto-"
        "approved after N consecutive human approvals; a rejection resets the "
        "streak. Structural/security changes are never auto-approved."
    ),
    LEVEL_GUARDED_AUTO: (
        "As level 2, extended to whitelisted OPERATIONAL classes. STRUCTURAL "
        "and SECURITY changes are NEVER auto-approved at any level, ever "
        "(hard invariant, design step 7)."
    ),
}

#: Closed category vocabulary (CHECK-constrained in migration 030).
CATEGORY_COSMETIC = "cosmetic"
CATEGORY_OPERATIONAL = "operational"
CATEGORY_STRUCTURAL = "structural"
CATEGORY_SECURITY = "security"
CATEGORIES: Sequence[str] = (
    CATEGORY_COSMETIC,
    CATEGORY_OPERATIONAL,
    CATEGORY_STRUCTURAL,
    CATEGORY_SECURITY,
)

#: Categories the engine may EVER auto-approve, per level. Levels below 2
#: auto-approve nothing. NOTE: structural/security appear in NO level — the
#: hard invariant of design step 7.
AUTO_ELIGIBLE_CATEGORIES_BY_LEVEL: Dict[int, Sequence[str]] = {
    LEVEL_AUTO_WHITELISTED: (CATEGORY_COSMETIC,),
    LEVEL_GUARDED_AUTO: (CATEGORY_COSMETIC, CATEGORY_OPERATIONAL),
}

#: Protected categories: never auto-eligible, at any level, ever.
PROTECTED_CATEGORIES: Sequence[str] = (CATEGORY_STRUCTURAL, CATEGORY_SECURITY)

#: Who signs an engine decision (stored in remediation_proposals.approved_by).
AUTO_APPROVER_ID = "***"

#: The N in "after N consecutive approvals".
DEFAULT_THRESHOLD = 3
MIN_THRESHOLD = 1
MAX_THRESHOLD = 50

#: Decidable lifecycle states (mirrors routers.approvals.DECIDABLE_STATUSES).
DECIDABLE_STATUSES = ("drafted", "gated")

#: Gate verdicts, mirrored from routers.approvals (kept local so this module
#: stays importable from the Celery worker without dragging routers in).
BLOCKING_GATE_VERDICTS = ("fail", "error")
SUBSTANTIVE_GATE_VERDICTS = ("pass", "warn", "fail", "error")

#: Audit action vocabulary for this wave.
ACTION_AUTO_APPROVED = "remediation.proposal.auto_approved"
ACTION_AUTONOMY_UPDATED = "remediation.autonomy.updated"
ACTION_WHITELIST_ENTRY_ADDED = "remediation.whitelist.entry_added"
ACTION_WHITELIST_ENTRY_REMOVED = "remediation.whitelist.entry_removed"
ACTION_PROPOSAL_CLASSIFIED = "remediation.proposal.classified"

#: Reason codes emitted by :func:`decide_auto_approval` (stable vocabulary —
#: the F7.13 explainable-denial UX renders these).
REASON_LEVEL_BELOW_AUTO = "level_below_auto"
REASON_NOT_WHITELISTED = "not_whitelisted"
REASON_WHITELIST_DISABLED = "whitelist_entry_disabled"
REASON_CATEGORY_PROTECTED = "category_protected"
REASON_CATEGORY_NOT_ELIGIBLE_FOR_LEVEL = "category_not_eligible_for_level"
REASON_UNDATED = "proposal_undrafted"
REASON_GATES_PENDING = "gates_pending"
REASON_GATES_FAILED = "gates_failed"
REASON_WINDOW_CLOSED = "change_window_closed"
REASON_WINDOW_UNKNOWN = "change_window_evaluation_failed"
REASON_STREAK_BELOW_THRESHOLD = "streak_below_threshold"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class AutonomyValidationError(ValueError):
    """Input violates the ladder's shape rules (level/threshold/category/key)."""


class WhitelistDuplicateError(ValueError):
    """A whitelist entry for (project, class_key) already exists."""


# ---------------------------------------------------------------------------
# Normalisation (pure)
# ---------------------------------------------------------------------------


def _coerce_bounded_int(value: Any, *, lower: int, upper: int, label: str) -> int:
    """Strict int coercion: no bools, no lossy floats, in-range or explode."""
    if isinstance(value, bool):
        raise AutonomyValidationError(f"{label} must be an integer in {lower}..{upper}, got {value!r}")
    if isinstance(value, float) and not value.is_integer():
        raise AutonomyValidationError(f"{label} must be a whole number, got {value!r}")
    try:
        coerced = int(value)
    except (TypeError, ValueError):
        raise AutonomyValidationError(
            f"{label} must be an integer in {lower}..{upper}, got {value!r}"
        ) from None
    if coerced < lower or coerced > upper:
        raise AutonomyValidationError(f"{label} must be in {lower}..{upper}, got {coerced}")
    return coerced


def normalize_level(value: Any) -> int:
    """Coerce to an int level in 0..3 or raise :class:`AutonomyValidationError`."""
    return _coerce_bounded_int(value, lower=MIN_LEVEL, upper=MAX_LEVEL, label="level")


def normalize_threshold(value: Any) -> int:
    """Coerce to an int threshold in 1..50 (default when ``None``)."""
    if value is None:
        return DEFAULT_THRESHOLD
    return _coerce_bounded_int(
        value, lower=MIN_THRESHOLD, upper=MAX_THRESHOLD, label="auto_after_n_approvals"
    )


def normalize_category(value: Any) -> str:
    """Lower-case + validate against the closed category vocabulary."""
    category = str(value or "").strip().lower()
    if category not in CATEGORIES:
        raise AutonomyValidationError(
            f"category must be one of {', '.join(CATEGORIES)}, got {value!r}"
        )
    return category


def normalize_class_key(value: Any) -> str:
    """Trim + bound the class identifier; empties are a validation error."""
    class_key = str(value or "").strip()
    if not class_key:
        raise AutonomyValidationError("class_key is required")
    if len(class_key) > 120:
        raise AutonomyValidationError("class_key must be at most 120 characters")
    return class_key


def should_draft_autonomously(level: Any) -> bool:
    """May the SYSTEM draft proposals on its own initiative at this level?

    Forward-looking predicate for the F2.5 drift-triggered drafting hook:
    level 0 (report-only) answers False; levels 1-3 answer True. Human-
    commissioned drafts are NOT governed by this predicate (a human pressing
    'Propose AI fix' is propose-with-approval behaviour at any level >= 0).
    """
    try:
        return normalize_level(level) >= LEVEL_PROPOSE_WITH_APPROVAL
    except AutonomyValidationError:
        return False


def describe_level(level: Any) -> Dict[str, Any]:
    """The settings-view descriptor for one level (name + prose + auto cats)."""
    coerced = normalize_level(level)
    return {
        "level": coerced,
        "name": LEVEL_NAMES[coerced],
        "description": LEVEL_DESCRIPTIONS[coerced],
        "auto_eligible_categories": list(AUTO_ELIGIBLE_CATEGORIES_BY_LEVEL.get(coerced, ())),
    }


# ---------------------------------------------------------------------------
# Pure decision core
# ---------------------------------------------------------------------------


@dataclass
class AutonomySettings:
    """The per-project dial. ``configured=False`` means NO row exists (=> 0)."""

    configured: bool = False
    level: int = LEVEL_REPORT_ONLY
    auto_after_n_approvals: int = DEFAULT_THRESHOLD

    def as_dict(self) -> Dict[str, Any]:
        return {
            "configured": self.configured,
            "level": self.level,
            "level_name": LEVEL_NAMES[self.level],
            "auto_after_n_approvals": self.auto_after_n_approvals,
        }


@dataclass
class AutoApprovalDecision:
    """Outcome of the eligibility battery. ``auto_approved`` iff no reasons."""

    auto_approved: bool
    reasons: List[str] = field(default_factory=list)

    @property
    def primary_reason(self) -> Optional[str]:
        return self.reasons[0] if self.reasons else None

    def as_dict(self) -> Dict[str, Any]:
        return {"auto_approved": self.auto_approved, "reasons": list(self.reasons)}


def latest_gate_verdicts(gate_rows: Sequence[Any]) -> Dict[str, str]:
    """Fold ``gate_results`` rows (oldest-first) into latest-verdict-per-gate.

    Mirrors ``routers.approvals._latest_gate_verdicts``; rows may be mappings
    or ``(gate, verdict, ran_at)`` positional triples.
    """
    latest: Dict[str, str] = {}
    for row in gate_rows:
        if isinstance(row, dict):
            gate = str(row.get("gate") or "")
            verdict = str(row.get("verdict") or "")
        else:
            triple = tuple(row) + (None,) * 3  # type: ignore[operator]
            gate = str(triple[0] or "")
            verdict = str(triple[1] or "")
        if gate and verdict:
            latest[gate] = verdict
    return latest


def decide_auto_approval(
    *,
    settings: AutonomySettings,
    entry: Optional[Dict[str, Any]],
    streak_count: int,
    verdicts: Dict[str, str],
    window_open: Optional[bool],
    has_draft: bool,
    status: str,
) -> AutoApprovalDecision:
    """The FULL eligibility battery — pure, ordered, fail-closed.

    Collects EVERY violated condition (not just the first) so the denial is
    explainable in one shot (F7.13's UX renders the whole list). ``window_open``
    is ``True``/``False`` when the change-window evaluation succeeded, ``None``
    when it could not be performed — which FAILS CLOSED (defer).
    """
    reasons: List[str] = []

    level = settings.level if settings.configured else LEVEL_REPORT_ONLY
    if level < LEVEL_AUTO_WHITELISTED:
        reasons.append(REASON_LEVEL_BELOW_AUTO)

    if entry is None:
        reasons.append(REASON_NOT_WHITELISTED)
    else:
        if not _cell_true(entry.get("enabled")):
            reasons.append(REASON_WHITELIST_DISABLED)
        category = str(entry.get("category") or "").strip().lower()
        if category in PROTECTED_CATEGORIES:
            reasons.append(REASON_CATEGORY_PROTECTED)
        elif category not in AUTO_ELIGIBLE_CATEGORIES_BY_LEVEL.get(level, ()):
            reasons.append(REASON_CATEGORY_NOT_ELIGIBLE_FOR_LEVEL)

    if not has_draft:
        reasons.append(REASON_UNDATED)

    if status not in DECIDABLE_STATUSES:
        # Not a 'reason' the ladder owns — the caller filters by decidability
        # before invoking; recorded defensively anyway.
        reasons.append("status_not_decidable")

    if not verdicts:
        reasons.append(REASON_GATES_PENDING)
    else:
        blocking = sorted(g for g, v in verdicts.items() if v in BLOCKING_GATE_VERDICTS)
        if blocking:
            reasons.append(REASON_GATES_FAILED)
        elif not any(v in SUBSTANTIVE_GATE_VERDICTS for v in verdicts.values()):
            reasons.append(REASON_GATES_PENDING)

    if window_open is None:
        reasons.append(REASON_WINDOW_UNKNOWN)
    elif not window_open:
        reasons.append(REASON_WINDOW_CLOSED)

    threshold = settings.auto_after_n_approvals if settings.configured else DEFAULT_THRESHOLD
    if int(streak_count or 0) < threshold:
        reasons.append(REASON_STREAK_BELOW_THRESHOLD)

    return AutoApprovalDecision(auto_approved=not reasons, reasons=reasons)


def advance_streak(consecutive_approvals: int, *, approved: bool) -> int:
    """Trust arithmetic: approvals ACCRU (+1), rejections RESET (0)."""
    current = int(consecutive_approvals or 0)
    return current + 1 if approved else 0


def _cell_true(value: Any) -> bool:
    """Truthiness for BOOLEAN cells across drivers (bool / 't' / 1 / 'true')."""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in ("t", "true", "yes", "1")


# ---------------------------------------------------------------------------
# Database seams (duck-typed adapter, house style)
# ---------------------------------------------------------------------------


def _naive_utc_now() -> datetime:
    """Naive UTC timestamp for TIMESTAMP columns (house practice: no tz games)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _current_adapter() -> Optional[Any]:
    """Live DB adapter, or ``None`` when this process has no database."""
    try:
        from app_factory import db_provider
    except Exception as exc:  # noqa: BLE001 - import-time failures are absence
        logger.debug("autonomy: app_factory/db_provider unavailable: %s", exc)
        return None
    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        return None
    if not any(hasattr(adapter, verb) for verb in ("execute_query", "execute_command")):
        return None
    return adapter


async def _query(adapter: Any, sql: str, params: Dict[str, Any], *, write: bool = False) -> Any:
    runner = getattr(adapter, "execute_command", None) if write else getattr(adapter, "execute_query", None)
    if runner is None:
        runner = getattr(adapter, "execute_query", None) if write else getattr(adapter, "execute_command", None)
    if runner is None:
        raise RuntimeError("adapter exposes neither execute_query nor execute_command")
    result = runner(sql, params)
    if hasattr(result, "__await__"):
        result = await result
    return result


def _rows(result: Any) -> List[Any]:
    return list(result) if isinstance(result, (list, tuple)) else ([] if result is None else [result])


def _row_map(row: Any, columns: Sequence[str]) -> Dict[str, Any]:
    """Map one driver row onto ``columns`` whatever its shape (house mapper)."""
    if row is None:
        return {column: None for column in columns}
    if isinstance(row, dict):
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


_SETTINGS_COLUMNS = ("project_id", "level", "auto_after_n_approvals", "updated_by", "updated_at")

_SELECT_SETTINGS_SQL = (
    "SELECT " + ", ".join(_SETTINGS_COLUMNS) + " FROM autonomy_settings "
    "WHERE project_id = %(project_id)s"
)

_UPSERT_SETTINGS_SQL = (
    "INSERT INTO autonomy_settings (project_id, level, auto_after_n_approvals, "
    "updated_by, updated_at) VALUES (%(project_id)s, %(level)s, "
    "%(auto_after_n_approvals)s, %(updated_by)s, %(updated_at)s) "
    "ON CONFLICT (project_id) DO UPDATE SET level = EXCLUDED.level, "
    "auto_after_n_approvals = EXCLUDED.auto_after_n_approvals, "
    "updated_by = EXCLUDED.updated_by, updated_at = EXCLUDED.updated_at"
)

_WHITELIST_COLUMNS = (
    "id", "project_id", "class_key", "category", "description", "enabled",
    "added_by", "created_at",
)

_SELECT_WHITELIST_SQL = (
    "SELECT " + ", ".join(_WHITELIST_COLUMNS) + " FROM remediation_whitelist "
    "WHERE project_id = %(project_id)s ORDER BY class_key ASC"
)

_FIND_WHITELIST_SQL = (
    "SELECT " + ", ".join(_WHITELIST_COLUMNS) + " FROM remediation_whitelist "
    "WHERE project_id = %(project_id)s AND class_key = %(class_key)s"
)

_FIND_WL_BY_ID_SQL = (
    "SELECT " + ", ".join(_WHITELIST_COLUMNS) + " FROM remediation_whitelist "
    "WHERE id = %(entry_id)s AND project_id = %(project_id)s"
)

_INSERT_WHITELIST_SQL = (
    "INSERT INTO remediation_whitelist (id, project_id, class_key, category, "
    "description, enabled, added_by, created_at) VALUES (%(id)s, %(project_id)s, "
    "%(class_key)s, %(category)s, %(description)s, %(enabled)s, %(added_by)s, "
    "%(created_at)s)"
)

_DELETE_WHITELIST_SQL = (
    "DELETE FROM remediation_whitelist WHERE id = %(entry_id)s "
    "AND project_id = %(project_id)s"
)

_STREAK_COLUMNS = (
    "project_id", "class_key", "consecutive_approvals", "total_approvals",
    "total_rejections", "total_auto_approvals", "last_decision_at",
    "last_auto_approved_at", "updated_at",
)

_SELECT_STREAKS_SQL = (
    "SELECT " + ", ".join(_STREAK_COLUMNS) + " FROM remediation_class_streaks "
    "WHERE project_id = %(project_id)s ORDER BY class_key ASC"
)

_FETCH_STREAK_SQL = (
    "SELECT " + ", ".join(_STREAK_COLUMNS) + " FROM remediation_class_streaks "
    "WHERE project_id = %(project_id)s AND class_key = %(class_key)s"
)

_UPSERT_STREAK_SQL = (
    "INSERT INTO remediation_class_streaks (project_id, class_key, "
    "consecutive_approvals, total_approvals, total_rejections, "
    "total_auto_approvals, last_decision_at, last_auto_approved_at, updated_at) "
    "VALUES (%(project_id)s, %(class_key)s, %(consecutive_approvals)s, "
    "%(total_approvals)s, %(total_rejections)s, %(total_auto_approvals)s, "
    "%(last_decision_at)s, %(last_auto_approved_at)s, %(updated_at)s) "
    "ON CONFLICT (project_id, class_key) DO UPDATE SET "
    "consecutive_approvals = EXCLUDED.consecutive_approvals, "
    "total_approvals = EXCLUDED.total_approvals, "
    "total_rejections = EXCLUDED.total_rejections, "
    "total_auto_approvals = EXCLUDED.total_auto_approvals, "
    "last_decision_at = EXCLUDED.last_decision_at, "
    "last_auto_approved_at = EXCLUDED.last_auto_approved_at, "
    "updated_at = EXCLUDED.updated_at"
)

_CLASSIFY_PROPOSAL_SQL = (
    "SELECT project_id, status, class_key, class_category, title, summary, "
    "diff_unified FROM remediation_proposals WHERE id = %(proposal_id)s"
)

_UPDATE_CLASS_SQL = (
    "UPDATE remediation_proposals SET class_key = %(class_key)s, "
    "class_category = %(class_category)s, updated_at = %(updated_at)s "
    "WHERE id = %(proposal_id)s"
)

_AUTO_DECIDE_UPDATE_SQL = (
    "UPDATE remediation_proposals SET status = %(status)s, "
    "approved_by = %(approved_by)s, approved_at = %(approved_at)s, "
    "window_ok = %(window_ok)s, updated_at = %(updated_at)s "
    "WHERE id = %(id)s AND status IN ('drafted', 'gated')"
)

_AUTO_REVERT_SQL = (
    "UPDATE remediation_proposals SET status = %(status)s, approved_by = NULL, "
    "approved_at = NULL, window_ok = NULL, updated_at = %(updated_at)s "
    "WHERE id = %(id)s"
)

# The race-guard re-read: status ALONE cannot tell an engine approval from a
# human's landing first — approved_by must agree too, or the engine backs off
# without auditing over somebody else's decision.
_REREAD_DECISION_SQL = (
    "SELECT status, approved_by FROM remediation_proposals WHERE id = %(proposal_id)s"
)

_GATE_READ_SQL = (
    "SELECT gate, verdict, ran_at FROM gate_results "
    "WHERE proposal_id = %(proposal_id)s ORDER BY ran_at ASC"
)

_WINDOW_COLUMNS = (
    "id", "project_id", "label", "schedule_type", "days_json", "start_time",
    "end_time", "cron_expr", "duration_minutes", "timezone",
    "emergency_roles_json", "enabled", "created_at", "created_by",
)

_SELECT_ENABLED_WINDOWS_SQL = (
    "SELECT " + ", ".join(_WINDOW_COLUMNS) + " FROM change_windows "
    "WHERE project_id = %(project_id)s AND enabled = TRUE ORDER BY created_at ASC"
)

# F8.8: canonical audit INSERT from services/audit.py (carries org_id);
# stamped NULL here until callers grow tenancy awareness (migration 044).
_INSERT_AUDIT_FALLBACK_SQL = AUDIT_INSERT_SQL_PSYCOPG


async def _write_audit(
    adapter: Any,
    *,
    user_id: str,
    action: str,
    resource_type: str,
    resource_id: Optional[str],
    details: Dict[str, Any],
) -> bool:
    """Typed ``create_audit_log`` when present, raw INSERT otherwise. Never raises."""
    stamp = _naive_utc_now()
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
        logger.error("autonomy: failed to write audit entry %s for %s: %s", action, resource_id, exc)
        return False


# -- settings ----------------------------------------------------------------


async def fetch_settings(adapter: Any, project_id: str) -> AutonomySettings:
    """The project's dial; a MISSING row is the default (level 0, unconfigured)."""
    rows = _rows(await _query(adapter, _SELECT_SETTINGS_SQL, {"project_id": str(project_id)}))
    if not rows:
        return AutonomySettings()
    record = _row_map(rows[0], _SETTINGS_COLUMNS)
    try:
        level = normalize_level(record.get("level"))
    except AutonomyValidationError:
        # Corrupt cell: fail closed to report-only rather than guessing.
        logger.warning("autonomy: settings row for %s has invalid level %r — treating as 0",
                       project_id, record.get("level"))
        level = LEVEL_REPORT_ONLY
    try:
        threshold = normalize_threshold(record.get("auto_after_n_approvals"))
    except AutonomyValidationError:
        threshold = DEFAULT_THRESHOLD
    return AutonomySettings(configured=True, level=level, auto_after_n_approvals=threshold)


async def save_settings(
    adapter: Any,
    project_id: str,
    *,
    level: Any,
    auto_after_n_approvals: Any = None,
    user_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Upsert the dial (validation happens HERE, once, for every caller)."""
    coerced_level = normalize_level(level)
    threshold = normalize_threshold(auto_after_n_approvals)
    params = {
        "project_id": str(project_id),
        "level": coerced_level,
        "auto_after_n_approvals": threshold,
        "updated_by": str(user_id) if user_id else None,
        "updated_at": _naive_utc_now(),
    }
    await _query(adapter, _UPSERT_SETTINGS_SQL, params, write=True)
    return {
        "project_id": params["project_id"],
        "level": coerced_level,
        "level_name": LEVEL_NAMES[coerced_level],
        "auto_after_n_approvals": threshold,
        "updated_by": params["updated_by"],
        "updated_at": _timestamp_iso(params["updated_at"]),
    }


# -- whitelist ----------------------------------------------------------------


async def list_whitelist(adapter: Any, project_id: str) -> List[Dict[str, Any]]:
    rows = _rows(await _query(adapter, _SELECT_WHITELIST_SQL, {"project_id": str(project_id)}))
    return [_row_map(row, _WHITELIST_COLUMNS) for row in rows]


async def find_whitelist_entry(
    adapter: Any, project_id: str, class_key: str
) -> Optional[Dict[str, Any]]:
    """The LIVE entry for one class (parked entries included — the caller
    distinguishes missing from disabled)."""
    rows = _rows(
        await _query(
            adapter,
            _FIND_WHITELIST_SQL,
            {"project_id": str(project_id), "class_key": str(class_key)},
        )
    )
    return _row_map(rows[0], _WHITELIST_COLUMNS) if rows else None


async def find_whitelist_entry_by_id(
    adapter: Any, project_id: str, entry_id: str
) -> Optional[Dict[str, Any]]:
    rows = _rows(
        await _query(
            adapter,
            _FIND_WL_BY_ID_SQL,
            {"entry_id": str(entry_id), "project_id": str(project_id)},
        )
    )
    return _row_map(rows[0], _WHITELIST_COLUMNS) if rows else None


async def add_whitelist_entry(
    adapter: Any,
    project_id: str,
    *,
    class_key: Any,
    category: Any,
    description: Optional[str] = None,
    user_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Curate one class into the whitelist. Duplicate (project, class) => raise."""
    key = normalize_class_key(class_key)
    cat = normalize_category(category)
    params = {
        "id": str(uuid.uuid4()),
        "project_id": str(project_id),
        "class_key": key,
        "category": cat,
        "description": (str(description).strip() or None) if description else None,
        "enabled": True,
        "added_by": str(user_id) if user_id else None,
        "created_at": _naive_utc_now(),
    }
    try:
        await _query(adapter, _INSERT_WHITELIST_SQL, params, write=True)
    except Exception as exc:  # noqa: BLE001 - the UNIQUE index violation is the point
        lowered = str(exc).lower()
        if "unique" in lowered or "duplicate" in lowered or "uq_remediation_whitelist" in lowered:
            raise WhitelistDuplicateError(
                f"A whitelist entry for class '{key}' already exists in this project."
            ) from exc
        raise
    return dict(params)


async def delete_whitelist_entry(adapter: Any, project_id: str, entry_id: str) -> None:
    """Remove one entry. Existence is the CALLER's business (it 404s via
    :func:`find_whitelist_entry_by_id` first); drivers disagree on rowcounts,
    so this stays a fire-and-forget delete."""
    await _query(
        adapter,
        _DELETE_WHITELIST_SQL,
        {"entry_id": str(entry_id), "project_id": str(project_id)},
        write=True,
    )


# -- streaks ------------------------------------------------------------------


async def list_streaks(adapter: Any, project_id: str) -> List[Dict[str, Any]]:
    rows = _rows(await _query(adapter, _SELECT_STREAKS_SQL, {"project_id": str(project_id)}))
    return [_row_map(row, _STREAK_COLUMNS) for row in rows]


async def fetch_streak(adapter: Any, project_id: str, class_key: str) -> Dict[str, Any]:
    rows = _rows(
        await _query(
            adapter,
            _FETCH_STREAK_SQL,
            {"project_id": str(project_id), "class_key": str(class_key)},
        )
    )
    if not rows:
        return {
            "project_id": str(project_id),
            "class_key": str(class_key),
            "consecutive_approvals": 0,
            "total_approvals": 0,
            "total_rejections": 0,
            "total_auto_approvals": 0,
            "last_decision_at": None,
            "last_auto_approved_at": None,
            "updated_at": None,
        }
    return _row_map(rows[0], _STREAK_COLUMNS)


async def _upsert_streak(adapter: Any, values: Dict[str, Any]) -> None:
    await _query(adapter, _UPSERT_STREAK_SQL, values, write=True)


async def record_human_decision(
    adapter: Any, project_id: str, class_key: str, *, approved: bool
) -> bool:
    """Accrue (+1) or RESET (0) the earned-trust streak after a HUMAN decision.

    Best effort: returns False (disclosed) when the ledger could not be
    written — the underlying decision (routers.approvals) is already durable
    and must not be spoiled by the bookkeeping that follows it.
    """
    try:
        current = await fetch_streak(adapter, project_id, class_key)
        stamp = _naive_utc_now()
        values = {
            "project_id": str(project_id),
            "class_key": str(class_key),
            "consecutive_approvals": advance_streak(current.get("consecutive_approvals"), approved=approved),
            "total_approvals": int(current.get("total_approvals") or 0) + (1 if approved else 0),
            "total_rejections": int(current.get("total_rejections") or 0) + (0 if approved else 1),
            "total_auto_approvals": int(current.get("total_auto_approvals") or 0),
            "last_decision_at": stamp,
            "last_auto_approved_at": current.get("last_auto_approved_at"),
            "updated_at": stamp,
        }
        await _upsert_streak(adapter, values)
        return True
    except Exception as exc:  # noqa: BLE001 - bookkeeping is best effort
        logger.warning("autonomy: streak bookkeeping failed for %s/%s: %s", project_id, class_key, exc)
        return False


async def record_human_decision_for_proposal(
    adapter: Any, proposal_id: str, *, approved: bool
) -> Dict[str, Any]:
    """Resolve a proposal's class, then bookkeep. Unclassified => disclosed skip."""
    try:
        rows = _rows(
            await _query(
                adapter,
                "SELECT project_id, class_key FROM remediation_proposals WHERE id = %(proposal_id)s",
                {"proposal_id": str(proposal_id)},
            )
        )
        if not rows:
            return {"recorded": False, "reason": "proposal_not_found"}
        record = _row_map(rows[0], ("project_id", "class_key"))
        class_key = str(record.get("class_key") or "").strip()
        if not class_key:
            return {"recorded": False, "reason": "unclassified"}
        ok = await record_human_decision(
            adapter, str(record.get("project_id")), class_key, approved=approved
        )
        return {"recorded": ok, "class_key": class_key, "approved": approved}
    except Exception as exc:  # noqa: BLE001 - never spoil the decision that worked
        logger.warning("autonomy: proposal streak hook failed for %s: %s", proposal_id, exc)
        return {"recorded": False, "reason": f"error: {exc}"[:200]}


async def record_auto_approval(adapter: Any, project_id: str, class_key: str) -> bool:
    """Bump the lifetime auto-counter ONLY — never the earned streak."""
    try:
        current = await fetch_streak(adapter, project_id, class_key)
        stamp = _naive_utc_now()
        await _upsert_streak(
            adapter,
            {
                "project_id": str(project_id),
                "class_key": str(class_key),
                "consecutive_approvals": int(current.get("consecutive_approvals") or 0),
                "total_approvals": int(current.get("total_approvals") or 0),
                "total_rejections": int(current.get("total_rejections") or 0),
                "total_auto_approvals": int(current.get("total_auto_approvals") or 0) + 1,
                "last_decision_at": current.get("last_decision_at"),
                "last_auto_approved_at": stamp,
                "updated_at": stamp,
            },
        )
        return True
    except Exception as exc:  # noqa: BLE001
        logger.warning("autonomy: auto-approval counter failed for %s/%s: %s", project_id, class_key, exc)
        return False


# -- classification -------------------------------------------------------------


async def classify_proposal(
    adapter: Any, proposal_id: str, class_key: Any
) -> Dict[str, Any]:
    """Stamp a proposal with its class; category snapshotted from the LIVE
    whitelist entry (NULL when unlisted — the engine then fails closed)."""
    key = normalize_class_key(class_key)
    rows = _rows(await _query(adapter, _CLASSIFY_PROPOSAL_SQL, {"proposal_id": str(proposal_id)}))
    if not rows:
        return {"classified": False, "reason": "proposal_not_found"}
    record = _row_map(rows[0], ("project_id", "status", "class_key", "class_category", "title", "summary", "diff_unified"))
    entry = await find_whitelist_entry(adapter, str(record.get("project_id") or ""), key)
    category = str(entry.get("category")).lower() if entry and entry.get("category") else None
    stamp = _naive_utc_now()
    await _query(
        adapter,
        _UPDATE_CLASS_SQL,
        {
            "proposal_id": str(proposal_id),
            "class_key": key,
            "class_category": category,
            "updated_at": stamp,
        },
        write=True,
    )
    return {
        "classified": True,
        "proposal_id": str(proposal_id),
        "project_id": record.get("project_id"),
        "class_key": key,
        "class_category": category,
        "whitelisted": entry is not None,
    }


# -- the engine -----------------------------------------------------------------


def _timestamp_iso(value: Any) -> Optional[str]:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _has_draft_content(record: Dict[str, Any]) -> bool:
    for column in ("title", "summary", "diff_unified"):
        if str(record.get(column) or "").strip():
            return True
    return False


async def _window_open(adapter: Any, project_id: str, now: datetime) -> Optional[bool]:
    """Evaluate the project's change windows; ``None`` when evaluation FAILED
    (the caller fails closed on None)."""
    try:
        rows = _rows(await _query(adapter, _SELECT_ENABLED_WINDOWS_SQL, {"project_id": str(project_id)}))
        # Dictionaries BEFORE the pure evaluator (parse_window_row reads by key
        # — the same fail-open trap routers.approvals documents).
        window_dicts = [_row_map(row, _WINDOW_COLUMNS) for row in rows]
        # evaluate_rules DEMANDS an aware instant (it raises on naive); the
        # engine's house clock is naive UTC, so localize at this boundary.
        moment = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        evaluation = cw.evaluate_rules(moment, window_dicts)
        return (not evaluation.configured) or bool(evaluation.in_window)
    except Exception as exc:  # noqa: BLE001 - unknown window state defers
        logger.warning("autonomy: window evaluation failed for %s: %s", project_id, exc)
        return None


async def maybe_auto_approve(
    proposal_id: str,
    *,
    adapter: Any = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Evaluate ONE proposal for earned auto-approval; act only when ELIGIBLE.

    Never raises: every path returns a disclosed descriptor
    (``{"auto_approved": bool, "reason"/"reasons": ...}``). Called best-effort
    from ``services.gates.result_store.attach_gate_report`` after each gate
    attaches, so the LAST gate to land is what tips an eligible proposal over.
    """
    ident = str(proposal_id or "").strip()
    descriptor: Dict[str, Any] = {"auto_approved": False, "proposal_id": ident}
    if not ident:
        descriptor["reason"] = "no proposal_id supplied"
        return descriptor

    db = adapter if adapter is not None else _current_adapter()
    if db is None:
        descriptor["reason"] = "database unavailable in this process"
        return descriptor

    try:
        moment = now or _naive_utc_now()
        rows = _rows(await _query(db, _CLASSIFY_PROPOSAL_SQL, {"proposal_id": ident}))
        if not rows:
            descriptor["reason"] = "proposal_not_found"
            return descriptor
        record = _row_map(
            rows[0],
            ("project_id", "status", "class_key", "class_category", "title", "summary", "diff_unified"),
        )
        project_id = str(record.get("project_id") or "")
        status = str(record.get("status") or "")
        class_key = str(record.get("class_key") or "").strip()
        descriptor.update({"project_id": project_id, "status": status})
        if status not in DECIDABLE_STATUSES:
            descriptor["reason"] = "status_not_decidable"
            return descriptor
        if not class_key:
            descriptor["reason"] = "unclassified"
            return descriptor
        descriptor["class_key"] = class_key

        settings = await fetch_settings(db, project_id)
        descriptor["level"] = settings.level
        if not settings.configured or settings.level < LEVEL_AUTO_WHITELISTED:
            descriptor["reason"] = REASON_LEVEL_BELOW_AUTO
            return descriptor

        entry = await find_whitelist_entry(db, project_id, class_key)
        streak = await fetch_streak(db, project_id, class_key)
        streak_count = int(streak.get("consecutive_approvals") or 0)
        descriptor.update(
            {
                "threshold": settings.auto_after_n_approvals,
                "streak": streak_count,
                "category": (entry or {}).get("category"),
            }
        )

        gate_rows = _rows(await _query(db, _GATE_READ_SQL, {"proposal_id": ident}))
        verdicts = latest_gate_verdicts(gate_rows)
        window_open = await _window_open(db, project_id, moment)

        decision = decide_auto_approval(
            settings=settings,
            entry=entry,
            streak_count=streak_count,
            verdicts=verdicts,
            window_open=window_open,
            has_draft=_has_draft_content(record),
            status=status,
        )
        if not decision.auto_approved:
            descriptor["reason"] = decision.primary_reason
            descriptor["reasons"] = decision.reasons
            logger.info(
                "autonomy: proposal %s deferred (%s)", ident, ", ".join(decision.reasons)
            )
            return descriptor

        # -- ELIGIBLE: the race-guarded write --------------------------------
        await _query(
            db,
            _AUTO_DECIDE_UPDATE_SQL,
            {
                "id": ident,
                "status": "approved",
                "approved_by": AUTO_APPROVER_ID,
                "approved_at": moment,
                "window_ok": True,
                "updated_at": moment,
            },
            write=True,
        )
        stored = _rows(await _query(db, _REREAD_DECISION_SQL, {"proposal_id": ident}))
        stored_record = _row_map(stored[0], ("status", "approved_by")) if stored else {}
        if (
            str(stored_record.get("status") or "") != "approved"
            or str(stored_record.get("approved_by") or "") != AUTO_APPROVER_ID
        ):
            # Somebody decided between our read and our write (or our write
            # missed entirely). Back off WITHOUT auditing over them.
            descriptor["reason"] = "lost_race"
            descriptor["status"] = stored_record.get("status")
            return descriptor

        audit_ok = await _write_audit(
            db,
            user_id=AUTO_APPROVER_ID,
            action=ACTION_AUTO_APPROVED,
            resource_type="remediation_proposal",
            resource_id=ident,
            details={
                "project_id": project_id,
                "class_key": class_key,
                "category": descriptor.get("category"),
                "level": settings.level,
                "threshold": settings.auto_after_n_approvals,
                "streak": streak_count,
                "auto": True,
                "latest_gate_verdicts": verdicts,
            },
        )
        if not audit_ok:
            # Compensate, exactly like the human approval path: an UNAUDITED
            # approval is the failure mode this wave exists to prevent.
            logger.error("autonomy: audit write failed for %s — compensating", ident)
            try:
                await _query(
                    db,
                    _AUTO_REVERT_SQL,
                    {"id": ident, "status": status, "updated_at": _naive_utc_now()},
                    write=True,
                )
            except Exception as exc:  # noqa: BLE001
                descriptor["reason"] = "audit_failed_and_revert_failed"
                descriptor["detail"] = str(exc)[:200]
                return descriptor
            descriptor["reason"] = "audit_failed_compensated"
            return descriptor

        await record_auto_approval(db, project_id, class_key)

        # B-1 (kanban t_a741618b): hand the auto-approved proposal to the apply
        # executor. Reached ONLY when decision.auto_approved is True, which by
        # construction means the category is whitelisted AND eligible at this
        # project's level - so "autonomy enqueues only for change classes it
        # deems execution-safe" holds structurally. Best effort: a broker fault
        # leaves the row durably approved and fail-closed (no apply happens);
        # the descriptor discloses whether the enqueue landed. Lazy import per
        # the result_store.py precedent - importing this module must never drag
        # in the worker/storage stack.
        apply_queued = False
        try:
            import celery_worker

            celery_worker.remediation_apply.delay(ident)
            apply_queued = True
        except Exception as exc:  # noqa: BLE001 - disclosed, never raised
            logger.warning("autonomy: apply not queued for auto-approved %s: %s", ident, exc)
        descriptor["apply_queued"] = apply_queued

        logger.info(
            "autonomy: proposal %s AUTO-APPROVED (class=%s level=%d streak=%d>=%d)",
            ident, class_key, settings.level, streak_count, settings.auto_after_n_approvals,
        )
        descriptor.update(
            {
                "auto_approved": True,
                "approved_by": AUTO_APPROVER_ID,
                "approved_at": _timestamp_iso(moment),
                "reasons": [],
            }
        )
        return descriptor
    except Exception as exc:  # noqa: BLE001 - the engine never raises upward
        logger.warning("autonomy: auto-approval evaluation crashed for %s: %s", ident, exc)
        descriptor["reason"] = f"internal_error: {type(exc).__name__}"
        return descriptor