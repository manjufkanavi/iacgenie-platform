# SPDX-License-Identifier: MPL-2.0
"""F5.1 cloud seams — pure-unit guard rails (no DB, no network, no boto3).

Three contracts are pinned here because each one has a nasty failure mode that
only shows up in production:

1. REGISTRY — an unknown cloud must be a loud, self-describing error, and a
   known-but-unbuilt cloud (Azure since GCP went GA in P5.1) must say WHICH wave
   owns it instead of returning a half-working adapter.
2. PRICING — must FAIL CLOSED. A fabricated ``0.0`` is indistinguishable from
   "free" and silently defeats budget gates (EVOLUTION-PLAN F3.2), so the test
   asserts ``monthly_usd is None`` explicitly, not merely "< some threshold".
3. MIGRATION 013 — the Postgres CHECK constraints and the Python registry are
   two copies of the same enumeration; this asserts they cannot drift.

Everything runs in milliseconds: the cloud_adapters package is dependency-free
by design, which is exactly why these tests can live beside the LLM unit tests.
"""

from pathlib import Path

import pytest

from services.cloud_adapters.aws import AwsCloudAdapter
from services.cloud_adapters.gcp import GcpCloudAdapter
from services.cloud_adapters.protocol import CloudAdapter
from services.cloud_adapters.registry import (
    DEFAULT_CLOUD,
    DEFAULT_CREDENTIAL_KIND,
    SUPPORTED_CLOUDS,
    SUPPORTED_CREDENTIAL_KINDS,
    adapter_capabilities,
    get_cloud_adapter,
)
from services.cloud_adapters.types import (
    CloudFeatureNotImplemented,
    CloudName,
    CredentialsResult,
    DriftDelta,
    PriceQuote,
    PriceStatus,
    ResourceRef,
)


MIGRATION_FILE = (
    Path(__file__).resolve().parents[2]
    / "migrations"
    / "versions"
    / "013_cloud_seams.py"
)


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


def test_get_cloud_adapter_returns_aws_adapter_for_lowercase_slug():
    adapter = get_cloud_adapter("aws")

    assert isinstance(adapter, AwsCloudAdapter)
    assert adapter.cloud_name() is CloudName.AWS


def test_get_cloud_adapter_is_case_insensitive():
    assert isinstance(get_cloud_adapter("AWS"), AwsCloudAdapter)
    assert isinstance(get_cloud_adapter("  AWs  "), AwsCloudAdapter)


def test_unknown_cloud_raises_value_error_listing_supported_clouds():
    supported = [cloud.value for cloud in SUPPORTED_CLOUDS]

    with pytest.raises(ValueError) as excinfo:
        get_cloud_adapter("oracle")

    message = str(excinfo.value)
    assert "oracle" in message
    for slug in supported:
        assert slug in message


@pytest.mark.parametrize("slug", ["azure"])
def test_unbuilt_clouds_raise_feature_not_implemented(slug):
    with pytest.raises(CloudFeatureNotImplemented) as excinfo:
        get_cloud_adapter(slug)

    assert excinfo.value.feature_ref == "F5.6"
    assert excinfo.value.message


def test_gcp_adapter_is_registered_and_conforms_to_the_protocol():
    """P5.1: GCP slots in behind the seam — a new CLASS, never a router edit."""
    adapter = get_cloud_adapter("gcp")

    assert isinstance(adapter, GcpCloudAdapter)
    assert isinstance(adapter, CloudAdapter)
    assert adapter.cloud_name() is CloudName.GCP


# ---------------------------------------------------------------------------
# Fail-closed pricing
# ---------------------------------------------------------------------------


def test_pricing_lookup_fails_closed_never_zero():
    quote = AwsCloudAdapter().pricing_lookup({"service": "ec2"})

    assert quote.price_status is PriceStatus.UNKNOWN_PRICE
    assert quote.monthly_usd is None
    # Explicitly NOT a fabricated zero: 0.0 would read as "free" downstream.
    assert quote.monthly_usd != 0
    assert quote.service_code == "ec2"
    assert quote.note


def test_price_quote_unknown_classmethod_contract():
    quote = PriceQuote.unknown(service_code="s3", note="resolver pending")

    assert quote.monthly_usd is None
    assert quote.price_status is PriceStatus.UNKNOWN_PRICE
    assert quote.prices_as_of is None
    assert (quote.service_code, quote.note) == ("s3", "resolver pending")


