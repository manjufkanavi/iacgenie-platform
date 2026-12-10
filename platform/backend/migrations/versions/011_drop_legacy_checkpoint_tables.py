# SPDX-License-Identifier: MPL-2.0
"""Drop hand-rolled LangGraph checkpoint tables (conflict with library-managed schema)

Revision ID: 011
Revises: 010
Create Date: 2026-12-08 00:00:00

Context (VFY-1.7 / QA FINDING A follow-up):
  Migration 005 hand-created checkpoint_checkpoints / checkpoint_writes /
  checkpoint_blobs(blob_id, blob). The installed langgraph-checkpoint-postgres
  manages its OWN schema via BasePostgresSaver.setup(): its migration chain
  expects checkpoint_blobs(thread_id, ...) and a bare `checkpoints` table with
  BYTEA payloads. Because the library's CREATE TABLE IF NOT EXISTS steps skip
  pre-existing tables, setup() marked versions 0-6 applied against 005's
  wrong-shape tables and then died on
  `CREATE INDEX ... ON checkpoint_blobs(thread_id)` (UndefinedColumn).
  Result: AsyncPostgresSaver never initialised; every graph compile silently
  fell back to per-process MemorySaver, breaking approve->celery resume
  (cross-process) — the exact defect FINDING A describes.

  All affected tables are EMPTY in dev (verified 2026-12-08: 0 rows each), and
  no application code reads them (only langgraph does, via the saver).
  This migration drops the wreckage so the library's setup() can rebuild its
  canonical family cleanly. Guarded: tables holding real checkpoint data are
  LEFT ALONE with a NOTICE (operator must migrate/intervene manually) — we
  never destroy live graph state.
"""

from alembic import op

revision = "011"
down_revision = "010"
branch_labels = None
depends_on = None

_TABLES = [
    "checkpoint_blobs",
    "checkpoint_writes",
    "checkpoint_checkpoints",
    "checkpoints",
    "checkpoint_migrations",
]


def upgrade() -> None:
    for table in _TABLES:
        op.execute(f"""
            DO $$
            DECLARE _cnt BIGINT;
            BEGIN
                IF to_regclass('public.{table}') IS NOT NULL THEN
                    EXECUTE format('SELECT count(*) FROM public.{table}') INTO _cnt;
                    IF _cnt = 0 THEN
                        EXECUTE format('DROP TABLE public.{table}');
                        RAISE NOTICE 'dropped empty legacy table {table}';
                    ELSE
                        RAISE NOTICE 'KEPT non-empty table {table} (% rows) — manual intervention required', _cnt;
                    END IF;
                END IF;
            END
            $$;
        """)


def downgrade() -> None:
    # Intentionally a no-op: the library's setup() recreates its own schema.
    # Re-creating 005's hand-rolled tables would reintroduce the conflict.
    pass