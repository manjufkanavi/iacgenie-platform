# SPDX-License-Identifier: MPL-2.0
"""Offline-first cloud pricing (EVOLUTION-PLAN F3.1a; GCP joins in P5.1).

Package layout, and why each piece exists:

===============  =================================================================
:mod:`bulk_urls`  Pure URL builders for the AWS Price List Bulk API.
:mod:`levers`     Saving levers + the rate table they argue from (F3.4).
:mod:`gcp`        GCP Cloud Billing catalogue -> the same normalised term shape.
:mod:`parser`     Bulk JSON/CSV -> one normalised term shape. Pure, never raises.
:mod:`resolver`   Deterministic, fail-closed matching + Decimal money maths.
:mod:`seed`       Clearly-labelled bundled catalogue for air-gapped/demo installs.
:mod:`sync`       Fetch (injectable transport) -> fingerprint -> immutable snapshot.
:mod:`service`    Estimation façade used by the router/beat in F3.1b.
===============  =================================================================

Doctrine baked into the package:

* PRICES ARE IMMUTABLE SNAPSHOTS. Re-syncing writes a new versioned snapshot;
  historical estimates stay reproducible.
* PRICING FAILS CLOSED. Unknown means ``None`` + ``unknown_price``, never ``0.0``.
* TRANSPORT IS INJECTABLE. No test - and no air-gapped install - is forced onto
  the public internet. ``AIRGAP_MODE=1`` turns that preference into a hard rule:
  :func:`fetch_and_ingest` refuses to dial out, and prices arrive as versioned
  snapshot documents (``read_snapshot_dataset`` -> ``build_snapshot_document`` ->
  ``import_snapshot_document``) shipped inside the release bundle.
* EVERY NUMBER CARRIES PROVENANCE (``prices_as_of`` + ``source``), because seed
  figures must never masquerade as live list prices.
"""

from services.pricing.bulk_urls import (
    INDEX_URL,
    region_file_url,
    service_offers_url,
)
from services.pricing.gcp import (
    GCP_PRICE_SOURCE,
    ingest_gcp_skus,
    normalise_gcp_sku,
    parse_gcp_catalog,
)
from services.pricing.parser import (
    compute_attribute_hash,
    parse_bulk_csv,
    parse_bulk_json,
)
from services.pricing.resolver import (
    HOURS_PER_MONTH,
    PriceResolver,
    ResolvedQuote,
    canonical_service_code,
)
from services.pricing.seed import (
    SEED_CHECKSUM,
    SEED_PRICES_AS_OF,
    SEED_SOURCE,
    seed_terms,
)
from services.pricing.levers import (
    MAX_LEVERS,
    aggregate_levers,
    build_rate_table,
    rate_table_report,
)
from services.pricing.service import estimate_from_specs, plan_json_estimate
from services.pricing.sync import (
    AIRGAP_ENV_VAR,
    PRICE_SNAPSHOT_DOCUMENT_KIND,
    PRICE_SNAPSHOT_SCHEMA_VERSION,
    AirGapModeEnabled,
    PriceSnapshotDocumentError,
    PricingSyncError,
    airgap_enabled,
    airgap_notice,
    build_snapshot_document,
    ensure_seed_if_empty,
    fetch_and_ingest,
    import_snapshot_document,
    ingest_payload,
    ingest_terms,
    load_terms,
    read_snapshot_dataset,
)

__all__ = [
    "AIRGAP_ENV_VAR",
    "HOURS_PER_MONTH",
    "INDEX_URL",
    "PRICE_SNAPSHOT_DOCUMENT_KIND",
    "PRICE_SNAPSHOT_SCHEMA_VERSION",
    "AirGapModeEnabled",
    "GCP_PRICE_SOURCE",
    "PricingSyncError",
    "PriceSnapshotDocumentError",
    "airgap_enabled",
    "airgap_notice",
    "build_snapshot_document",
    "PriceResolver",
    "ResolvedQuote",
    "SEED_CHECKSUM",
    "SEED_PRICES_AS_OF",
    "SEED_SOURCE",
    "MAX_LEVERS",
    "aggregate_levers",
    "build_rate_table",
    "canonical_service_code",
    "compute_attribute_hash",
    "ensure_seed_if_empty",
    "ingest_gcp_skus",
    "estimate_from_specs",
    "fetch_and_ingest",
    "import_snapshot_document",
    "ingest_payload",
    "ingest_terms",
    "load_terms",
    "read_snapshot_dataset",
    "normalise_gcp_sku",
    "parse_bulk_csv",
    "parse_bulk_json",
    "parse_gcp_catalog",
    "plan_json_estimate",
    "rate_table_report",
    "region_file_url",
    "seed_terms",
    "service_offers_url",
]
