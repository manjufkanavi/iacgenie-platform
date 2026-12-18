# SPDX-License-Identifier: MPL-2.0
"""Unit tests for the pyformat -> SQLAlchemy named-bind rewrite in PostgreSQLAdapter."""

import re

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import asyncpg as pg_asyncpg
from sqlalchemy.sql.elements import TextClause

from db.adapters.postgres_adapter import (
    PostgreSQLAdapter,
    _PYFORMAT_RE,
    _to_named_binds,
)

#: Any ':name'-shaped token left in DRIVER sql is what made asyncpg answer
#: "syntax error at or near ':'" (kanban t_07be00c0). '::cast' text never
#: matches: its second colon is preceded by ':' (lookbehind) and its first
#: colon is followed by ':' (lookahead).
_STRAY_BIND_RE = re.compile(r"(?<![:\w$\\]):[\w$]+(?![:\w$])")


def _compile_for_asyncpg(sql_text: str) -> str:
    """Compile through the REAL asyncpg dialect - what the driver receives."""
    return str(text(sql_text).compile(dialect=pg_asyncpg.dialect()))


def _make_adapter(returns_rows=True):
    """Build an initialized adapter wired to a mocked AsyncSession."""
    adapter = PostgreSQLAdapter()
    adapter._is_initialized = True
    adapter.async_engine = MagicMock()

    mock_session = AsyncMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    result = AsyncMock()
    result.returns_rows = returns_rows
    result.fetchall = MagicMock(return_value=[{"id": 1}, {"id": 2}])
    mock_session.execute = AsyncMock(return_value=result)
    mock_session.commit = AsyncMock()
    return adapter, mock_session


async def test_notifications_shape_rewritten_to_named_binds():
    """Notifications router SQL: %(user_id)s/%(limit)s/%(offset)s -> :user_id/:limit/:offset."""
    adapter, session = _make_adapter(returns_rows=True)
    query = (
        "SELECT id, title FROM notifications "
        "WHERE user_id = %(user_id)s "
        "ORDER BY created_at DESC, id DESC "
        "LIMIT %(limit)s OFFSET %(offset)s"
    )
    params = {"user_id": "u-1", "limit": 20, "offset": 0}

    with patch("db.adapters.postgres_adapter.AsyncSession", return_value=session):
        rows = await adapter.execute_query(query, params)

    assert rows == [{"id": 1}, {"id": 2}]
    clause = session.execute.call_args.args[0]
    assert isinstance(clause, TextClause)
    sql = str(clause.text)
    assert ":user_id" in sql
    assert ":limit" in sql
    assert ":offset" in sql
    assert "%(" not in sql
    # Params dict flows through unchanged.
    assert session.execute.call_args.args[1] == {"user_id": "u-1", "limit": 20, "offset": 0}


async def test_ilike_param_value_with_percent_is_preserved():
    """Drift ILIKE shape: '%' inside a param VALUE must never be rewritten."""
    adapter, session = _make_adapter(returns_rows=True)
    query = (
        "SELECT id FROM drift_events "
        "WHERE resource_address ILIKE %(address_pattern)s ESCAPE '\\'"
    )
    params = {"address_pattern": "%foo%"}

    with patch("db.adapters.postgres_adapter.AsyncSession", return_value=session):
        await adapter.execute_query(query, params)

    clause = session.execute.call_args.args[0]
    sql = str(clause.text)
    assert ":address_pattern" in sql
    assert "%(" not in sql
    passed_params = session.execute.call_args.args[1]
    assert passed_params["address_pattern"] == "%foo%"
    assert passed_params["address_pattern"].encode() == b"%foo%"


async def test_named_bind_sql_passes_through_byte_identical_and_rewrite_is_idempotent():
    """Already-:name SQL is untouched; applying the rewrite twice equals once."""
    adapter, session = _make_adapter(returns_rows=True)
    query = "SELECT id FROM projects WHERE owner_id = :owner_id LIMIT :limit"
    params = {"owner_id": "u-1", "limit": 5}

    with patch("db.adapters.postgres_adapter.AsyncSession", return_value=session):
        await adapter.execute_query(query, params)

    sql = str(session.execute.call_args.args[0].text)
    assert sql == query  # byte-identical passthrough

    pyformat = "SELECT %(a)s, %(b_two)s FROM t WHERE c = %(c3)s"
    once = _PYFORMAT_RE.sub(r":\1", pyformat)
    twice = _PYFORMAT_RE.sub(r":\1", once)
    assert once == twice
    assert once == "SELECT :a, :b_two FROM t WHERE c = :c3"


async def test_literal_percents_are_preserved():
    """LIKE '%foo%', '100%%', bare %s must not match the rewrite regex."""
    adapter, session = _make_adapter(returns_rows=True)
    query = "SELECT count(*) FROM t WHERE name LIKE '%foo%' OR pct > '100%%' AND raw = %s"

    with patch("db.adapters.postgres_adapter.AsyncSession", return_value=session):
        await adapter.execute_query(query, {"raw": 1})

    sql = str(session.execute.call_args.args[0].text)
    assert sql == query


async def test_execute_command_dml_rewrites_and_commits():
    """DML via execute_command: returns_rows=False -> commit called, returns None."""
    adapter, session = _make_adapter(returns_rows=False)
    command = "UPDATE audit_log SET checked_at = %(now)s WHERE id = %(row_id)s"
    params = {"now": "2024-01-01T00:00:00Z", "row_id": 7}

    with patch("db.adapters.postgres_adapter.AsyncSession", return_value=session):
        result = await adapter.execute_command(command, params)

    assert result is None
    sql = str(session.execute.call_args.args[0].text)
    assert ":now" in sql and ":row_id" in sql
    assert "%(" not in sql
    session.commit.assert_called_once()


