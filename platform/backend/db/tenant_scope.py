# SPDX-License-Identifier: MPL-2.0
"""Per-transaction tenant scoping - the bridge between authZ and Postgres RLS.

Revision pairing: columns land in ``042_org_id_columns``, policies in
``043_rls_policies``. This module is the ONLY sanctioned way to tell the engine
whose rows a query may see.

HOW IT WORKS
------------
``org_scope(org_id)`` opens an EXPLICIT transaction and issues

    SELECT set_config('app.current_org_id', :org_id, TRUE)   -- TRUE = LOCAL

so the setting lives for the duration of that transaction and dies with it. The
policy created by 043 reads it back as::

    org_id = nullif(current_setting('app.current_org_id', true), '')::uuid

``current_setting(..., true)`` returns NULL instead of raising when the variable
was never set, and ``nullif(..., '')`` collapses the empty string too - so a
caller who forgot to scope sees ZERO ROWS rather than an error or, worse,
everybody's rows. Fail-closed is a property of the SQL, not of caller diligence.

WHY ``SET LOCAL`` AND NOT ``SET``
--------------------------------
Sessions are POOLED, and in production they sit behind PgBouncer in
``pool_mode=transaction``. A plain ``SET`` would survive the checkout that follows
and leak tenant A's context onto tenant B's unrelated query - the classic
pooled-connection tenant bleed. ``SET LOCAL`` is scoped to the transaction, so a
recycled physical connection can never carry a stale tenant. Every unit of work
must therefore be wrapped: one transaction == one tenant.

WHO MAY CALL IT
---------------
* request paths - ``request.state.org_id`` set by the org-context middleware from
  VERIFIED JWT claims or an app-DB membership lookup. Never from a query string,
  a header or a body: a tenant id the client supplies is a tenant id the client
  chooses.
* repositories - the synchronous twin :func:`org_scope_sync` for the raw-SQL
  DAOs (``repositories/``) that hold a sync engine.
* Celery tasks - workers have no JWT, so the org is an EXPLICIT PARAMETER carried
  on the task payload (``task.delay(org_id=..., ...)``) and fed straight in here.
  A background job that cannot name its org must not run unscoped.

NESTING
-------
Scopes are not stacked. An inner ``org_scope`` inside an outer transaction
re-issues ``set_config(..., TRUE)`` on the SAME transaction, overriding the outer
tenant for its duration; the outer value is NOT restored on exit. Treat scopes as
flat: open one per unit of work, at the outermost boundary.

NON-POSTGRES
------------
Row Level Security is a PostgreSQL feature. Against SQLite (the ordinary test
suite) :func:`org_scope` still yields a usable connection but pins nothing, and
says so at DEBUG level - the suite stays green while production stays enforced.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from typing import Any

logger = logging.getLogger(__name__)

#: Name of the session variable the RLS policies read. Deliberately namespaced
#: (``app.``) so it cannot collide with a server-set GUC.
CURRENT_ORG_SETTING = "app.current_org_id"

#: Dialects that actually enforce ROW LEVEL SECURITY.
RLS_DIALECTS = frozenset({"postgresql"})


class OrgScopeError(RuntimeError):
    """Raised when a tenant scope cannot be established."""


def normalize_org_id(org_id: Any) -> str:
    """Canonicalise ``org_id`` to a UUID string, refusing anything else.

    Refusal is the point: the value is interpolated into a ``set_config`` call
    and compared against ``::uuid`` casts, so accepting arbitrary text would
    invite injection and silent type coercion. Anything that is not a UUID -
    including the empty string and ``None`` - is a programming error upstream,
    never a tenant to fall back on.
    """
    if org_id is None:
        raise OrgScopeError("org_id is required - an unscoped query sees zero rows by design")
    try:
        # Surrounding whitespace is trimmed (values arriving from env files, JWT
        # claims or task payloads pick it up constantly); anything else malformed
        # is refused outright.
        return str(uuid.UUID(str(org_id).strip()))
    except (ValueError, AttributeError, TypeError) as exc:
        raise OrgScopeError(f"org_id is not a valid UUID: {org_id!r}") from exc


def supports_rls(engine: Any) -> bool:
    """True when the engine's dialect enforces ROW LEVEL SECURITY."""
    dialect = getattr(getattr(engine, "engine", engine), "dialect", None)
    return getattr(dialect, "name", "") in RLS_DIALECTS


