# SPDX-License-Identifier: MPL-2.0
"""F3.1b cost API surface — router-level tests (no DB, no network, no boto3).

Strategy cloned from ``tests/test_sim_policy_endpoint.py``: build a MINIMAL FastAPI
app containing only :mod:`routers.cost`, then neutralise the two seams the router
depends on:

  * authentication — ``app.dependency_overrides[verify_access_token]`` hands back a
    canned user, so no Keycloak/JWT machinery is dragged into a unit test;
  * the DB adapter — ``app.dependency_overrides[cost.get_cost_adapter]`` decides
    whether the process "has" a database. Returning ``None`` exercises the honest
    seed-only path; a tiny fake adapter exercises the persistence path.

Nothing here touches a socket: prices come from the bundled catalogue
(``services.pricing.seed``) and assumptions from an in-test dict.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_cost_api.py -q
"""

import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # platform/backend

import routers.cost as cost  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services.pricing import SEED_PRICES_AS_OF, SEED_SOURCE, seed_terms  # noqa: E402

TEST_USER = {"uid": "uid-cost-tester", "email": "cost@example.com", "role": "admin"}

T3_MICRO_SPEC = {
    "service": "AmazonEC2",
    "region": "us-east-1",
    "attributes": {"instance_type": "t3.micro"},
}


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeCostAdapter:
    """Just enough SQL for the cost router's two tables.

    Deliberately dumb: it pattern-matches the statements ``routers.cost`` emits and
    stores rows in plain dicts. Its job is to prove the persistence code path
    (statement shapes, upsert semantics, honest ``persisted`` flags) without
    Postgres.
    """

    def __init__(
        self,
        assumptions: Optional[Dict[str, Dict[str, Any]]] = None,
        snapshots: Optional[List[tuple]] = None,
    ) -> None:
        #: {(project_id, key): value}
        self.stored: Dict[tuple, Any] = dict(assumptions or {})
        self.snapshots: List[tuple] = list(snapshots or [])
        self.statements: List[str] = []

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        statement = " ".join(sql.split())
        self.statements.append(statement)
        params = params or {}

        if statement.startswith("SELECT key, value FROM cost_assumptions"):
            return [
                (key, value)
                for (project_id, key), value in sorted(self.stored.items())
                if project_id == params["project_id"]
            ]

        if statement.startswith("INSERT INTO cost_assumptions"):
            self.stored[(params["project_id"], params["key"])] = params["value"]
            return []

        if statement.startswith(
            "SELECT service_code, region, effective_date, source, checksum, item_count"
        ):
            return list(self.snapshots)

        raise AssertionError(f"unexpected SQL: {statement}")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _build_app(adapter: Any = None) -> FastAPI:
    app = FastAPI()
    app.include_router(cost.router)
    app.dependency_overrides[verify_access_token] = lambda: dict(TEST_USER)
    app.dependency_overrides[cost.get_cost_adapter] = lambda: adapter
    return app


@pytest.fixture()
def client() -> TestClient:
    """Seed-only client: proves the honest no-database behaviour."""
    return TestClient(_build_app(adapter=None))


@pytest.fixture()
def db_client() -> tuple:
    """Client backed by the fake adapter, plus the double itself for assertions."""
    adapter = FakeCostAdapter()
    return TestClient(_build_app(adapter=adapter)), adapter


# ---------------------------------------------------------------------------
# POST /api/cost/estimate
# ---------------------------------------------------------------------------


def test_estimate_prices_a_known_spec_against_the_seed_catalogue(client: TestClient):
    response = client.post("/api/cost/estimate", json={"specs": [T3_MICRO_SPEC]})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total_monthly_usd"] == "7.5920"
    assert body["coverage"] == {"priced": 1, "unknown": 0}
    assert body["prices_as_of"] == SEED_PRICES_AS_OF
    # Provenance is mandatory: seed figures announce themselves.
    assert body["source"] == "seed"
    assert body["prices_source"] == SEED_PRICES_AS_OF
    assert body["price_source_detail"] == SEED_SOURCE


