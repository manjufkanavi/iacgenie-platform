# SPDX-License-Identifier: MPL-2.0
"""F7.10 autonomy-ladder PURE-core tests — no DB, no adapter, no clock games.

The decision battery in :mod:`services.remediation.autonomy` is the safety
boundary between "AI proposes" and "machine decides"; these tests pin its
matrix exhaustively so the DB-seam tests can trust the core completely.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_autonomy_engine.py -q
"""

import sys
from pathlib import Path
from typing import Any, Dict

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services.remediation import autonomy as eng  # noqa: E402


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value,expected", [(0, 0), (1, 1), (2, 2), (3, 3), ("2", 2)])
def test_normalize_level_accepts_the_ladder(value, expected):
    assert eng.normalize_level(value) == expected


@pytest.mark.parametrize("value", [-1, 4, 99, "two", None, "", 3.5, True, False])
def test_normalize_level_rejects_everything_else(value):
    with pytest.raises(eng.AutonomyValidationError):
        eng.normalize_level(value)


def test_normalize_threshold_defaults_and_bounds():
    assert eng.normalize_threshold(None) == eng.DEFAULT_THRESHOLD == 3
    assert eng.normalize_threshold(1) == 1
    assert eng.normalize_threshold(50) == 50
    for bad in (0, -3, 51, "many", object()):
        with pytest.raises(eng.AutonomyValidationError):
            eng.normalize_threshold(bad)


@pytest.mark.parametrize("value,expected", [("Cosmetic", "cosmetic"), (" security ", "security")])
def test_normalize_category_lowercases_and_trims(value, expected):
    assert eng.normalize_category(value) == expected


@pytest.mark.parametrize("value", ["", None, "destructive", "  "])
def test_normalize_category_rejects_unknown(value):
    with pytest.raises(eng.AutonomyValidationError):
        eng.normalize_category(value)


def test_normalize_class_key_requires_content_and_a_bound():
    assert eng.normalize_class_key("  tag-drift  ") == "tag-drift"
    for bad in ("", None, "   ", "x" * 121):
        with pytest.raises(eng.AutonomyValidationError):
            eng.normalize_class_key(bad)


# ---------------------------------------------------------------------------
# The forward-looking drafting predicate + level descriptors
# ---------------------------------------------------------------------------


def test_should_draft_autonomously_matrix():
    assert eng.should_draft_autonomously(0) is False
    assert eng.should_draft_autonomously(1) is True
    assert eng.should_draft_autonomously(2) is True
    assert eng.should_draft_autonomously(3) is True
    # Invalid input fails CLOSED (no autonomous drafting on a garbled dial).
    assert eng.should_draft_autonomously("banana") is False
    assert eng.should_draft_autonomously(None) is False


def test_describe_level_shape():
    for level in (0, 1, 2, 3):
        described = eng.describe_level(level)
        assert described["level"] == level
        assert described["name"] == eng.LEVEL_NAMES[level]
        assert described["description"]
        assert isinstance(described["auto_eligible_categories"], list)
    # The hard invariant, visible in the descriptor itself: structural and
    # security appear in NO level's auto-eligible set.
    for level in (0, 1, 2, 3):
        eligible = set(eng.describe_level(level)["auto_eligible_categories"])
        assert not eligible & set(eng.PROTECTED_CATEGORIES)


def test_protected_categories_never_appear_anywhere_eligible():
    for level, categories in eng.AUTO_ELIGIBLE_CATEGORIES_BY_LEVEL.items():
        assert not set(categories) & set(eng.PROTECTED_CATEGORIES), level


# ---------------------------------------------------------------------------
# Streak arithmetic + verdict folding
# ---------------------------------------------------------------------------


def test_advance_streak_accrues_and_resets():
    assert eng.advance_streak(0, approved=True) == 1
    assert eng.advance_streak(4, approved=True) == 5
    assert eng.advance_streak(4, approved=False) == 0
    assert eng.advance_streak(None, approved=True) == 1


def test_latest_gate_verdicts_folds_oldest_first():
    rows = [
        {"gate": "g1", "verdict": "fail", "ran_at": "t0"},
        {"gate": "g1", "verdict": "pass", "ran_at": "t1"},
        ("g2", "warn", "t2"),
        {"gate": "", "verdict": "pass"},  # dropped: no gate name
        {"gate": "g3", "verdict": ""},  # dropped: no verdict
    ]
    assert eng.latest_gate_verdicts(rows) == {"g1": "pass", "g2": "warn"}


# ---------------------------------------------------------------------------
# The decision battery
# ---------------------------------------------------------------------------

PASSING_VERDICTS = {"g1": "pass", "g2": "pass", "g3": "pass", "critique": "warn"}


def _settings(level=2, threshold=3, configured=True):
    return eng.AutonomySettings(configured=configured, level=level, auto_after_n_approvals=threshold)


