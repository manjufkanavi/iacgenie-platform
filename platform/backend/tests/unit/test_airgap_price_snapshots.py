# SPDX-License-Identifier: MPL-2.0
"""F9.8 air-gap price snapshots - export/import round trip + air-gap refusal.

Three contracts are pinned here, all of them cheap to break and expensive to
discover in a customer datacentre:

1. ROUND TRIP. ``read_snapshot_dataset`` -> ``build_snapshot_document`` ->
   ``import_snapshot_document`` -> ``load_terms`` must hand the resolver the
   SAME money the source installation had. Money is compared exactly (Decimal),
   because a bundle that silently rounds or drops a rate is worse than no bundle.
2. AIR-GAP REFUSAL. With ``AIRGAP_MODE`` set, :func:`fetch_and_ingest` must
   refuse BEFORE opening a socket - asserted by poisoning the default transport
   so a regression fails loudly instead of reaching for the internet in CI.
3. HONEST SURFACING. The refresh endpoint declines in air-gap mode, the import
   endpoint accepts the bundle document, and ``/prices-status`` publishes DATED
   stamps plus a staleness verdict instead of implying freshness.

Everything runs against a small in-memory fake that speaks the same SQL dialect
the pricing package emits (no Postgres, no network, no boto3).

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_airgap_price_snapshots.py -q
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import sys
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import routers.cost as cost  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services.pricing import sync  # noqa: E402
from services.pricing.resolver import PriceResolver  # noqa: E402
from services.pricing.seed import (  # noqa: E402
    SEED_CHECKSUM,
    SEED_PRICES_AS_OF,
    SEED_SOURCE,
    seed_terms,
)
from services.pricing.sync import (  # noqa: E402
    AirGapModeEnabled,
    PriceSnapshotDocumentError,
    PricingSyncError,
    build_snapshot_document,
    fetch_and_ingest,
    import_snapshot_document,
    load_terms,
    read_snapshot_dataset,
)

EXPORT_SCRIPT = BACKEND_ROOT / "scripts" / "export_price_snapshots.py"

@pytest.fixture(autouse=True)
def _isolated_price_store():
    """Keep the process-local dry-run store from bleeding into OTHER suites.

    Several tests here call pricing entry points with ``adapter=None`` (a dry
    run), which remembers snapshots in-process. Without this guard a later
    suite - ``tests/unit/test_cost_api.py`` in particular - would inherit those
    snapshots and start reporting prices that no longer come from the catalogue.
    """
    sync._clear_in_memory()
    yield
    sync._clear_in_memory()


ADMIN_USER = {"uid": "uid-airgap-admin", "email": "admin@example.com", "role": "admin"}
MEMBER_USER = {"uid": "uid-airgap-member", "email": "member@example.com", "role": "user"}

T3_MICRO_SPEC = {
    "service": "AmazonEC2",
    "region": "us-east-1",
    "attributes": {"instance_type": "t3.micro"},
}


# ---------------------------------------------------------------------------
# Double: an in-memory price database speaking the package's SQL dialect
# ---------------------------------------------------------------------------


class FakePriceDb:
    """Enough of ``price_snapshots``/``price_terms`` to exercise the real code.

    Dispatch is by statement PREFIX (the house pattern - see
    ``tests/unit/test_cost_api.FakeCostAdapter``). Rows come back as POSITIONAL
    tuples with real ``date``/``datetime`` objects and a JSON *string* rate blob,
    i.e. the shapes an actual psycopg driver produces, so the exporters'
    coercion code is genuinely exercised.
    """

    def __init__(self, snapshots: Optional[List[Dict[str, Any]]] = None) -> None:
        self.snapshots: List[Dict[str, Any]] = list(snapshots or [])
        self.terms: List[Dict[str, Any]] = []
        self.statements: List[str] = []

    # -- driver surface -----------------------------------------------------
    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        statement = " ".join(sql.split())
        self.statements.append(statement)
        params = params or {}
        probe = statement.upper()

        if probe.startswith("SELECT DISTINCT ON"):
            return self._distinct_latest(params)
        if probe.startswith("SELECT COUNT(*)"):
            return [(len(self.snapshots),)]
        if probe.startswith("SELECT ID, SERVICE_CODE, REGION, EFFECTIVE_DATE, SOURCE"):
            return [
                (
                    row["id"],
                    row["service_code"],
                    row["region"],
                    row["effective_date"],
                    row["source"],
                    row["checksum"],
                    row["item_count"],
                    row["created_at"],
                )
                for row in self.snapshots
            ]
        if probe.startswith("SELECT SNAPSHOT_ID, SKU,"):
            return [tuple(term[column] for column in (
                "snapshot_id", "sku", "service_code", "usage_type", "operation",
                "attribute_hash", "rate_json", "region")) for term in self.terms]
        if probe.startswith("SELECT SKU, SERVICE_CODE, USAGE_TYPE"):
            return [
                tuple(term[column] for column in (
                    "sku", "service_code", "usage_type", "operation",
                    "attribute_hash", "rate_json", "region"))
                for term in self.terms
                if term["snapshot_id"] == params["snapshot_id"]
            ]
        if probe.startswith("SELECT SERVICE_CODE, REGION, EFFECTIVE_DATE, CREATED_AT"):
            return [
                (row["service_code"], row["region"], row["effective_date"],
                 row["created_at"], row["source"])
                for row in self.snapshots
            ]
        if probe.startswith("SELECT SERVICE_CODE, REGION, EFFECTIVE_DATE, SOURCE"):
            return [
                (row["service_code"], row["region"], row["effective_date"],
                 row["source"], row["checksum"], row["item_count"])
                for row in self.snapshots
            ]
        if probe.startswith("INSERT INTO PRICE_SNAPSHOTS"):
            return [self._upsert_snapshot(params)]
        if probe.startswith("SELECT ID FROM PRICE_SNAPSHOTS"):
            return [(row["id"],) for row in self._matching(params)]
        if probe.startswith("DELETE FROM PRICE_TERMS"):
            self.terms = [t for t in self.terms if t["snapshot_id"] != params["snapshot_id"]]
            return []
        if probe.startswith("INSERT INTO PRICE_TERMS"):
            self.terms.extend(self._parse_multi_row_insert(statement, params))
            return []
        if probe.startswith("UPDATE PRICE_SNAPSHOTS SET CREATED_AT"):
            for row in self.snapshots:
                if row["id"] == params["snapshot_id"]:
                    row["created_at"] = datetime.fromisoformat(params["fetched_at"])
            return []
        raise AssertionError(f"unexpected SQL: {statement}")

    # -- internals ----------------------------------------------------------
    def _matching(self, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        return [
            row
            for row in self.snapshots
            if row["service_code"] == params["service_code"]
            and row["region"] == params["region"]
            and row["effective_date"].isoformat() == str(params["effective_date"])
            and row["source"] == params["source"]
        ]

    def _upsert_snapshot(self, params: Dict[str, Any]) -> List[Any]:
        for row in self.snapshots:
            if (
                row["service_code"] == params["service_code"]
                and row["region"] == params["region"]
                and row["effective_date"].isoformat() == str(params["effective_date"])
                and row["source"] == params["source"]
            ):
                row["checksum"] = params["checksum"]
                row["item_count"] = params["item_count"]
                return []
        self.snapshots.append(
            {
                "id": params["id"],
                "service_code": params["service_code"],
                "region": params["region"],
                "effective_date": date.fromisoformat(str(params["effective_date"])),
                "source": params["source"],
                "checksum": params["checksum"],
                "item_count": params["item_count"],
                "created_at": datetime.now(timezone.utc),
            }
        )
        return []

    def _distinct_latest(self, params: Dict[str, Any]) -> List[tuple]:
        newest: Dict[str, Dict[str, Any]] = {}
        for row in self.snapshots:
            if params.get("region") and row["region"] != params["region"]:
                continue
            current = newest.get(row["service_code"])
            if current is None or row["effective_date"] > current["effective_date"]:
                newest[row["service_code"]] = row
        return [
            (row["id"], row["service_code"], row["region"], row["effective_date"],
             row["source"])
            for _, row in sorted(newest.items())
        ]

    @staticmethod
    def _parse_multi_row_insert(statement: str, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        columns_part, values_part = statement.split(" VALUES ", 1)
        columns = [c.strip() for c in columns_part.split("(", 1)[1].split(")", 1)[0].split(",")]
        rows: List[Dict[str, Any]] = []
        for group in values_part.split("), ("):
            names = [name.strip().lstrip(":") for name in group.strip(" ()").split(",")]
            rows.append({column: params.get(name) for column, name in zip(columns, names)})
        return rows


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _seeded_database() -> FakePriceDb:
    """Populate a fake DB through the REAL write path (``ingest_terms``).

    ``ingest_terms`` is a plain coroutine (only the ENTRY POINTS are
    dual-mode), so the fan-out is driven with ``asyncio.run`` here; every other
    pricing call in this module is dual-mode and therefore callable directly.
    """
    database = FakePriceDb()
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for term in seed_terms():
        grouped.setdefault(str(term["service_code"]), []).append(term)

    async def _ingest_everything() -> None:
        for service_code, terms in sorted(grouped.items()):
            await sync.ingest_terms(
                database,
                terms,
                service_code,
                "us-east-1",
                source=SEED_SOURCE,
                effective_date=SEED_PRICES_AS_OF,
                checksum=SEED_CHECKSUM,
            )

    asyncio.run(_ingest_everything())
    return database


def _load_export_script():
    spec = importlib.util.spec_from_file_location("export_price_snapshots", EXPORT_SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _build_app(adapter: Any, user: Dict[str, Any] = ADMIN_USER) -> FastAPI:
    app = FastAPI()
    app.include_router(cost.router)
    app.dependency_overrides[verify_access_token] = lambda: dict(user)
    app.dependency_overrides[cost.get_cost_adapter] = lambda: adapter
    return app


def _money(terms: List[Dict[str, Any]], spec: Dict[str, Any]) -> Any:
    resolver = PriceResolver(terms, prices_as_of=SEED_PRICES_AS_OF)
    quote = resolver.lookup(spec)
    return (quote.price_status.value if hasattr(quote.price_status, "value") else quote.price_status,
            quote.monthly_usd)


# ---------------------------------------------------------------------------
# 1) Export -> import -> resolver round trip
# ---------------------------------------------------------------------------


def test_export_then_import_serves_identical_prices_through_the_resolver():
    source = _seeded_database()

    dataset = read_snapshot_dataset(source)
    services = {str(term["service_code"]) for term in seed_terms()}
    assert dataset["snapshot_count"] == len(services)   # one snapshot per service
    assert dataset["term_count"] == len(seed_terms())

    document = build_snapshot_document(dataset, exported_at="2026-12-10T00:00:00+00:00",
                                       origin="ci-fixture")
    # The document must survive a JSON round trip untouched (dates, decimals...).
    payload = json.loads(json.dumps(document, default=str))

    target = FakePriceDb()
    summary = import_snapshot_document(target, payload)

    assert summary["imported"] == dataset["snapshot_count"]
    assert summary["items"] == dataset["term_count"]
    assert summary["prices_as_of"] == SEED_PRICES_AS_OF
    assert summary["persisted"] is True

    loaded = load_terms(target)
    assert loaded["persisted"] is True
    assert loaded["prices_as_of"] == SEED_PRICES_AS_OF
    # Same money, same verdict - a bundle must not bend a single cent.
    assert _money(loaded["terms"], T3_MICRO_SPEC) == _money(seed_terms(), T3_MICRO_SPEC)
    assert _money(loaded["terms"], T3_MICRO_SPEC)[1] == Decimal("7.5920")


def test_import_keeps_provenance_and_restores_the_original_fetch_stamp():
    source = _seeded_database()
    for row in source.snapshots:  # pretend these were downloaded this morning
        row["created_at"] = datetime(2026, 12, 9, 6, 30, tzinfo=timezone.utc)
    document = json.loads(
        json.dumps(build_snapshot_document(read_snapshot_dataset(source)), default=str)
    )

    target = FakePriceDb()
    summary = import_snapshot_document(target, document)

    stored = summary["snapshots"][0]
    assert stored["source"] == SEED_SOURCE          # never re-labelled as a download
    assert stored["effective_date"] == SEED_PRICES_AS_OF
    assert stored["checksum"] == SEED_CHECKSUM
    assert stored["fetched_at"].startswith("2026-12-09")
    assert all(row["created_at"].date().isoformat() == "2026-12-09" for row in target.snapshots)


def test_hand_curated_document_without_a_declared_source_is_labelled_as_a_bundle():
    document = {
        "kind": "iacgenie-price-snapshots",
        "schema_version": 1,
        "snapshots": [
            {
                "service_code": "AmazonEC2",
                "region": "us-east-1",
                "effective_date": "2026-11-01",
                "terms": [
                    {
                        "sku": "SKU-X",
                        "service_code": "AmazonEC2",
                        "usage_type": "Timers",
                        "operation": "Run",
                        "region": "us-east-1",
                        "rate": {
                            "_attributes": {"instanceType": "t3.micro", "operatingSystem": "Linux"},
                            "per_unit": "0.0104",
                            "unit": "Hrs",
                        },
                    }
                ],
            }
        ],
    }
    target = FakePriceDb()
    summary = import_snapshot_document(target, document)

    assert summary["imported"] == 1
    assert summary["snapshots"][0]["source"] == sync.BUNDLE_IMPORT_SOURCE


def test_bundled_seed_export_script_produces_an_importable_document():
    module = _load_export_script()
    dataset = module.dataset_from_seed("test")
    document = json.loads(
        json.dumps(build_snapshot_document(dataset, exported_at="2026-12-10T00:00:00+00:00"),
                   default=str)
    )
    assert document["kind"] == sync.PRICE_SNAPSHOT_DOCUMENT_KIND
    assert document["schema_version"] == sync.PRICE_SNAPSHOT_SCHEMA_VERSION

    target = FakePriceDb()
    summary = import_snapshot_document(target, document)
    assert summary["imported"] == dataset["snapshot_count"]
    assert _money(load_terms(target)["terms"], T3_MICRO_SPEC)[1] == Decimal("7.5920")


# ---------------------------------------------------------------------------
# 2) Tolerant loader: refuse junk, skip - never guess
# ---------------------------------------------------------------------------


def test_loader_refuses_a_foreign_kind_and_a_future_schema_version():
    with pytest.raises(PriceSnapshotDocumentError):
        sync.validate_snapshot_document({"kind": "something-else", "snapshots": []})
    with pytest.raises(PriceSnapshotDocumentError) as future:
        sync.validate_snapshot_document(
            {"kind": sync.PRICE_SNAPSHOT_DOCUMENT_KIND, "schema_version": 99, "snapshots": []}
        )
    assert "schema_version" in str(future.value)
    with pytest.raises(PriceSnapshotDocumentError):
        sync.validate_snapshot_document("not a document")


def test_loader_skips_unusable_entries_and_says_why():
    document = {
        "kind": sync.PRICE_SNAPSHOT_DOCUMENT_KIND,
        "schema_version": 1,
        "snapshots": [
            {"service_code": "AmazonEC2", "region": "", "effective_date": "2026-11-01",
             "terms": [{"rate": {"per_unit": "1"}}]},
            {"service_code": "AmazonS3", "region": "us-east-1",
             "effective_date": "November 2026", "terms": [{"rate": {"per_unit": "1"}}]},
            {"service_code": "AWSLambda", "region": "us-east-1",
             "effective_date": "2026-11-01", "terms": []},
            "garbage",
        ],
    }
    validated = sync.validate_snapshot_document(document)

    assert validated["entries"] == []
    assert len(validated["warnings"]) == 4
    joined = " | ".join(validated["warnings"])
    assert "missing service_code/region" in joined
    assert "not YYYY-MM-DD" in joined
    assert "no terms" in joined


# ---------------------------------------------------------------------------
# 3) Air-gap refusal
# ---------------------------------------------------------------------------


def test_airgap_mode_refuses_the_external_fetch_before_any_socket(monkeypatch):
    def exploding_transport(url: str) -> str:  # pragma: no cover - must not run
        raise AssertionError(f"default transport was contacted: {url}")

    monkeypatch.setattr(sync, "_default_transport", exploding_transport)
    monkeypatch.setenv(sync.AIRGAP_ENV_VAR, "1")

    with pytest.raises(AirGapModeEnabled) as refusal:
        fetch_and_ingest(None, "AmazonEC2", "us-east-1")

    assert "AIRGAP_MODE" in str(refusal.value)
    # The daily beat catches PricingSyncError; the refusal must stay catchable.
    assert isinstance(refusal.value, PricingSyncError)


def test_absent_or_falsy_toggle_keeps_online_behaviour(monkeypatch):
    monkeypatch.delenv(sync.AIRGAP_ENV_VAR, raising=False)
    assert sync.airgap_enabled() is False
    monkeypatch.setenv(sync.AIRGAP_ENV_VAR, "0")
    assert sync.airgap_enabled() is False
    monkeypatch.setenv(sync.AIRGAP_ENV_VAR, "TRUE")
    assert sync.airgap_enabled() is True
    assert sync.airgap_notice()


def test_operator_supplied_mirror_transport_is_honoured_but_warned_about(monkeypatch):
    monkeypatch.setenv(sync.AIRGAP_ENV_VAR, "1")
    seen: List[str] = []

    def mirror(url: str) -> str:
        seen.append(url)
        return json.dumps(
            {
                "version": "v1.0",
                "offerCode": "AmazonEC2",
                "terms": {
                    "AmazonEC2": {
                        "SKU-T3-MICRO": {
                            "terms": {
                                "Buy": {
                                    "dimensions": "",
                                    "pricePerUnit": {"USD": "0.0104"},
                                    "unit": "Hrs",
                                }
                            }
                        }
                    }
                },
            }
        )

    summary = fetch_and_ingest(None, "AmazonEC2", "us-east-1", transport=mirror)

    assert seen and summary["items"] >= 1


def test_importing_a_bundled_document_stays_legal_while_air_gapped(monkeypatch):
    monkeypatch.setenv(sync.AIRGAP_ENV_VAR, "1")
    source = _seeded_database()
    document = json.loads(
        json.dumps(build_snapshot_document(read_snapshot_dataset(source)), default=str)
    )

    summary = import_snapshot_document(FakePriceDb(), document)

    assert summary["air_gap"] is True
    assert summary["imported"] > 0


# ---------------------------------------------------------------------------
# 4) Router surface
# ---------------------------------------------------------------------------


def test_import_endpoint_replays_a_document_into_the_price_tables():
    source = _seeded_database()
    document = json.loads(
        json.dumps(build_snapshot_document(read_snapshot_dataset(source)), default=str)
    )
    adapter = FakePriceDb()

    response = TestClient(_build_app(adapter)).post(
        "/api/cost/pricing/import-snapshots", json=document
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["imported"] == len(source.snapshots)
    assert body["items"] > 0
    assert body["prices_as_of"] == SEED_PRICES_AS_OF
    assert body["persisted"] is True


def test_import_endpoint_needs_admin_and_a_database():
    forbidden = TestClient(_build_app(FakePriceDb(), user=MEMBER_USER)).post(
        "/api/cost/pricing/import-snapshots", json={"snapshots": []}
    )
    assert forbidden.status_code == 403

    no_db = TestClient(_build_app(None)).post(
        "/api/cost/pricing/import-snapshots", json={"snapshots": []}
    )
    assert no_db.status_code == 503
    assert no_db.json()["detail"]["code"] == "COST_ADAPTER_MISSING"


def test_import_endpoint_rejects_a_document_that_imports_nothing():
    adapter = FakePriceDb()
    response = TestClient(_build_app(adapter)).post(
        "/api/cost/pricing/import-snapshots",
        json={"kind": sync.PRICE_SNAPSHOT_DOCUMENT_KIND, "schema_version": 1, "snapshots": []},
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "PRICE_SNAPSHOT_NOTHING_IMPORTED"
    assert adapter.snapshots == []


def test_import_endpoint_rejects_a_future_schema_document():
    response = TestClient(_build_app(FakePriceDb())).post(
        "/api/cost/pricing/import-snapshots",
        json={"kind": sync.PRICE_SNAPSHOT_DOCUMENT_KIND, "schema_version": 42, "snapshots": []},
    )

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "PRICE_SNAPSHOT_DOCUMENT_REJECTED"


def test_refresh_endpoint_refuses_while_air_gapped(monkeypatch):
    monkeypatch.setenv(sync.AIRGAP_ENV_VAR, "1")
    calls: List[Any] = []
    monkeypatch.setattr(cost, "fetch_and_ingest", lambda *a, **k: calls.append(a))

    response = TestClient(_build_app(FakePriceDb())).post("/api/cost/pricing/refresh", json={})

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "AIRGAP_REFRESH_REFUSED"
    assert detail["alternative"] == "/api/cost/pricing/import-snapshots"
    assert calls == [], "an air-gapped refresh must not even attempt a fetch"


def test_refresh_endpoint_reports_each_service_outcome(monkeypatch):
    captured: List[tuple] = []

    async def fake_fetch(adapter, service_code, region, **kwargs):
        captured.append((service_code, region))
        return {
            "items": 10,
            "effective_date": "2026-12-10",
            "checksum": "deadbeef",
            "snapshot_id": "snap-1",
            "source": "aws_bulk",
        }

    monkeypatch.setattr(cost, "fetch_and_ingest", fake_fetch)
    monkeypatch.delenv(sync.AIRGAP_ENV_VAR, raising=False)

    response = TestClient(_build_app(FakePriceDb())).post(
        "/api/cost/pricing/refresh", json={"region": "eu-west-1",
                                           "service_codes": ["AmazonEC2"]}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert captured == [("AmazonEC2", "eu-west-1")]
    assert body["refreshed"] == 1 and body["failed"] == 0
    assert body["results"][0]["items"] == 10


def test_refresh_endpoint_fails_loudly_when_everything_failed(monkeypatch):
    async def failing_fetch(adapter, service_code, region, **kwargs):
        raise PricingSyncError("dns exploded")

    monkeypatch.setattr(cost, "fetch_and_ingest", failing_fetch)
    monkeypatch.delenv(sync.AIRGAP_ENV_VAR, raising=False)

    response = TestClient(_build_app(FakePriceDb())).post(
        "/api/cost/pricing/refresh", json={"service_codes": ["AmazonEC2"]}
    )

    assert response.status_code == 502, response.text
    assert response.json()["detail"]["code"] == "PRICE_REFRESH_UPSTREAM_FAILURE"


def test_prices_status_publishes_dated_stamps_and_a_freshness_verdict():
    fresh_day = (datetime.now(timezone.utc) - timedelta(days=2)).date()
    adapter = FakePriceDb(
        snapshots=[
            {
                "id": "snap-ec2",
                "service_code": "AmazonEC2",
                "region": "us-east-1",
                "effective_date": fresh_day,
                "source": "aws_bulk",
                "checksum": "abc",
                "item_count": 10,
                "created_at": datetime.now(timezone.utc) - timedelta(days=2),
            }
        ]
    )

    body = TestClient(_build_app(adapter)).get("/api/cost/prices-status").json()

    freshness = body["freshness"]
    assert freshness["prices_as_of"] == fresh_day.isoformat()
    assert freshness["stale"] is False
    assert freshness["per_service"][0]["effective_date"] == fresh_day.isoformat()
    assert freshness["per_service"][0]["fetched_at"].startswith(
        (datetime.now(timezone.utc) - timedelta(days=2)).date().isoformat()
    )
    assert freshness["air_gap"] is False


def test_prices_status_flags_old_snapshots_as_stale():
    aged = cost.PRICE_STALENESS_THRESHOLD_DAYS + 5
    old_day = (datetime.now(timezone.utc) - timedelta(days=aged)).date()
    adapter = FakePriceDb(
        snapshots=[
            {
                "id": "snap-old",
                "service_code": "AmazonEC2",
                "region": "us-east-1",
                "effective_date": old_day,
                "source": "bundle",
                "checksum": "abc",
                "item_count": 10,
                "created_at": datetime.now(timezone.utc) - timedelta(days=200),
            }
        ]
    )

    body = TestClient(_build_app(adapter)).get("/api/cost/prices-status").json()

    assert body["freshness"]["stale"] is True
    assert body["freshness"]["stale_services"]
    assert any("STALE" in note for note in body["notes"])


def test_prices_status_admits_when_freshness_could_not_be_measured(monkeypatch):
    class HalfBrokenAdapter:
        async def execute_query(self, sql, params=None):
            statement = " ".join(sql.split()).upper()
            if statement.startswith("SELECT SERVICE_CODE, REGION, EFFECTIVE_DATE, CREATED_AT"):
                raise RuntimeError("column created_at does not exist")
            if statement.startswith("SELECT SERVICE_CODE, REGION, EFFECTIVE_DATE, SOURCE"):
                return []
            raise AssertionError(f"unexpected SQL: {statement}")

    body = TestClient(_build_app(HalfBrokenAdapter())).get("/api/cost/prices-status").json()

    assert body["freshness"]["stale"] is None
    assert body["freshness"]["prices_as_of"] is None
    assert any("freshness is UNKNOWN" in note for note in body["notes"])


def test_prices_status_describes_the_seed_catalogue_without_a_database():
    body = TestClient(_build_app(None)).get("/api/cost/prices-status").json()

    freshness = body["freshness"]
    assert freshness["source"] == "seed"
    assert freshness["prices_as_of"] == SEED_PRICES_AS_OF
    assert freshness["refresh_endpoint"] == "/api/cost/pricing/refresh"
    assert re.match(r"\d{4}-\d{2}-\d{2}", freshness["per_service"][0]["effective_date"])


def test_settings_surface_and_the_sync_guard_share_one_truthy_vocabulary():
    """``config.airgap`` and ``services.pricing.sync`` must read the toggle alike.

    Two readers of one variable is a drift hazard: if their notion of "truthy"
    differed, the status endpoint could advertise an air-gap stance the sync
    guard does not honour (or vice versa).
    """
    from config.airgap import AIRGAP_TRUTHY_VALUES, AirGapSettings

    assert set(AIRGAP_TRUTHY_VALUES) == set(sync._AIRGAP_TRUTHY)
    for spelling in (*AIRGAP_TRUTHY_VALUES, "TRUE", " On "):
        assert AirGapSettings(AIRGAP_MODE=spelling).enabled is True
    for spelling in ("", "0", "false", "no", "maybe"):
        assert AirGapSettings(AIRGAP_MODE=spelling).enabled is False
