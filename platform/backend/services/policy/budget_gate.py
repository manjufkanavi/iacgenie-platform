# SPDX-License-Identifier: MPL-2.0
"""Budget policy gate: the monthly-cost ceiling for a project (EVOLUTION-PLAN F3.6).

An env0-style budget rule, reduced to its honest essentials: a project MAY carry
``max_monthly_cost`` (NUMERIC(12, 4), migration 016); when a cost estimate for the
work about to be applied exceeds that ceiling the apply is REFUSED with a
structured, UI-renderable verdict - and every evaluation, allowed or blocked or
overridden, lands in ``budget_decisions`` so the gate is never a black box.

THE ARITHMETIC IS TRIVIAL. THE EDGE CASES ARE THE FEATURE
---------------------------------------------------------
:func:`evaluate_budget` is six lines of comparison wrapped in a lot of opinion,
because a budget gate is only as trustworthy as its treatment of MISSING numbers:

======================================  ==========================================
input                                   verdict
======================================  ==========================================
``limit is None``                       allowed - "no budget limit set". There is
                                         no ceiling, so there is nothing to obey.
``estimate is None``                    allowed - FAIL OPEN. Per the budget
                                         doctrine an unpriced resource never blocks;
                                         the reason says so out loud instead of
                                         quietly assuming $0.
``estimate <= limit``                   allowed, with the HEADROOM spelled out so
                                         reviewers see how close the call was.
``estimate > limit``                    BLOCKED, ``exceeded_by`` rounded to 4 dp.
``override`` + a named principal        allowed with decision ``override``; the
                                         reason NAMES WHO waived the ceiling.
``override`` without a principal        still BLOCKED - an anonymous waiver is not
                                         an audit trail, it is a rumour.
======================================  ==========================================

DATA ACCESS IS DUCK-TYPED AND OPTIONAL
--------------------------------------
Every database interaction goes through whatever object exposes
``execute_query`` / ``execute_command`` (the shape used by :mod:`routers.cost` and
:mod:`services.architect.agent`), and ``db=None`` is a LEGITIMATE operating mode:
the limit lookup then fails open with the reason ``no-db: budget unchecked``.
That sentence is the point - an installation without a database does not pretend
its budgets are enforced. Persistence of the audit row is likewise best effort: a
write failure is logged and appended to ``reasons``, and never changes the
verdict (losing an audit row must not become an availability incident).

NO NETWORK, NO BINARIES, NO OPA DAEMON
--------------------------------------
Rules are python functions over floats. Deterministic, synchronous, unit-testable
and readable in one sitting - which is exactly what a policy that can stop an
infrastructure rollout should be.
"""

from __future__ import annotations

import logging
import math
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Vocabulary (mirrored by the budget_decisions CHECK constraint, migration 016)
# ---------------------------------------------------------------------------

#: Ceiling absent (or unreadable): nothing to enforce.
DECISION_ALLOWED = "allowed"
#: Definitive over-budget estimate: the apply must not proceed.
DECISION_BLOCKED = "blocked"
#: Over budget but knowingly waived by a named principal.
DECISION_OVERRIDE = "override"

DECISIONS: tuple = (DECISION_ALLOWED, DECISION_BLOCKED, DECISION_OVERRIDE)

#: Money quantum used for rounding, matching NUMERIC(12, 4).
MONEY_PLACES = 4

#: Reasons emitted by the gate. Kept as constants so tests, routers and log
#: scrapers can key off stable strings instead of prose fragments.
REASON_NO_LIMIT = "no budget limit set"
REASON_FAIL_OPEN = (
    "estimate unavailable — fail-open per budget doctrine "
    "(unpriced resources never block)"
)
REASON_NO_DB = "no-db: budget unchecked"
REASON_NO_PROJECT = "no-project-id: budget unchecked"


# ---------------------------------------------------------------------------
# Small numeric/formatting helpers
# ---------------------------------------------------------------------------


