# SPDX-License-Identifier: MPL-2.0
"""Align remaining drift/remediation-lane timestamp columns to TIMESTAMPTZ (T15).

Revision ID: 055

Revises: 054

WHY THIS EXISTS
---------------
021/022/023/029/038/040 declared every moment on the drift + remediation +
approval + observation lane as ``TIMESTAMP``, i.e. *without* time zone - but
the write path cannot honour that. Observed live during T12:
``POST /api/remediation/proposals`` returned **500 REMEDIATION_PERSIST_FAILED**
because ``remediation_proposals.created_at`` is a bare ``TIMESTAMP`` while
``routers/remediation.py:509`` stamps an aware ``datetime.now(timezone.utc)``
and binds it into the INSERT (line 528). asyncpg refuses to bind an aware
datetime into a ``timestamp without time zone`` parameter and dies with::

    DataError: invalid input for query argument $N: <datetime>
    (can't subtract offset-naive and offset-aware datetimes)

The dev stack's table was hand-aligned MANUALLY during T12 (it was empty), so
DEV no longer reproduces the 500 - but **STOCK/PROD DBs built from migrations
are still broken**: every proposal creation 500s there, and every approval
stamp (``routers/approvals.py``), change-window row, escalation, CM fact
capture (``services/drift/cm_events.py``), shadow-infra snapshot
(``services/shadow_infra_detector.py``) and AWS-config relay row
(``services/aws_config_relay.py``) dies the same way. This is the same defect
class 053 fixed for ``drift_events`` and 054 for the notification lane; 055
closes the WHOLE drift + remediation + approval + observation lane in one
card, fourteen columns across seven tables. The writers were already correct -
this revision is the whole database-side change.

Conversion semantics: existing naive values are interpreted AS UTC
(``USING col AT TIME ZONE 'UTC'``) - exactly how the containers write them
(they run in UTC), per the 053/054 precedent. All affected tables are
empty-or-write-failed in practice on stock DBs (every insert ever attempted
died before commit); ``monitoring_schedules`` may hold rows written by the
naive-consistent importer, whose wall time IS naive-UTC, so the reinterpretation
is lossless there too. The ``data_type`` probe makes a replay on an
already-aligned database (e.g. dev's hand-aligned ``remediation_proposals``)
a per-column silent no-op.

NUMBERING NOTE: 055 is the next FREE integer above the highest committed
revision in ``migrations/versions/`` at authoring time - the chain (sole head =
054) was verified against the tree via the sorted versions listing immediately
before landing, NOT assumed. If another card lands above 054 first, whoever
lands next relinks ``down_revision`` per house convention (alembic walks LINKS,
not integers).
"""

from alembic import op

# revision identifiers
revision = "055"
down_revision = "054"
branch_labels = None
depends_on = None

#: Every drift/remediation/approval/observation-lane moment 021/022/023/029/
#: 038/040 gave as a naive TIMESTAMP against an AWARE writer. Deliberately
#: complete: dropping any column here leaves that writer dead on a stock
#: database (the fence test pins the map - it must equal this one verbatim).
_TIMESTAMP_COLUMNS = {
    "remediation_proposals": ("created_at", "updated_at", "approved_at"),
    "change_windows": ("created_at",),
    "proposal_escalations": ("created_at", "resolved_at"),
    "monitoring_schedules": ("created_at", "updated_at"),
    "cm_fact_snapshots": ("captured_at",),
    "shadow_infra_snapshots": ("scan_started_at", "scan_finished_at", "created_at", "updated_at"),
    "aws_config_events": ("received_at",),
}


