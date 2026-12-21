# SPDX-License-Identifier: MPL-2.0
"""T4 (t_08b102d0) - projects.cloud_provider is a validated, persisted election.

Pins: schema validation (422 on bad values at BOTH POST and PUT), the PUT
round-trip through the MOUNTED router (routers/projects.py), exclude_unset
behaviour, the 12-pair cloud x CM-tool matrix (ALL combos supported - no
cross-field restriction), the adapter column + 'aws' default, and migration
060's chain/DDL shape. Patterns follow tests/unit/test_projects_deployment_mode.py
(fake adapter + both auth seams) and tests/unit/test_cm_sandbox_migration.py
(OpRecorder replaces alembic.op; head deliberately NOT pinned here).
"""

import ast
import importlib.util
import sys
import types
from pathlib import Path
from typing import Any, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routers.projects as projects_mod
from middleware.validation import CLOUD_PROVIDERS, ProjectCreate, ProjectUpdate

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))
MIGRATIONS_DIR = BACKEND_ROOT / "migrations" / "versions"
MIGRATION_PATH = MIGRATIONS_DIR / "060_projects_cloud_provider.py"

CM_TOOLS = ("none", "ansible", "chef", "puppet")


class FakeProjectsDb:
    """In-memory adapter stub mirroring production row shape (snake_case).
    Seeds one project already on 'aws'/'none'."""

    def __init__(self) -> None:
        self.projects: dict[str, dict[str, Any]] = {
            "p1": {
                "id": "p1",
                "name": "proj-one",
                "user_id": "uid-alice",
                "cloud_provider": "aws",
                "cm_tool": "none",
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
        row.setdefault("cloud_provider", "aws")  # DB default
        row.setdefault("cm_tool", "none")  # DB default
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

def test_project_models_accept_the_three_providers() -> None:
    for provider in ("aws", "gcp", "azure"):
        assert ProjectCreate(name="x", cloud_provider=provider).cloud_provider == provider
        assert ProjectUpdate(cloud_provider=provider).cloud_provider == provider


def test_create_omitting_cloud_provider_is_allowed() -> None:
    # None means "let the DB default ('aws') apply" - the adapter drops Nones.
    assert ProjectCreate(name="x").cloud_provider is None


def test_invalid_cloud_provider_is_a_422_on_post_and_put(client) -> None:
    http, db = client
    bad_post = http.post("/api/projects", json={"name": "proj-x", "cloud_provider": "gce"})
    assert bad_post.status_code == 422
    bad_put = http.put("/api/projects/p1", json={"cloud_provider": "DigitalOcean"})
    assert bad_put.status_code == 422
    assert db.writes == []  # refused before any handler ran


def test_invalid_cm_tool_is_a_422_on_post_and_put(client) -> None:
    http, db = client
    bad_post = http.post("/api/projects", json={"name": "proj-x", "cm_tool": "salt"})
    assert bad_post.status_code == 422
    bad_put = http.put("/api/projects/p1", json={"cm_tool": "puppet-master"})
    assert bad_put.status_code == 422
    assert db.writes == []


def test_structured_422_shape_from_validate_workspace_combination() -> None:
    # A raw dict body that slips past the pydantic Literals still dies as the
    # house-shaped structured 422 with the documented code + supported list.
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_info:
        projects_mod.validate_workspace_combination({"cloud_provider": "gce"})
    detail = exc_info.value.detail
    assert exc_info.value.status_code == 422
    assert detail["error"] == "VALIDATION_ERROR"
    assert detail["code"] == "UNSUPPORTED_CLOUD_PROVIDER"
    assert detail["supported_cloud_providers"] == list(CLOUD_PROVIDERS)

    with pytest.raises(HTTPException) as exc_info:
        projects_mod.validate_workspace_combination({"cm_tool": "salt"})
    detail = exc_info.value.detail
    assert detail["code"] == "UNSUPPORTED_CM_TOOL"
    assert detail["supported_cm_tools"] == ["none", "ansible", "chef", "puppet"]


def test_validate_workspace_combination_normalizes_and_drops_nulls() -> None:
    updates = projects_mod.validate_workspace_combination(
        {"cloud_provider": " GCP ", "cm_tool": None, "name": "renamed"}
    )
    assert updates["cloud_provider"] == "gcp"
    assert "cm_tool" not in updates  # explicit null dropped, DB default applies
    assert updates["name"] == "renamed"


# --- router round-trip -------------------------------------------------------

def test_put_round_trips_cloud_provider(client) -> None:
    http, db = client
    resp = http.put("/api/projects/p1", json={"cloud_provider": "gcp"})
    assert resp.status_code == 200
    assert resp.json()["project"]["cloud_provider"] == "gcp"
    fetched = http.get("/api/projects/p1")
    assert fetched.json()["project"]["cloud_provider"] == "gcp"
    assert any(w.get("cloud_provider") == "gcp" for w in db.writes)


def test_put_without_cloud_provider_leaves_it_untouched(client) -> None:
    http, _db = client
    resp = http.put("/api/projects/p1", json={"name": "renamed"})
    assert resp.status_code == 200
    assert resp.json()["project"]["cloud_provider"] == "aws"


def test_rename_write_carries_no_cloud_provider_key(client) -> None:
    # exclude_unset: a settings rename must not reset the cloud choice.
    http, db = client
    http.put("/api/projects/p1", json={"name": "renamed-clean"})
    assert all("cloud_provider" not in w for w in db.writes)


def test_create_passes_cloud_provider_through(client) -> None:
    http, _db = client
    resp = http.post("/api/projects", json={"name": "gcp-project", "cloud_provider": "azure"})
    assert resp.status_code == 200
    assert resp.json()["project"]["cloud_provider"] == "azure"


def test_every_cloud_x_cm_pair_is_supported(client) -> None:
    # Pins the T4 matrix decision: all 12 pairs persist, zero cross-field
    # restrictions (infra is always OpenTofu; CM tools are cloud-neutral).
    http, db = client
    for provider in ("aws", "gcp", "azure"):
        for tool in CM_TOOLS:
            resp = http.put("/api/projects/p1", json={"cloud_provider": provider, "cm_tool": tool})
            assert resp.status_code == 200, f"{provider}+{tool} rejected"
            assert resp.json()["project"]["cloud_provider"] == provider
            assert resp.json()["project"]["cm_tool"] == tool


def test_responses_always_advertise_both_elections(client) -> None:
    # Lagging-replica rows normalize to documented defaults, never undefined.
    http, db = client
    del db.projects["p1"]["cloud_provider"]
    del db.projects["p1"]["cm_tool"]
    resp = http.get("/api/projects/p1")
    body = resp.json()["project"]
    assert body["cloud_provider"] == "aws"
    assert body["cm_tool"] == "none"


# --- adapter column + default -------------------------------------------------

def test_adapter_projects_table_has_the_column_and_default() -> None:
    from db.adapters.postgres_adapter import postgres_adapter

    cols = postgres_adapter.projects_table.columns
    assert "cloud_provider" in cols
    assert cols["cloud_provider"].default.arg == "aws"


# --- migration 060 shape + single head ----------------------------------------

class OpRecorder:
    """Stands in for ``alembic.op``; keeps every statement it was handed."""

    def __init__(self) -> None:
        self.statements: List[str] = []

    def execute(self, sql: str) -> None:
        self.statements.append(" ".join(str(sql).split()))

    def joined(self) -> str:
        return "\n".join(self.statements)


@pytest.fixture()
def migration():
    """Load the revision module and hand it a recording ``op``."""
    assert MIGRATION_PATH.is_file(), f"missing migration file: {MIGRATION_PATH}"
    spec = importlib.util.spec_from_file_location("projects_cloud_provider_migration", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    recorder = OpRecorder()
    original_op = module.op
    module.op = recorder  # type: ignore[attr-defined]
    try:
        yield module, recorder
    finally:
        module.op = original_op  # type: ignore[attr-defined]


def _revision_literals(path: Path) -> tuple:
    """Read revision / down_revision literals without importing alembic."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = {}
    for node in tree.body:
        target = value = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        if isinstance(target, ast.Name) and target.id in ("revision", "down_revision"):
            try:
                found[target.id] = ast.literal_eval(value)
            except ValueError:
                found[target.id] = None
    return found.get("revision"), found.get("down_revision")


def test_revision_identity_links_onto_059() -> None:
    revision, down_revision = _revision_literals(MIGRATION_PATH)
    assert revision == "060"
    assert down_revision == "059"


def test_no_other_revision_claims_060() -> None:
    claimants = []
    for path in MIGRATIONS_DIR.glob("*.py"):
        revision, _ = _revision_literals(path)
        if revision == "060":
            claimants.append(path.name)
    assert claimants == [MIGRATION_PATH.name]


def test_graph_stays_single_head() -> None:
    links: dict[str, str | None] = {}
    for path in sorted(MIGRATIONS_DIR.glob("*.py")):
        rev, down = _revision_literals(path)
        if rev:
            links[rev] = down
    referenced = {d for d in links.values() if d}
    heads = [r for r in links if r not in referenced]
    assert len(heads) == 1  # head NOT pinned here: workstreams may stack above 060


def test_upgrade_adds_cloud_provider_replay_safe_with_check(migration) -> None:
    module, recorder = migration

    module.upgrade()
    sql = recorder.joined()

    # NOT NULL + DEFAULT 'aws' so legacy rows are correct on arrival (019/051 posture).
    assert (
        "ALTER TABLE projects ADD COLUMN IF NOT EXISTS cloud_provider "
        "VARCHAR(16) NOT NULL DEFAULT 'aws'" in sql
    )
    # CHECK has no IF NOT EXISTS spelling, so the pg_constraint probe is the guard.
    assert "pg_constraint" in sql
    assert "projects_cloud_provider_allowed" in sql
    assert "CHECK (cloud_provider IN ('aws', 'gcp', 'azure'))" in sql
    # cm_tool already exists (migration 019) - this revision must NOT re-add it.
    assert "ADD COLUMN" in sql
    assert "cm_tool" not in sql


def test_downgrade_drops_constraint_before_column(migration) -> None:
    module, recorder = migration

    module.downgrade()
    sql = recorder.joined()

    constraint_pos = sql.find("DROP CONSTRAINT IF EXISTS projects_cloud_provider_allowed")
    assert constraint_pos != -1, "downgrade must drop the CHECK guard"
    column_pos = sql.find("DROP COLUMN IF EXISTS cloud_provider")
    assert column_pos != -1, "downgrade must drop the column"
    assert column_pos > constraint_pos, "column dropped before its constraint"
