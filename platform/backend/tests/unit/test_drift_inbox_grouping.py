# SPDX-License-Identifier: MPL-2.0
"""Card P4.2 - unified inbox grouping + causal annotation, PURE functions only.

No DB, no HTTP, no adapter: :mod:`services.drift.inbox` is a pure module by
design (the router owns every query), so these tests call it directly and pin
every contract edge the router leans on - address matching, the probe-clock
causality window, deterministic winner selection, lane ordering with the
advisory ranking preserved, and the legacy None-envelope behaviour.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_drift_inbox_grouping.py -q
"""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services.drift.inbox import (  # noqa: E402
    CAUSAL_ANNOTATION_KIND,
    CAUSAL_ANNOTATION_LABEL,
    CAUSAL_WINDOW_HOURS,
    build_component_groups,
    derive_causal_annotations,
    infra_address_matches,
)

T0 = datetime(2026, 3, 1, 12, 0, 0, tzinfo=timezone.utc)

TARGET_REFS = {"aws_instance.web": ["52.10.0.10", "web-2.example.com"]}


def make_view(
    event_id: str,
    *,
    component_id: Optional[str] = None,
    project_id: Optional[str] = "proj-alpha",
    source: str = "ansible",
    resource_address: Optional[str] = "/etc/nginx/nginx.conf",
    target_refs: Any = None,
    detected_at: Any = T0,
    advisory_only: bool = False,
) -> Dict[str, Any]:
    return {
        "id": event_id,
        "project_id": project_id,
        "source": source,
        "resource_address": resource_address,
        "target_refs": target_refs,
        "detected_at": detected_at.isoformat() if isinstance(detected_at, datetime) else detected_at,
        "advisory_only": advisory_only,
        "component_id": component_id,
    }


def make_candidate(
    candidate_id: str,
    *,
    address: Optional[str] = "aws_instance.web[0]",
    project_id: Optional[str] = "proj-alpha",
    source: Optional[str] = None,
    detected_at: Any = T0 - timedelta(hours=1),
) -> Dict[str, Any]:
    candidate: Dict[str, Any] = {
        "id": candidate_id,
        "project_id": project_id,
        "resource_address": address,
        "detected_at": detected_at,
    }
    if source is not None:
        candidate["source"] = source
    return candidate


# ---------------------------------------------------------------------------
# The named constant
# ---------------------------------------------------------------------------


def test_causal_window_is_the_documented_24_hours():
    assert CAUSAL_WINDOW_HOURS == 24


# ---------------------------------------------------------------------------
# infra_address_matches
# ---------------------------------------------------------------------------


def test_address_match_is_exact_or_bracketed_instance():
    assert infra_address_matches("aws_instance.web", "aws_instance.web") is True
    assert infra_address_matches("aws_instance.web", "aws_instance.web[0]") is True
    assert infra_address_matches("module.web.aws_instance.web", "module.web.aws_instance.web") is True


def test_address_match_rejects_lookalikes_and_junk():
    # Suffix lookalike: NOT a match (no substring/suffix heuristics).
    assert infra_address_matches("aws_instance.web", "aws_instance.webserver") is False
    # Module-prefixed rows match only identically-declared selectors.
    assert infra_address_matches("aws_instance.web", "other.aws_instance.web") is False
    # Bracket prefix of a DIFFERENT key must not match either.
    assert infra_address_matches("aws_instance.we", "aws_instance.web[0]") is False
    # Junk on either side is False, never an exception.
    for junk in (None, "", "   ", 0, [], {}):
        assert infra_address_matches(junk, "aws_instance.web") is False
        assert infra_address_matches("aws_instance.web", junk) is False


# ---------------------------------------------------------------------------
# derive_causal_annotations
# ---------------------------------------------------------------------------


def _config_view(**overrides: Any) -> Dict[str, Any]:
    fields: Dict[str, Any] = {
        "component_id": "webcfg",
        "target_refs": TARGET_REFS,
        "detected_at": T0,
    }
    fields.update(overrides)
    return make_view("evt-cfg", **fields)


def test_annotation_hits_within_window_and_pins_the_dict_shape():
    candidates = [make_candidate("evt-infra", detected_at=T0 - timedelta(hours=1))]

    annotations = derive_causal_annotations([_config_view()], candidates)

    annotation = annotations["evt-cfg"]
    assert annotation == {
        "kind": CAUSAL_ANNOTATION_KIND,
        "label": CAUSAL_ANNOTATION_LABEL,
        "target_ref": "aws_instance.web",
        "infra_event_id": "evt-infra",
        "infra_resource_address": "aws_instance.web[0]",
        "infra_detected_at": (T0 - timedelta(hours=1)).isoformat(),
        "window_hours": CAUSAL_WINDOW_HOURS,
    }


def test_annotation_misses_without_candidates():
    annotations = derive_causal_annotations([_config_view()], [])

    assert annotations["evt-cfg"] is None


