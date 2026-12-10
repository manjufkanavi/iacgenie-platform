# SPDX-License-Identifier: MPL-2.0
"""F8.8 audit org-scoping + admin-action sweep tests.

Strategy (doubling cloned from ``tests/test_orgs_api.py``, real SQL where it
is cheap and truthful):

* WRITES are exercised against a THROWAWAY SQLITE database through the real
  :func:`services.audit.log_admin_action` INSERT - so "the row carries
  org_id" is asserted against actual stored data, not a mock's memory.
* The TESTCLIENT admin-mutation scenario drives the REAL
  ``routers/orgs.py`` handler (role change) with a contract-faithful mini
  repository whose engine CAPTURES the central INSERT - proving the F8.5
  endpoints now stamp ``org_id`` through ``services.audit``.
* The SCOPED-LISTING scenarios drive the REAL ``routers/crud.py``
  ``audit_logs_router`` over an aiosqlite engine with the F8.2 org context
  injected (``request.state.org_id``), covering: cross-org invisibility,
  platform-admin seeing everything, missing org context => ZERO ROWS (not
  an error) and the LEGACY-NULL visibility rule (operator-only).
* The DESTRUCTIVE sweep is proven at its single choke point: the F8.4
  ``require_ability`` decorator writes an audit row for an ALLOWED
  destructive action and nothing for a refused one.

Legacy-NULL visibility rule (normative, mirrored in migration 044 and
``services/audit.py``): rows with ``org_id IS NULL`` are visible ONLY to
platform operators; org-scoped readers exclude them; a reader with neither
an org nor operator status gets an empty page, never an error.

Run with::

    cd platform/backend && .venv/bin/python -m pytest tests/test_audit_org_scoping.py -q
"""

import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

BACKEND_ROOT = Path(__file__).resolve().parents[1]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("SECRET_KEY", "***")

import repositories.org_repository as org_repo_module
from middleware.auth_middleware import verify_token
from routers import crud as crud_module
from routers import orgs as orgs_module
from routers.abilities import require_ability
from services import audit as audit_service

ORG_A = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
ORG_B = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

ADMIN_A = {"uid": "uid-admin-a", "email": "aa@example.com", "role": "admin"}
MEMBER_A = {"uid": "uid-member-a", "email": "ma@example.com", "role": "member"}
OPERATOR = {
    "uid": "uid-root",
    "email": "root@example.com",
    "role": "platform-admin",
    "realm_roles": ["platform-admin"],
}

AUDIT_DDL = """
CREATE TABLE audit_logs (
    id VARCHAR NOT NULL PRIMARY KEY,
    user_id VARCHAR NOT NULL,
    org_id CHAR(36),
    action VARCHAR NOT NULL,
    resource_type VARCHAR NOT NULL,
    resource_id VARCHAR,
    details TEXT,
    ip_address VARCHAR,
    user_agent VARCHAR,
    created_at TIMESTAMP
)
"""


# ---------------------------------------------------------------------------
# Doubles (minimal, contract-faithful)
# ---------------------------------------------------------------------------


class _CaptureConnection:
    def __init__(self, sink: list[dict[str, Any]]) -> None:
        self._sink = sink

    def execute(self, statement: Any, params: Any = None) -> None:
        self._sink.append({"sql": str(statement), "params": dict(params or {})})


class _CaptureTransaction:
    def __init__(self, sink: list[dict[str, Any]]) -> None:
        self._sink = sink

    def __enter__(self) -> _CaptureConnection:
        return _CaptureConnection(self._sink)

    def __exit__(self, *_args) -> bool:
        return False


class CaptureEngine:
    """Records every statement ``services.audit`` executes on it."""

    def __init__(self) -> None:
        self.writes: list[dict[str, Any]] = []

    def begin(self) -> _CaptureTransaction:
        return _CaptureTransaction(self.writes)


