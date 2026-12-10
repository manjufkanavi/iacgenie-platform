# SPDX-License-Identifier: MPL-2.0
"""F3.4 - cost ranking and saving levers: deterministic, snapshot-derived, never guessed.

Everything here runs OFFLINE: no database, no network, no ``tofu``, no model.
The rate table comes from the bundled pricing seed (or the clearly-labelled
fallback inside :mod:`services.pricing.levers`), and the assertions police the
doctrine rather than the arithmetic:

* ranking SORTS BY MONEY and never touches the caller's dictionaries;
* an UNPRICED option sinks to the bottom wearing ``unpriced — fail-closed``
  instead of being treated as free;
* badges are an explicit table, verified against the signal vocabulary;
* every lever that claims a number cites it in its basis, and every lever that
  cannot measure anything says so instead of inventing a saving;
* a proposal still completes when enrichment explodes.

Run with::

    cd platform/backend && .venv/bin/python -m pytest tests/unit/test_ranking_levers.py -q
"""

import asyncio
import copy
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # platform/backend

import routers.architect as architect_router  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services.architect.agent import ArchitectAgent  # noqa: E402
from services.architect.ranking import (  # noqa: E402
    ANNUAL_MULTIPLIER,
    BADGE_CHEAPEST,
    BADGE_FASTEST_DELIVERY,
    BADGE_LOWEST_OPS,
    BADGE_MOST_RESILIENT,
    COST_RANK_NOTE_UNPRICED,
    RESILIENCE_SIGNALS,
    VARIANT_BADGES,
    enrich_option,
    rank_and_enrich,
    rank_options,
    variant_signals,
)
from services.pricing import levers as lever_module  # noqa: E402
from services.pricing.levers import (  # noqa: E402
    LEVER_GRAVITON,
    LEVER_NAT_GATEWAY,
    LEVER_RIGHTSIZE,
    LEVER_SPOT,
    LEVER_STORAGE_CLASS,
    MAX_LEVERS,
    aggregate_levers,
    build_rate_table,
    graviton_lever,
    nat_gateway_lever,
    rate_table_report,
    rightsizing_lever,
    spot_lever,
    storage_class_lever,
)

WEB_APP_PROMPT = "deploy a containerized web app with docker"

EC2_FILE = {
    "main.tf": (
        'resource "aws_instance" "web" {\n'
        '  ami           = "ami-0147e76e8ff8ebdba"\n'
        '  instance_type = "t3.large"\n'
        "}\n"
    )
}

NAT_FILE = {
    "network.tf": (
        'resource "aws_vpc" "this" { cidr_block = "10.0.0.0/16" }\n'
        'resource "aws_nat_gateway" "this" { allocation_id = "eipalloc-1" }\n'
    )
}

BUCKET_FILE = {'storage.tf': 'resource "aws_s3_bucket" "layer" { bucket = "cold-layer" }\n'}

LAMBDA_FILE = {'fn.tf': 'resource "aws_lambda_function" "api" { function_name = "api" }\n'}


# ---------------------------------------------------------------------------
# Doubles / factories
# ---------------------------------------------------------------------------


def make_option(
    option_id: str,
    *,
    monthly: Any = None,
    recipe_slug: str = "recipe",
    variant_key: str = "variant",
    badges: Any = None,
    files: Any = None,
    params: Any = None,
) -> Dict[str, Any]:
    """A minimal but faithful option record (mirrors ``_instantiate_option``)."""
    return {
        "id": option_id,
        "recipe_slug": recipe_slug,
        "variant_key": variant_key,
        "title": option_id,
        "badges": list(badges or []),
        "est_monthly_usd": monthly,
        "est_annual_usd": None,
        "params": dict(params or {}),
        "files": dict(files or {}),
        "confidence": "medium" if monthly is not None else "low",
    }


def propose(prompt: str = WEB_APP_PROMPT) -> Dict[str, Any]:
    return asyncio.run(ArchitectAgent(llm=None).propose("proj-ranking", prompt))


# ---------------------------------------------------------------------------
# 1. rank_options - ordering, badges, annualisation, immutability
# ---------------------------------------------------------------------------


