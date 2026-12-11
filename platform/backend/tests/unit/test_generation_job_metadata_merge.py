# SPDX-License-Identifier: MPL-2.0
"""Regression tests for the atomic generation_jobs.metadata merge (kanban t_4a784ef9).

generation_jobs.metadata suffered a lost-update storm: concurrent writers each
replaced the JSON column wholesale from stale snapshots, erasing each other's
keys (diagram stamps, approve audit trail). The fix merges metadata SQL-side
(``jsonb || patch`` minus popped keys) inside ONE UPDATE statement so
PostgreSQL serialises writers — see PostgreSQLAdapter.build_metadata_merge_sql
and PostgreSQLAdapter.merge_generation_job_metadata.
"""

import json
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.sql.elements import TextClause

from db.adapters.postgres_adapter import (
    PostgreSQLAdapter,
    build_metadata_merge_sql,
    coerce_metadata_dict,
)


class StatefulFakeDb:
    """In-memory stand-in applying SQL-side merge semantics in Python."""

    def __init__(self, initial: Dict[str, Any]):
        self.store: Dict[str, Any] = dict(initial)
        self.updates: List[tuple] = []
        self.merges: List[tuple] = []

    async def update_generation_job(self, job_id, payload):
        self.updates.append((job_id, payload))
        meta = payload.get("metadata", None)
        if isinstance(meta, dict):
            self.store.update(meta)  # emulates the adapter-side merge
        return True

    async def merge_generation_job_metadata(self, job_id, patch=None, pops=()):
        self.merges.append((job_id, patch, tuple(pops)))
        for k, v in (patch or {}).items():
            self.store[k] = v
        for k in pops or ():
            self.store.pop(k, None)
        return True


def _make_adapter():
    """Build an initialized adapter wired to a mocked AsyncSession (pattern
    copied from test_postgres_adapter_pyformat._make_adapter)."""
    adapter = PostgreSQLAdapter()
    adapter._is_initialized = True
    adapter.async_engine = MagicMock()

    mock_session = AsyncMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    result = AsyncMock()
    result.returns_rows = True
    result.fetchall = MagicMock(return_value=[])
    mock_session.execute = AsyncMock(return_value=result)
    mock_session.commit = AsyncMock()
    return adapter, mock_session


def test_build_metadata_merge_sql_patch_and_pops():
    sql, params = build_metadata_merge_sql(
        {"diagram_status": "ready"}, ("diagram_error", "diagram_svg_key")
    )
    assert "jsonb_typeof(metadata::jsonb)" in sql
    assert "|| CAST(:patch_json AS jsonb)" in sql
    assert " - :pop_0 - :pop_1" in sql
    # The concat group must be CLOSED before the first pop (pins
    # operator-precedence safety between ``||`` and ``-``).
    assert "END) || CAST(:patch_json AS jsonb)) - :pop_0" in sql
    assert params["patch_json"] == json.dumps({"diagram_status": "ready"}, default=str)
    assert params["pop_0"] == "diagram_error"
    assert params["pop_1"] == "diagram_svg_key"


def test_build_metadata_merge_sql_pops_only():
    for no_patch in (None, {}):
        sql, params = build_metadata_merge_sql(no_patch, ("diagram_error",))
        assert "||" not in sql
        assert "- :pop_0" in sql
        assert "patch_json" not in params


def test_coerce_metadata_dict():
    payload = {"diagram_status": "ready"}
    assert coerce_metadata_dict(payload) is payload
    assert coerce_metadata_dict(b'{"diagram_status": "ready"}') == payload
    assert coerce_metadata_dict('{"diagram_status": "ready"}') == payload
    assert coerce_metadata_dict("") is None
    assert coerce_metadata_dict("not json") is None
    assert coerce_metadata_dict("[1,2]") is None
    assert coerce_metadata_dict(None) is None
    assert coerce_metadata_dict(123) is None


async def test_update_generation_job_merges_metadata_instead_of_replacing():
    adapter, session = _make_adapter()
    with patch("db.adapters.postgres_adapter.AsyncSession", return_value=session):
        ok = await adapter.update_generation_job(
            "j1", {"status": "completed", "metadata": {"diagram_status": "ready"}}
        )
    assert ok is True
    assert session.execute.await_count == 2
    # First call: ORM update WITHOUT the metadata column (never clobbered).
    first_stmt = session.execute.call_args_list[0].args[0]
    compiled = str(first_stmt.compile())
    assert "status" in compiled
    assert "metadata" not in compiled
    # Second call: raw TextClause running the SQL-side merge.
    second_stmt = session.execute.call_args_list[1].args[0]
    assert isinstance(second_stmt, TextClause)
    assert "jsonb_typeof" in str(second_stmt.text)
    second_params = session.execute.call_args_list[1].args[1]
    assert "diagram_status" in second_params["patch_json"]
    assert session.commit.await_count == 1


async def test_update_generation_job_legacy_wholesale_when_uncoercible():
    adapter, session = _make_adapter()
    with patch("db.adapters.postgres_adapter.AsyncSession", return_value=session):
        ok = await adapter.update_generation_job("j1", {"metadata": None})
    assert ok is True
    # Un-coercible payload falls back to the legacy wholesale ORM write;
    # no TextClause merge is issued at all.
    assert session.execute.await_count == 1
    stmt = session.execute.call_args.args[0]
    assert not isinstance(stmt, TextClause)
    assert "metadata=" in str(stmt.compile())


async def test_merge_generation_job_metadata_noop():
    adapter, session = _make_adapter()
    with patch("db.adapters.postgres_adapter.AsyncSession", return_value=session):
        ok = await adapter.merge_generation_job_metadata("j1")
    assert ok is True
    session.execute.assert_not_awaited()


async def test_merge_generation_job_metadata_patch_and_pops():
    adapter, session = _make_adapter()
    with patch("db.adapters.postgres_adapter.AsyncSession", return_value=session):
        ok = await adapter.merge_generation_job_metadata(
            "j1", {"diagram_status": "ready"}, ("diagram_error",)
        )
    assert ok is True
    session.execute.assert_awaited_once()
    stmt = session.execute.call_args.args[0]
    assert isinstance(stmt, TextClause)
    assert "- :pop_0" in str(stmt.text)
    params = session.execute.call_args.args[1]
    assert params["job_id"] == "j1"
    assert "patch_json" in params
    session.commit.assert_awaited_once()


def test_finalize_stale_snapshot_preserves_diagram_and_approve_stamps():
    pytest.skip("lands with RUN B writer rerouting")
