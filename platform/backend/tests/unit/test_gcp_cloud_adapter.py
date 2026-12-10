# SPDX-License-Identifier: MPL-2.0
"""P5.1 GCP adapter - mock-backed unit tests (no network, no google libs, no vault).

Everything here drives :mod:`services.cloud_adapters.gcp` through INJECTED
collaborators, which is the whole reason the adapter takes them:

* a fake HTTP requester stands in for googleapis.com, so paging, URL building
  and payload shaping are exercised without a socket;
* a throwaway SQLite engine stands in for Postgres, so the F8.2 ORG-SCOPED
  credential lookup runs its REAL SQL (including the org predicate) instead of a
  mocked assertion about it;
* a fake secret reader stands in for OpenBao, proving secrets are read but never
  leaked into results or logs.

The contracts pinned: protocol conformance, truthful capabilities, fail-closed
pricing, org-scoped credentials (cross-tenant reads impossible), and the lazy
third-party imports that keep this package import-cheap.
"""

from __future__ import annotations

import sys
import types
import uuid
from typing import Any

import pytest

from services.cloud_adapters import gcp as gcp_module
from services.cloud_adapters.gcp import (
    GCP_REGIONS,
    GcpAdapterError,
    GcpCloudAdapter,
    GcpRestClient,
    asset_labels,
    asset_resource_slug,
    in_region,
)
from services.cloud_adapters.protocol import CloudAdapter
from services.cloud_adapters.registry import adapter_capabilities, get_cloud_adapter
from services.cloud_adapters.types import (
    CloudName,
    PriceStatus,
    ResourceRef,
)

ORG_A = str(uuid.uuid4())
ORG_B = str(uuid.uuid4())
SA_INFO = {
    "client_email": "runner@example.iam.gserviceaccount.com",
    "private_key": "-----BEGIN PRIVATE KEY-----\nnot-a-real-key\n",
}


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeRequester:
    """Queued-response HTTP double recording every request it received."""

    def __init__(self, *pages: dict[str, Any]) -> None:
        self.pages = list(pages) or [{}]
        self.urls: list[str] = []
        self.headers: list[dict[str, str]] = []

    def __call__(self, url: str, headers: dict[str, str]) -> dict[str, Any]:
        self.urls.append(url)
        self.headers.append(headers)
        return self.pages[min(len(self.urls) - 1, len(self.pages) - 1)]


def client_returning(*pages: dict[str, Any]) -> tuple[GcpRestClient, FakeRequester]:
    requester = FakeRequester(*pages)
    return (
        GcpRestClient(
            token_supplier=lambda: "token-abc", requester=requester
        ),
        requester,
    )


def ca_page(names_and_types: list[tuple[str, str]], **extra: Any) -> dict[str, Any]:
    assets = [
        {
            "name": name,
            "assetType": asset_type,
            "resourceLocation": {"currentLocations": [location]},
            "resourceData": {"labels": {"env": "prod"}},
        }
        for name, asset_type, location in names_and_types
    ]
    return {"assets": assets, **extra}


INSTANCE = (
    "//compute.googleapis.com/projects/p/zones/us-central1-a/instances/web-1",
    "compute.googleapis.com/Instance",
    "us-central1-a",
)
BUCKET = (
    "//storage.googleapis.com/my-bucket",
    "storage.googleapis.com/Bucket",
    "us-central1",
)


