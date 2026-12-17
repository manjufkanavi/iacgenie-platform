# SPDX-License-Identifier: MPL-2.0
"""Align ``drift_events`` timestamp columns to TIMESTAMPTZ (kanban T8 E2E hotfix).

Revision ID: 053

Revises: 052

WHY THIS EXISTS
---------------
034 declared every ``drift_events`` moment (``detected_at``, ``created_at``,
``updated_at``, ``acknowledged_at``, ``snoozed_until``, ``resolved_at``) as
``TIMESTAMP`` — i.e. *without* time zone. The write path cannot honour that:
``services/drift/events.py`` derives ``detected_at`` from the parent scan's
``finished_at`` via ``_as_utc`` (which deliberately returns an AWARE UTC
datetime — see its docstring in ``services/drift/scheduler.py``) and stamps
``created_at``/``updated_at`` with ``datetime.now(timezone.utc)``. asyncpg
refuses to bind an aware datetime into a ``timestamp without time zone``
parameter and dies with::

    DataError: invalid input for query argument $11: <datetime>
    (can't subtract offset-naive and offset-aware datetimes)

The consequence observed live on the dev stack: a drift scan is detected and
the ``drift_scans`` row persists (those columns ARE ``timestamptz``), but the
per-resource ``drift_events`` INSERT fails for EVERY event — "stopped after
0 row(s)" — so the Drift Inbox stays empty even though drift was found. The
detection half of the lane works; the ledger half silently does not.

``drift_scans`` already uses ``timestamptz`` for its moments, and the read
path in ``routers/drift.py`` is already written for aware values
(``_as_utc`` coercion on every read, ``aware_now`` normalisation in
``_effective_status``). This revision brings ``drift_events`` in line with both:
every moment becomes ``TIMESTAMPTZ``, so the aware datetimes the code already
produces bind cleanly and the table stops being the odd one out.

Conversion semantics: existing naive values are interpreted AS UTC
(``USING col AT TIME ZONE 'UTC'``), which is exactly how the containers write
them (they run in UTC). The table is empty in practice (every insert ever
attempted failed), so this is a zero-data-loss reshape; the guard makes a
replay on an already-aligned database a silent no-op.
"""

from alembic import op

# revision identifiers
revision = "053"
down_revision = "052"
branch_labels = None
depends_on = None

#: Every timestamp moment 034 gave ``drift_events`` as a naive TIMESTAMP.
#: ``acknowledged_by`` / ``resolved_by`` are VARCHAR actor ids, not moments,
#: so they are deliberately absent.
_TIMESTAMP_COLUMNS = (
    "detected_at",
    "created_at",
    "updated_at",
    "acknowledged_at",
    "snoozed_until",
    "resolved_at",
)


def upgrade() -> None:
    # ------------------------------------------------------------------
    # TIMESTAMP -> TIMESTAMPTZ per column, behind a data_type probe so a
    # replay on an already-aligned table is a silent no-op. Naive values
    # are read as UTC (the writers' own frame), preserving the instant.
    # Dependent indexes (e.g. the (workspace_id, detected_at) index from
    # 034) are rebuilt by PostgreSQL automatically on a type change.
    # ------------------------------------------------------------------
    op.execute(
        """
        DO $$
        DECLARE
            col TEXT;
        BEGIN
            FOREACH col IN ARRAY ARRAY[
                'detected_at', 'created_at', 'updated_at',
                'acknowledged_at', 'snoozed_until', 'resolved_at'
            ]
            LOOP
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'drift_events'
                      AND column_name = col
                      AND data_type <> 'timestamp with time zone'
                ) THEN
                    EXECUTE format(
                        'ALTER TABLE drift_events ALTER COLUMN %I '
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
    # the zone label is lost, which is the pre-053 contract). Same probe so
    # a replay on a still-aligned-or-already-reverted table is safe.
    # ------------------------------------------------------------------
    op.execute(
        """
        DO $$
        DECLARE
            col TEXT;
        BEGIN
            FOREACH col IN ARRAY ARRAY[
                'detected_at', 'created_at', 'updated_at',
                'acknowledged_at', 'snoozed_until', 'resolved_at'
            ]
            LOOP
                IF EXISTS (
                    SELECT 1 FROM information_schema.columns
                    WHERE table_name = 'drift_events'
                      AND column_name = col
                      AND data_type = 'timestamp with time zone'
                ) THEN
                    EXECUTE format(
                        'ALTER TABLE drift_events ALTER COLUMN %I '
                        'TYPE TIMESTAMP USING %I AT TIME ZONE ''UTC''',
                        col, col
                    );
                END IF;
            END LOOP;
        END
        $$;
        """
    )