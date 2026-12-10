# SPDX-License-Identifier: MPL-2.0
"""F3.1a pricing core - pure-unit guard rails (no DB, no network, no fixtures).

These tests pin the behaviours that are expensive to get wrong in production:

1. PARSERS are forgiving but honest. A malformed bulk document must yield ``[]``
   with a warning, never an exception that aborts a sync midway, and never a
   fabricated rate.
2. RESOLVER maths is exact and DETERMINISTIC. Hourly rates use the AWS 730-hour
   convention with Decimal arithmetic (``0.0104 * 730 == 7.592`` exactly, not
   ``7.5919999...``), and an unmatched spec must be UNKNOWN - asserted as
   ``is None`` rather than "small", because ``0.0`` is indistinguishable from
   free and quietly defeats budget gates.
3. SEED DATA is labelled and real-coded. Bundled demo prices use genuine AWS
   bulk ``serviceCode`` spellings so a later live download merges instead of
   colliding, and every bundled unit is one the resolver can actually scale.
4. SYNC works with ``adapter=None`` (dry run) and with an INJECTED transport, so
   CI never touches pricing.us-east-1.amazonaws.com.
5. ESTIMATES fail closed: unknown lines contribute nothing to the total but are
   counted, and the seed stamp travels with the numbers.
"""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path

import pytest

from services.pricing import bulk_urls, sync
from services.pricing.parser import (
    compute_attribute_hash,
    parse_bulk_csv,
    parse_bulk_json,
)
from services.pricing.resolver import HOURS_PER_MONTH, PriceResolver, PriceStatus
from services.pricing.seed import (
    SEED_ALLOWED_UNITS,
    SEED_PRICES_AS_OF,
    seed_terms,
)
from services.pricing.service import estimate_from_specs, plan_json_estimate
from services.pricing.sync import (
    PricingSyncError,
    ensure_seed_if_empty,
    fetch_and_ingest,
    ingest_payload,
)

BACKEND_ROOT = Path(__file__).resolve().parents[2]
MIGRATION_PATH = BACKEND_ROOT / "migrations" / "versions" / "014_pricing_core.py"
CELERY_WORKER_PATH = BACKEND_ROOT / "celery_worker.py"


# ---------------------------------------------------------------------------
# Fixtures / sample payloads
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolated_price_store():
    """Keep the process-local dry-run store from bleeding between tests."""
    sync._clear_in_memory()
    yield
    sync._clear_in_memory()


SAMPLE_BULK_JSON = {
    "version": "v1.0",
    "offerCode": "AmazonEC2",
    "products": {
        "SKU-INST": {
            "sku": "SKU-INST",
            "productFamily": "Compute Instance",
            "attributes": {
                "instanceType": "t3.micro",
                "memory": "1 GiB",
                "vcpu": "2",
                "operatingSystem": "Linux",
                "usagetype": "t3.micro:OnDemand",
            },
        },
        "SKU-VOL": {
            "sku": "SKU-VOL",
            "productFamily": "Storage",
            "attributes": {"volumeType": "gp3", "volumeApiName": "gp3"},
        },
    },
    "terms": {
        "Offer": {
            "TERM-ONDEMAND": {
                "seller": "AmazonWebServices",
                "name": "Ec2 Instance US East",
                "skus": ["SKU-INST"],
                "termAttributes": {
                    "LeaseContractLength": "1yr",
                    "PurchaseOption": "No Upfront",
                },
                "priceDimensions": {
                    "DIM-HOUR": {
                        "unit": "Hrs",
                        "pricePerUnit": {"USD": "0.0104"},
                        "beginRange": "0",
                        "endRange": "Inf",
                        "description": "$0.0104 per Hour",
                        "appliesTo": ["SKU-INST"],
                    }
                },
            }
        },
        "Exclusive": {
            "TERM-VOLUME": {
                "skus": ["SKU-VOL"],
                "termAttributes": {},
                "priceDimensions": {
                    "DIM-STORAGE": {
                        "unit": "GB-Month",
                        "pricePerUnit": {"USD": "0.08"},
                        "description": "EBS gp3 storage",
                    }
                },
            }
        },
    },
}


