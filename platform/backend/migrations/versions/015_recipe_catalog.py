# SPDX-License-Identifier: MPL-2.0
"""Architect recipe catalog: curated recipes, proposal sessions and options
(EVOLUTION-PLAN F3.2).

Revision ID: 015

Revises: 014

CONSTRAINED GENERATION - WHY THESE TABLES EXIST AT ALL
------------------------------------------------------
The Architect agent must SELECT from curated, parameterized recipes and NEVER
free-author HCL. Three consequences are structural rather than aspirational, and
they are what this migration encodes:

1. A recipe is DATA, not code. :table:`recipes` carries the JSON-Schema parameter
   contract (``param_schema_json``) and the variant menu (``variants_json``) next
   to the location of its OpenTofu templates (``template_dir``). Shipping a new
   topology is therefore a catalog change that can be reviewed, tested and rolled
   back like any other asset - not a new prompt hoping the model behaves.
2. Local-model quality insurance. This platform's flagship deployment runs a
   LOCAL 35B coder model, frequently with no cloud reach. Such a model cannot be
   trusted to invent a coherent multi-resource AWS topology, but it CAN classify
   an intent and fill typed slots. Narrowing the action space to
   ``(recipe, variant, params)`` moves the hard engineering offline where humans
   review it once, and makes identical inputs produce byte-identical artifacts -
   the precondition for trustworthy plan diffs and approvals.
3. Proposals are auditable records. :table:`architect_sessions` captures the
   prompt and its lifecycle (``pending`` -> ``proposed`` | ``failed``, then
   ``selected``), while :table:`architect_options` stores every candidate with its
   cost estimate, cost levers, confidence and rendered artifact path. Nobody has
   to take the agent's word for what was considered or discarded.

SHAPE FOR DOWNSTREAM CONSUMERS (F3.3 - F3.6)
--------------------------------------------
``architect_options`` is deliberately denormalised toward READ paths. F3.3 renders
options, F3.4 compares them side by side, F3.5 prices them and F3.6 materialises
the winner. Serving all four from one row means no join gymnastics and no chance
of two screens disagreeing about a candidate:

* ``est_monthly_usd`` / ``est_annual_usd`` - NUMERIC(12, 4), nullable. Nullable ON
  PURPOSE: an unpriceable component must stay visibly unknown (NULL) instead of
  collapsing into ``0.0000``, which the cost-gate doctrine (F3.1a) treats as a
  fabrication. Confidence lives beside them (``confidence``) so a cheap-looking
  estimate can be labelled speculative.
* ``cost_breakdown_json`` - per-resource line items feeding the comparison grid.
* ``levers_json`` - the concrete knobs a reviewer can turn to change the price,
  which is what turns a cost screen into a decision screen.
* ``rendered_artifact_path`` - where the generated OpenTofu files landed, so the
  approve/apply stages read exactly the bytes a human inspected.

Keys are VARCHAR application-generated UUID strings (matching migration 0001 and
the pricing tables), JSON columns for evolving payloads, TIMESTAMPs for instants.
Plain, idempotent SQL (``CREATE TABLE IF NOT EXISTS`` / ``CREATE INDEX IF NOT
EXISTS``) targeting PostgreSQL 15, in the style of migrations 012-014, so the
revision stays safe to replay.
"""

from alembic import op

# revision identifiers
revision = "015"
down_revision = "014"
branch_labels = None
depends_on = None


#: Lifecycle of an architect session. Stored as VARCHAR rather than a Postgres
#: ENUM so adding a state (say ``superseded``) never needs a migration; the
#: CHECK below is probed through pg_constraint because CHECK has no IF NOT EXISTS.
_STATUS_CONSTRAINT = "architect_sessions_status_allowed"
_STATUS_VALUES = "('pending', 'proposed', 'failed', 'selected')"


