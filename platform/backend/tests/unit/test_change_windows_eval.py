# SPDX-License-Identifier: MPL-2.0
"""Pure change-window evaluation tests (EVOLUTION-PLAN F7.8).

No database, no HTTP, no wall clock: :mod:`services.approvals.windows` is pure
by construction, and these tests are the proof. The interval semantics are a
PORT of ``platform/frontend/pipeline/changeWindow.ts`` — the parity cases
(midnight crossing, yesterday's leg, malformed-input handling) are asserted
against the same fixtures the frontend test suite uses, so a divergence on
either side fails here instead of in production.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_change_windows_eval.py -q
"""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services.approvals import windows as cw  # noqa: E402

UTC = timezone.utc


def at(*args) -> datetime:
    """Aware UTC instant shorthand."""
    return datetime(*args, tzinfo=UTC)


def interval_row(**overrides) -> dict:
    row = {
        "id": "win-1",
        "project_id": "proj-1",
        "label": None,
        "schedule_type": "interval",
        "days_json": "[1, 2, 3, 4, 5]",  # Mon-Fri (JS numbering)
        "start_time": "09:00",
        "end_time": "17:00",
        "cron_expr": None,
        "duration_minutes": 120,
        "timezone": "UTC",
        "emergency_roles_json": "[]",
        "enabled": True,
        "created_at": None,
        "created_by": None,
    }
    row.update(overrides)
    return row


def cron_row(**overrides) -> dict:
    row = interval_row(schedule_type="cron", days_json=None, start_time=None,
                       end_time=None, cron_expr="0 9 * * 1-5", duration_minutes=480)
    row.update(overrides)
    return row


# ---------------------------------------------------------------------------
# Primitive parsers
# ---------------------------------------------------------------------------


class TestParseClock:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [("00:00", 0), ("09:30", 570), ("23:59", 1439), ("9:5", 545)],
    )
    def test_accepts_real_clocks(self, value, expected):
        assert cw.parse_clock(value) == expected

    @pytest.mark.parametrize("value", ["24:00", "25:99", "12:60", "", "noon", None, 930, "09-30"])
    def test_refuses_everything_else(self, value):
        assert cw.parse_clock(value) is None

    def test_format_round_trips(self):
        assert cw.format_clock(570) == "09:30"
        assert cw.format_clock(1440 + 60) == "01:00"  # wraps like a clock face


class TestNormalizeDays:
    def test_filters_junk_and_sorts(self):
        # Strings, floats, booleans and out-of-range numbers are all junk;
        # duplicates collapse; survivors sort ascending.
        assert cw.normalize_days([5, 0, "3", 9, True, 2.5, 5]) == [0, 5]

    def test_parses_json_text(self):
        assert cw.normalize_days("[1, 2]") == [1, 2]

    def test_garbage_is_empty(self):
        assert cw.normalize_days("not json") == []
        assert cw.normalize_days(None) == []


class TestJsDayOfWeek:
    def test_sunday_is_zero_like_getday(self):
        # 2023-01-01 was a Sunday; Python weekday()==6, frontend getDay()==0.
        from datetime import date

        assert cw.js_day_of_week(date(2023, 1, 1)) == 0
        assert cw.js_day_of_week(date(2023, 1, 2)) == 1  # Monday
        assert cw.js_day_of_week(date(2023, 1, 7)) == 6  # Saturday


# ---------------------------------------------------------------------------
# Cron compilation and matching
# ---------------------------------------------------------------------------


class TestCronPattern:
    def test_compiles_five_fields(self):
        pattern = cw.CronPattern.compile("*/30 9-17 * * 1-5")
        assert 0 in pattern.minute.values and 30 in pattern.minute.values
        assert 15 not in pattern.minute.values
        assert pattern.hour.values == frozenset(range(9, 18))
        assert pattern.dow.values == frozenset({1, 2, 3, 4, 5})
        assert pattern.dom.restricted is False

    @pytest.mark.parametrize(
        "expression",
        ["", "* * * *", "0 9 * *", "60 9 * * *", "0 24 * * *", "0 0 * * 8",
         "0 0 */0 * *", "0 0 a * *", "0 0 32 * *", "0 0 0 * *", "0 0 * foo *"],
    )
    def test_syntax_errors_are_refused(self, expression):
        with pytest.raises(cw.CronSyntaxError):
            cw.CronPattern.compile(expression)

    def test_dow_seven_means_sunday(self):
        pattern = cw.CronPattern.compile("0 0 * * 7")
        assert pattern.dow.values == frozenset({0})

    def test_matches_minute_hour_dom_month_dow(self):
        pattern = cw.CronPattern.compile("0 9 * * 1-5")
        # Tuesday 2023-01-03 09:00 -> fires.
        assert pattern.matches(datetime(2023, 1, 3, 9, 0)) is True
        # 09:01 -> no (minute restricted).
        assert pattern.matches(datetime(2023, 1, 3, 9, 1)) is False
        # Saturday -> no (dow restricted).
        assert pattern.matches(datetime(2023, 1, 7, 9, 0)) is False

    def test_vixie_or_when_both_dom_and_dow_restricted(self):
        pattern = cw.CronPattern.compile("0 0 15 * fri")
        # The 15th of ANY month fires even when it is not a Friday.
        assert pattern.matches(datetime(2023, 1, 15, 0, 0)) is True  # Sunday the 15th
        # Any Friday fires even when it is not the 15th.
        assert pattern.matches(datetime(2023, 1, 6, 0, 0)) is True  # Friday
        # Neither -> no.
        assert pattern.matches(datetime(2023, 1, 4, 0, 0)) is False  # Wednesday

    def test_lists_and_steps_combine(self):
        pattern = cw.CronPattern.compile("0 8,12 */6 * *")
        # dom */6 => {1, 7, 13, 19, 25, 31}; hour list {8, 12}.
        assert pattern.matches(datetime(2023, 1, 7, 12, 0)) is True  # Jan 7, hour 12
        assert pattern.matches(datetime(2023, 1, 1, 8, 0)) is True  # Jan 1 (dom step)
        assert pattern.matches(datetime(2023, 1, 2, 8, 0)) is False  # dom 2 not in {1,7,...}
        assert pattern.matches(datetime(2023, 1, 7, 9, 0)) is False  # hour 9 not in {8,12}