# A realistic AWS bulk CSV: '#'-banner, quoted header, quoted commas in data.
SAMPLE_BULK_CSV = """# Version 1.0
# Offer Code: AmazonS3
# Last Updated Date: 2026-12-01T01:02:03Z
"Product Family","Attributes","Pricing:currency","unit","per unit","Begin Range","End Range","Description","Usage Type","Operation"
"Storage Storage","storageClass:Standard;productFamily:Storage Storage","USD","GB-Month","0.023","0","Inf","Amazon S3, Standard storage","TimedStorage-ByteHrs","CreateBucket"
"Requests","productFamily:Requests","USD","Requests","0.000005","0","1000","PUT requests, tier 1","PutRequests-Tier1","PutObject"
"""


# ---------------------------------------------------------------------------
# bulk_urls
# ---------------------------------------------------------------------------


def test_index_url_points_at_the_public_catalogue():
    assert bulk_urls.INDEX_URL.endswith("/offers/v1.0/aws/index.json")
    assert bulk_urls.INDEX_URL.startswith("https://pricing.")


def test_regional_url_uses_real_service_code_and_format():
    url = bulk_urls.region_file_url("AmazonEC2", "us-east-1")
    assert url == (
        "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws/"
        "AmazonEC2/current/us-east-1/index.Json"
    )
    assert bulk_urls.region_file_url("AmazonS3", "eu-west-1", "Csv").endswith(".Csv")
    # An unknown format must not produce an un-fetchable URL.
    assert bulk_urls.region_file_url("AmazonS3", "eu-west-1", "xml").endswith(".Json")


def test_service_offers_url_lists_every_region_for_one_offer():
    assert bulk_urls.service_offers_url("AWSLambda").endswith(
        "/offers/v1.0/aws/AWSLambda/current/index.json"
    )


# ---------------------------------------------------------------------------
# parser: JSON
# ---------------------------------------------------------------------------


def test_parse_bulk_json_normalises_products_plus_terms():
    terms = parse_bulk_json(SAMPLE_BULK_JSON)

    assert len(terms) == 2
    by_sku = {term["sku"]: term for term in terms}

    hour_term = by_sku["DIM-HOUR"]
    assert hour_term["service_code"] == "AmazonEC2"
    assert hour_term["rate"]["unit"] == "Hrs"
    assert hour_term["rate"]["per_unit"] == Decimal("0.0104")
    assert hour_term["rate"]["currency"] == "USD"
    # Product attributes ride along so the resolver can discriminate instance types.
    assert hour_term["attributes"]["instanceType"] == "t3.micro"
    # Term-level commitment attributes are captured too.
    assert hour_term["attributes"]["LeaseContractLength"] == "1yr"
    assert hour_term["attributes"]["termType"] == "Offer"

    volume_term = by_sku["DIM-STORAGE"]
    assert volume_term["rate"]["per_unit"] == Decimal("0.08")
    assert volume_term["attributes"]["volumeType"] == "gp3"


def test_parse_bulk_json_accepts_a_json_string_payload():
    import json

    assert len(parse_bulk_json(json.dumps(SAMPLE_BULK_JSON))) == 2


@pytest.mark.parametrize(
    "garbage",
    [
        {},
        {"hello": "world"},
        "<<< definitely not json >>>",
        None,
        42,
        [1, 2, 3],
        {"terms": "not-a-mapping"},
    ],
)
def test_parse_bulk_json_never_raises_on_odd_payloads(garbage):
    assert parse_bulk_json(garbage) == []


# ---------------------------------------------------------------------------
# parser: CSV
# ---------------------------------------------------------------------------


def test_parse_bulk_csv_strips_comments_and_reads_quoted_headers():
    terms = parse_bulk_csv(SAMPLE_BULK_CSV, service_code="AmazonS3", region="us-east-1")

    assert len(terms) == 2
    storage = terms[0]
    assert storage["service_code"] == "AmazonS3"
    assert storage["region"] == "us-east-1"
    assert storage["usage_type"] == "TimedStorage-ByteHrs"
    assert storage["operation"] == "CreateBucket"
    assert storage["rate"]["unit"] == "GB-Month"
    assert storage["rate"]["per_unit"] == Decimal("0.023")
    # Quoted commas inside a cell must survive intact.
    assert storage["rate"]["dimensions"]["description"] == "Amazon S3, Standard storage"
    # The Attributes blob is decoded into discrete key/value pairs.
    assert storage["attributes"]["storageClass"] == "Standard"

    assert terms[1]["rate"]["per_unit"] == Decimal("0.000005")


