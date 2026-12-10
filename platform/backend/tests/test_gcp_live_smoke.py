# SPDX-License-Identifier: MPL-2.0
"""LiveSmoke integration test for the GCP adapter (P5.1) — SKIPS BY DEFAULT.

This is the only test in the tree that talks to real ``googleapis.com`` with real
credentials, so it is gated HARD:

    GOOGLE_CLOUD_PROJECT=my-sandbox-project \
    GOOGLE_APPLICATION_CREDENTIALS=/secure/path/sa-key.json \
        python -m pytest tests/test_gcp_live_smoke.py -m integration -v

Without BOTH variables every test here SKIPS (the default unit run never dials
out, and an air-gapped install never even tries). Point it at a throwaway
sandbox project with the Cloud Asset Inventory + Cloud Billing APIs enabled:
read-only verbs only, nothing in this file creates or mutates cloud state.

WHAT IS ASSERTED (and what is not)
----------------------------------
Deliberately WEAK on volumes and prices — a sandbox may legitimately hold zero
buckets and no ingested catalogue — and STRONG on the properties that must hold
against the real API:

* the adapter authenticates and the CAI/Compute/Billing endpoints ANSWER;
* every inventory entry is a well-formed :class:`ResourceRef` inside the
  requested region;
* pricing is either a real quote or an explicit UNKNOWN — never a fabricated
  number;
* credential resolution reports an outcome and never leaks secret material.
"""

from __future__ import annotations

import os
from decimal import Decimal

import pytest

from services.cloud_adapters.gcp import (
    DEFAULT_REGION,
    GcpCloudAdapter,
    default_token_supplier,
)
from services.cloud_adapters.types import PriceStatus, ResourceRef

GCP_PROJECT = os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GCP_PROJECT_ID")
GCP_CREDENTIALS = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not (GCP_PROJECT and GCP_CREDENTIALS),
        reason=(
            "GCP LiveSmoke needs GOOGLE_CLOUD_PROJECT and "
            "GOOGLE_APPLICATION_CREDENTIALS"
        ),
    ),
]


REGION = os.environ.get("IACGENIE_GCP_SMOKE_REGION", DEFAULT_REGION)


@pytest.fixture(scope="module")
def adapter() -> GcpCloudAdapter:
    """Adapter bound to the sandbox project, talking to the real APIs."""
    return GcpCloudAdapter(project_id=GCP_PROJECT, region=REGION)


def test_authentication_mints_a_real_token():
    token = default_token_supplier()()

    assert token
    # A bearer token, never the service-account key material it was minted from.
    assert "PRIVATE KEY" not in token


def test_cloud_asset_inventory_answers(adapter):
    refs = adapter.inventory_list(REGION)

    assert isinstance(refs, list)
    for ref in refs:
        assert isinstance(ref, ResourceRef)
        assert ref.cloud_id
        assert ref.resource_type.startswith("gcp_")
        assert REGION.lower() in ref.region.lower() or ref.region.lower().startswith(
            REGION.lower()
        )


def test_compute_zone_discovery_answers(adapter):
    zones = adapter.zones_list(REGION)

    assert isinstance(zones, list)
    for zone in zones:
        assert zone.startswith(REGION)


def test_pricing_is_known_or_explicitly_unknown_never_fabricated(adapter):
    quote = adapter.pricing_lookup({"service": "ComputeEngine", "region": REGION})

    if quote.price_status is PriceStatus.KNOWN:
        assert isinstance(quote.monthly_usd, Decimal)
        assert quote.monthly_usd > 0
    else:
        assert quote.price_status is PriceStatus.UNKNOWN_PRICE
        assert quote.monthly_usd is None


def test_catalogue_fetch_normalises_without_writing(adapter):
    """Dry run (``adapter=None``): proves the Billing endpoint answers."""
    summary = adapter.sync_pricing("ComputeEngine", REGION, adapter=None)

    assert summary["source"] == "gcp_catalog"
    assert summary["service_code"] == "ComputeEngine"
    assert summary["items"] >= 0


def test_credential_resolution_reports_an_outcome_for_an_unknown_project(adapter):
    result = adapter.credentials_resolve("no-such-iacgenie-project")

    assert result.ok is False
    assert result.error
    # Whatever the reason, no secret material may ride along in the outcome.
    assert "PRIVATE KEY" not in (result.error or "")
