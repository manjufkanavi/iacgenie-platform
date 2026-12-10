# SPDX-License-Identifier: MPL-2.0
"""Per-project OpenTofu state version ledger: ``state_versions`` (EVOLUTION-PLAN F2.3).

Revision ID: 028

Revises: 027

WHAT CHANGED AND WHY
--------------------
F2.1 (migration 025) pushed every project's authoritative state into MinIO with
BUCKET VERSIONING switched on, so S3 has been quietly accumulating a new object
version after every apply. Versioning alone is a terrible archive: the version
ids are opaque, there is no per-version metadata anybody can query, nothing
says WHICH apply produced which blob, and - decisively - nothing ever deletes
them, so the bucket grows forever while offering no way to ask "what did the
state look like on the 3rd of March?".

``state_versions`` is the QUERYABLE INDEX over that storage. Each apply (and
each manual snapshot, and each safety-net backup taken before a restore)
APPENDS one row binding a durable COPY of the state bytes to a per-project
sequence number, its SHA-256, its size and the trigger/actor that caused it.
:meth:`services.state_versions.StateVersionsService.capture_snapshot` writes
these rows; ``run_retention_cleanup`` (the daily beat task) prunes them.

WHY A COPY RATHER THAN A POINTER AT THE S3 VERSION ID
-----------------------------------------------------
The MinIO version id is meaningless outside the bucket that minted it and
disappears the moment the lifecycle rules change; a flat, dated object key
under ``<prefix>/_versions/<project>/<stamp>-<sid>.tfstate`` survives bucket
policy churn, is trivially downloadable by an operator with ``mc``/``aws``, and
lets retention prune INDIVIDUAL snapshots (delete the object + the row) instead
of gambling on non-current-version expiry rules. Storage duplication is bounded
by the retention policy (30 days daily + twelve monthly anchors) and by the
fact that a state file is kilobytes, not gigabytes.

WHAT MAKES THE LEDGER TRUSTWORTHY
---------------------------------
* ``(project_id, version_seq)`` is UNIQUE: sequences are dense and monotonic
  per project, so "version 7 of proj-42" is a sentence that means one thing.
  Concurrent writers race on ``MAX(version_seq) + 1`` and lose on this
  constraint; the service retries once rather than silently dropping a
  snapshot.
* ``sha256`` is stored for every row. It is the ONLY proof that a restore put
  the intended bytes back: the service hashes the live object after copying and
  compares, and refuses to claim success on a mismatch.
* ``triggered_by`` is a PINDED VOCABULARY via inline CHECK (replay safety, same
  trick as migrations 023/027): ``apply`` (automated), ``manual`` (operator
  button) and ``pre_restore`` (the automatic backup a rollback takes first, so
  a rollback is itself reversible). Widening it is a coordinated change.
* ``retained_until`` doubles as the pruning horizon AND the archive marker:
  ``NULL`` means "keep indefinitely" (a promoted monthly anchor), a timestamp
  means "gone after this instant". The PARTIAL index below exists purely so the
  nightly cleanup scans expirable rows only - an ordinary b-tree over mostly
  NULLs would be wasted weight.
* ``is_archive`` separates the two populations the retention policy cares about
  (daily window vs monthly anchor) without needing a policy table.
* ``project_id`` cascades: a deleted project must not strand rows describing
  state that can never be inspected again.

Shape follows migrations 013/016/017/019/022/023/025/027: plain idempotent SQL
for PostgreSQL 15 (``CREATE TABLE IF NOT EXISTS``), VARCHAR ids that are
application-generated UUID strings, no ORM involvement beyond the mirrored Core
``Table`` in ``db.adapters.postgres_adapter.PostgreSQLAdapter._define_tables``.

CHAIN NOTE: 018 stays RESERVED for the deferred F2.4 drift work. The NUMBER
(028) is the next free integer above the highest COMMITTED revision (027,
F7.6 ``gate_results``) - read off the tree, never assumed. The LINK points at
the CURRENT head, 027: alembic resolves IDs, not filename order, and a sibling
workstream landing after this revision chains onto IT instead. Verify with
``alembic heads`` (expect ``028`` alone).

THIS DOWNGRADE LOSES THE INDEX, NOT THE ARCHIVE: reverting drops the ledger, so
the version copies already sitting in MinIO become undiscoverable through the
API. Deleting them would be an operator decision - this migration never touches
storage, exactly like 025.
"""