def test_parse_bulk_csv_without_a_service_column_uses_the_supplied_code():
    text = '"unit","per unit","Usage Type"\n' '"Hrs","0.096","m5.large:OnDemand"\n'
    terms = parse_bulk_csv(text, service_code="AmazonEC2")
    assert [term["service_code"] for term in terms] == ["AmazonEC2"]
    assert terms[0]["rate"]["per_unit"] == Decimal("0.096")


@pytest.mark.parametrize("blank", ["", "   ", "# only comments here\n", "random prose"])
def test_parse_bulk_csv_yields_no_terms_instead_of_raising(blank):
    assert parse_bulk_csv(blank) == []


def test_attribute_hash_is_stable_and_sensitive():
    terms = parse_bulk_json(SAMPLE_BULK_JSON)
    first, second = terms[0], dict(terms[0])

    assert compute_attribute_hash(first) == compute_attribute_hash(second)

    mutated = dict(first)
    mutated["attributes"] = {**first["attributes"], "instanceType": "t3.small"}
    assert compute_attribute_hash(mutated) != compute_attribute_hash(first)


# ---------------------------------------------------------------------------
# resolver
# ---------------------------------------------------------------------------


def _resolver(terms, **kwargs):
    return PriceResolver(terms, **kwargs)


def test_hourly_rates_use_the_730_hour_convention_exactly():
    resolver = _resolver(seed_terms(), prices_as_of=SEED_PRICES_AS_OF)
    quote = resolver.lookup({"service": "AmazonEC2", "instance_type": "t3.micro"})

    assert HOURS_PER_MONTH == 730
    assert quote.price_status == PriceStatus.KNOWN
    # Exact Decimal maths: 0.0104 * 730 == 7.592, published as 4dp money.
    assert quote.monthly_usd == Decimal("7.5920")
    assert quote.to_dict()["monthly_usd"] == "7.5920"
    assert quote.confidence == "high"


def test_gb_month_basis_obeys_an_overridden_assumption():
    terms = [
        {
            "sku": "s3-std",
            "service_code": "AmazonS3",
            "usage_type": "TimedStorage-ByteHrs",
            "operation": "CreateBucket",
            "region": "us-east-1",
            "attributes": {
                "storageClass": "Standard",
                "usagetype": "TimedStorage-ByteHrs",
            },
            "rate": {
                "unit": "GB-Month",
                "per_unit": Decimal("0.023"),
                "dimensions": {},
            },
        }
    ]
    # The spec identifies the meter exactly (decisive usage-type match); only the
    # QUANTITY differs between the two calls.
    spec = {"service": "AmazonS3", "usage_type": "TimedStorage-ByteHrs"}
    defaulted = _resolver(terms).lookup(spec)
    overridden = _resolver(terms, assumptions={"s3_gb_months": 250}).lookup(spec)

    assert defaulted.monthly_usd == Decimal(
        "2.3000"
    )  # documented default: 100 GB-months
    assert overridden.monthly_usd == Decimal("5.7500")  # 250 * 0.023
    # Leaning on the shipped default must be visibly weaker than a real figure.
    assert defaulted.confidence == "medium"
    assert overridden.confidence in ("high", "medium")


def test_missing_assumption_still_prices_but_downgrades_confidence():
    quote = _resolver(seed_terms()).lookup({"service": "AmazonS3"})
    assert quote.price_status == PriceStatus.KNOWN
    assert quote.confidence in ("medium", "low")


def test_unmatched_spec_fails_closed_and_is_never_zero():
    resolver = _resolver(seed_terms(), prices_as_of=SEED_PRICES_AS_OF)
    quote = resolver.lookup({"service": "AmazonRDS", "instance_type": "db.r5.large"})

    assert quote.price_status == PriceStatus.UNKNOWN_PRICE
    assert quote.monthly_usd is None
    assert quote.monthly_usd != 0
    assert quote.monthly_usd != 0.0
    assert "FAIL-CLOSED" in (quote.note or "")


