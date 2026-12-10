# SPDX-License-Identifier: MPL-2.0
"""Preview runs join the ledger: ``cm_runs.kind='preview'`` + ``mechanism`` (EVOLUTION-PLAN F1.4).

Revision ID: 020

Revises: 019

WHAT CHANGES AND WHY
--------------------
F1.4 introduces the uniform preview endpoint (``POST /api/cm/{pid}/preview``),
which executes ONE named preview MECHANISM (see :mod:`services.preview`) for a
binding and lands the outcome in the SAME ledger as converges, verifies and
dry-runs. Two schema adjustments make that honest:

* :constraint:`cm_runs_kindAllowed` widens from
  ``'converge', 'verify', 'dry-run'`` to ALSO permit ``'preview'``. Previews
  are synchronous look-only runs, but they deserve first-class citizenship in
  the history: "show me every preview we ever ran" must be one indexed query,
  not a convention buried in ``summary`` JSON.
* :column:`cm_runs.mechanism` (nullable ``VARCHAR(64)``) records WHICH preview
  mechanism produced a ``kind='preview'`` row - enabling questions like "show
  all why-run previews for this binding" without scraping summaries.

WHY THE MECHANISM VOCABULARY HAS NO CHECK CONSTRAINT
----------------------------------------------------
Deliberate asymmetry with ``kind``: the run KIND is a closed lifecycle
vocabulary mirrored by the CHECK, while the MECHANISM vocabulary lives in
:data:`services.preview.PREVIEW_MECHANISMS` and evolves faster than the schema
(a new tool preview is a Python-table edit, not a migration). Pinning it here
would demand a coordinated schema change for every additive mechanism - so the
column stays nullable and unconstrained, NULL for every non-preview row.

CHAIN NOTE: 018 stays RESERVED for the deferred F2.4 drift work (see
:migration:`019_projects_cm_tool`); this revision chains 017 <- 019 <- 020.

Shape follows migrations 013/017/019 exactly: plain idempotent SQL for
PostgreSQL 15. CHECK constraints have no ``IF NOT EXISTS`` form, hence the
named ``pg_constraint`` probe; the constraint name is written UNQUOTED (like
its neighbour in 017), so PostgreSQL folds it to ``cm_runs_kindallowed`` and
the DROP/ADD pair replays safely. Restoring the narrower CHECK on downgrade
will FAIL VALIDATION while ``kind='preview'`` rows exist - archiving or
removing them first is an operator decision this migration refuses to make
automatically (deleting evidence, or relabelling it, are both lies).
"""

from alembic import op

# revision identifiers
revision = "020"
down_revision = "019"  # 018 (drift) stays reserved for F2.4; chain skips the gap
branch_labels = None
depends_on = None

#: Name of the run-kind CHECK created by migration 017 (written unquoted
#: there, so PostgreSQL stored it lowercase; statements here fold alike).
_KIND_CONSTRAINT = "cm_runs_kindAllowed"

#: The ORIGINAL three-value vocabulary (restored by the downgrade).
_RUN_KIND_VALUES_V1 = "'converge', 'verify', 'dry-run'"

#: F1.4 vocabulary: previews join converges, verifies and dry-runs.
_RUN_KIND_VALUES_F14 = "'converge', 'verify', 'dry-run', 'preview'"


def _install_kind_check(values: str) -> None:
    """(Re-)add the kind CHECK guarded by the pg_constraint probe (013/017 idiom)."""
    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = '{_KIND_CONSTRAINT}'
            ) THEN
                ALTER TABLE cm_runs
                    ADD CONSTRAINT {_KIND_CONSTRAINT}
                    CHECK (kind IN ({values}));
            END IF;
        END
        $$;
    """)


def upgrade() -> None:
    # ------------------------------------------------------------------
    # 1) Widen cm_runs.kind: drop the 017-era CHECK, reinstall it wider.
    # ------------------------------------------------------------------
    # Dropping first is the only replay-safe spelling: a bare ADD would be a
    # no-op-probe skip against the OLD constraint, leaving 'preview' illegal.
    op.execute(f"ALTER TABLE cm_runs DROP CONSTRAINT IF EXISTS {_KIND_CONSTRAINT}")
    _install_kind_check(_RUN_KIND_VALUES_F14)

    # ------------------------------------------------------------------
    # 2) cm_runs.mechanism - WHICH preview produced a kind='preview' row.
    # ------------------------------------------------------------------
    # Nullable: every converge/verify/dry-run row leaves it NULL. No CHECK by
    # design - the vocabulary lives in services/preview.py (see module
    # docstring). Indexed implicitly by the existing project/history indexes;
    # a dedicated index arrives with the first query pattern that needs one.
    op.execute("ALTER TABLE cm_runs ADD COLUMN IF NOT EXISTS mechanism VARCHAR(64)")


def downgrade() -> None:
    # Restore the narrow vocabulary FIRST (while the column still exists, so
    # the revert is atomic per statement), then discard the column. WARNING:
    # re-validating the 3-value CHECK fails while preview rows remain - the
    # operator must archive/remove them first; this migration will not silently
    # delete or relabel run history.
    op.execute(f"ALTER TABLE cm_runs DROP CONSTRAINT IF EXISTS {_KIND_CONSTRAINT}")
    _install_kind_check(_RUN_KIND_VALUES_V1)
    op.execute("ALTER TABLE cm_runs DROP COLUMN IF EXISTS mechanism")