class MiniOrgRepository:
    """Just enough :class:`OrgRepository` for the role-change route + the
    F8.4 ability layer's lazy lookups; audits land on a CAPTURE engine."""

    def __init__(self) -> None:
        self.members: dict[tuple[str, str], dict[str, Any]] = {}
        self.engine = CaptureEngine()

    def get_organization(self, org_id: str) -> dict[str, Any]:
        return {
            "id": str(org_id),
            "name": "Acme",
            "slug": "acme",
            "plan": "free",
            "created_at": None,
        }

    def get_membership(self, org_id: str, user_id: str) -> dict[str, Any] | None:
        return self.members.get((str(org_id), str(user_id)))

    def list_members(self, org_id: str) -> list[dict[str, Any]]:
        return [
            row for (oid, _uid), row in self.members.items() if oid == str(org_id)
        ]

    def upsert_member(self, org_id: str, user_id: str, role: str) -> dict[str, Any]:
        row = {
            "org_id": str(org_id),
            "user_id": str(user_id),
            "role": role,
            "created_at": datetime.now(UTC),
        }
        self.members[(str(org_id), str(user_id))] = row
        return row

    def list_user_overrides(self, user_id: str) -> list[dict[str, Any]]:
        return []


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def sqlite_engine(tmp_path):
    """Throwaway SQLite database shaped like the post-044 audit_logs table."""
    engine = create_engine(f"sqlite:///{tmp_path / 'audit.db'}", echo=False)
    with engine.begin() as conn:
        conn.execute(text(AUDIT_DDL))
    yield engine
    engine.dispose()


@pytest.fixture(autouse=True)
def _reset_audit_defaults():
    """The module-level engine seam must never leak between tests."""
    yield
    audit_service.set_default_audit_engine(None)


def _seed_timed(engine, *, org_id, action, actor="uid-seed", minute=0) -> bool:
    stamp = datetime(2026, 1, 1, tzinfo=UTC).replace(tzinfo=None) + timedelta(minutes=minute)
    params = audit_service.build_audit_params(
        actor=actor,
        org_id=org_id,
        action=action,
        resource_type="test_resource",
        resource_id="res-1",
        details={"seeded": True},
        created_at=stamp,
    )
    with engine.begin() as conn:
        conn.execute(text(audit_service.AUDIT_INSERT_SQL), params)
    return True


# ===========================================================================
# 1. The canonical builder / SQL shape
# ===========================================================================


def test_build_audit_params_carries_org_and_normalises_blanks():
    params = audit_service.build_audit_params(
        actor="uid-1",
        org_id="  ",  # blank tenant must become NULL, never the empty string
        action="demo.action",
        resource_type="widget",
        resource_id="w-9",
        details={"when": datetime(2026, 1, 1)},
    )
    assert params["org_id"] is None
    assert params["user_id"] == "uid-1"
    assert json.loads(params["details"]) == {"when": "2026-01-01 00:00:00"}
    assert params["created_at"].tzinfo is None  # naive UTC for TIMESTAMP cols


def test_central_insert_lists_org_id_in_every_dialect():
    for sql in (
        audit_service.AUDIT_INSERT_SQL,
        audit_service.AUDIT_INSERT_SQL_PSYCOPG,
    ):
        assert sql.startswith("INSERT INTO audit_logs (")
        assert "org_id" in sql.split("VALUES")[0]


# ===========================================================================
# 2. Writes: the row REALLY lands with org_id (throwaway SQLite)
# ===========================================================================


def test_log_admin_action_stores_row_carrying_org_id(sqlite_engine):
    ok = audit_service.log_admin_action(
        "uid-admin",
        ORG_A,
        "org.member.role_changed",
        "org_membership",
        f"{ORG_A}:uid-x",
        {"to_role": "admin"},
        ip="10.0.0.1",
        ua="pytest",
        engine=sqlite_engine,
    )
    assert ok is True
    with sqlite_engine.connect() as conn:
        row = conn.execute(
            text("SELECT user_id, org_id, action, ip_address, user_agent FROM audit_logs")
        ).fetchone()
    assert tuple(row) == ("uid-admin", ORG_A, "org.member.role_changed", "10.0.0.1", "pytest")


def test_kill_switch_suppresses_writes(sqlite_engine, monkeypatch):
    monkeypatch.setenv("AUDIT_WRITE_DISABLED", "true")
    assert audit_service.log_admin_action("u", ORG_A, "a", "b", engine=sqlite_engine) is False
    with sqlite_engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM audit_logs")).scalar() == 0


