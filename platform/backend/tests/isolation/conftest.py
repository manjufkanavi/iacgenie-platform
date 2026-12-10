# SPDX-License-Identifier: MPL-2.0
"""F8.3 two-tenant isolation suite -- shared fixtures and helpers.

Design notes
------------
* The environment is pinned BEFORE any app-module import (several backend
  modules read settings at import time). Values mirror
  ``platform/backend/.env.test``; ``setdefault`` never clobbers a developer's
  or CI's real environment.
* Production code is exercised AS-IS. The only monkeypatching the F8.3 brief
  permits is the JWT-validator seam ``middleware.multi_tenant.get_current_user_info``,
  used exclusively by the middleware tests in ``test_cross_tenant_read.py``.
* ``PersistenceAdapter.initialize()`` is intentionally BYPASSED: it hard-refuses
  non-postgres providers (would need a live Postgres). We reuse its REAL SQLAlchemy
  Core table definitions on a throwaway SQLite database instead of mocking it.
* ``scoped_select`` is a PLAIN FUNCTION (per the brief). It is handed to test
  modules through the thin ``scoped_reader`` fixture below, because importing it
  via ``from conftest import ...`` is unsafe here: ``platform/backend/conftest.py``
  already owns ``sys.modules["conftest"]``.
"""

from __future__ import annotations

import os

# --- Defensive environment (BEFORE any db./config./middleware. import) --------
os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("DATABASE_PROVIDER", "sqlite")  # harmless; initialize() is bypassed anyway
os.environ.setdefault("SECRET_KEY", "***")

import pytest  # noqa: E402
import sqlalchemy as sa  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import QueuePool  # noqa: E402

from db.adapters.persistence_adapter import PersistenceAdapter  # noqa: E402
from middleware.multi_tenant import tenant_isolation_filter  # noqa: E402

# ---------------------------------------------------------------------------
# Tenant descriptions (research template: two independent tenants + an admin)
# ---------------------------------------------------------------------------

TENANT_A = {
    "org": "org-alpha",
    "project": "proj-alpha",
    "user": "user-a",
    "claims": {
        "uid": "user-a",
        "email": "a@example.com",
        "role": "member",
        "project_id": "proj-alpha",
        "realm_roles": [],
    },
}

TENANT_B = {
    "org": "org-beta",
    "project": "proj-beta",
    "user": "user-b",
    "claims": {
        "uid": "user-b",
        "email": "b@example.com",
        "role": "member",
        "project_id": "proj-beta",
        "realm_roles": [],
    },
}

ADMIN_CLAIMS = {
    "uid": "root",
    "role": "platform-admin",
    "realm_roles": ["platform-admin"],
}

ROWS_PER_TENANT = 5


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def tenants() -> dict:
    """Two mutually hostile tenants plus the platform-admin exemption subject."""
    return {"a": TENANT_A, "b": TENANT_B, "admin": ADMIN_CLAIMS}


@pytest.fixture
def adapter(tmp_path_factory):
    """Real ``PersistenceAdapter`` on a throwaway SQLite file DB (FUNCTION scope).

    Function scope is chosen deliberately: the P3 stress test MUTATES rows
    (URL write-storm) and must not leak state into neighbouring tests. Cost is a
    few milliseconds of DDL on SQLite.

    ``initialize()`` is bypassed on purpose -- see module docstring.
    """
    db_path = tmp_path_factory.mktemp("isolation-db") / "isolation.sqlite3"
    instance = PersistenceAdapter()
    engine = sa.create_engine(
        f"sqlite:///{db_path}",
        poolclass=QueuePool,
        connect_args={"check_same_thread": False},
    )
    instance.engine = engine
    instance.session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    instance.metadata.create_all(engine)
    instance._is_initialized = True
    try:
        yield instance
    finally:
        engine.dispose()


@pytest.fixture
def seeded_deployments(adapter, tenants) -> dict:
    """Seed 5 deployments per tenant through Core inserts.

    Rows carry distinctive URLs (``https://<project>/<i>``) so any leakage is
    immediately attributable to its owner.
    """
    table = adapter.deployments_table
    seeds = [
        (tenants["a"], "a"),
        (tenants["b"], "b"),
    ]
    with adapter.session_factory() as session:
        for tenant, letter in seeds:
            for i in range(1, ROWS_PER_TENANT + 1):
                session.execute(
                    table.insert().values(
                        id=f"dep-{letter}-{i}",
                        user_id=tenant["user"],
                        project_id=tenant["project"],
                        platform="aws",
                        status="active",
                        url=f"https://{tenant['project']}/{i}",
                    )
                )
        session.commit()
    return {
        "alpha_ids": [f"dep-a-{i}" for i in range(1, ROWS_PER_TENANT + 1)],
        "beta_ids": [f"dep-b-{i}" for i in range(1, ROWS_PER_TENANT + 1)],
    }


# ---------------------------------------------------------------------------
# Helpers (plain functions, not fixtures)
# ---------------------------------------------------------------------------


def scoped_select(adapter, table, query: dict, user_info: dict, project_id: str) -> list:
    """Run ``table.select()`` constrained by the REAL tenant_isolation_filter.

    An EMPTY scoped query means "no pin applied" -> the select is unfiltered
    (that is exactly the behaviour GAP-1 documents).
    """
    scoped = tenant_isolation_filter(query, user_info, project_id)
    stmt = table.select()
    if scoped:
        stmt = stmt.filter_by(**scoped)
    with adapter.session_factory() as session:
        return [dict(row._mapping) for row in session.execute(stmt).fetchall()]


@pytest.fixture
def scoped_reader(adapter):
    """Expose :func:`scoped_select` bound to the current fixture adapter."""

    def _read(table, query: dict, user_info: dict, project_id: str) -> list:
        return scoped_select(adapter, table, query, user_info, project_id)

    return _read
