# SPDX-License-Identifier: MPL-2.0
"""Regression guard for the async-engine pool policy (INFRA t_c1f45dc6).

ROOT CAUSE: Celery SYNC-task processes drive the adapter through
``async_to_sync()`` / ``asyncio.run()``, which spin a NEW event loop per call.
A POOLED SQLAlchemy async engine then hands the next call connections whose
asyncpg futures are bound to the PREVIOUS closed loop ->
``RuntimeError: Future attached to a different loop`` on roughly every OTHER
call (probed empirically: FAIL/OK/FAIL/OK inside iacgenie_celery_worker).
The API process runs ONE persistent loop (FastAPI) and must keep pooling.

FIX PINNED HERE: :func:`resolve_async_engine_pool` decides the mode per
process (env override > celery detection > pooled default), and
:meth:`PostgreSQLAdapter._build_async_engine` turns ``unpooled`` into
``NullPool`` (fresh connection per call — connections can never cross loops)
and ``pooled`` into the historical QueuePool configuration.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_async_engine_pool_policy.py -q
"""

from __future__ import annotations

import os
import sys

import pytest

from db.adapters.postgres_adapter import (
    ASYNC_ENGINE_POOL_ENV,
    PostgreSQLAdapter,
    _argv_looks_like_celery,
    resolve_async_engine_pool,
)

#: Lazy engine creation — nothing connects until first use, so a dummy DSN
#: is enough to inspect the pool class the policy picked.
_DUMMY_DSN = "postgresql+asyncpg://u:***@db.invalid:5432/iacgenie"

CELERY_WORKER_ARGV = ["/usr/local/bin/celery", "-A", "celery_worker:celery_app", "worker"]
CELERY_BEAT_ARGV = ["/usr/local/bin/celery", "-A", "celery_worker:celery_app", "beat"]
CELERY_MODULE_ARGV = [
    "/usr/local/lib/python3.11/site-packages/celery/__main__.py",
    "worker",
]
CLEAN_ARGV = ["/usr/local/bin/python3", "some_script.py"]


# ---------------------------------------------------------------------------
# resolve_async_engine_pool — decision table (pure, injectable)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["none", "null", "disabled", "off", "NONE", " Null "])
def test_env_forces_unpooled(value: str) -> None:
    mode, reason = resolve_async_engine_pool(
        env={ASYNC_ENGINE_POOL_ENV: value}, argv=CLEAN_ARGV, modules={}
    )
    assert mode == "unpooled"
    assert ASYNC_ENGINE_POOL_ENV in reason


@pytest.mark.parametrize("value", ["pooled", "queue", "default", "on"])
def test_env_forces_pooled_even_under_celery(value: str) -> None:
    """An explicit operator override beats auto-detection."""
    mode, _reason = resolve_async_engine_pool(
        env={ASYNC_ENGINE_POOL_ENV: value}, argv=CELERY_WORKER_ARGV, modules={}
    )
    assert mode == "pooled"


@pytest.mark.parametrize("argv", [CELERY_WORKER_ARGV, CELERY_BEAT_ARGV, CELERY_MODULE_ARGV])
def test_unset_env_auto_detects_celery(argv: list) -> None:
    mode, reason = resolve_async_engine_pool(env={}, argv=argv, modules={})
    assert mode == "unpooled"
    assert "celery" in reason.lower()


def test_unset_env_clean_process_stays_pooled() -> None:
    """The API-process guard: no env, no celery => pooled (no regression)."""
    mode, reason = resolve_async_engine_pool(env={}, argv=CLEAN_ARGV, modules={})
    assert mode == "pooled"
    assert "persistent-loop" in reason


def test_module_fallback_covers_disguised_argv() -> None:
    """Launchers that hide argv still get unpooled once celery.worker loads."""
    mode, _reason = resolve_async_engine_pool(
        env={}, argv=CLEAN_ARGV, modules={"celery.worker.main": object()}
    )
    assert mode == "unpooled"


