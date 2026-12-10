# SPDX-License-Identifier: MPL-2.0
"""Plan approval gate (VFY-2.2): one approved-plan record per tofu session,
binding the approval to the semantic sha256 of the reviewed `tofu show -json` plan.

Revision ID: 012

Revises: 011

Why a table: the verify loop must never apply infrastructure nobody looked at. A row in
``plan_approvals`` pins a session to the digest of the exact plan document that was
reviewed; the apply path (REST ``POST /api/tofu/{session_id}/apply`` and the orchestrator
``applying`` node) refuses to proceed unless the CURRENT plan digest matches the recorded
one. Digests exclude the volatile ``timestamp`` key, so no-op re-plans keep the approval
valid while any resource change forces a fresh review.

Plain, idempotent SQL (``IF NOT EXISTS`` / ``IF EXISTS``) targeting PostgreSQL 15, in the
style of migration 009, so the revision stays safe to replay.
"""

from alembic import op


# revision identifiers
revision = "012"
down_revision = "011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # One approval per session (UNIQUE on session_id drives the repository UPSERT).
    op.execute("""
        CREATE TABLE IF NOT EXISTS plan_approvals (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            session_id VARCHAR(255) NOT NULL UNIQUE,
            plan_sha256 VARCHAR(64) NOT NULL,
            plan_run_id UUID REFERENCES tofu_runs (id) ON DELETE SET NULL,
            approved_by VARCHAR(255),
            comment TEXT,
            approved_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        )
    """)

    # Session-scoped lookups dominate (gate check + dashboard badge).
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_plan_approvals_session_id "
        "ON plan_approvals (session_id)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS plan_approvals")
