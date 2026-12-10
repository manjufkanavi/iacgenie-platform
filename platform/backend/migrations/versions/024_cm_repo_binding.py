# SPDX-License-Identifier: MPL-2.0
"""Repo-binding coordinates ride on ``cm_bindings`` (EVOLUTION-PLAN F1.5).

Revision ID: 024

Revises: 023

WHAT CHANGES AND WHY
--------------------
F1.2 taught the platform to drive a configuration manager through a
:table:`cm_bindings` row; F1.3 taught it to FETCH a playbook body from a forge
(:mod:`services.gitea_client`) - but the coordinates of THAT repository lived
inside the free-form ``config`` JSON, invisible to queries and unvalidatable by
the schema. F1.5 promotes the binding to a first-class citizen of the Settings
surface, and a Settings surface deserves real columns:

* :column:`cm_bindings.repo_url`    - the forge repository (``https://...`` or
  ``git@host:owner/repo.git``); NULL for a binding that is configured purely
  from the API (legal, and what every pre-F1.5 row is);
* :column:`cm_bindings.repo_branch` - branch/tag/ref to read playbooks from;
  NULL means "the runner's default branch";
* :column:`cm_bindings.repo_subdir` - directory inside the repository that
  holds the playbook; NULL means the repository root;
* :column:`cm_bindings.inventory_mode` - WHERE the host list came from:
  ``'tofu_outputs'`` (derived from the OpenTofu state, the F1.2/F1.3 behaviour)
  or ``'manual'`` (typed by an operator in Settings and stored verbatim).

WHY FOUR COLUMNS INSTEAD OF A NEW TABLE
---------------------------------------
A binding ALREADY is "tool + inventory + config + secret_ref". Splitting the
repository coordinates into ``cm_bindings_repos`` would buy a one-to-one join
and sell it at the price of every read becoming two statements, every write
becoming two transactions, and a class of orphan-row bugs. One binding, one
row: the relationship is functional, so the columns belong here.

WHY ``inventory_mode`` IS NOT NULL WITH A DEFAULT
-------------------------------------------------
Every row that exists today WAS derived from Terraform outputs - there is no
third possibility to represent. A NOT NULL column with the ``'tofu_outputs'``
default makes existing rows truthful on arrival and lets readers compare values
without a NULL branch. The CHECK pins the vocabulary (two values, both spelled
exactly as :data:`services.cm_runner.INVENTORY_MODES` spells them) because a
silent third mode would mean "derive the inventory from something nobody
implemented".

CHAIN NOTE: 018 stays RESERVED for the deferred F2.4 drift work; this revision
chains 017 <- 019 <- 020 <- 021 <- 022 <- 023 <- 024. The intermediate links
were renumbered by their own workstreams (three sibling drafts once claimed
``020``); the chain above is what :mod:`alembic` resolves today, and this
revision attaches to ITS head rather than assuming a number.

Shape follows migrations 013/017/019/020 exactly: plain idempotent SQL for
PostgreSQL 15 (``ADD COLUMN IF NOT EXISTS`` per column), plus the named
``pg_constraint`` probe for the CHECK, which has no ``IF NOT EXISTS`` spelling.
Like its neighbours the constraint name is written UNQUOTED, so PostgreSQL folds
it to ``ck_cm_bindings_inventory_mode`` (already lowercase) and the DROP/ADD
pair replays safely.

THIS DOWNGRADE LOSES DATA: reverting drops the CHECK and all four columns, so every
repository binding and every manually typed host list is gone - the bindings
survive (their tool/inventory/config are untouched) but the coordinates that
said WHERE their playbooks live do not. Archiving ``repo_url`` elsewhere first
is an operator decision this migration refuses to make automatically.
"""

from alembic import op

# revision identifiers
revision = "024"
down_revision = "022"  # committed head at commit time (021/022 landed mid-authoring); any sibling landing after 024 chains onto it — alembic links by ID, not numeral order
branch_labels = None
depends_on = None

#: Name of the inventory-mode CHECK (written unquoted, per the 017/019 idiom).
_INVENTORY_MODE_CONSTRAINT = "ck_cm_bindings_inventory_mode"

#: The vocabulary the CHECK enforces. Mirrors services/cm_runner.INVENTORY_MODES.
_INVENTORY_MODES = "'tofu_outputs', 'manual'"

#: Value stamped onto every pre-existing binding (and the column default).
_DEFAULT_INVENTORY_MODE = "tofu_outputs"


def _install_inventory_mode_check() -> None:
    """(Re-)add the inventory-mode CHECK guarded by the pg_constraint probe."""
    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = '{_INVENTORY_MODE_CONSTRAINT}'
            ) THEN
                ALTER TABLE cm_bindings
                    ADD CONSTRAINT {_INVENTORY_MODE_CONSTRAINT}
                    CHECK (inventory_mode IN ({_INVENTORY_MODES}));
            END IF;
        END
        $$;
    """)


def _drop_inventory_mode_check() -> None:
    """Remove the CHECK through the SAME probe (idempotent on replay)."""
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = '{_INVENTORY_MODE_CONSTRAINT}'
            ) THEN
                ALTER TABLE cm_bindings DROP CONSTRAINT {_INVENTORY_MODE_CONSTRAINT};
            END IF;
        END
        $$;
    """)


def upgrade() -> None:
    # ------------------------------------------------------------------
    # 1) Repository coordinates - WHERE the playbooks live.
    # ------------------------------------------------------------------
    # All three nullable: a binding configured entirely through the API (no
    # forge involved) remains legal, and pre-F1.5 rows are correct on arrival.
    op.execute("ALTER TABLE cm_bindings ADD COLUMN IF NOT EXISTS repo_url VARCHAR(512)")
    op.execute("ALTER TABLE cm_bindings ADD COLUMN IF NOT EXISTS repo_branch VARCHAR(255)")
    op.execute("ALTER TABLE cm_bindings ADD COLUMN IF NOT EXISTS repo_subdir VARCHAR(512)")

    # ------------------------------------------------------------------
    # 2) inventory_mode - WHERE the host list came from.
    # ------------------------------------------------------------------
    # NOT NULL DEFAULT: every row today was derived from the tofu outputs.
    op.execute(
        "ALTER TABLE cm_bindings "
        "ADD COLUMN IF NOT EXISTS inventory_mode VARCHAR(32) NOT NULL "
        f"DEFAULT '{_DEFAULT_INVENTORY_MODE}'"
    )

    # Same probe-as-guard technique as 013/017/019: a typo must fail on WRITE
    # rather than mint a mode the renderer has never heard of.
    _install_inventory_mode_check()


def downgrade() -> None:
    # CHECK first, then the columns: dropping the column underneath its
    # constraint would leave the guard dangling. See the module docstring -
    # this throws away every repository binding coordinate.
    _drop_inventory_mode_check()
    op.execute("ALTER TABLE cm_bindings DROP COLUMN IF EXISTS repo_url")
    op.execute("ALTER TABLE cm_bindings DROP COLUMN IF EXISTS repo_branch")
    op.execute("ALTER TABLE cm_bindings DROP COLUMN IF EXISTS repo_subdir")
    op.execute("ALTER TABLE cm_bindings DROP COLUMN IF EXISTS inventory_mode")