def test_annotation_outside_window_one_second_early_misses():
    candidates = [make_candidate("evt-infra", detected_at=T0 - timedelta(hours=24, seconds=1))]

    annotations = derive_causal_annotations([_config_view()], candidates)

    assert annotations["evt-cfg"] is None


def test_annotation_boundary_exactly_24h_earlier_is_inclusive():
    candidates = [make_candidate("evt-infra", detected_at=T0 - timedelta(hours=24))]

    annotations = derive_causal_annotations([_config_view()], candidates)

    assert annotations["evt-cfg"]["infra_event_id"] == "evt-infra"


def test_annotation_infra_after_config_event_never_causes_it():
    candidates = [make_candidate("evt-infra", detected_at=T0 + timedelta(minutes=1))]

    annotations = derive_causal_annotations([_config_view()], candidates)

    assert annotations["evt-cfg"] is None


def test_annotation_cross_project_match_is_false_causality():
    candidates = [make_candidate("evt-infra", project_id="proj-beta")]

    annotations = derive_causal_annotations([_config_view()], candidates)

    assert annotations["evt-cfg"] is None


def test_annotation_wrong_source_is_skipped():
    candidates = [make_candidate("evt-infra", source="ansible")]

    annotations = derive_causal_annotations([_config_view()], candidates)

    assert annotations["evt-cfg"] is None


def test_annotation_latest_detection_wins_and_records_winning_key():
    views = [
        _config_view(
            target_refs={
                "aws_instance.web": ["host-a"],
                "aws_instance.db": ["host-b"],
            }
        )
    ]
    candidates = [
        make_candidate("evt-old", address="aws_instance.web[1]", detected_at=T0 - timedelta(hours=5)),
        make_candidate("evt-new", address="aws_instance.db[0]", detected_at=T0 - timedelta(hours=1)),
        make_candidate("evt-mid", address="aws_instance.web[0]", detected_at=T0 - timedelta(hours=3)),
    ]

    annotations = derive_causal_annotations(views, candidates)

    assert annotations["evt-cfg"]["infra_event_id"] == "evt-new"
    assert annotations["evt-cfg"]["target_ref"] == "aws_instance.db"


def test_annotation_timestamp_tie_breaks_on_greatest_id():
    views = [_config_view()]
    candidates = [
        make_candidate("evt-a", detected_at=T0 - timedelta(hours=2)),
        make_candidate("evt-z", detected_at=T0 - timedelta(hours=2)),
        make_candidate("evt-m", detected_at=T0 - timedelta(hours=2)),
    ]

    annotations = derive_causal_annotations(views, candidates)

    assert annotations["evt-cfg"]["infra_event_id"] == "evt-z"


def test_annotation_null_detected_times_are_skipped_not_crashed():
    # Config event without a usable clock: skipped entirely.
    views = [_config_view(detected_at=None)]
    candidates = [make_candidate("evt-infra")]
    assert derive_causal_annotations(views, candidates) == {}
    # Candidate without a clock: never annotated, never crashes.
    views = [_config_view()]
    candidates = [make_candidate("evt-infra", detected_at=None)]
    assert derive_causal_annotations(views, candidates)["evt-cfg"] is None


def test_annotation_null_resource_address_is_skipped():
    views = [_config_view()]
    candidates = [make_candidate("evt-infra", address=None)]

    annotations = derive_causal_annotations(views, candidates)

    assert annotations["evt-cfg"] is None


def test_annotation_junk_target_refs_are_skipped():
    views = [_config_view(target_refs=junk) for junk in ("not-a-dict", {}, [], None, 42)]

    assert derive_causal_annotations(views, [make_candidate("evt-infra")]) == {}


def test_annotation_absent_candidate_source_means_pre_filtered_by_sql():
    """The router's candidate SELECT already binds source='tofu'; a candidate
    WITHOUT a source key is trusted as pre-filtered (documented contract)."""
    candidates = [make_candidate("evt-infra")]  # no "source" key at all

    annotations = derive_causal_annotations([_config_view()], candidates)

    assert annotations["evt-cfg"]["infra_event_id"] == "evt-infra"


# ---------------------------------------------------------------------------
# build_component_groups
# ---------------------------------------------------------------------------


def test_grouping_returns_none_when_nothing_carries_a_component_id():
    views = [
        make_view("evt-1", source="tofu", resource_address="aws_instance.web"),
        make_view("evt-2", source="ansible", resource_address="/etc/hosts"),
    ]

    assert build_component_groups(views) is None