def test_default_engine_seam_is_used_when_no_explicit_engine(sqlite_engine):
    audit_service.set_default_audit_engine(sqlite_engine)
    assert audit_service.log_admin_action("u", ORG_B, "demo", "res") is True
    with sqlite_engine.connect() as conn:
        row = conn.execute(text("SELECT org_id FROM audit_logs")).fetchone()
    assert row[0] == ORG_B


# ===========================================================================
# 3. Scoped reads: two orgs, missing context, legacy NULLs, pagination
# ===========================================================================


@pytest.fixture()
def two_org_trail(sqlite_engine):
    """ORG_A x3 (minutes 0..2), ORG_B x1, legacy NULL x1 - ordered seeds."""
    for minute in range(3):
        _seed_timed(sqlite_engine, org_id=ORG_A, action=f"a.event.{minute}", minute=minute)
    _seed_timed(sqlite_engine, org_id=ORG_B, action="b.event", minute=10)
    _seed_timed(sqlite_engine, org_id=None, action="legacy.global", minute=20)
    return sqlite_engine


def test_cross_org_rows_are_invisible_through_scoped_query(two_org_trail):
    page_a = audit_service.list_audit_page(two_org_trail, org_id=ORG_A)
    assert page_a["total"] == 3
    assert all(item["org_id"] == ORG_A for item in page_a["items"])
    page_b = audit_service.list_audit_page(two_org_trail, org_id=ORG_B)
    assert page_b["total"] == 1
    assert page_b["items"][0]["action"] == "b.event"


def test_missing_org_context_is_zero_rows_not_an_error(two_org_trail):
    # Proof the short-circuit never touches the database: a BROKEN engine
    # (None) still yields the empty page instead of raising.
    page = audit_service.list_audit_page(None, org_id=None, is_platform_admin=False)
    assert page == {"items": [], "total": 0, "limit": 50, "offset": 0}
    sane = audit_service.list_audit_page(two_org_trail, org_id=None)
    assert sane["items"] == [] and sane["total"] == 0


def test_legacy_null_rows_follow_the_documented_visibility_rule(two_org_trail):
    # Org-scoped readers EXCLUDE legacy NULL rows (fail-closed, like RLS)...
    for org in (ORG_A, ORG_B):
        page = audit_service.list_audit_page(two_org_trail, org_id=org)
        assert all(item["org_id"] is not None for item in page["items"])
    # ...while platform operators SEE them (documented rule, migration 044).
    everything = audit_service.list_audit_page(
        two_org_trail, is_platform_admin=True, limit=200
    )
    assert everything["total"] == 5
    assert any(item["org_id"] is None for item in everything["items"])


def test_pagination_slices_and_caps(two_org_trail):
    first = audit_service.list_audit_page(two_org_trail, org_id=ORG_A, limit=2, offset=0)
    second = audit_service.list_audit_page(two_org_trail, org_id=ORG_A, limit=2, offset=2)
    assert first["total"] == second["total"] == 3
    assert [i["action"] for i in first["items"]] == ["a.event.2", "a.event.1"]
    assert [i["action"] for i in second["items"]] == ["a.event.0"]
    capped = audit_service.list_audit_page(two_org_trail, org_id=ORG_A, limit=10_000)
    assert capped["limit"] == audit_service.PAGE_SIZE_MAX


def test_filters_narrow_within_the_scope(two_org_trail):
    page = audit_service.list_audit_page(
        two_org_trail, org_id=ORG_A, filters={"action": "a.event.1"}
    )
    assert page["total"] == 1
    # Unknown filter keys are IGNORED, never interpolated into SQL.
    rogue = audit_service.list_audit_page(
        two_org_trail, org_id=ORG_A, filters={"evil': DROP TABLE audit_logs; --": "x"}
    )
    assert rogue["total"] == 3


# ===========================================================================
# 4. Admin mutation via TestClient produces an audit row CARRYING org_id
# ===========================================================================


def _build_orgs_client(user: dict[str, Any], repo: MiniOrgRepository) -> TestClient:
    app = FastAPI()
    app.include_router(orgs_module.orgs_router)
    app.dependency_overrides[verify_token] = lambda: dict(user)
    app.dependency_overrides[orgs_module.get_org_repository_dep] = lambda: repo
    return TestClient(app, raise_server_exceptions=False)


