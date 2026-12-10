# SPDX-License-Identifier: MPL-2.0
"""Hybrid-tenancy engine registry (P5.8): shared RLS vs dedicated Postgres.

Revision ID: 049

Revises: 048

WHAT CHANGES AND WHY
--------------------
F8's research conclusion (EVOLUTION-PLAN §F8, "Hybrid: shared RLS for the mass,
dedicated DB for enterprise/BYOK") splits the tenancy question in two:

* the MASS MARKET stays on the shared engine, isolated by the RLS policies of
  migration 043 - one pool, one migration path, engine-enforced separation;
* ENTERPRISE organisations may be granted a DEDICATED PostgreSQL instance -
  physical isolation, independent backup/restore, independent resize - paid for
  by the operational cost of N databases instead of one.

Choosing between them has to be DATA, not code: which engine an org rides must
change per customer without a redeploy, must survive a rollback, and must be
auditable. Hence :table:`org_engines` - one row per organisation saying WHICH
engine serves it and, for dedicated rows, WHERE ITS CREDENTIALS LIVE.

THE COLUMN THAT MATTERS MOST IS THE ONE THAT HOLDS NO SECRETS
-------------------------------------------------------------
``dsn_ref`` is a POINTER into the secret store (an OpenBao/KV path, optionally
``#field``), never a connection string. A DSN embeds username AND password, so
storing one here would put a plaintext credential in the table that every
reporting query, replica and pg_dump copies - the exact mistake F2.1/F2.2 spent
two cards undoing for OpenTofu state. Two guards make that structural rather
than aspirational:

* the router (:mod:`db.engine_router`) REFUSES to read a ref that looks like a
  DSN and pulls the real value from the secret store at resolution time;
* the CHECK constraint ``org_engines_dsn_ref_not_a_dsn`` rejects any value
  containing ``://`` at the database, so even a hand-written INSERT - or a
  migration copied forward by a nervous operator - cannot plant one.

``engine_kind`` is a CHECK-constrained VARCHAR rather than a native ``ENUM``
for the reason 015 gave: adding a kind (``byok``, ``read-replica``) must not
require a type-modification migration on a locked catalogue. Same trick as
``041_org_tenancy_schema``'s role vocabulary.

``status`` exists because provisioning is a PROCESS, not an instant: a row can
be registered while its database is still being created or migrated. Only
``active`` rows are routable; ``provisioning`` and ``retired`` rows make the
router fall back to the shared engine with a loud warning metric, which is the
safe direction to fail (shared RLS still isolates correctly).

BACKFILL: every organisation that exists today rides the shared engine, so the
registry gains one ``shared`` row per org. ``ON CONFLICT (org_id) DO NOTHING``
makes the migration replay-safe - re-running converges instead of duplicating
or clobbering a row an operator has since promoted to ``dedicated``.

PLAIN SQL, PG15 DIALECT
-----------------------
``CREATE TABLE IF NOT EXISTS`` / ``CREATE INDEX IF NOT EXISTS`` /
``ON CONFLICT`` throughout, with named CHECK constraints added through the
``pg_constraint`` probe (CHECK has no ``IF NOT EXISTS``) - the technique of
013/015/048. Additive only: no existing table is altered, so rolling back this
card cannot lose tenant data.

NUMBERING NOTE (recomputed at authoring time, as WORKSPACE-CONVENTIONS.md demands)
----------------------------------------------------------------------------------
``.venv/bin/python -m alembic heads`` reported ``048`` (recipe_gallery, P5.6) as
the sole head, so this revision takes ``049`` and chains onto ``048``. Alembic
walks LINKS, not numerals - whoever lands next relinks.
"""

from alembic import op

# revision identifiers
revision = "049"
# Chains onto the tip present on the tree at authoring time: 048
# (recipe_gallery, P5.6). Verified via `alembic heads`, not inherited -
# alembic links by ID, never by filename order.
down_revision = "048"
branch_labels = None
depends_on = None


_ENGINE_KIND_CHECK = "org_engines_engine_kind_allowed"
_STATUS_CHECK = "org_engines_status_allowed"
_NOT_A_DSN_CHECK = "org_engines_dsn_ref_not_a_dsn"
_REF_PRESENT_FOR_DEDICATED_CHECK = "org_engines_dsn_ref_required_when_dedicated"


def _add_check(constraint: str, expression: str) -> None:
    """Add a named CHECK on ``org_engines`` iff absent (CHECK lacks IF NOT EXISTS)."""
    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = '{constraint}'
            ) THEN
                ALTER TABLE org_engines
                    ADD CONSTRAINT {constraint} CHECK ({expression});
            END IF;
        END
        $$;
    """)


def upgrade() -> None:
    # ------------------------------------------------------------------
    # org_engines - which database serves which organisation
    # ------------------------------------------------------------------
    # Surrogate UUID id + UNIQUE(org_id), matching the 041 house shape: one row
    # PER ORG is the invariant, expressed as a constraint rather than as a hope
    # in application code. ON DELETE CASCADE mirrors org_memberships - removing
    # an org removes its routing decision with it.
    op.execute("""
        CREATE TABLE IF NOT EXISTS org_engines (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            org_id UUID NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
            engine_kind VARCHAR(32) NOT NULL DEFAULT 'shared',
            dsn_ref VARCHAR(512),
            status VARCHAR(32) NOT NULL DEFAULT 'active',
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            CONSTRAINT org_engines_org_id_key UNIQUE (org_id)
        );
    """)
    # Fleet-size facet: "which orgs are on dedicated hardware" is an ops query
    # run constantly and filtered constantly; the unique index on org_id cannot
    # serve it.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_org_engines_engine_kind "
        "ON org_engines (engine_kind);"
    )

    # Vocabulary. Native ENUM deliberately avoided (see module docstring).
    _add_check(
        _ENGINE_KIND_CHECK,
        "engine_kind IN ('shared', 'dedicated')",
    )
    _add_check(
        _STATUS_CHECK,
        "status IN ('provisioning', 'active', 'retired')",
    )
    # THE anti-plaintext guard: a connection string always carries "://"
    # (postgresql://user:pass@host/db). Refusing it here means the registry can
    # physically not hold a credential, whatever writes to it.
    _add_check(
        _NOT_A_DSN_CHECK,
        "dsn_ref IS NULL OR position('://' IN dsn_ref) = 0",
    )
    # A dedicated row without a pointer would route to nowhere; a shared row
    # WITH one would imply a secret nobody reads. Both shapes are mistakes.
    _add_check(
        _REF_PRESENT_FOR_DEDICATED_CHECK,
        "(engine_kind = 'dedicated') = (dsn_ref IS NOT NULL AND btrim(dsn_ref) <> '')",
    )

    # ------------------------------------------------------------------
    # BACKFILL - every pre-existing org rides the shared engine
    # ------------------------------------------------------------------
    # Replay-safe: DO NOTHING preserves any row an operator already promoted,
    # so re-applying this revision can never demote a dedicated org back to
    # shared (which would silently move a paying tenant onto shared hardware).
    op.execute("""
        INSERT INTO org_engines (org_id, engine_kind, dsn_ref, status)
        SELECT o.id, 'shared', NULL, 'active'
        FROM organizations o
        ON CONFLICT (org_id) DO NOTHING;
    """)


def downgrade() -> None:
    """Drop the registry. Constraints/index travel with the table."""
    op.execute("DROP INDEX IF EXISTS ix_org_engines_engine_kind;")
    op.execute("DROP TABLE IF EXISTS org_engines;")
