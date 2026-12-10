# SPDX-License-Identifier: MPL-2.0
"""QA VFY-1.7 FINDING A - persistent (Postgres) LangGraph checkpointer.

Regression coverage for ``modules/workflow_engine/checkpoint_saver.py``:
given a postgres URL, ``get_checkpointer_async()`` must return a pooled
``AsyncPostgresSaver`` (an approve performed in the API process has to be
resumable inside the Celery worker), while every failure mode still degrades
to the historic ``MemorySaver`` singleton.

All Postgres interaction is mocked - no live database is required.
"""

import asyncio
import logging

import pytest

from langgraph.checkpoint.memory import MemorySaver

import langgraph.checkpoint.postgres.aio as lg_pg_aio
import psycopg_pool

from modules.workflow_engine import checkpoint_saver as cs


PG_URL = "postgresql://iacgenie:devpassword@127.0.0.1:5432/iacgenie"


class FakePool:
    """Stand-in for psycopg_pool.AsyncConnectionPool."""

    instances: list = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.closed = False
        self.open_kwargs: list = []
        FakePool.instances.append(self)

    async def open(self, wait=False, timeout=None):
        self.open_kwargs.append({"wait": wait, "timeout": timeout})

    def close(self):
        self.closed = True
        return None  # sync close keeps teardown assertions deterministic


class FakeSaver:
    """Stand-in for langgraph.checkpoint.postgres.aio.AsyncPostgresSaver."""

    instances: list = []

    def __init__(self, conn, pipe=None, serde=None):
        self.conn = conn
        self.setup_calls = 0
        FakeSaver.instances.append(self)

    async def setup(self):
        self.setup_calls += 1


