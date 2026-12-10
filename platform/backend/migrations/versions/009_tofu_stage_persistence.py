# SPDX-License-Identifier: MPL-2.0
"""Persist OpenTofu stage runs and artifacts

Revision ID: 009

Revises: 008

Creates the persistence layer consumed by the VFY-1.1 repair node:

- tofu_runs: one row per OpenTofu stage invocation (init / validate / plan /
  apply / destroy), recording attempt number, outcome, exit code, timing and
  structured diagnostics.

- tofu_artifacts: objects produced by those runs (plans, state snapshots,
  logs, binary tfplans) referenced through MinIO keys.

It also records simulation targeting on generation_jobs (sim_target plus the
optional sim_profile_id pointer).

Every statement is plain, idempotent SQL (``IF NOT EXISTS`` / ``IF EXISTS``)
targeting PostgreSQL 15, so the revision stays safe to replay on databases
whose schema was partly bootstrapped at runtime.

"""

from alembic import op


# revision identifiers
revision = "009"
down_revision = "008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Stage executions performed by the OpenTofu verification/repair loop.
    op.execute("""
        CREATE TABLE IF NOT EXISTS tofu_runs (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            session_id VARCHAR(255) NOT NULL,
            stage VARCHAR(32) NOT NULL,
            attempt INTEGER NOT NULL DEFAULT 1,
            status VARCHAR(32) NOT NULL DEFAULT 'running',
            exit_code INTEGER,
            duration_ms BIGINT,
            diagnostics_json JSONB,
            stdout_ref TEXT,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        )
    """)

    # Session-scoped lookup plus the common (session, stage) repair-loop scan.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_tofu_runs_session_id "
        "ON tofu_runs (session_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_tofu_runs_session_stage "
        "ON tofu_runs (session_id, stage)"
    )

    # Files emitted by a run; cascade deletes keep storage bookkeeping tidy.
    op.execute("""
        CREATE TABLE IF NOT EXISTS tofu_artifacts (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            run_id UUID NOT NULL REFERENCES tofu_runs (id) ON DELETE CASCADE,
            kind VARCHAR(16) NOT NULL
                CHECK (kind IN ('plan', 'state', 'log', 'tfplan')),
            minio_key VARCHAR(1024) NOT NULL,
            size BIGINT,
            sha256 VARCHAR(64),
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        )
    """)

    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_tofu_artifacts_run_id "
        "ON tofu_artifacts (run_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_tofu_artifacts_kind "
        "ON tofu_artifacts (kind)"
    )

    # Simulation targeting knobs for generation jobs.
    op.execute(
        "ALTER TABLE generation_jobs "
        "ADD COLUMN IF NOT EXISTS sim_target VARCHAR(16) NOT NULL DEFAULT 'none'"
    )
    op.execute(
        "ALTER TABLE generation_jobs "
        "ADD COLUMN IF NOT EXISTS sim_profile_id VARCHAR(255)"
    )


def downgrade() -> None:
    # Reverse of upgrade(): columns first, then dependent table, then parent.
    op.execute("ALTER TABLE generation_jobs DROP COLUMN IF EXISTS sim_profile_id")
    op.execute("ALTER TABLE generation_jobs DROP COLUMN IF EXISTS sim_target")
    op.execute("DROP TABLE IF EXISTS tofu_artifacts")
    op.execute("DROP TABLE IF EXISTS tofu_runs")
