# SPDX-License-Identifier: MPL-2.0
"""Remediation proposals: the artefact the Guarded Remediation Loop argues over
(EVOLUTION-PLAN F7.3, design steps 2-3).

Revision ID: 023

Revises: 024

WHY THIS TABLE IS THE CENTRE OF GRAVITY
---------------------------------------
Every wave of F7 pivots on one row per proposal. The drift sweeper notices
something moved (:mod:`services.drift.scheduler`), a drafter turns the RAG
context assembled by :mod:`services.remediation.context_assembler` into a diff,
four deterministic gates judge it (F7.4-F7.7), a human approves or rejects it
(F7.8), and execution plus rollback hang off whichever verdict survived
(F7.9). Storing that conversation somewhere else - a blob store keyed by an
opaque id, a Celery result backend, the UI's own state - would leave the audit
trail owned by whoever happened to ask the question last. Here it is one
append-mostly relation the API, the worker and the auditor all read.

WHAT MAKES A PROPOSED FIX HONEST (rather than merely proposed)
--------------------------------------------------------------
* ``status`` opens at ``'drafted'`` and travels a CLOSED vocabulary
  (``drafted|gated|rejected|approved|applied|rolled_back|expired``) pinned by a
  CHECK. The same seven literals are the union in
  ``platform/frontend/services/remediationService.ts``; widening either side is
  a coordinated change, because a status the Proposal Card cannot draw is a
  proposal stuck in limbo.
* ``title``/``summary``/``reasoning``/``diff_unified``/``diff_files_json`` all
  START NULL. A drafted row is knowingly incomplete until the agent answers, and
  an empty-string placeholder would render as "the agent proposed nothing
  interesting" rather than "the agent has not spoken yet".
* ``draft_error`` is populated ONLY when drafting failed. Status STAYS
  ``'drafted'`` in that case: the proposal still exists and can be retried, and
  folding transport trouble into the lifecycle would invent a terminal state the
  loop does not have.
* ``context_manifest_json`` records WHAT THE ASSEMBLER ACTUALLY SOURCED,
  including the sections that were unavailable and why. Without it, "the agent
  had no change history" and "the agent ignored the change history" are
  indistinguishable months later - the exact ambiguity that makes an AI-authored
  change impossible to defend in a review.

DELIBERATE ABSENCES
-------------------
``drift_event_id`` carries NO FOREIGN KEY. F2.5's normalized ``drift_events``
table does not exist yet (today's drift facts live in the flat ``drift_scans``
ledger from migration 021), so a constraint would either fail to be created or
force a premature shape on F2.5. The column is a soft reference by intent, and
when F2.5 lands the link can be tightened without disturbing a single row.

Approval fields (``approved_by``, ``approved_at``, ``window_ok``) are shaped
HERE but ENFORCED NOWHERE: F7.8 owns who may approve and whether the moment was
inside a change window. Pre-shaping them costs nothing, saves a migration later,
and keeps the frontend contract stable - while the NULLs remain truthful
("nobody has decided") rather than defaulted to something implying consent.

Shape follows migrations 013/016/017/019/022: plain SQL for PostgreSQL 15,
``CREATE TABLE IF NOT EXISTS`` so the revision replays harmlessly. The status
CHECK is written INLINE in the CREATE for that same replay safety (standalone
CHECKs have no ``IF NOT EXISTS`` form, which is why neighbours reach for the
``pg_constraint`` probe). VARCHAR ids are application-generated UUID strings,
matching house practice - no sequences, no extension-loaded generators.
"""

from alembic import op

# revision identifiers
revision = "023"
# Chains onto 024, NOT 022: F1.5's 024_cm_repo_binding landed mid-authoring of
# this revision and declared "any sibling landing after 024 chains onto it -
# alembic links by ID, not numeral order". Chaining 023 onto 022 as well would
# fork the graph into TWO heads and break `alembic upgrade head` for everyone.
down_revision = "024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ------------------------------------------------------------------
    # remediation_proposals - one row per proposed fix (F7.3)
    # --------------------------------------------------------------
    # Column order mirrors the INSERT in routers/remediation.create_proposal
    # followed by the UPDATE performed by celery_worker.remediation_draft, so a
    # reader can follow the row's life without hopping between files.
    op.execute("""
        CREATE TABLE IF NOT EXISTS remediation_proposals (
            id VARCHAR NOT NULL,
            project_id VARCHAR NOT NULL,
            drift_event_id VARCHAR,
            status VARCHAR NOT NULL DEFAULT 'drafted',
            title VARCHAR,
            summary TEXT,
            reasoning TEXT,
            expected_outcome TEXT,
            diff_unified TEXT,
            diff_files_json TEXT,
            blast_radius_json TEXT,
            context_manifest_json TEXT,
            draft_error TEXT,
            created_by_agent VARCHAR NOT NULL DEFAULT 'remediation-agent',
            created_at TIMESTAMP NOT NULL,
            updated_at TIMESTAMP,
            approved_by VARCHAR,
            approved_at TIMESTAMP,
            window_ok BOOLEAN,
            PRIMARY KEY (id),
            CONSTRAINT remediation_proposals_statusAllowed CHECK (
                status IN (
                    'drafted', 'gated', 'rejected', 'approved',
                    'applied', 'rolled_back', 'expired'
                )
            )
        )
    """)

    # The inbox read: "every proposal for this project", newest first. Indexed
    # separately from status because the two filters arrive independently - the
    # dashboard narrows by project OR by lifecycle state, rarely by both.
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_remediation_proposals_project "
        "ON remediation_proposals (project_id)"
    )

    # The triage read: "everything awaiting a gate or a decision". Hot in a busy
    # estate and cold in a quiet one, which is exactly when an index pays off.
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_remediation_proposals_status "
        "ON remediation_proposals (status)"
    )


def downgrade() -> None:
    # Irreversible by nature: reverting discards every drafted proposal, its
    # diff, its manifest and - if F7.8 has run - the record of who approved it.
    # Indexes are dropped explicitly for readability even though the table drop
    # would take them along (ordering mirrors migration 016).
    op.execute("DROP INDEX IF EXISTS idx_remediation_proposals_project")
    op.execute("DROP INDEX IF EXISTS idx_remediation_proposals_status")
    op.execute("DROP TABLE IF EXISTS remediation_proposals")