def test_wrong_region_does_not_borrow_another_regions_price():
    quote = _resolver(seed_terms()).lookup(
        {"service": "AmazonEC2", "region": "eu-central-1", "instance_type": "t3.micro"}
    )
    assert quote.price_status == PriceStatus.UNKNOWN_PRICE
    assert quote.monthly_usd is None


def test_lookup_is_deterministic_across_identical_calls():
    resolver = _resolver(seed_terms(), prices_as_of=SEED_PRICES_AS_OF)
    spec = {"service": "AmazonEC2", "region": "us-east-1", "instance_type": "m5.large"}

    first = resolver.lookup(spec).to_dict()
    for _ in range(5):
        assert resolver.lookup(spec).to_dict() == first


def test_cheapest_match_among_equals_prefers_the_requested_variant():
    resolver = _resolver(seed_terms())
    micro = resolver.lookup({"service": "AmazonEC2", "instance_type": "t3.micro"})
    medium = resolver.lookup({"service": "AmazonEC2", "instance_type": "t3.medium"})

    assert Decimal(micro.to_dict()["monthly_usd"]) < Decimal(
        medium.to_dict()["monthly_usd"]
    )
    assert micro.confidence == "high"


def test_operating_system_is_part_of_the_identity():
    resolver = _resolver(seed_terms())
    linux = resolver.lookup({"service": "AmazonEC2", "instance_type": "t3.micro"})
    windows = resolver.lookup(
        {
            "service": "AmazonEC2",
            "instance_type": "t3.micro",
            "operating_system": "Windows",
        }
    )
    assert Decimal(windows.to_dict()["monthly_usd"]) > Decimal(
        linux.to_dict()["monthly_usd"]
    )
    assert windows.confidence == "high"


def test_coverage_reports_services_and_term_count():
    resolver = _resolver(seed_terms())
    coverage = resolver.coverage()

    assert coverage["term_count"] == len(seed_terms())
    assert coverage["services"] == sorted(coverage["services"])
    assert "AmazonEC2" in coverage["services"]


def test_resolver_survives_an_empty_term_table():
    quote = _resolver([]).lookup({"service": "AmazonEC2", "instance_type": "t3.micro"})
    assert quote.price_status == PriceStatus.UNKNOWN_PRICE
    assert quote.monthly_usd is None


# ---------------------------------------------------------------------------
# seed
# ---------------------------------------------------------------------------


def test_seed_catalogue_is_populated_and_labelled():
    terms = seed_terms()

    assert terms
    assert all(term["attributes"].get("_source") == "seed" for term in terms)
    assert all(isinstance(term["rate"]["per_unit"], Decimal) for term in terms)


def test_seed_uses_only_scalable_units():
    for term in seed_terms():
        assert term["rate"]["unit"] in SEED_ALLOWED_UNITS


def test_seed_service_codes_are_the_real_bulk_spellings():
    codes = {term["service_code"] for term in seed_terms()}
    assert codes == {"AmazonEC2", "AmazonS3", "AWSLambda", "AmazonEBS", "AmazonVPC"}


def test_seed_covers_the_resources_the_generator_emits():
    resolver = _resolver(seed_terms(), prices_as_of=SEED_PRICES_AS_OF)
    priced = {
        "ec2": resolver.lookup({"service": "AmazonEC2", "instance_type": "t3.micro"}),
        "s3": resolver.lookup({"service": "AmazonS3"}),
        "lambda": resolver.lookup({"service": "AWSLambda"}),
        "ebs": resolver.lookup({"service": "AmazonEBS", "volume_type": "gp3"}),
        "transfer": resolver.lookup({"service": "AmazonVPC", "transfer_gb": 10}),
    }
    assert all(quote.price_status == PriceStatus.KNOWN for quote in priced.values())


def test_seed_t3_micro_resolves_to_the_published_figure():
    quote = _resolver(seed_terms(), prices_as_of=SEED_PRICES_AS_OF).lookup(
        {"service": "AmazonEC2", "instance_type": "t3.micro"}
    )
    # 0.0104 USD/h x 730 h = 7.592 USD/month
    assert quote.to_dict()["monthly_usd"] == "7.5920"


def test_seed_terms_are_rebuilt_not_shared():
    first, second = seed_terms(), seed_terms()
    assert first == second
    assert first[0] is not second[0]


