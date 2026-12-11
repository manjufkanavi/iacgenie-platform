# SPDX-License-Identifier: MPL-2.0
"""Unit tests for the pyformat -> SQLAlchemy named-bind rewrite in PostgreSQLAdapter."""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from sqlalchemy.sql.elements import TextClause

from db.adapters.postgres_adapter import PostgreSQLAdapter, _PYFORMAT_RE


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