def test_known_costs_sort_ascending_and_receive_contiguous_ranks():
    options = [
        make_option("mid", monthly=42.0, recipe_slug="b"),
        make_option("cheap", monthly=7.5, recipe_slug="a"),
        make_option("pricey", monthly=199.25, recipe_slug="c"),
    ]

    ranked = rank_options(options)

    assert [option["id"] for option in ranked] == ["cheap", "mid", "pricey"]
    assert [option["rank"] for option in ranked] == [1, 2, 3]
    assert all(isinstance(option["rank"], int) for option in ranked)


def test_unpriced_options_sink_last_with_a_fail_closed_note():
    options = [
        make_option("ghost", monthly=None, recipe_slug="zzz"),
        make_option("paid", monthly=12.0, recipe_slug="aaa"),
        make_option("another-ghost", monthly=None, recipe_slug="bbb"),
    ]

    ranked = rank_options(options)

    assert [option["id"] for option in ranked] == ["paid", "another-ghost", "ghost"]
    assert ranked[0].get("cost_rank_note") is None
    for option in ranked[1:]:
        assert option["cost_rank_note"] == COST_RANK_NOTE_UNPRICED
        assert option["est_annual_usd"] is None


def test_ties_break_on_recipe_slug_then_variant_key():
    options = [
        make_option("second", monthly=10.0, recipe_slug="beta", variant_key="zeta"),
        make_option("third", monthly=10.0, recipe_slug="alpha", variant_key="omega"),
        make_option("first", monthly=10.0, recipe_slug="alpha", variant_key="abel"),
    ]

    ranked = rank_options(options)

    assert [option["id"] for option in ranked] == ["first", "third", "second"]


def test_cheapest_badge_lands_on_the_first_known_cost_only():
    options = [
        make_option("a", monthly=9.0, variant_key="dynamodb"),
        make_option("b", monthly=3.0, variant_key="ecs-fargate"),
        make_option("c", monthly=None, variant_key="lambda-apigw"),
    ]

    ranked = rank_options(options)
    crowned = [option for option in ranked if BADGE_CHEAPEST in option["badges"]]

    assert len(crowned) == 1
    assert crowned[0]["id"] == "b"
    assert ranked[0]["id"] == "b"


def test_single_priced_option_is_not_declared_cheapest():
    ranked = rank_options(
        [make_option("solo", monthly=5.0), make_option("ghost", monthly=None)]
    )
    assert all(BADGE_CHEAPEST not in option["badges"] for option in ranked)


def test_annual_projection_is_twelve_times_monthly_rounded_to_four_places():
    ranked = rank_options([make_option("odd", monthly=12.3456)])

    assert ranked[0]["est_annual_usd"] == round(12.3456 * ANNUAL_MULTIPLIER, 4)
    assert ranked[0]["est_annual_usd"] == 148.1472
    assert ranked[0]["annual_multiplier_applied"] is True


@pytest.mark.parametrize(
    "monthly,expected",
    [(0.0, 0.0), (7.5, 90.0), (-1.0, -12.0)],
)
def test_annual_multiplier_handles_zero_and_negative_figures(monthly, expected):
    ranked = rank_options([make_option("edge", monthly=monthly)])
    assert ranked[0]["est_annual_usd"] == pytest.approx(expected)


def test_rank_options_does_not_mutate_its_input():
    options = [
        make_option(
            "a",
            monthly=5.0,
            variant_key="lambda-apigw",
            badges=["serverless"],
            files=dict(EC2_FILE),
            params={"instance_type": "t3.large"},
        ),
        make_option("b", monthly=None, variant_key="dynamodb"),
    ]
    snapshot = copy.deepcopy(options)

    ranked = rank_options(options)

    assert options == snapshot, "rank_options mutated the caller's options"
    assert ranked is not options
    assert all(
        clone is not original for clone, original in zip(ranked, options, strict=True)
    )


def test_ranking_is_deterministic_across_repeated_calls():
    options = [
        make_option("a", monthly=5.0, recipe_slug="r1", variant_key="v1"),
        make_option("b", monthly=None, recipe_slug="r2", variant_key="v2"),
        make_option("c", monthly=5.0, recipe_slug="r1", variant_key="v0"),
    ]

    first = rank_options(copy.deepcopy(options))
    second = rank_options(copy.deepcopy(options))

    def fingerprint(items: List[Dict[str, Any]]) -> List[tuple]:
        return [
            (item["id"], item["rank"], tuple(item["badges"]), item["est_annual_usd"])
            for item in items
        ]

    assert fingerprint(first) == fingerprint(second)


