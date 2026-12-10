# SPDX-License-Identifier: MPL-2.0
"""Change-window evaluation for the guarded remediation loop (EVOLUTION-PLAN F7.8).

Pure functions only: no database, no clock reads, no framework imports. The
router injects ``now``; the tests freeze it. Wall-clock-dependent approval
logic is how teams accidentally ship "sometimes you can approve".

THE TWO CONTRACTS THIS MODULE SERVES
------------------------------------
1. **The frontend preview** (``platform/frontend/pipeline/changeWindow.ts``):
   positive allow-list rules ``{days, start, end, timezone}`` with JS day
   numbering (0 = Sunday … 6 = Saturday), half-open ``[start, end)`` spans and
   ``end <= start`` meaning "crosses midnight". :func:`evaluate_rules` mirrors
   that semantics EXACTLY for interval schedules, so the Proposal Card banner
   and the server's verdict agree whenever the schedule is well-formed.
2. **The stored schedule** (``change_windows`` table, migration 029): the
   evolution plan pins ``(project_id, cron_expr, timezone, emergency_roles[])``,
   so cron-shaped schedules are first-class here. A cron row means "each fire
   OPENS a window that stays open for ``duration_minutes``": the moment ``T``
   is inside iff some fire ``F`` satisfies ``F <= T < F + duration`` (computed
   in the row's timezone). ``"0 9 * * 1-5"`` with a 480-minute duration is
   weekdays 09:00-17:00 — the plan's "no prod applies Fri 18:00-Mon 09:00"
   example expressed as cron.

ONE DELIBERATE DEVIATION FROM THE FRONTEND: MALFORMED INPUT FAILS CLOSED HERE.
The frontend IGNORES unparsable rules (a UI affordance — a broken banner must
not brick the page). The backend is the enforcement point: a schedule row that
cannot be read (bad clock, bad cron, unknown timezone) contributes NOTHING to
"inside the window" while the project still counts as RESTRICTED, so an
unreadable window denies approval instead of silently granting it. Creation
(:mod:`routers.approvals`) validates eagerly, so malformed rows are an
administrator accident, not a bypass.

Day numbering: storage/display follow the frontend (0 = Sunday). Python's
``date.weekday()`` is Monday-first, so :func:`js_day_of_week` translates.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------------------
# Labels — byte-for-byte the frontend's constants so banners never disagree.
# ---------------------------------------------------------------------------

WINDOW_UNCONFIGURED_LABEL = "No change-window restrictions configured."
WINDOW_INSIDE_LABEL = "Inside change window."
WINDOW_OUTSIDE_LABEL = "Outside change window — requires emergency approver."

#: Upper bound on how far back a cron evaluation scans for the most recent
#: fire (7 days). Durations are validated <= 10080 minutes at creation; the
#: cap keeps a pathological row from turning one evaluation into a loop.
MAX_FIRE_SCAN_MINUTES = 10080

_CLOCK_RE = re.compile(r"^(\d{1,2}):(\d{1,2})$")


# ---------------------------------------------------------------------------
# Small parsers (mirrors of changeWindow.ts, hardened)
# ---------------------------------------------------------------------------


def parse_clock(value: Any) -> Optional[int]:
    """Minutes since local midnight, or ``None`` when not a real clock time."""
    if not isinstance(value, str):
        return None
    match = _CLOCK_RE.match(value.strip())
    if not match:
        return None
    hours, minutes = int(match.group(1)), int(match.group(2))
    if hours > 23 or minutes > 59:
        return None
    return hours * 60 + minutes


def format_clock(minutes: int) -> str:
    """Inverse of :func:`parse_clock` for display synthesis."""
    minutes %= 24 * 60
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def normalize_days(value: Any) -> List[int]:
    """Valid JS day numbers (0-6) from a list/JSON cell; junk entries dropped."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return []
    if not isinstance(value, (list, tuple)):
        return []
    seen: List[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int):
            continue
        if 0 <= item <= 6 and item not in seen:
            seen.append(item)
    return sorted(seen)


def js_day_of_week(day: date) -> int:
    """Python's Monday-first weekday translated to the frontend's Sunday-first."""
    return (day.weekday() + 1) % 7


def decode_json_cell(value: Any) -> Any:
    """Parse a JSON TEXT column defensively (``None``/garbage => ``None``)."""
    if value in (None, ""):
        return None
    if isinstance(value, (list, dict)):
        return value
    if isinstance(value, (bytes, bytearray)):
        try:
            value = value.decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            return None
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return None
    return None


