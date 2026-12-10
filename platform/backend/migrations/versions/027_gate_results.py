# SPDX-License-Identifier: MPL-2.0
"""Gate results: the verdict ledger the Guarded Remediation Loop argues over
(EVOLUTION-PLAN F7.6, design §DB: ``gate_results(proposal_id, gate, verdict, reasons_json, ran_at)``).

Revision ID: 027

Revises: 026

WHY THIS TABLE EXISTS
---------------------
G1-G4 (and the coming dual-model critique) each emit an explained verdict per
judgement. ``remediation_proposals`` (migration 023) is ONE row per proposal —
storing five gate verdicts as columns there would fuse the proposal lifecycle
to the gate roster and force a migration every time a gate is added. Here each
gate run APPENDS a row, so the F7.8 approval flow can show the full judgement
history of a proposal and F7.13's explainable-denial UX can cite the exact run
that denied it.

WHAT MAKES THE LEDGER TRUSTWORTHY
---------------------------------
* ``gate`` and ``verdict`` are PINDED VOCABULARIES via inline CHECKs (replay
  safety, same trick as migration 023's status constraint): a typo'd gate name
  or verdict is rejected at the door instead of rotting the aggregation queries.
  The literals mirror ``services.gates.models.Verdict`` and the gate roster in
  the F7 design — widening either side is a coordinated change.
* ``report_json`` carries the COMPLETE serialised GateReport (checks, reasons,
  metas, timings). ``reasons_json`` duplicates just the explainable lines for
  cheap querying; the report stays the authoritative payload.
* ``proposal_id`` carries NO FOREIGN KEY (deliberate): proposals and gate runs
  are written by different components (API router vs Celery worker), and a
  constraint would couple their lifetimes and complicate ad-hoc gate runs that
  judge a workspace without a proposal. The index keeps the per-proposal read
  cheap; tightening the link later is possible without disturbing rows.
* Append-only: a gate rerun INSERTS, never updates — history IS the feature.

Shape follows migrations 013/016/017/019/022/023: plain SQL for PostgreSQL 15,
``CREATE TABLE IF NOT EXISTS`` so the revision replays harmlessly. VARCHAR ids
are application-generated UUID strings, matching house practice.
"""

from alembic import op

# revision identifiers
revision = "027"
# Chains onto 026 (project_state_encryption): alembic links by ID, not numeral
# order — any sibling landing after this revision chains onto IT instead.
down_revision = "026"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ------------------------------------------------------------------
    # gate_results - one appended row per gate judgement (F7.6)
    # --------------------------------------------------------------
    op.execute("""
        CREATE TABLE IF NOT EXISTS gate_results (
            id VARCHAR NOT NULL,
            proposal_id VARCHAR,
            gate VARCHAR NOT NULL,
            verdict VARCHAR NOT NULL,
            reasons_json TEXT,
            report_json TEXT,
            ran_at TIMESTAMP NOT NULL,
            PRIMARY KEY (id),
            CONSTRAINT gate_results_gateKnown CHECK (
                gate IN ('g1', 'g2', 'g3', 'g4', 'critique')
            ),
            CONSTRAINT gate_results_verdictKnown CHECK (
                verdict IN ('pass', 'warn', 'fail', 'skip', 'error')
            )
        )
    """)

    # The approval-flow read: "every judgement this proposal accumulated".
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_gate_results_proposal "
        "ON gate_results (proposal_id)"
    )

    # The timeline read: "what did the gates say, in order?" (also serves
    # retention queries pruning verdicts older than X).
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_gate_results_ran_at "
        "ON gate_results (ran_at)"
    )


def downgrade() -> None:
    # Reverting discards the verdict ledger — proposals themselves (023) are
    # untouched; they simply lose their attached judgements.
    op.execute("DROP INDEX IF EXISTS idx_gate_results_proposal")
    op.execute("DROP INDEX IF EXISTS idx_gate_results_ran_at")
    op.execute("DROP TABLE IF EXISTS gate_results")