def _entry(category="cosmetic", enabled=True):
    return {"class_key": "tag-drift", "category": category, "enabled": enabled}


def _decide(**overrides: Any) -> eng.AutoApprovalDecision:
    base: Dict[str, Any] = dict(
        settings=_settings(),
        entry=_entry(),
        streak_count=3,
        verdicts=dict(PASSING_VERDICTS),
        window_open=True,
        has_draft=True,
        status="gated",
    )
    base.update(overrides)
    return eng.decide_auto_approval(**base)


def test_happy_path_level2_cosmetic_earned():
    decision = _decide()
    assert decision.auto_approved is True
    assert decision.reasons == []
    assert decision.primary_reason is None


def test_levels_zero_and_one_never_auto():
    for level in (0, 1):
        decision = _decide(settings=_settings(level=level))
        assert decision.auto_approved is False
        assert eng.REASON_LEVEL_BELOW_AUTO in decision.reasons


def test_unconfigured_settings_are_treated_as_level_zero():
    decision = _decide(settings=eng.AutonomySettings())  # configured=False, level=0
    assert decision.auto_approved is False
    assert eng.REASON_LEVEL_BELOW_AUTO in decision.reasons


def test_missing_or_disabled_whitelist_entry_disqualifies():
    assert eng.REASON_NOT_WHITELISTED in _decide(entry=None).reasons
    parked = _decide(entry=_entry(enabled=False))
    assert parked.auto_approved is False
    assert eng.REASON_WHITELIST_DISABLED in parked.reasons


@pytest.mark.parametrize("category", ["structural", "security"])
def test_protected_categories_are_never_auto_even_at_level_three(category):
    for level in (2, 3):
        decision = _decide(settings=_settings(level=level), entry=_entry(category=category))
        assert decision.auto_approved is False
        assert eng.REASON_CATEGORY_PROTECTED in decision.reasons


def test_operational_requires_level_three():
    at_two = _decide(settings=_settings(level=2), entry=_entry(category="operational"))
    assert at_two.auto_approved is False
    assert eng.REASON_CATEGORY_NOT_ELIGIBLE_FOR_LEVEL in at_two.reasons

    at_three = _decide(settings=_settings(level=3), entry=_entry(category="operational"))
    assert at_three.auto_approved is True


def test_streak_below_threshold_defers():
    decision = _decide(streak_count=2)
    assert decision.auto_approved is False
    assert eng.REASON_STREAK_BELOW_THRESHOLD in decision.reasons
    # Exactly at the threshold is earned.
    assert _decide(streak_count=3).auto_approved is True


def test_gate_states_fail_closed():
    pending = _decide(verdicts={})
    assert eng.REASON_GATES_PENDING in pending.reasons

    all_skip = _decide(verdicts={"g1": "skip", "g2": "skip"})
    assert eng.REASON_GATES_PENDING in all_skip.reasons

    failed = _decide(verdicts={"g1": "pass", "g3": "error"})
    assert failed.auto_approved is False
    assert eng.REASON_GATES_FAILED in failed.reasons


def test_change_windows_bind_the_engine_too():
    closed = _decide(window_open=False)
    assert closed.auto_approved is False
    assert eng.REASON_WINDOW_CLOSED in closed.reasons

    unknown = _decide(window_open=None)
    assert unknown.auto_approved is False
    assert eng.REASON_WINDOW_UNKNOWN in unknown.reasons


def test_undrafted_proposal_defers():
    decision = _decide(has_draft=False)
    assert decision.auto_approved is False
    assert eng.REASON_UNDATED in decision.reasons


def test_non_decidable_status_defers():
    decision = _decide(status="applied")
    assert decision.auto_approved is False
    assert "status_not_decidable" in decision.reasons


def test_battery_collects_EVERY_violation_not_just_the_first():
    decision = _decide(
        settings=_settings(level=1),
        entry=_entry(category="security"),
        streak_count=0,
        verdicts={},
        window_open=False,
        has_draft=False,
    )
    assert decision.auto_approved is False
    assert set(decision.reasons) == {
        eng.REASON_LEVEL_BELOW_AUTO,
        eng.REASON_CATEGORY_PROTECTED,
        eng.REASON_UNDATED,
        eng.REASON_GATES_PENDING,
        eng.REASON_WINDOW_CLOSED,
        eng.REASON_STREAK_BELOW_THRESHOLD,
    }
    assert decision.primary_reason == eng.REASON_LEVEL_BELOW_AUTO

def test_row_map_reads_sqlalchemy_row_shape():
    """T14 (kanban t_c9685858): auto-approve lane reads settings off live Rows."""
    from _row_shape_fakes import _Row

    record = eng._row_map(_Row({"autonomy_level": "assisted", "gates_json": "[]"}),
                          ("autonomy_level", "gates_json"))
    assert record == {"autonomy_level": "assisted", "gates_json": "[]"}