def test_grouping_single_group_lanes_and_ungrouped_bucket():
    cfg = make_view(
        "evt-cfg", component_id="webcfg", target_refs=TARGET_REFS, detected_at=T0
    )
    infra = make_view(
        "evt-infra",
        source="tofu",
        resource_address="aws_instance.web[0]",
        detected_at=T0 - timedelta(hours=1),
    )
    lonely = make_view(
        "evt-lonely",
        source="tofu",
        resource_address="aws_s3_bucket.logs",
        detected_at=T0 - timedelta(hours=2),
    )

    result = build_component_groups([cfg, infra, lonely])

    assert result is not None
    assert set(result) == {"groups", "ungrouped_event_ids"}
    (group,) = result["groups"]
    assert group["component_id"] == "webcfg"
    assert group["project_id"] == "proj-alpha"
    assert group["event_count"] == 2 == len(group["infra_events"]) + len(group["config_events"])
    assert [event["id"] for event in group["config_events"]] == ["evt-cfg"]
    assert [event["id"] for event in group["infra_events"]] == ["evt-infra"]
    # Ungrouped bucket lists ITEMS-order ids of everything unplaced.
    assert result["ungrouped_event_ids"] == ["evt-lonely"]


def test_grouping_infra_event_joins_the_first_matching_group_only():
    shared_key = {"aws_instance.web": ["host-a"]}
    group_one_cfg = make_view("evt-cfg-1", component_id="one", target_refs=shared_key)
    group_two_cfg = make_view("evt-cfg-2", component_id="two", target_refs=shared_key)
    infra = make_view("evt-infra", source="tofu", resource_address="aws_instance.web[0]")

    result = build_component_groups([group_one_cfg, group_two_cfg, infra])

    assert result is not None
    groups = {group["component_id"]: group for group in result["groups"]}
    assert [event["id"] for event in groups["one"]["infra_events"]] == ["evt-infra"]
    assert groups["two"]["infra_events"] == []
    # No duplication: the infra event is placed exactly once.
    assert result["ungrouped_event_ids"] == []


def test_grouping_ungrouped_bucket_preserves_items_order():
    cfg = make_view("evt-cfg", component_id="webcfg", target_refs=TARGET_REFS)
    views = [
        cfg,
        make_view("evt-plain-cm", source="puppet", resource_address="/etc/pam.d/sshd"),
        make_view("evt-unmatched-infra", source="tofu", resource_address="aws_eip.web"),
        make_view("evt-aggregate", source="tofu", resource_address=None),
    ]

    result = build_component_groups(views)

    assert result is not None
    assert result["ungrouped_event_ids"] == ["evt-plain-cm", "evt-unmatched-infra", "evt-aggregate"]


def test_grouping_lane_ranking_puts_proven_above_advisory_then_time_desc():
    proven_old = make_view(
        "evt-proven", component_id="webcfg", target_refs=TARGET_REFS, detected_at=T0 - timedelta(hours=10)
    )
    advisory_new = make_view(
        "evt-advisory-new",
        component_id="webcfg",
        target_refs=TARGET_REFS,
        detected_at=T0,
        advisory_only=True,
    )
    advisory_old = make_view(
        "evt-advisory-old",
        component_id="webcfg",
        target_refs=TARGET_REFS,
        detected_at=T0 - timedelta(hours=5),
        advisory_only=True,
    )

    result = build_component_groups([proven_old, advisory_new, advisory_old])

    assert result is not None
    (group,) = result["groups"]
    # PROVEN drift ranks above EVERY advisory regardless of recency; advisories
    # sort among themselves newest first.
    assert [event["id"] for event in group["config_events"]] == [
        "evt-proven",
        "evt-advisory-new",
        "evt-advisory-old",
    ]


def test_grouping_group_order_is_first_appearance_in_items():
    second = make_view("evt-second", component_id="dbcfg", target_refs={"aws_db.instance": ["h"]})
    first = make_view("evt-first", component_id="webcfg", target_refs=TARGET_REFS)

    result = build_component_groups([second, first])

    assert result is not None
    assert [group["component_id"] for group in result["groups"]] == ["dbcfg", "webcfg"]


def test_grouping_same_component_in_two_projects_stays_split():
    alpha_cfg = make_view("evt-alpha", component_id="webcfg", target_refs=TARGET_REFS, project_id="proj-alpha")
    beta_cfg = make_view("evt-beta", component_id="webcfg", target_refs=TARGET_REFS, project_id="proj-beta")

    result = build_component_groups([alpha_cfg, beta_cfg])

    assert result is not None
    assert {(group["project_id"], group["component_id"]) for group in result["groups"]} == {
        ("proj-alpha", "webcfg"),
        ("proj-beta", "webcfg"),
    }
    assert all(len(group["config_events"]) == 1 for group in result["groups"])


def test_grouping_tolerates_junk_cells_without_raising():
    views: List[Dict[str, Any]] = [
        None,  # type: ignore[list-item]
        {"id": "", "component_id": "webcfg"},
        make_view("evt-cfg", component_id="", target_refs=TARGET_REFS),
        make_view("evt-no-project", component_id="webcfg", project_id=None),
    ]

    # Nothing forms a group => the legacy None envelope.
    assert build_component_groups(views) is None
    # And a totally non-list input degrades to None rather than raising.
    assert build_component_groups(None) is None  # type: ignore[arg-type]
