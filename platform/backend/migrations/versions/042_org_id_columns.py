# SPDX-License-Identifier: MPL-2.0
"""Org-scoping columns for every TENANT table (F8.2 Phase A).

Revision ID: 042

Revises: 041

NUMBERING NOTE
--------------
Alembic links by ID, not by numeral. ``042`` was chosen as ``max(existing)+1``
AT AUTHORING TIME (``alembic heads`` reported ``041`` - the F8.1 org-schema
revision) and ``down_revision`` points at that ACTUAL head. If a parallel
workstream lands above 041 meanwhile, re-chain this file rather than renaming it.

WHY THIS REVISION EXISTS
------------------------
F8.1 created the tenancy skeleton (``organizations``, ``org_memberships``,
``invitations``, ``project_role_overrides``, ``projects.org_id``). Nothing else
in the schema knew an organisation existed, so F8.2's engine-enforced isolation
(Postgres ROW LEVEL SECURITY, revision ``043``) had no column to key on. This
revision adds exactly one thing - a nullable ``org_id UUID`` plus an index - to
every TENANT table, and backfills it from the relationships the platform already
maintains. Policies, RLS and the ``SET LOCAL`` plumbing arrive in 043; writers
start stamping the column progressively thereafter.

CLASSIFICATION - WHICH TABLES GET AN org_id, AND WHY
----------------------------------------------------
Three buckets, decided per table rather than mechanically:

IDENTITY / GLOBAL - deliberately UNTOUCHED (no org_id, no policy, ever):

* ``users``, ``access_tokens``, ``refresh_tokens``, ``password_history``,
  ``revoked_tokens`` - a principal exists before it joins an organisation;
  scoping them would make login impossible to resolve.
* ``oauth_clients``, ``oauth_authorization_codes``, ``auth_audit_logs`` - the
  OAuth/auth machinery is installation-wide; ``auth_audit_logs`` records
  protocol events, not tenant actions.
* ``price_snapshots``, ``price_terms`` - vendor price catalogue, replicated
  identically for every org (air-gapped installs ship copies; F9.8).
* ``recipes`` - the PUBLISHED catalogue (F3.2). Org-private recipes are a
  P5.6 marketplace concern, not a tenancy fact.
* ``checkpoint_blobs``, ``checkpoint_checkpoints``, ``checkpoint_writes``,
  ``processed_events`` - LangGraph/engine INTERNALS keyed by thread id and
  idempotency key. They hold no business data and are addressed by opaque
  identifiers, never listed by a user-facing query.
* ``organizations``, ``org_memberships``, ``invitations``,
  ``project_role_overrides`` - the tenancy tables THEMSELVES; scoping them by
  their own key is circular.
* ``projects`` - the tenancy ANCHOR: it already carries ``org_id`` from 041.
* licence state - file-based (``data/licenses``), not a table at all (F9.4).
* ``audit_logs`` - **DEFERRED to F8.8** by explicit decision: auditing is the
  one subsystem that must keep answering questions about rows whose org is
  unknown, and retrofitting it needs a documented legacy-visibility rule. Touching
  it here would pre-empt that design.

TENANT - receives ``org_id`` (everything hanging off a project, a user or a
workspace): the F1 CRUD families (``ai_generations``, ``deployments``,
``model_configs``, ``git_repositories``, ``cloud_credentials``, ``team_members``,
``api_keys``, ``billing_records``, ``user_repo_configs``), the generation
analytics (``generation_metrics``), pricing inputs/outputs
(``cost_assumptions``, ``cost_estimates``), the architect session family
(``architect_sessions``, ``architect_options``), the pipeline family
(``pipelines``, ``pipeline_logs``, ``pipeline_phase_history``), the OpenTofu
family (``tofu_runs``, ``tofu_artifacts``), the STATE family
(``project_state_backends``, ``project_state_encryption``, ``state_versions``,
``rollback_artifacts``, ``state_addresses``), CONFIG MANAGEMENT
(``cm_bindings``, ``cm_runs``, ``cm_fact_snapshots``), IMPORT/ADOPTION
(``import_sessions``, ``import_inventory``, ``import_artifacts``,
``import_adoptions``, ``repo_adoption_evaluations``), MONITORING/DRIFT
(``monitoring_schedules``, ``drift_scans``, ``drift_events``,
``drift_alert_settings``, ``drift_alert_deliveries``, ``aws_config_events``,
``shadow_infra_snapshots``), REMEDIATION (``remediation_proposals``,
``remediation_whitelist``, ``remediation_class_streaks``, ``autonomy_settings``,
``gate_results``), APPROVALS (``change_windows``, ``plan_approvals``,
``proposal_escalations``, ``budget_decisions``) and the notification bell
(``notifications``).

GAP-2 DISPOSITION - ``session_states`` HAS NO project_id
---------------------------------------------------------
Recorded in ``tests/isolation/README.md`` as well. Decision: **INCLUDE, do not
exempt.** ``session_states`` is user-owned work (one build per prompting user),
so its org is derived from the OWNER'S membership, not from a project. The
column lands here and ``iterations``/``artifacts`` inherit it through
``session_id``. What is NOT solved by this revision: the READ path.
``PersistenceAdapter.list_sessions(user_id=None)`` still has no tenant floor
(isolation test 21 keeps pinning it) - closing that is an adapter change, and
until it lands the engine-level policy in 043 is the only thing standing between
a tenant-less caller and somebody else's sessions.

BACKFILL STRATEGIES
-------------------
Rows are attributed by the strongest relationship available, in this order:

1. ``hybrid``  - the table carries BOTH ``project_id`` and ``user_id``:
   ``COALESCE(project's org, owner's org)``. The project wins because a project
   belongs to exactly one org (041) while a user may hold several memberships.
2. ``project`` - project-scoped rows: straight ``JOIN projects``.
3. ``user``    - user-owned rows: the user's membership, preferring the org that
   owns their projects and falling back to the oldest membership (which is the
   default org 041 created for the entire pre-tenancy install base).
4. ``derived`` - rows that reach a tenant only THROUGH a parent
   (``iterations.session_id``, ``gate_results.proposal_id``, ...): the parent is
   walked first, then strategies 1-3 apply to the ancestor.

Everything is idempotent: ``ADD COLUMN IF NOT EXISTS``, ``WHERE org_id IS NULL``
guards on the updates, and replaying the revision converges instead of doubling.

UNMAPPED ROWS - MEASURED, NOT HIDDEN
------------------------------------
A row whose ancestry cannot be resolved simply keeps ``org_id IS NULL``; the
revision never guesses and never deletes. Operators can count the remainder with
the queries below (each returns ``(table, unmapped_rows)`` for one strategy
family) and the F8.2 shadow-read script prints the same totals:

    -- project-resolvable rows still unmapped:
    SELECT 'deployments', count(*) FROM deployments
     WHERE org_id IS NULL AND project_id IN (SELECT id FROM projects);
    -- user-resolvable rows still unmapped:
    SELECT 'api_keys', count(*) FROM api_keys
     WHERE org_id IS NULL
       AND user_id IN (SELECT user_id FROM org_memberships);
    -- session-descendant rows still unmapped:
    SELECT 'iterations', count(*) FROM iterations
     WHERE org_id IS NULL
       AND session_id IN (SELECT id FROM session_states);

EXPECTED RESULT ON AN UP-GRADED SINGLE-ORG INSTALL: **ZERO unmapped rows in
every family**, because 041 folds the whole pre-tenancy population into one
default organisation (every user is a member, every project points at it). Non-
zero counts mean either (a) a user with NO membership row - created outside the
041 backfill - or (b) a descendant whose parent row is missing. Both are
reported, neither is repaired blindly: ``org_id`` stays NULLABLE precisely so an
ambiguous row is visible instead of silently adopted by the wrong tenant.
Tightening the column to NOT NULL is a SEPARATE, later revision taken once the
writer paths provably stamp it (Phase C audit).

MIGRATOR NOTES
--------------
Pure DDL plus bulk UPDATEs; no role privileges are required beyond table
ownership. Unlike 043 this revision does NOT enable RLS, so a non-superuser
migrator runs it unaided. Bulk updates touch every tenant row once - on a large
install run them inside the normal alembic transaction and expect a brief
ACCESS EXCLUSIVE lock per table while the column is added.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List

from alembic import op
from sqlalchemy import inspect as sa_inspect

logger = logging.getLogger(__name__)

# revision identifiers
revision = "042"
down_revision = "041"
branch_labels = None
depends_on = None


#: Tables this revision REFUSES to touch (see the CLASSIFICATION section above).
#: Encoded as data so the accompanying unit test can assert the exclusion list
#: stays exhaustive rather than drifting.
UNTOUCHED_GLOBAL_TABLES: tuple[str, ...] = (
    "users",
    "access_tokens",
    "refresh_tokens",
    "password_history",
    "revoked_tokens",
    "oauth_clients",
    "oauth_authorization_codes",
    "auth_audit_logs",
    "price_snapshots",
    "price_terms",
    "recipes",
    "checkpoint_blobs",
    "checkpoint_checkpoints",
    "checkpoint_writes",
    "processed_events",
    "organizations",
    "org_memberships",
    "invitations",
    "project_role_overrides",
    "projects",
)

#: Deferred by design - ``audit_logs`` belongs to F8.8, not here.
DEFERRED_TABLES: tuple[str, ...] = ("audit_logs",)


def _org_of_user(user_expr: str) -> str:
    """Sub-select resolving ``user_expr`` to that user's organisation.

    Preference order mirrors the backfill contract: the org that owns the user's
    projects first (a project belongs to exactly one org), then the OLDEST
    membership - which is the default org 041 minted for the pre-tenancy install
    base - and finally the org id itself so the choice is deterministic across
    replays.
    """
    return f"""(
            SELECT om.org_id
            FROM org_memberships om
            WHERE om.user_id = {user_expr}
            ORDER BY (EXISTS (
                        SELECT 1 FROM projects pj
                        WHERE pj.user_id = om.user_id AND pj.org_id = om.org_id
                     )) DESC,
                     om.created_at ASC,
                     om.org_id ASC
            LIMIT 1
        )"""


def _org_of_project(project_expr: str) -> str:
    """Sub-select resolving a ``project_id`` expression to its organisation."""
    return f"(SELECT pj.org_id FROM projects pj WHERE pj.id = {project_expr})"


def _org_of_session_owner(session_expr: str) -> str:
    """Organisation of the USER who owns the session (GAP-2 disposition)."""
    return _org_of_user(f"(SELECT ss.user_id FROM session_states ss WHERE ss.id = {session_expr})")


#: ``table -> (strategy, sql-expression-producing-the-org-id)``.
#: Strategies are documented in the module docstring; the expression is spliced
#: into ``UPDATE <table> tgt SET org_id = <expression> WHERE tgt.org_id IS NULL``.
_BACKFILLS: Dict[str, Any] = {
    # --- hybrid: project first, owner as fallback -------------------------
    "ai_generations": ("hybrid", f"COALESCE({_org_of_project('tgt.project_id')}, "
                                 f"{_org_of_user('tgt.user_id')})"),
    "deployments": ("hybrid", f"COALESCE({_org_of_project('tgt.project_id')}, "
                              f"{_org_of_user('tgt.user_id')})"),
    "model_configs": ("hybrid", f"COALESCE({_org_of_project('tgt.project_id')}, "
                                f"{_org_of_user('tgt.user_id')})"),
    "git_repositories": ("hybrid", f"COALESCE({_org_of_project('tgt.project_id')}, "
                                   f"{_org_of_user('tgt.user_id')})"),
    "cloud_credentials": ("hybrid", f"COALESCE({_org_of_project('tgt.project_id')}, "
                                    f"{_org_of_user('tgt.user_id')})"),
    "team_members": ("hybrid", f"COALESCE({_org_of_project('tgt.project_id')}, "
                               f"{_org_of_user('tgt.user_id')})"),
    "notifications": ("hybrid", f"COALESCE({_org_of_project('tgt.project_id')}, "
                                f"{_org_of_user('tgt.user_id')})"),
    # --- project-scoped ---------------------------------------------------
    "generation_metrics": ("project", _org_of_project("tgt.project_id")),
    "cost_assumptions": ("project", _org_of_project("tgt.project_id")),
    "cost_estimates": ("project", _org_of_project("tgt.project_id")),
    "architect_sessions": ("project", _org_of_project("tgt.project_id")),
    "budget_decisions": ("project", _org_of_project("tgt.project_id")),
    "cm_bindings": ("project", _org_of_project("tgt.project_id")),
    "cm_runs": ("project", _org_of_project("tgt.project_id")),
    "cm_fact_snapshots": ("project", _org_of_project("tgt.project_id")),
    "monitoring_schedules": ("project", _org_of_project("tgt.project_id")),
    "drift_scans": ("project", _org_of_project("tgt.project_id")),
    "drift_events": ("project", _org_of_project("tgt.project_id")),
    "drift_alert_settings": ("project", _org_of_project("tgt.project_id")),
    "drift_alert_deliveries": ("project", _org_of_project("tgt.project_id")),
    "aws_config_events": ("project", _org_of_project("tgt.project_id")),
    "shadow_infra_snapshots": ("project", _org_of_project("tgt.project_id")),
    "state_addresses": ("project", _org_of_project("tgt.project_id")),
    "repo_adoption_evaluations": ("project", _org_of_project("tgt.project_id")),
    "remediation_proposals": ("project", _org_of_project("tgt.project_id")),
    "remediation_whitelist": ("project", _org_of_project("tgt.project_id")),
    "remediation_class_streaks": ("project", _org_of_project("tgt.project_id")),
    "autonomy_settings": ("project", _org_of_project("tgt.project_id")),
    "change_windows": ("project", _org_of_project("tgt.project_id")),
    "proposal_escalations": ("project", _org_of_project("tgt.project_id")),
    "project_state_backends": ("project", _org_of_project("tgt.project_id")),
    "project_state_encryption": ("project", _org_of_project("tgt.project_id")),
    "state_versions": ("project", _org_of_project("tgt.project_id")),
    "rollback_artifacts": ("project", _org_of_project("tgt.project_id")),
    "import_sessions": ("project", _org_of_project("tgt.project_id")),
    "import_adoptions": ("project", _org_of_project("tgt.project_id")),
    # --- user-owned -------------------------------------------------------
    "api_keys": ("user", _org_of_user("tgt.user_id")),
    "billing_records": ("user", _org_of_user("tgt.user_id")),
    "user_repo_configs": ("user", _org_of_user("tgt.user_id")),
    # GAP-2: session_states is USER-owned (no project_id column exists).
    "session_states": ("user", _org_of_user("tgt.user_id")),
    # --- descendants reached through a parent -----------------------------
    "iterations": ("derived", _org_of_session_owner("tgt.session_id")),
    "artifacts": ("derived", _org_of_session_owner("tgt.session_id")),
    "tofu_runs": ("derived", _org_of_session_owner("tgt.session_id")),
    "plan_approvals": ("derived", _org_of_session_owner("tgt.session_id")),
    "tofu_artifacts": (
        "derived",
        _org_of_user(
            "(SELECT ss.user_id FROM session_states ss "
            "JOIN tofu_runs tr ON tr.id = tgt.run_id WHERE ss.id = tr.session_id)"
        ),
    ),
    "pipelines": ("derived", _org_of_session_owner("tgt.session_id")),
    "pipeline_logs": ("derived", "(SELECT pl.org_id FROM pipelines pl WHERE pl.id = tgt.pipeline_id)"),
    "pipeline_phase_history": (
        "derived",
        "(SELECT pl.org_id FROM pipelines pl WHERE pl.id = tgt.pipeline_id)",
    ),
    "architect_options": (
        "derived",
        "(SELECT pj.org_id FROM architect_sessions ajs "
        "JOIN projects pj ON pj.id = ajs.project_id WHERE ajs.id = tgt.session_id)",
    ),
    "import_inventory": (
        "derived",
        "(SELECT pj.org_id FROM import_sessions ims "
        "JOIN projects pj ON pj.id = ims.project_id WHERE ims.id = tgt.session_id)",
    ),
    "import_artifacts": (
        "derived",
        "(SELECT pj.org_id FROM import_sessions ims "
        "JOIN projects pj ON pj.id = ims.project_id WHERE ims.id = tgt.session_id)",
    ),
    "gate_results": (
        "derived",
        "(SELECT pj.org_id FROM remediation_proposals rp "
        "JOIN projects pj ON pj.id = rp.project_id WHERE rp.id = tgt.proposal_id)",
    ),
}

#: Parent tables a DERIVED backfill walks through. Declared explicitly rather
#: than scraped out of the SQL so the existence guard below stays readable - and
#: because several ancestors (``session_states`` above all) live OUTSIDE the
#: alembic spine: they are created by ``db/migrations/create_postgres_schema.py``
#: or by ``PersistenceAdapter.metadata.create_all``, so an alembic-only database
#: legitimately lacks them and the backfill must degrade to "column added, rows
#: left NULL" instead of exploding.
_DEPENDENCIES: Dict[str, tuple[str, ...]] = {
    "iterations": ("session_states",),
    "artifacts": ("session_states",),
    "tofu_runs": ("session_states",),
    "plan_approvals": ("session_states",),
    "tofu_artifacts": ("session_states", "tofu_runs"),
    "pipelines": ("session_states",),
    "pipeline_logs": ("pipelines",),
    "pipeline_phase_history": ("pipelines",),
    "architect_options": ("architect_sessions",),
    "import_inventory": ("import_sessions",),
    "import_artifacts": ("import_sessions",),
    "gate_results": ("remediation_proposals",),
}

#: Alphabetical convenience view of the classification (unit-test friendly).
TENANT_TABLES: tuple[str, ...] = tuple(sorted(_BACKFILLS))

#: Populated by :func:`upgrade` so :func:`downgrade` reverses exactly what this
#: run actually altered (some tables only exist on certain installs).
_APPLIED: List[str] = []


def _bind() -> Any:
    return op.get_bind()


def _table_exists(name: str) -> bool:
    """Existence probe - several families live outside the alembic spine.

    ``session_states``/``iterations``/``artifacts``/``user_repo_configs``/
    ``processed_events`` are created by ``db/migrations/create_postgres_schema.py``
    and by ``PersistenceAdapter.metadata.create_all`` rather than by a numbered
    revision, so a fresh alembic-only database may legitimately lack them. The
    revision must not fail on their absence.
    """
    inspector = sa_inspect(_bind())
    try:
        return bool(inspector.has_table(name))
    except Exception:  # pragma: no cover - exotic backends without reflection
        logger.warning("org_id columns: cannot reflect %s; skipping", name)
        return False


def upgrade() -> None:
    applied: List[str] = []
    # ITERATION ORDER IS LOAD-BEARING: ``_BACKFILLS`` is declared
    # PARENT-BEFORE-CHILD (``pipelines`` above ``pipeline_logs``,
    # ``remediation_proposals`` above ``gate_results``, ...), because a derived
    # backfill reads its ancestor's freshly-populated ``org_id``. Alphabetising
    # this loop silently breaks that invariant - the companion unit test pins the
    # ordering instead of trusting whoever edits the dict next.
    for table, (strategy, expression) in _BACKFILLS.items():
        if not _table_exists(table):
            logger.info("org_id columns: %s absent, skipping", table)
            continue
        # NULLABLE ON PURPOSE: tightened only after the Phase C writer audit.
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS org_id UUID;")
        # Composite-leading index: every tenant query narrows on org_id first.
        op.execute(f"CREATE INDEX IF NOT EXISTS ix_{table}_org_id ON {table} (org_id);")
        missing = [dep for dep in _DEPENDENCIES.get(table, ()) if not _table_exists(dep)]
        if missing:
            # Column + index still land (cheap, and the policy in 043 needs the
            # column to exist); only the ATTRIBUTION waits for its ancestor.
            logger.warning(
                "org_id columns: %s left un-backfilled - missing parent(s) %s",
                table,
                ", ".join(missing),
            )
        else:
            op.execute(
                f"UPDATE {table} tgt SET org_id = {expression} "
                "WHERE tgt.org_id IS NULL;"
            )
        applied.append(table)
        logger.info("org_id columns: %s backfilled (%s)", table, strategy)
    _APPLIED.extend(applied)
    logger.info("org_id columns: %d tenant table(s) scoped", len(applied))


def downgrade() -> None:
    # Reverse exactly what this run touched (see _APPLIED); when a downgrade is
    # issued in a FRESH process the list is empty, so fall back to the full
    # classification and let the existence probe filter it.
    targets = list(reversed(_APPLIED)) or list(reversed(TENANT_TABLES))
    for table in targets:
        if not _table_exists(table):
            continue
        op.execute(f"DROP INDEX IF EXISTS ix_{table}_org_id;")
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS org_id;")
