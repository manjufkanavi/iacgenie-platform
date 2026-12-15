# SPDX-License-Identifier: MPL-2.0
"""ST-3 — projects.deployment_mode is a validated, persisted project property.

Pins: schema validation (422 on bad values at BOTH POST and PUT), the PUT
round-trip through the MOUNTED router (routers/projects.py), exclude_unset
behaviour (a rename must not clobber the target), the adapter's column +
'aws' default, and migration 051's chain/DDL shape. Patterns follow
tests/unit/test_project_duplicate_name.py (fake adapter + both auth seams) and
tests/unit/test_drift_migration_chain.py (ast/text graph walk; head deliberately
NOT pinned — parallel workstreams may stack above 051).
"""

import ast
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
MIGRATIONS_DIR = BACKEND_ROOT / "migrations" / "versions"


class FakeProjectsDb:
    """In-memory adapter stub mirroring production row shape (snake_case, no
    ownerId — the P0.6 wire shape). Seeds one project already on 'aws'."""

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
        row.setdefault("deployment_mode", "aws")  # DB default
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

def test_project_models_accept_the_three_targets() -> None:
    for mode in ("aws", "localstack", "offline"):
        assert ProjectCreate(name="x", deployment_mode=mode).deployment_mode == mode
        assert ProjectUpdate(deployment_mode=mode).deployment_mode == mode


def test_create_omitting_deployment_mode_is_allowed() -> None:
    # None means "let the DB default ('aws') apply" — the adapter drops Nones.
    assert ProjectCreate(name="x").deployment_mode is None


def test_invalid_deployment_mode_is_a_422_on_post_and_put(client) -> None:
    http, db = client
    bad_post = http.post("/api/projects", json={"name": "proj-x", "deployment_mode": "gcp"})
    assert bad_post.status_code == 422
    bad_put = http.put("/api/projects/p1", json={"deployment_mode": "LocalStack"})
    assert bad_put.status_code == 422
    assert db.writes == []  # refused before any handler ran


# --- router round-trip -------------------------------------------------------

def test_put_round_trips_deployment_mode(client) -> None:
    http, db = client
    resp = http.put("/api/projects/p1", json={"deployment_mode": "localstack"})
    assert resp.status_code == 200
    assert resp.json()["project"]["deployment_mode"] == "localstack"
    fetched = http.get("/api/projects/p1")
    assert fetched.json()["project"]["deployment_mode"] == "localstack"
    assert any(w.get("deployment_mode") == "localstack" for w in db.writes)


def test_put_without_deployment_mode_leaves_it_untouched(client) -> None:
    http, _db = client
    resp = http.put("/api/projects/p1", json={"name": "renamed"})
    assert resp.status_code == 200
    assert resp.json()["project"]["deployment_mode"] == "aws"


def test_rename_write_carries_no_deployment_mode_key(client) -> None:
    # exclude_unset: a settings rename must not reset the deployment target.
    http, db = client
    http.put("/api/projects/p1", json={"name": "renamed-clean"})
    assert all("deployment_mode" not in w for w in db.writes)


def test_create_passes_deployment_mode_through(client) -> None:
    http, _db = client
    resp = http.post(
        "/api/projects", json={"name": "sim-project", "deployment_mode": "offline"}
    )
    assert resp.status_code == 200
    assert resp.json()["project"]["deployment_mode"] == "offline"


# --- adapter column + default -------------------------------------------------

def test_adapter_projects_table_has_the_column_and_default() -> None:
    from db.adapters.postgres_adapter import postgres_adapter

    cols = postgres_adapter.projects_table.columns
    assert "deployment_mode" in cols
    assert cols["deployment_mode"].default.arg == "aws"


# --- migration 051 shape + single head ----------------------------------------

def _revision_links() -> dict[str, str | None]:
    """Map revision -> down_revision by parsing every committed migration."""
    links: dict[str, str | None] = {}
    for path in sorted(MIGRATIONS_DIR.glob("*.py")):
        tree = ast.parse(path.read_text())
        rev = down = None
        for node in tree.body:
            # NOTE (executor deviation): also accept annotated assignments —
            # 001_create_oauth_tables.py spells ``revision: str = ...`` (an
            # ast.AnnAssign), and missing it would strand 0002 as a phantom
            # head. Mirrors tests/unit/test_drift_migration_chain.py.
            target = value = None
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target, value = node.targets[0], node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                target, value = node.target, node.value
            if isinstance(target, ast.Name) and target.id == "revision" and isinstance(value, ast.Constant):
                rev = value.value
            elif isinstance(target, ast.Name) and target.id == "down_revision" and isinstance(value, ast.Constant):
                down = value.value
        if rev:
            links[rev] = down
    return links


def test_migration_051_chains_onto_050_and_graph_has_one_head() -> None:
    links = _revision_links()
    assert links.get("051") == "050"
    referenced = {d for d in links.values() if d}
    heads = [r for r in links if r not in referenced]
    assert len(heads) == 1  # head NOT pinned: workstreams stack above 051


def test_migration_051_ddl_shape() -> None:
    src = (MIGRATIONS_DIR / "051_projects_deployment_mode.py").read_text()
    assert 'ADD COLUMN IF NOT EXISTS deployment_mode VARCHAR NOT NULL' in src
    assert "DEFAULT 'aws'" in src
    assert "'aws', 'localstack', 'offline'" in src
    assert "DROP CONSTRAINT IF EXISTS" in src
    assert "DROP COLUMN IF EXISTS deployment_mode" in src
