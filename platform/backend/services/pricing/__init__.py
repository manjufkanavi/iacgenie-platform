"""Offline-first AWS pricing (EVOLUTION-PLAN F3.1a).

Package layout, and why each piece exists:

===============  =================================================================
:mod:`bulk_urls`  Pure URL builders for the AWS Price List Bulk API.
:mod:`levers`     Saving levers + the rate table they argue from (F3.4).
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
  the public internet.
* EVERY NUMBER CARRIES PROVENANCE (``prices_as_of`` + ``source``), because seed
  figures must never masquerade as live list prices.
"""

from services.pricing.bulk_urls import (
    INDEX_URL,
    region_file_url,
    service_offers_url,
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
    PricingSyncError,
    ensure_seed_if_empty,
    fetch_and_ingest,
    ingest_payload,
    ingest_terms,
    load_terms,
)

__all__ = [
    "HOURS_PER_MONTH",
    "INDEX_URL",
    "PricingSyncError",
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
    "estimate_from_specs",
    "fetch_and_ingest",
    "ingest_payload",
    "ingest_terms",
    "load_terms",
    "parse_bulk_csv",
    "parse_bulk_json",
    "plan_json_estimate",
    "rate_table_report",
    "region_file_url",
    "seed_terms",
    "service_offers_url",
]