def test_rank_options_tolerates_junk_and_empty_input():
    assert rank_options([]) == []
    assert rank_options(None) == []
    junk = [{"id": "broken", "est_monthly_usd": "not-a-number", "badges": None}]
    ranked = rank_options(junk)
    assert ranked[0]["rank"] == 1
    assert ranked[0]["est_annual_usd"] is None
    assert ranked[0]["badges"] == []


# ---------------------------------------------------------------------------
# 2. The badge table is explicit AND agrees with the signal vocabulary
# ---------------------------------------------------------------------------


def test_variant_badge_map_is_curated_from_the_signal_vocabulary():
    """The table may CURATE the signals, but it may not invent vocabulary.

    Direction one: every badge the table awards is a badge the vocabulary
    recognises. Direction two: nothing the vocabulary implies is silently
    forgotten. Together they keep the explicit map honest as the catalog grows.
    """
    categories = set(RESILIENCE_SIGNALS)
    for variant_key, badges in VARIANT_BADGES.items():
        assert set(badges) <= categories, variant_key
        assert set(variant_signals(variant_key)) <= set(badges), variant_key


def test_signal_vocabulary_covers_every_category():
    assert set(RESILIENCE_SIGNALS) == {
        BADGE_MOST_RESILIENT,
        BADGE_LOWEST_OPS,
        BADGE_FASTEST_DELIVERY,
    }


def test_shipped_variants_earn_the_expected_badges():
    ranked = rank_options(
        [
            make_option("fargate", monthly=10.0, variant_key="ecs-fargate"),
            make_option("serverless", monthly=11.0, variant_key="lambda-apigw"),
            make_option("table", monthly=12.0, variant_key="dynamodb"),
            make_option("aurora", monthly=13.0, variant_key="aurora-serverless-v2"),
        ]
    )
    by_variant = {option["variant_key"]: option["badges"] for option in ranked}

    assert BADGE_MOST_RESILIENT in by_variant["ecs-fargate"]
    assert BADGE_FASTEST_DELIVERY in by_variant["lambda-apigw"]
    assert BADGE_LOWEST_OPS in by_variant["dynamodb"]
    assert BADGE_MOST_RESILIENT in by_variant["aurora-serverless-v2"]


def test_unknown_variant_earns_nothing_but_keeps_its_own_badges():
    ranked = rank_options(
        [
            make_option("x", monthly=1.0, variant_key="brand-new-thing", badges=["experimental"]),
            make_option("y", monthly=2.0, variant_key="other"),
        ]
    )
    inherited = [badge for badge in ranked[0]["badges"] if badge != BADGE_CHEAPEST]
    assert inherited == ["experimental"]
    assert ranked[0]["badges"][0] == BADGE_CHEAPEST


# ---------------------------------------------------------------------------
# 3. Graviton lever
# ---------------------------------------------------------------------------


def test_graviton_fires_with_a_numeric_saving_and_a_cited_basis():
    produced = graviton_lever(EC2_FILE, {"instance_type": "t3.large", "environment": "staging"})

    assert len(produced) == 1
    lever = produced[0]
    assert lever["id"] == LEVER_GRAVITON
    assert lever["estimated_savings_usd_monthly"] > 0
    assert "$" in lever["basis"]
    assert "t3.large" in lever["basis"] and "t4g.large" in lever["basis"]
    assert lever["confidence"] in ("high", "medium")


def test_graviton_scales_with_the_instance_count():
    one = graviton_lever(EC2_FILE, {"instance_type": "t3.large", "desired_capacity": 1})
    four = graviton_lever(EC2_FILE, {"instance_type": "t3.large", "desired_capacity": 4})

    assert four[0]["estimated_savings_usd_monthly"] == pytest.approx(
        one[0]["estimated_savings_usd_monthly"] * 4
    )


def test_graviton_does_not_fire_for_an_arm_instance():
    arm = {"main.tf": 'resource "aws_instance" "web" { instance_type = "t4g.large" }\n'}
    assert graviton_lever(arm, {"instance_type": "t4g.large"}) == []


def test_graviton_stays_silent_on_a_stack_that_buys_no_ec2():
    # The parameter exists on every variant of the recipe for comparability;
    # a Lambda-only stack is not buying an instance to re-architect.
    assert graviton_lever(LAMBDA_FILE, {"instance_type": "t3.large"}) == []