# ---------------------------------------------------------------------------
# sync
# ---------------------------------------------------------------------------


def test_ingest_payload_dry_run_summarises_without_persisting():
    summary = ingest_payload(None, "AmazonEC2", "us-east-1", SAMPLE_BULK_JSON)

    assert summary["items"] == 2
    assert summary["items"] > 0
    assert len(summary["checksum"]) == 64
    assert summary["effective_date"] == __import__("datetime").date.today().isoformat()
    assert summary["persisted"] is False
    assert summary["source"] == "aws_bulk"


def test_ingest_payload_checksum_tracks_the_raw_bytes():
    a = ingest_payload(None, "AmazonEC2", "us-east-1", SAMPLE_BULK_JSON)
    b = ingest_payload(
        None, "AmazonEC2", "us-east-1", {"offerCode": "Other", "terms": {}}
    )
    assert a["checksum"] != b["checksum"]


def test_ingest_payload_parses_csv_text_too():
    summary = ingest_payload(None, "AmazonS3", "us-east-1", SAMPLE_BULK_CSV)
    assert summary["items"] == 2


def test_fetch_and_ingest_uses_the_injected_transport_only():
    seen = []

    def fake_transport(url: str) -> str:
        seen.append(url)
        import json

        return json.dumps(SAMPLE_BULK_JSON)

    summary = fetch_and_ingest(None, "AmazonEC2", "us-east-1", transport=fake_transport)

    assert seen == [bulk_urls.region_file_url("AmazonEC2", "us-east-1")]
    assert summary["items"] == 2
    assert summary["url"] == seen[0]


def test_fetch_and_ingest_wraps_transport_failures():
    def exploding_transport(url: str) -> str:
        raise OSError("dns exploded")

    with pytest.raises(PricingSyncError):
        fetch_and_ingest(None, "AmazonEC2", "us-east-1", transport=exploding_transport)


def test_fetch_and_ingest_rejects_a_body_it_cannot_understand():
    with pytest.raises(PricingSyncError):
        fetch_and_ingest(None, "AmazonEC2", "us-east-1", transport=lambda url: "{}")


def test_ensure_seed_if_empty_bootstraps_once():
    first = ensure_seed_if_empty(None)
    second = ensure_seed_if_empty(None)

    assert first["seeded"] is True
    assert first["items"] == len(seed_terms())
    assert first["prices_as_of"] == SEED_PRICES_AS_OF
    assert second["seeded"] is False


# ---------------------------------------------------------------------------
# persistence path against a FAKE adapter (still no database, no network)
# ---------------------------------------------------------------------------