def upgrade() -> None:
    # ------------------------------------------------------------------
    # TIMESTAMP -> TIMESTAMPTZ per column, behind a data_type probe so a
    # replay on an already-aligned table is a silent no-op (dev's
    # remediation_proposals was hand-aligned during T12 - this leg must be a
    # per-column no-op THERE while fixing the other six tables). Naive
    # values are read as UTC (the writers' own frame), preserving the
    # instant. Dependent indexes (e.g. ix_shadow_snapshots_ws_started and
    # ix_aws_config_events_project_received from their creating migrations)
    # are rebuilt by PostgreSQL automatically on a type change - brief lock
    # acceptable on these small, young tables (same posture as 053/054).
    # One DO $$ block per table, literal copies of 054's probe pattern.
    # ------------------------------------------------------------------
    op.execute(
        """
        DO $$
        DECLARE
            col TEXT;
        BEGIN
            FOREACH col IN ARRAY ARRAY[
                'created_at', 'updated_at', 'approved_at'
            ]
            LOOP
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'remediation_proposals'
                      AND column_name = col
                      AND data_type <> 'timestamp with time zone'
                ) THEN
                    EXECUTE format(
                        'ALTER TABLE remediation_proposals ALTER COLUMN %I '
                        'TYPE TIMESTAMPTZ USING %I AT TIME ZONE ''UTC''',
                        col, col
                    );
                END IF;
            END LOOP;
        END
        $$;
        """
    )
    op.execute(
        """
        DO $$
        DECLARE
            col TEXT;
        BEGIN
            FOREACH col IN ARRAY ARRAY[
                'created_at'
            ]
            LOOP
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'change_windows'
                      AND column_name = col
                      AND data_type <> 'timestamp with time zone'
                ) THEN
                    EXECUTE format(
                        'ALTER TABLE change_windows ALTER COLUMN %I '
                        'TYPE TIMESTAMPTZ USING %I AT TIME ZONE ''UTC''',
                        col, col
                    );
                END IF;
            END LOOP;
        END
        $$;
        """
    )
    op.execute(
        """
        DO $$
        DECLARE
            col TEXT;
        BEGIN
            FOREACH col IN ARRAY ARRAY[
                'created_at', 'resolved_at'
            ]
            LOOP
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'proposal_escalations'
                      AND column_name = col
                      AND data_type <> 'timestamp with time zone'
                ) THEN
                    EXECUTE format(
                        'ALTER TABLE proposal_escalations ALTER COLUMN %I '
                        'TYPE TIMESTAMPTZ USING %I AT TIME ZONE ''UTC''',
                        col, col
                    );
                END IF;
            END LOOP;
        END
        $$;
        """
    )
    op.execute(
        """
        DO $$
        DECLARE
            col TEXT;
        BEGIN
            FOREACH col IN ARRAY ARRAY[
                'created_at', 'updated_at'
            ]
            LOOP
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'monitoring_schedules'
                      AND column_name = col
                      AND data_type <> 'timestamp with time zone'
                ) THEN
                    EXECUTE format(
                        'ALTER TABLE monitoring_schedules ALTER COLUMN %I '
                        'TYPE TIMESTAMPTZ USING %I AT TIME ZONE ''UTC''',
                        col, col
                    );
                END IF;
            END LOOP;
        END
        $$;
        """
    )
    op.execute(
        """
        DO $$
        DECLARE
            col TEXT;
        BEGIN
            FOREACH col IN ARRAY ARRAY[
                'captured_at'
            ]
            LOOP
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'cm_fact_snapshots'
                      AND column_name = col
                      AND data_type <> 'timestamp with time zone'
                ) THEN
                    EXECUTE format(
                        'ALTER TABLE cm_fact_snapshots ALTER COLUMN %I '
                        'TYPE TIMESTAMPTZ USING %I AT TIME ZONE ''UTC''',
                        col, col
                    );
                END IF;
            END LOOP;
        END
        $$;
        """
    )
    op.execute(
        """
        DO $$
        DECLARE
            col TEXT;
        BEGIN
            FOREACH col IN ARRAY ARRAY[
                'scan_started_at', 'scan_finished_at', 'created_at', 'updated_at'
            ]
            LOOP
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'shadow_infra_snapshots'
                      AND column_name = col
                      AND data_type <> 'timestamp with time zone'
                ) THEN
                    EXECUTE format(
                        'ALTER TABLE shadow_infra_snapshots ALTER COLUMN %I '
                        'TYPE TIMESTAMPTZ USING %I AT TIME ZONE ''UTC''',
                        col, col
                    );
                END IF;
            END LOOP;
        END
        $$;
        """
    )
    op.execute(
        """
        DO $$
        DECLARE
            col TEXT;
        BEGIN
            FOREACH col IN ARRAY ARRAY[
                'received_at'
            ]
            LOOP
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'aws_config_events'
                      AND column_name = col
                      AND data_type <> 'timestamp with time zone'
                ) THEN
                    EXECUTE format(
                        'ALTER TABLE aws_config_events ALTER COLUMN %I '
                        'TYPE TIMESTAMPTZ USING %I AT TIME ZONE ''UTC''',
                        col, col
                    );
                END IF;
            END LOOP;
        END
        $$;
        """
    )


