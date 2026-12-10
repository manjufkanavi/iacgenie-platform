# SPDX-License-Identifier: MPL-2.0
"""Per-project OpenBao KEKs: ``project_state_encryption`` (EVOLUTION-PLAN F2.2).

Revision ID: 026

Revises: 025

WHAT CHANGED AND WHY
--------------------
F2.1 (migration 025) moved every project's authoritative state into MinIO, but
the objects landed there **in plaintext**: anyone able to read the bucket could
read every IP address, password-bearing output and connection string a stack
ever produced. F2.2 closes that gap with OpenTofu >= 1.7 state+plan encryption
backed by OpenBao's TRANSIT engine.

This table is the CONTROL-PLANE half of that story, exactly as
``project_state_backends`` was for F2.1. The DATA half lives in OpenBao: one
transit key per project (``iacgenie-state-<namespace>``), whose plaintext bytes
never touch this database - transit encrypts and decrypts on demand, so the
platform stores COORDINATES (which key, which mount, which algorithm) and never
material.

SEPARATE TABLE, NOT COLUMNS ON ``project_state_backends``
---------------------------------------------------------
Encryption is ORTHOGONAL to where the state lives: a project may have remote
state and no KEK (plaintext bucket), or - after an operator flips the toggle off
again - keep a KEK row that simply stopped being rendered. It also has its own
lifecycle (provision / rotate / disable) and its own timestamps, notably
``rotated_at``, which is meaningless for a backend row. Folding both stories
into one table would couple two features that must keep evolving apart.

ONE ROW PER PROJECT, SELF-DESCRIBING COORDINATES
------------------------------------------------
``project_id`` is again simultaneously the primary key and the foreign key: a
project has exactly one encryption configuration, and deleting the project
deletes its KEK bookkeeping (``ON DELETE CASCADE``) - an orphaned row would
resurrect a key name for a project that no longer exists.

``encryption_enabled`` defaults TRUE because a row is only ever written by the
provisioning endpoint, i.e. by somebody who JUST asked for encryption. As in
F2.1 this is control-plane bookkeeping: the runner hook sees only the
environment and the sandbox filesystem, never this table (hook purity across
the inline, Celery and sidecar transports).

``transit_mount`` / ``key_name`` / ``key_length`` / ``algorithm`` / ``enforced``
repeat the service defaults ('transit', ``iacgenie-state-<ns>``, 32, 'aes_gcm',
true) on purpose: a row must explain itself without joining against environment
variables that differ per container, and freezing them keeps the historical
coordinate truthful when an operator later retargets the mount.

``latest_key_version`` is a CACHE of OpenBao's counter, refreshed by
provision/describe/rotate. OpenBao remains AUTHORITATIVE - transit keeps every
previous version decryptable forever, so a stale cache number degrades a
display, never correctness.

SHAPE FOLLOWS MIGRATIONS 019/024/025 EXACTLY: plain idempotent SQL for
PostgreSQL 15 (``CREATE TABLE IF NOT EXISTS``, replay-safe on its own), no CHECK
probes because the columns admit no vocabulary worth pinning.

CHAIN NOTE: 018 stays RESERVED for the deferred F2.4 drift work. The NUMBER
(026) is the next free integer above the highest COMMITTED revision (025) -
read off the tree, never assumed. The LINK points at the CURRENT head, 025
(``project_state_backends``): alembic resolves IDs, not filename order, and
attaching here keeps exactly ONE head. Verify with ``alembic heads`` (expect
``026`` alone).

THIS DOWNGRADE LOSES CONTROL DATA: reverting drops the table, so every
project's key coordinates and rotation history are gone. The OpenBao KEYS and
the encrypted OBJECTS in MinIO survive untouched (this migration never talks to
either) - they simply stop being discoverable through the API until somebody
provisions again. Losing the keys themselves is a DIFFERENT disaster: see
``docs/RUNBOOK-state-encryption.md`` §5.
"""

from alembic import op

# revision identifiers
revision = "026"
# NUMBERING: 026 is the next FREE integer above the highest COMMITTED revision
# (025) - never guessed, read off the tree. LINKAGE: alembic resolves IDS, not
# numerals, and 025 (F2.1 ``project_state_backends``) is the CURRENT head, so
# chaining here keeps exactly ONE head; any sibling landing after this revision
# chains onto IT instead (…<- 023 <- 025 <- 026).
down_revision = "025"
branch_labels = None
depends_on = None

#: Table this revision introduces. Mirrored as a Core ``Table`` in
#: ``db.adapters.postgres_adapter.PostgreSQLAdapter._define_tables``.
_TABLE = "project_state_encryption"

#: Defaults repeated from services/state_encryption.py so a row explains itself
#: without consulting the environment it was written from.
_DEFAULT_TRANSIT_MOUNT = "transit"
_DEFAULT_KEY_LENGTH = 32
_DEFAULT_ALGORITHM = "aes_gcm"


def upgrade() -> None:
    # ------------------------------------------------------------------
    # project_state_encryption - the per-project OpenBao KEK bookkeeping
    # ------------------------------------------------------------------
    # PRIMARY KEY + FOREIGN KEY on the same column: one row per project, and
    # cascade-away when the project disappears.
    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_TABLE} (
            project_id          VARCHAR PRIMARY KEY
                REFERENCES projects(id) ON DELETE CASCADE,
            encryption_enabled  BOOLEAN NOT NULL DEFAULT TRUE,
            transit_mount       VARCHAR NOT NULL DEFAULT '{_DEFAULT_TRANSIT_MOUNT}',
            key_name            VARCHAR NOT NULL,
            key_length          INTEGER NOT NULL DEFAULT {_DEFAULT_KEY_LENGTH},
            algorithm           VARCHAR NOT NULL DEFAULT '{_DEFAULT_ALGORITHM}',
            enforced            BOOLEAN NOT NULL DEFAULT TRUE,
            latest_key_version  INTEGER NOT NULL DEFAULT 1,
            rotated_at          TIMESTAMP,
            created_at          TIMESTAMP NOT NULL DEFAULT NOW(),
            updated_at          TIMESTAMP NOT NULL DEFAULT NOW()
        );
        """
    )


def downgrade() -> None:
    # Drops the BOOKKEEPING rows only. The transit keys in OpenBao and the
    # ciphertext already sitting in MinIO are left untouched - destroying
    # cryptography is an operator decision with a runbook attached (§5/§6), not
    # something a reversible migration may do casually.
    op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
