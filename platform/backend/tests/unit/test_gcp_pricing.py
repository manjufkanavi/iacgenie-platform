# SPDX-License-Identifier: MPL-2.0
"""P5.1 GCP pricing - pure-unit guard rails (no DB, no network, no google libs).

Same doctrines as ``test_pricing_core.py``, aimed at the GCP door:

1. The catalogue reader is FORGIVING BUT HONEST: exotic/missing shapes yield
   fewer terms with a warning, never an exception mid-sync and never a
   fabricated rate.
2. Money is DECIMAL and lands in the HOUSE term shape, so the shared resolver
   can price a GCP machine type exactly (``0.0335 * 730 == 24.455``).
3. Units the resolver cannot scale stay unscaled - which the resolver REFUSES,
   i.e. UNKNOWN. That is the fail-closed lever, asserted as ``is None``.
4. Writes go through ``services.pricing.sync.ingest_terms`` with
   ``source='gcp_catalog'``, so a GCP figure can never impersonate an AWS bulk
   download in ``price_snapshots``.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from services.pricing import sync
from services.pricing.gcp import (
    GCP_PRICE_SOURCE,
    UNIT_GB_MONTH,
    UNIT_HOURS,
    UNIT_UNSPECIFIED,
    ingest_gcp_skus,
    normalise_gcp_sku,
    parse_gcp_catalog,
)
from services.pricing.resolver import PriceResolver, PriceStatus

# ---------------------------------------------------------------------------
# Sample catalogue (shapes taken from the Cloud Billing SKU list)
# ---------------------------------------------------------------------------


_CPU_SKU = {
    "name": "projects/9/skus/N2CORE",
    "description": "Compute Engine CPU n2-standard-4 in us-central1",
    "category": {
        "serviceDisplayName": "Compute Engine",
        "resourceGroup": "Compute",
        "resourceFamily": "CPU",
        "usageType": "Running core in us-central1",
    },
    "serviceRegions": ["us-central1"],
    "pricingInfo": [
        {
            "startTime": "2023-01-01T00:00:00Z",
            "currencyCode": "USD",
            "pricingExpression": {
                "usageUnit": "hour",
                "usageUnitDescription": "per vCPU per hour",
                "baseUnits": ["core-hour"],
                "displayQuantity": 1,
                "tieredRates": [
                    {"startUsageAmount": 0, "conversionRate": 1, "unitCost": "0.0335"}
                ],
            },
        }
    ],
}

_DISK_SKU = {
    "name": "projects/9/skus/N2SSD",
    "description": "us-central1 N2 SSD disk capacity",
    "category": {
        "serviceDisplayName": "Compute Engine",
        "resourceGroup": "Compute",
        "resourceFamily": "PersistentDisk",
        "usageType": "SSD Disk Capacity",
    },
    "serviceRegions": ["us-central1"],
    "pricingInfo": [
        {
            "startTime": "2024-06-01T00:00:00Z",
            "currencyCode": "USD",
            "pricingExpression": {
                "usageUnit": "month",
                "usageUnitDescription": "per GB per month",
                "baseUnits": ["byte-month"],
                "displayQuantity": 1,
                "tieredRates": [
                    {"startUsageAmount": 0, "conversionRate": 1, "unitCost": "$0.0430"}
                ],
            },
        }
    ],
}

_EGRESS_SKU = {
    "name": "projects/9/skus/EGRESS",
    "description": "Internet egress bandwidth",
    "category": {
        "serviceDisplayName": "Compute Engine",
        "resourceGroup": "Networking",
        "resourceFamily": "PremiumNetworkRating",
        "usageType": "North America to Asia",
    },
    "serviceRegions": ["global"],
    "pricingInfo": [
        {
            "startTime": "2024-01-01T00:00:00Z",
            "currencyCode": "USD",
            "pricingExpression": {
                "usageUnit": "gibiByte",
                "usageUnitDescription": "per GiB",
                "baseUnits": ["gibiByte"],
                "displayQuantity": 1,
                "tieredRates": [
                    {"startUsageAmount": 0, "conversionRate": 1, "unitCost": "0.12"}
                ],
            },
        }
    ],
}

_BIGQUERY_SKU = {
    "name": "projects/9/skus/BQSTORE",
    "description": "BigQuery active storage",
    "category": {"serviceDisplayName": "BigQuery", "resourceFamily": "Storage"},
    "serviceRegions": ["us"],
    "pricingInfo": [
        {
            "startTime": "2024-01-01T00:00:00Z",
            "currencyCode": "USD",
            "pricingExpression": {
                "usageUnit": "month",
                "usageUnitDescription": "per GB per month",
                "displayQuantity": 1,
                "tieredRates": [
                    {"startUsageAmount": 0, "conversionRate": 1, "unitCost": "0.02"}
                ],
            },
        }
    ],
}

_UNPRICED_SKU = {
    "name": "projects/9/skus/LEGACY",
    "description": "Retired meter with no pricing information",
    "category": {"serviceDisplayName": "Compute Engine"},
}

_LEGACY_RATE_SKU = {
    "name": "projects/9/skus/OLDRATE",
    "description": "e2-medium standard instance core",
    "category": {
        "serviceDisplayName": "Compute Engine",
        "resourceFamily": "CPU",
        "usageType": "Running core",
    },
    "serviceRegions": ["europe-west1"],
    "pricingInfo": [{"startTime": "2022-01-01T00:00:00Z", "rate": {"amount": 0.067}}],
}

CATALOG_PAGE = {
    "resources": [{"skus": [_CPU_SKU, _DISK_SKU, _EGRESS_SKU, _BIGQUERY_SKU]}],
    "nextPageToken": "token-2",
}


@pytest.fixture(autouse=True)
def _isolated_price_store():
    """Keep the process-local dry-run store from bleeding between tests."""
    sync._clear_in_memory()
    yield
    sync._clear_in_memory()


class RecordingAdapter:
    """Stand-in DB adapter that records SQL instead of executing it."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def execute_query(self, sql: str, params: dict | None = None):
        self.calls.append((sql, params or {}))

        async def _coroutine():
            return []

        return _coroutine()

    def execute_command(self, sql: str, params: dict | None = None):
        return self.execute_query(sql, params)

    @property
    def statements(self) -> str:
        return "\n".join(sql for sql, _ in self.calls)


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def test_cpu_sku_parses_into_an_hourly_house_term():
    terms = parse_gcp_catalog([_CPU_SKU], service_code="ComputeEngine", region="us-central1")

    assert len(terms) == 1
    term = terms[0]
    assert term["sku"] == "projects/9/skus/N2CORE"
    assert term["service_code"] == "ComputeEngine"
    assert term["region"] == "us-central1"
    assert term["rate"]["unit"] == UNIT_HOURS
    assert term["rate"]["currency"] == "USD"
    # Decimal, not float: 0.0335 stays exact.
    assert term["rate"]["per_unit"] == Decimal("0.0335")


