# SPDX-License-Identifier: MPL-2.0
"""Centralised audit-trail writes and org-scoped reads (F8.8).

THE CHOKE POINT
---------------
Before F8.8 every writer rolled its own ``INSERT INTO audit_logs`` (the
pattern started in ``routers/approvals.py`` and was cloned into
``routers/orgs.py``, ``services/remediation/autonomy.py`` ...). None of them
knew an organisation existed, so the trail could not be scoped. This module
owns the ONE canonical INSERT (``audit_insert_sql`` / ``log_admin_action``)
and the ONE canonical scoped read (``list_audit_page`` /
``list_audit_page_async``); migration 044 gave the table its ``org_id``.

Adoption is OPPORTUNISTIC, not big-bang: legacy inline writers keep working
(the column is nullable) and are being rewired call-site by call-site -
``routers/orgs.py`` delegates here outright, the psycopg-style fallbacks in
``approvals.py`` / ``autonomy.py`` consume the shared SQL builder with
``org_id=None`` until their callers grow org context.

EXECUTOR RESOLUTION (why one function serves heterogeneous stacks)
------------------------------------------------------------------
This platform mixes sync engines (repositories), async engines (adapters)
and psycopg-style raw runners. ``log_admin_action`` therefore takes an
OPTIONAL ``engine`` and otherwise resolves, in order:

1. the explicit ``engine=`` argument (callers that already hold a pool -
   ``routers/orgs.py`` hands over ``repo.engine``);
2. the module default installed via :func:`set_default_audit_engine`
   (application wiring / tests);
3. the org-repository singleton's engine (lazy import - production default).

Failure to write is LOGGED, never RAISED: a broken audit sink must not turn
a completed business mutation into a 500 (the compensating-revert doctrine
of ``routers/approvals.py`` applies to the DECISION path only).

LEGACY-NULL VISIBILITY RULE (normative; mirrors migration 044)
----------------------------------------------------------------------
``org_id IS NULL`` rows are visible ONLY to platform operators. Org-scoped
reads filter ``org_id = <current org>`` - NULLs excluded, fail-closed like
the RLS policies of 043. A reader with NEITHER an org NOR operator status
gets ZERO ROWS, never an error. RLS on ``audit_logs`` itself is a deliberate
OPS FOLLOW-UP (rationale documented in migration 044).

KILL SWITCH
-----------
Setting ``AUDIT_WRITE_DISABLED`` to a truthy value suppresses every write
(this module never blocks a request on the trail). Reads are unaffected.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text

logger = logging.getLogger(__name__)

#: Canonical column order of the audit INSERT. Kept as data so the SQL
#: builder, the params builder and the row mapper can never drift apart.
AUDIT_COLUMNS: tuple[str, ...] = (
    "id",
    "user_id",
    "org_id",
    "action",
    "resource_type",
    "resource_id",
    "details",
    "ip_address",
    "user_agent",
    "created_at",
)

#: Narrowing keys a scoped LIST may honour (whitelist - free-form filter
#: keys are dropped rather than interpolated into SQL).
FILTERABLE_KEYS: tuple[str, ...] = (
    "action",
    "resource_type",
    "resource_id",
    "user_id",
)

#: Bounds for the paginated reader (mirrors routers/orgs.py paging policy).
PAGE_SIZE_DEFAULT = 50
PAGE_SIZE_MAX = 200

#: Sentinel recorded in the docstrings/tests when the visibility rule bites.
LEGACY_NULL_VISIBILITY_RULE = (
    "audit rows with org_id IS NULL are visible ONLY to platform operators"
)


def audit_write_disabled() -> bool:
    """Truth-y ``AUDIT_WRITE_DISABLED`` suppresses every audit WRITE."""
    return os.getenv("AUDIT_WRITE_DISABLED", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def audit_insert_sql(param_style: str = "named") -> str:
    """The ONE audit INSERT, rendered for the caller's parameter dialect.

    ``param_style``:
      * ``"named"``   - SQLAlchemy ``text()`` binds (``:id`` ...), used with
        sync/async engines.
      * ``"psycopg"`` - DB-API style (``%(id)s`` ...), for the raw
        ``execute_query``/``execute_command`` adapters.
    """
    if param_style == "psycopg":
        placeholders = ", ".join(f"%({col})s" for col in AUDIT_COLUMNS)
    else:
        placeholders = ", ".join(f":{col}" for col in AUDIT_COLUMNS)
    columns = ", ".join(AUDIT_COLUMNS)
    return (
        "INSERT INTO audit_logs ("
        f"{columns}) VALUES ({placeholders})"
    )


#: Pre-rendered flavours - import these instead of rebuilding the string.
AUDIT_INSERT_SQL = audit_insert_sql("named")
AUDIT_INSERT_SQL_PSYCOPG = audit_insert_sql("psycopg")


def build_audit_params(
    *,
    actor: Any,
    org_id: Any,
    action: str,
    resource_type: str,
    resource_id: Any = None,
    details: Mapping[str, Any] | None = None,
    ip: Any = None,
    ua: Any = None,
    row_id: Any = None,
    created_at: Any = None,
) -> dict[str, Any]:
    """Parameter dict for :data:`AUDIT_INSERT_SQL` (normalisation lives HERE).

    * ``org_id`` empty/blank becomes ``None`` - a missing tenant is stored
      as NULL (legacy-visibility rule), never as the empty string.
    * ``details`` is JSON-encoded with ``default=str`` so enums/datetimes
      cannot sink the write.
    * Timestamps are NAIVE UTC: the ``created_at`` column is TIMESTAMP.
    """
    normalised_org = str(org_id).strip() if org_id else None
    stamp = created_at or datetime.now(UTC).replace(tzinfo=None)
    return {
        "id": str(row_id or uuid.uuid4()),
        "user_id": str(actor) if actor is not None else None,
        "org_id": normalised_org or None,
        "action": str(action),
        "resource_type": str(resource_type),
        "resource_id": str(resource_id) if resource_id is not None else None,
        "details": json.dumps(dict(details or {}), default=str),
        "ip_address": str(ip) if ip else None,
        "user_agent": str(ua) if ua else None,
        "created_at": stamp,
    }


# ---------------------------------------------------------------------------
# Executor resolution
# ---------------------------------------------------------------------------

_DEFAULT_ENGINE: Any = None


def set_default_audit_engine(engine: Any) -> None:
    """Install the process-wide fallback engine (``None`` clears it).

    Wiring seam for application startup and tests; production traffic
    normally falls through to the org-repository singleton instead.
    """
    global _DEFAULT_ENGINE
    _DEFAULT_ENGINE = engine


def _running_under_pytest() -> bool:
    """True while a pytest test is executing (per-test env marker).

    The IMPLICIT org-repository fallback is suppressed under pytest: a test
    run must never open - let alone INSERT into - a developer's or CI's live
    database. Tests that want real writes pass ``engine=`` explicitly or
    install :func:`set_default_audit_engine` (both remain fully functional).
    """
    return bool(os.environ.get("PYTEST_CURRENT_TEST"))


def resolve_audit_engine(explicit: Any = None) -> Any:
    """Explicit engine > module default > org-repository singleton (or None)."""
    if explicit is not None:
        return explicit
    if _DEFAULT_ENGINE is not None:
        return _DEFAULT_ENGINE
    if _running_under_pytest():
        return None
    try:
        from repositories.org_repository import get_org_repository

        return get_org_repository().engine
    except Exception:  # noqa: BLE001 - resolver outage must not sink callers
        return None


# ---------------------------------------------------------------------------
# The write
# ---------------------------------------------------------------------------


def log_admin_action(
    actor: Any,
    org_id: Any,
    action: str,
    resource_type: str,
    resource_id: Any = None,
    details: Mapping[str, Any] | None = None,
    ip: Any = None,
    ua: Any = None,
    *,
    engine: Any = None,
) -> bool:
    """Central audit INSERT - the F8.8 replacement for every inline writer.

    Returns ``True`` when the row landed. NEVER raises: audit failure is a
    fact to REPORT (logged ERROR), not an exception to propagate - the
    business mutation that triggered this call already happened.
    """
    if audit_write_disabled():
        return False
    try:
        params = build_audit_params(
            actor=actor,
            org_id=org_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            details=details,
            ip=ip,
            ua=ua,
        )
        target = resolve_audit_engine(engine)
        if target is None:
            # Silent under pytest (see _running_under_pytest); loud elsewhere
            # so a mis-wired production deploy notices its trail is void.
            log = logger.debug if _running_under_pytest() else logger.warning
            log("audit: no engine resolvable - dropping entry %s for %s", action, resource_id)
            return False
        with target.begin() as connection:
            connection.execute(text(AUDIT_INSERT_SQL), params)
        return True
    except Exception as exc:  # noqa: BLE001 - see docstring
        logger.error(
            "audit: failed to write entry %s for %s: %s", action, resource_id, exc
        )
        return False


# ---------------------------------------------------------------------------
# The scoped read
# ---------------------------------------------------------------------------


def _clamp(limit: Any, offset: Any) -> tuple[int, int]:
    try:
        lim = int(limit)
    except (TypeError, ValueError):
        lim = PAGE_SIZE_DEFAULT
    try:
        off = int(offset)
    except (TypeError, ValueError):
        off = 0
    return max(1, min(lim, PAGE_SIZE_MAX)), max(0, off)


def _filter_clauses(
    filters: Mapping[str, Any] | None, params: dict[str, Any]
) -> list[str]:
    """Whitelisted narrowing predicates; unknown keys are IGNORED."""
    clauses: list[str] = []
    for key in FILTERABLE_KEYS:
        value = (filters or {}).get(key)
        if value in (None, ""):
            continue
        param = f"flt_{key}"
        clauses.append(f"{key} = :{param}")
        params[param] = str(value)
    return clauses


def audit_scope_clause(
    *, org_id: Any, is_platform_admin: bool
) -> tuple[str, dict[str, Any]]:
    """WHERE fragment + params expressing the F8.8 visibility rule.

    * platform operator  -> no restriction (sees every org, NULLs included);
    * org member         -> ``org_id = :audit_org_id`` (NULLs excluded);
    * neither            -> ``1 = 0`` (zero rows, never an error).
    """
    if is_platform_admin:
        return "", {}
    if not org_id:
        return "1 = 0", {}
    return "org_id = :audit_org_id", {"audit_org_id": str(org_id)}


def _serialize_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Row -> JSON-ready dict (timestamps ISO, ``details`` decoded when str)."""
    out: dict[str, Any] = {}
    for key in (
        "id",
        "user_id",
        "org_id",
        "action",
        "resource_type",
        "resource_id",
        "ip_address",
        "user_agent",
    ):
        value = row.get(key)
        out[key] = str(value) if value is not None else None
    details = row.get("details")
    if isinstance(details, str):
        try:
            details = json.loads(details)
        except (ValueError, TypeError):
            pass
    out["details"] = details
    created = row.get("created_at")
    out["created_at"] = (
        created.isoformat()
        if created is not None and hasattr(created, "isoformat")
        else created
    )
    return out