def test_role_change_via_testclient_audits_with_org_id(monkeypatch):
    repo = MiniOrgRepository()
    repo.upsert_member(ORG_A, "uid-target", "member")
    # The F8.4 ability layer resolves roles through the LAZY repo getter -
    # point it at the same fake (technique cloned from tests/test_orgs_api).
    monkeypatch.setattr(org_repo_module, "get_org_repository", lambda: repo)

    client = _build_orgs_client(ADMIN_A, repo)
    response = client.patch(
        f"/api/orgs/{ORG_A}/members/uid-target", json={"role": "admin"}
    )
    assert response.status_code == 200, response.text

    entries = [e for e in repo.engine.writes if "INSERT INTO audit_logs" in e["sql"]]
    assert len(entries) == 1
    entry = entries[0]
    assert "org_id" in entry["sql"].split("VALUES")[0]  # column present
    assert entry["params"]["action"] == "org.member.role_changed"
    assert entry["params"]["org_id"] == ORG_A  # <-- the F8.8 payload
    assert entry["params"]["user_id"] == ADMIN_A["uid"]


def test_every_f85_marker_site_routes_through_the_central_writer():
    """The F8.5 inline-INSERT clones are GONE: orgs.py owns no SQL of its own."""
    source = (BACKEND_ROOT / "routers" / "orgs.py").read_text(encoding="utf-8")
    assert "AUDIT(F8.8-centralize)" not in source
    assert "INSERT INTO audit_logs" not in source
    assert "from services.audit import log_admin_action" in source


# ===========================================================================
# 5. crud.py audit_logs_router: org-scoped + paginated over aiosqlite
# ===========================================================================


def _build_crud_client(token: dict[str, Any], db_path: Path, org_id: str | None) -> TestClient:
    from sqlalchemy.ext.asyncio import create_async_engine

    app = FastAPI()
    app.include_router(crud_module.audit_logs_router)

    @app.middleware("http")
    async def _inject_org_context(request, call_next):  # stands in for F8.2
        request.state.org_id = org_id
        return await call_next(request)

    app.dependency_overrides[verify_token] = lambda: dict(token)
    app.dependency_overrides[crud_module.get_db] = lambda: SimpleNamespace(
        async_engine=create_async_engine(f"sqlite+aiosqlite:///{db_path}")
    )
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture()
def crud_env(tmp_path, sqlite_engine):
    """Seeded trail + a crud-mounted app factory over the SAME database."""
    for minute, (org, action) in enumerate(
        [(ORG_A, "a.one"), (ORG_A, "a.two"), (ORG_B, "b.one"), (None, "legacy")]
    ):
        _seed_timed(sqlite_engine, org_id=org, action=action, minute=minute)
    return tmp_path / "audit.db"


def test_crud_listing_is_org_scoped_and_paginated(crud_env):
    client = _build_crud_client(MEMBER_A, crud_env, ORG_A)
    body = client.get("/api/audit-logs/", params={"limit": 1, "offset": 1}).json()
    assert body["pagination"] == {"limit": 1, "offset": 1, "total": 2}
    assert len(body["audit_logs"]) == 1
    assert all(row["org_id"] == ORG_A for row in body["audit_logs"])


def test_crud_listing_platform_admin_sees_all_orgs_and_legacy(crud_env):
    client = _build_crud_client(OPERATOR, crud_env, None)
    body = client.get("/api/audit-logs/", params={"limit": 200}).json()
    assert body["pagination"]["total"] == 4  # A x2 + B x1 + legacy NULL x1
    assert any(row["org_id"] is None for row in body["audit_logs"])


def test_crud_listing_without_org_ctx_is_empty_not_an_error(crud_env):
    client = _build_crud_client(MEMBER_A, crud_env, None)
    response = client.get("/api/audit-logs/")
    assert response.status_code == 200
    body = response.json()
    assert body["audit_logs"] == []
    assert body["pagination"]["total"] == 0


def test_crud_listing_fails_closed_without_an_engine(crud_env):
    app = FastAPI()
    app.include_router(crud_module.audit_logs_router)
    app.dependency_overrides[verify_token] = lambda: dict(OPERATOR)
    app.dependency_overrides[crud_module.get_db] = lambda: SimpleNamespace(async_engine=None)
    client = TestClient(app, raise_server_exceptions=False)
    body = client.get("/api/audit-logs/").json()
    assert body == {"audit_logs": [], "pagination": {"limit": 50, "offset": 0, "total": 0}}


