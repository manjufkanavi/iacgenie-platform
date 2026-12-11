# SPDX-License-Identifier: MPL-2.0
"""
P0.5 — duplicate project names are refused per owner at the API.

The dropdown once rendered two projects literally named `prod-aws-platform`
with no way to tell them apart, because neither POST nor PUT checked for name
collisions. These tests pin the guard in BOTH the mounted router
(`routers/projects.py`) and the unmounted twin (`routers/crud.py`, imported
helper parity).

Auth seams stubbed deliberately BOTH ways: the mounted handler calls
`verify_access_token(request)` directly (not via DI), while the ability floor
on the route resolves through `Depends(verify_token)` — exactly the pattern
from tests/unit/test_cm_pipeline_wiring.py + test_permissions.py.
"""

import types
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routers.projects as projects_mod


class FakeProjectsDb:
    """In-memory adapter stub: list/create/update + the team-member reads the
    update path demands. Records every write so 409 cases can assert that
    nothing was persisted."""

    def __init__(self) -> None:
        # Seed mirrors production: two legacy `prod-aws-platform` rows owned by
        # uid-alice, one owned by uid-bob (cross-owner same-name must pass).
        self.projects: dict[str, dict[str, Any]] = {
            "alice-p1": {
                "id": "alice-p1",
                "name": "prod-aws-platform",
                "user_id": "uid-alice",
                "ownerId": "uid-alice",
            },
            "alice-p2": {
                "id": "alice-p2",
                "name": "prod-aws-platform",
                "user_id": "uid-alice",
                "ownerId": "uid-alice",
            },
            "alice-p3": {
                "id": "alice-p3",
                "name": "edtech-prod-platform",
                "user_id": "uid-alice",
                "ownerId": "uid-alice",
            },
            "bob-p1": {
                "id": "bob-p1",
                "name": "prod-aws-platform",
                "user_id": "uid-bob",
                "ownerId": "uid-bob",
            },
        }
        self.writes: list[dict[str, Any]] = []
        self._next = 1

    async def list_projects(self, user_id: str) -> list[dict[str, Any]]:
        return [p for p in self.projects.values() if p.get("user_id") == user_id]

    async def create_project(self, user_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.writes.append(dict(payload))
        row = {"id": f"new-{self._next}", "user_id": user_id, "ownerId": user_id, **payload}
        self._next += 1
        self.projects[row["id"]] = row
        return dict(row)

    async def create_team_member(self, user_id: str, project_id: str, member: dict[str, Any]) -> None:
        self.writes.append({"team_member": user_id, "project_id": project_id})

    async def get_project(self, user_id: str, project_id: str) -> dict[str, Any] | None:
        row = self.projects.get(project_id)
        return dict(row) if row else None

    async def get_project_team_members(self, project_id: str) -> list[dict[str, Any]]:
        # Ownership check passes via ownerId on the seeded rows; keep it empty.
        return []

    async def update_project(
        self, user_id: str, project_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]:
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
    monkeypatch.setattr(
        projects_mod, "db_provider", types.SimpleNamespace(adapter=fake_db)
    )
    return TestClient(app, raise_server_exceptions=False), fake_db


def test_duplicate_create_is_refused_with_409_and_nothing_written(client) -> None:
    http, db = client
    response = http.post("/api/projects", json={"name": "prod-aws-platform"})

    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "DUPLICATE_PROJECT_NAME"
    assert detail["error"] == "CONFLICT"
    assert "prod-aws-platform" in detail["message"]
    assert db.writes == []


def test_unique_create_succeeds(client) -> None:
    http, _db = client
    response = http.post("/api/projects", json={"name": "brand-new-project"})

    assert response.status_code == 200
    assert response.json()["project"]["id"]


def test_same_name_owned_by_another_user_is_allowed(client) -> None:
    http, _db = client
    # bob owns a `prod-aws-platform` row; alice posting the same name collides
    # with HER OWN rows, but not bob's — scope is owner, not global. Use a name
    # only bob owns.
    _db.projects["bob-only"] = {
        "id": "bob-only",
        "name": "bob-exclusive",
        "user_id": "uid-bob",
        "ownerId": "uid-bob",
    }
    response = http.post("/api/projects", json={"name": "bob-exclusive"})

    assert response.status_code == 200
    assert response.json()["project"]["id"]


def test_rename_onto_a_duplicate_is_refused_but_self_rename_passes(client) -> None:
    http, db = client
    # alice-p2 onto alice-p1's name -> 409 (exclude_project_id keeps alice-p1,
    # but alice-p2's own name IS the requested one... exclusion is by id of the
    # project being renamed, so the OTHER alice-p1 row still collides).
    # A DIFFERENT project renamed onto the duplicate name -> 409. (The seed's
    # two legacy rows share the name itself; renaming one of THOSE onto its own
    # current name is the self-rename case below.)
    onto_dupe = http.put("/api/projects/alice-p3", json={"name": "prod-aws-platform"})
    assert onto_dupe.status_code == 409
    assert onto_dupe.json()["detail"]["code"] == "DUPLICATE_PROJECT_NAME"

    # Renaming alice-p1 onto its own name must NOT be a 409 (self-exclusion:
    # §1.2 skips the check when the name equals the current name, even though
    # the sibling legacy row carries the same name).
    self_rename = http.put("/api/projects/alice-p1", json={"name": "prod-aws-platform"})
    assert self_rename.status_code != 409

    # A genuine rename to a fresh name works.
    ok = http.put("/api/projects/alice-p1", json={"name": "renamed-clean"})
    assert ok.status_code == 200
    assert any(w.get("name") == "renamed-clean" for w in db.writes)


def test_ownership_check_survives_real_postgres_row_shape(client) -> None:
    """P0.6 regression: the mounted adapter's get_project returns raw
    dict(row._mapping) — owner column is user_id, there is NO ownerId key.
    The ownership check used to read project["ownerId"] directly and KeyError
    into a 500 on every PUT; the defensive lookup must accept the real shape.
    """
    http, db = client
    # Reshape alice-p3 to the true wire shape: owner column only.
    row = db.projects["alice-p3"]
    row.pop("ownerId", None)
    assert "user_id" in row and "ownerId" not in row

    # Rename onto the duplicate name must reach the uniqueness guard (409),
    # not die in the ownership check (500).
    onto_dupe = http.put("/api/projects/alice-p3", json={"name": "prod-aws-platform"})
    assert onto_dupe.status_code == 409
    assert onto_dupe.json()["detail"]["code"] == "DUPLICATE_PROJECT_NAME"

    # A genuine rename on the same real-shaped row succeeds.
    ok = http.put("/api/projects/alice-p3", json={"name": "reshaped-clean"})
    assert ok.status_code == 200


def test_whitespace_variant_of_a_duplicate_is_refused(client) -> None:
    http, db = client
    response = http.post("/api/projects", json={"name": " prod-aws-platform "})

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "DUPLICATE_PROJECT_NAME"
    assert db.writes == []


def test_unmounted_crud_twin_has_the_same_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """§3.1 case 6: crud.py imports the helper from routers.projects — mounting
    the twin must not reintroduce the hole."""
    from middleware.auth_middleware import verify_token
    from routers import crud

    fake_db = FakeProjectsDb()
    app = FastAPI()
    app.include_router(crud.projects_router)
    app.dependency_overrides[crud.get_db] = lambda: fake_db
    app.dependency_overrides[crud.get_current_user_id] = lambda: "uid-alice"
    app.dependency_overrides[verify_token] = lambda: {"uid": "uid-alice", "role": "admin"}
    http = TestClient(app, raise_server_exceptions=False)

    dupe = http.post("/api/projects/", json={"name": "prod-aws-platform"})
    assert dupe.status_code == 409
    assert dupe.json()["detail"]["code"] == "DUPLICATE_PROJECT_NAME"
    assert fake_db.writes == []

    unique = http.post("/api/projects/", json={"name": "crud-unique-name"})
    assert unique.status_code == 200
