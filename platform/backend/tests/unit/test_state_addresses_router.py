# SPDX-License-Identifier: MPL-2.0
"""F2.6 address API - the full route matrix, with no DB and no filesystem.

Doubling strategy cloned from ``tests/unit/test_drift_api.py``: build a MINIMAL
FastAPI app containing only :mod:`routers.addresses`, then neutralise its seams -

  * authentication - ``app.dependency_overrides[verify_access_token]`` returns a
    canned user, so no Keycloak/JWT machinery enters a unit test;
  * the DB adapter - ``app.dependency_overrides[get_addresses_adapter]`` decides
    whether the process "has" a database; ``None`` exercises the honest 503s.

The fake speaks POSITIONAL tuples with JSON held as TEXT (the harder driver
opinion) and raises on unexpected SQL, so a router that sprouted another query
fails here instead of passing vacuously.

What is asserted beyond happy paths:

  * every route refuses with 503 ``DATABASE_UNAVAILABLE`` when no adapter exists
    - a cheerful empty list would be a lie about the world;
  * an unknown ``status`` is a structured 422, never an empty inbox;
  * the manual cm-node PUT stamps the ACTOR FROM THE TOKEN, not from a body;
  * correlation rows carry ``correlated``, so a UI can tell "no identity known"
    from "this endpoint is broken".

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_state_addresses_router.py -q
"""

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import routers.addresses as addresses  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services import state_addresses as state_addresses_service  # noqa: E402

OPERATOR = {"uid": "uid-operator", "email": "operator@example.com", "role": "admin"}

SEEN = "2026-03-01T12:00:00+00:00"

#: Projection of the mapping table, in DDL order (mirrors migration 035).
ROW_COLUMNS = (
    "id",
    "workspace_id",
    "project_id",
    "resource_address",
    "resource_type",
    "cloud_id",
    "arn",
    "cm_node",
    "cm_node_source",
    "details",
    "first_seen",
    "last_seen",
    "created_at",
    "updated_at",
)

JOIN_COLUMNS = (
    "id",
    "workspace_id",
    "project_id",
    "source",
    "scan_id",
    "resource_address",
    "action",
    "severity",
    "status",
    "detected_at",
    "address_id",
    "cloud_id",
    "arn",
    "cm_node",
    "cm_node_source",
)


# ---------------------------------------------------------------------------
# Double
# ---------------------------------------------------------------------------