def _settings_url(async_pref: bool = False) -> str | None:
    """Database URL from app settings, or None when no database is configured."""
    try:
        from config.database import get_database_settings

        settings = get_database_settings()
        if settings.provider not in ("postgres", "postgresql"):
            return None
        if async_pref:
            return settings.postgres_async_url
        return settings.postgres_url.replace("postgresql+asyncpg://", "postgresql://")
    except Exception:  # pragma: no cover - settings absent in bare test contexts
        logger.debug("tenant_scope: database settings unavailable", exc_info=True)
        return None


def _shared_engine(async_pref: bool = False) -> Any:
    """Reuse the process-wide engine when one exists; otherwise build one.

    Preference order mirrors how the rest of the platform reaches the database:
    the initialised :mod:`~db.adapters.persistence_adapter` singleton first (its
    pool is the one PgBouncer sits behind), then the dict-based postgres adapter,
    then a freshly-built engine from settings.
    """
    try:
        from db.adapters.persistence_adapter import persistence_adapter

        engine = (
            persistence_adapter.get_async_engine()
            if async_pref
            else persistence_adapter.get_engine()
        )
        if engine is not None:
            return engine
    except Exception:
        logger.debug("tenant_scope: persistence adapter engine unavailable", exc_info=True)

    try:
        from db.adapters.postgres_adapter import postgres_adapter

        engine = getattr(postgres_adapter, "engine", None)
        if engine is not None:
            return engine
    except Exception:
        logger.debug("tenant_scope: postgres adapter engine unavailable", exc_info=True)

    url = _settings_url(async_pref=async_pref)
    if not url:
        return None
    if async_pref:
        from sqlalchemy.ext.asyncio import create_async_engine

        return create_async_engine(url, pool_pre_ping=True)
    from sqlalchemy import create_engine

    return create_engine(url, pool_pre_ping=True)


def shared_engine(*, async_pref: bool = False) -> Any:
    """PUBLIC accessor for the process-wide (shared-tier) engine.

    Exists so :mod:`db.engine_router` - which decides WHETHER an org rides the
    shared engine or its own - can ask "what is the shared engine?" without
    reaching for a private helper. Same preference order, same pooling, no new
    behaviour: this is a doorway, not a second implementation.
    """
    return _shared_engine(async_pref=async_pref)


async def _resolve_async_engine(engine: Any = None) -> Any:
    resolved = engine if engine is not None else _shared_engine(async_pref=True)
    if resolved is None:
        raise OrgScopeError("no database engine available - cannot establish a tenant scope")
    return resolved


def _resolve_engine(engine: Any = None) -> Any:
    resolved = engine if engine is not None else _shared_engine(async_pref=False)
    if resolved is None:
        raise OrgScopeError("no database engine available - cannot establish a tenant scope")
    return resolved


_SET_LOCAL_SQL = "SELECT set_config(:setting, :value, TRUE)"


@asynccontextmanager
async def org_scope(org_id: Any, *, engine: Any = None) -> AsyncIterator[Any]:
    """Pin ``org_id`` for one explicit transaction and yield its connection.

    Usage::

        async with org_scope(request.state.org_id) as connection:
            rows = (await connection.execute(stmt))..fetchall()

    The transaction COMMITS on a clean exit and ROLLS BACK on any exception, so a
    half-written unit of work can never be observed under a tenant banner.
    """
    value = normalize_org_id(org_id)
    resolved = await _resolve_async_engine(engine)
    async with resolved.connect() as connection:
        transaction = await connection.begin()
        try:
            if supports_rls(resolved):
                from sqlalchemy import text

                await connection.execute(
                    text(_SET_LOCAL_SQL),
                    {"setting": CURRENT_ORG_SETTING, "value": value},
                )
            else:
                logger.debug(
                    "tenant_scope: %s has no RLS - %s not pinned",
                    resolved.dialect.name,
                    CURRENT_ORG_SETTING,
                )
            yield connection
        except BaseException:
            await transaction.rollback()
            raise
        await transaction.commit()


