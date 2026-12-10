# SPDX-License-Identifier: MPL-2.0
"""ROW LEVEL SECURITY for every tenant table (F8.2 Phases B + C).

Revision ID: 043

Revises: 042

WHAT SHIPS HERE
---------------
For every table carrying an ``org_id`` (created by 042):

    ALTER TABLE <t> ENABLE ROW LEVEL SECURITY;
    ALTER TABLE <t> FORCE  ROW LEVEL SECURITY;
    DROP POLICY IF EXISTS tenant_isolation ON <t>;
    CREATE POLICY tenant_isolation ON <t>
        USING      (org_id = nullif(current_setting('app.current_org_id', true), '')::uuid)
        WITH CHECK (org_id = nullif(current_setting('app.current_org_id', true), '')::uuid);

``FORCE`` is not decoration: without it the TABLE OWNER bypasses RLS, and the
application connects as a role that owns plenty of these tables. FORCE extends the
policies to the owner as well, which is the whole point of engine-enforced
isolation - a forgotten ``WHERE`` stops being a cross-tenant read.

THREE PROPERTIES THE POLICY EXPRESSES
-------------------------------------
1. CROSS-TENANT READ => 0 ROWS. ``USING`` filters every SELECT/UPDATE/DELETE.
2. MISSING CONTEXT  => 0 ROWS. ``current_setting(..., true)`` yields NULL when the
   GUC was never set and ``nullif(..., '')`` collapses the empty string, so the
   comparison is NULL/false rather than an exception. A caller that forgot
   :func:`db.tenant_scope.org_scope` sees nothing, loudly and safely.
3. WRITE-UNDER-WRONG-ORG IS REFUSED. ``WITH CHECK`` is IDENTICAL to ``USING`` on
   purpose: without it a tenant could insert or move a row bearing somebody
   else's ``org_id`` (constraint checks otherwise bypass RLS).

The table set is DISCOVERED, not enumerated: the revision reads
``information_schema.columns`` for ``org_id`` and subtracts the tenancy tables
themselves, so it can never drift from 042's classification nor silently skip a
table a later card adds. ``projects`` is excluded deliberately - it is the
ANCHOR whose ``org_id`` 041 owns, and scoping a table by the very column that
defines its scope is a recursion the F8.5 router work should settle first.

UNIQUENESS EVALUATED PER TABLE (why most uniques are left alone)
----------------------------------------------------------------
Constraint checks run BEFORE/AFTER visibility, so a narrow unique index on a
tenant table is an EXISTENCE ORACLE: another tenant inserting a colliding value
gets ``duplicate key`` instead of a row. The research template therefore says
"tenant_id in every PK/unique". Applied BLINDLY here that advice would break
live writers, because PostgreSQL infers ``ON CONFLICT`` targets from the very
indexes we would drop. Evaluated table by table:

WIDENED NOW (no ``ON CONFLICT`` target depends on them):

* ``aws_config_events.fingerprint`` - ``ux_aws_config_events_fingerprint``
  becomes ``(org_id, fingerprint)``. Two organisations ingesting the SAME AWS
  Config event must both keep their row: today the second insert is discarded as
  a "duplicate", which is both a correctness bug and an oracle over another
  tenant's account activity. ``services/aws_config_relay.py`` detects redelivery
  by TEXTUAL markers, not by conflict-target inference, so widening is safe.
* ``generation_metrics.generation_id`` - ``generation_metrics_generation_id_key``
  becomes ``(org_id, generation_id)``. Metrics are per-org analytics; nobody
  upserts on this key.
* ``pipelines.session_id`` - ``pipelines_session_id_key`` becomes
  ``(org_id, session_id)``. No writer in the tree issues ``ON CONFLICT`` against
  it (the table has no INSERT site at all yet).

LEFT ALONE, WITH THE BLOCKER NAMED (each needs its conflict target rewritten in
the SAME change, otherwise every upsert raises "there is no unique or exclusion
constraint matching the ON CONFLICT specification"):

* ``plan_approvals_session_id_key`` - ``repositories/plan_approval_repository.py``
  issues ``ON CONFLICT (session_id)``.
* ``uniq_state_addresses_ws_addr`` (workspace_id, resource_address) -
  ``services/state_addresses.py`` issues ``ON CONFLICT (workspace_id,
  resource_address)`` twice.
* ``architect_options_session_id_recipe_slug_variant_key_key`` -
  ``services/architect/agent.py`` issues ``ON CONFLICT (session_id, recipe_slug,
  variant_key)``.

Already tenant-partitioned, therefore NOT oracles (a project maps to exactly one
org by 041, a session to exactly one org by ownership): every
``UNIQUE (project_id, ...)`` (``cost_assumptions``, ``cm_bindings``,
``state_versions``, ``rollback_artifacts``, ``remediation_whitelist``,
``monitoring_schedules``, ``team_members``), the ``project_id`` primaries of
``autonomy_settings`` / ``project_state_backends`` / ``project_state_encryption``,
and the session-scoped ``import_inventory`` / ``import_adoptions`` keys. Recorded
here so the next reader does not have to redo the analysis.

VIEWS
-----
Any view whose definition touches a tenant table is switched to
``security_invoker = true`` so it evaluates RLS as the INVOKING role instead of
its (usually privileged) owner. The schema ships no views today; the pass is
dynamic precisely so that adding one later inherits the protection instead of
silently opting out. Materialised views are skipped - they have no invoker.

MIGRATOR CAVEAT - READ THIS BEFORE RUNNING UPGRADE AS A NON-SUPERUSER
----------------------------------------------------------------------
``FORCE ROW LEVEL SECURITY`` applies to the TABLE OWNER TOO. Once this revision
commits, a role without ``BYPASSRLS`` can no longer read or write these tables
outside an ``app.current_org_id`` transaction - INCLUDING alembic itself, so the
NEXT revision's bookkeeping queries would see zero rows and every operational
script (counts, dumps with filters, ad-hoc forensics) needs a tenant context.

Therefore run migrations as one of:

* a role with ``BYPASSRLS`` (recommended: ``ALTER ROLE iacgenie_migrator BYPASSRLS``),
* the bootstrap superuser, or
* a session opened with ``SET session_replication_role = replica`` for the
  migration window only (also superuser-only, and it disables triggers too -
  never leave it on a long-lived connection).

The revision PROBES the current role and logs a WARNING when it lacks both
privileges, so the lockout is announced rather than discovered. It does not abort:
refusing to migrate would freeze the whole tenancy rollout on a role-grant an
operator can make in one statement.

Idempotent throughout (``IF EXISTS`` / ``IF NOT EXISTS`` / policy drop-then-create),
and a NO-OP on any non-PostgreSQL dialect - the SQLite test suite is untouched.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Set

from alembic import op
from sqlalchemy import inspect as sa_inspect, text

logger = logging.getLogger(__name__)

# revision identifiers
revision = "043"
down_revision = "042"
branch_labels = None
depends_on = None

#: Single policy name reused on every table (policy names are per-table).
POLICY_NAME = "tenant_isolation"

#: The predicate, spelled once. ``nullif`` + ``current_setting(..., true)`` is what
#: turns "no tenant context" into zero rows instead of an error.
POLICY_PREDICATE = (
    "org_id = nullif(current_setting('app.current_org_id', true), '')::uuid"
)

#: Tables that HAVE an org_id but must NOT be scoped by it: the tenancy tables
#: themselves (041) plus the anchor project table. See the module docstring.
EXCLUDED_FROM_RLS: tuple[str, ...] = (
    "organizations",
    "org_memberships",
    "invitations",
    "project_role_overrides",
    "projects",
)

#: ``(table, old-object, new-index-name, columns)`` - uniqueness widened because
#: the narrow key is an existence oracle AND nothing upserts on it. Empty-string
#: ``old_kind`` distinguishes a table CONSTRAINT (drop via ALTER TABLE) from a
#: standalone UNIQUE INDEX (drop via DROP INDEX).
UNIQUENESS_TO_WIDEN: tuple[Dict[str, Any], ...] = (
    {
        "table": "aws_config_events",
        "old": "ux_aws_config_events_fingerprint",
        "old_kind": "index",
        "new": "ux_aws_config_events_org_fingerprint",
        "columns": ("org_id", "fingerprint"),
    },
    {
        "table": "generation_metrics",
        "old": "generation_metrics_generation_id_key",
        "old_kind": "constraint",
        "new": "ux_generation_metrics_org_generation_id",
        "columns": ("org_id", "generation_id"),
    },
    {
        "table": "pipelines",
        "old": "pipelines_session_id_key",
        "old_kind": "constraint",
        "new": "ux_pipelines_org_session_id",
        "columns": ("org_id", "session_id"),
    },
)

#: Bookkeeping so :func:`downgrade` reverses exactly this run.
_APPLIED_TABLES: List[str] = []
_APPLIED_VIEWS: List[str] = []
_APPLIED_UNIQUES: List[Dict[str, Any]] = []


def _bind() -> Any:
    return op.get_bind()


def _is_postgres() -> bool:
    return _bind().dialect.name == "postgresql"


def _scoped_tables() -> List[str]:
    """Every table carrying ``org_id``, minus the tenancy tables and the anchor."""
    inspector = sa_inspect(_bind())
    found: Set[str] = set()
    for table in inspector.get_table_names():
        if table in EXCLUDED_FROM_RLS:
            continue
        columns = {column["name"] for column in inspector.get_columns(table)}
        if "org_id" in columns:
            found.add(table)
    return sorted(found)


def _warn_if_privileged() -> None:
    """Announce (never repair) a migrator that RLS will lock out."""
    row = _bind().execute(
        text(
            "SELECT rolsuper, rolbypassrls FROM pg_roles "
            "WHERE rolname = current_user"
        )
    ).fetchone()
    if not row:
        return
    superuser, bypassrls = bool(row[0]), bool(row[1])
    if superuser or bypassrls:
        logger.info(
            "RLS: migrating as %s (superuser=%s bypassrls=%s) - policies will not lock this role out",
            _bind().execute(text("SELECT current_user")).scalar(),
            superuser,
            bypassrls,
        )
        return
    logger.warning(
        "RLS: migrating as %s which is NEITHER superuser NOR BYPASSRLS. After this "
        "revision commits, that role can only see tenant rows inside an "
        "'app.current_org_id' transaction - including alembic. Grant BYPASSRLS "
        "(ALTER ROLE %s BYPASSRLS) before the NEXT migration.",
        _bind().execute(text("SELECT current_user")).scalar(),
        _bind().execute(text("SELECT current_user")).scalar(),
    )


def _views_over_tenant_tables(tables: Set[str]) -> List[str]:
    """Regular views whose definition references at least one tenant table."""
    rows = _bind().execute(
        text(
            "SELECT c.relname, pg_get_viewdef(c.oid, true) AS definition "
            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.relkind = 'v' AND n.nspname = current_schema()"
        )
    ).fetchall()
    hits: List[str] = []
    for name, definition in rows:
        haystack = str(definition or "").lower()
        if any(re.search(rf"\b{re.escape(table)}\b", haystack) for table in tables):
            hits.append(str(name))
    return sorted(hits)


def upgrade() -> None:
    if not _is_postgres():
        # SQLite (and friends) have no ROW LEVEL SECURITY. Skipping LOUDLY-but-
        # quietly keeps the ordinary test suite green without pretending the
        # policies exist there.
        logger.info("RLS: dialect %s - policies skipped", _bind().dialect.name)
        return

    _warn_if_privileged()
    tables = _scoped_tables()
    if not tables:
        logger.warning("RLS: no org_id-bearing tables found - run 042 first")
        return

    for table in tables:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;")
        # FORCE: the policies bind the table OWNER too, or the app role (which
        # owns most of these tables) would sail straight through them.
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY;")
        op.execute(f"DROP POLICY IF EXISTS {POLICY_NAME} ON {table};")
        op.execute(
            f"""
            CREATE POLICY {POLICY_NAME} ON {table}
                USING ({POLICY_PREDICATE})
                WITH CHECK ({POLICY_PREDICATE});
            """
        )
        _APPLIED_TABLES.append(table)
    logger.info("RLS: %d table(s) protected by policy %s", len(tables), POLICY_NAME)

    # --- uniqueness: widen the oracle-prone keys --------------------------
    for entry in UNIQUENESS_TO_WIDEN:
        table = entry["table"]
        if table not in tables:
            continue
        if entry["old_kind"] == "constraint":
            op.execute(
                f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {entry['old']};"
            )
        else:
            op.execute(f"DROP INDEX IF EXISTS {entry['old']};")
        columns = ", ".join(entry["columns"])
        op.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {entry['new']} "
            f"ON {table} ({columns});"
        )
        _APPLIED_UNIQUES.append(dict(entry))
        logger.info("RLS: %s.%s widened to (%s)", table, entry["old"], columns)

    # --- views: evaluate RLS as the invoker --------------------------------
    views = _views_over_tenant_tables(set(tables))
    for view in views:
        op.execute(f"ALTER VIEW {view} SET (security_invoker = true);")
        _APPLIED_VIEWS.append(view)
    if views:
        logger.info("RLS: security_invoker set on %d view(s)", len(views))


def _index_exists(name: str) -> bool:
    row = _bind().execute(
        text("SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() "
             "AND indexname = :name"),
        {"name": name},
    ).fetchone()
    return row is not None


def _constraint_exists(name: str) -> bool:
    row = _bind().execute(
        text("SELECT 1 FROM pg_constraint WHERE conname = :name"), {"name": name}
    ).fetchone()
    return row is not None


def _undo_uniqueness(entries: List[Dict[str, Any]]) -> None:
    """Restore the pre-043 keys, driven by the CATALOG rather than by memory.

    A downgrade frequently runs in a FRESH process (``alembic downgrade -1`` hours
    after the upgrade), where the module-level bookkeeping lists are empty. Asking
    the database what exists is the only version that works both ways.
    """
    for entry in reversed(entries):
        if _index_exists(entry["new"]):
            op.execute(f"DROP INDEX IF EXISTS {entry['new']};")
        columns = ", ".join(column for column in entry["columns"] if column != "org_id")
        present = (
            _constraint_exists(entry["old"])
            if entry["old_kind"] == "constraint"
            else _index_exists(entry["old"])
        )
        if present:
            continue
        if entry["old_kind"] == "constraint":
            op.execute(
                f"ALTER TABLE {entry['table']} ADD CONSTRAINT {entry['old']} "
                f"UNIQUE ({columns});"
            )
        else:
            op.execute(
                f"CREATE UNIQUE INDEX IF NOT EXISTS {entry['old']} "
                f"ON {entry['table']} ({columns});"
            )


def downgrade() -> None:
    if not _is_postgres():
        return
    for view in reversed(_APPLIED_VIEWS):
        op.execute(f"ALTER VIEW {view} SET (security_invoker = false);")
    _undo_uniqueness(list(UNIQUENESS_TO_WIDEN))
    targets = list(reversed(_APPLIED_TABLES)) or [
        table for table in _scoped_tables() if table not in EXCLUDED_FROM_RLS
    ]
    for table in targets:
        op.execute(f"DROP POLICY IF EXISTS {POLICY_NAME} ON {table};")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY;")
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY;")