class FakeAddressApiAdapter:
    """Enough SQL for ``state_addresses`` + the drift join, and nothing else."""

    def __init__(self) -> None:
        self.rows: Dict[tuple, Dict[str, Any]] = {}
        self.events: List[Dict[str, Any]] = []
        self.statements: List[str] = []
        self.params: List[Dict[str, Any]] = []

    # -- driver surface -----------------------------------------------------
    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        self.statements.append(statement)
        self.params.append(dict(params))

        if statement.startswith("SELECT de.id"):
            return self._correlated(statement, params)
        if statement.startswith("SELECT COUNT(*) AS total"):
            return [self._summary(params.get("workspace_id"))]
        if statement.startswith("INSERT INTO state_addresses"):
            return self._stub(params)
        if statement.startswith("UPDATE state_addresses"):
            return self._update(statement, params)
        if statement.startswith("SELECT "):
            return self._listed(statement, params)
        raise AssertionError(f"unexpected SQL: {statement}")

    # -- helpers ------------------------------------------------------------
    @staticmethod
    def _key(workspace_id: Any, address: Any) -> tuple:
        return (str(workspace_id or ""), str(address or ""))

    def _columns_of(self, statement: str) -> tuple:
        projection = statement[len("SELECT ") : statement.index(" FROM ")]
        columns = []
        for chunk in projection.split(","):
            token = chunk.strip()
            lowered = token.lower()
            if " as " in lowered:
                token = token[lowered.index(" as ") + len(" as ") :]
            columns.append(token.rsplit(".", 1)[-1])
        return tuple(columns)

    def _listed(self, statement: str, params: Dict[str, Any]) -> List[Any]:
        columns = self._columns_of(statement)
        rows = sorted(self.rows.values(), key=lambda row: (row["workspace_id"], row["resource_address"]))
        for name in ("workspace_id", "project_id", "cloud_id", "cm_node"):
            wanted = params.get(name)
            if wanted:
                rows = [row for row in rows if str(row.get(name) or "") == str(wanted)]
        if params.get("address"):
            rows = [row for row in rows if row["resource_address"] == params["address"]]
        offset = int(params.get("offset") or 0)
        limit = int(params.get("limit") or 50)
        return [tuple(row.get(column) for column in columns) for row in rows[offset : offset + limit]]

    def _correlated(self, statement: str, params: Dict[str, Any]) -> List[Any]:
        columns = self._columns_of(statement)
        rows = []
        for event in self.events:
            if params.get("workspace_id") and event["workspace_id"] != params["workspace_id"]:
                continue
            if params.get("project_id") and event["project_id"] != params["project_id"]:
                continue
            if params.get("status") and event["status"] != params["status"]:
                continue
            address = self.rows.get(self._key(event["workspace_id"], event["resource_address"]))
            joined = dict(event)
            joined.update(
                {
                    "address_id": address["id"] if address else None,
                    "cloud_id": address["cloud_id"] if address else None,
                    "arn": address["arn"] if address else None,
                    "cm_node": address["cm_node"] if address else None,
                    "cm_node_source": address["cm_node_source"] if address else None,
                }
            )
            rows.append(tuple(joined.get(column) for column in columns))
        return rows

    def _summary(self, workspace_id: Any) -> tuple:
        rows = list(self.rows.values())
        if workspace_id:
            rows = [row for row in rows if row["workspace_id"] == str(workspace_id)]
        return (
            len(rows),
            sum(1 for row in rows if row.get("cloud_id")),
            sum(1 for row in rows if row.get("arn")),
            sum(1 for row in rows if row.get("cm_node")),
            sum(1 for row in rows if row.get("cm_node_source") == "manual"),
            min((row["last_seen"] for row in rows), default=None),
        )

    def _stub(self, params: Dict[str, Any]) -> List[Any]:
        key = self._key(params.get("workspace_id"), params.get("resource_address"))
        self.rows.setdefault(
            key,
            {
                "id": params.get("id"),
                "workspace_id": key[0],
                "project_id": params.get("project_id"),
                "resource_address": key[1],
                "resource_type": params.get("resource_type"),
                "cloud_id": params.get("cloud_id"),
                "arn": params.get("arn"),
                "cm_node": params.get("cm_node"),
                "cm_node_source": params.get("cm_node_source") or "derived",
                "details": params.get("details"),
                "first_seen": SEEN,
                "last_seen": SEEN,
                "created_at": SEEN,
                "updated_at": SEEN,
            },
        )
        return []

    def _update(self, statement: str, params: Dict[str, Any]) -> List[Any]:
        row = self.rows.get(self._key(params.get("workspace_id"), params.get("resource_address")))
        if row is None:
            return []
        if "SET cm_node = NULL" in statement:
            row["cm_node"] = None
            row["cm_node_source"] = "derived"
        elif "cm_node_source = 'manual'" in statement:
            row["cm_node"] = params.get("cm_node")
            row["cm_node_source"] = "manual"
        else:  # pragma: no cover - an unknown UPDATE must fail loudly
            raise AssertionError(f"unrecognized UPDATE: {statement}")
        row["details"] = params.get("details")
        row["updated_at"] = SEEN
        return []

    # -- seeding ------------------------------------------------------------
    def seed(self, workspace_id: str = "ws-alpha", **overrides: Any) -> Dict[str, Any]:
        row = {
            "id": "addr-1",
            "workspace_id": workspace_id,
            "project_id": "proj-alpha",
            "resource_address": "aws_instance.web[0]",
            "resource_type": "aws_instance",
            "cloud_id": "i-0abc",
            "arn": "arn:aws:ec2:eu-west-1:1:instance/i-0abc",
            "cm_node": "web-alpha",
            "cm_node_source": "derived",
            "details": json.dumps({"tags_name": "web-alpha"}),
            "first_seen": SEEN,
            "last_seen": SEEN,
            "created_at": SEEN,
            "updated_at": SEEN,
        }
        row.update(overrides)
        self.rows[self._key(row["workspace_id"], row["resource_address"])] = row
        return row

    def seed_event(self, resource_address: Optional[str] = "aws_instance.web[0]", **overrides: Any) -> Dict[str, Any]:
        event = {
            "id": "evt-1",
            "workspace_id": "ws-alpha",
            "project_id": "proj-alpha",
            "source": "tofu",
            "scan_id": "scan-1",
            "resource_address": resource_address,
            "action": "update",
            "severity": "medium",
            "status": "open",
            "detected_at": SEEN,
        }
        event.update(overrides)
        self.events.append(event)
        return event


