# SPDX-License-Identifier: MPL-2.0
"""F7.1 monitoring-schedules API - router tests with no DB, no docker, no network.

Strategy cloned from ``tests/unit/test_cm_api.py``: build a MINIMAL FastAPI app
containing only :mod:`routers.monitoring`, then neutralise the two seams it has:

  * authentication - ``app.dependency_overrides[verify_access_token]`` returns a
    canned user, so no Keycloak/JWT machinery enters a unit test;
  * the DB adapter - ``app.dependency_overrides[monitoring.get_monitoring_adapter]``
    decides whether the process "has" a database. ``None`` exercises the honest
    503 paths; :class:`FakeMonitoringAdapter` exercises persistence and records
    every statement + parameter pair so the upsert path is asserted, not guessed.

The fake speaks POSITIONAL tuples (what a cursor hands back) and stores JSON
columns as TEXT, which is the harder of the two shapes and therefore the one
worth exercising: it proves ``_as_mapping`` earns its keep.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_monitoring_api.py -q
"""

import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import routers.monitoring as monitoring  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402

OWNER = {"uid": "uid-owner", "email": "owner@example.com", "role": "owner"}
ADMIN = {"uid": "uid-admin", "email": "admin@example.com", "role": "admin"}
VIEWER = {"uid": "uid-viewer", "email": "viewer@example.com", "role": "viewer"}

PROJECT = "proj-1"
BASE_TIME = datetime(2026, 3, 1, 12, 0, 0)

SCHEDULE_COLUMNS = (
    "id",
    "project_id",
    "cadence_hours",
    "jitter_minutes",
    "layers_enabled",
    "cm_adapters",
    "enabled",
    "created_at",
    "updated_at",
)


# ---------------------------------------------------------------------------
# Double
# ---------------------------------------------------------------------------


class FakeMonitoringAdapter:
    """Just enough SQL for ``monitoring_schedules`` (+ the two RBAC probes).

    Statements are matched by prefix and every call is recorded, so a test can
    prove WHICH branch of the upsert ran and with what parameters. Unexpected SQL
    raises instead of returning something convenient: a router that grew a third
    query must fail loudly here rather than pass vacuously.
    """

    def __init__(
        self,
        *,
        owner_uid: Optional[str] = OWNER["uid"],
        roster: Optional[List[Dict[str, Any]]] = None,
        fail_write: Optional[Exception] = None,
    ) -> None:
        self.owner_uid = owner_uid
        self.roster = roster
        self.fail_write = fail_write
        self.schedules: Dict[str, Dict[str, Any]] = {}
        self.calls: List[Dict[str, Any]] = []
        self._clock = BASE_TIME

    # -- authorisation probes used by _require_monitoring_manager ------------
    async def get_project(self, uid: str, project_id: str) -> Optional[Dict[str, Any]]:
        if self.owner_uid and uid == self.owner_uid:
            return {"id": project_id, "owner": uid}
        return None

    async def list_team_members(self, uid: str, project_id: str) -> List[Dict[str, Any]]:
        if self.roster is None:
            return [{"user_id": "uid-somebody-else", "role": "viewer", "email": "x@example.com"}]
        return list(self.roster)

    # -- driver surface ------------------------------------------------------
    def _tick(self) -> datetime:
        self._clock += timedelta(minutes=1)
        return self._clock

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        self.calls.append({"sql": statement, "params": dict(params)})

        if statement.startswith("SELECT id, project_id, cadence_hours"):
            row = self.schedules.get(params["project_id"])
            return [] if row is None else [self._tuple(row)]

        if statement.startswith("UPDATE monitoring_schedules SET"):
            if self.fail_write is not None:
                raise self.fail_write
            row = self.schedules.get(params["project_id"])
            if row is None:
                return []
            row.update(
                {
                    "cadence_hours": params["cadence_hours"],
                    "jitter_minutes": params["jitter_minutes"],
                    "layers_enabled": params["layers_enabled"],
                    "cm_adapters": params["cm_adapters"],
                    "enabled": params["enabled"],
                    "updated_at": self._tick(),
                }
            )
            return []

        if statement.startswith("INSERT INTO monitoring_schedules"):
            if self.fail_write is not None:
                raise self.fail_write
            row = {
                "id": params["id"],
                "project_id": params["project_id"],
                "cadence_hours": params["cadence_hours"],
                "jitter_minutes": params["jitter_minutes"],
                "layers_enabled": params["layers_enabled"],
                "cm_adapters": params["cm_adapters"],
                "enabled": params["enabled"],
                "created_at": params["created_at"],
                "updated_at": params["updated_at"],
            }
            self.schedules[row["project_id"]] = row
            return [self._tuple(row)]

        raise AssertionError(f"unexpected SQL: {statement}")

    def _tuple(self, row: Dict[str, Any]) -> tuple:
        return tuple(row[column] for column in SCHEDULE_COLUMNS)

    # -- inspection helpers --------------------------------------------------
    def statements(self) -> List[str]:
        return [call["sql"] for call in self.calls]

    def params_for(self, prefix: str) -> Dict[str, Any]:
        for call in self.calls:
            if call["sql"].startswith(prefix):
                return call["params"]
        raise AssertionError(f"no statement starting with {prefix!r} was issued")

    def seed_schedule(
        self,
        *,
        project_id: str = PROJECT,
        cadence_hours: float = 48,
        jitter_minutes: int = 5,
        layers_enabled: Any = '{"layer_a": true, "layer_b": false, "cm": false}',
        cm_adapters: Any = "{}",
        enabled: Any = True,
    ) -> Dict[str, Any]:
        """Plant a row WITHOUT going through HTTP (JSON columns stay TEXT)."""
        row = {
            "id": f"id-{project_id}",
            "project_id": project_id,
            "cadence_hours": cadence_hours,
            "jitter_minutes": jitter_minutes,
            "layers_enabled": layers_enabled,
            "cm_adapters": cm_adapters,
            "enabled": enabled,
            "created_at": BASE_TIME,
            "updated_at": BASE_TIME,
        }
        self.schedules[project_id] = row
        return row