def test_machine_type_is_extracted_into_the_resolvers_decisive_attribute():
    term = normalise_gcp_sku(_CPU_SKU, service_code="ComputeEngine")

    assert term["attributes"]["machineType"] == "n2-standard-4"
    # Aliased onto the attribute name the shared resolver scores DECISIVELY.
    assert term["attributes"]["instanceType"] == "n2-standard-4"


def test_a_bare_family_word_is_not_mistaken_for_a_machine_type():
    """Heuristic honesty: 'N2 predefined' names a family, not a purchasable type."""
    sku = dict(_CPU_SKU, description="us-central1 N2 predefined instance core")

    term = normalise_gcp_sku(sku, service_code="ComputeEngine")

    assert "machineType" not in term["attributes"]
    assert "instanceType" not in term["attributes"]


def test_storage_sku_is_classified_as_gb_month():
    term = normalise_gcp_sku(_DISK_SKU, service_code="ComputeEngine")

    assert term["rate"]["unit"] == UNIT_GB_MONTH
    assert term["rate"]["per_unit"] == Decimal("0.0430")  # '$' decoration stripped


def test_unscalable_meter_keeps_an_unspecified_unit_instead_of_guessing():
    term = normalise_gcp_sku(_EGRESS_SKU, service_code="ComputeEngine")

    assert term["rate"]["unit"] == UNIT_UNSPECIFIED


def test_retired_rate_shape_is_still_read():
    term = normalise_gcp_sku(_LEGACY_RATE_SKU, service_code="ComputeEngine")

    assert term["rate"]["per_unit"] == Decimal("0.067")
    assert term["region"] == "europe-west1"


def test_newest_pricing_info_wins_over_history():
    older = {
        "startTime": "2020-01-01T00:00:00Z",
        "currencyCode": "USD",
        "pricingExpression": {
            "usageUnit": "hour",
            "displayQuantity": 1,
            "tieredRates": [{"unitCost": "9.99"}],
        },
    }
    sku = dict(_CPU_SKU, pricingInfo=[older, _CPU_SKU["pricingInfo"][0]])

    term = normalise_gcp_sku(sku, service_code="ComputeEngine")

    assert term["rate"]["per_unit"] == Decimal("0.0335")


def test_display_quantity_divides_so_rates_become_per_unit():
    expression = {
        "usageUnit": "hour",
        "displayQuantity": 1000,
        "tieredRates": [{"unitCost": "12.5"}],
    }
    sku = dict(_CPU_SKU, pricingInfo=[{"startTime": "2024-01-01T00:00:00Z", "pricingExpression": expression}])

    term = normalise_gcp_sku(sku, service_code="ComputeEngine")

    assert term["rate"]["per_unit"] == Decimal("0.0125")


