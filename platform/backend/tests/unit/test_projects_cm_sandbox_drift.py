# SPDX-License-Identifier: MPL-2.0
"""CM sandbox/drift fields on Project — ORM (Table) + Pydantic schema side.

Kanban card t_1f1c627a. Migration 057
(migrations/versions/057_cm_sandbox_drift_columns.py) owns the DATABASE side
of the five new ``projects`` columns (cm_sim_enabled, cm_sim_profile,
cm_drift_enabled, cm_drift_interval_minutes, cm_drift_channels); this file
pins the ORM/schema side so the two never drift apart: schema validation
(vocabulary Literal + ge=1 cadence floor), router round-trip through the
MOUNTED router with exclude_unset semantics, the adapter's column set and
defaults, and a no-database SQLite round-trip of the REAL table definition.
Patterns follow tests/unit/test_projects_deployment_mode.py (FakeProjectsDb +
both auth seams).
"""

import sys
import types
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routers.projects as projects_mod
from middleware.validation import ProjectCreate, ProjectUpdate

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))


class FakeProjectsDb:
    """In-memory adapter stub mirroring production row shape (snake_case, no
    ownerId — the P0.6 wire shape). Seeds one project without any cm_* keys."""

    def __init__(self) -> None:
        self.projects: dict[str, dict[str, Any]] = {
            "p1": {
                "id": "p1",
                "name": "proj-one",
                "user_id": "uid-alice",
                "deployment_mode": "aws",
            },
        }
        self.writes: list[dict[str, Any]] = []
        self._next = 1

    async def list_projects(self, user_id: str) -> list[dict[str, Any]]:
        return [p for p in self.projects.values() if p.get("user_id") == user_id]

    async def create_project(self, user_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.writes.append(dict(payload))
        row = {"id": f"new-{self._next}", "user_id": user_id, "status": "active"}
        row.update({k: v for k, v in payload.items() if v is not None})
        row.setdefault("cm_sim_enabled", False)  # DB defaults (migration 057)
        row.setdefault("cm_sim_profile", "container-native")
        row.setdefault("cm_drift_enabled", False)
        row.setdefault("cm_drift_interval_minutes", 1440)
        row.setdefault("cm_drift_channels", ["in-app"])
        self._next += 1
        self.projects[row["id"]] = row
        return dict(row)

    async def create_team_member(self, user_id: str, project_id: str, member: dict[str, Any]) -> None:
        return None

    async def get_project(self, user_id: str, project_id: str) -> dict[str, Any] | None:
        row = self.projects.get(project_id)
        return dict(row) if row else None

    async def get_project_team_members(self, project_id: str) -> list[dict[str, Any]]:
        return []  # ownership passes via user_id on the seeded row

    async def update_project(self, user_id: str, project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.writes.append(dict(payload))
        self.projects[project_id].update(payload)
        return dict(self.projects[project_id])


ALICE = {"uid": "uid-alice", "role": "admin", "email": "alice@example.com"}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, FakeProjectsDb]:
    from middleware.auth_middleware import verify_token

    fake_db = FakeProjectsDb()

    async def fake_verify_access_token(request):  # called directly by handlers
        return dict(ALICE)

    app = FastAPI()
    app.include_router(projects_mod.router)
    # Ability floor seam (require_ability resolves through verify_token)...
    app.dependency_overrides[verify_token] = lambda: dict(ALICE)
    # ...and the direct-call seam the handlers actually use.
    monkeypatch.setattr(projects_mod, "verify_access_token", fake_verify_access_token)
    monkeypatch.setattr(projects_mod, "db_provider", types.SimpleNamespace(adapter=fake_db))
    return TestClient(app, raise_server_exceptions=False), fake_db


# --- schema validation (422 boundary) ---------------------------------------

def test_project_models_accept_the_three_sandbox_profiles() -> None:
    for profile in ("container-native", "tfstate-mirror", "plan-only"):
        assert ProjectCreate(name="x", cm_sim_profile=profile).cm_sim_profile == profile
        assert ProjectUpdate(cm_sim_profile=profile).cm_sim_profile == profile


def test_invalid_profile_rejected_at_router_with_house_422(client) -> None:
    # The schema layer is deliberately permissive (no Literal pins): rejection
    # happens in routers.projects.validate_cm_settings so the API emits the
    # house-shaped structured 422 ({error, message, code}) instead of a bare
    # pydantic error body. Underscore spelling is NOT normalised away - only
    # case and surrounding whitespace are.
    http, _db = client
    resp = http.put("/api/projects/p1", json={"cm_sim_profile": "container_native"})
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["code"] == "UNSUPPORTED_CM_SIM_PROFILE"
    assert detail["error"] == "VALIDATION_ERROR"
    assert "container-native" in detail["message"]


def test_create_defaults() -> None:
    body = ProjectCreate(name="x")
    assert body.cm_sim_enabled is False
    assert body.cm_drift_enabled is False
    assert body.cm_sim_profile is None
    assert body.cm_drift_interval_minutes is None
    assert body.cm_drift_channels is None


def test_interval_guard_at_router_with_house_422(client) -> None:
    # Cadence bounds are enforced structurally in the router (structured 422),
    # not by pydantic ge/le pins: 0, negatives and anything above the 7-day
    # ceiling (10080) are rejected. NOTE: a JSON boolean cannot reach the
    # validator as a bool - pydantic v2 coerces true/false to 1/0 at the schema
    # layer - so True is refused here only via the min-bound (0), not the
    # isinstance guard; the pure-function tests in test_project_cm_settings.py
    # pin the bool rejection directly.
    http, _db = client
    for bad in (0, -5, 10081):
        resp = http.put("/api/projects/p1", json={"cm_drift_interval_minutes": bad})
        assert resp.status_code == 422, f"interval {bad!r} should be rejected"
        detail = resp.json()["detail"]
        assert detail["code"] == "INVALID_CM_DRIFT_INTERVAL"
        assert detail["min_minutes"] == 1
        assert detail["max_minutes"] == 10080


# --- router round-trip -------------------------------------------------------

def test_put_round_trips_all_five_cm_fields(client) -> None:
    http, db = client
    payload = {
        "cm_sim_enabled": True,
        "cm_sim_profile": "tfstate-mirror",
        "cm_drift_enabled": True,
        "cm_drift_interval_minutes": 30,
        "cm_drift_channels": ["email", "slack"],
    }
    resp = http.put("/api/projects/p1", json=payload)
    assert resp.status_code == 200
    project = resp.json()["project"]
    for key, value in payload.items():
        assert project[key] == value
    fetched = http.get("/api/projects/p1")
    assert fetched.status_code == 200
    for key, value in payload.items():
        assert fetched.json()["project"][key] == value
    assert any(w.get("cm_sim_profile") == "tfstate-mirror" for w in db.writes)


def test_put_rename_does_not_clobber_cm_fields(client) -> None:
    # exclude_unset: a rename must not reset any cm_* choice.
    http, db = client
    resp = http.put("/api/projects/p1", json={"name": "renamed"})
    assert resp.status_code == 200
    cm_keys = {
        "cm_sim_enabled",
        "cm_sim_profile",
        "cm_drift_enabled",
        "cm_drift_interval_minutes",
        "cm_drift_channels",
    }
    assert all(not (cm_keys & set(w)) for w in db.writes)


def test_post_passes_cm_fields_through(client) -> None:
    http, db = client
    resp = http.post(
        "/api/projects",
        json={
            "name": "sim-project",
            "cm_sim_enabled": True,
            "cm_sim_profile": "plan-only",
            "cm_drift_enabled": True,
            "cm_drift_interval_minutes": 60,
            "cm_drift_channels": ["email"],
        },
    )
    assert resp.status_code == 200
    project = resp.json()["project"]
    assert project["cm_sim_enabled"] is True
    assert project["cm_sim_profile"] == "plan-only"
    assert project["cm_drift_enabled"] is True
    assert project["cm_drift_interval_minutes"] == 60
    assert project["cm_drift_channels"] == ["email"]
    written = db.writes[-1]
    assert written["cm_sim_enabled"] is True
    assert written["cm_sim_profile"] == "plan-only"
    assert written["cm_drift_enabled"] is True
    assert written["cm_drift_interval_minutes"] == 60
    assert written["cm_drift_channels"] == ["email"]


def test_bad_values_are_422_before_any_write(client) -> None:
    http, db = client
    bad_post = http.post(
        "/api/projects", json={"name": "x", "cm_sim_profile": "container_native"}
    )
    assert bad_post.status_code == 422
    bad_put = http.put("/api/projects/p1", json={"cm_drift_interval_minutes": 0})
    assert bad_put.status_code == 422
    assert db.writes == []  # refused before any handler ran


# --- adapter columns ----------------------------------------------------------

def test_adapter_projects_table_has_the_five_columns_and_defaults() -> None:
    from db.adapters.postgres_adapter import postgres_adapter

    cols = postgres_adapter.projects_table.columns
    for name in (
        "cm_sim_enabled",
        "cm_sim_profile",
        "cm_drift_enabled",
        "cm_drift_interval_minutes",
        "cm_drift_channels",
    ):
        assert name in cols
    assert cols["cm_sim_enabled"].default.arg is False
    assert cols["cm_drift_enabled"].default.arg is False
    assert cols["cm_drift_interval_minutes"].default.arg == 1440
    # NOTE: SQLAlchemy 2.0 wraps a zero-arg default callable in a ctx-taking
    # shim (functools.wraps hides the shim's parameter), so invoke arg with an
    # explicit None context rather than bare arg().
    assert cols["cm_drift_channels"].default.arg(None) == ["in-app"]
    assert cols["cm_sim_profile"].nullable is True
    assert cols["cm_sim_profile"].default is None


# --- ORM round-trip on SQLite (no database required) --------------------------

def test_orm_round_trip_materializes_documented_defaults() -> None:
    from sqlalchemy import MetaData, create_engine, insert, select

    from db.adapters.postgres_adapter import postgres_adapter

    meta = MetaData()
    table = postgres_adapter.projects_table.to_metadata(meta)
    engine = create_engine("sqlite:///:memory:")
    meta.create_all(engine)

    with engine.begin() as conn:
        # Row WITHOUT any cm_* keys: the documented defaults must materialize.
        conn.execute(
            insert(table).values(id="p-def", user_id="uid-alice", name="defaults-row")
        )
        row = conn.execute(select(table).where(table.c.id == "p-def")).one()
        assert row.cm_sim_enabled is False
        assert row.cm_sim_profile is None
        assert row.cm_drift_enabled is False
        assert row.cm_drift_interval_minutes == 1440
        assert row.cm_drift_channels == ["in-app"]

        # Explicit non-default values must round-trip exactly (incl. the JSON list).
        conn.execute(
            insert(table).values(
                id="p-explicit",
                user_id="uid-alice",
                name="explicit-row",
                cm_sim_enabled=True,
                cm_sim_profile="tfstate-mirror",
                cm_drift_enabled=True,
                cm_drift_interval_minutes=30,
                cm_drift_channels=["email", "slack"],
            )
        )
        row = conn.execute(select(table).where(table.c.id == "p-explicit")).one()
        assert row.cm_sim_enabled is True
        assert row.cm_sim_profile == "tfstate-mirror"
        assert row.cm_drift_enabled is True
        assert row.cm_drift_interval_minutes == 30
        assert row.cm_drift_channels == ["email", "slack"]