def downgrade() -> None:
    # ------------------------------------------------------------------
    # TIMESTAMPTZ -> TIMESTAMP. Reverses the reshape by reading each value
    # back as UTC and dropping the offset (the instant is preserved; only
    # the zone label is lost, which is the pre-055 contract - deliberately
    # lossy, same tradeoff 053/054 document). Same probe so a replay on a
    # still-aligned-or-already-reverted table is safe.
    # ------------------------------------------------------------------
    op.execute(
        """
        DO $$
        DECLARE
            col TEXT;
        BEGIN
            FOREACH col IN ARRAY ARRAY[
                'created_at', 'updated_at', 'approved_at'
            ]
            LOOP
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'remediation_proposals'
                      AND column_name = col
                      AND data_type = 'timestamp with time zone'
                ) THEN
                    EXECUTE format(
                        'ALTER TABLE remediation_proposals ALTER COLUMN %I '
                        'TYPE TIMESTAMP USING %I AT TIME ZONE ''UTC''',
                        col, col
                    );
                END IF;
            END LOOP;
        END
        $$;
        """
    )
    op.execute(
        """
        DO $$
        DECLARE
            col TEXT;
        BEGIN
            FOREACH col IN ARRAY ARRAY[
                'created_at'
            ]
            LOOP
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'change_windows'
                      AND column_name = col
                      AND data_type = 'timestamp with time zone'
                ) THEN
                    EXECUTE format(
                        'ALTER TABLE change_windows ALTER COLUMN %I '
                        'TYPE TIMESTAMP USING %I AT TIME ZONE ''UTC''',
                        col, col
                    );
                END IF;
            END LOOP;
        END
        $$;
        """
    )
    op.execute(
        """
        DO $$
        DECLARE
            col TEXT;
        BEGIN
            FOREACH col IN ARRAY ARRAY[
                'created_at', 'resolved_at'
            ]
            LOOP
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'proposal_escalations'
                      AND column_name = col
                      AND data_type = 'timestamp with time zone'
                ) THEN
                    EXECUTE format(
                        'ALTER TABLE proposal_escalations ALTER COLUMN %I '
                        'TYPE TIMESTAMP USING %I AT TIME ZONE ''UTC''',
                        col, col
                    );
                END IF;
            END LOOP;
        END
        $$;
        """
    )
    op.execute(
        """
        DO $$
        DECLARE
            col TEXT;
        BEGIN
            FOREACH col IN ARRAY ARRAY[
                'created_at', 'updated_at'
            ]
            LOOP
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'monitoring_schedules'
                      AND column_name = col
                      AND data_type = 'timestamp with time zone'
                ) THEN
                    EXECUTE format(
                        'ALTER TABLE monitoring_schedules ALTER COLUMN %I '
                        'TYPE TIMESTAMP USING %I AT TIME ZONE ''UTC''',
                        col, col
                    );
                END IF;
            END LOOP;
        END
        $$;
        """
    )
    op.execute(
        """
        DO $$
        DECLARE
            col TEXT;
        BEGIN
            FOREACH col IN ARRAY ARRAY[
                'captured_at'
            ]
            LOOP
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'cm_fact_snapshots'
                      AND column_name = col
                      AND data_type = 'timestamp with time zone'
                ) THEN
                    EXECUTE format(
                        'ALTER TABLE cm_fact_snapshots ALTER COLUMN %I '
                        'TYPE TIMESTAMP USING %I AT TIME ZONE ''UTC''',
                        col, col
                    );
                END IF;
            END LOOP;
        END
        $$;
        """
    )
    op.execute(
        """
        DO $$
        DECLARE
            col TEXT;
        BEGIN
            FOREACH col IN ARRAY ARRAY[
                'scan_started_at', 'scan_finished_at', 'created_at', 'updated_at'
            ]
            LOOP
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'shadow_infra_snapshots'
                      AND column_name = col
                      AND data_type = 'timestamp with time zone'
                ) THEN
                    EXECUTE format(
                        'ALTER TABLE shadow_infra_snapshots ALTER COLUMN %I '
                        'TYPE TIMESTAMP USING %I AT TIME ZONE ''UTC''',
                        col, col
                    );
                END IF;
            END LOOP;
        END
        $$;
        """
    )
    op.execute(
        """
        DO $$
        DECLARE
            col TEXT;
        BEGIN
            FOREACH col IN ARRAY ARRAY[
                'received_at'
            ]
            LOOP
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'aws_config_events'
                      AND column_name = col
                      AND data_type = 'timestamp with time zone'
                ) THEN
                    EXECUTE format(
                        'ALTER TABLE aws_config_events ALTER COLUMN %I '
                        'TYPE TIMESTAMP USING %I AT TIME ZONE ''UTC''',
                        col, col
                    );
                END IF;
            END LOOP;
        END
        $$;
        """
    )