@contextmanager
def org_scope_sync(org_id: Any, *, engine: Any = None) -> Iterator[Any]:
    """Synchronous twin of :func:`org_scope` for the raw-SQL repositories.

    Identical contract (explicit transaction, ``SET LOCAL``, commit-or-rollback)
    expressed against a sync engine, because ``repositories/`` speaks SQL
    synchronously and must not grow an event loop to borrow a tenant.
    """
    value = normalize_org_id(org_id)
    resolved = _resolve_engine(engine)
    from sqlalchemy import text

    with resolved.connect() as connection:
        transaction = connection.begin()
        try:
            if supports_rls(resolved):
                connection.execute(
                    text(_SET_LOCAL_SQL),
                    {"setting": CURRENT_ORG_SETTING, "value": value},
                )
            else:
                logger.debug(
                    "tenant_scope: %s has no RLS - %s not pinned",
                    resolved.dialect.name,
                    CURRENT_ORG_SETTING,
                )
            yield connection
        except BaseException:
            transaction.rollback()
            raise
        transaction.commit()


# ---------------------------------------------------------------------------
# Engine-aware scopes (P5.8 hybrid tenancy)
# ---------------------------------------------------------------------------


@asynccontextmanager
async def org_engine_scope(org_id: Any, *, engine: Any = None) -> AsyncIterator[Any]:
    """:func:`org_scope` against the org's ASSIGNED engine (P5.8).

    Identical contract - explicit transaction, ``SET LOCAL``, commit-or-rollback
    - except the connection comes from :mod:`db.engine_router`: the shared pool
    for everybody by default, a dedicated PostgreSQL for an enterprise org whose
    ``org_engines`` row says so. An unroutable dedicated engine falls back to
    shared (counted and warned about there), so this never raises where
    :func:`org_scope` would not.

    RLS IS NOT RELAXED ON THE DEDICATED TIER. A dedicated database is migrated
    by the same alembic chain, so the 043 policies still exist there and the pin
    below still applies - physical isolation is an ADDITIONAL guarantee, not a
    replacement for logical ones.
    """
    from db import engine_router

    target = engine_router.resolve(org_id)
    resolved = engine if engine is not None else engine_router.engine_for(target, async_pref=True)
    async with org_scope(org_id, engine=resolved) as connection:
        yield connection


@contextmanager
def org_engine_scope_sync(org_id: Any, *, engine: Any = None) -> Iterator[Any]:
    """Synchronous twin of :func:`org_engine_scope` for ``repositories/``."""
    from db import engine_router

    target = engine_router.resolve(org_id)
    resolved = engine if engine is not None else engine_router.engine_for(target, async_pref=False)
    with org_scope_sync(org_id, engine=resolved) as connection:
        yield connection


_MEMBERSHIP_ORG_SQL = """
SELECT om.org_id
FROM org_memberships om
WHERE om.user_id = :user_id
ORDER BY (EXISTS (
            SELECT 1 FROM projects pj
            WHERE pj.user_id = om.user_id AND pj.org_id = om.org_id
         )) DESC,
         om.created_at ASC,
         om.org_id ASC
LIMIT 1
"""


def resolve_org_for_user(user_id: Any, *, engine: Any = None) -> str | None:
    """Organisation a USER belongs to, using the migration's attribution rule.

    Prefers the org that owns the user's projects, then the oldest membership -
    byte-for-byte the ordering :file:`042_org_id_columns.py` backfilled with, so
    a live request resolves to the same tenant its historical rows carry.

    Returns ``None`` (never raises) when the tenancy schema is absent or the user
    holds no membership: callers treat that as "no tenant context", which the
    policies answer with zero rows.
    """
    if not user_id:
        return None
    from sqlalchemy import text

    try:
        resolved = _resolve_engine(engine)
    except OrgScopeError:
        return None
    try:
        with resolved.connect() as connection:
            row = connection.execute(
                text(_MEMBERSHIP_ORG_SQL), {"user_id": str(user_id)}
            ).fetchone()
    except Exception:
        logger.debug("tenant_scope: membership lookup unavailable", exc_info=True)
        return None
    return str(row[0]) if row and row[0] is not None else None


