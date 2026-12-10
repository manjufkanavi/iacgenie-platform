# SPDX-License-Identifier: MPL-2.0
"""
Checkpoint Saver for LangGraph.

Backed by Postgres when a connection string is supplied so that a paused
graph survives process boundaries - the approve performed in the API process
must be resumable inside the Celery worker (QA VFY-1.7 FINDING A).  Every
failure mode degrades to the historic in-process ``MemorySaver`` singleton so
unit tests and DB-less development keep working unchanged.

Why the async flavour of the saver
----------------------------------
The orchestrator drives the graph with ``ainvoke()`` / ``aget_state()``.  With
the installed ``langgraph-checkpoint-postgres`` (3.x) the *sync* ``PostgresSaver``
implements only the synchronous protocol - ``aget_tuple()`` raises
``NotImplementedError`` - so it cannot serve an async graph.  ``AsyncPostgresSaver``
(from ``langgraph.checkpoint.postgres.aio``) paired with
``psycopg_pool.AsyncConnectionPool`` is therefore used, which is why acquiring a
Postgres checkpointer is asynchronous (``get_checkpointer_async``).

An ``AsyncConnectionPool`` is bound to the event loop that opened it, hence the
singleton remembers its owner loop and is transparently rebuilt when a different
loop asks for it.
"""

import asyncio
import logging
import os
import threading
from typing import Any, Optional
from urllib.parse import quote

from langgraph.checkpoint.memory import MemorySaver

try:  # langgraph-checkpoint >= 2 exposes the ABC here
    from langgraph.checkpoint.base import BaseCheckpointSaver
except ImportError:  # pragma: no cover - older layouts
    from langgraph.checkpoint.types import BaseCheckpointSaver  # type: ignore

logger = logging.getLogger(__name__)

# Dedicated checkpoint store override (takes precedence over the app database)
_CHECKPOINT_URL_ENV_VARS = ("LANGGRAPH_CHECKPOINT_URL", "CHECKPOINTS_DATABASE_URL")

_POOL_NAME = "langgraph-checkpoints"
_DEFAULT_MIN_SIZE = 1
_DEFAULT_MAX_SIZE = 10
_DEFAULT_TIMEOUT = 10.0

# Singletons ----------------------------------------------------------------
_checkpointer: Optional[BaseCheckpointSaver] = None
_checkpoint_pool: Any = None
_backend: Optional[str] = None  # "memory" | "postgres"
_active_postgres_url: Optional[str] = None
_owner_loop: Optional[asyncio.AbstractEventLoop] = None


def _setting(name: str, default: float) -> float:
    """Read a numeric tuning knob, tolerating junk values."""
    try:
        return float(os.getenv(name, "") or default)
    except (TypeError, ValueError):
        logger.warning("Invalid numeric value for %s; using %s", name, default)
        return default


def resolve_checkpoint_postgres_url() -> Optional[str]:
    """Derive a sync-compatible Postgres DSN for checkpoints, or ``None``.

    Resolution order:

    1. ``LANGGRAPH_CHECKPOINT_URL`` / ``CHECKPOINTS_DATABASE_URL`` (dedicated
       checkpoint store override).
    2. ``DATABASE_URL`` when it already points at Postgres.
    3. The ``POSTGRES_*`` settings used across the backend
       (``config/database.py``, mirrored by ``scripts/seed_demo_workspace.py``).

    ``None`` means "stay on MemorySaver" (SQLite installs, DB-less dev boxes).
    """
    for env_var in _CHECKPOINT_URL_ENV_VARS:
        value = (os.getenv(env_var) or "").strip()
        if value:
            return value

    database_url = (os.getenv("DATABASE_URL") or "").strip()
    if database_url.startswith(("postgresql://", "postgres://")):
        return database_url

    provider = (os.getenv("DATABASE_PROVIDER") or "").strip().lower()
    if provider not in ("postgresql", "postgres", "pg") and not os.getenv("POSTGRES_HOST"):
        # Nothing signals a Postgres deployment -> caller keeps MemorySaver.
        return None

    host = os.getenv("POSTGRES_HOST", "localhost")
    port = os.getenv("POSTGRES_PORT", "5432")
    database = os.getenv("POSTGRES_DATABASE") or os.getenv("POSTGRES_DB") or "iacgenie"
    user = os.getenv("POSTGRES_USER", "iacgenie")
    password = os.getenv("POSTGRES_PASSWORD", "")
    # quote(..., safe="") - userinfo must not leave '/', '@' or ':' ambiguous.
    credentials = quote(user, safe="")
    if password:
        credentials += f":{quote(password, safe='')}"

    url = f"postgresql://{credentials}@{host}:{port}/{database}"
    ssl_mode = (os.getenv("POSTGRES_SSL_MODE") or "").strip()
    if ssl_mode:
        url += f"?sslmode={ssl_mode}"
    return url


def _detach(coro: Any) -> None:
    """Schedule a coroutine on a throwaway loop so teardown never blocks."""
    if coro is None:
        return

    def _target() -> None:
        try:
            asyncio.run(coro)
        except Exception:  # pragma: no cover - best effort teardown
            logger.debug("Ignoring error while releasing checkpoint resources",
                         exc_info=True)

    try:
        threading.Thread(target=_target, daemon=True, name="ckpt-teardown").start()
    except RuntimeError:  # pragma: no cover - thread limits exhausted
        logger.debug("Could not spawn teardown thread for checkpoint pool")