# ---------------------------------------------------------------------------
# App + fixtures
# ---------------------------------------------------------------------------


def _build_app(adapter: Any, user: Optional[Dict[str, Any]] = None) -> FastAPI:
    app = FastAPI()
    app.include_router(addresses.router)
    app.dependency_overrides[verify_access_token] = lambda: dict(user or OPERATOR)
    app.dependency_overrides[addresses.get_addresses_adapter] = lambda: adapter
    return app


@pytest.fixture()
def adapter() -> FakeAddressApiAdapter:
    return FakeAddressApiAdapter()


@pytest.fixture()
def client(adapter: FakeAddressApiAdapter) -> TestClient:
    return TestClient(_build_app(adapter))


def _detail(response) -> Dict[str, Any]:
    detail = response.json()["detail"]
    return detail if isinstance(detail, dict) else {"message": str(detail)}


# ---------------------------------------------------------------------------
# Wiring
# ---------------------------------------------------------------------------


def test_routes_live_under_their_own_prefix(client):
    """/api/state owns GET /{session_id}; nesting here would be captured by it."""
    assert addresses.router.prefix == "/api/addresses"
    paths = {route.path for route in addresses.router.routes}
    assert "/api/addresses" in paths
    assert not any(path.startswith("/api/state") for path in paths)


# ---------------------------------------------------------------------------
# GET /api/addresses
# ---------------------------------------------------------------------------


def test_listing_returns_serialised_rows(client, adapter):
    adapter.seed()

    response = client.get("/api/addresses", params={"workspace_id": "ws-alpha"})

    assert response.status_code == 200
    body = response.json()
    assert body["returned"] == 1
    row = body["items"][0]
    assert row["resource_address"] == "aws_instance.web[0]"
    assert row["cloud_id"] == "i-0abc"
    assert row["cm_node"] == "web-alpha"
    assert row["details"] == {"tags_name": "web-alpha"}
    assert row["last_seen"].startswith("2026-03-01")


def test_listing_filters_bind_as_parameters_never_as_sql(client, adapter):
    adapter.seed()

    response = client.get(
        "/api/addresses",
        params={"workspace_id": "ws-alpha", "address": "aws_instance.web[0]", "cm_node": "web-alpha"},
    )

    assert response.status_code == 200
    statement = adapter.statements[-1]
    assert "ws-alpha" not in statement
    assert adapter.params[-1]["address"] == "aws_instance.web[0]"


def test_pagination_bounds_arrive_clamped(client, adapter):
    adapter.seed()

    client.get("/api/addresses", params={"limit": 5000, "offset": -1})

    assert adapter.params[-1]["limit"] == addresses.MAX_LIMIT
    assert adapter.params[-1]["offset"] == 0


