# SPDX-License-Identifier: MPL-2.0
"""Brownfield ADOPTION ledger: what one adopt attempt DID (EVOLUTION-PLAN F6.4).

Revision ID: 035

Revises: 034

WHY THIS REVISION EXISTS
------------------------
F6.1 (032) gave the wizard a SESSION and an INVENTORY; F6.3 (033) gave it
ARTIFACTS. Adoption is the first step of that lane that changes the WORLD: it
pushes the reviewed configuration to the project's Gitea repository on a
dedicated migration branch, then runs ``tofu init`` + ``tofu apply`` in an
adoption workspace wired to the F2.1 remote-state backend, so the declarative
``import`` blocks move live resources into PROJECT state. Every one of those
acts is expensive, partly irreversible and occasionally HALF-DONE, so it needs
a durable receipt -- and a receipt that survives failure is worth more than one
that only exists on success.

ONE ROW PER ATTEMPT, NOT PER SESSION. Retrying an adoption APPENDS a row rather
than mutating the previous one. That is deliberate: the interesting forensic
question after a botched adoption is "what did the THIRD attempt do differently",
and an UPDATE-based ledger erases exactly that. The session's ``status`` column
stays the LIFECYCLE TRUTH (``review_ready`` -> ``adopting`` -> ``adopted``, or
back to ``review_ready`` on failure); this table is the evidence underneath it.
Append-friendly also means a crash mid-apply cannot destroy the record of the
attempt that crashed.

WHY EACH COLUMN IS SHAPED THE WAY IT IS

* ``guards_json`` snapshots the guard policy THAT ADOPTION USED
  (``{"prevent_destroy": true, "ignore_changes": "all"}``) rather than pointing
  at today's policy. Guards are locked ON in v1 with no opt-out, and the plan is
  to relax them progressively once a baseline converges -- so six months from
  now, when someone asks "was this resource protected WHEN we adopted it?", the
  answer must not depend on a config file that has since changed.
* ``guard_report_json`` is the per-resource verdict the lint produced AFTER
  injection (``[{address, prevent_destroy, ignore_changes}]``). Snapshotting the
  verdict, not just the intent, is what makes the response trustworthy: a
  resource that already carried a half-written ``lifecycle`` block is visible
  here as the violation it is.
* ``repo_ref`` + ``branch`` + ``repo_committed`` + ``commits_json`` record WHERE
  the code went. ``repo_committed`` exists specifically because of the
  ``skip_repo_commit`` development escape hatch: an adoption that imported state
  WITHOUT committing code must be visibly different from a complete one, so the
  hatch is AUDITED rather than silent (a NULL ``repo_ref`` plus
  ``repo_committed = FALSE`` is the signature of that path).
* ``state_key`` + ``workspace_id`` + ``state_version_before`` +
  ``state_version_after`` BRACKET the import. The two F2.3 ledger ids say "this
  is the state before and after", which is the only honest way to answer
  "what did adoption change in state?" without diffing two live objects that may
  have moved on since. ``workspace_id`` doubles as the runner's session id, so
  the sandbox directory and the state object are traceable from one column.
* ``stripped_json`` records the F6.7 post-success cleanup (how many import
  blocks were removed, which files were rewritten, which were deleted). Import
  blocks are a one-shot device; knowing whether the cleanup actually ran is the
  difference between "config matches state" and "config still pretends to import
  everything".
* ``drift_baseline_json`` says whether a monitoring schedule now exists for the
  project (and whether it already did). Adoption is the moment infrastructure
  comes under management; without this column nobody can tell a monitored
  adoption from an unmonitored one.
* ``errors`` is the ledger of what went WRONG or only PARTLY worked, shaped like
  the F6.1/F6.3 ledgers (``[{phase, error}]``). Best-effort legs (audit, state
  versions, strip, drift baseline) append here instead of failing the adoption;
  fatal legs land here too, alongside the ``failed`` status.
* ``status`` is CHECK-constrained to ``adopting | succeeded | failed`` -- the
  three states an attempt really occupies. Note the asymmetry with the session:
  a FAILED attempt row is terminal history, while the session goes back to
  ``review_ready`` so a human can retry.

Shape follows 032/033: plain SQL for PostgreSQL 15, ``CREATE TABLE IF NOT
EXISTS`` + ``CREATE INDEX IF NOT EXISTS``, JSON columns typed ``JSON``, VARCHAR
application-generated ids (no sequences), PRIMARY KEY spelled inline, naive UTC
timestamps. No foreign key to ``import_sessions``: this lineage spells
relationships in application code (032 set that precedent), and the cascade
story belongs to the session-deletion path, not the schema.

Downgrade is destructive by nature (it discards every adoption receipt) and,
like 032's and 033's, guarded with ``IF EXISTS`` throughout. Dropping the table
takes both indexes with it, so no separate ``DROP INDEX`` is issued.

Chaining note: 034 (drift events, F2.5) is the COMMITTED head this stacks onto
(the spine is 032 import sessions <- 033 import artifacts <- 034 drift events);
the migration-chain test walks the FILESYSTEM and demands a single head -- 035
keeps that invariant. NUMBER DISCLOSURE: an uncommitted sibling WIP file
(``035_state_addresses.py``, F2.6, task t_8eaecd06) claimed 035 while this
revision was authored; the committed head won the numeral, so the F2.6 worker
must renumber to the next free numeral on resumption -- its own chain test
detects the duplicate instantly, and the board card carries the same notice.
"""

from alembic import op

revision = "035"
down_revision = "034"


def upgrade() -> None:
    # ------------------------------------------------------------------
    # import_adoptions - one row per adoption ATTEMPT (F6.4)
    # --------------------------------------------------------------
    op.execute("""
        CREATE TABLE IF NOT EXISTS import_adoptions (
            id VARCHAR NOT NULL,
            session_id VARCHAR NOT NULL,
            project_id VARCHAR NOT NULL,
            status VARCHAR NOT NULL DEFAULT 'adopting',
            repo_ref VARCHAR,
            branch VARCHAR,
            repo_committed BOOLEAN NOT NULL DEFAULT FALSE,
            commits_json JSON,
            state_key VARCHAR,
            workspace_id VARCHAR,
            state_version_before VARCHAR,
            state_version_after VARCHAR,
            guards_json JSON NOT NULL,
            guard_report_json JSON,
            stripped_json JSON,
            drift_baseline_json JSON,
            errors JSON,
            created_by VARCHAR,
            created_at TIMESTAMP NOT NULL,
            updated_at TIMESTAMP,
            PRIMARY KEY (id),
            CONSTRAINT import_adoptions_statusKnown CHECK (
                status IN ('adopting', 'succeeded', 'failed')
            )
        )
    """)

    # The two reads this table actually serves: "show me one session's attempts"
    # (retry history, oldest first) and "what did this project adopt recently".
    op.execute(
        "CREATE INDEX IF NOT EXISTS import_adoptions_session_idx "
        "ON import_adoptions (session_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS import_adoptions_project_idx "
        "ON import_adoptions (project_id, created_at)"
    )


def downgrade() -> None:
    # Receipts come down as a unit; the indexes ride along with the table, so
    # nothing older (sessions, inventory, artifacts) is touched.
    op.execute("DROP TABLE IF EXISTS import_adoptions")