def _build_app(adapter: Any, user: Optional[Dict[str, Any]] = None) -> FastAPI:
    app = FastAPI()
    app.include_router(monitoring.router)
    app.dependency_overrides[verify_access_token] = lambda: dict(user or OWNER)
    app.dependency_overrides[monitoring.get_monitoring_adapter] = lambda: adapter
    return app


@pytest.fixture()
def adapter() -> FakeMonitoringAdapter:
    return FakeMonitoringAdapter()


@pytest.fixture()
def client(adapter: FakeMonitoringAdapter) -> TestClient:
    return TestClient(_build_app(adapter))


# ---------------------------------------------------------------------------
# GET /api/monitoring/schedules
# ---------------------------------------------------------------------------


def test_get_without_adapter_is_honest_503():
    """Rule 1: no store => no opinion, and certainly no invented defaults."""
    client = TestClient(_build_app(None))

    response = client.get("/api/monitoring/schedules", params={"project": PROJECT})

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "DATABASE_UNAVAILABLE"


def test_get_requires_the_project_parameter(adapter: FakeMonitoringAdapter):
    client = TestClient(_build_app(adapter))

    response = client.get("/api/monitoring/schedules")

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "PROJECT_REQUIRED"


def test_get_unconfigured_project_answers_effective_defaults(client: TestClient):
    """Absence of a row is a POSTURE (daily, +-30min, Layer A), not a 404."""
    response = client.get("/api/monitoring/schedules", params={"project": PROJECT})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {
        "project_id": PROJECT,
        "configured": False,
        "cadence_hours": 24,
        "jitter_minutes": 30,
        "layers_enabled": {"layer_a": True, "layer_b": False, "cm": False},
        "cm_adapters": {},
        "enabled": True,
        "updated_at": None,
    }


def test_get_existing_row_parses_json_string_columns(client: TestClient, adapter: FakeMonitoringAdapter):
    """Drivers disagree about JSON decoding; the router must not care."""
    adapter.seed_schedule(
        cadence_hours=6,
        jitter_minutes=15,
        layers_enabled='{"layer_a": true, "layer_b": true, "cm": false}',
        cm_adapters='{"ansible": true}',
        enabled=False,
    )

    response = client.get("/api/monitoring/schedules", params={"project": PROJECT})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["configured"] is True
    assert body["cadence_hours"] == 6
    assert body["jitter_minutes"] == 15
    assert body["layers_enabled"] == {"layer_a": True, "layer_b": True, "cm": False}
    assert body["cm_adapters"] == {"ansible": True}
    assert body["enabled"] is False
    assert body["updated_at"].startswith("2026-03-01T12:00:00")


def test_get_accepts_already_decoded_json_cells(client: TestClient, adapter: FakeMonitoringAdapter):
    """The OTHER driver opinion: JSONB arriving as a real dict."""
    adapter.seed_schedule(
        layers_enabled={"layer_a": True, "layer_b": False, "cm": True},
        cm_adapters={"puppet": True},
    )

    body = client.get("/api/monitoring/schedules", params={"project": PROJECT}).json()

    assert body["layers_enabled"] == {"layer_a": True, "layer_b": False, "cm": True}
    assert body["cm_adapters"] == {"puppet": True}


# ---------------------------------------------------------------------------
# PUT /api/monitoring/schedules
# ---------------------------------------------------------------------------


