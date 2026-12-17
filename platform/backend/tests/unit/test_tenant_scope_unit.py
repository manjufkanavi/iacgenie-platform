# SPDX-License-Identifier: MPL-2.0
"""Unit tests for :mod:`db.tenant_scope` - the RLS pinning bridge (F8.2 Phase B).

No PostgreSQL is required: the interesting contracts here are the INPUT GUARDS
(a tenant id that is not a UUID must never reach ``set_config``), the
dialect discrimination (SQLite has no RLS, so pinning is skipped rather than
faked) and the graceful degradation of the membership lookups when the tenancy
schema is absent. The engine-level behaviour is proven by migration 043 plus
``scripts/shadow_read_verification.py``.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_tenant_scope_unit.py -q
"""

from __future__ import annotations

import uuid

import pytest

from db.tenant_scope import (
    CURRENT_ORG_SETTING,
    OrgScopeError,
    lookup_org_for_project,
    normalize_org_id,
    org_scope,
    org_scope_sync,
    resolve_org_for_project,
    resolve_org_for_user,
    supports_rls,
)

ORG = "11111111-1111-1111-1111-111111111111"


class _FakeDialect:
    def __init__(self, name: str) -> None:
        self.name = name


class _FakeEngine:
    """Minimal stand-in exposing only what :func:`supports_rls` inspects."""

    def __init__(self, dialect: str) -> None:
        self.dialect = _FakeDialect(dialect)


# ---------------------------------------------------------------------------
# Input guard
# ---------------------------------------------------------------------------


def test_normalize_accepts_uuid_strings_in_any_canonical_form():
    raw = uuid.UUID(ORG)
    assert normalize_org_id(raw) == ORG
    assert normalize_org_id(ORG.upper()) == ORG
    assert normalize_org_id(f"  {ORG}  ") == ORG


@pytest.mark.parametrize("bad", [None, "", "not-a-uuid", "../../etc/passwd", 12345, "']) ; --"])
def test_normalize_refuses_anything_that_is_not_a_uuid(bad):
    with pytest.raises(OrgScopeError):
        normalize_org_id(bad)


def test_setting_name_is_namespaced_so_it_cannot_collide_with_server_gucs():
    assert CURRENT_ORG_SETTING == "app.current_org_id"
    assert CURRENT_ORG_SETTING.startswith("app.")


# ---------------------------------------------------------------------------
# Dialect discrimination
# ---------------------------------------------------------------------------


def test_supports_rls_only_for_postgresql():
    assert supports_rls(_FakeEngine("postgresql")) is True
    assert supports_rls(_FakeEngine("sqlite")) is False
    assert supports_rls(object()) is False


# ---------------------------------------------------------------------------
# Scope lifecycle (fake engines - no database involved)
# ---------------------------------------------------------------------------


class _RecordingTransaction:
    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    async def __aenter__(self):  # pragma: no cover - symmetry only
        return self

    async def __aexit__(self, *_exc):  # pragma: no cover
        return False


class _RecordingConnection:
    def __init__(self, engine) -> None:
        self._engine = engine
        self.statements: list = []
        self.transaction = _RecordingTransaction()

    async def begin(self):
        return self.transaction

    async def execute(self, statement, parameters=None):
        self.statements.append((str(statement), parameters))

        class _Result:
            def fetchone(self_inner):
                return None

        return _Result()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False


class _RecordingAsyncEngine:
    def __init__(self, dialect: str = "postgresql") -> None:
        self.dialect = _FakeDialect(dialect)
        self.connections: list[_RecordingConnection] = []

    def connect(self):
        connection = _RecordingConnection(self)
        self.connections.append(connection)
        return connection


@pytest.mark.asyncio
async def test_org_scope_pins_the_setting_inside_an_explicit_transaction():
    engine = _RecordingAsyncEngine("postgresql")
    async with org_scope(ORG, engine=engine) as connection:
        assert connection is engine.connections[0]
    statement, parameters = engine.connections[0].statements[0]
    assert "set_config" in statement
    assert parameters == {"setting": CURRENT_ORG_SETTING, "value": ORG}
    assert engine.connections[0].transaction.commits == 1
    assert engine.connections[0].transaction.rollbacks == 0


@pytest.mark.asyncio
async def test_org_scope_rolls_back_and_reraises_on_failure():
    engine = _RecordingAsyncEngine("postgresql")
    with pytest.raises(RuntimeError):
        async with org_scope(ORG, engine=engine):
            raise RuntimeError("boom")
    assert engine.connections[0].transaction.rollbacks == 1
    assert engine.connections[0].transaction.commits == 0


@pytest.mark.asyncio
async def test_org_scope_pins_nothing_on_sqlite_but_still_yields_a_connection():
    engine = _RecordingAsyncEngine("sqlite")
    async with org_scope(ORG, engine=engine) as connection:
        assert connection is engine.connections[0]
    assert engine.connections[0].statements == []