# ---------------------------------------------------------------------------
# Regions + protocol conformance + capabilities
# ---------------------------------------------------------------------------


def test_regions_list_has_twelve_unique_major_regions():
    regions = AwsCloudAdapter().regions_list()

    assert len(regions) == 12
    assert len(set(regions)) == 12
    assert all(isinstance(region, str) and region for region in regions)
    assert "us-east-1" in regions


def test_aws_adapter_satisfies_the_protocol_at_runtime():
    assert isinstance(AwsCloudAdapter(), CloudAdapter)


def test_capabilities_advertise_truth_about_each_verb():
    capabilities = AwsCloudAdapter().capabilities()

    assert capabilities["credentials"] is True
    assert capabilities["pricing"] is True
    assert capabilities["regions"] is True
    assert capabilities["inventory"] is False
    assert capabilities["drift"] is False


def test_capability_advertisement_marks_built_clouds_available():
    advertisements = adapter_capabilities()

    assert set(advertisements) == {cloud.value for cloud in SUPPORTED_CLOUDS}
    assert advertisements["aws"]["available"] is True
    assert advertisements["aws"]["capabilities"]["regions"] is True
    assert advertisements["gcp"]["available"] is True
    assert advertisements["gcp"]["feature_ref"] is None
    assert all(advertisements["gcp"]["capabilities"].values())


def test_capability_advertisement_marks_unbuilt_clouds_unavailable():
    advertisements = adapter_capabilities()

    assert advertisements["azure"]["available"] is False
    assert advertisements["azure"]["feature_ref"] == "F5.6"


# ---------------------------------------------------------------------------
# Roadmap gaps stay loud
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "call,expected_ref",
    [
        (lambda a: a.credentials_resolve("proj-1"), "F5.4"),
        (lambda a: a.inventory_list("us-east-1"), "F6.1"),
        (lambda a: a.drift_query([]), "F2.4"),
    ],
)
def test_unimplemented_verbs_raise_with_owning_feature_ref(call, expected_ref):
    with pytest.raises(CloudFeatureNotImplemented) as excinfo:
        call(AwsCloudAdapter())

    assert excinfo.value.feature_ref == expected_ref
    assert excinfo.value.message


def test_aws_sdk_stays_lazy_behind_the_private_accessor():
    """The AWS SDK must stay lazy: the seam module binds no boto3 at import."""
    import services.cloud_adapters.aws as aws_module

    assert not hasattr(aws_module, "boto3")
    assert callable(aws_module._boto3)


# ---------------------------------------------------------------------------
# Migration 013 <-> registry parity
# ---------------------------------------------------------------------------


def test_migration_013_declares_both_columns_and_constraints():
    sql = MIGRATION_FILE.read_text(encoding="utf-8")

    assert "ADD COLUMN IF NOT EXISTS cloud" in sql
    assert "ADD COLUMN IF NOT EXISTS kind" in sql
    assert "projects_cloudSupported" in sql
    assert "cloud_credentials_kindAllowed" in sql


def test_every_supported_credential_kind_appears_in_the_migration():
    sql = MIGRATION_FILE.read_text(encoding="utf-8")

    assert SUPPORTED_CREDENTIAL_KINDS, "registry lost its credential kinds"
    for kind in SUPPORTED_CREDENTIAL_KINDS:
        assert f"'{kind}'" in sql, f"migration 013 is missing kind {kind}"


def test_migration_chains_off_revision_012():
    sql = MIGRATION_FILE.read_text(encoding="utf-8")

    assert 'revision = "013"' in sql
    assert 'down_revision = "012"' in sql


def test_enum_values_match_registry_slugs():
    assert [cloud.value for cloud in CloudName] == [
        cloud.value for cloud in SUPPORTED_CLOUDS
    ]
    assert DEFAULT_CLOUD is CloudName.AWS
    assert DEFAULT_CREDENTIAL_KIND in SUPPORTED_CREDENTIAL_KINDS


def test_value_objects_are_plain_dependency_free_dataclasses():
    resource = ResourceRef(
        cloud_id="arn:aws:s3:::demo", resource_type="s3_bucket", region="us-east-1"
    )
    delta = DriftDelta(
        resource=resource, attribute="tags", declared={"a": 1}, recorded={}
    )
    result = CredentialsResult(ok=False, error="not wired")

    assert resource.tags == {}
    assert (delta.attribute, delta.declared, delta.recorded) == ("tags", {"a": 1}, {})
    assert result.ok is False and result.kind is None