@pytest.fixture(autouse=True)
def isolated_state(monkeypatch):
    """Fresh module singletons + recorder fakes for every test."""
    FakePool.instances.clear()
    FakeSaver.instances.clear()
    monkeypatch.setattr(psycopg_pool, "AsyncConnectionPool", FakePool)
    monkeypatch.setattr(lg_pg_aio, "AsyncPostgresSaver", FakeSaver)
    cs.reset_checkpointer()
    yield
    cs.reset_checkpointer()


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Scrub Postgres-ish env vars - importing the package loads the repo .env."""
    for var in (
        "LANGGRAPH_CHECKPOINT_URL",
        "CHECKPOINTS_DATABASE_URL",
        "DATABASE_URL",
        "DATABASE_PROVIDER",
        "POSTGRES_HOST",
        "POSTGRES_PORT",
        "POSTGRES_DB",
        "POSTGRES_DATABASE",
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "POSTGRES_SSL_MODE",
    ):
        monkeypatch.delenv(var, raising=False)


# --------------------------------------------------------------------------
# Postgres path
# --------------------------------------------------------------------------


async def test_postgres_saver_is_used_when_url_is_given():
    saver = await cs.get_checkpointer_async(PG_URL)

    assert isinstance(saver, FakeSaver)
    assert not isinstance(saver, MemorySaver)
    # Pool is built from the very URL the orchestrator was constructed with.
    assert len(FakePool.instances) == 1
    assert FakePool.instances[0].kwargs["conninfo"] == PG_URL
    # Autocommit + no prepared statements mirror PostgresSaver.from_connection_string().
    assert FakePool.instances[0].kwargs["kwargs"] == {
        "autocommit": True,
        "prepare_threshold": 0,
    }
    # The pool must actually be opened, otherwise every checkout fails.
    assert FakePool.instances[0].open_kwargs == [{"wait": True, "timeout": 10.0}]
    # Schema bootstrap ran exactly once, before the saver was handed out.
    assert saver.setup_calls == 1


async def test_saver_is_a_process_wide_singleton_per_configuration():
    first = await cs.get_checkpointer_async(PG_URL)
    second = await cs.get_checkpointer_async(PG_URL)

    assert first is second
    assert len(FakePool.instances) == 1
    assert first.setup_calls == 1


def test_saver_is_rebuilt_for_a_different_event_loop():
    """Pooled connections belong to the loop that opened them.

    The Celery worker reuses one loop per process and uvicorn has one loop for
    the process, but a stale pool bound to a dead loop must never be reused.
    """

    def _acquire_in_own_loop():
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(cs.get_checkpointer_async(PG_URL))
        finally:
            loop.close()

    first = _acquire_in_own_loop()
    second = _acquire_in_own_loop()

    assert first is not second
    assert len(FakePool.instances) == 2
    assert FakePool.instances[0].closed is True, "old pool must be disposed"


async def test_explicit_none_keeps_the_memory_saver():
    saver = await cs.get_checkpointer_async(None)

    assert isinstance(saver, MemorySaver)
    assert FakePool.instances == [], "no pool may be built without a URL"


async def test_switching_backends_rebuilds_the_singleton():
    memory_first = await cs.get_checkpointer_async(None)
    postgres_second = await cs.get_checkpointer_async(PG_URL)

    assert isinstance(memory_first, MemorySaver)
    assert isinstance(postgres_second, FakeSaver)
    assert memory_first is not postgres_second


# --------------------------------------------------------------------------
# Fallbacks
# --------------------------------------------------------------------------


async def test_falls_back_to_memory_when_pool_creation_raises(monkeypatch, caplog):
    def boom(**kwargs):
        raise OSError("connection refused")

    monkeypatch.setattr(psycopg_pool, "AsyncConnectionPool", boom)

    with caplog.at_level(logging.WARNING):
        saver = await cs.get_checkpointer_async(PG_URL)

    assert isinstance(saver, MemorySaver)
    assert "Falling back to in-memory" in caplog.text


async def test_falls_back_to_memory_and_releases_pool_when_open_fails():
    class BrokenPool(FakePool):
        async def open(self, wait=False, timeout=None):
            raise TimeoutError("pool initialization incomplete after 10.0 sec")

    import psycopg_pool as _pp

    original = _pp.AsyncConnectionPool
    _pp.AsyncConnectionPool = BrokenPool
    try:
        saver = await cs.get_checkpointer_async(PG_URL)
    finally:
        _pp.AsyncConnectionPool = original

    assert isinstance(saver, MemorySaver)
    assert FakePool.instances[0].closed is True, "half-built pool must be released"


async def test_falls_back_to_memory_when_setup_raises(caplog):
    class BrokenSaver(FakeSaver):
        async def setup(self):
            raise RuntimeError("insufficient privileges")

    original = lg_pg_aio.AsyncPostgresSaver
    lg_pg_aio.AsyncPostgresSaver = BrokenSaver
    try:
        with caplog.at_level(logging.WARNING):
            saver = await cs.get_checkpointer_async(PG_URL)
    finally:
        lg_pg_aio.AsyncPostgresSaver = original

    assert isinstance(saver, MemorySaver)
    assert FakePool.instances[0].closed is True
    assert "Falling back to in-memory" in caplog.text


# --------------------------------------------------------------------------
# Sync wrapper
# --------------------------------------------------------------------------


def test_sync_wrapper_bootstraps_outside_an_event_loop():
    saver = cs.get_checkpointer(PG_URL)

    assert isinstance(saver, FakeSaver)
    assert saver.setup_calls == 1


async def test_sync_wrapper_inside_a_loop_warns_instead_of_binding_a_dead_pool(caplog):
    with caplog.at_level(logging.WARNING):
        saver = cs.get_checkpointer(PG_URL)

    assert isinstance(saver, MemorySaver)
    assert FakePool.instances == [], "no pool may be opened from the sync path"
    assert "get_checkpointer_async()" in caplog.text


# --------------------------------------------------------------------------
# Reset / cleanup
# --------------------------------------------------------------------------


async def test_reset_checkpointer_disposes_the_pool():
    await cs.get_checkpointer_async(PG_URL)
    pool = FakePool.instances[0]

    cs.reset_checkpointer()

    assert pool.closed is True
    rebuilt = await cs.get_checkpointer_async(PG_URL)
    assert rebuilt is not None
    assert len(FakePool.instances) == 2
    assert FakePool.instances[1] is not pool


async def test_cleanup_checkpointer_disposes_the_pool():
    await cs.get_checkpointer_async(PG_URL)
    pool = FakePool.instances[0]

    cs.cleanup_checkpointer()

    assert pool.closed is True
    assert isinstance(await cs.get_checkpointer_async(None), MemorySaver)


def test_reset_without_any_saver_is_harmless():
    cs.reset_checkpointer()
    cs.cleanup_checkpointer()


# --------------------------------------------------------------------------
# URL derivation used to wire the orchestrator
# --------------------------------------------------------------------------


def test_resolver_prefers_dedicated_override_env(monkeypatch):
    monkeypatch.setenv(
        "LANGGRAPH_CHECKPOINT_URL", "postgresql://ckpt@ckpthost:5432/ckpts"
    )
    monkeypatch.setenv("DATABASE_URL", "postgresql://ignored@h:5432/db")

    assert cs.resolve_checkpoint_postgres_url() == "postgresql://ckpt@ckpthost:5432/ckpts"


def test_resolver_accepts_postgres_database_url(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql://app:pw@db:5432/iacgenie")

    assert cs.resolve_checkpoint_postgres_url() == "postgresql://app:pw@db:5432/iacgenie"


def test_resolver_builds_dsn_from_postgres_settings(monkeypatch):
    monkeypatch.setenv("DATABASE_PROVIDER", "postgres")
    monkeypatch.setenv("POSTGRES_HOST", "postgres")
    monkeypatch.setenv("POSTGRES_PORT", "5432")
    monkeypatch.setenv("POSTGRES_DATABASE", "iacgenie")
    monkeypatch.setenv("POSTGRES_USER", "ia cgenie")
    monkeypatch.setenv("POSTGRES_PASSWORD", "p@ss:w/ord")
    monkeypatch.setenv("POSTGRES_SSL_MODE", "prefer")

    url = cs.resolve_checkpoint_postgres_url()

    assert url == (
        "postgresql://ia%20cgenie:p%40ss%3Aw%2Ford@postgres:5432/iacgenie?sslmode=prefer"
    )


def test_resolver_supports_postgres_db_alias(monkeypatch):
    """The checked-in .env spells the database POSTGRES_DB, not POSTGRES_DATABASE."""
    monkeypatch.setenv("POSTGRES_HOST", "127.0.0.1")
    monkeypatch.setenv("POSTGRES_DB", "iacgenie")
    monkeypatch.setenv("POSTGRES_USER", "iacgenie")

    assert cs.resolve_checkpoint_postgres_url() == (
        "postgresql://iacgenie@127.0.0.1:5432/iacgenie"
    )


def test_resolver_returns_none_without_postgres_signals():
    assert cs.resolve_checkpoint_postgres_url() is None