def resolve_org_for_project(project_id: Any, *, engine: Any = None) -> str | None:
    """Organisation a PROJECT belongs to (``projects.org_id``, migration 041)."""
    if not project_id:
        return None
    from sqlalchemy import text

    try:
        resolved = _resolve_engine(engine)
    except OrgScopeError:
        return None
    try:
        with resolved.connect() as connection:
            row = connection.execute(
                text("SELECT org_id FROM projects WHERE id = :project_id"),
                {"project_id": str(project_id)},
            ).fetchone()
    except Exception:
        logger.debug("tenant_scope: project lookup unavailable", exc_info=True)
        return None
    return str(row[0]) if row and row[0] is not None else None


# ---------------------------------------------------------------------------
# Adapter-based project->org resolution (drift lane, T1 mission)
# ---------------------------------------------------------------------------

#: Same question as :func:`resolve_org_for_project`, asked through the DUCK-TYPED
#: adapter (``execute_query``) instead of an engine: the drift router, scheduler,
#: recorder and notifier all speak raw SQL over that seam and none of them owns
#: an engine. Named-parameter binding only, per house rules.
_ADAPTER_PROJECT_ORG_SQL = "SELECT org_id FROM projects WHERE id = %(project_id)s"


async def lookup_org_for_project(db: Any, project_id: Any) -> str | None:
    """Organisation a PROJECT belongs to, resolved through the duck-typed adapter.

    Adapter-based twin of :func:`resolve_org_for_project` for the drift lane,
    which queries via ``execute_query``/``execute_command`` and never holds an
    engine of its own. NEVER RAISES: an unreadable store, a missing table or a
    blank project id all answer ``None`` - "unattributed", which readers treat
    as no tenant (fail-closed) rather than crashing a worker that already did
    the expensive part of its job.
    """
    identifier = str(project_id or "").strip()
    if not identifier or db is None:
        return None
    runner = getattr(db, "execute_query", None) or getattr(db, "execute_command", None)
    if runner is None:
        return None
    try:
        result = runner(_ADAPTER_PROJECT_ORG_SQL, {"project_id": identifier})
        if hasattr(result, "__await__"):
            result = await result
        row = None
        fetch_all = getattr(result, "fetchall", None)
        if callable(fetch_all):
            rows = list(fetch_all())
            row = rows[0] if rows else None
        elif isinstance(result, (list, tuple)):
            rows = list(result)
            row = rows[0] if rows else None
        else:
            row = result
        if row is None:
            return None
        if isinstance(row, dict):
            value = row.get("org_id")
        else:
            mapping = getattr(row, "_mapping", None)
            # Row._mapping is a SQLAlchemy ``RowMapping`` — NOT a plain dict —
            # so an isinstance(dict) check misses it and the code falls through
            # to ``value = row``, whose str() is "(UUID(...),)". asyncpg then
            # rejects that as an invalid UUID and the drift ledger row is lost
            # (kanban T8 E2E, live on the dev stack). Accept ANY mapping that
            # supports .get so the column is read BY NAME.
            if isinstance(mapping, dict) or callable(getattr(mapping, "get", None)):
                value = mapping.get("org_id")
            else:
                keys = getattr(row, "keys", None)
                if callable(keys):
                    try:
                        as_dict = {str(key): row[key] for key in keys()}
                        value = as_dict.get("org_id")
                    except Exception:  # noqa: BLE001 - fall through to positional
                        value = row[0] if not isinstance(row, (str, bytes)) else None
                elif isinstance(row, (list, tuple)):
                    value = row[0] if row else None
                else:
                    value = row
        # The real PostgreSQLAdapter can hand the column back wrapped in
        # residual list/tuple nesting (observed live: rows[0] == [(UUID(...),)]),
        # whereas the fake adapters in unit tests return a clean scalar — which
        # is why this only ever bit in production. str() of a still-nested value
        # yields "(UUID('...'),)", which asyncpg then rejects as an invalid UUID
        # and the drift ledger row is lost (kanban T8 E2E). Drill through any
        # nesting to the first scalar so the org id is ALWAYS a bare value.
        while isinstance(value, (list, tuple)):
            if not value:
                value = None
                break
            value = value[0]
        return str(value) if value is not None else None
    except Exception:
        logger.debug("tenant_scope: adapter project lookup unavailable", exc_info=True)
        return None