@pytest.fixture()
def engine():
    """Throwaway SQLite standing in for the org-scoped Postgres table."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.pool import StaticPool

    test_engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with test_engine.begin() as connection:
        connection.execute(
            text(
                """
                CREATE TABLE cloud_credentials (
                    id VARCHAR PRIMARY KEY,
                    name VARCHAR,
                    provider VARCHAR,
                    kind VARCHAR,
                    user_id VARCHAR,
                    project_id VARCHAR,
                    is_active BOOLEAN,
                    org_id VARCHAR,
                    updated_at TIMESTAMP
                )
                """
            )
        )
    yield test_engine
    test_engine.dispose()


def seed_credential(
    engine: Any,
    *,
    credential_id: str = "cred-1",
    project_id: str = "proj-1",
    org_id: str | None = ORG_A,
    provider: str = "gcp",
    kind: str = "gcp_sa_key",
    is_active: bool = True,
) -> None:
    from sqlalchemy import text

    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO cloud_credentials (id, name, provider, kind, user_id, "
                "project_id, is_active, org_id, updated_at) VALUES "
                "(:id, :name, :provider, :kind, :user_id, :project_id, :is_active, "
                ":org_id, '2026-12-01 00:00:00')"
            ),
            {
                "id": credential_id,
                "name": f"secret-{credential_id}",
                "provider": provider,
                "kind": kind,
                "user_id": "user-1",
                "project_id": project_id,
                "is_active": is_active,
                "org_id": org_id,
            },
        )


def secret_reader_returning(payload: dict[str, Any]):
    calls: list[tuple[str, str, str]] = []

    def _read(tenant_id: str, secret_name: str, provider: str = "gcp") -> dict[str, Any]:
        calls.append((tenant_id, secret_name, provider))
        return dict(payload)

    return _read, calls


# ---------------------------------------------------------------------------
# Registration + protocol conformance
# ---------------------------------------------------------------------------


def test_registry_hands_out_the_gcp_adapter_without_touching_routers():
    adapter = get_cloud_adapter("gcp")

    assert isinstance(adapter, GcpCloudAdapter)
    assert isinstance(adapter, CloudAdapter)
    assert adapter.cloud_name() is CloudName.GCP


def test_capability_advertisement_reports_gcp_available():
    advertisement = adapter_capabilities()["gcp"]

    assert advertisement["available"] is True
    assert advertisement["feature_ref"] is None
    assert advertisement["capabilities"] == {
        "credentials": True,
        "pricing": True,
        "inventory": True,
        "drift": True,
        "regions": True,
    }


def test_third_party_clients_stay_lazy_behind_their_functions():
    """Importing the seam must not drag httpx/SQLAlchemy/google-auth in."""
    assert not hasattr(gcp_module, "httpx")
    assert not hasattr(gcp_module, "sqlalchemy")
    assert not hasattr(gcp_module, "SecretManager")
    assert callable(gcp_module._httpx_requester)
    assert callable(gcp_module.default_secret_reader)


def _install_fake_google_auth(
    monkeypatch,
    *,
    sa_credentials: Any,
    adc_result: tuple[Any, str],
) -> None:
    """Swap inert ``google.*`` modules into ``sys.modules`` for one test.

    Lets the auth branch of :func:`default_token_supplier` run for real (import
    sites, argument plumbing, refresh-then-read-token) with no google-auth
    installed and no credentials anywhere near the machine.
    """
    requests_stub = types.ModuleType("google.auth.transport.requests")
    requests_stub.Request = type("Request", (), {})
    transport_stub = types.ModuleType("google.auth.transport")
    transport_stub.requests = requests_stub
    auth_stub = types.ModuleType("google.auth")
    auth_stub.transport = transport_stub
    auth_stub.default = lambda scopes=None: adc_result
    service_account_stub = types.ModuleType("google.oauth2.service_account")
    service_account_stub.Credentials = sa_credentials
    oauth2_stub = types.ModuleType("google.oauth2")
    oauth2_stub.service_account = service_account_stub
    root_stub = types.ModuleType("google")
    root_stub.auth = auth_stub
    root_stub.oauth2 = oauth2_stub

    for name, module in (
        ("google", root_stub),
        ("google.auth", auth_stub),
        ("google.auth.transport", transport_stub),
        ("google.auth.transport.requests", requests_stub),
        ("google.oauth2", oauth2_stub),
        ("google.oauth2.service_account", service_account_stub),
    ):
        monkeypatch.setitem(sys.modules, name, module)


class _UnexpiredStubCredentials:
    """Credential double that already holds a token (no refresh needed)."""

    valid = True
    token = "stub-token"


def test_token_supplier_mints_a_bearer_from_service_account_info(monkeypatch):
    """Explicit SA key path: payload in, token out, scopes forwarded."""
    seen: dict[str, Any] = {}

    class _StubCredentials:
        """Records how the factory was called, then hands back a token."""

        valid = False
        token = "sa-token"

        def refresh(self, request: Any) -> None:
            """Mark the credential fresh, as the real class does."""
            del request
            self.valid = True

    class _StubServiceAccountCredentials:
        """Stand-in for ``google.oauth2.service_account.Credentials``."""

        @staticmethod
        def from_service_account_info(info: dict, scopes: list | None = None) -> Any:
            """Capture the kwargs the adapter passes, return the double."""
            seen["info"] = info
            seen["scopes"] = scopes
            return _StubCredentials()

    _install_fake_google_auth(
        monkeypatch,
        sa_credentials=_StubServiceAccountCredentials,
        adc_result=(_UnexpiredStubCredentials(), ""),
    )

    supply = gcp_module.default_token_supplier(
        service_account_info=dict(SA_INFO), scopes=("scope-a",)
    )

    assert supply() == "sa-token"
    assert seen["info"]["client_email"] == SA_INFO["client_email"]
    assert seen["scopes"] == ["scope-a"]


def test_token_supplier_refreshes_expired_credentials_before_reading(monkeypatch):
    """An expired credential is refreshed rather than shipped tokenless."""
    refreshed: list[Any] = []

    class _ExpiredStubCredentials:
        """Credential double that starts expired and records the refresh."""

        valid = False
        token = None

        def refresh(self, request: Any) -> None:
            """Flip to valid and record that a refresh happened."""
            refreshed.append(request)
            self.token = "refreshed-token"
            self.valid = True

    _install_fake_google_auth(
        monkeypatch,
        sa_credentials=None,
        adc_result=(_ExpiredStubCredentials(), "adc-project"),
    )

    supply = gcp_module.default_token_supplier()

    assert supply() == "refreshed-token"
    assert len(refreshed) == 1


def test_token_supplier_refuses_to_invent_a_missing_token(monkeypatch):
    """No token from the credential => loud failure, never an empty bearer."""

    class _TokenlessStubCredentials:
        """Credential double that yields no access token at all."""

        valid = True
        token = ""

    _install_fake_google_auth(
        monkeypatch,
        sa_credentials=None,
        adc_result=(_TokenlessStubCredentials(), "adc-project"),
    )

    supply = gcp_module.default_token_supplier()

    with pytest.raises(GcpAdapterError):
        supply()


def test_regions_list_is_curated_unique_and_contains_the_default():
    regions = GcpCloudAdapter().regions_list()

    assert regions == list(GCP_REGIONS)
    assert len(set(regions)) == len(regions)
    assert gcp_module.DEFAULT_REGION in regions


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "asset_type,expected",
    [
        ("compute.googleapis.com/Instance", "gcp_compute_instance"),
        ("storage.googleapis.com/Bucket", "gcp_storage_bucket"),
        ("container.googleapis.com/Cluster", "gcp_container_cluster"),
        ("chronicle.googleapis.com/Ruleset", "gcp_ruleset"),  # unmapped -> slugified
        (None, "gcp_asset"),
    ],
)
def test_asset_types_map_to_normalised_slugs(asset_type, expected):
    assert asset_resource_slug(asset_type) == expected


@pytest.mark.parametrize(
    "location,region,expected",
    [
        ("us-central1-a", "us-central1", True),
        ("us-central1", "us-central1", True),
        ("europe-west4-b", "us-central1", False),
        (None, "us-central1", False),
        ("us-central1-a", "", True),
    ],
)
def test_region_matching_accepts_zones_inside_their_region(location, region, expected):
    assert in_region(location, region) is expected


def test_labels_flatten_from_both_cai_shapes():
    cai = {"resourceData": {"labels": {"env": "prod"}}}
    compute_tags = {
        "resourceData": {
            "tags": {"items": [{"keys": ["web"], "values": ["true"]}]}
        }
    }
    legacy_tags = {"resourceData": {"tags": {"env": ["dev"]}}}

    assert asset_labels(cai) == {"env": "prod"}
    assert asset_labels(compute_tags) == {"web": "true"}
    assert asset_labels(legacy_tags) == {"env": "dev"}
    assert asset_labels({}) == {}


# ---------------------------------------------------------------------------
# Inventory (Cloud Asset Inventory)
# ---------------------------------------------------------------------------


def test_inventory_lists_assets_across_pages_and_filters_by_region():
    client, requester = client_returning(
        ca_page([INSTANCE], nextPageToken="tok"),
        ca_page([BUCKET, ("//x", "compute.googleapis.com/Disk", "europe-west1-a")]),
    )
    adapter = GcpCloudAdapter(project_id="demo-proj", client=client)

    refs = adapter.inventory_list("us-central1")

    assert [ref.cloud_id for ref in refs] == sorted(
        [INSTANCE[0], BUCKET[0]]
    )
    assert {ref.resource_type for ref in refs} == {
        "gcp_compute_instance",
        "gcp_storage_bucket",
    }
    # Paging stopped when the token ran out; both pages were requested.
    assert len(requester.urls) == 2
    assert requester.urls[0].startswith(
        "https://cloudasset.googleapis.com/v1/projects/demo-proj/assets?"
    )
    assert "assetTypes=" in requester.urls[0]
    assert "pageToken=tok" in requester.urls[1]
    assert requester.headers[0]["Authorization"] == "Bearer token-abc"


def test_inventory_sorts_so_a_repeat_scan_is_byte_identical():
    shuffled = [BUCKET, INSTANCE]
    client, _ = client_returning(ca_page(shuffled))
    adapter = GcpCloudAdapter(project_id="demo-proj", client=client)

    refs = adapter.inventory_list("us-central1")

    assert [ref.resource_type for ref in refs] == ["gcp_compute_instance", "gcp_storage_bucket"]
    assert refs[0].tags == {"env": "prod"}


def test_inventory_requires_a_bound_project(monkeypatch):
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("GCP_PROJECT_ID", raising=False)
    adapter = GcpCloudAdapter(client=client_returning({})[0])

    with pytest.raises(GcpAdapterError) as excinfo:
        adapter.inventory_list("us-central1")

    assert "GOOGLE_CLOUD_PROJECT" in str(excinfo.value)


def test_inventory_falls_back_to_the_standard_google_project_env_var(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "env-project")
    client, requester = client_returning(ca_page([INSTANCE]))
    adapter = GcpCloudAdapter(client=client)

    adapter.inventory_list("us-central1")

    assert "projects/env-project/assets" in requester.urls[0]


def test_inventory_without_a_region_is_refused():
    adapter = GcpCloudAdapter(project_id="demo-proj", client=client_returning({})[0])

    with pytest.raises(GcpAdapterError):
        adapter.inventory_list("")


# ---------------------------------------------------------------------------
# Drift
# ---------------------------------------------------------------------------


def test_drift_reports_removed_resources_instead_of_staying_silent():
    gone = ResourceRef(
        cloud_id="//compute.googleapis.com/projects/p/zones/us-central1-a/instances/gone",
        resource_type="gcp_compute_instance",
        region="us-central1",
    )
    client, _ = client_returning(ca_page([INSTANCE]))
    adapter = GcpCloudAdapter(project_id="demo-proj", client=client)

    deltas = adapter.drift_query([gone])

    assert len(deltas) == 1
    assert (deltas[0].attribute, deltas[0].declared, deltas[0].recorded) == (
        "exists",
        True,
        False,
    )


def test_drift_compares_declared_labels_against_observed_labels():
    observed = ca_page([(INSTANCE[0], INSTANCE[1], INSTANCE[2])])
    client, _ = client_returning(observed)
    adapter = GcpCloudAdapter(project_id="demo-proj", client=client)
    declared = ResourceRef(
        cloud_id=INSTANCE[0],
        resource_type="gcp_compute_instance",
        region="us-central1",
        tags={"env": "staging"},
    )

    deltas = adapter.drift_query([declared])

    assert len(deltas) == 1
    assert deltas[0].attribute == "labels"
    assert deltas[0].declared == {"env": "staging"}
    assert deltas[0].recorded == {"env": "prod"}


def test_drift_is_quiet_when_declaration_and_reality_agree():
    client, _ = client_returning(ca_page([INSTANCE]))
    adapter = GcpCloudAdapter(project_id="demo-proj", client=client)
    agreed = ResourceRef(
        cloud_id=INSTANCE[0],
        resource_type="gcp_compute_instance",
        region="us-central1",
        tags={"env": "prod"},
    )

    assert adapter.drift_query([agreed]) == []


def test_drift_only_asks_about_the_types_it_was_handed():
    client, requester = client_returning(ca_page([BUCKET]))
    adapter = GcpCloudAdapter(project_id="demo-proj", client=client)
    bucket_ref = ResourceRef(
        cloud_id=BUCKET[0], resource_type="gcp_storage_bucket", region="us-central1"
    )

    adapter.drift_query([bucket_ref])

    assert "storage.googleapis.com%2FBucket" in requester.urls[0]


def test_drift_widens_the_query_when_a_slug_is_not_mapped_yet():
    """False "removed" drift is worse than a wider CAI request."""
    client, requester = client_returning(ca_page([INSTANCE]))
    adapter = GcpCloudAdapter(project_id="demo-proj", client=client)
    exotic = ResourceRef(
        cloud_id=INSTANCE[0], resource_type="gcp_something_new", region="us-central1"
    )

    adapter.drift_query([exotic])

    assert "compute.googleapis.com%2FInstance" in requester.urls[0]
    assert "storage.googleapis.com%2FBucket" in requester.urls[0]


def test_drift_ignores_non_reference_input():
    adapter = GcpCloudAdapter(project_id="demo-proj", client=client_returning({})[0])

    assert adapter.drift_query(["junk", None]) == []


# ---------------------------------------------------------------------------
# Zones (authoritative Compute view)
# ---------------------------------------------------------------------------


def test_zones_list_reads_the_compute_api_and_narrows_by_region():
    client, requester = client_returning(
        {
            "items": [
                {"name": "us-central1-c"},
                {"name": "us-central1-a"},
                {"name": "europe-west1-b"},
            ]
        }
    )
    adapter = GcpCloudAdapter(project_id="demo-proj", region="us-central1", client=client)

    zones = adapter.zones_list("us-central1")

    assert zones == ["us-central1-a", "us-central1-c"]
    assert requester.urls[0].startswith(
        "https://compute.googleapis.com/compute/v1/projects/demo-proj/zones?"
    )


def test_zones_list_without_a_region_returns_every_zone():
    client, _ = client_returning({"items": [{"name": "us-central1-a"}, {"name": "asia-east1-b"}]})
    adapter = GcpCloudAdapter(project_id="demo-proj", client=client)

    assert adapter.zones_list() == ["asia-east1-b", "us-central1-a"]


# ---------------------------------------------------------------------------
# Pricing (fail-closed by default)
# ---------------------------------------------------------------------------


def test_pricing_fails_closed_without_an_ingested_snapshot():
    adapter = GcpCloudAdapter(terms_loader=lambda service, region: ([], None))

    quote = adapter.pricing_lookup({"service": "ComputeEngine", "region": "us-central1"})

    assert quote.price_status is PriceStatus.UNKNOWN_PRICE
    assert quote.monthly_usd is None
    assert quote.monthly_usd != 0
    assert "gcp_catalog" in (quote.note or "")


def test_pricing_without_a_service_refuses_to_guess():
    adapter = GcpCloudAdapter(terms_loader=lambda service, region: ([{"sku": "x"}], None))

    quote = adapter.pricing_lookup({"region": "us-central1"})

    assert quote.price_status is PriceStatus.UNKNOWN_PRICE
    assert "service" in (quote.note or "")


def test_pricing_delegates_to_the_shared_resolver():
    from decimal import Decimal

    from services.pricing.gcp import normalise_gcp_sku

    sku = {
        "name": "projects/9/skus/N2CORE",
        "description": "Compute Engine CPU n2-standard-4 in us-central1",
        "category": {
            "serviceDisplayName": "Compute Engine",
            "resourceFamily": "CPU",
            "usageType": "Running core",
        },
        "serviceRegions": ["us-central1"],
        "pricingInfo": [
            {
                "startTime": "2024-01-01T00:00:00Z",
                "currencyCode": "USD",
                "pricingExpression": {
                    "usageUnit": "hour",
                    "displayQuantity": 1,
                    "tieredRates": [{"unitCost": "0.0335"}],
                },
            }
        ],
    }
    terms = [normalise_gcp_sku(sku, service_code="ComputeEngine")]
    adapter = GcpCloudAdapter(terms_loader=lambda service, region: (terms, "2026-12-01"))

    quote = adapter.pricing_lookup(
        {"service": "ComputeEngine", "region": "us-central1", "instance_type": "n2-standard-4"}
    )

    assert quote.price_status is PriceStatus.KNOWN
    assert quote.monthly_usd == Decimal("24.4550")
    assert quote.prices_as_of == "2026-12-01"


def test_pricing_defaults_the_region_and_echoes_the_service():
    seen: list[tuple[str, str | None]] = []

    def loader(service: str, region: str | None):
        seen.append((service, region))
        return [], None

    adapter = GcpCloudAdapter(region="europe-west1", terms_loader=loader)
    adapter.pricing_lookup({"service": "ComputeEngine"})

    assert seen == [("ComputeEngine", "europe-west1")]


def test_default_terms_loader_filters_out_other_clouds(monkeypatch):
    """An AWS snapshot sharing price_terms must never price a GCP spec."""
    import services.pricing as pricing_pkg

    def fake_load_terms(adapter, region=None):
        return {
            "terms": [
                {"sku": "aws-one", "service_code": "AmazonEC2", "region": "us-east-1"},
                {"sku": "gcp-one", "service_code": "ComputeEngine", "region": "us-central1"},
            ],
            "prices_as_of": "2026-12-01",
            "source": "mixed",
            "snapshot_id": "snap",
            "persisted": True,
        }

    monkeypatch.setattr(pricing_pkg, "load_terms", fake_load_terms)

    terms, prices_as_of = gcp_module.default_terms_loader("ComputeEngine", "us-central1")

    assert [term["sku"] for term in terms] == ["gcp-one"]
    assert prices_as_of == "2026-12-01"


def test_default_terms_loader_fails_closed_when_the_database_is_unreachable(monkeypatch):
    import services.pricing as pricing_pkg

    def exploding_load(adapter, region=None):
        raise RuntimeError("no database")

    monkeypatch.setattr(pricing_pkg, "load_terms", exploding_load)

    terms, prices_as_of = gcp_module.default_terms_loader("ComputeEngine")

    assert terms == []
    assert prices_as_of is None


# ---------------------------------------------------------------------------
# Credentials (F8.2 org scoping)
# ---------------------------------------------------------------------------


def test_credentials_fail_closed_without_an_org_context(monkeypatch):
    monkeypatch.setattr(gcp_module, "resolve_project_org", lambda project_id: None)
    adapter = GcpCloudAdapter()

    result = adapter.credentials_resolve("proj-1")

    assert result.ok is False
    assert "F8.2" in (result.error or "")
    assert result.kind is None


def test_credentials_require_a_project_id():
    result = GcpCloudAdapter().credentials_resolve("")

    assert result.ok is False
    assert "project_id" in (result.error or "")


def test_credentials_derive_the_org_from_the_project(monkeypatch, engine):
    seen: list[str] = []
    monkeypatch.setattr(
        gcp_module,
        "resolve_project_org",
        lambda project_id: seen.append(project_id) or ORG_A,
    )
    seed_credential(engine)
    reader, calls = secret_reader_returning(dict(SA_INFO))
    adapter = GcpCloudAdapter(db_engine=engine, secret_reader=reader)

    result = adapter.credentials_resolve("proj-1")

    assert result.ok is True
    assert result.kind == "gcp_sa_key"
    assert result.resolved_at
    # Writer-compatible vault addressing: owner user id + name + provider.
    assert calls == [("user-1", "secret-cred-1", "gcp")]
    assert seen == ["proj-1"]


def test_a_credential_owned_by_another_org_is_invisible(engine):
    seed_credential(engine, org_id=ORG_B, credential_id="cred-other")
    reader, calls = secret_reader_returning(dict(SA_INFO))
    adapter = GcpCloudAdapter(org_id=ORG_A, db_engine=engine, secret_reader=reader)

    result = adapter.credentials_resolve("proj-1")

    assert result.ok is False
    assert "no active GCP credential" in (result.error or "")
    assert calls == []


def test_inactive_credentials_are_never_resolved(engine):
    seed_credential(engine, is_active=False)
    adapter = GcpCloudAdapter(org_id=ORG_A, db_engine=engine)

    result = adapter.credentials_resolve("proj-1")

    assert result.ok is False


def test_non_gcp_providers_are_never_resolved(engine):
    seed_credential(engine, provider="aws", kind="aws_access_key")
    adapter = GcpCloudAdapter(org_id=ORG_A, db_engine=engine)

    result = adapter.credentials_resolve("proj-1")

    assert result.ok is False


def test_an_aws_kind_on_a_gcp_row_is_rejected_with_a_reason(engine):
    seed_credential(engine, kind="aws_access_key")
    adapter = GcpCloudAdapter(org_id=ORG_A, db_engine=engine)

    result = adapter.credentials_resolve("proj-1")

    assert result.ok is False
    assert "gcp_sa_key" in (result.error or "")


def test_workload_identity_federation_payloads_validate(engine):
    seed_credential(engine, kind="gcp_wif")
    reader, _ = secret_reader_returning(
        {"workload_identity_provider": "projects/9/locations/global/workloadIdentityPools/ci",
         "service_account": "runner@example.iam.gserviceaccount.com"}
    )
    adapter = GcpCloudAdapter(org_id=ORG_A, db_engine=engine, secret_reader=reader)

    assert adapter.credentials_resolve("proj-1").ok is True


def test_a_partial_service_account_payload_is_reported_not_used(engine):
    seed_credential(engine)
    reader, _ = secret_reader_returning({"client_email": "solo@example.iam.gserviceaccount.com"})
    adapter = GcpCloudAdapter(org_id=ORG_A, db_engine=engine, secret_reader=reader)

    result = adapter.credentials_resolve("proj-1")

    assert result.ok is False
    assert "private_key" in (result.error or "")


def test_secret_store_failure_becomes_an_outcome_not_a_traceback(engine):
    seed_credential(engine)

    def exploding_reader(*_args, **_kwargs):
        raise RuntimeError("openbao sealed")

    adapter = GcpCloudAdapter(org_id=ORG_A, db_engine=engine, secret_reader=exploding_reader)

    result = adapter.credentials_resolve("proj-1")

    assert result.ok is False
    assert "secret store read failed" in (result.error or "")


def test_database_trouble_becomes_an_outcome_not_a_traceback(monkeypatch):
    def exploding_scope(*_args, **_kwargs):
        raise RuntimeError("no engine")

    monkeypatch.setattr("db.tenant_scope.org_scope_sync", exploding_scope)
    adapter = GcpCloudAdapter(org_id=ORG_A)

    result = adapter.credentials_resolve("proj-1")

    assert result.ok is False
    assert "credential lookup failed" in (result.error or "")


def test_credential_bundle_returns_the_payload_for_vendor_clients(engine):
    seed_credential(engine)
    reader, _ = secret_reader_returning(dict(SA_INFO))
    adapter = GcpCloudAdapter(org_id=ORG_A, db_engine=engine, secret_reader=reader)

    bundle = adapter.credential_bundle("proj-1")

    assert bundle["kind"] == "gcp_sa_key"
    assert bundle["payload"]["client_email"] == SA_INFO["client_email"]


def test_credential_bundle_raises_when_resolution_fails():
    adapter = GcpCloudAdapter(org_id=ORG_A)

    with pytest.raises(GcpAdapterError):
        adapter.credential_bundle("")


# ---------------------------------------------------------------------------
# Catalogue sync into price_snapshots
# ---------------------------------------------------------------------------


def test_sync_pricing_pulls_the_billing_catalogue_and_writes_a_snapshot(monkeypatch):
    import services.pricing as pricing_pkg

    recorded: dict[str, Any] = {}

    def fake_ingest(adapter, skus, service_code, region, **kwargs):
        recorded.update({"skus": skus, "service_code": service_code, "region": region})
        recorded.update(kwargs)
        return {"snapshot_id": "snap-1", "items": len(skus), "source": "gcp_catalog"}

    monkeypatch.setattr(pricing_pkg, "ingest_gcp_skus", fake_ingest)

    client, requester = client_returning(
        {"resources": [{"name": "projects/9/skus/A"}, {"name": "projects/9/skus/B"}]}
    )
    adapter = GcpCloudAdapter(project_id="demo-proj", client=client)

    summary = adapter.sync_pricing("ComputeEngine", "us-central1", effective_date="2026-12-01")

    assert summary["source"] == "gcp_catalog"
    assert recorded["service_code"] == "ComputeEngine"
    assert recorded["region"] == "us-central1"
    assert recorded["effective_date"] == "2026-12-01"
    assert len(recorded["skus"]) == 2
    assert (
        "cloudbilling.googleapis.com/v1beta1/projects/demo-proj/skus"
        in requester.urls[0]
    )


def test_sync_pricing_needs_a_bound_project():
    adapter = GcpCloudAdapter(client=client_returning({})[0])

    with pytest.raises(GcpAdapterError):
        adapter.sync_pricing("ComputeEngine")