async def test_uninitialized_adapter_returns_none_without_touching_session():
    """Uninitialized adapter short-circuits before any session use."""
    adapter = PostgreSQLAdapter()
    adapter._is_initialized = False
    adapter.async_engine = MagicMock()

    mock_session = AsyncMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)

    with patch("db.adapters.postgres_adapter.AsyncSession", return_value=mock_session) as factory:
        result = await adapter.execute_query("SELECT %(x)s", {"x": 1})

    assert result is None
    factory.assert_not_called()
    mock_session.execute.assert_not_called()


# ---------------------------------------------------------------------------
# kanban t_07be00c0: ::jsonb-cast params must survive the bind rewrite
# ---------------------------------------------------------------------------
# SQLAlchemy 2.0 recognises text() binds with a trailing (?![:\w$]) lookahead
# so PostgreSQL '::' casts are never eaten - but that also means ':inv::jsonb'
# is NOT a bind and reaches asyncpg verbatim -> PostgresSyntaxError "syntax
# error at or near ':'". The adapter now separates the bind from the cast.


def test_jsonb_cast_pyformat_converts_to_spaced_bind():
    """%(inventory)s::jsonb -> ':inventory ::jsonb', never ':inventory::jsonb'."""
    out = _to_named_binds(
        "INSERT INTO cm_bindings (inventory) VALUES (%(inventory)s::jsonb)"
    )
    assert out == "INSERT INTO cm_bindings (inventory) VALUES (:inventory ::jsonb)"


def test_jsonb_cast_statement_compiles_with_every_param_bound():
    """The failing shape end-to-end at SQL level: $n placeholders, casts kept."""
    query = (
        "INSERT INTO cm_bindings (id, inventory, config) "
        "VALUES (%(id)s, %(inventory)s::jsonb, %(config)s::jsonb) RETURNING id"
    )
    compiled_clause = text(_to_named_binds(query)).compile(dialect=pg_asyncpg.dialect())
    compiled = str(compiled_clause)
    assert set(compiled_clause.params) == {"id", "inventory", "config"}
    assert "::jsonb" in compiled
    assert not _STRAY_BIND_RE.search(compiled), compiled


async def test_execute_query_wires_cast_fix_into_the_session_clause():
    """Adapter-level proof: the TextClause handed to the session is bindable."""
    adapter, session = _make_adapter(returns_rows=True)
    query = (
        "UPDATE cm_bindings SET inventory = %(inventory)s::jsonb "
        "WHERE project_id = %(project_id)s AND id = %(binding_id)s"
    )
    params = {"inventory": "{}", "project_id": "p1", "binding_id": "b1"}

    with patch("db.adapters.postgres_adapter.AsyncSession", return_value=session):
        await adapter.execute_query(query, params)

    sql = str(session.execute.call_args.args[0].text)
    assert ":inventory ::jsonb" in sql
    compiled = _compile_for_asyncpg(sql)
    assert not _STRAY_BIND_RE.search(compiled), compiled
    # Params flow through untouched - the rewrite only touches SQL text.
    assert session.execute.call_args.args[1] == params


def test_handwritten_named_bind_cast_is_separated_too():
    """Direct ':name::cast' SQL (no pyformat) gets the same treatment."""
    out = _to_named_binds("UPDATE t SET c = :inv::jsonb WHERE id = :rid")
    assert out == "UPDATE t SET c = :inv ::jsonb WHERE id = :rid"


def test_chained_casts_and_quoted_literals_are_untouched():
    """Only a colon-INITIATED word directly followed by '::' may move."""
    chained = "SELECT a::text::jsonb FROM t WHERE x = %(v)s"
    assert _to_named_binds(chained) == "SELECT a::text::jsonb FROM t WHERE x = :v"
    literal = "ALTER TABLE t ADD COLUMN c JSONB DEFAULT '{}'::jsonb"
    assert _to_named_binds(literal) == literal


def test_cast_fix_is_idempotent():
    """Applying the rewrite twice equals once (spaced text no longer matches)."""
    query = "INSERT INTO t (a, b) VALUES (%(a)s::jsonb, %(b)s::text)"
    once = _to_named_binds(query)
    assert _to_named_binds(once) == once


async def test_returning_dml_is_committed_not_just_fetched():
    """INSERT ... RETURNING must PERSIST: fetch the rows AND commit (t_07be00c0).

    The live integration test caught the old shape: rows were fetched but the
    transaction was never committed, so the session close rolled the write
    back - POST /bindings answered ``persisted: true`` for a row that had
    vanished, and every other RETURNING writer through this chokepoint
    (cm_runs, fact snapshots, monitoring schedules) lost its row the same way.
    """
    adapter, session = _make_adapter(returns_rows=True)
    query = (
        "INSERT INTO cm_bindings (id, inventory) "
        "VALUES (%(id)s, %(inventory)s::jsonb) RETURNING id"
    )

    with patch("db.adapters.postgres_adapter.AsyncSession", return_value=session):
        rows = await adapter.execute_query(query, {"id": "b1", "inventory": "{}"})

    assert rows == [{"id": 1}, {"id": 2}]  # mocked fetchall payload flows out
    session.commit.assert_called_once()