def test_put_as_owner_updates_an_existing_schedule(client: TestClient, adapter: FakeMonitoringAdapter):
    adapter.seed_schedule()

    response = client.put(
        "/api/monitoring/schedules",
        params={"project": PROJECT},
        json={"cadence_hours": 12, "jitter_minutes": 45, "enabled": False},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["configured"] is True
    assert body["cadence_hours"] == 12
    assert body["jitter_minutes"] == 45
    assert body["enabled"] is False
    # Untouched fields KEEP their stored values (partial-update semantics).
    assert body["layers_enabled"] == {"layer_a": True, "layer_b": False, "cm": False}
    assert body["cm_adapters"] == {}

    assert any(call["sql"].startswith("UPDATE monitoring_schedules") for call in adapter.calls)
    params = adapter.params_for("UPDATE monitoring_schedules")
    assert params["project_id"] == PROJECT
    assert params["cadence_hours"] == 12
    assert params["jitter_minutes"] == 45
    assert params["enabled"] is False


def test_put_as_admin_on_the_roster_may_write():
    """Ownership is one door; delegated admin on the roster is the other."""
    adapter = FakeMonitoringAdapter(owner_uid=None, roster=[dict(ADMIN)])
    client = TestClient(_build_app(adapter, ADMIN))

    response = client.put(
        "/api/monitoring/schedules",
        params={"project": PROJECT},
        json={"cadence_hours": 1},
    )

    assert response.status_code == 200, response.text
    assert adapter.params_for("INSERT INTO monitoring_schedules")["cadence_hours"] == 1


def test_put_inserts_when_no_row_exists_yet(client: TestClient, adapter: FakeMonitoringAdapter):
    response = client.put(
        "/api/monitoring/schedules",
        params={"project": PROJECT},
        json={
            "cadence_hours": 4,
            "jitter_minutes": 10,
            "layers_enabled": {"layer_a": True},
            "cm_adapters": {"chef": True},
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["configured"] is True
    assert body["cadence_hours"] == 4
    assert body["layers_enabled"] == {"layer_a": True}
    assert body["cm_adapters"] == {"chef": True}

    params = adapter.params_for("INSERT INTO monitoring_schedules")
    assert len(params["id"]) == 32  # uuid4().hex
    assert params["created_at"] == params["updated_at"]
    assert isinstance(params["created_at"], datetime)
    # JSON bags travel as TEXT; ::jsonb casts happen in SQL, not here.
    assert params["layers_enabled"] == '{"layer_a": true}'
    assert params["cm_adapters"] == '{"chef": true}'


def test_put_preserves_current_values_for_omitted_fields(
    client: TestClient, adapter: FakeMonitoringAdapter
):
    """Flipping ONE switch must not rewind a tuned cadence to the pydantic default."""
    adapter.seed_schedule(cadence_hours=168, jitter_minutes=120)

    response = client.put(
        "/api/monitoring/schedules",
        params={"project": PROJECT},
        json={"enabled": False},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["cadence_hours"] == 168
    assert body["jitter_minutes"] == 120
    assert body["enabled"] is False


def test_put_as_viewer_is_denied(adapter: FakeMonitoringAdapter):
    """Membership decides the role; the token's own "role" claim proves nothing."""
    adapter.roster = [{"user_id": "uid-somebody-else", "role": "owner", "email": "o@example.com"}]
    client = TestClient(_build_app(adapter, VIEWER))

    response = client.put(
        "/api/monitoring/schedules",
        params={"project": PROJECT},
        json={"cadence_hours": 2},
    )

    assert response.status_code == 403, response.text
    assert response.json()["detail"]["code"] == "MONITORING_MANAGER_REQUIRED"
    # Denied callers must not reach the database for a write at all.
    assert not [call for call in adapter.calls if call["sql"].startswith(("UPDATE", "INSERT"))]


def test_put_without_adapter_never_fakes_success():
    client = TestClient(_build_app(None))

    response = client.put(
        "/api/monitoring/schedules",
        params={"project": PROJECT},
        json={"cadence_hours": 24},
    )

    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "DATABASE_UNAVAILABLE"


@pytest.mark.parametrize("cadence", [0, 200, -1, 0.16])
def test_put_rejects_out_of_range_cadence(client: TestClient, cadence):
    # 0.16 h < 1/6 h: BELOW the ten-minute floor migration 052 opened. Pydantic
    # must refuse it here rather than let the CHECK reject it ten ms later.
    response = client.put(
        "/api/monitoring/schedules",
        params={"project": PROJECT},
        json={"cadence_hours": cadence},
    )

    assert response.status_code == 422, response.text


@pytest.mark.parametrize("jitter", [-1, 121])
def test_put_rejects_out_of_range_jitter(client: TestClient, jitter: int):
    response = client.put(
        "/api/monitoring/schedules",
        params={"project": PROJECT},
        json={"jitter_minutes": jitter},
    )

    assert response.status_code == 422, response.text


def test_put_rejects_unknown_detection_layer(client: TestClient):
    response = client.put(
        "/api/monitoring/schedules",
        params={"project": PROJECT},
        json={"layers_enabled": {"layer_z": True}},
    )

    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "UNKNOWN_LAYER"
    assert "layer_z" in detail["message"]


def test_put_rejects_unknown_configuration_management_adapter(client: TestClient):
    response = client.put(
        "/api/monitoring/schedules",
        params={"project": PROJECT},
        json={"cm_adapters": {"terraform": True}},
    )

    assert response.status_code == 422, response.text
    assert response.json()["detail"]["code"] == "UNKNOWN_CM_ADAPTER"


def test_put_rejects_non_boolean_flags(client: TestClient):
    """A setting stored as a truthy string is a bug that surfaces much later."""
    response = client.put(
        "/api/monitoring/schedules",
        params={"project": PROJECT},
        json={"layers_enabled": {"layer_a": "yes"}},
    )

    assert response.status_code == 422, response.text


def test_put_reports_persist_failures_as_500(adapter: FakeMonitoringAdapter):
    adapter.seed_schedule()
    adapter.fail_write = RuntimeError("connection terminated unexpectedly")
    client = TestClient(_build_app(adapter))

    response = client.put(
        "/api/monitoring/schedules",
        params={"project": PROJECT},
        json={"cadence_hours": 8},
    )

    assert response.status_code == 500, response.text
    assert response.json()["detail"]["code"] == "MONITORING_PERSIST_FAILED"


def test_router_mounts_under_the_documented_prefix():
    """The beat and the dashboard both address this path; renaming it is breaking."""
    routes = {(route.path, method) for route in monitoring.router.routes for method in route.methods}

    assert ("/api/monitoring/schedules", "GET") in routes
    assert ("/api/monitoring/schedules", "PUT") in routes
    assert monitoring.MANAGER_ROLES == ("owner", "admin")


# ---------------------------------------------------------------------------
# Fractional cadences (kanban T3: floor 1h -> 10 minutes, migration 052)
# ---------------------------------------------------------------------------


def test_put_accepts_a_fractional_cadence_and_echoes_it_back(
    client: TestClient, adapter: FakeMonitoringAdapter
):
    adapter.seed_schedule(cadence_hours=24)

    response = client.put(
        "/api/monitoring/schedules",
        params={"project": PROJECT},
        json={"cadence_hours": 0.1667},
    )

    assert response.status_code == 200, response.text
    stored = adapter.params_for("UPDATE monitoring_schedules")["cadence_hours"]
    assert isinstance(stored, float)
    assert stored == pytest.approx(0.1667)
    body = response.json()
    assert body["cadence_hours"] == pytest.approx(0.1667)
    # The reply describes STORAGE: a re-read returns the same float.
    echoed = client.get("/api/monitoring/schedules", params={"project": PROJECT}).json()
    assert echoed["cadence_hours"] == pytest.approx(0.1667)


def test_put_accepts_exactly_ten_minutes(client: TestClient, adapter: FakeMonitoringAdapter):
    """The two fuses agree bit-for-bit at 1/6: pydantic ge= AND the DB CHECK."""
    response = client.put(
        "/api/monitoring/schedules",
        params={"project": PROJECT},
        json={"cadence_hours": 1 / 6},
    )

    assert response.status_code == 200, response.text
    stored = adapter.params_for("INSERT INTO monitoring_schedules")["cadence_hours"]
    assert stored == 1 / 6
    assert response.json()["cadence_hours"] == 1 / 6


def test_put_cadence_is_a_json_number_not_a_string(client: TestClient):
    response = client.put(
        "/api/monitoring/schedules",
        params={"project": PROJECT},
        json={"cadence_hours": 12},
    )

    assert response.status_code == 200, response.text
    # Float on the wire (T5 types it as number): 12 comes back as 12.0.
    assert isinstance(response.json()["cadence_hours"], (int, float))


def test_partial_update_keeps_a_fractional_cadence(
    client: TestClient, adapter: FakeMonitoringAdapter
):
    """Omitted cadence must NOT rewind a tuned ten-minute posture."""
    adapter.seed_schedule(cadence_hours=1 / 6, jitter_minutes=5)

    response = client.put(
        "/api/monitoring/schedules",
        params={"project": PROJECT},
        json={"enabled": False},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["cadence_hours"] == 1 / 6
    assert body["enabled"] is False


def test_row_as_dict_reads_sqlalchemy_row_shape():
    """T14 (kanban t_c9685858): monitoring schedule views must read Row-backed rows."""
    from _row_shape_fakes import _Row

    record = monitoring._row_as_dict(_Row({"id": "sched-1", "cadence_hours": 6}))
    assert record["id"] == "sched-1"
    assert record["cadence_hours"] == 6