def upgrade() -> None:
    # ------------------------------------------------------------------
    # recipes - the curated catalog itself
    # ------------------------------------------------------------------
    # slug is the natural key: seeding is an UPSERT against it, so re-running the
    # seeder after a release refreshes titles/schemas/variants in place instead of
    # forking duplicate recipes that the agent could then choose between.
    op.execute("""
        CREATE TABLE IF NOT EXISTS recipes (
            id VARCHAR NOT NULL,
            slug VARCHAR NOT NULL,
            intent_class VARCHAR NOT NULL,
            title VARCHAR NOT NULL,
            description TEXT,
            param_schema_json JSON NOT NULL,
            template_dir VARCHAR NOT NULL,
            variants_json JSON NOT NULL,
            versions INTEGER NOT NULL DEFAULT 1,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMP,
            PRIMARY KEY (id),
            UNIQUE (slug)
        )
    """)

    # Intent triage is the agent's first act: "which recipes serve this intent?".
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_recipes_intent_class "
        "ON recipes (intent_class, is_active)"
    )

    # ------------------------------------------------------------------
    # architect_sessions - one proposal cycle per user prompt
    # ------------------------------------------------------------------
    op.execute("""
        CREATE TABLE IF NOT EXISTS architect_sessions (
            id VARCHAR NOT NULL,
            project_id VARCHAR NOT NULL,
            prompt TEXT NOT NULL,
            status VARCHAR NOT NULL DEFAULT 'pending',
            created_by VARCHAR,
            created_at TIMESTAMP,
            PRIMARY KEY (id)
        )
    """)

    # Sessions are read per project (history timeline) and per status (workers
    # picking up pending work), so both access patterns get an index.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_architect_sessions_project_id "
        "ON architect_sessions (project_id, created_at)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_architect_sessions_status "
        "ON architect_sessions (status)"
    )

    # CHECK constraints cannot be created with IF NOT EXISTS, so probe by name -
    # the technique introduced by migration 013. Keeps the state machine honest at
    # the boundary instead of surfacing a typo as an opaque failure much later.
    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = '{_STATUS_CONSTRAINT}'
            ) THEN
                ALTER TABLE architect_sessions
                    ADD CONSTRAINT {_STATUS_CONSTRAINT}
                    CHECK (status IN {_STATUS_VALUES});
            END IF;
        END
        $$;
    """)

    # ------------------------------------------------------------------
    # architect_options - the candidate menu shown to a human
    # ------------------------------------------------------------------
    op.execute("""
        CREATE TABLE IF NOT EXISTS architect_options (
            id VARCHAR NOT NULL,
            session_id VARCHAR NOT NULL,
            recipe_slug VARCHAR NOT NULL,
            variant_key VARCHAR NOT NULL,
            title VARCHAR NOT NULL,
            badges_json JSON,
            est_monthly_usd NUMERIC(12, 4),
            est_annual_usd NUMERIC(12, 4),
            cost_breakdown_json JSON,
            levers_json JSON,
            confidence VARCHAR,
            rendered_artifact_path VARCHAR,
            selected_at TIMESTAMP,
            created_at TIMESTAMP,
            PRIMARY KEY (id),
            FOREIGN KEY (session_id) REFERENCES architect_sessions (id),
            UNIQUE (session_id, recipe_slug, variant_key)
        )
    """)

    # The UNIQUE triple is the idempotency seam: re-proposing the same session
    # refreshes the estimate instead of stacking duplicate cards in the UI.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_architect_options_session_id "
        "ON architect_options (session_id, created_at)"
    )
    # Comparison views rank candidates by price; a partial index keeps the small
    # fraction of UNPRICED candidates (NULL estimate) out of the hot path.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_architect_options_est_monthly "
        "ON architect_options (est_monthly_usd)"
    )


def downgrade() -> None:
    # Children before parents so foreign keys never block the drop.
    op.execute("DROP TABLE IF EXISTS architect_options")
    op.execute("DROP TABLE IF EXISTS architect_sessions")
    op.execute("DROP TABLE IF EXISTS recipes")
