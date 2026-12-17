# SPDX-License-Identifier: MPL-2.0
"""Align notification-lane timestamp columns to TIMESTAMPTZ (kanban T13).

Revision ID: 054

Revises: 053

WHY THIS EXISTS
---------------
039 declared every notification-lane moment - ``notifications.read_at`` /
``created_at`` / ``updated_at``, ``drift_alert_deliveries.created_at`` and
``drift_alert_settings.created_at`` / ``updated_at`` - as ``TIMESTAMP``, i.e.
*without* time zone. The write path cannot honour that. The drift notifier
stamps every row with ``datetime.now(timezone.utc)`` (``notifier.py:1293``,
threaded into the bell INSERT and the delivery log via ``kwargs["created_at"]``),
and ``routers/notifications.py`` binds its aware ``_utc_now()`` into the
read-receipt UPDATE (``read_at``/``updated_at``) and both settings statements.
asyncpg refuses to bind an aware datetime into a ``timestamp without time zone``
parameter and dies with::

    DataError: invalid input for query argument $N: <datetime>
    (can't subtract offset-naive and offset-aware datetimes)

Observed live during T10: the dev stack's bell INSERT failed before the columns
were aligned MANUALLY against the empty tables; **production was still affected**
at authoring time - bell notifications and every settings save 500 there too
(``ALERT_SETTINGS_SAVE_FAILED``). This is the same defect class 053 fixed for
``drift_events``; this revision closes the whole notification lane in one card,
including ``drift_alert_settings`` (identical aware writers, identical failure).

Conversion semantics: existing naive values are interpreted AS UTC
(``USING col AT TIME ZONE 'UTC'``) - exactly how the containers write them (they
run in UTC), per the 053 precedent. The tables are empty-or-write-failed in
practice (every insert ever attempted on a stock DB died before commit), so
this is a zero-data-loss reshape; the ``data_type`` probe makes a replay on an
already-aligned database a silent no-op.

NUMBERING NOTE: 054 is the next FREE integer above the highest committed
revision in ``migrations/versions/`` at authoring time - the chain (sole head =
053) was verified against the tree via the sorted versions listing immediately
before landing, NOT assumed. If another card lands above 053 first, whoever
lands next relinks ``down_revision`` per house convention (alembic walks LINKS,
not integers).
"""

from alembic import op

# revision identifiers
revision = "054"
down_revision = "053"
branch_labels = None
depends_on = None

#: Every notification-lane moment 039 gave as a naive TIMESTAMP, across all
#: three tables on the lane. Deliberately complete: dropping any column here
#: leaves that writer dead on a stock database (the fence test pins the map).
_TIMESTAMP_COLUMNS = {
    "notifications": ("read_at", "created_at", "updated_at"),
    "drift_alert_deliveries": ("created_at",),
    "drift_alert_settings": ("created_at", "updated_at"),
}


def upgrade() -> None:
    # ------------------------------------------------------------------
    # TIMESTAMP -> TIMESTAMPTZ per column, behind a data_type probe so a
    # replay on an already-aligned table is a silent no-op. Naive values
    # are read as UTC (the writers' own frame), preserving the instant.
    # Dependent indexes (e.g. ix_notifications_user_created and
    # ix_drift_alert_deliveries_ws_created from 039) are rebuilt by
    # PostgreSQL automatically on a type change - brief lock acceptable on
    # these small, young tables (same posture as 053). One DO $$ block per
    # table, literal copies of 053's probe pattern.
    # ------------------------------------------------------------------
    op.execute(
        """
        DO $$
        DECLARE
            col TEXT;
        BEGIN
            FOREACH col IN ARRAY ARRAY[
                'read_at', 'created_at', 'updated_at'
            ]
            LOOP
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'notifications'
                      AND column_name = col
                      AND data_type <> 'timestamp with time zone'
                ) THEN
                    EXECUTE format(
                        'ALTER TABLE notifications ALTER COLUMN %I '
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
                    WHERE table_name = 'drift_alert_deliveries'
                      AND column_name = col
                      AND data_type <> 'timestamp with time zone'
                ) THEN
                    EXECUTE format(
                        'ALTER TABLE drift_alert_deliveries ALTER COLUMN %I '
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
                    WHERE table_name = 'drift_alert_settings'
                      AND column_name = col
                      AND data_type <> 'timestamp with time zone'
                ) THEN
                    EXECUTE format(
                        'ALTER TABLE drift_alert_settings ALTER COLUMN %I '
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
    # the zone label is lost, which is the pre-054 contract - deliberately
    # lossy, same tradeoff 053 documents). Same probe so a replay on a
    # still-aligned-or-already-reverted table is safe.
    # ------------------------------------------------------------------
    op.execute(
        """
        DO $$
        DECLARE
            col TEXT;
        BEGIN
            FOREACH col IN ARRAY ARRAY[
                'read_at', 'created_at', 'updated_at'
            ]
            LOOP
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'notifications'
                      AND column_name = col
                      AND data_type = 'timestamp with time zone'
                ) THEN
                    EXECUTE format(
                        'ALTER TABLE notifications ALTER COLUMN %I '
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
                    WHERE table_name = 'drift_alert_deliveries'
                      AND column_name = col
                      AND data_type = 'timestamp with time zone'
                ) THEN
                    EXECUTE format(
                        'ALTER TABLE drift_alert_deliveries ALTER COLUMN %I '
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
                    WHERE table_name = 'drift_alert_settings'
                      AND column_name = col
                      AND data_type = 'timestamp with time zone'
                ) THEN
                    EXECUTE format(
                        'ALTER TABLE drift_alert_settings ALTER COLUMN %I '
                        'TYPE TIMESTAMP USING %I AT TIME ZONE ''UTC''',
                        col, col
                    );
                END IF;
            END LOOP;
        END
        $$;
        """
    )