def test_estimate_fails_closed_loudly_for_an_unpriceable_service(
    client: TestClient,
):
    response = client.post(
        "/api/cost/estimate",
        json={"specs": [{"service": "AmazonQuantumLeap", "region": "us-east-1"}]},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["coverage"]["unknown"] == 1
    assert body["coverage"]["priced"] == 0
    # Total is ZERO-BY-ABSENCE, never a fabricated price for the unknown line.
    assert body["total_monthly_usd"] == "0.0000"
    quote = body["breakdown"][0]["quote"]
    assert quote["price_status"] == "unknown_price"
    assert quote["monthly_usd"] is None


def test_estimate_accepts_a_tofu_plan_document(client: TestClient):
    plan_json = {
        "format_version": "1.2",
        "resource_changes": [
            {
                "address": "aws_instance.web",
                "type": "aws_instance",
                "change": {
                    "actions": ["create"],
                    "after": {
                        "instance_type": "t3.micro",
                        "region": "us-east-1",
                    },
                },
            },
            {
                "address": "aws_s3_bucket.old",
                "type": "aws_s3_bucket",
                "change": {"actions": ["delete"], "after": None},
            },
        ],
    }

    response = client.post("/api/cost/estimate", json={"plan_json": plan_json})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["plan_format"] == "1.2"
    assert body["coverage"]["priced"] == 1
    # destroy/read/no-op are reported as SKIPPED, not silently zeroed.
    assert [entry["address"] for entry in body["skipped"]] == ["aws_s3_bucket.old"]


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"project_id": "proj-1", "region": "eu-west-1"},
        {"specs": [], "plan_json": {"resource_changes": []}},
    ],
)
def test_estimate_demands_exactly_one_input_shape(client: TestClient, payload: dict):
    response = client.post("/api/cost/estimate", json=payload)

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"].startswith("COST_ESTIMATE_INPUT_")