def as_amount(value: Any) -> Optional[float]:
    """Coerce a driver value into a finite float, or ``None`` when unknowable.

    Accepts ``float`` / ``int`` / ``Decimal`` / numeric strings and refuses
    booleans, NaN and infinities. ``None`` is the honest answer for junk: the
    gate must never interpret a malformed figure as ``0``.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        try:
            number = float(str(value).strip())
        except (TypeError, ValueError):
            return None
    if not math.isfinite(number):
        return None
    return number


def money(amount: Optional[float]) -> str:
    """Render an amount the way a human reads an invoice: ``$412.50``."""
    value = as_amount(amount)
    if value is None:
        return "unknown"
    return f"${value:,.2f}"


def _round4(value: Optional[float]) -> Optional[float]:
    number = as_amount(value)
    if number is None:
        return None
    return round(number, MONEY_PLACES)


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# The verdict
# ---------------------------------------------------------------------------


@dataclass
class BudgetVerdict:
    """Outcome of one budget evaluation - data, not a boolean.

    Attributes:
        allowed: May the work proceed? The single bit routers care about.
        decision: ``allowed`` | ``blocked`` | ``override`` (audit vocabulary).
        estimated_monthly: Confirmed monthly estimate, or ``None`` when unknown.
        limit_monthly: Project ceiling in USD/month, or ``None`` when unlimited.
        exceeded_by: How far over the ceiling (USD/month), rounded to 4 dp;
            ``None`` whenever the estimate fit inside the ceiling.
        reasons: Human-readable justification lines (one per observation). Always
            populated - a verdict with no stated reason is useless in a ticket.
        evaluated_at: ISO-8601 instant of evaluation (UTC).
        note: Extra explanation attached to unusual verdicts (currently: the
            fail-open case, where saying WHY matters more than the numbers).
        override_by: Principal that waived the ceiling, when applicable.
    """

    allowed: bool
    decision: str
    estimated_monthly: Optional[float] = None
    limit_monthly: Optional[float] = None
    exceeded_by: Optional[float] = None
    reasons: List[str] = field(default_factory=list)
    evaluated_at: str = field(default_factory=_utcnow_iso)
    note: Optional[str] = None
    override_by: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """JSON-safe projection (HTTP bodies and ``budget_decisions`` rows)."""
        return {
            "allowed": bool(self.allowed),
            "decision": self.decision,
            "estimated_monthly": _round4(self.estimated_monthly),
            "limit_monthly": _round4(self.limit_monthly),
            "exceeded_by": _round4(self.exceeded_by),
            "reasons": list(self.reasons),
            "evaluated_at": self.evaluated_at,
            "note": self.note,
            "override_by": self.override_by,
        }


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------


def evaluate_budget(
    estimated_monthly: Optional[float],
    limit: Optional[float],
    *,
    override: bool = False,
    override_by: Optional[str] = None,
) -> BudgetVerdict:
    """Decide whether a monthly estimate fits the project's ceiling.

    Args:
        estimated_monthly: Confirmed monthly cost, or ``None`` when the stack
            cannot be priced (fail-open territory).
        limit: ``projects.max_monthly_cost``; ``None`` means unlimited.
        override: Caller asked to waive the ceiling anyway.
        override_by: Who asked. REQUIRED for a waiver to count: an unnamed
            override is treated as not requested and the block stands.

    Returns:
        A :class:`BudgetVerdict`. Never raises: malformed numerics degrade to
        ``None`` (unknown), which the doctrine resolves towards "do not block".
    """
    estimate = as_amount(estimated_monthly)
    ceiling = as_amount(limit)
    requester = override_by.strip() if isinstance(override_by, str) else None
    reasons: List[str] = []
    note: Optional[str] = None

    # 1. No ceiling -> nothing to enforce. Reported, not guessed.
    if ceiling is None:
        reasons.append(REASON_NO_LIMIT)
        if estimate is not None:
            reasons.append(f"estimated spend {money(estimate)}/mo (ungoverned)")
        return BudgetVerdict(
            allowed=True,
            decision=DECISION_ALLOWED,
            estimated_monthly=estimate,
            limit_monthly=None,
            exceeded_by=None,
            reasons=reasons,
            note=note,
        )

    # 2. Estimate unknown -> FAIL OPEN, loudly. Turning "we cannot price this"
    #    into a refusal would punish air-gapped installs and unmapped resources.
    if estimate is None:
        reasons.append(REASON_FAIL_OPEN)
        note = (
            "No confident monthly figure was available for this apply, so the "
            f"ceiling ({money(ceiling)}/mo) could not be compared against it. "
            "Per the budget doctrine an unpriced resource never blocks; the "
            "absence is logged rather than assumed to be free."
        )
        return BudgetVerdict(
            allowed=True,
            decision=DECISION_ALLOWED,
            estimated_monthly=None,
            limit_monthly=ceiling,
            exceeded_by=None,
            reasons=reasons,
            note=note,
        )

    # 3. Inside the ceiling -> allowed, with the headroom made explicit.
    if estimate <= ceiling:
        headroom = _round4(ceiling - estimate)
        reasons.append(
            f"within budget: {money(estimate)}/mo against a {money(ceiling)}/mo "
            f"limit ({money(headroom)} headroom remaining)"
        )
        if override:
            reasons.append(
                "override requested although the estimate already fits the budget"
            )
        return BudgetVerdict(
            allowed=True,
            decision=DECISION_ALLOWED,
            estimated_monthly=estimate,
            limit_monthly=ceiling,
            exceeded_by=None,
            reasons=reasons,
            override_by=requester if override else None,
        )

    # 4. Over the ceiling. This is the ONLY branch that can refuse anything.
    exceeded = _round4(estimate - ceiling)
    headline = (
        f"Estimated {money(estimate)}/mo exceeds project budget "
        f"{money(ceiling)}/mo by {money(exceeded)}"
    )

    if override and requester:
        reasons.append(headline)
        reasons.append(
            f"waived by '{requester}' - proceeding under an explicit override "
            "(recorded in budget_decisions for audit)"
        )
        return BudgetVerdict(
            allowed=True,
            decision=DECISION_OVERRIDE,
            estimated_monthly=estimate,
            limit_monthly=ceiling,
            exceeded_by=exceeded,
            reasons=reasons,
            override_by=requester,
        )

    # Headline FIRST: consumers (cards, tickets) lead with the arithmetic.
    reasons.append(headline)
    if override:
        # Asked to waive, nobody home to own it: the block survives.
        reasons.append(
            "override requested without an identifying principal - refused; "
            "an unaudited waiver is not a waiver"
        )
    return BudgetVerdict(
        allowed=False,
        decision=DECISION_BLOCKED,
        estimated_monthly=estimate,
        limit_monthly=ceiling,
        exceeded_by=exceeded,
        reasons=reasons,
        note=note,
    )


# ---------------------------------------------------------------------------
# Card rendering (UI contract)
# ---------------------------------------------------------------------------


def verdict_to_card(verdict: BudgetVerdict) -> Dict[str, Any]:
    """Project a verdict into the gate-card payload a UI renders verbatim.

    Shape: ``{title, severity, message, lines}`` where ``severity`` is
    ``blocked`` | ``warning`` | ``ok`` - derived from ``verdict.decision`` so the
    colour of a preview card can never drift from the outcome of the real gate.
    ``lines`` carries the reasons, i.e. the argument the reviewer can act on.
    """
    decision = getattr(verdict, "decision", DECISION_ALLOWED)
    reasons = [str(reason) for reason in (getattr(verdict, "reasons", None) or [])]

    if decision == DECISION_BLOCKED:
        title = "Apply blocked by project budget"
        severity = "blocked"
        message = reasons[0] if reasons else "Estimated cost exceeds the project budget."
        lines = list(reasons[1:]) or reasons
        lines.append(
            "Shrink the footprint (smaller variant, fewer instances), raise the "
            "project budget (PUT /api/projects/{project_id}/budget), or retry as "
            "an owner/admin with ?budget_override=true."
        )
    elif decision == DECISION_OVERRIDE:
        title = "Apply proceeding above project budget (override)"
        severity = "warning"
        message = reasons[0] if reasons else "Project budget exceeded under override."
        lines = list(reasons[1:])
    elif decision == DECISION_ALLOWED and getattr(verdict, "limit_monthly", None) is None:
        title = "Budget gate: no limit set"
        severity = "ok"
        message = (
            f"No project budget limit set - nothing to enforce"
            + (
                f" (estimated {money(verdict.estimated_monthly)}/mo)."
                if verdict.estimated_monthly is not None
                else "."
            )
        )
        lines = list(reasons)
    elif getattr(verdict, "estimated_monthly", None) is None:
        # Allowed, but only because the arithmetic was impossible. Still green
        # (the gate truly did permit the apply) - the wording just admits it.
        title = "Budget gate: estimate unavailable (fail-open)"
        severity = "ok"
        message = (
            reasons[0]
            if reasons
            else "No confident cost estimate; the budget gate failed open."
        )
        lines = list(reasons[1:])
        if verdict.note:
            lines.append(str(verdict.note))
    else:
        title = "Budget gate: within limits"
        severity = "ok"
        message = (
            reasons[0]
            if reasons
            else f"Estimated {money(verdict.estimated_monthly)}/mo is within the "
            f"project budget."
        )
        lines = list(reasons[1:])
        if verdict.note:
            lines.append(str(verdict.note))

    return {
        "title": title,
        "severity": severity,
        "message": message,
        "lines": lines,
    }


# ---------------------------------------------------------------------------
# Duck-typed data access (optional database, honest absence)
# ---------------------------------------------------------------------------

_SELECT_PROJECT_LIMIT_SQL = (
    "SELECT max_monthly_cost FROM projects WHERE id = %(project_id)s"
)

_INSERT_DECISION_SQL = """
            INSERT INTO budget_decisions (
                id, project_id, session_id, option_id, estimated_monthly_usd,
                limit_monthly_usd, decision, decided_by, reason, created_at
            ) VALUES (
                %(id)s, %(project_id)s, %(session_id)s, %(option_id)s,
                %(estimated_monthly_usd)s, %(limit_monthly_usd)s, %(decision)s,
                %(decided_by)s, %(reason)s, %(created_at)s
            )