from alembic import op

# revision identifiers
revision = "028"
# NUMBERING: 028 is the next FREE integer above the highest COMMITTED revision
# (027) - never guessed, read off the tree. LINKAGE: alembic resolves IDS, not
# numerals, so this hangs off the current head; any sibling landing later
# chains onto THIS revision instead of assuming 029.
down_revision = "027"
branch_labels = None
depends_on = None

#: Table this revision introduces. Mirrored as a Core ``Table`` in
#: ``db.adapters.postgres_adapter.PostgreSQLAdapter._define_tables``.
_TABLE = "state_versions"

#: Default bucket repeated from ``services.state_backend.state_bucket`` so a row
#: explains itself without joining against per-container environment (same
#: reasoning migration 025 documented for its own frozen coordinates).
_DEFAULT_BUCKET = "state"

#: Closed vocabulary of snapshot triggers, mirrored by the CHECK below and by
#: ``services.state_versions.TRIGGER_APPLY`` / ``TRIGGER_MANUAL`` /
#: ``TRIGGER_PRE_RESTORE``.
_TRIGGER_VOCABULARY = ("apply", "manual", "pre_restore")


def upgrade() -> None:
    # ------------------------------------------------------------------
    # state_versions - one appended row per captured state snapshot
    # ------------------------------------------------------------------
    # ``id`` is an application-generated UUID string (house practice), NOT a
    # SERIAL: rows are inserted from several processes (API, Celery beat) and
    # a client-visible identifier must not depend on a sequence grant.
    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_TABLE} (
            id            VARCHAR PRIMARY KEY,
            project_id    VARCHAR NOT NULL
                          REFERENCES projects(id) ON DELETE CASCADE,
            session_id    VARCHAR,
            version_seq   INTEGER NOT NULL,
            bucket        VARCHAR NOT NULL DEFAULT '{_DEFAULT_BUCKET}',
            object_key    VARCHAR NOT NULL,
            sha256        CHAR(64) NOT NULL,
            size_bytes    BIGINT NOT NULL,
            triggered_by  VARCHAR NOT NULL,
            actor_uid     VARCHAR,
            is_archive    BOOLEAN NOT NULL DEFAULT FALSE,
            retained_until TIMESTAMP,
            created_at    TIMESTAMP NOT NULL DEFAULT NOW(),
            CONSTRAINT uq_state_versions_seq UNIQUE (project_id, version_seq),
            CONSTRAINT ck_state_versions_trigger CHECK (
                triggered_by IN ('apply', 'manual', 'pre_restore')
            )
        );
        """
    )

    # The dashboard read: "every snapshot of this project, newest first".
    op.execute(
        f"CREATE INDEX IF NOT EXISTS idx_state_versions_project_created "
        f"ON {_TABLE} (project_id, created_at DESC)"
    )

    # The cleanup read: "everything whose retention horizon has passed".
    # PARTIAL on purpose - archives carry ``retained_until IS NULL`` forever,
    # so indexing them would grow an index that is never scanned.
    op.execute(
        f"CREATE INDEX IF NOT EXISTS idx_state_versions_pruned "
        f"ON {_TABLE} (retained_until) WHERE retained_until IS NOT NULL"
    )


def downgrade() -> None:
    # Indexes first (dropping the table would drop them implicitly, but naming
    # them keeps the reversal legible and idempotent under a partial replay).
    op.execute("DROP INDEX IF EXISTS idx_state_versions_pruned")
    op.execute("DROP INDEX IF EXISTS idx_state_versions_project_created")
    # Ledger rows only. The versioned objects already in MinIO SURVIVE - this
    # migration never touches storage, the same stance 025 took.
    op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
