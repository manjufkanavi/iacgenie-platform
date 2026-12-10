# SPDX-License-Identifier: MPL-2.0
"""Approval flow: change windows, escalation ledger, requester lineage (F7.8).

Revision ID: 029

Revises: 028

WHY THESE THREE SHAPES
----------------------
EVOLUTION-PLAN F7 design step 5 pins the approval rules ("approver !=
detector/author; time-boxed change windows configurable per project; audit_logs
records every decision") and the DB sketch pins ``change_windows(project_id,
cron_expr, timezone, emergency_roles[])``. This revision adds exactly what is
missing to ENFORCE those rules:

1. ``change_windows`` — the per-project allow-list of moments in which a
   proposal may be approved. Two schedule flavours, discriminated by
   ``schedule_type``:

   * ``interval`` — ``days_json`` (JS day numbers, 0=Sunday..6=Saturday, the
     frontend's convention in ``pipeline/changeWindow.ts``) plus ``start_time``
     / ``end_time`` ``'HH:MM'`` clocks; ``end <= start`` crosses midnight.
     Translates EXACTLY to the frontend's ``ChangeWindowRule``.
   * ``cron`` — ``cron_expr`` (five-field Vixie cron) evaluated in ``timezone``;
     each fire OPENS a window lasting ``duration_minutes`` (half-open
     ``[fire, fire + duration)``). This honours the plan's ``cron_expr`` column
     while staying evaluable without a scheduler library.

   ``emergency_roles_json`` names the roles allowed to approve OUTSIDE the
   window (the plan's "no prod applies Fri 18:00-Mon 09:00 unless emergency
   role"); an empty list means nobody may override — the conservative reading.
   ``enabled`` lets an administrator park a rule without losing its history.

2. ``proposal_escalations`` — the contested-case ledger. The pipeline's
   escalation STAGE (``pipeline/pipeline_engine._handle_escalation``) serves
   in-flight sessions; a proposal dispute (author contests a rejection, or an
   approval was denied purely by the change window) has no session to escalate,
   so it gets durable rows here: who raised it, against which decision, and
   whether/how a human resolved it. Append-oriented, tiny, indexed for the
   "open escalations for this proposal" dedupe read.

3. ``remediation_proposals.requested_by`` — WHO COMMISSIONED THE DRAFT.
   Migration 023 deliberately shaped ``approved_by``/``approved_at``/
   ``window_ok`` but left independence unenforceable: without a recorded
   requester, "approver != detector/author" can only ever be checked against
   ``created_by_agent`` (always the bot), making the rule vacuous. The column
   is nullable and ADD-only: rows drafted before this revision keep ``NULL``
   (= independence unverifiable, disclosed in the audit trail) rather than
   being backfilled with a guessed identity.

Shape follows migrations 023/027: plain SQL for PostgreSQL 15,
``CREATE TABLE IF NOT EXISTS`` and inline CHECKs so the revision replays
harmlessly (standalone CHECKs have no IF-NOT-EXISTS form), VARCHAR
application-generated UUID ids, no sequences. ``ADD COLUMN IF NOT EXISTS``
(PostgreSQL 9.6+) keeps the ALTER replay-safe.

Chaining note: 028 (state_versions, F2.3) was an untracked draft in the shared
tree when this revision was authored; the migration-chain test walks the
FILESYSTEM, so the tree head is 028 and this revision stacks onto it. If F2.3
is abandoned, re-chain 029 onto 027 (alembic links by ID, not numeral order).
"""

from alembic import op

# revision identifiers
revision = "029"
down_revision = "028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ------------------------------------------------------------------
    # change_windows - per-project approval allow-list (F7.8)
    # --------------------------------------------------------------
    op.execute("""
        CREATE TABLE IF NOT EXISTS change_windows (
            id VARCHAR NOT NULL,
            project_id VARCHAR NOT NULL,
            label VARCHAR,
            schedule_type VARCHAR NOT NULL DEFAULT 'interval',
            days_json TEXT,
            start_time VARCHAR,
            end_time VARCHAR,
            cron_expr VARCHAR,
            duration_minutes INTEGER NOT NULL DEFAULT 120,
            timezone VARCHAR NOT NULL DEFAULT 'UTC',
            emergency_roles_json TEXT NOT NULL DEFAULT '[]',
            enabled BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMP NOT NULL,
            created_by VARCHAR,
            PRIMARY KEY (id),
            CONSTRAINT change_windows_scheduleTypeKnown CHECK (
                schedule_type IN ('interval', 'cron')
            ),
            CONSTRAINT change_windows_intervalShape CHECK (
                schedule_type <> 'interval'
                OR (days_json IS NOT NULL AND start_time IS NOT NULL AND end_time IS NOT NULL)
            ),
            CONSTRAINT change_windows_cronShape CHECK (
                schedule_type <> 'cron'
                OR (cron_expr IS NOT NULL AND duration_minutes > 0)
            )
        )
    """)

    # The decision-time read: "every ENABLED window for this project". Also
    # serves the administration list (filtered by project, any enabled state).
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_change_windows_project "
        "ON change_windows (project_id)"
    )

    # ------------------------------------------------------------------
    # proposal_escalations - contested-case ledger (F7.8)
    # --------------------------------------------------------------
    op.execute("""
        CREATE TABLE IF NOT EXISTS proposal_escalations (
            id VARCHAR NOT NULL,
            proposal_id VARCHAR NOT NULL,
            project_id VARCHAR NOT NULL,
            raised_by VARCHAR NOT NULL,
            reason TEXT,
            contested_action VARCHAR,
            status VARCHAR NOT NULL DEFAULT 'open',
            created_at TIMESTAMP NOT NULL,
            resolved_at TIMESTAMP,
            resolved_by VARCHAR,
            resolution_note TEXT,
            PRIMARY KEY (id),
            CONSTRAINT proposal_escalations_statusKnown CHECK (
                status IN ('open', 'resolved')
            )
        )
    """)

    # The dedupe/triage read: "open escalations for this proposal".
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_proposal_escalations_proposal "
        "ON proposal_escalations (proposal_id)"
    )
    # The operator read: "everything still awaiting a human".
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_proposal_escalations_status "
        "ON proposal_escalations (status)"
    )

    # ------------------------------------------------------------------
    # remediation_proposals.requested_by - requester lineage (F7.8)
    # --------------------------------------------------------------
    # Nullable and ADD-only on purpose: pre-existing rows keep NULL
    # ("independence unverifiable") instead of a fabricated identity.
    op.execute(
        "ALTER TABLE remediation_proposals "
        "ADD COLUMN IF NOT EXISTS requested_by VARCHAR"
    )


def downgrade() -> None:
    # Irreversible by nature: reverting discards every configured window and
    # every escalation record, and blanks the requester lineage column (the
    # proposals themselves, migration 023, are untouched).
    op.execute("DROP INDEX IF EXISTS idx_proposal_escalations_proposal")
    op.execute("DROP INDEX IF EXISTS idx_proposal_escalations_status")
    op.execute("DROP TABLE IF EXISTS proposal_escalations")
    op.execute("DROP INDEX IF EXISTS idx_change_windows_project")
    op.execute("DROP TABLE IF EXISTS change_windows")
    op.execute("ALTER TABLE remediation_proposals DROP COLUMN IF EXISTS requested_by")