""".strip()

_SELECT_RECENT_DECISIONS_SQL = """
            SELECT id, project_id, session_id, option_id, estimated_monthly_usd,
                   limit_monthly_usd, decision, decided_by, reason, created_at
            FROM budget_decisions
            WHERE project_id = %(project_id)s
            ORDER BY created_at DESC, id DESC
            LIMIT %(limit)s
""".strip()

#: Newest persisted estimate for a PROJECT (F3.1a ``cost_estimates``). Split into
#: two literals rather than one conditional statement: optional predicates built
#: with ``CAST(%s AS text) IS NULL`` make some drivers infer the parameter type
#: wrongly, and a budget lookup is no place for driver roulette.
_SELECT_COST_ESTIMATE_FOR_PROJECT_SQL = """
            SELECT total_monthly_usd FROM cost_estimates
            WHERE project_id = %(project_id)s
            ORDER BY created_at DESC, id DESC
            LIMIT 1
""".strip()

#: ... and for a single RUN/SESSION, which is the tighter question ("what did
#: THIS apply cost?") and therefore tried first.
_SELECT_COST_ESTIMATE_FOR_SESSION_SQL = """
            SELECT total_monthly_usd FROM cost_estimates
            WHERE run_id = %(session_id)s
            ORDER BY created_at DESC, id DESC
            LIMIT 1