def test_graviton_reads_the_shape_out_of_the_variables_file():
    files = {
        "main.tf": 'resource "aws_instance" "web" { instance_type = var.instance_type }\n',
        "variables.tf": 'variable "instance_type" {\n  type    = string\n  default = "m5.large"\n}\n',
    }
    produced = graviton_lever(files, {})

    assert produced and "m5.large" in produced[0]["basis"]


def test_graviton_can_use_a_quote_the_caller_already_holds():
    quotes = [
        {
            "spec": {"service": "AmazonEC2", "region": "us-east-1", "instance_type": "t3.large"},
            "price_status": "known",
            "monthly_usd": "60.7360",
        }
    ]
    table = dict(build_rate_table())
    del table[("AmazonEC2", "us-east-1", "instance_type:t3.large")]

    produced = graviton_lever(EC2_FILE, {"instance_type": "t3.large"}, quotes, table)

    assert len(produced) == 1
    assert produced[0]["estimated_savings_usd_monthly"] == pytest.approx(11.68, rel=1e-3)
    assert "t4g.large" in produced[0]["basis"]


def test_an_unmatched_quote_never_substitutes_another_shapes_price():
    quotes = [
        {
            "spec": {"service": "AmazonEC2", "region": "us-east-1", "instance_type": "m5.large"},
            "price_status": "known",
            "monthly_usd": "70.0800",
        }
    ]
    table = dict(build_rate_table())
    del table[("AmazonEC2", "us-east-1", "instance_type:t3.large")]

    produced = graviton_lever(EC2_FILE, {"instance_type": "t3.large"}, quotes, table)

    # Still talked about (the swap is real), but explicitly UNQUANTIFIED rather
    # than priced from m5.large's number.
    assert len(produced) == 1
    assert produced[0]["estimated_savings_usd_monthly"] is None
    assert produced[0]["confidence"] == "medium"
    assert "UNQUANTIFIED" in produced[0]["basis"]


# ---------------------------------------------------------------------------
# 4. Spot advisory
# ---------------------------------------------------------------------------


def test_spot_advisory_is_unquantified_and_low_confidence():
    produced = spot_lever(EC2_FILE, {"instance_type": "t3.large", "environment": "staging"})

    assert len(produced) == 1
    lever = produced[0]
    assert lever["id"] == LEVER_SPOT
    assert lever["estimated_savings_usd_monthly"] is None
    assert lever["confidence"] == "low"
    assert "50-70%" in lever["basis"]
    assert "interrupt tolerance" in lever["basis"]


def test_spot_is_not_advised_for_production_or_unknown_lanes():
    assert spot_lever(EC2_FILE, {"instance_type": "t3.large", "environment": "prod"}) == []
    assert spot_lever(EC2_FILE, {"instance_type": "t3.large"}) == []


def test_spot_requires_actual_ec2_compute():
    assert spot_lever(LAMBDA_FILE, {"instance_type": "t3.large", "environment": "dev"}) == []


# ---------------------------------------------------------------------------
# 5. NAT gateway lever
# ---------------------------------------------------------------------------


def test_nat_lever_quantifies_against_both_published_rates():
    produced = nat_gateway_lever(NAT_FILE, {"region": "us-east-1"})

    assert len(produced) == 1
    lever = produced[0]
    assert lever["id"] == LEVER_NAT_GATEWAY
    assert lever["estimated_savings_usd_monthly"] is not None
    assert "32.85" in lever["basis"]  # $0.045/hr x 730
    assert "7.30" in lever["basis"]  # $0.01/hr x 730
    assert "$" in lever["basis"]


def test_nat_lever_is_silent_without_a_nat_gateway():
    assert nat_gateway_lever(EC2_FILE, {}) == []


# ---------------------------------------------------------------------------
# 6. Storage-class advisory
# ---------------------------------------------------------------------------


def test_storage_lever_is_advisory_for_dev_and_staging_buckets():
    for environment in ("dev", "staging"):
        produced = storage_class_lever(BUCKET_FILE, {"environment": environment})
        assert len(produced) == 1
        lever = produced[0]
        assert lever["id"] == LEVER_STORAGE_CLASS
        assert lever["estimated_savings_usd_monthly"] is None, "volume is unknown - stay honest"
        assert "30-day" in lever["basis"] and "128" in lever["basis"]


def test_storage_lever_skips_production_and_bucketless_stacks():
    assert storage_class_lever(BUCKET_FILE, {"environment": "prod"}) == []
    assert storage_class_lever(EC2_FILE, {"environment": "dev"}) == []


