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
import sys
import types
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.sql.elements import TextClause

from db.adapters.postgres_adapter import (
    PostgreSQLAdapter,
    build_metadata_merge_sql,
    coerce_metadata_dict,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # platform/backend

from modules.workflow_engine.orchestrator import WorkflowOrchestrator  # noqa: E402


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


class FakeRecorder:
    """Records only the broadcasts ``_finalize`` emits (copied from
    test_e2e_generator_fixes.py)."""

    def __init__(self):
        self.complete: List[tuple] = []
        self.review: List[tuple] = []
        self.failed: List[tuple] = []

    def broadcast_session_complete(self, session_id, status, files=None):
        self.complete.append((session_id, status, files))

    def broadcast_human_review(self, session_id, reason, **extra):
        self.review.append((session_id, reason, extra))

    def broadcast_session_failed(self, session_id, error):
        self.failed.append((session_id, error))

    def broadcast_phase_transition(self, session_id, frm, to):
        return 1


class FakeSessionManager:
    async def get_session(self, session_id):
        return None

    async def set_error(self, session_id, message):
        return None


class FakePersister:
    async def upload_artifact(self, **kwargs):
        return None


class FakePersistenceAdapter:
    def update_session_status(self, **kwargs):
        return None


def _fake_module(name: str, **attrs) -> types.ModuleType:
    mod = types.ModuleType(name)
    for key, value in attrs.items():
        setattr(mod, key, value)
    return mod


async def test_finalize_stale_snapshot_preserves_diagram_and_approve_stamps(monkeypatch):
    """Lost-update storm guard: a stale graph-state snapshot must never
    resurrect foreign-owned keys over fresh DB-side audit stamps."""
    db = StatefulFakeDb(
        {
            "diagram_status": "ready",
            "diagram_artifact_key": "dk",
            "diagram_svg_key": "sk",
            "diagram_generated_at": "2026-12-11T14:47:00+00:00",
            "approved_diagram_key": "dk",
            "human_review_decision": "approved",
            "human_review_decided_at": "2026-12-11T14:48:17+00:00",
        }
    )

    monkeypatch.setitem(
        sys.modules, "db.db_provider", _fake_module("db.db_provider", db_provider=db)
    )
    monkeypatch.setitem(
        sys.modules,
        "modules.workflow_engine.session_manager",
        _fake_module(
            "modules.workflow_engine.session_manager", session_manager=FakeSessionManager()
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "modules.artifact_store.artifact_persister",
        _fake_module(
            "modules.artifact_store.artifact_persister", artifact_persister=FakePersister()
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "db.adapters.persistence_adapter",
        _fake_module(
            "db.adapters.persistence_adapter", persistence_adapter=FakePersistenceAdapter()
        ),
    )

    orch = WorkflowOrchestrator(
        postgres_url=None,
        event_broadcast=FakeRecorder(),
        agent_executor=None,
        tofu_runner=None,
    )

    await orch._finalize(
        "sess-x",
        {
            "status": "completed",
            "generated_code": "",
            "metadata": {
                "model": "m1",
                "provider": "openai",
                "diagram_status": "STALE-EVIL",
                "approved_diagram_key": "STALE-EVIL",
                "last_heartbeat": "old",
            },
        },
    )

    # Every DB-side stamp survived with its ORIGINAL value.
    assert db.store["diagram_status"] == "ready"
    assert db.store["diagram_artifact_key"] == "dk"
    assert db.store["diagram_svg_key"] == "sk"
    assert db.store["diagram_generated_at"] == "2026-12-11T14:47:00+00:00"
    assert db.store["approved_diagram_key"] == "dk"
    assert db.store["human_review_decision"] == "approved"
    assert db.store["human_review_decided_at"] == "2026-12-11T14:48:17+00:00"

    # The run's own keys got merged in from the snapshot.
    assert db.store["model"] == "m1"
    assert db.store["provider"] == "openai"
    assert db.store["last_heartbeat"] == "old"

    # Stale foreign values never rode along in ANY recorded merge.
    assert db.merges, "finalize must issue at least one metadata merge"
    for _job_id, patch_arg, _pops in db.merges:
        assert "STALE-EVIL" not in list((patch_arg or {}).values())