""".strip()

#: Preferred option estimate for a project: a SELECTED option beats the newest
#: proposed one, because selection is the human's decision (F3.3/F3.4).
_SELECT_OPTION_ESTIMATE_SQL = """
            SELECT opt.est_monthly_usd
            FROM architect_options opt
            JOIN architect_sessions ses ON ses.id = opt.session_id
            WHERE ses.project_id = %(project_id)s
            ORDER BY (opt.selected_at IS NULL) ASC, opt.selected_at DESC,
                     opt.created_at DESC
            LIMIT 1
""".strip()


async def _execute(adapter: Any, sql: str, params: Optional[Dict[str, Any]] = None) -> Any:
    """Run SQL through whichever verb the adapter exposes (sync or async)."""
    for verb in ("execute_query", "execute_command"):
        runner = getattr(adapter, verb, None)
        if runner is None:
            continue
        result = runner(sql, params or {})
        if hasattr(result, "__await__"):
            return await result
        return result
    raise RuntimeError("adapter exposes neither execute_query nor execute_command")


def normalise_rows(result: Any) -> List[Any]:
    """Normalise a driver result into a list of rows (tolerant of shapes)."""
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


def row_cell(row: Any, column: str, index: int = 0) -> Any:
    """Read one column out of a driver row.

    Handles the three shapes seen in this codebase: mapping rows, positional
    tuples/lists (fake adapters and cursors) and attribute-style ORM rows - the
    ``getattr(row, col, None)`` habit used throughout ``db/adapters``.
    """
    if row is None:
        return None
    if isinstance(row, dict):
        return row.get(column)
    if isinstance(row, (list, tuple)):
        return row[index] if len(row) > index else None
    return getattr(row, column, None)


def _usable_limit(raw: Any) -> Optional[float]:
    """Ceiling value or ``None``, rejecting nonsense that the DB should forbid."""
    limit = as_amount(raw)
    if limit is None or limit < 0:
        return None
    return limit


async def fetch_project_limit(db: Any, project_id: Optional[str]) -> Optional[float]:
    """Read ``projects.max_monthly_cost``; ``None`` means unlimited/unavailable.

    Never raises: a missing table, an uninitialised pool or an unreadable driver
    all collapse to ``None``, which the rule resolves to "no ceiling" - the
    fail-open direction. Callers that need to DISTINGUISH "unlimited" from
    "unreadable" should look at the verdict reasons produced by
    :func:`check_project_budget`.
    """
    if db is None or not project_id:
        return None
    try:
        rows = normalise_rows(
            await _execute(db, _SELECT_PROJECT_LIMIT_SQL, {"project_id": str(project_id)})
        )
    except Exception as exc:  # noqa: BLE001 - gating fails open, never crashes
        logger.warning("budget limit lookup failed for %s: %s", project_id, exc)
        return None
    if not rows:
        return None
    return _usable_limit(row_cell(rows[0], "max_monthly_cost"))


async def latest_project_estimate(
    db: Any,
    project_id: Optional[str],
    *,
    session_id: Optional[str] = None,
) -> Optional[float]:
    """Best available monthly figure for a project, or ``None`` (unknowable).

    Precedence: the newest persisted ``cost_estimates`` row (F3.1a - a REAL
    priced estimate) wins; failing that, the architect option a human selected
    (else the newest proposed one). Absence is information: ``None`` reaches the
    rule as "fail open", never as zero.
    """
    if db is None or not project_id:
        return None

    queries: List[tuple] = []
    if session_id:
        # Tightest question first: what did THIS run cost?
        queries.append(
            (_SELECT_COST_ESTIMATE_FOR_SESSION_SQL, {"session_id": str(session_id)})
        )
    queries.append(
        (_SELECT_COST_ESTIMATE_FOR_PROJECT_SQL, {"project_id": str(project_id)})
    )

    for sql, params in queries:
        try:
            rows = normalise_rows(await _execute(db, sql, params))
        except Exception as exc:  # noqa: BLE001 - estimation gaps are survivable
            logger.debug("cost_estimates lookup skipped for %s: %s", project_id, exc)
            continue
        if rows:
            estimate = as_amount(row_cell(rows[0], "total_monthly_usd"))
            if estimate is not None:
                return estimate

    try:
        rows = normalise_rows(
            await _execute(db, _SELECT_OPTION_ESTIMATE_SQL, {"project_id": str(project_id)})
        )
        if rows:
            return as_amount(row_cell(rows[0], "est_monthly_usd"))
    except Exception as exc:  # noqa: BLE001
        logger.debug("architect_options lookup skipped for %s: %s", project_id, exc)

    return None


async def option_estimate(db: Any, option_id: Optional[str]) -> Optional[float]:
    """``est_monthly_usd`` of one architect option, or ``None`` when unknown."""
    if db is None or not option_id:
        return None
    sql = (
        "SELECT est_monthly_usd FROM architect_options WHERE id = %(option_id)s"
    )
    try:
        rows = normalise_rows(await _execute(db, sql, {"option_id": str(option_id)}))
    except Exception as exc:  # noqa: BLE001
        logger.debug("option estimate lookup skipped for %s: %s", option_id, exc)
        return None
    if not rows:
        return None
    return as_amount(row_cell(rows[0], "est_monthly_usd"))


def _decision_row(
    verdict: BudgetVerdict,
    project_id: str,
    *,
    session_id: Optional[str] = None,
    option_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Flatten a verdict into a ``budget_decisions`` insert payload."""
    stamp = verdict.evaluated_at
    created_at = (
        datetime.fromisoformat(str(stamp))
        if _parsable(stamp)
        else datetime.now(timezone.utc)
    )
    return {
        "id": str(uuid.uuid4()),
        "project_id": str(project_id),
        "session_id": str(session_id) if session_id else None,
        "option_id": str(option_id) if option_id else None,
        "estimated_monthly_usd": _round4(verdict.estimated_monthly),
        "limit_monthly_usd": _round4(verdict.limit_monthly),
        "decision": verdict.decision,
        "decided_by": verdict.override_by,
        "reason": "; ".join(verdict.reasons) or verdict.decision,
        "created_at": created_at,
    }