# ---------------------------------------------------------------------------
# 7. Rightsizing advisory
# ---------------------------------------------------------------------------


def test_rightsizing_fires_only_for_dev_lanes_above_the_family_floor():
    big = {"main.tf": 'resource "aws_instance" "web" { instance_type = "m5.xlarge" }\n'}

    dev = rightsizing_lever(big, {"environment": "dev", "desired_capacity": 1})
    assert len(dev) == 1
    assert dev[0]["id"] == LEVER_RIGHTSIZE
    assert dev[0]["estimated_savings_usd_monthly"] > 0
    assert "m5.large" in dev[0]["basis"]

    assert rightsizing_lever(big, {"environment": "prod"}) == []

    floor = {"main.tf": 'resource "aws_instance" "web" { instance_type = "t3.nano" }\n'}
    assert rightsizing_lever(floor, {"environment": "dev"}) == []


# ---------------------------------------------------------------------------
# 8. Aggregation
# ---------------------------------------------------------------------------


def test_aggregate_orders_by_saving_desc_with_unquantified_last():
    files = {
        "main.tf": (
            'resource "aws_instance" "web" { instance_type = "t3.large" }\n'
            'resource "aws_nat_gateway" "this" { allocation_id = "eipalloc-1" }\n'
        )
    }
    params = {"instance_type": "t3.large", "environment": "dev", "desired_capacity": 3}

    produced = aggregate_levers(files, params)
    ids = [lever["id"] for lever in produced]

    assert len(ids) == len(set(ids))
    savings = [lever["estimated_savings_usd_monthly"] for lever in produced]
    quantified = [value for value in savings if value is not None]
    assert savings[: len(quantified)] == sorted(quantified, reverse=True)
    assert None not in quantified
    assert all(value is None for value in savings[len(quantified):])
    assert set(ids) <= {
        LEVER_GRAVITON,
        LEVER_SPOT,
        LEVER_NAT_GATEWAY,
        LEVER_STORAGE_CLASS,
        LEVER_RIGHTSIZE,
    }


def test_aggregate_caps_at_six_levers():
    files = {
        "main.tf": (
            "".join(
                f'resource "aws_nat_gateway" "gw{index}" {{ allocation_id = "eipalloc-{index}" }}\n'
                for index in range(9)
            )
            + 'resource "aws_instance" "web" { instance_type = "t3.large" }\n'
            'resource "aws_s3_bucket" "layer" { bucket = "x" }\n'
        )
    }
    params = {"instance_type": "t3.large", "environment": "dev"}

    produced = aggregate_levers(files, params)

    assert len(produced) <= MAX_LEVERS
    assert len(produced) <= 6


def test_aggregate_is_pure_and_defensive():
    assert aggregate_levers({}, {}) == []
    assert aggregate_levers(None, None) == []
    files = dict(EC2_FILE)
    before = copy.deepcopy(files)
    aggregate_levers(files, {"instance_type": "t3.large"})
    assert files == before


def test_a_broken_lever_never_breaks_the_panel(monkeypatch):
    def explode(*_args: Any, **_kwargs: Any) -> List[Dict[str, Any]]:
        raise RuntimeError("lever exploded")

    monkeypatch.setattr(lever_module, "graviton_lever", explode)
    monkeypatch.setattr(
        lever_module, "LEVER_FUNCTIONS", (explode, lever_module.spot_lever)
    )

    produced = aggregate_levers(EC2_FILE, {"instance_type": "t3.large", "environment": "staging"})

    assert [lever["id"] for lever in produced] == [LEVER_SPOT]


# ---------------------------------------------------------------------------
# 9. Rate table
# ---------------------------------------------------------------------------


def test_build_rate_table_is_populated_and_keyed_as_documented():
    rates = build_rate_table()

    assert rates, "the rate table must never be empty"
    expected_key = ("AmazonEC2", "us-east-1", "instance_type:t3.micro")
    assert expected_key in rates, f"missing {expected_key}; got {sorted(rates)[:5]}..."
    assert rates[expected_key] > 0
    assert all(isinstance(value, float) for value in rates.values())
    assert all(len(key) == 3 for key in rates)


def test_rate_table_reports_its_provenance_and_any_degradation():
    report = rate_table_report()

    assert report["entries"] > 0
    assert report["sources"]
    assert isinstance(report["degraded"], bool)
    if report["degraded"]:
        assert report["note"]