class FakeAdapter:
    """Implements just enough SQL for the pricing writer/reader to run offline.

    Purpose: prove the persistence code path (statement shapes, parameter names,
    delete-then-insert refresh, snapshot upsert semantics) without spinning up
    Postgres. It is deliberately dumb - it pattern-matches the statements the
    pricing module emits and nothing else.
    """

    def __init__(self) -> None:
        self.snapshots: dict = {}
        self.terms: list = []
        self.statements: list = []

    async def execute_query(self, sql: str, params=None):  # noqa: ANN001
        statement = " ".join(sql.split())
        self.statements.append(statement)
        params = params or {}

        if statement.startswith("INSERT INTO price_snapshots"):
            key = (
                params["service_code"],
                params["region"],
                params["effective_date"],
                params["source"],
            )
            existing = next(
                (row_id for row_id, row in self.snapshots.items() if row["key"] == key),
                None,
            )
            row_id = existing or params["id"]
            self.snapshots[row_id] = {
                "key": key,
                "id": row_id,
                "service_code": params["service_code"],
                "region": params["region"],
                "effective_date": params["effective_date"],
                "source": params["source"],
                "checksum": params["checksum"],
                "item_count": params["item_count"],
            }
            return [(row_id,)]

        if statement.startswith("SELECT id FROM price_snapshots"):
            match = [
                row["id"]
                for row in self.snapshots.values()
                if row["key"]
                == (
                    params["service_code"],
                    params["region"],
                    params["effective_date"],
                    params["source"],
                )
            ]
            return [(row_id,) for row_id in match]

        if statement.startswith("DELETE FROM price_terms"):
            self.terms = [
                t for t in self.terms if t["snapshot_id"] != params["snapshot_id"]
            ]
            return []

        if statement.startswith("INSERT INTO price_terms"):
            indices = sorted(
                {
                    int(key.rsplit("_", 1)[1])
                    for key in params
                    if key.rsplit("_", 1)[-1].isdigit()
                }
            )
            for index in indices:
                self.terms.append(
                    {
                        "id": params[f"id_{index}"],
                        "snapshot_id": params[f"snapshot_id_{index}"],
                        "sku": params[f"sku_{index}"],
                        "service_code": params[f"service_code_{index}"],
                        "usage_type": params[f"usage_type_{index}"],
                        "operation": params[f"operation_{index}"],
                        "attribute_hash": params[f"attribute_hash_{index}"],
                        "rate_json": params[f"rate_json_{index}"],
                        "region": params[f"region_{index}"],
                    }
                )
            return []

        if statement.startswith("SELECT COUNT(*) FROM price_snapshots"):
            return [(len(self.snapshots),)]

        if statement.startswith("SELECT DISTINCT ON"):
            newest: dict = {}
            for row in self.snapshots.values():
                current = newest.get(row["service_code"])
                if current is None or row["effective_date"] > current["effective_date"]:
                    newest[row["service_code"]] = row
            return [
                (
                    row["id"],
                    row["service_code"],
                    row["region"],
                    row["effective_date"],
                    row["source"],
                )
                for row in newest.values()
            ]

        if statement.startswith("SELECT sku, service_code"):
            return [
                (
                    row["sku"],
                    row["service_code"],
                    row["usage_type"],
                    row["operation"],
                    row["attribute_hash"],
                    row["rate_json"],
                    row["region"],
                )
                for row in self.terms
                if row["snapshot_id"] == params["snapshot_id"]
            ]

        raise AssertionError(f"FakeAdapter saw an unexpected statement: {statement}")


def test_ingest_payload_persists_through_the_adapter():
    adapter = FakeAdapter()
    summary = ingest_payload(adapter, "AmazonEC2", "us-east-1", SAMPLE_BULK_JSON)

    assert summary["persisted"] is True
    assert summary["items"] == 2
    assert len(adapter.snapshots) == 1
    assert len(adapter.terms) == 2
    assert any("DELETE FROM price_terms" in sql for sql in adapter.statements)
    # Rates survive the JSON round-trip as exact decimals.
    stored = next(term for term in adapter.terms if term["sku"] == "DIM-HOUR")
    assert '"per_unit":"0.0104"' in stored["rate_json"]
    assert len(stored["attribute_hash"]) == 64


def test_reingesting_the_same_day_refreshes_instead_of_duplicating():
    adapter = FakeAdapter()
    first = ingest_payload(adapter, "AmazonEC2", "us-east-1", SAMPLE_BULK_JSON)
    second = ingest_payload(adapter, "AmazonEC2", "us-east-1", SAMPLE_BULK_JSON)

    assert len(adapter.snapshots) == 1
    assert len(adapter.terms) == 2
    assert second["checksum"] == first["checksum"]


def test_ensure_seed_then_estimate_round_trip_against_the_fake_adapter():
    adapter = FakeAdapter()
    seeded = ensure_seed_if_empty(adapter)

    assert seeded["seeded"] is True
    assert seeded["prices_as_of"] == SEED_PRICES_AS_OF
    assert ensure_seed_if_empty(adapter)["seeded"] is False  # idempotent

    result = estimate_from_specs(
        [{"service": "AmazonEC2", "instance_type": "t3.micro"}], adapter=adapter
    )
    assert result["breakdown"][0]["quote"]["monthly_usd"] == "7.5920"
    assert result["prices_as_of"] == SEED_PRICES_AS_OF
    assert result["source"] == "seed"


# ---------------------------------------------------------------------------
# service facade
# ---------------------------------------------------------------------------