def _assemble_page(
    rows: Sequence[Any], total: int, limit: int, offset: int
) -> dict[str, Any]:
    return {
        "items": [_serialize_row(row) for row in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


def _empty_page(limit: int, offset: int) -> dict[str, Any]:
    return {"items": [], "total": 0, "limit": limit, "offset": offset}


def _select_parts(
    *,
    org_id: Any,
    is_platform_admin: bool,
    limit: Any,
    offset: Any,
    filters: Mapping[str, Any] | None,
) -> tuple[str, str, dict[str, Any], int, int]:
    """Shared SQL shaping for the sync and async readers."""
    lim, off = _clamp(limit, offset)
    params: dict[str, Any] = {}
    scope_sql, scope_params = audit_scope_clause(
        org_id=org_id, is_platform_admin=is_platform_admin
    )
    params.update(scope_params)
    clauses = [scope_sql] if scope_sql != "" else []
    clauses.extend(_filter_clauses(filters, params))
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    params["lim"] = lim
    params["off"] = off
    count_sql = f"SELECT COUNT(*) FROM audit_logs{where}"
    select_sql = (
        "SELECT id, user_id, org_id, action, resource_type, resource_id, "
        f"details, ip_address, user_agent, created_at FROM audit_logs{where} "
        "ORDER BY created_at DESC, id ASC LIMIT :lim OFFSET :off"
    )
    return count_sql, select_sql, params, lim, off


def list_audit_page(
    engine: Any,
    *,
    org_id: Any = None,
    is_platform_admin: bool = False,
    limit: int = PAGE_SIZE_DEFAULT,
    offset: int = 0,
    filters: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """SYNC paginated, org-scoped read (repository engines; tests).

    Missing org context for a NON-operator short-circuits to an EMPTY page
    without touching the database - "no tenant, zero rows", the same
    fail-closed answer RLS gives (never an error).
    """
    lim, off = _clamp(limit, offset)
    if not is_platform_admin and not org_id:
        return _empty_page(lim, off)
    count_sql, select_sql, params, lim, off = _select_parts(
        org_id=org_id,
        is_platform_admin=is_platform_admin,
        limit=lim,
        offset=off,
        filters=filters,
    )
    with engine.connect() as connection:
        total = int(connection.execute(text(count_sql), params).scalar() or 0)
        rows = connection.execute(text(select_sql), params).mappings().all()
    return _assemble_page(list(rows), total, lim, off)


async def list_audit_page_async(
    async_engine: Any,
    *,
    org_id: Any = None,
    is_platform_admin: bool = False,
    limit: int = PAGE_SIZE_DEFAULT,
    offset: int = 0,
    filters: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """ASYNC twin of :func:`list_audit_page` for adapter ``async_engine``s."""
    from sqlalchemy.ext.asyncio import AsyncSession

    lim, off = _clamp(limit, offset)
    if not is_platform_admin and not org_id:
        return _empty_page(lim, off)
    count_sql, select_sql, params, lim, off = _select_parts(
        org_id=org_id,
        is_platform_admin=is_platform_admin,
        limit=lim,
        offset=off,
        filters=filters,
    )
    async with AsyncSession(async_engine) as session:
        total = int(
            (await session.execute(text(count_sql), params)).scalar() or 0
        )
        result = await session.execute(text(select_sql), params)
        rows = list(result.mappings().all())
    return _assemble_page(rows, total, lim, off)


__all__ = [
    "AUDIT_COLUMNS",
    "AUDIT_INSERT_SQL",
    "AUDIT_INSERT_SQL_PSYCOPG",
    "FILTERABLE_KEYS",
    "LEGACY_NULL_VISIBILITY_RULE",
    "PAGE_SIZE_DEFAULT",
    "PAGE_SIZE_MAX",
    "audit_insert_sql",
    "audit_scope_clause",
    "audit_write_disabled",
    "build_audit_params",
    "list_audit_page",
    "list_audit_page_async",
    "log_admin_action",
    "resolve_audit_engine",
    "set_default_audit_engine",
]
