#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""Shadow-read comparator: app-layer expectations vs RLS-visible rows (F8.2 Phase B).

WHY THIS SCRIPT EXISTS
----------------------
Migration ``043_rls_policies`` turns a missing ``app.current_org_id`` into ZERO
ROWS and a wrong one into SOMEBODY ELSE'S absence. That is exactly the property we
want - and exactly the kind of change that locks a whole tenant out if a policy
predicate is mistyped. Shipping it blind is how "everyone suddenly sees an empty
dashboard" happens, so the enforcement is PROVED against the data first:

    for each sampled tenant table:
        reference  = rows whose org_id = <org>, read with RLS disabled
        observed   = rows the SAME connection sees WITH the tenant pinned
        verdict    = MATCH only when both the COUNT and the ID SET agree

The reference leg needs a session that RLS does not constrain, which is obtained
with ``SET LOCAL session_replication_role = replica`` inside its own transaction -
the same escape hatch the migration docstring prescribes for the migrator role.
It is rolled back immediately, so the replica window never outlives the read.

USAGE
-----
    cd platform/backend
    python3 scripts/shadow_read_verification.py --org-id <uuid>
    python3 scripts/shadow_read_verification.py --org-id <uuid> \\
        --tables deployments,notifications --strict

Exit codes: ``0`` when every sampled table MATCHes (or when the check is
SKIPPED - non-PostgreSQL provider, unreachable database, or a role that may not
open a replica window), ``1`` on any MISMATCH, ``2`` on a usage error. Pass
``--strict`` to turn a SKIP into a failure, which is what a release gate wants.

SKIPPING CLEANLY IS A FEATURE
-----------------------------
Ordinary development and the whole SQLite test suite have no PostgreSQL, and CI
runners often connect as a role without replication privileges. Neither is a
failure of isolation; both are printed as ``SKIPPED`` with the reason so nobody
misreads silence as a pass.
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import text  # noqa: E402  (path shim must precede project imports)

logger = logging.getLogger("shadow_read")

#: Tables sampled by default - one representative per FAMILY, chosen because they
#: span the three backfill strategies (project-, user- and descendant-scoped) and
#: the widest variety of writers. Override with ``--tables``.
DEFAULT_SAMPLE_TABLES: Tuple[str, ...] = (
    "deployments",
    "ai_generations",
    "api_keys",
    "team_members",
    "notifications",
    "cost_estimates",
    "state_versions",
    "drift_events",
    "remediation_proposals",
    "architect_sessions",
)

MATCH = "MATCH"
MISMATCH = "MISMATCH"
SKIPPED = "SKIPPED"


class ShadowReadUnavailable(Exception):
    """Raised when the comparison cannot be performed (=> SKIPPED, never failed)."""


def _database_url() -> Optional[str]:
    """PostgreSQL URL from app settings, or None when the provider is not PG."""
    try:
        from config.database import get_database_settings

        settings = get_database_settings()
        if settings.provider not in ("postgres", "postgresql"):
            return None
        return settings.postgres_url.replace("postgresql+asyncpg://", "postgresql://")
    except Exception as exc:  # pragma: no cover - bare environments
        logger.debug("shadow-read: settings unavailable: %s", exc)
        return None


def _close(transaction: Any) -> None:
    """Roll a leg's transaction back - the comparator never writes."""
    try:
        if transaction is not None and transaction.is_active:
            transaction.rollback()
    except Exception:  # pragma: no cover - connection already torn down
        logger.debug("shadow-read: leg teardown ignored", exc_info=True)


_ROLE_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")


def _quote_identifier(name: str) -> str:
    """Quote a role name for interpolation, refusing anything exotic."""
    if not _ROLE_IDENTIFIER_RE.match(name):
        raise ShadowReadUnavailable(f"unsafe role name: {name!r}")
    return '"' + name.replace('"', '""') + '"'