def test_rate_table_degrades_to_the_builtin_table_when_pricing_is_absent(monkeypatch):
    """Air-gapped trimmed install: levers still render, and say they are approximate."""
    monkeypatch.setattr(lever_module, "_load_seed_terms", lambda: None)
    lever_module.build_rate_table_with_provenance.cache_clear()
    try:
        rates = build_rate_table()
        report = rate_table_report()

        assert rates
        assert ("AmazonEC2", "us-east-1", "instance_type:t3.micro") in rates
        assert report["degraded"] is True
        assert report["note"]
        assert lever_module.SOURCE_FALLBACK in report["sources"]
        produced = graviton_lever(EC2_FILE, {"instance_type": "t3.large"})
        assert produced and produced[0]["estimated_savings_usd_monthly"] > 0
    finally:
        lever_module.build_rate_table_with_provenance.cache_clear()


def test_natural_language_rates_are_readable():
    rates = build_rate_table()
    large = rates[("AmazonEC2", "us-east-1", "instance_type:t3.large")]
    arm = rates[("AmazonEC2", "us-east-1", "instance_type:t4g.large")]

    assert abs(large / lever_module.HOURS_PER_MONTH - 0.0832) < 1e-6
    assert abs(arm / lever_module.HOURS_PER_MONTH - 0.0672) < 1e-6


# ---------------------------------------------------------------------------
# 10. enrich_option
# ---------------------------------------------------------------------------


def test_enrich_option_attaches_levers_without_touching_the_original():
    option = make_option(
        "card",
        monthly=30.37,
        files=dict(EC2_FILE),
        params={"instance_type": "t3.large", "environment": "staging"},
    )
    snapshot = copy.deepcopy(option)

    enriched = enrich_option(option)

    assert option == snapshot
    assert isinstance(enriched["levers"], list) and enriched["levers"]
    assert enriched["levers"][0]["id"] == LEVER_GRAVITON


def test_enrich_option_admits_when_the_artifacts_are_gone():
    persisted = make_option("row", monthly=12.0)  # no files: read back from the DB

    enriched = enrich_option(persisted)

    assert enriched["levers"] == []
    assert "unavailable" in enriched["levers_note"]


# ---------------------------------------------------------------------------
# 11. Agent integration
# ---------------------------------------------------------------------------


def test_proposed_options_arrive_ranked_priced_and_annotated():
    result = propose()
    options = result["options"]

    assert options
    assert [option["rank"] for option in options] == list(range(1, len(options) + 1))

    crowned = [option for option in options if BADGE_CHEAPEST in option["badges"]]
    assert len(crowned) <= 1

    monthly = [option["est_monthly_usd"] for option in options]
    known = [value for value in monthly if value is not None]
    assert known == sorted(known), "known costs must ascend"
    assert monthly[len(known):] == [None] * (len(monthly) - len(known))

    for option in options:
        assert "levers" in option or "levers_error" in option
        if "levers" in option:
            assert isinstance(option["levers"], list)
            assert len(option["levers"]) <= MAX_LEVERS
            for lever in option["levers"]:
                assert {"id", "title", "estimated_savings_usd_monthly", "basis", "confidence"} <= set(lever)
        if option["est_monthly_usd"] is None:
            assert option["est_annual_usd"] is None
            assert option.get("cost_rank_note") == COST_RANK_NOTE_UNPRICED
        else:
            assert option["est_annual_usd"] == round(option["est_monthly_usd"] * 12, 4)


def test_the_ec2_card_carries_a_measurable_graviton_lever():
    result = propose()
    ec2 = [option for option in result["options"] if option["variant_key"] == "ec2-asg"]

    assert ec2, "the containerized web app recipe ships an ec2-asg variant"
    ids = [lever["id"] for lever in ec2[0]["levers"]]
    assert LEVER_GRAVITON in ids
    assert LEVER_SPOT in ids


def test_enrichment_failure_is_recorded_not_fatal(monkeypatch):
    def explode(*_args: Any, **_kwargs: Any) -> Dict[str, Any]:
        raise RuntimeError("boom")

    monkeypatch.setattr("services.architect.agent.enrich_option", explode)

    result = propose()

    assert result["options"]
    for option in result["options"]:
        assert option.get("levers_error") == "boom" or option.get("levers") == []


