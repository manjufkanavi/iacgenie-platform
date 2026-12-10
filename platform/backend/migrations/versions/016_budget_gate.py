# SPDX-License-Identifier: MPL-2.0
"""Budget policy gate: ``projects.max_monthly_cost`` + ``budget_decisions``
(EVOLUTION-PLAN F3.6).

Revision ID: 016

Revises: 015

FAIL-CLOSED PRICING MEETS FAIL-OPEN GATING
------------------------------------------
Two doctrines coexist in this platform and they pull in opposite directions:

* Pricing (F3.1a) is FAIL CLOSED. An unpriceable resource must stay visibly
  ``unknown`` - it may never collapse into ``$0.00``, because a fabricated zero
  is indistinguishable from "free" and silently corrupts every downstream
  judgement.
* Gating (this migration) is FAIL OPEN. A gate that blocks on MISSING data stops
  the fleet: air-gapped installs ship a partial price catalogue, brand-new
  resource kinds are unmapped for days, and refusing every such apply would make
  the product unusable precisely where customers need it most.

The reconciliation encoded here is narrow and deliberate: **block ONLY on a
confident over-budget estimate**. ``projects.max_monthly_cost`` NULL means
"unlimited" - there is literally nothing to enforce, so no decision can be
wrong. An estimate that is NULL/absent means "we do not know" - the apply
proceeds and the reason is LOGGED, never invented. Only a definite arithmetic
comparison (``estimate > limit``, both numbers known) may refuse an apply.

WHY THE AUDIT TABLE IS PART OF THE SCHEMA
-----------------------------------------
A gate that refuses infrastructure without a paper trail is indistinguishable
from flaky infrastructure. :table:`budget_decisions` therefore records EVERY
evaluation the gate performs - allowed, blocked AND overridden - with the exact
numbers it saw (``estimated_monthly_usd`` versus ``limit_monthly_usd``), the
rule outcome (``decision``), WHO authorised an override (``decided_by``) and
why (``reason``). Overrides are the dangerous path, so they are the loudest:
an ``override`` row names the principal that bypassed the ceiling, making
"somebody applied anyway" reconstructable months later. Both money columns are
nullable ON PURPOSE, mirroring ``architect_options.est_monthly_usd``: an unknown
figure stays NULL instead of pretending to be measured.

Shape choices follow migrations 0001/012-015: VARCHAR ids (application-generated
UUID strings, no DB sequences), NUMERIC(12, 4) money, TIMESTAMP instants, JSON
only where a payload genuinely evolves (here: nowhere - the row is flat by
design so it can be grepped straight out of a psql session). Plain, idempotent
SQL (``ADD COLUMN IF NOT EXISTS`` / guarded ``DO`` block / ``CREATE TABLE IF NOT
EXISTS``) targeting PostgreSQL 15, so the revision stays safe to replay; CHECK
constraints have no ``IF NOT EXISTS`` form, hence the ``pg_constraint`` probe
introduced by migration 013.
"""

from alembic import op

# revision identifiers
revision = "016"
down_revision = "015"
branch_labels = None
depends_on = None


#: Name of the non-negativity CHECK on ``projects.max_monthly_cost``. Named so
#: the guarded DO block below can detect it on replay (CHECK has no IF EXISTS).
_NON_NEGATIVE_CONSTRAINT = "projects_maxMonthlyCostNonNegative"

#: Allowed rule outcomes. Mirrored by services/policy/budget_gate.py
#: (DECISION_ALLOWED / DECISION_BLOCKED / DECISION_OVERRIDE).
_DECISION_VALUES = "'allowed', 'blocked', 'override'"


def upgrade() -> None:
    # ------------------------------------------------------------------
    # projects.max_monthly_cost - the ceiling itself
    # ------------------------------------------------------------------
    # NULL = unlimited. Existing rows gain the column at NULL, i.e. every
    # project created before this revision keeps applying exactly as before
    # until somebody consciously sets a ceiling. Zero is legal (a project may
    # be forbidden from spending anything); negatives are nonsense.
    op.execute(
        "ALTER TABLE projects "
        "ADD COLUMN IF NOT EXISTS max_monthly_cost NUMERIC(12, 4)"
    )

    # CHECK constraints cannot be created with IF NOT EXISTS, so probe pg_constraint
    # by name (technique from migration 013). Guards the boundary at the database
    # rather than trusting every writer to remember the sign convention.
    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = '{_NON_NEGATIVE_CONSTRAINT}'
            ) THEN
                ALTER TABLE projects
                    ADD CONSTRAINT {_NON_NEGATIVE_CONSTRAINT}
                    CHECK (max_monthly_cost IS NULL OR max_monthly_cost >= 0);
            END IF;
        END
        $$;
    """)

    # ------------------------------------------------------------------
    # budget_decisions - the audit trail of every evaluation
    # ------------------------------------------------------------------
    # Append-only in spirit: nothing in the codebase updates or deletes these
    # rows, so "what did the gate decide, and who waved it through?" stays
    # answerable for the lifetime of the deployment.
    op.execute("""
        CREATE TABLE IF NOT EXISTS budget_decisions (
            id VARCHAR NOT NULL,
            project_id VARCHAR NOT NULL,
            session_id VARCHAR,
            option_id VARCHAR,
            estimated_monthly_usd NUMERIC(12, 4),
            limit_monthly_usd NUMERIC(12, 4),
            decision VARCHAR NOT NULL,
            decided_by VARCHAR,
            reason TEXT,
            created_at TIMESTAMP,
            PRIMARY KEY (id)
        )
    """)

    # History is always read as "the last N decisions for this project", newest
    # first; the composite index serves that read (and prunes old rows cheaply).
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_budget_decisions_project_created "
        "ON budget_decisions (project_id, created_at)"
    )

    # Outcome vocabulary pinned at the boundary: a typo ('blcked') must fail loudly
    # on insert instead of becoming an invisible fourth state nobody enumerates.
    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'budget_decisions_decisionAllowed'
            ) THEN
                ALTER TABLE budget_decisions
                    ADD CONSTRAINT budget_decisions_decisionAllowed
                    CHECK (decision IN ({_DECISION_VALUES}));
            END IF;
        END
        $$;
    """)


def downgrade() -> None:
    # Constraint first (dropping the table would strand the constraint's intent),
    # then the audit table, then the ceiling column.
    op.execute(
        "ALTER TABLE budget_decisions DROP CONSTRAINT IF EXISTS "
        "budget_decisions_decisionAllowed"
    )
    op.execute("DROP TABLE IF EXISTS budget_decisions")
    op.execute(
        "ALTER TABLE projects DROP CONSTRAINT IF EXISTS "
        f"{_NON_NEGATIVE_CONSTRAINT}"
    )
    op.execute("ALTER TABLE projects DROP COLUMN IF EXISTS max_monthly_cost")