def _release_pool(pool: Any) -> None:
    """Close a checkpoint pool without raising into the caller."""
    if pool is None:
        return
    try:
        closable = pool.close()
    except Exception:  # pragma: no cover - already torn down
        logger.debug("Checkpoint pool rejected close()", exc_info=True)
        return
    if asyncio.iscoroutine(closable):
        _detach(closable)


def _build_memory_saver() -> MemorySaver:
    """Install (once) the in-process fallback saver."""
    global _checkpointer, _checkpoint_pool, _backend, _active_postgres_url, _owner_loop
    logger.info("Initializing LangGraph MemorySaver")
    _checkpointer = MemorySaver()
    _checkpoint_pool = None
    _backend = "memory"
    _active_postgres_url = None
    _owner_loop = None
    logger.info("MemorySaver initialized")
    return _checkpointer


async def _build_postgres_saver(postgres_url: str) -> Any:
    """Create the pooled ``AsyncPostgresSaver``, raising on any failure."""
    global _checkpointer, _checkpoint_pool, _backend, _active_postgres_url, _owner_loop

    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from psycopg_pool import AsyncConnectionPool

    pool = AsyncConnectionPool(
        conninfo=postgres_url,
        min_size=int(_setting("LANGGRAPH_CHECKPOINT_POOL_MIN_SIZE", 1)),
        max_size=int(_setting("LANGGRAPH_CHECKPOINT_POOL_MAX_SIZE", _DEFAULT_MAX_SIZE)),
        timeout=_setting("LANGGRAPH_CHECKPOINT_CONNECT_TIMEOUT", _DEFAULT_TIMEOUT),
        # Mirror PostgresSaver.from_connection_string(): autocommit and no
        # prepared statements (safe behind pgbouncer transaction pooling).
        kwargs={"autocommit": True, "prepare_threshold": 0},
        open=False,
        name=_POOL_NAME,
    )
    try:
        # Bring the pool up eagerly so misconfiguration surfaces here - and
        # merely degrades to MemorySaver - instead of mid-generation.
        await pool.open(
            wait=True,
            timeout=_setting("LANGGRAPH_CHECKPOINT_WAIT_TIMEOUT", _DEFAULT_TIMEOUT),
        )
        saver = AsyncPostgresSaver(pool)
        # Idempotent: applies only migrations missing from checkpoint_migrations.
        await saver.setup()
    except Exception:
        _release_pool(pool)
        raise

    _checkpointer = saver
    _checkpoint_pool = pool
    _backend = "postgres"
    _active_postgres_url = postgres_url
    _owner_loop = asyncio.get_running_loop()
    logger.info("Initialized LangGraph PostgresSaver (pool=%s)", _POOL_NAME)
    return saver


def _dispose_current() -> None:
    """Drop the current singleton and release its resources."""
    global _checkpointer, _checkpoint_pool, _backend, _active_postgres_url, _owner_loop
    _release_pool(_checkpoint_pool)
    _checkpointer = None
    _checkpoint_pool = None
    _backend = None
    _active_postgres_url = None
    _owner_loop = None


async def get_checkpointer_async(
    postgres_url: Optional[str] = None,
) -> BaseCheckpointSaver:
    """Return the process-wide checkpointer, bootstrapping Postgres if asked.

    Uses a pooled ``AsyncPostgresSaver`` when ``postgres_url`` is truthy and
    falls back to ``MemorySaver`` when no URL is configured or the Postgres
    backend cannot be initialised.
    """
    if _checkpointer is not None:
        if not postgres_url and _backend == "memory":
            return _checkpointer
        if (
            postgres_url
            and _backend == "postgres"
            and _active_postgres_url == postgres_url
            and _owner_loop is asyncio.get_running_loop()
        ):
            return _checkpointer
        # Either a different backend or a different event loop - the pooled
        # connections belong to the old loop, so rebuild from scratch.
        logger.info("Checkpointer configuration changed; rebuilding")
        _dispose_current()

    if not postgres_url:
        return _build_memory_saver()

    try:
        return await _build_postgres_saver(postgres_url)
    except Exception as exc:
        logger.warning(
            "Falling back to in-memory LangGraph checkpointer "
            "(Postgres backend unavailable: %s)",
            exc,
        )
        return _build_memory_saver()


def get_checkpointer(postgres_url: Optional[str] = None) -> BaseCheckpointSaver:
    """Synchronous convenience wrapper around :func:`get_checkpointer_async`.

    Works when no event loop is running (scripts, tests, CLI tooling).  Called
    from inside a running loop it cannot await, so it logs a warning and returns
    the in-memory saver rather than handing back a pool bound to nobody; async
    callers (the orchestrator) must use ``get_checkpointer_async``.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(get_checkpointer_async(postgres_url))

    if postgres_url:
        logger.warning(
            "get_checkpointer() called inside a running event loop with a "
            "postgres_url; returning MemorySaver. Await "
            "get_checkpointer_async() instead to persist checkpoints."
        )
    return _build_memory_saver() if _checkpointer is None else _checkpointer


def reset_checkpointer() -> None:
    """Reset the singleton (useful for testing)."""
    logger.info("Resetting LangGraph checkpointer")
    _dispose_current()


def cleanup_checkpointer() -> None:
    """Cleanup hook - release internal resources (called on app shutdown)."""
    logger.info("Cleaning up LangGraph checkpointer")
    _dispose_current()
