# SPDX-License-Identifier: MPL-2.0
"""F2.5 drift-event PARSER - pure functions, no I/O of any kind.

``services/drift/events.py`` splits into a PURE half (plan text -> resources and
attribute deltas, plus the severity heuristic) and a CONTAINED persistence half
(exercised by ``test_drift_events_recording.py``). This file covers the former,
which is the half worth testing exhaustively: it is a scraper aimed at a human
report whose layout OpenTofu reserves the right to change, so its behaviour on
malformed, partial and hostile input is the specification.

Fixtures are STRING CONSTANTS only - no captured plan files, no runner doubles -
because a parser that needs a corpus cannot be reasoned about one case at a
time. Every assertion states what the OUTPUT MEANS, not merely that it parsed.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_drift_events_parser.py -q
"""

import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services.drift import events  # noqa: E402


# ---------------------------------------------------------------------------
# Plan-output samples (verbatim shapes the OpenTofu CLI emits)
# ---------------------------------------------------------------------------

#: One in-place update carrying three attribute deltas.
UPDATE_PLAN = """
Terraform will perform the following actions:

  # aws_instance.web will be updated in-place
  ~ ami:               "ami-0aaa" => "ami-0bbb"
  ~ instance_type:     "t3.small" => "t3.medium"
  ~ tags:              {"Name" = "web"} => {"Name" = "web2"}

Plan: 0 to add, 1 to change, 0 to destroy.
"""

#: A destruction carries no ``~`` lines at all - the delta list stays empty.
DESTROY_PLAN = """
  # aws_s3_bucket.logs will be destroyed
  # aws_eip.web will be destroyed

Plan: 0 to add, 0 to change, 2 to destroy.
"""

#: Replacement prints BOTH the header and the in-place attribute lines.
REPLACE_PLAN = """
  # module.db.aws_db_instance.main must be replaced
  # ~ allocated_storage: 100 => 200
"""

#: Several resources interleaved with preamble and footer chatter.
MIXED_PLAN = """
aws_instance.web will be updated in-place
Changes to Outputs:
  ~ website_url = "https://a" => "https://b"

  # aws_instance.web will be updated in-place
  ~ instance_type: "t3.small" => "t3.medium"

  # aws_iam_role.ci will be created
  + arn: (known after apply)

Plan: 1 to add, 1 to change, 0 to destroy.
"""

#: Refresh-only "Objects have changed outside of OpenTofu" — the shape the drift
#: probe (``tofu plan -refresh-only``) ACTUALLY emits for external drift. Note
#: the past-tense header (``has been deleted``) and the ``- attr = before ->
#: after`` deltas (marker, ``=``, thin arrow) — NOT the full-plan
#: ``will be destroyed`` / ``~ attr: =>`` shape. Verbatim from a live Floci
#: probe (kanban T8): a DynamoDB table deleted out-of-band.
DRIFT_DELETED_PLAN = """
Note: Objects have changed outside of OpenTofu

OpenTofu detected the following changes made outside of OpenTofu since the
last "tofu apply" which may have affected this plan:

  # aws_dynamodb_table.drift_demo has been deleted
  - resource "aws_dynamodb_table" "drift_demo" {
      - arn          = "arn:aws:dynamodb:us-east-1:000000000000:table/drift-demo-table" -> null
      - billing_mode = "PAY_PER_REQUEST" -> null
      - hash_key     = "id" -> null
      - name         = "drift-demo-table" -> null
    }
"""

#: A resource whose attributes changed outside of OpenTofu (not deleted) — the
#: ``has changed`` header plus ``~ attr = old -> new`` deltas.
DRIFT_CHANGED_PLAN = """
Note: Objects have changed outside of OpenTofu

  # aws_s3_bucket.logs has changed
  ~ versioning = {"enabled" = false} -> {"enabled" = true}
  ~ tags       = {"Env" = "dev"} -> {"Env" = "prod"}
"""


# ---------------------------------------------------------------------------
# parse_plan_diff - the shapes that carry meaning
# ---------------------------------------------------------------------------


def test_updated_in_place_block_yields_one_event_with_three_deltas():
    parsed = events.parse_plan_diff(UPDATE_PLAN)

    assert len(parsed) == 1
    entry = parsed[0]
    assert entry["resource_address"] == "aws_instance.web"
    assert entry["action"] == "update"
    assert entry["changes"] == [
        {"attribute": "ami", "before": "ami-0aaa", "after": "ami-0bbb"},
        {"attribute": "instance_type", "before": "t3.small", "after": "t3.medium"},
        {"attribute": "tags", "before": '{"Name" = "web"}', "after": '{"Name" = "web2"}'},
    ]