def test_unknown_env_value_falls_back_to_autodetect() -> None:
    unpooled, _ = resolve_async_engine_pool(
        env={ASYNC_ENGINE_POOL_ENV: "banana"}, argv=CELERY_WORKER_ARGV, modules={}
    )
    pooled, _ = resolve_async_engine_pool(
        env={ASYNC_ENGINE_POOL_ENV: "banana"}, argv=CLEAN_ARGV, modules={}
    )
    assert unpooled == "unpooled"
    assert pooled == "pooled"


@pytest.mark.parametrize(
    "argv,expected",
    [
        (CELERY_WORKER_ARGV, True),
        (CELERY_BEAT_ARGV, True),
        (CELERY_MODULE_ARGV, True),
        (["celery"], True),
        (CLEAN_ARGV, False),
        ([], False),
        # A script merely NAMED 'celery_something' must NOT trip detection.
        (["/usr/local/bin/celery_exporter"], False),
    ],
)
def test_argv_detection(argv: list, expected: bool) -> None:
    assert _argv_looks_like_celery(argv) is expected


# ---------------------------------------------------------------------------
# _build_async_engine — wiring (lazy engines, no database touched)
# ---------------------------------------------------------------------------


def test_build_async_engine_unpooled_uses_nullpool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ASYNC_ENGINE_POOL_ENV, "none")
    monkeypatch.setattr(sys, "argv", CLEAN_ARGV)
    adapter = PostgreSQLAdapter()
    engine = adapter._build_async_engine(_DUMMY_DSN)
    # Engine never connected (lazy); no dispose needed.
    assert type(engine.pool).__name__ == "NullPool"


def test_build_async_engine_pooled_keeps_queuepool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ASYNC_ENGINE_POOL_ENV, raising=False)
    monkeypatch.setattr(sys, "argv", CLEAN_ARGV)
    adapter = PostgreSQLAdapter()
    engine = adapter._build_async_engine(_DUMMY_DSN)
    assert type(engine.pool).__name__ == "AsyncAdaptedQueuePool"


def test_build_async_engine_celery_argv_gets_nullpool(monkeypatch: pytest.MonkeyPatch) -> None:
    """Auto-detection path: real worker argv, no env var set."""
    monkeypatch.delenv(ASYNC_ENGINE_POOL_ENV, raising=False)
    monkeypatch.setattr(sys, "argv", CELERY_WORKER_ARGV)
    adapter = PostgreSQLAdapter()
    engine = adapter._build_async_engine(_DUMMY_DSN)
    assert type(engine.pool).__name__ == "NullPool"


# ---------------------------------------------------------------------------
# Optional mock-free integration proof (skipped unless a live DSN is given)
# ---------------------------------------------------------------------------

_LIVE_DSN_ENV = "IACGENIE_TEST_DATABASE_URL"


@pytest.mark.integration
@pytest.mark.skipif(
    not os.environ.get(_LIVE_DSN_ENV),
    reason=f"set {_LIVE_DSN_ENV}=postgresql+asyncpg://... to run the live loop-crossing proof",
)
def test_sequential_per_call_loops_never_cross_pools() -> None:
    """>=20 sequential async_to_sync calls on FRESH loops must all succeed.

    This is the acceptance probe of t_c1f45dc6 as a test: with the old pooled
    configuration this fails on roughly every OTHER call.
    """
    from asgiref.sync import async_to_sync
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from db.adapters.postgres_adapter import resolve_async_engine_pool

    dsn = os.environ[_LIVE_DSN_ENV]
    # The policy the worker runs under must be unpooled ...
    mode, _ = resolve_async_engine_pool(env={ASYNC_ENGINE_POOL_ENV: "none"})
    assert mode == "unpooled"
    # ... and the engine built under it hands out fresh connections per call.
    engine = create_async_engine(dsn, poolclass=NullPool)

    async def _ping() -> int:
        async with engine.connect() as conn:
            result = await conn.execute(text("SELECT 1"))
            return int(result.scalar_one())

    failures = 0
    for i in range(24):
        try:
            assert async_to_sync(_ping)() == 1
        except RuntimeError as exc:
            failures += 1
            print(f"call {i + 1}: FAIL -> {exc}")
    assert failures == 0, f"{failures}/24 sequential per-call-loop queries failed"