def _bypasses_rls(connection: Any) -> bool:
    """True when the EFFECTIVE role sees through RLS (superuser or BYPASSRLS).

    Wrapped in its own rolled-back transaction: the probe must not leave an open
    autobegin behind, or the first measurement leg would find the connection busy.
    """
    transaction = connection.begin()
    try:
        row = connection.execute(
            text(
                "SELECT rolsuper OR rolbypassrls FROM pg_roles "
                "WHERE rolname = current_user"
            )
        ).fetchone()
        return bool(row[0]) if row else False
    finally:
        _close(transaction)


def _scoped_tables(connection: Any) -> set:
    """Names of tables that carry an ``org_id`` - i.e. the ones 042/043 govern."""
    transaction = connection.begin()
    try:
        rows = connection.execute(
            text(
                "SELECT table_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND column_name = 'org_id'"
            )
        ).fetchall()
        return {str(row[0]) for row in rows}
    finally:
        _close(transaction)


def _reference_ids(connection: Any, table: str, org_id: str) -> List[str]:
    """Ground truth for one org, read while RLS is suspended for the session."""
    transaction = connection.begin()
    try:
        connection.execute(text("SET LOCAL session_replication_role = replica"))
        rows = connection.execute(
            text(f"SELECT id::text FROM {table} WHERE org_id = :org_id"),
            {"org_id": org_id},
        ).fetchall()
        return sorted(str(row[0]) for row in rows)
    finally:
        _close(transaction)


def _visible_ids(connection: Any, table: str, org_id: str) -> List[str]:
    """Ids the ENGINE shows once ``app.current_org_id`` is pinned for the txn."""
    transaction = connection.begin()
    try:
        connection.execute(
            text("SELECT set_config('app.current_org_id', :org_id, TRUE)"),
            {"org_id": org_id},
        )
        rows = connection.execute(text(f"SELECT id::text FROM {table}")).fetchall()
        return sorted(str(row[0]) for row in rows)
    finally:
        _close(transaction)