# ---------------------------------------------------------------------------
# Cron (five fields: minute hour dom month dow) — no third-party dependency
# ---------------------------------------------------------------------------

_FIELD_RANGES = (
    (0, 59),   # minute
    (0, 23),   # hour
    (1, 31),   # day of month
    (1, 12),   # month
    (0, 7),    # day of week (7 ≡ Sunday, Vixie cron tradition)
)

#: Vixie-cron abbreviation tables (three-letter, case-insensitive). Names are
#: accepted for SINGLE values only — ranges/steps with names ("mon-fri/2") are
#: refused rather than half-understood.
_MONTH_NAMES = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_DOW_NAMES = {
    "sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6,
}


class CronSyntaxError(ValueError):
    """Raised when a five-field cron expression cannot be understood."""


@dataclass(frozen=True)
class _CronField:
    values: frozenset
    restricted: bool  # False only for a bare "*" (drives the Vixie dom/dow OR)


def _named_value(token: str, names: Dict[str, int]) -> Optional[int]:
    return names.get(token.strip().lower())


def _parse_cron_field(token: str, lo: int, hi: int, names: Optional[Dict[str, int]] = None) -> _CronField:
    values: set = set()
    # Restricted <=> not a bare "*": drives the traditional dom/dow OR rule.
    restricted = any(piece.strip() != "*" for piece in token.split(","))
    for piece in token.split(","):
        piece = piece.strip()
        if not piece:
            raise CronSyntaxError(f"empty cron list element in {token!r}")
        step = 1
        if "/" in piece:
            base, _, step_text = piece.partition("/")
            try:
                step = int(step_text)
            except ValueError:
                raise CronSyntaxError(f"bad cron step {step_text!r} in {piece!r}") from None
            if step <= 0:
                raise CronSyntaxError(f"non-positive cron step in {piece!r}")
        else:
            base = piece
        named = _named_value(base, names) if names is not None else None
        if base == "*":
            start, end = lo, hi
        elif named is not None:
            start = end = named  # names: single values only
        elif "-" in base.lstrip("-"):
            start_text, _, end_text = base.partition("-")
            try:
                start, end = int(start_text), int(end_text)
            except ValueError:
                raise CronSyntaxError(f"bad cron range {base!r}") from None
        else:
            try:
                start = int(base)
            except ValueError:
                raise CronSyntaxError(f"bad cron value {base!r}") from None
            # Vixie semantics: "a/step" means a..<hi>/step; "a" alone is a point.
            end = hi if "/" in piece else start
        upper = 7 if hi == 7 else hi  # day-of-week allows 7 ≡ 0
        if start < lo or end > upper or start > end:
            raise CronSyntaxError(f"cron value out of range [{lo},{upper}]: {piece!r}")
        values.update(range(start, end + 1, step))
    if hi == 7:
        values = {0 if v == 7 else v for v in values}
    return _CronField(values=frozenset(values), restricted=restricted)


@dataclass(frozen=True)
class CronPattern:
    """Compiled five-field cron expression."""

    minute: _CronField
    hour: _CronField
    dom: _CronField
    month: _CronField
    dow: _CronField
    expression: str = field(compare=False, default="")

    @classmethod
    def compile(cls, expression: str) -> "CronPattern":
        if not isinstance(expression, str):
            raise CronSyntaxError("cron expression must be a string")
        parts = expression.split()
        if len(parts) != 5:
            raise CronSyntaxError(
                f"cron expression needs exactly 5 fields (minute hour dom month dow), got {len(parts)}"
            )
        fields = []
        for index, (part, (lo, hi)) in enumerate(zip(parts, _FIELD_RANGES)):
            names = _MONTH_NAMES if index == 3 else (_DOW_NAMES if index == 4 else None)
            fields.append(_parse_cron_field(part, lo, hi, names))
        return cls(minute=fields[0], hour=fields[1], dom=fields[2], month=fields[3],
                   dow=fields[4], expression=expression)

    def matches(self, moment: datetime) -> bool:
        """Does this NAIVE local ``moment`` (seconds ignored) fire?"""
        if moment.minute not in self.minute.values:
            return False
        if moment.hour not in self.hour.values:
            return False
        if moment.month not in self.month.values:
            return False
        dom_hit = moment.day in self.dom.values
        dow_hit = js_day_of_week(moment.date()) in self.dow.values
        if self.dom.restricted and self.dow.restricted:
            # Traditional Vixie cron: when BOTH are restricted, either suffices.
            return dom_hit or dow_hit
        return dom_hit and dow_hit