def test_destroyed_resource_is_attributed_but_has_no_attribute_delta():
    parsed = events.parse_plan_diff(DESTROY_PLAN)

    assert [entry["resource_address"] for entry in parsed] == [
        "aws_s3_bucket.logs",
        "aws_eip.web",
    ]
    assert all(entry["action"] == "delete" for entry in parsed)
    # A teardown prints no '~' lines; claiming invented deltas here would be a
    # fabrication, so the list stays honestly empty.
    assert all(entry["changes"] == [] for entry in parsed)


def test_refresh_only_deleted_resource_is_attributed_with_delete_action():
    """The drift probe runs ``-refresh-only``, so external deletion arrives as
    ``has been deleted`` + ``- attr = ... -> null`` — NOT ``will be destroyed``.
    Before kanban T8 this fell through to the aggregate fallback and lost the
    resource address; it must now be attributed like any other finding."""
    parsed = events.parse_plan_diff(DRIFT_DELETED_PLAN)

    assert len(parsed) == 1
    entry = parsed[0]
    assert entry["resource_address"] == "aws_dynamodb_table.drift_demo"
    assert entry["action"] == "delete"
    # The '- attr = before -> null' lines are real deltas, captured verbatim
    # (wrapping quotes stripped by _clean_scalar).
    attrs = {c["attribute"]: c for c in entry["changes"]}
    assert attrs["billing_mode"] == {
        "attribute": "billing_mode",
        "before": "PAY_PER_REQUEST",
        "after": "null",
    }
    assert attrs["name"]["before"] == "drift-demo-table"
    assert attrs["name"]["after"] == "null"
    # The '- resource "..." {' wrapper line is structural, NOT an attribute.
    assert all(c["attribute"] != "resource" for c in entry["changes"])


def test_refresh_only_changed_resource_maps_to_update_action():
    parsed = events.parse_plan_diff(DRIFT_CHANGED_PLAN)

    assert len(parsed) == 1
    entry = parsed[0]
    assert entry["resource_address"] == "aws_s3_bucket.logs"
    assert entry["action"] == "update"
    assert {c["attribute"] for c in entry["changes"]} == {"versioning", "tags"}


def test_deleted_drift_ranks_high_severity():
    """External deletion is serious: the delete action must outrank the medium
    default. (LARGE_CHANGE_THRESHOLD is 10, so a handful of deltas stays high.)"""
    parsed = events.parse_plan_diff(DRIFT_DELETED_PLAN)
    sev = events.severity_for_action(parsed[0]["action"], len(parsed[0]["changes"]))
    assert sev == "high"


def test_created_resource_maps_to_the_compact_create_action():
    parsed = events.parse_plan_diff(MIXED_PLAN)

    created = [entry for entry in parsed if entry["action"] == "create"]
    assert len(created) == 1
    assert created[0]["resource_address"] == "aws_iam_role.ci"


def test_module_addresses_survive_verbatim():
    """Dotted/module addresses are navigation keys; mangling them is fatal."""
    parsed = events.parse_plan_diff('  # module.vpc.aws_subnet.public["a"] will be created\n')

    assert parsed[0]["resource_address"] == 'module.vpc.aws_subnet.public["a"]'


def test_replacement_announced_as_must_be_replaced_is_still_caught():
    """A REPLACEMENT prints ``must be replaced``, not ``will be replaced``.

    Missing that spelling would drop the single most destructive action from
    every normalized batch - the worst possible blind spot for a monitor. The
    sample also carries a COMMENTED attribute line (``# ~ ...``), which is not a
    delta and must not be harvested as one.
    """
    parsed = events.parse_plan_diff(REPLACE_PLAN)

    assert len(parsed) == 1
    assert parsed[0]["resource_address"] == "module.db.aws_db_instance.main"
    assert parsed[0]["action"] == "replace"
    assert parsed[0]["changes"] == []


def test_bracketed_indices_are_part_of_the_address():
    """``aws_instance.web[0]`` and ``public["a"]`` are REAL addresses."""
    indexed = events.parse_plan_diff("  # aws_instance.web[0] will be destroyed\n")
    quoted = events.parse_plan_diff('  # module.vpc.aws_subnet.public["a"] will be created\n')

    assert indexed[0]["resource_address"] == "aws_instance.web[0]"
    assert quoted[0]["resource_address"] == 'module.vpc.aws_subnet.public["a"]'


def test_lines_before_any_header_belong_to_no_resource():
    """Outputs churn and footers must not be mistaken for resource deltas."""
    parsed = events.parse_plan_diff(
        """
Changes to Outputs:
  ~ website_url = "https://a" => "https://b"
  # aws_instance.web will be updated in-place
  ~ instance_type: "t3.small" => "t3.medium"
"""
    )

    assert len(parsed) == 1
    assert [change["attribute"] for change in parsed[0]["changes"]] == ["instance_type"]