class TestCronLastFireBefore:
    def test_finds_recent_fire_within_duration(self):
        pattern = cw.CronPattern.compile("0 9 * * *")
        now = at(2023, 1, 3, 12, 0)  # Tuesday noon
        fire = cw.cron_last_fire_before(pattern, now, 480)
        assert fire == at(2023, 1, 3, 9, 0)

    def test_half_open_span_excludes_exact_boundary(self):
        pattern = cw.CronPattern.compile("0 9 * * *")
        # 17:00 is exactly 480 min after the 09:00 fire -> [F, F+dur) excludes it.
        assert cw.cron_last_fire_before(pattern, at(2023, 1, 3, 17, 0), 480) is None
        # One minute earlier is inside.
        assert cw.cron_last_fire_before(pattern, at(2023, 1, 3, 16, 59), 480) is not None

    def test_fire_at_the_instant_counts(self):
        pattern = cw.CronPattern.compile("0 9 * * *")
        assert cw.cron_last_fire_before(pattern, at(2023, 1, 3, 9, 0), 60) is not None

    def test_no_fire_returns_none(self):
        pattern = cw.CronPattern.compile("0 9 * * *")
        assert cw.cron_last_fire_before(pattern, at(2023, 1, 3, 23, 59), 30) is None


# ---------------------------------------------------------------------------
# Row parsing
# ---------------------------------------------------------------------------


class TestParseWindowRow:
    def test_disabled_rows_drop_entirely(self):
        assert cw.parse_window_row(interval_row(enabled=False)) is None

    def test_unknown_timezone_is_a_fault_not_a_crash(self):
        parsed = cw.parse_window_row(interval_row(timezone="Mars/Olympus"))
        assert parsed is not None and parsed.fault is not None

    def test_bad_cron_is_a_fault(self):
        parsed = cw.parse_window_row(cron_row(cron_expr="every friday"))
        assert parsed is not None and parsed.fault is not None

    def test_incomplete_interval_is_a_fault(self):
        parsed = cw.parse_window_row(interval_row(days_json="[]"))
        assert parsed is not None and parsed.fault is not None

    def test_healthy_rows_have_no_fault(self):
        assert cw.parse_window_row(interval_row()).fault is None
        assert cw.parse_window_row(cron_row()).fault is None


# ---------------------------------------------------------------------------
# Aggregate evaluation
# ---------------------------------------------------------------------------