def cron_last_fire_before(
    pattern: CronPattern, local_now: datetime, duration_minutes: int
) -> Optional[datetime]:
    """Most recent fire ``F`` with ``F <= local_now < F + duration``, else None.

    Scans minute-by-minute backwards at most ``duration_minutes`` steps (capped
    by :data:`MAX_FIRE_SCAN_MINUTES`). A fire exactly ``duration`` minutes ago
    does NOT count: the span is half-open ``[F, F + duration)``.
    """
    anchor = local_now.replace(second=0, microsecond=0)
    steps = max(1, min(int(duration_minutes), MAX_FIRE_SCAN_MINUTES))
    cursor = anchor
    for _ in range(steps):
        if pattern.matches(cursor):
            return cursor
        cursor -= timedelta(minutes=1)
    return None


# ---------------------------------------------------------------------------
# Normalised window rows
# ---------------------------------------------------------------------------


@dataclass
class ParsedWindow:
    """One ``change_windows`` row, ready to evaluate (or a recorded fault)."""

    id: str
    label: Optional[str]
    kind: str  # "interval" | "cron"
    timezone: str
    # interval fields
    days: List[int] = field(default_factory=list)
    start: Optional[int] = None  # minutes of day
    end: Optional[int] = None
    # cron fields
    pattern: Optional[CronPattern] = None
    duration_minutes: int = 120
    # Why this row cannot be honoured (None when readable). Fail-closed input.
    fault: Optional[str] = None


def _resolve_zone(name: Any) -> Optional[ZoneInfo]:
    if not isinstance(name, str) or not name.strip():
        return None
    try:
        return ZoneInfo(name.strip())
    except Exception:  # noqa: BLE001 - unknown/invalid zone name
        return None


def _cell_enabled(value: Any) -> bool:
    """Truthiness of an ``enabled`` cell across driver opinions.

    ``None`` means "column defaulted" => enabled. Strings are compared the way
    SQL would compare them, so 'f'/'0'/'no' do not sneak through as true.
    """
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() not in ("f", "false", "0", "no", "")
    return bool(value)


def parse_window_row(row: Dict[str, Any]) -> Optional[ParsedWindow]:
    """Normalise one DB row; ``None`` only when the row is fundamentally unusable
    (disabled, or not a dictionary). Faulty-but-present schedules come back with
    ``fault`` set so evaluation can fail CLOSED rather than forget them."""
    if not isinstance(row, dict) or not _cell_enabled(row.get("enabled")):
        return None
    kind = str(row.get("schedule_type") or "interval").strip().lower()
    tz_name = str(row.get("timezone") or "UTC").strip() or "UTC"
    window = ParsedWindow(
        id=str(row.get("id") or ""),
        label=row.get("label"),
        kind=kind,
        timezone=tz_name,
        duration_minutes=int(row.get("duration_minutes") or 120),
    )
    if _resolve_zone(tz_name) is None:
        window.fault = f"unknown timezone {tz_name!r}"
        return window
    if kind == "interval":
        days = normalize_days(decode_json_cell(row.get("days_json")))
        start = parse_clock(row.get("start_time"))
        end = parse_clock(row.get("end_time"))
        if not days or start is None or end is None:
            window.fault = "interval schedule missing days/start/end"
            return window
        window.days, window.start, window.end = days, start, end
        return window
    if kind == "cron":
        try:
            window.pattern = CronPattern.compile(str(row.get("cron_expr") or ""))
        except CronSyntaxError as exc:
            window.fault = f"unparsable cron expression: {exc}"
            return window
        if window.duration_minutes <= 0:
            window.fault = "cron window duration must be positive"
            return window
        return window
    window.fault = f"unknown schedule_type {kind!r}"
    return window


def _interval_matches(window: ParsedWindow, local_now: datetime) -> bool:
    """Port of ``matches()`` in pipeline/changeWindow.ts (midnight-crossing legs)."""
    assert window.start is not None and window.end is not None
    minutes = local_now.hour * 60 + local_now.minute
    day = js_day_of_week(local_now.date())
    yesterday = (day + 6) % 7
    crosses_midnight = window.end <= window.start

    if day in window.days:
        if not crosses_midnight:
            if window.start <= minutes < window.end:
                return True
        elif minutes >= window.start:
            return True
    if crosses_midnight and yesterday in window.days and minutes < window.end:
        return True
    return False