def test_other_services_are_filtered_out_of_the_snapshot():
    terms = parse_gcp_catalog(CATALOG_PAGE, service_code="ComputeEngine", region="us-central1")

    assert [_t["sku"] for _t in terms] == [
        "projects/9/skus/N2CORE",
        "projects/9/skus/N2SSD",
        "projects/9/skus/EGRESS",
    ]


def test_sku_without_pricing_information_is_dropped_not_zeroed():
    assert normalise_gcp_sku(_UNPRICED_SKU, service_code="ComputeEngine") is None


def test_wrappers_are_all_accepted():
    from_list = parse_gcp_catalog({"skus": [_CPU_SKU]}, service_code="ComputeEngine")
    from_single = parse_gcp_catalog(_CPU_SKU, service_code="ComputeEngine")
    from_flat_list = parse_gcp_catalog([_CPU_SKU], service_code="ComputeEngine")

    assert len(from_list) == len(from_single) == len(from_flat_list) == 1


def test_resource_wrapper_reads_every_nested_sku_list():
    terms = parse_gcp_catalog(CATALOG_PAGE, service_code="ComputeEngine", region="us-central1")

    assert len(terms) == 3  # CPU + disk + egress; BigQuery is another service


@pytest.mark.parametrize(
    "payload",
    ["not json at all", {"unexpected": True}, [1, 2, 3], None, b"\x00\x01"],
)
def test_junk_payloads_yield_no_terms_and_never_raise(payload):
    assert parse_gcp_catalog(payload, service_code="ComputeEngine") == []


# ---------------------------------------------------------------------------
# Resolver interoperability (the whole point of the normalised shape)
# ---------------------------------------------------------------------------


def test_shared_resolver_prices_a_gcp_machine_type_exactly():
    terms = parse_gcp_catalog(CATALOG_PAGE, service_code="ComputeEngine", region="us-central1")

    quote = PriceResolver(terms, prices_as_of="2026-12-01").lookup(
        {
            "service": "ComputeEngine",
            "region": "us-central1",
            "instance_type": "n2-standard-4",
        }
    )

    assert quote.price_status is PriceStatus.KNOWN
    assert quote.monthly_usd == Decimal("24.4550")  # 0.0335 * 730
    assert quote.prices_as_of == "2026-12-01"
    assert quote.service_code == "ComputeEngine"


def test_unscalable_meter_fails_closed_through_the_resolver():
    terms = parse_gcp_catalog([_EGRESS_SKU], service_code="ComputeEngine", region="global")

    quote = PriceResolver(terms).lookup({"service": "ComputeEngine", "region": "global"})

    assert quote.price_status is PriceStatus.UNKNOWN_PRICE
    assert quote.monthly_usd is None
    assert quote.monthly_usd != 0


# ---------------------------------------------------------------------------
# Write path into price_snapshots
# ---------------------------------------------------------------------------


def test_ingest_records_a_gcp_catalog_snapshot_via_the_package_writer():
    adapter = RecordingAdapter()

    summary = ingest_gcp_skus(
        adapter,
        CATALOG_PAGE,
        "ComputeEngine",
        "us-central1",
        effective_date="2026-12-01",
    )

    assert summary["source"] == GCP_PRICE_SOURCE
    assert summary["service_code"] == "ComputeEngine"
    assert summary["region"] == "us-central1"
    assert summary["items"] == 3
    assert summary["effective_date"] == "2026-12-01"
    assert summary["persisted"] is True
    # The shared writer is the ONLY writer: snapshot header + terms INSERT.
    assert "INSERT INTO price_snapshots" in adapter.statements
    assert "INSERT INTO price_terms" in adapter.statements


def test_ingest_passes_the_gcp_source_label_into_the_snapshot_row():
    adapter = RecordingAdapter()

    ingest_gcp_skus(adapter, [_CPU_SKU], "ComputeEngine", "us-central1")

    header_call = next(
        (params for sql, params in adapter.calls if "INSERT INTO price_snapshots" in sql),
        None,
    )
    assert header_call is not None
    assert header_call["source"] == GCP_PRICE_SOURCE


def test_dry_run_with_no_adapter_still_normalises_and_remembers():
    summary = ingest_gcp_skus(None, [_CPU_SKU], "ComputeEngine", "us-central1")

    assert summary["persisted"] is False
    assert summary["items"] == 1
    assert sync._IN_MEMORY_SNAPSHOTS[-1]["source"] == GCP_PRICE_SOURCE


async def test_ingest_is_awaitable_from_async_callers():
    """Inside a running loop the package hands back a coroutine, not a value."""
    summary = await ingest_gcp_skus(None, [_CPU_SKU], "ComputeEngine", "us-central1")

    assert summary["items"] == 1
    assert summary["source"] == GCP_PRICE_SOURCE


def test_ingest_accepts_sync_callers_through_allow_sync_or_async():
    summary = ingest_gcp_skus(None, [_CPU_SKU], "ComputeEngine", "us-central1")

    assert summary["items"] == 1
    assert summary["source"] == GCP_PRICE_SOURCE