def test_estimate_surfaces_a_structured_500_when_the_service_blows_up(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    def exploding(*args: Any, **kwargs: Any):
        raise RuntimeError("connection reset by peer at 10.0.0.5:5432")

    monkeypatch.setattr(cost, "estimate_from_specs", exploding)

    response = client.post("/api/cost/estimate", json={"specs": [T3_MICRO_SPEC]})

    assert response.status_code == 500, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "PRICING_ESTIMATE_FAILED"
    # Stack-trace / internals never reach the wire.
    assert "Traceback" not in response.text
    assert "10.0.0.5" not in response.text


# ---------------------------------------------------------------------------
# GET /api/cost/prices-status
# ---------------------------------------------------------------------------


def test_prices_status_reports_seed_only_installation_honestly(client: TestClient):
    response = client.get("/api/cost/prices-status")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["seed_active"] is True
    assert body["db_connected"] is False
    assert body["notes"], "a seed-only install must SAY it is seed-only"
    assert body["coverage"]["term_count"] == len(seed_terms())
    assert "AmazonEC2" in body["coverage"]["services"]
    # Catalogue projections stand in for DB rows, and are labelled as such.
    assert body["snapshots"]
    for row in body["snapshots"]:
        assert row["source"] == SEED_SOURCE
        assert row["synthesized"] is True
        assert set(row) >= {
            "service_code",
            "region",
            "effective_date",
            "source",
            "item_count",
            "checksum",
        }


def test_prices_status_switches_off_seed_once_real_snapshots_land(db_client):
    client, adapter = db_client
    adapter.snapshots = [
        ("AmazonEC2", "us-east-1", "2026-12-05", "aws_bulk", "abc123", 42),
    ]

    body = client.get("/api/cost/prices-status").json()

    assert body["db_connected"] is True
    assert body["seed_active"] is False
    assert body["snapshots"] == [
        {
            "service_code": "AmazonEC2",
            "region": "us-east-1",
            "effective_date": "2026-12-05",
            "source": "aws_bulk",
            "item_count": 42,
            "checksum": "abc123",
            "synthesized": False,
        }
    ]


def test_prices_status_degrades_to_the_catalogue_when_the_read_fails(
    monkeypatch: pytest.MonkeyPatch,
):
    class BrokenAdapter:
        async def execute_query(self, sql, params=None):
            raise RuntimeError("relation price_snapshots does not exist")

    app = _build_app(adapter=BrokenAdapter())
    body = TestClient(app).get("/api/cost/prices-status").json()

    assert body["db_connected"] is False
    assert body["seed_active"] is True
    assert any("falling back" in note for note in body["notes"])


# ---------------------------------------------------------------------------
# GET / PUT /api/cost/assumptions
# ---------------------------------------------------------------------------


def test_get_assumptions_returns_builtin_defaults_without_a_database(
    client: TestClient,
):
    response = client.get("/api/cost/assumptions", params={"project_id": "proj-1"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["persisted"] is False
    assert body["project_id"] == "proj-1"
    rows = body["assumptions"]
    assert isinstance(rows, list) and rows
    assert all(set(row) == {"key", "value"} for row in rows)
    by_key = {row["key"]: row["value"] for row in rows}
    assert by_key["lambda_gb_seconds_per_month"] == 512_000_000
    assert by_key["lambda_requests_per_month"] == 3_000_000
    assert by_key["s3_gb_months"] == 100
    assert by_key["s3_put_requests_per_month"] == 1_000_000
    assert by_key["data_transfer_gb_per_month"] == 50
    assert by_key["nat_gateway_hourly"] is True


def test_put_assumptions_rejects_an_unknown_key_and_lists_the_whitelist(
    client: TestClient,
):
    response = client.put(
        "/api/cost/assumptions",
        json={"project_id": "proj-1", "assumptions": {"moon_phase_budget": 1}},
    )

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "UNKNOWN_COST_ASSUMPTION"
    assert "moon_phase_budget" in detail["message"]
    assert detail["allowed_keys"] == list(cost.ALLOWED_ASSUMPTION_KEYS)
    for key in cost.DEFAULT_ASSUMPTIONS:
        assert key in detail["message"]


@pytest.mark.parametrize("bad_value", [-1, "not-a-number", None, "Infinity"])
def test_put_assumptions_rejects_nonsense_quantities(client: TestClient, bad_value):
    response = client.put(
        "/api/cost/assumptions",
        json={"project_id": "proj-1", "assumptions": {"s3_gb_months": bad_value}},
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "INVALID_COST_ASSUMPTION_VALUE"


def test_nan_is_rejected_before_it_reaches_the_resolver():
    """Direct probe: NaN cannot travel over JSON, but a caller can still send it."""
    with pytest.raises(Exception) as excinfo:
        cost._validate_assumption("s3_gb_months", float("nan"))

    assert excinfo.value.status_code == 422


def test_put_assumptions_echoes_validated_values_when_nothing_can_be_saved(
    client: TestClient,
):
    response = client.put(
        "/api/cost/assumptions",
        json={
            "project_id": "proj-1",
            "assumptions": {"s3_gb_months": "250", "nat_gateway_hourly": "false"},
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    # Dev-mode honesty: validated, echoed, and openly NOT persisted.
    assert body["persisted"] is False
    assert body["written"] == 0
    assert body["values"] == {"s3_gb_months": 250, "nat_gateway_hourly": False}
    assert body["effective"]["s3_gb_months"] == 250
    assert body["effective"]["lambda_gb_seconds_per_month"] == 512_000_000


def test_put_then_get_round_trip_through_the_adapter(db_client):
    client, adapter = db_client

    put = client.put(
        "/api/cost/assumptions",
        json={"project_id": "proj-9", "assumptions": {"ec2_instances": 4}},
    )
    assert put.status_code == 200, put.text
    assert put.json()["persisted"] is True
    assert put.json()["written"] == 1

    get = client.get("/api/cost/assumptions", params={"project_id": "proj-9"})
    assert get.status_code == 200, get.text
    body = get.json()
    assert body["persisted"] is True
    assert body["override_keys"] == ["ec2_instances"]
    assert body["values"]["ec2_instances"] == 4
    # Untouched keys still report the documented default.
    assert body["values"]["s3_gb_months"] == 100

    # The upsert really went to disk-shaped SQL, keyed by (project, key).
    assert ("proj-9", "ec2_instances") in adapter.stored
    assert any(
        "ON CONFLICT (project_id, key)" in statement for statement in adapter.statements
    )


def test_get_assumptions_requires_a_project_id(client: TestClient):
    response = client.get("/api/cost/assumptions")

    assert response.status_code == 422, response.text


def test_endpoints_are_authentication_protected():
    """Without the override the router demands a bearer token (401/403)."""
    app = FastAPI()
    app.include_router(cost.router)

    response = TestClient(app).post(
        "/api/cost/estimate", json={"specs": [T3_MICRO_SPEC]}
    )

    assert response.status_code in (401, 403)


# ---------------------------------------------------------------------------
# Boot hook
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_prime_pricing_seed_never_raises(monkeypatch: pytest.MonkeyPatch):
    import services.pricing.sync as sync_module

    def exploding(_: Any) -> Any:
        raise RuntimeError("boom")

    monkeypatch.setattr(sync_module, "ensure_seed_if_empty", exploding)

    summary = await cost.prime_pricing_seed()

    assert summary == {}


@pytest.mark.asyncio
async def test_prime_pricing_seed_populates_the_in_memory_catalogue():
    summary = await cost.prime_pricing_seed()

    assert summary.get("prices_as_of") == SEED_PRICES_AS_OF


def test_cells_unwraps_sqlalchemy_row_positionally():
    """T14 (kanban t_c9685858): a Row is a SEQUENCE of values, not ONE cell."""
    from _row_shape_fakes import _Row

    cells = cost._cells(_Row({"key": "k1", "value": "v1"}))
    assert cells == ["k1", "v1"], f"positional reads downstream would misalign: {cells!r}"