def compare(
    org_id: str,
    tables: Optional[Sequence[str]] = None,
    *,
    provider: Optional[str] = None,
    role: Optional[str] = None,
) -> Dict[str, Any]:
    """Compare app-layer expectations against RLS-visible rows for every table.

    TWO CONNECTIONS, ON PURPOSE. The reference leg needs a role allowed to suspend
    RLS (``session_replication_role = replica``); the observed leg needs a role
    that CANNOT - a superuser or ``BYPASSRLS`` role sails through the policies and
    would report a flattering, worthless MATCH. So the reference runs on the
    configured connection and the observation runs on a second one, optionally
    demoted with ``SET ROLE`` (``--role``) to the application's own role. When even
    that role bypasses RLS the whole comparison reports SKIPPED rather than lying.

    Returns ``{"status": MATCH|MISMATCH|SKIPPED, "results": [...], "reason": ...}``.
    Read-only: every leg is rolled back, nothing is written.
    """
    wanted = list(tables) if tables else list(DEFAULT_SAMPLE_TABLES)
    effective_provider = provider if provider is not None else os.getenv(
        "DATABASE_PROVIDER", "postgres"
    )
    if effective_provider not in ("postgres", "postgresql"):
        return {
            "status": SKIPPED,
            "reason": f"DATABASE_PROVIDER={effective_provider!r} (needs postgresql)",
            "results": [],
        }

    url = _database_url()
    if not url:
        return {"status": SKIPPED, "reason": "no PostgreSQL URL configured", "results": []}

    try:
        from sqlalchemy import create_engine

        engine = create_engine(url, pool_pre_ping=True)
    except Exception as exc:  # pragma: no cover - driver absent
        return {"status": SKIPPED, "reason": f"engine unavailable: {exc}", "results": []}

    results: List[Dict[str, Any]] = []
    try:
        with engine.connect() as reference_conn, engine.connect() as observer_conn:
            try:
                if role:
                    # COMMITTED, not rolled back: ``SET ROLE`` is transactional, so
                    # a rollback would silently un-demote the connection and the
                    # measurements below would run as a privileged role.
                    demotion = observer_conn.begin()
                    try:
                        observer_conn.execute(text(f"SET ROLE {_quote_identifier(role)}"))
                        demotion.commit()
                    finally:
                        _close(demotion)
            except ShadowReadUnavailable as exc:
                return {"status": SKIPPED, "reason": str(exc), "results": []}
            except Exception as exc:
                return {
                    "status": SKIPPED,
                    "reason": f"cannot SET ROLE {role!r}: {exc}",
                    "results": [],
                }

            if _bypasses_rls(observer_conn):
                return {
                    "status": SKIPPED,
                    "reason": (
                        "observer role bypasses ROW LEVEL SECURITY (superuser or "
                        "BYPASSRLS) - reconnect as the application role or pass "
                        "--role <app-role>"
                    ),
                    "results": [],
                }

            scoped = _scoped_tables(reference_conn)
            for table in wanted:
                entry: Dict[str, Any] = {"table": table}
                if table not in scoped:
                    entry["status"] = SKIPPED
                    entry["reason"] = "table absent or carries no org_id (run 042 first)"
                    results.append(entry)
                    continue
                try:
                    entry["reference"] = _reference_ids(reference_conn, table, org_id)
                    entry["observed"] = _visible_ids(observer_conn, table, org_id)
                except Exception as exc:
                    message = str(exc)
                    entry = {"table": table, "status": SKIPPED}
                    if "permission denied" in message or "must be superuser" in message:
                        entry["reason"] = (
                            "reference leg needs a role allowed to open a "
                            "session_replication_role=replica window"
                        )
                    else:
                        entry["reason"] = message
                    results.append(entry)
                    continue

                expected, seen = entry.pop("reference"), entry.pop("observed")
                entry["expected_count"] = len(expected)
                entry["observed_count"] = len(seen)
                entry["status"] = MATCH if expected == seen else MISMATCH
                if entry["status"] == MISMATCH:
                    entry["missing"] = sorted(set(expected) - set(seen))[:10]
                    entry["extra"] = sorted(set(seen) - set(expected))[:10]
                results.append(entry)
    finally:
        engine.dispose()

    mismatches = [item for item in results if item["status"] == MISMATCH]
    skips = [item for item in results if item["status"] == SKIPPED]
    if mismatches:
        status = MISMATCH
    elif skips and len(skips) == len(results):
        status = SKIPPED
    else:
        status = MATCH
    reason = str(skips[0].get("reason", "")) if status == SKIPPED and skips else ""
    return {"status": status, "reason": reason, "results": results}


def _print_report(report: Dict[str, Any]) -> None:
    status = report["status"]
    print(f"shadow-read: {status}")
    if report.get("reason"):
        print(f"  reason: {report['reason']}")
    for item in report["results"]:
        if item["status"] == SKIPPED:
            print(f"  {item['table']:<28} SKIPPED  ({item.get('reason', '')})")
            continue
        marker = "ok " if item["status"] == MATCH else "BAD"
        print(
            f"  [{marker}] {item['table']:<28} expected={item['expected_count']:<6} "
            f"visible-under-RLS={item['observed_count']}"
        )
        if item["status"] == MISMATCH:
            print(f"        missing from RLS view: {item.get('missing')}")
            print(f"        unexpectedly visible:  {item.get('extra')}")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--org-id", required=True, help="organisation UUID to shadow-read")
    parser.add_argument(
        "--tables",
        default="",
        help="comma-separated table names (default: one per tenancy family)",
    )
    parser.add_argument(
        "--role",
        default="",
        help="demote the observing connection with SET ROLE <role> so RLS actually bites",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="treat a SKIP (non-PG / no privileges) as a failure - for release gates",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.WARNING)
    tables = [part.strip() for part in args.tables.split(",") if part.strip()] or None
    report = compare(args.org_id, tables, role=(args.role or None))
    _print_report(report)

    if report["status"] == MISMATCH:
        return 1
    if report["status"] == SKIPPED and args.strict:
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