class TestEvaluateRules:
    def test_no_rows_is_unrestricted(self):
        evaluation = cw.evaluate_rules(at(2023, 1, 3, 3, 0), [])
        assert evaluation.configured is False
        assert evaluation.in_window is True
        assert evaluation.label == cw.WINDOW_UNCONFIGURED_LABEL

    def test_inside_interval_window(self):
        # Tuesday 10:00 UTC, Mon-Fri 09:00-17:00.
        evaluation = cw.evaluate_rules(at(2023, 1, 3, 10, 0), [interval_row()])
        assert (evaluation.configured, evaluation.in_window) == (True, True)
        assert evaluation.label == cw.WINDOW_INSIDE_LABEL

    def test_outside_interval_window(self):
        # Tuesday 22:00 UTC.
        evaluation = cw.evaluate_rules(at(2023, 1, 3, 22, 0), [interval_row()])
        assert (evaluation.configured, evaluation.in_window) == (True, False)
        assert evaluation.label == cw.WINDOW_OUTSIDE_LABEL

    def test_midnight_crossing_tonight_leg(self):
        row = interval_row(start_time="22:00", end_time="02:00", days_json="[5]")  # Fri
        # Friday 23:00 -> inside (tonight's leg).
        assert cw.evaluate_rules(at(2023, 1, 6, 23, 0), [row]).in_window is True

    def test_midnight_crossing_yesterdays_leg(self):
        row = interval_row(start_time="22:00", end_time="02:00", days_json="[5]")  # Fri
        # Saturday 01:30 -> inside via YESTERDAY's leg (the frontend's trap case).
        assert cw.evaluate_rules(at(2023, 1, 7, 1, 30), [row]).in_window is True
        # Saturday 03:00 -> outside.
        assert cw.evaluate_rules(at(2023, 1, 7, 3, 0), [row]).in_window is False

    def test_faulty_row_fails_closed(self):
        # An unreadable window must DENY, not silently unlock the project.
        evaluation = cw.evaluate_rules(at(2023, 1, 3, 10, 0), [cron_row(cron_expr="???")])
        assert evaluation.configured is True
        assert evaluation.in_window is False
        assert evaluation.faults  # disclosed, not swallowed

    def test_disabled_rows_do_not_restrict(self):
        evaluation = cw.evaluate_rules(at(2023, 1, 3, 22, 0), [interval_row(enabled=False)])
        assert evaluation.configured is False
        assert evaluation.in_window is True

    def test_multiple_windows_are_an_or(self):
        monday = interval_row(id="mon", days_json="[1]", start_time="08:00", end_time="09:00")
        tuesday = interval_row(id="tue", days_json="[2]", start_time="10:00", end_time="11:00")
        assert cw.evaluate_rules(at(2023, 1, 3, 10, 30), [monday, tuesday]).in_window is True
        assert cw.evaluate_rules(at(2023, 1, 4, 10, 30), [monday, tuesday]).in_window is False

    def test_cron_window_opens_for_its_duration(self):
        row = cron_row(cron_expr="0 9 * * 1-5", duration_minutes=480)
        # Tuesday 09:00 fire, 480min -> inside until 16:59.
        assert cw.evaluate_rules(at(2023, 1, 3, 16, 59), [row]).in_window is True
        assert cw.evaluate_rules(at(2023, 1, 3, 17, 0), [row]).in_window is False
        # Weekend: no fire since Friday 09:00 (way beyond 480min).
        assert cw.evaluate_rules(at(2023, 1, 7, 10, 0), [row]).in_window is False

    def test_timezone_shifts_the_evaluation(self):
        # Window 09:00-17:00 in Europe/Berlin (winter = UTC+1).
        row = interval_row(timezone="Europe/Berlin")
        # 08:30 UTC == 09:30 Berlin -> INSIDE although UTC hour is 8.
        assert cw.evaluate_rules(at(2023, 1, 3, 8, 30), [row]).in_window is True
        # 07:30 UTC == 08:30 Berlin -> outside.
        assert cw.evaluate_rules(at(2023, 1, 3, 7, 30), [row]).in_window is False

    def test_naive_now_is_refused(self):
        with pytest.raises(ValueError):
            cw.evaluate_rules(datetime(2023, 1, 3, 10, 0), [interval_row()])


# ---------------------------------------------------------------------------
# Display synthesis + emergency roles
# ---------------------------------------------------------------------------


class TestSynthesizeDisplayRule:
    def test_interval_translates_exactly(self):
        parsed = cw.parse_window_row(interval_row())
        assert parsed is not None
        rule = cw.synthesize_display_rule(parsed)
        assert rule == {"days": [1, 2, 3, 4, 5], "start": "09:00", "end": "17:00",
                        "timezone": "UTC"}

    def test_cron_synthesizes_from_first_fire_plus_duration(self):
        parsed = cw.parse_window_row(cron_row())
        assert parsed is not None
        rule = cw.synthesize_display_rule(parsed)
        assert rule is not None
        assert rule["start"] == "09:00"
        assert rule["end"] == "17:00"  # 09:00 + 480min
        assert rule["days"] == [1, 2, 3, 4, 5]

    def test_faulty_rows_synthesize_nothing(self):
        parsed = cw.parse_window_row(cron_row(cron_expr="bad"))
        assert parsed is not None
        assert cw.synthesize_display_rule(parsed) is None


class TestEmergencyRolesOf:
    def test_unions_lowercases_and_dedupes(self):
        rows = [
            interval_row(id="a", emergency_roles_json='["Incident-Commander", "admin"]'),
            interval_row(id="b", emergency_roles_json='["admin", " sre "]'),
            interval_row(id="c", enabled=False, emergency_roles_json='["ghost"]'),
        ]
        assert cw.emergency_roles_of(rows) == ["incident-commander", "admin", "sre"]

    def test_malformed_cells_degrade_to_empty(self):
        assert cw.emergency_roles_of([interval_row(emergency_roles_json="{oops")]) == []
        assert cw.emergency_roles_of([]) == []