@pytest.mark.asyncio
async def test_org_scope_rejects_a_bad_tenant_before_touching_the_pool():
    engine = _RecordingAsyncEngine("postgresql")
    with pytest.raises(OrgScopeError):
        async with org_scope("", engine=engine):
            pytest.fail("must not open a scope for an empty tenant")
    assert engine.connections == []


def test_sync_scope_requires_a_resolvable_engine(monkeypatch):
    # A developer machine may well have a .env pointing at Postgres; the guard
    # under test is "no engine => refuse", so the resolver is pinned to None.
    monkeypatch.setattr("db.tenant_scope._shared_engine", lambda async_pref=False: None)
    with pytest.raises(OrgScopeError):
        with org_scope_sync(ORG, engine=None):
            pytest.fail("no engine configured - must refuse rather than run unscoped")


# ---------------------------------------------------------------------------
# Membership lookups degrade to None instead of raising
# ---------------------------------------------------------------------------


def test_resolve_helpers_short_circuit_without_input(monkeypatch):
    assert resolve_org_for_user("") is None
    assert resolve_org_for_project(None) is None
    # No engine resolvable => None (callers read that as "no tenant context"),
    # never an exception escaping into a request path.
    monkeypatch.setattr("db.tenant_scope._shared_engine", lambda async_pref=False: None)
    assert resolve_org_for_user("someone") is None
    assert resolve_org_for_project("proj-1") is None


# ---------------------------------------------------------------------------
# lookup_org_for_project — adapter result unwrapping (kanban T8 E2E regression)
# ---------------------------------------------------------------------------


class _NestedListAdapter:
    """Reproduces the REAL PostgreSQLAdapter shape that bit live on the dev stack.

    ``execute_query`` hands the column back wrapped in residual list/tuple
    nesting (``rows[0] == [(UUID(...),)]``). A naive ``str()`` of the extracted
    value then yields ``"(UUID('...'),)"`` — which asyncpg rejects as an invalid
    UUID, so the drift ledger row is silently lost. The fake adapters used by
    the other tests return a clean scalar, which is exactly why this only ever
    surfaced in production.
    """

    def __init__(self, org):
        self._org = org

    def execute_query(self, sql, params=None):
        return [[(self._org,)]]


class _CleanListAdapter:
    """The well-behaved shape: one dict row keyed by column name."""

    def __init__(self, org):
        self._org = org

    def execute_query(self, sql, params=None):
        return [{"org_id": self._org}]


class _RowMapping:
    """Stands in for SQLAlchemy's ``RowMapping`` — a mapping that is NOT a dict."""

    def __init__(self, data):
        self._data = data

    def get(self, key, default=None):
        return self._data.get(key, default)


class _Row:
    """Stands in for a SQLAlchemy ``Row``: has a non-dict ``_mapping``, no
    ``keys()``, and is neither a dict nor a list/tuple. Its str() is the
    tuple-ish "(UUID(...),)" that leaked into the UUID bind when the mapping
    branch was missed."""

    def __init__(self, org):
        self._mapping = _RowMapping({"org_id": org})

    def __str__(self):  # mirrors Row's tuple-like repr
        return f"({self._mapping.get('org_id')!r},)"


class _RowListAdapter:
    """Reproduces the EXACT live failure: the real PostgreSQLAdapter returns
    SQLAlchemy Rows, whose _mapping is a RowMapping (not a dict)."""

    def __init__(self, org):
        self._org = org

    def execute_query(self, sql, params=None):
        return [_Row(self._org)]


async def test_lookup_org_for_project_unwraps_nested_adapter_results():
    org = uuid.UUID("22222222-2222-2222-2222-222222222222")
    result = await lookup_org_for_project(_NestedListAdapter(org), "proj-1")
    # Must be the BARE uuid string — never str() of a wrapped collection.
    assert result == str(org)
    assert result and not result.startswith("("), f"stringified tuple leaked: {result!r}"


async def test_lookup_org_for_project_reads_sqlalchemy_row_mapping():
    """The live bug: a SQLAlchemy Row whose _mapping is a RowMapping (NOT a
    dict). Pre-fix this fell through to str(Row) == '(UUID(...),)' and asyncpg
    rejected it, losing the drift ledger row."""
    org = uuid.UUID("44444444-4444-4444-4444-444444444444")
    result = await lookup_org_for_project(_RowListAdapter(org), "proj-1")
    assert result == str(org)
    assert result and not result.startswith("("), f"Row str leaked: {result!r}"


async def test_lookup_org_for_project_clean_shape_still_works():
    org = uuid.UUID("33333333-3333-3333-3333-333333333333")
    result = await lookup_org_for_project(_CleanListAdapter(org), "proj-1")
    assert result == str(org)


async def test_lookup_org_for_project_missing_row_is_none():
    class _Empty:
        def execute_query(self, sql, params=None):
            return []

    assert await lookup_org_for_project(_Empty(), "proj-1") is None
    assert await lookup_org_for_project(None, "proj-1") is None
