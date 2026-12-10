# SPDX-License-Identifier: MPL-2.0
"""Import-generation artifacts + widened session-status vocabulary (EVOLUTION-PLAN F6.3).

Revision ID: 033

Revises: 032

WHY THIS REVISION EXISTS
------------------------
F6.1 (032) gave the brownfield wizard its two durable nouns: a SESSION and an
INVENTORY. F6.3 adds the third: the ARTIFACT. When the generate step drives the
``iacgenie-scan-converge`` loop in an ephemeral workspace, everything the loop
produces that a human must later review — the skeleton provider block, the
import blocks, the residual-diff ledger, the machine-readable report — is a
ROW HERE plus a file on the artifact filesystem (or, once the MinIO mirror
lands, an object under a prefix). The EVOLUTION-PLAN DB sketch names exactly
these four kinds (``skeleton | import_blocks | residual_diff | report``); the
``import_adoptions`` table from the same sketch is DELIBERATELY ABSENT because
it belongs to F6.4 — a table nobody writes yet is a lie about shipped scope.

Two shapes deserve a paragraph each.

1. ``import_artifacts`` — one row per produced file, addressed by
   ``(storage, locator)`` exactly like the F7.9 rollback triads (migration
   031): ``storage='fs'`` means the locator is a path RELATIVE to the artifact
   root (server topology never reaches the database), ``storage='minio'`` is
   reserved for the remote-object mirror so the column set never has to grow
   again when that mirror switches on. ``size_bytes`` + ``sha256`` travel with
   the row so the review UI can prove it rendered WHAT was produced (and the
   API can serve inline content only under a byte cap) without re-stat-ing
   every file on every page load. ``meta_json`` carries the per-kind extras —
   for ``report`` rows it holds the classified residual summary
   (``{convergence, iterations_used, residual_count, residual_summary,
   categories}``) the review UI consumes; keeping that JSON beside the row
   instead of in a fifth table means one query serves the whole review screen.
   No foreign key to ``import_sessions``: this lineage spells relationships in
   application code (032 set the precedent with ``import_inventory``), and the
   cascade story lives with the session-deletion path, not the schema.

2. The widened ``import_sessions.status`` CHECK. F6.1 constrained status to
   ``pending | scanning | scanned | failed`` — the DISCOVERY lifecycle. The
   generate step needs ``generating`` (loop underway) and ``review_ready``
   (loop finished, artifacts awaiting human review); the FE wizard (F6.6)
   ALREADY polls for ``review_ready``, and F6.4 will need ``adopting`` /
   ``adopted``. Rather than fight the constraint twice, this revision widens
   it ONCE to the union of the backend's and the frontend's vocabularies
   (``discovering``/``discovered`` are the FE's synonyms for the backend's
   ``scanning``/``scanned``; both are legal now so neither side ever writes a
   status its own database rejects). Failure keeps sharing ``failed`` — one
   terminal error state, explained by the ``errors`` ledger, not multiplied
   into per-phase variants.

Downgrade is destructive by nature (it discards every artifact row) and, like
032's, guarded with ``IF EXISTS`` throughout. Restoring the NARROW status
constraint can fail while rows in the wider states exist — that is the
constraint doing its job, and the operator's cue that sessions are still mid-
lifecycle; the migration does not sneakily coerce their statuses.

Chaining note: 032 (import sessions, F6.1) is the head this stacks onto; the
migration-chain test walks the FILESYSTEM and demands a single head — 033
keeps that invariant.
"""

from alembic import op

revision = "033"
down_revision = "032"

#: The widened status vocabulary: F6.1's discovery states PLUS the FE wizard's
#: synonyms PLUS the generate/adopt lifecycles (F6.3 / F6.4). Single source of
#: truth shared by upgrade and the docstring above.
_WIDE_STATUS_LIST = (
    "'pending'",
    "'scanning'",
    "'scanned'",
    "'discovering'",
    "'discovered'",
    "'generating'",
    "'review_ready'",
    "'adopting'",
    "'adopted'",
    "'failed'",
)


def upgrade() -> None:
    # ------------------------------------------------------------------
    # import_artifacts - what the generate loop produced (F6.3)
    # --------------------------------------------------------------
    op.execute("""
        CREATE TABLE IF NOT EXISTS import_artifacts (
            id VARCHAR NOT NULL,
            session_id VARCHAR NOT NULL,
            kind VARCHAR NOT NULL,
            name VARCHAR NOT NULL,
            storage VARCHAR NOT NULL DEFAULT 'fs',
            locator VARCHAR NOT NULL,
            size_bytes INTEGER NOT NULL DEFAULT 0,
            sha256 VARCHAR NOT NULL DEFAULT '',
            meta_json JSON,
            created_at TIMESTAMP NOT NULL,
            PRIMARY KEY (id),
            CONSTRAINT import_artifacts_kindKnown CHECK (
                kind IN ('skeleton', 'import_blocks', 'residual_diff', 'report')
            ),
            CONSTRAINT import_artifacts_storageKnown CHECK (
                storage IN ('fs', 'minio')
            )
        )
    """)

    # The review screen always asks "give me ONE session's artifacts, oldest
    # first so regeneration order is stable" — the index mirrors that read.
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_import_artifacts_session "
        "ON import_artifacts (session_id, created_at)"
    )

    # ------------------------------------------------------------------
    # import_sessions.status - widen the CHECK to the generate lifecycle
    # --------------------------------------------------------------
    # DROP ... IF EXISTS keeps the revision replay-harmless; the constraint
    # NAME is unchanged so any operator muscle memory ("the status check")
    # still finds it under the same handle.
    op.execute("ALTER TABLE import_sessions DROP CONSTRAINT IF EXISTS import_sessions_statusKnown")
    op.execute(
        "ALTER TABLE import_sessions ADD CONSTRAINT import_sessions_statusKnown CHECK ("
        "status IN (" + ", ".join(_WIDE_STATUS_LIST) + ")"
        ")"
    )


def downgrade() -> None:
    # Artifacts come down first (reverse creation order, guarded everywhere).
    op.execute("DROP INDEX IF EXISTS idx_import_artifacts_session")
    op.execute("DROP TABLE IF EXISTS import_artifacts")

    # Back to F6.1's narrow discovery vocabulary. Rows sitting in the wider
    # states make this ALTER fail LOUDLY on purpose (see module docstring).
    op.execute("ALTER TABLE import_sessions DROP CONSTRAINT IF EXISTS import_sessions_statusKnown")
    op.execute(
        "ALTER TABLE import_sessions ADD CONSTRAINT import_sessions_statusKnown CHECK ("
        "status IN ('pending', 'scanning', 'scanned', 'failed')"
        ")"
    )