def test_quotes_are_trimmed_but_values_keep_their_shape():
    """``"80"`` stays the string ``80`` - no type inference, ever."""
    parsed = events.parse_plan_diff(
        '  # aws_db_instance.main will be updated in-place\n'
        "  ~ port: '5432' => `5433`\n"
        '  ~ backup_window: "" => "02:00-03:00"\n'
    )

    changes: List[Dict[str, Any]] = parsed[0]["changes"]
    assert changes[0] == {"attribute": "port", "before": "5432", "after": "5433"}
    # Inner quotes are CONTENT, not wrappers: only the outermost pair goes.
    assert changes[1] == {"attribute": "backup_window", "before": "", "after": "02:00-03:00"}


def test_a_flush_left_first_line_still_parses():
    """The runner returns a STRIPPED tail: the first line arrives unindented.

    Regression guard - requiring leading whitespace there silently discarded the
    first resource of every plan, which is precisely the resource an operator
    scrolls to first.
    """
    stripped = (
        "# aws_instance.web will be updated in-place\n"
        '  ~ instance_type: "t3.small" => "t3.medium"\n'
        "# aws_s3_bucket.logs will be destroyed"
    )

    parsed = events.parse_plan_diff(stripped)

    assert [entry["resource_address"] for entry in parsed] == [
        "aws_instance.web",
        "aws_s3_bucket.logs",
    ]
    assert parsed[0]["changes"] == [
        {"attribute": "instance_type", "before": "t3.small", "after": "t3.medium"}
    ]


def test_whitespace_padding_between_label_and_arrow_is_absorbed():
    parsed = events.parse_plan_diff(
        "  # aws_instance.web will be updated in-place\n"
        "  ~   cpu_core_count:                                     2 => 4\n"
    )

    assert parsed[0]["changes"] == [{"attribute": "cpu_core_count", "before": "2", "after": "4"}]


# ---------------------------------------------------------------------------
# parse_plan_diff - the inputs that carry NOTHING (must degrade to [])
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        None,
        "",
        "   ",
        "Error: Failed to load state",
        "Acquiring state lock. This may take a few moments...",
        "Plan: 0 to add, 0 to change, 0 to destroy.",
        123,
        object(),
    ],
)
def test_unusable_input_parses_to_an_empty_list(payload: Any):
    """Empty means 'nothing attributable' - the caller upgrades it to an
    aggregate event; it never means 'crash' and never means 'no drift'."""
    assert events.parse_plan_diff(payload) == []


def test_parser_never_raises_on_binary_noise():
    """Decoded-subprocess leftovers must degrade, not explode."""
    noisy = "\x00\xff\xfe" + "\n  # aws_instance.web will be created\n\x00\n"

    parsed = events.parse_plan_diff(noisy)

    assert parsed == [{"resource_address": "aws_instance.web", "action": "create", "changes": []}]


def test_unknown_verb_inside_a_known_block_does_not_invent_an_action():
    """A header variant the grammar does not know yields NO entry at all."""
    parsed = events.parse_plan_diff("  # aws_instance.web will be read\n")

    assert parsed == []


# ---------------------------------------------------------------------------
# severity_for_action - the ranking heuristic
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        ("replace", "critical"),
        ("delete", "high"),
        ("update", "medium"),
        ("create", "low"),
        # Unknown / absent actions land on the neutral middle: the aggregate
        # fallback must not be dismissible by default.
        (None, "medium"),
        ("", "medium"),
        ("explode", "medium"),
        ("DELETE", "high"),  # case-insensitive on the way in
        (" update ", "medium"),
    ],
)
def test_base_severity_follows_reversibility(action: Any, expected: str):
    assert events.severity_for_action(action) == expected


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        ("create", "medium"),  # low -> medium
        ("update", "high"),  # medium -> high
        ("delete", "critical"),  # high -> critical
        ("replace", "critical"),  # already critical: CAPPED, not beyond
        (None, "high"),
    ],
)
def test_ten_changes_bumps_exactly_one_notch(action: Any, expected: str):
    assert events.severity_for_action(action, 10) == expected


def test_nine_changes_do_not_bump():
    """Nine tweaks are still a tweak; the threshold is inclusive at ten."""
    assert events.severity_for_action("update", 9) == "medium"
    assert events.severity_for_action("update", 999) == "high"


def test_volume_never_pushes_past_critical():
    for action in ("replace", "delete", "update", "create"):
        assert events.severity_for_action(action, 10_000) in events.SEVERITY_LEVELS


@pytest.mark.parametrize("junk", [None, "", "lots", 3.5, object()])
def test_nonsense_change_counts_are_treated_as_zero(junk: Any):
    assert events.severity_for_action("update", junk) == "medium"


def test_severity_levels_are_ordered_lowest_first():
    """The bump walks this tuple, so its ORDER is part of the contract."""
    assert list(events.SEVERITY_LEVELS) == ["low", "medium", "high", "critical"]
    assert events.DEFAULT_SEVERITY == "medium"