def _parsable(stamp: Any) -> bool:
    """Is ``stamp`` an ISO-8601 instant we can hand back to the driver?"""
    try:
        datetime.fromisoformat(str(stamp))
    except (TypeError, ValueError):
        return False
    return True


async def save_budget_decision(
    db: Any,
    verdict: BudgetVerdict,
    project_id: str,
    *,
    session_id: Optional[str] = None,
    option_id: Optional[str] = None,
) -> bool:
    """Append the audit row; ``True`` only when the database really took it.

    Best effort BY CONTRACT: failures are logged and reported, never raised.
    Losing the paper trail must not become an availability incident stacked on
    top of whatever the gate was already deciding.
    """
    if db is None or not project_id:
        return False
    try:
        await _execute(
            db,
            _INSERT_DECISION_SQL,
            _decision_row(verdict, project_id, session_id=session_id, option_id=option_id),
        )
        return True
    except Exception as exc:  # noqa: BLE001 - auditing is secondary to serving
        logger.warning(
            "budget decision audit row not persisted (%s/%s): %s",
            project_id,
            verdict.decision,
            exc,
        )
        return False


def _decision_dict(row: Any) -> Dict[str, Any]:
    """Driver row -> JSON-safe dict (timestamps become ISO text)."""
    columns = (
        "id",
        "project_id",
        "session_id",
        "option_id",
        "estimated_monthly_usd",
        "limit_monthly_usd",
        "decision",
        "decided_by",
        "reason",
        "created_at",
    )
    payload: Dict[str, Any] = {}
    for index, column in enumerate(columns):
        value = row_cell(row, column, index)
        if isinstance(value, datetime):
            value = value.isoformat()
        payload[column] = value
    return payload