def test_estimate_from_specs_totals_only_the_known_lines():
    result = estimate_from_specs(
        [
            {"service": "AmazonEC2", "instance_type": "t3.micro"},
            {"service": "AmazonS3", "storage_gb": 100},
            {"service": "AmazonRDS", "instance_class": "db.r5.large"},
        ]
    )

    statuses = [entry["quote"]["price_status"] for entry in result["breakdown"]]
    assert statuses.count("known") == 2
    assert statuses.count("unknown_price") == 1

    known_total = sum(
        Decimal(entry["quote"]["monthly_usd"])
        for entry in result["breakdown"]
        if entry["quote"]["price_status"] == "known"
    )
    assert Decimal(result["total_monthly_usd"]) == known_total
    assert result["coverage"] == {"priced": 2, "unknown": 1}
    # Unknown lines must NOT dilute the total towards zero.
    assert Decimal(result["total_monthly_usd"]) > Decimal("7.5920")


def test_estimate_from_specs_carries_the_seed_stamp():
    result = estimate_from_specs(
        [{"service": "AmazonEC2", "instance_type": "t3.micro"}]
    )

    assert result["prices_as_of"] == SEED_PRICES_AS_OF
    assert result["source"] == "seed"
    assert result["breakdown"][0]["quote"]["prices_as_of"] == SEED_PRICES_AS_OF


def test_estimate_from_specs_handles_an_empty_input():
    result = estimate_from_specs([])
    assert result["breakdown"] == []
    assert Decimal(result["total_monthly_usd"]) == Decimal("0.0000")
    assert result["coverage"] == {"priced": 0, "unknown": 0}


async def test_estimate_from_specs_is_also_awaitable_from_async_callers():
    result = await estimate_from_specs(
        [{"service": "AmazonEC2", "instance_type": "t3.micro"}]
    )
    assert result["breakdown"][0]["quote"]["monthly_usd"] == "7.5920"


TOFU_PLAN = {
    "format_version": "1.2",
    "resource_changes": [
        {
            "address": "aws_instance.web",
            "type": "aws_instance",
            "name": "web",
            "change": {"actions": ["create"], "after": {"instance_type": "t3.micro"}},
        },
        {
            "address": "aws_s3_bucket.assets",
            "type": "aws_s3_bucket",
            "name": "assets",
            "change": {"actions": ["create"], "after": {"bucket": "iacgenie-assets"}},
        },
        {
            "address": "aws_db_instance.orders",
            "type": "aws_db_instance",
            "name": "orders",
            "change": {
                "actions": ["create"],
                "after": {"instance_class": "db.t3.micro"},
            },
        },
        {
            "address": "aws_mystery.thang",
            "type": "aws_mystery",
            "name": "thang",
            "change": {"actions": ["create"], "after": {}},
        },
        {
            "address": "aws_instance.retired",
            "type": "aws_instance",
            "name": "retired",
            "change": {"actions": ["delete"], "before": {"instance_type": "t3.nano"}},
        },
    ],
}


def test_plan_json_estimate_prices_mapped_types_and_fails_closed_elsewhere():
    result = plan_json_estimate(TOFU_PLAN)
    by_address = {entry["address"]: entry for entry in result["breakdown"]}

    # EC2 is fully mapped and priced.
    assert by_address["aws_instance.web"]["quote"]["price_status"] == "known"
    assert by_address["aws_instance.web"]["quote"]["monthly_usd"] == "7.5920"

    # S3 buckets are mapped too (priced off the documented GB-months default).
    assert by_address["aws_s3_bucket.assets"]["quote"]["price_status"] == "known"

    # RDS and unmapped providers stay UNKNOWN - never a fabricated number.
    assert (
        by_address["aws_db_instance.orders"]["quote"]["price_status"] == "unknown_price"
    )
    assert by_address["aws_db_instance.orders"]["quote"]["monthly_usd"] is None
    assert by_address["aws_mystery.thang"]["quote"]["price_status"] == "unknown_price"
    assert "no pricing mapping for resource type aws_mystery yet" in (
        by_address["aws_mystery.thang"].get("note") or ""
    )

    # Destroys are not estimates; they are reported as skipped.
    assert "aws_instance.retired" not in by_address
    assert [item["address"] for item in result["skipped"]] == ["aws_instance.retired"]
    assert result["plan_format"] == "1.2"


def test_plan_json_estimate_totals_exclude_unknowns():
    result = plan_json_estimate(TOFU_PLAN)
    known = sum(
        Decimal(entry["quote"]["monthly_usd"])
        for entry in result["breakdown"]
        if entry["quote"]["price_status"] == "known"
    )
    assert Decimal(result["total_monthly_usd"]) == known
    assert result["coverage"]["unknown"] >= 2


