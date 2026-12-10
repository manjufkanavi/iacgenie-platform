# SPDX-License-Identifier: MPL-2.0
"""Per-project remote OpenTofu state: ``project_state_backends`` (EVOLUTION-PLAN F2.1).

Revision ID: 025

Revises: 023

WHAT CHANGED AND WHY
--------------------
Before F2.1 a project's authoritative infrastructure state lived ONLY on the
sandbox volume (``$WORKSPACE_ROOT/<session_id>/terraform.tfstate``). Three
consequences drove this revision:

* durability - the volume is not backed up with the database, so losing a
  container meant losing the ability to destroy what was deployed;
* concurrency - nothing mediated two simultaneous applies, which corrupts state
  rather than merely racing;
* visibility - the dashboard could not answer "are remote states enabled for
  this project, and where do they live?".

``project_state_backends`` is the control-plane half of that story. The DATA
half (the actual objects) lives in MinIO behind a generated ``backend "s3"``
block rendered by :mod:`services.state_backend`; this table only records the
DECISION per project plus the coordinates it was decided with.

ONE ROW PER PROJECT, DEFAULTS THAT NEED NO MIGRATION
----------------------------------------------------
``project_id`` is the primary key AND the foreign key: a project has exactly
one state configuration, never several, and deleting a project deletes its
switch with it (``ON DELETE CASCADE``) - an orphaned row would resurrect a
backend for a project that no longer exists.

``state_backend_enabled`` defaults TRUE because the row is only ever written by
the provisioning endpoint, i.e. by somebody who just asked for remote state.
``bucket`` / ``key_prefix`` repeat the service defaults ('state',
'iacgenie/states') on purpose: a row is self-describing, so an operator reading
it learns WHERE the state went without joining against environment variables
that differ per container. Storing them also freezes the historical coordinate
when an operator later retargets the prefix.

SHAPE FOLLOWS MIGRATIONS 019/024 EXACTLY: plain idempotent SQL for PostgreSQL
15 (``CREATE TABLE IF NOT EXISTS``, replay-safe on its own), no CHECK probes
needed here because the columns admit no vocabulary worth pinning.

CHAIN NOTE: 018 stays RESERVED for the deferred F2.4 drift work. The NUMBER
(025) is the next free integer above the highest COMMITTED revision (024) -
read off the tree, never assumed. The LINK points at the CURRENT head, 023
(F7.3 ``remediation_proposals``, which itself revises 024): alembic resolves
IDs, not filename order, and hanging this revision off 024 instead would BRANCH
the chain into two heads and break ``alembic upgrade head`` for everybody
sharing the checkout. Verify with ``alembic heads`` (expect ``025`` alone).

THIS DOWNGRADE LOSES CONTROL DATA: reverting drops the table, so every
project's bucket/prefix decisions are gone. The OBJECTS in MinIO survive (this
migration never touches storage) - they simply become undiscoverable through
the API until somebody provisions again.
"""

from alembic import op

# revision identifiers
revision = "025"
# NUMBERING: 025 is the next FREE integer above the highest COMMITTED revision
# (024) - never guessed, read off the tree. LINKAGE: alembic resolves IDS, not
# numerals, and the F7.3 draft ``023_remediation_proposals`` already chains onto
# 024 (…<- 022 <- 024 <- 023), so attaching here to the CURRENT head keeps
# exactly ONE head; hanging off 024 instead would branch the chain and break
# ``alembic upgrade head`` for everybody sharing this checkout.
down_revision = "023"
branch_labels = None
depends_on = None

#: Table this revision introduces. Mirrored as a Core ``Table`` in
#: ``db.adapters.postgres_adapter.PostgreSQLAdapter._define_tables``.
_TABLE = "project_state_backends"

#: Defaults repeated from services/state_backend.py (DEFAULT_KEY_PREFIX and the
#: ``STORAGE_MINIO_STATE_BUCKET`` setting) so a row explains itself.
_DEFAULT_BUCKET = "state"
_DEFAULT_KEY_PREFIX = "iacgenie/states"


def upgrade() -> None:
    # ------------------------------------------------------------------
    # project_state_backends - the per-project remote-state switch
    # ------------------------------------------------------------------
    # PRIMARY KEY + FOREIGN KEY on the same column: one row per project, and
    # cascade-away when the project disappears.
    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_TABLE} (
            project_id           VARCHAR PRIMARY KEY
                REFERENCES projects(id) ON DELETE CASCADE,
            state_backend_enabled BOOLEAN NOT NULL DEFAULT TRUE,
            bucket               VARCHAR NOT NULL DEFAULT '{_DEFAULT_BUCKET}',
            key_prefix           VARCHAR NOT NULL DEFAULT '{_DEFAULT_KEY_PREFIX}',
            created_at           TIMESTAMP NOT NULL DEFAULT NOW(),
            updated_at           TIMESTAMP NOT NULL DEFAULT NOW()
        );
        """
    )


def downgrade() -> None:
    # Drops the DECISION rows only. Objects already written to MinIO are left
    # untouched - reclaiming them is an operator decision, not a migration's.
    op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