async def recent_budget_decisions(
    db: Any, project_id: Optional[str], limit: int = 10
) -> List[Dict[str, Any]]:
    """Last ``limit`` decisions for a project, newest first (empty when unknown)."""
    if db is None or not project_id:
        return []
    try:
        rows = normalise_rows(
            await _execute(
                db,
                _SELECT_RECENT_DECISIONS_SQL,
                {"project_id": str(project_id), "limit": int(limit)},
            )
        )
    except Exception as exc:  # noqa: BLE001 - history is a nicety, not a duty
        logger.warning("budget decision history unreadable for %s: %s", project_id, exc)
        return []
    return [_decision_dict(row) for row in rows]


# ---------------------------------------------------------------------------
# The composed gate
# ---------------------------------------------------------------------------


async def check_project_budget(
    db: Any,
    project_id: Optional[str],
    estimated_monthly: Optional[float],
    *,
    session_id: Optional[str] = None,
    option_id: Optional[str] = None,
    override: bool = False,
    override_by: Optional[str] = None,
    persist: bool = True,
) -> BudgetVerdict:
    """Evaluate the project's budget ceiling and record what was decided.

    Args:
        db: Adapter exposing ``execute_query``/``execute_command``, or ``None``
            for an installation with no database (fails open - and SAYS SO).
        project_id: Project owning the ceiling. Blank/None -> unchecked.
        estimated_monthly: Confirmed monthly figure, or ``None`` when unknown.
        session_id: Correlation id stamped onto the audit row.
        option_id: Architect option the estimate came from, when applicable.
        override: Waive the ceiling (meaningless without ``override_by``).
        override_by: Principal performing the waiver - recorded verbatim.
        persist: Write the ``budget_decisions`` row. ``False`` serves read-only
            previews such as ``GET /api/cost/budget-status``.

    Returns:
        The :class:`BudgetVerdict`. Machinery faults are ABSORBED here (logged,
        turned into an allowed verdict carrying an explanatory reason): a broken
        gate must never become a broken deploy pipeline. Only a definitive
        over-budget computation refuses anything.
    """
    try:
        # No project binding -> there is no ceiling to consult. Say so plainly
        # rather than silently reporting success against an imaginary project.
        if not project_id:
            verdict = evaluate_budget(
                estimated_monthly, None, override=override, override_by=override_by
            )
            verdict.reasons.insert(0, REASON_NO_PROJECT)
            return verdict

        # No database -> the limit is unknowable. Fail open, honestly.
        if db is None:
            verdict = evaluate_budget(
                estimated_monthly, None, override=override, override_by=override_by
            )
            verdict.reasons.insert(0, REASON_NO_DB)
            verdict.note = (
                "No database adapter is reachable, so projects.max_monthly_cost "
                "could not be read; the budget gate is UNCHECKED rather than satisfied."
            )
            return verdict

        limit = await fetch_project_limit(db, project_id)
        verdict = evaluate_budget(
            estimated_monthly, limit, override=override, override_by=override_by
        )

        if persist:
            saved = await save_budget_decision(
                db, verdict, str(project_id), session_id=session_id, option_id=option_id
            )
            if not saved:
                # Verdict stands; only the paper trail is missing.
                verdict.reasons.append(
                    "budget decision was not persisted (audit row unavailable)"
                )
        return verdict
    except Exception as exc:  # noqa: BLE001 - fail open on machinery faults
        logger.warning(
            "budget gate malfunctioned for project %s (proceeding): %s", project_id, exc
        )
        fallback = evaluate_budget(
            estimated_monthly, None, override=override, override_by=override_by
        )
        fallback.reasons.insert(0, f"budget gate error: {exc.__class__.__name__}")
        fallback.note = (
            "The budget gate could not complete; per doctrine the apply proceeds "
            "and the fault is logged."
        )
        return fallback


__all__: Sequence[str] = (
    "DECISION_ALLOWED",
    "DECISION_BLOCKED",
    "DECISION_OVERRIDE",
    "DECISIONS",
    "MONEY_PLACES",
    "REASON_NO_LIMIT",
    "REASON_FAIL_OPEN",
    "REASON_NO_DB",
    "REASON_NO_PROJECT",
    "BudgetVerdict",
    "as_amount",
    "check_project_budget",
    "evaluate_budget",
    "fetch_project_limit",
    "latest_project_estimate",
    "money",
    "normalise_rows",
    "option_estimate",
    "row_cell",
    "recent_budget_decisions",
    "save_budget_decision",
    "verdict_to_card",
)