def test_plan_json_estimate_survives_junk_documents():
    assert plan_json_estimate({})["breakdown"] == []
    assert plan_json_estimate({"resource_changes": "nope"})["breakdown"] == []


# ---------------------------------------------------------------------------
# migration + scheduler wiring (text-level: no DB, no broker)
# ---------------------------------------------------------------------------


def test_migration_creates_all_four_pricing_tables():
    text = MIGRATION_PATH.read_text(encoding="utf-8")
    for table in (
        "price_snapshots",
        "price_terms",
        "cost_assumptions",
        "cost_estimates",
    ):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in text


def test_migration_indexes_and_chain_are_present():
    text = MIGRATION_PATH.read_text(encoding="utf-8")
    assert "ix_price_terms_service_region" in text
    assert "ix_price_terms_attribute_hash" in text
    assert "UNIQUE (service_code, region, effective_date, source)" in text

    revision = re.search(r'^revision\s*=\s*"([^"]+)"', text, re.MULTILINE).group(1)
    down_revision = re.search(
        r'^down_revision\s*=\s*"([^"]+)"', text, re.MULTILINE
    ).group(1)

    # Chain onto the highest revision that PREDATES this one. Written originally as
    # "the highest revision in the tree", which quietly assumed 014 would stay the
    # tip forever - F3.2's migration 015 invalidated that reading. Comparing against
    # predecessors locks the invariant the test actually cares about: every revision
    # hangs off its immediate predecessor, so the chain has no gap and no fork.
    others = sorted(
        path.stem.split("_")[0]
        for path in (BACKEND_ROOT / "migrations" / "versions").glob("[0-9]*_*.py")
        if path.stem.split("_")[0] != revision
    )
    predecessors = [number for number in others if number < revision]
    assert predecessors, "no predecessor revision found for " + revision
    assert down_revision == predecessors[-1]


def test_daily_price_sync_task_drives_the_real_body_without_touching_the_network(
    monkeypatch,
):
    """Beat resilience: a dead endpoint must degrade to per-service errors."""
    import celery_worker
    from services.pricing import sync as sync_module

    def dead_transport(url: str) -> str:
        raise OSError("no route to pricing.us-east-1.amazonaws.com")

    monkeypatch.setattr(sync_module, "_default_transport", dead_transport)

    results = celery_worker.price_sync_daily()

    assert set(results) == {
        "AmazonEC2:us-east-1",
        "AmazonS3:us-east-1",
        "AWSLambda:us-east-1",
    }
    assert all(entry["status"] == "error" for entry in results.values())


def test_daily_price_sync_task_records_successful_snapshots(monkeypatch):
    import json

    import celery_worker
    from services.pricing import sync as sync_module

    monkeypatch.setattr(
        sync_module, "_default_transport", lambda url: json.dumps(SAMPLE_BULK_JSON)
    )
    # Pinned HERMETICALLY on purpose. This test is about the beat driving the real
    # sync body and recording successes - not about persistence. Left unpinned, a
    # developer-local .env drags a live Postgres engine (bound to whichever event
    # loop opened it first) into an ``asyncio.run`` per service, and the run fails
    # on a cross-loop future rather than on anything this test measures.
    monkeypatch.setattr(celery_worker, "_get_optional_adapter", lambda: None)

    results = celery_worker.price_sync_daily()

    assert all(entry["status"] == "ok" for entry in results.values())
    assert all(entry["items"] == 2 for entry in results.values())


def test_daily_price_sync_task_is_registered_and_network_safe():
    text = CELERY_WORKER_PATH.read_text(encoding="utf-8")

    assert '@celery_app.task(name="celery_worker.price_sync_daily")' in text
    assert "PRICE_SYNC_SERVICE_REGIONS" in text
    for service_code, region in (
        ("AmazonEC2", "us-east-1"),
        ("AmazonS3", "us-east-1"),
        ("AWSLambda", "us-east-1"),
    ):
        assert f'("{service_code}", "{region}")' in text
    # The beat must never explode on a network hiccup.
    assert "except PricingSyncError" in text