# ===========================================================================
# 6. Destructive sweep: the require_ability choke point writes the row
# ===========================================================================


def _build_ability_client(user: dict[str, Any]) -> TestClient:
    app = FastAPI()

    @app.post(
        "/api/demo/destroy",
        dependencies=[Depends(require_ability("project:delete"))],
    )
    async def _handler() -> dict[str, Any]:
        return {"deleted": True}

    app.dependency_overrides[verify_token] = lambda: dict(user)
    return TestClient(app, raise_server_exceptions=False)


def test_allowed_destructive_action_is_audited_at_the_decorator(
    sqlite_engine, monkeypatch
):
    monkeypatch.setattr(org_repo_module, "get_org_repository", lambda: MiniOrgRepository())
    audit_service.set_default_audit_engine(sqlite_engine)

    response = _build_ability_client(ADMIN_A).post("/api/demo/destroy")
    assert response.status_code == 200

    with sqlite_engine.connect() as conn:
        row = conn.execute(
            text("SELECT action, resource_type, resource_id FROM audit_logs")
        ).fetchone()
    assert tuple(row) == ("project:delete", "endpoint", "POST /api/demo/destroy")


def test_refused_destructive_action_writes_no_sweep_row(
    sqlite_engine, monkeypatch
):
    monkeypatch.setattr(org_repo_module, "get_org_repository", lambda: MiniOrgRepository())
    audit_service.set_default_audit_engine(sqlite_engine)

    response = _build_ability_client(MEMBER_A).post("/api/demo/destroy")
    assert response.status_code == 403

    with sqlite_engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM audit_logs")).scalar() == 0


# ===========================================================================
# 7. Migration fence (shape + chaining), budget-gate style
# ===========================================================================


def test_migration_044_shapes_and_chains_onto_043():
    import ast

    path = BACKEND_ROOT / "migrations" / "versions" / "044_audit_logs_org_id.py"
    assert path.is_file(), "migration 044_audit_logs_org_id.py must exist"
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    literals: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id in {"revision", "down_revision"}:
                value = node.value
                if isinstance(value, ast.Constant):
                    literals[target.id] = str(value.value)
    assert literals == {"revision": "044", "down_revision": "043"}
    assert "ADD COLUMN IF NOT EXISTS org_id UUID" in source
    assert "CREATE INDEX IF NOT EXISTS" in source
    assert 'INDEX_NAME = "ix_audit_logs_org_id"' in source
    assert "DROP COLUMN IF EXISTS org_id" in source  # downgrade drops it
    # Documented choices, not vibes:
    assert "OPS FOLLOW-UP" in source  # RLS deliberately left to ops
    assert "VISIBILITY RULE" in source.upper()  # legacy-NULL rule documented

    # Single linear head across the WHOLE spine (cheap AST walk, budget-gate style).
    revisions: dict[str, str] = {}
    revises: dict[str, str | None] = {}
    for mig in sorted((BACKEND_ROOT / "migrations" / "versions").glob("[0-9]*.py")):
        mod = ast.parse(mig.read_text(encoding="utf-8"))
        rev = down = None
        for node in mod.body:
            target = value = None
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target, value = node.targets[0], node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                target, value = node.target, node.value
            if not isinstance(target, ast.Name):
                continue
            if target.id not in {"revision", "down_revision"}:
                continue
            lit = value.value if isinstance(value, ast.Constant) else None
            if target.id == "revision":
                rev = lit
            else:
                down = lit
        if rev:
            revisions[rev] = mig.name
            revises[rev] = down
    heads = {r for r in revisions if r not in set(revises.values())}
    # The DURABLE invariant: the graph never BRANCHES, and 044 stays on the spine.
    # Pinning the literal tip here went stale the moment F8.7 stacked 045 above
    # it (and P5.4 stacked 046 above that) - a fence that cries wolf on every
    # legitimate successor trains reviewers to ignore it, so it asserts topology
    # instead of trivia. "Exactly one head, and it is the expected tip" is
    # enforced once, in tests/unit/test_idp_group_mapping.py.
    assert len(heads) == 1, f"branched migration graph: {sorted(heads)}"
    assert "044" in revisions