def test_ranking_failure_still_delivers_a_proposal(monkeypatch):
    def explode(*_args: Any, **_kwargs: Any) -> List[Dict[str, Any]]:
        raise RuntimeError("no ordering today")

    monkeypatch.setattr("services.architect.agent.rank_options", explode)

    result = propose()

    assert result["options"]
    assert [option["rank"] for option in result["options"]] == list(
        range(1, len(result["options"]) + 1)
    )


def test_levers_survive_the_round_trip_through_the_process_store():
    agent = ArchitectAgent(llm=None)
    created = asyncio.run(agent.propose("proj-store", WEB_APP_PROMPT))

    session = asyncio.run(agent.get_session(created["session_id"]))
    assert session is not None
    stored = {option["id"]: option for option in session["options"]}

    for option in created["options"]:
        twin = stored[option["id"]]
        assert twin["rank"] == option["rank"]
        assert twin["est_annual_usd"] == option["est_annual_usd"]
        assert twin["levers"] == option["levers"]


def test_database_rows_write_and_read_the_levers_column():
    from services.architect.agent import ProposalStore

    from test_architect_agent import FakeArchitectAdapter  # reused double (flat import: tests/ is not a package)

    adapter = FakeArchitectAdapter()
    writer = ArchitectAgent(llm=None, adapter=adapter)
    created = asyncio.run(writer.propose("proj-db", WEB_APP_PROMPT))

    statements = [sql for sql in adapter.statements if "INSERT INTO architect_options" in sql]
    assert statements
    assert any("levers_json" in sql for sql in statements)

    reader = ArchitectAgent(llm=None, adapter=adapter, store=ProposalStore())
    session = asyncio.run(reader.get_session(created["session_id"]))
    assert session is not None
    for option in session["options"]:
        assert isinstance(option["levers"], list)


# ---------------------------------------------------------------------------
# 12. Wire shape + the never-raises wrapper
# ---------------------------------------------------------------------------


TEST_USER = {"uid": "uid-ranking-levers", "email": "levers@example.com", "role": "admin"}


def build_client(adapter: Any = None) -> TestClient:
    """Minimal app wiring the architect router with auth stubbed out."""
    app = FastAPI()
    app.include_router(architect_router.router)
    app.dependency_overrides[verify_access_token] = lambda: dict(TEST_USER)
    app.dependency_overrides[architect_router.get_architect_adapter] = lambda: adapter
    return TestClient(app)


def test_session_options_endpoint_publishes_rank_badges_annual_and_levers():
    client = build_client(adapter=None)

    created = client.post(
        "/api/architect/sessions",
        json={"project_id": "proj-wire", "prompt": WEB_APP_PROMPT},
    )
    assert created.status_code == 200
    session_id = created.json()["session_id"]

    listing = client.get(f"/api/architect/sessions/{session_id}/options")
    assert listing.status_code == 200
    body = listing.json()

    assert body["count"] == len(body["options"])
    for option in body["options"]:
        assert isinstance(option["rank"], int)
        assert isinstance(option["badges"], list)
        assert option["est_annual_usd"] is None or isinstance(option["est_annual_usd"], (int, float))
        assert isinstance(option["levers"], list)
        assert "files" not in option  # the grid never echoes megabytes of HCL


def test_rank_and_enrich_returns_ordered_decorated_copies():
    options = [
        make_option("slow", monthly=20.0, files=dict(EC2_FILE), params={"instance_type": "t3.large"}),
        make_option("quick", monthly=4.0, variant_key="dynamodb"),
    ]
    snapshot = copy.deepcopy(options)

    ranked = rank_and_enrich(options)

    assert [option["id"] for option in ranked] == ["quick", "slow"]
    assert all("levers" in option for option in ranked)
    assert options == snapshot


def test_rank_and_enrich_records_rather_than_raises(monkeypatch):
    def explode(*_args: Any, **_kwargs: Any) -> List[Dict[str, Any]]:
        raise RuntimeError("ordering unavailable")

    monkeypatch.setattr("services.architect.ranking.rank_options", explode)

    ranked = rank_and_enrich([make_option("a", monthly=1.0), make_option("b", monthly=2.0)])

    assert [option["id"] for option in ranked] == ["a", "b"]
    assert ranked[0]["ranking_error"] == "ordering unavailable"
    assert [option["rank"] for option in ranked] == [1, 2]
