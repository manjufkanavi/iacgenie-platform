# SPDX-License-Identifier: MPL-2.0
"""Unit tests for PostgreSQLAdapter.get_project_team_members."""

from unittest.mock import AsyncMock, MagicMock, patch

from db.adapters.postgres_adapter import PostgreSQLAdapter


def _make_adapter(rows):
    """Build an initialized adapter wired to a mocked AsyncSession."""
    adapter = PostgreSQLAdapter()
    adapter._is_initialized = True
    adapter.async_engine = MagicMock()

    mock_session = AsyncMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    result = AsyncMock()
    result.fetchall = MagicMock(return_value=rows)
    mock_session.execute = AsyncMock(return_value=result)
    return adapter, mock_session


def _row(**overrides):
    """Row-like object exposing snake_case attributes."""
    fields = {
        "id": "tm-1",
        "user_id": "u-1",
        "project_id": "p-1",
        "email": "alice@example.com",
        "role": "admin",
        "permissions": ["read"],
        "is_active": True,
        "metadata": {},
    }
    fields.update(overrides)
    return MagicMock(**fields)


async def test_returns_rows_as_dicts_with_project_filter():
    """Rows map to snake_case dicts; SQL targets team_members scoped to project_id."""
    rows = [
        _row(id="tm-1", user_id="u-1", role="admin"),
        _row(id="tm-2", user_id="u-2", role="member", email="bob@example.com"),
    ]
    adapter, session = _make_adapter(rows)

    with patch("db.adapters.postgres_adapter.AsyncSession", return_value=session):
        members = await adapter.get_project_team_members("p-1")

    assert members == [
        {
            "id": "tm-1",
            "user_id": "u-1",
            "project_id": "p-1",
            "email": "alice@example.com",
            "role": "admin",
            "permissions": ["read"],
            "is_active": True,
            "metadata": {},
        },
        {
            "id": "tm-2",
            "user_id": "u-2",
            "project_id": "p-1",
            "email": "bob@example.com",
            "role": "member",
            "permissions": ["read"],
            "is_active": True,
            "metadata": {},
        },
    ]
    sql = str(session.execute.call_args.args[0])
    assert "team_members" in sql
    assert "project_id" in sql
    assert "created_at" in sql


async def test_returns_empty_list_when_no_members():
    """No rows -> empty list."""
    adapter, session = _make_adapter([])

    with patch("db.adapters.postgres_adapter.AsyncSession", return_value=session):
        members = await adapter.get_project_team_members("p-1")

    assert members == []


async def test_uninitialized_returns_empty_without_session():
    """Uninitialized adapter short-circuits before any session use."""
    adapter = PostgreSQLAdapter()
    adapter._is_initialized = False
    adapter.async_engine = MagicMock()

    mock_session = AsyncMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)

    with patch("db.adapters.postgres_adapter.AsyncSession", return_value=mock_session) as factory:
        members = await adapter.get_project_team_members("p-1")

    assert members == []
    factory.assert_not_called()
    mock_session.execute.assert_not_called()