def test_unsafe_workspace_filter_is_refused(client, adapter):
    response = client.get("/api/addresses", params={"workspace_id": "../../etc"})

    assert response.status_code == 422
    assert _detail(response)["code"] == "UNSAFE_WORKSPACE_ID"
    assert adapter.statements == []


# ---------------------------------------------------------------------------
# POST /api/addresses/refresh
# ---------------------------------------------------------------------------


def test_refresh_reports_what_it_did(client, adapter, tmp_path, monkeypatch):
    # The refresh leg discovers sandboxes AND resolves its own adapter (its
    # signature takes no adapter), so the double is installed there as well as
    # behind the router's injectable seam.
    monkeypatch.setattr(state_addresses_service, "_adapter", lambda: adapter)
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    workspace = tmp_path / "sess-alpha"
    workspace.mkdir()
    (workspace / "main.tf").write_text("resource \"aws_instance\" \"web\" {}\n", encoding="utf-8")
    (workspace / "terraform.tfstate").write_text(
        json.dumps(
            {
                "resources": [
                    {
                        "mode": "managed",
                        "type": "aws_instance",
                        "name": "web",
                        "instances": [{"index_key": 0, "attributes": {"id": "i-0abc"}}],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    response = client.post("/api/addresses/refresh", json={"session_id": "sess-alpha"})

    assert response.status_code == 200
    body = response.json()
    assert body["workspaces"] == 1
    assert body["addresses_upserted"] == 1
    assert body["errors"] == []
    assert "ON CONFLICT (workspace_id, resource_address)" in adapter.statements[-1]


def test_refresh_without_a_session_id_sweeps_whole_root(client, adapter, tmp_path, monkeypatch):
    monkeypatch.setattr(state_addresses_service, "_adapter", lambda: adapter)
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    for name in ("sess-one", "sess-two"):
        workspace = tmp_path / name
        workspace.mkdir()
        (workspace / "main.tf").write_text("# tf\n", encoding="utf-8")
        (workspace / "terraform.tfstate").write_text("{\"resources\": []}", encoding="utf-8")

    response = client.post("/api/addresses/refresh", json={})

    assert response.status_code == 200
    assert response.json()["workspaces"] == 2


def test_refresh_refuses_an_unsafe_session_id(client, adapter):
    response = client.post("/api/addresses/refresh", json={"session_id": "../escape"})

    assert response.status_code == 422
    assert _detail(response)["code"] == "UNSAFE_WORKSPACE_ID"
    assert adapter.statements == []


# ---------------------------------------------------------------------------
# PUT /api/addresses/cm-node
# ---------------------------------------------------------------------------


def test_manual_cm_node_put_stamps_the_token_holder(client, adapter):
    adapter.seed()

    response = client.put(
        "/api/addresses/cm-node",
        json={"workspace_id": "ws-alpha", "resource_address": "aws_instance.web[0]", "cm_node": "web-manual"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["cm_node"] == "web-manual"
    assert body["cm_node_source"] == "manual"
    assert body["details"]["manual_set_by"] == "uid-operator"
    assert body["details"]["tags_name"] == "web-alpha"  # evidence preserved


def test_manual_cm_node_put_creates_a_stub_for_an_unknown_address(client, adapter):
    response = client.put(
        "/api/addresses/cm-node",
        json={"workspace_id": "ws-alpha", "resource_address": "aws_instance.new[0]", "cm_node": "brand-new"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["cm_node"] == "brand-new"
    assert body["cloud_id"] is None and body["arn"] is None


def test_null_cm_node_releases_the_override(client, adapter):
    adapter.seed(cm_node="hand-made", cm_node_source="manual")

    response = client.put(
        "/api/addresses/cm-node",
        json={"workspace_id": "ws-alpha", "resource_address": "aws_instance.web[0]", "cm_node": None},
    )

    assert response.status_code == 200
    assert response.json()["cm_node_source"] == "derived"
    assert response.json()["cm_node"] is None


@pytest.mark.parametrize(
    "payload",
    [
        {"workspace_id": "", "resource_address": "aws_instance.web[0]", "cm_node": "x"},
        {"workspace_id": "ws-alpha", "resource_address": "   ", "cm_node": "x"},
    ],
)
def test_incomplete_identity_is_a_structured_422(client, adapter, payload):
    response = client.put("/api/addresses/cm-node", json=payload)

    assert response.status_code == 422
    detail = _detail(response)
    assert detail["error"] == "VALIDATION_ERROR"
    assert detail["missing"]


def test_manual_cm_node_put_refuses_an_unsafe_workspace(client, adapter):
    response = client.put(
        "/api/addresses/cm-node",
        json={"workspace_id": "bad/name", "resource_address": "aws_instance.web[0]", "cm_node": "x"},
    )

    assert response.status_code == 422
    assert _detail(response)["code"] == "UNSAFE_WORKSPACE_ID"


# ---------------------------------------------------------------------------
# GET /api/addresses/drift-correlation
# ---------------------------------------------------------------------------


def test_correlation_shapes_each_row_with_its_identity(client, adapter):
    adapter.seed()
    adapter.seed_event("aws_instance.web[0]")
    adapter.seed_event("aws_instance.gone[0]", id="evt-2")
    adapter.seed_event(None, id="evt-3")  # aggregate event: no address at all

    response = client.get("/api/addresses/drift-correlation", params={"workspace_id": "ws-alpha"})

    assert response.status_code == 200
    rows = {row["resource_address"]: row for row in response.json()["items"]}
    assert rows["aws_instance.web[0]"]["correlated"] is True
    assert rows["aws_instance.web[0]"]["arn"].startswith("arn:aws:ec2:")
    assert rows["aws_instance.web[0]"]["cm_node"] == "web-alpha"
    assert rows["aws_instance.gone[0]"]["correlated"] is False
    assert rows[None]["correlated"] is False


def test_unknown_drift_status_is_a_structured_422(client, adapter):
    response = client.get("/api/addresses/drift-correlation", params={"status": "exploded"})

    assert response.status_code == 422
    detail = _detail(response)
    assert detail["code"] == "INVALID_STATUS"
    assert "open" in detail["known_values"]
    assert adapter.statements == []


def test_known_drift_statuses_are_accepted(client, adapter):
    adapter.seed_event(status="acknowledged")

    response = client.get("/api/addresses/drift-correlation", params={"status": "acknowledged"})

    assert response.status_code == 200
    assert response.json()["returned"] == 1


# ---------------------------------------------------------------------------
# GET /api/addresses/summary
# ---------------------------------------------------------------------------


def test_summary_reports_coverage_counters(client, adapter):
    adapter.seed()
    adapter.seed(id="addr-2", resource_address="aws_instance.b[0]", cloud_id=None, arn=None, cm_node=None)

    response = client.get("/api/addresses/summary", params={"workspace_id": "ws-alpha"})

    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert body["with_cloud_id"] == 1
    assert body["with_arn"] == 1
    assert body["with_cm_node"] == 1
    assert body["manual_overrides"] == 0
    assert body["oldest_last_seen"]


# ---------------------------------------------------------------------------
# Authorization / degradation
# ---------------------------------------------------------------------------


ROUTES = (
    ("get", "/api/addresses", {}),
    ("post", "/api/addresses/refresh", {"json": {}}),
    (
        "put",
        "/api/addresses/cm-node",
        {"json": {"workspace_id": "ws-alpha", "resource_address": "aws_instance.web[0]", "cm_node": "x"}},
    ),
    ("get", "/api/addresses/drift-correlation", {}),
    ("get", "/api/addresses/summary", {}),
)


class BrokenAdapter:
    """The store exists but is angry - a missing table, a dead connection."""

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        raise RuntimeError('relation "state_addresses" does not exist')

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        raise RuntimeError('relation "state_addresses" does not exist')


READ_ROUTES = (
    ("get", "/api/addresses", {}),
    ("get", "/api/addresses/drift-correlation", {}),
    ("get", "/api/addresses/summary", {}),
)


@pytest.mark.parametrize(("method", "path", "kwargs"), READ_ROUTES)
def test_an_unreadable_store_is_a_coded_500_not_a_traceback(method, path, kwargs):
    """Deployment problems surface; they are never disguised as empty results."""
    client = TestClient(_build_app(BrokenAdapter()))

    response = getattr(client, method)(path, **kwargs)

    assert response.status_code == 500
    assert _detail(response)["code"] == "ADDRESSES_QUERY_FAILED"


def test_a_failed_cm_node_write_is_reported_honestly():
    client = TestClient(_build_app(BrokenAdapter()))

    response = client.put(
        "/api/addresses/cm-node",
        json={"workspace_id": "ws-alpha", "resource_address": "aws_instance.web[0]", "cm_node": "x"},
    )

    assert response.status_code == 500
    assert _detail(response)["code"] == "ADDRESS_UPDATE_FAILED"


def test_a_refresh_that_could_not_reach_the_store_refuses_with_503(client, monkeypatch):
    """The service resolves its own adapter; disagreement must still be a 503."""
    monkeypatch.setattr(state_addresses_service, "_adapter", lambda: None)

    response = client.post("/api/addresses/refresh", json={})

    assert response.status_code == 503
    assert _detail(response)["code"] == "DATABASE_UNAVAILABLE"


def test_a_row_level_database_fault_is_reported_INSIDE_the_refresh_result(
    client, tmp_path, monkeypatch
):
    """One poisoned sandbox is a reported error, not a failed request."""
    monkeypatch.setattr(state_addresses_service, "_adapter", lambda: BrokenAdapter())
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    workspace = tmp_path / "sess-alpha"
    workspace.mkdir()
    (workspace / "main.tf").write_text("# tf\n", encoding="utf-8")
    (workspace / "terraform.tfstate").write_text(
        '{"resources": [{"mode": "managed", "type": "aws_instance", "name": "web",'
        ' "instances": [{"attributes": {"id": "i-1"}}]}]}',
        encoding="utf-8",
    )

    response = client.post("/api/addresses/refresh", json={})

    assert response.status_code == 200
    body = response.json()
    assert body["workspaces"] == 1
    assert body["addresses_upserted"] == 0
    assert body["errors"][0]["workspace_id"] == "sess-alpha"


def test_a_catastrophic_refresh_fault_is_a_coded_500(client, monkeypatch):
    async def explode(**kwargs: Any) -> Dict[str, Any]:
        raise RuntimeError("workspace root exploded")

    monkeypatch.setattr(addresses, "refresh_workspace_mappings", explode)

    response = client.post("/api/addresses/refresh", json={})

    assert response.status_code == 500
    assert _detail(response)["code"] == "ADDRESS_REFRESH_FAILED"


@pytest.mark.parametrize(("method", "path", "kwargs"), ROUTES)
def test_every_route_refuses_without_a_database(method, path, kwargs):
    """503, never an empty success: absence of a store is not absence of drift."""
    client = TestClient(_build_app(None))

    response = getattr(client, method)(path, **kwargs)

    assert response.status_code == 503
    detail = _detail(response)
    assert detail["error"] == "DATABASE_UNAVAILABLE"
    assert detail["code"] == "DATABASE_UNAVAILABLE"


def test_row_as_dict_reads_sqlalchemy_row_shape():
    """T14 (kanban t_c9685858): inventory reads off live Rows must not go blank."""
    from _row_shape_fakes import _Row

    record = state_addresses_service._row_as_dict(
        _Row({"address": "aws_s3_bucket.web", "status": "mapped"}), ("address", "status")
    )
    assert record == {"address": "aws_s3_bucket.web", "status": "mapped"}