def window_contains(window: ParsedWindow, now: datetime) -> bool:
    """Is the aware instant ``now`` inside THIS window? Faults deny (fail closed)."""
    if window.fault is not None:
        return False
    zone = _resolve_zone(window.timezone) or ZoneInfo("UTC")
    local_now = now.astimezone(zone)
    if window.kind == "interval":
        return _interval_matches(window, local_now)
    if window.pattern is None:
        return False
    return cron_last_fire_before(window.pattern, local_now, window.duration_minutes) is not None


# ---------------------------------------------------------------------------
# Aggregate evaluation + frontend display synthesis
# ---------------------------------------------------------------------------


@dataclass
class WindowEvaluation:
    configured: bool
    in_window: bool
    label: str
    faults: List[str] = field(default_factory=list)
    evaluated_ids: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "configured": self.configured,
            "in_window": self.in_window,
            "label": self.label,
            "faults": list(self.faults),
            "evaluated_ids": list(self.evaluated_ids),
        }


def evaluate_rules(now: datetime, rows: Iterable[Dict[str, Any]]) -> WindowEvaluation:
    """Evaluate every ENABLED window row against the injected aware ``now``.

    No usable rows => unrestricted (``configured=False``, ``in_window=True``),
    identical to the frontend's treatment of ``null``/``[]``. Any row claiming
    the moment => inside. Faulty rows never grant access (see module docstring).
    """
    if now is None or now.tzinfo is None:
        raise ValueError("evaluate_rules requires an AWARE datetime (timezone-aware)")
    parsed: List[ParsedWindow] = []
    for row in rows or []:
        window = parse_window_row(row)
        if window is not None:
            parsed.append(window)
    if not parsed:
        return WindowEvaluation(configured=False, in_window=True, label=WINDOW_UNCONFIGURED_LABEL)
    faults = [f"window {w.id or '<unidentified>'}: {w.fault}" for w in parsed if w.fault]
    inside = any(window_contains(w, now) for w in parsed if w.fault is None)
    if inside:
        label = WINDOW_INSIDE_LABEL
    else:
        label = WINDOW_OUTSIDE_LABEL
    return WindowEvaluation(
        configured=True,
        in_window=inside,
        label=label,
        faults=faults,
        evaluated_ids=[w.id for w in parsed],
    )


def synthesize_display_rule(window: ParsedWindow) -> Optional[Dict[str, Any]]:
    """Best-effort ``ChangeWindowRule`` for the frontend contract.

    Interval rows translate EXACTLY. Cron rows translate approximately: the
    earliest fire of the day opens the displayed window and lasts
    ``duration_minutes``; the true evaluator (:func:`window_contains`) remains
    authoritative at decision time. ``None`` when the row cannot be displayed.
    """
    if window.fault is not None:
        return None
    if window.kind == "interval":
        assert window.start is not None and window.end is not None
        return {
            "days": list(window.days),
            "start": format_clock(window.start),
            "end": format_clock(window.end),
            "timezone": window.timezone,
        }
    if window.pattern is None:
        return None
    hour_values = sorted(window.pattern.hour.values)
    minute_values = sorted(window.pattern.minute.values)
    if not hour_values or not minute_values:
        return None
    start = hour_values[0] * 60 + minute_values[0]
    dow_values = sorted(window.pattern.dow.values)
    days = list(range(7)) if not window.pattern.dow.restricted else dow_values
    return {
        "days": days,
        "start": format_clock(start),
        "end": format_clock(start + max(1, window.duration_minutes)),
        "timezone": window.timezone,
    }


def emergency_roles_of(rows: Sequence[Dict[str, Any]]) -> List[str]:
    """Union of ``emergency_roles`` across the given (enabled) window rows.

    Lowercased, de-duplicated, order-preserving. An empty union means NOBODY
    may approve outside the window — the conservative reading of an unset list.
    """
    seen: List[str] = []
    for row in rows or []:
        if not isinstance(row, dict) or not _cell_enabled(row.get("enabled")):
            continue
        roles = decode_json_cell(row.get("emergency_roles_json"))
        if isinstance(roles, dict):
            roles = None
        if not isinstance(roles, (list, tuple)):
            continue
        for role in roles:
            if isinstance(role, str):
                candidate = role.strip().lower()
                if candidate and candidate not in seen:
                    seen.append(candidate)
    return seen