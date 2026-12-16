# SPDX-License-Identifier: MPL-2.0
"""Lower the monitoring cadence floor from 1 hour to 10 minutes (kanban T3).

Revision ID: 052

Revises: 051

WHY THE FLOOR MOVES
-------------------
021 declared ``monitoring_schedules.cadence_hours`` as ``INTEGER`` with a named
CHECK bounded at ``BETWEEN 1 AND 168`` (EVOLUTION-PLAN F2.4). Ten-minute probing
cannot be represented in that shape at all: the CHECK rejects it and the column
type could not store it even if it did. The CONSUMER was never the problem -
:mod:`services.drift.scheduler` reads cadence through ``_positive_float`` and
computes ``timedelta(hours=cadence, minutes=jitter)``, both fully float-safe,
and the beat period (``*/5``) is already finer than the new floor - so this
revision changes ONLY the two places that actually say "1 hour": the column
type and the CHECK.

WHY DOUBLE PRECISION AND NOT A MINUTES COLUMN
---------------------------------------------
One concept, one unit: ``cadence_hours`` stays the single representation and
gains fractions. A parallel ``cadence_minutes`` would create ambiguity when a
caller sends both, duplicate every default in DB + router + scheduler, and
grow the API surface for no capability. ``DOUBLE PRECISION`` (not ``NUMERIC``)
avoids driver cells that come back as ``Decimal`` - which are not
JSON-serializable without extra shaping - and survives the ALTER trivially.

WHY THE FLOOR LITERAL IS ``1.0 / 6.0`` AND NOT ``0.1667``
---------------------------------------------------------
Postgres evaluates ``1.0 / 6.0`` to the same IEEE-754 double that Python's
``1 / 6`` produces, so the CHECK bound and the pydantic ``ge=MIN_CADENCE_HOURS``
bound in ``routers/monitoring.py`` agree bit-for-bit at EXACTLY ten minutes. A
decimal literal (``0.1667`` or ``0.16666``) would reject a caller sending the
true 1/6 value, splitting the two fuses apart on the one input that matters.

SHAPE AND REPLAY SAFETY
-----------------------
House convention per 021/050/051: plain SQL for PostgreSQL 15, every step
behind an idempotent probe (``information_schema`` for the type change, the
lower()-folded ``pg_constraint`` test for the CHECK, ``IF EXISTS`` for the
drop), so running this revision twice is a no-op the second time.

THE DOWNGRADE IS DELIBERATELY LOSSY - AND SAYS SO
-------------------------------------------------
Rounding fractional cadences back to INTEGER would silently rewrite an
operator's tuned ten-minute posture into something else, so the downgrade
REFUSES (RAISE EXCEPTION) while any row is below 1 hour or fractional. That is
the same fail-loud posture 050 takes against NULL-started-at rows: an
irreversible normalization is the operator's decision, never the migration's
guess. Verified against PostgreSQL 15: upgrade, upgrade again, downgrade,
upgrade.
"""

from alembic import op

# revision identifiers
revision = "052"
down_revision = "051"
branch_labels = None
depends_on = None

# NOTE ON SPELLING: the constraint name (021 wrote it UNQUOTED, so PostgreSQL
# folded it to lower case), the floor literal (the DIVISION, so SQL and Python
# agree bit-for-bit at exactly ten minutes) and the ceiling (unchanged from
# 021: one week) appear INLINE below rather than behind constants, because the
# static regression fences (tests/unit/test_cadence_floor_migration.py) read
# THIS file as text and an interpolated f-string hides the contract from them.


def upgrade() -> None:
    # ------------------------------------------------------------------
    # 1. INTEGER -> DOUBLE PRECISION, behind a probe so replaying this
    #    revision on an already-floored database is a silent no-op.
    #    DEFAULT 24 survives the cast untouched.
    # ------------------------------------------------------------------
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'monitoring_schedules'
                  AND column_name = 'cadence_hours'
                  AND data_type = 'integer'
            ) THEN
                ALTER TABLE monitoring_schedules
                    ALTER COLUMN cadence_hours TYPE DOUBLE PRECISION
                    USING cadence_hours::double precision;
            END IF;
        END
        $$;
        """
    )

    # ------------------------------------------------------------------
    # 2. Drop 021's 1h..168h CHECK (IF EXISTS: already gone on replay, and
    #    a stale floor on a re-cast column would reject legal rows).
    # ------------------------------------------------------------------
    op.execute(
        "ALTER TABLE monitoring_schedules DROP CONSTRAINT IF EXISTS monitoring_schedules_cadencerange;"
    )

    # ------------------------------------------------------------------
    # 3. Re-add the range CHECK with the 10-minute floor, using 021's
    #    lower()-folded pg_constraint probe so a second upgrade() cannot die
    #    trying to add a constraint that is already there.
    # ------------------------------------------------------------------
    op.execute("""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE lower(conname) = lower('monitoring_schedules_cadencerange')
            ) THEN
                ALTER TABLE monitoring_schedules
                    ADD CONSTRAINT monitoring_schedules_cadencerange
                    CHECK (cadence_hours >= 1.0 / 6.0 AND cadence_hours <= 168);
            END IF;
        END
        $$;
    """)


def downgrade() -> None:
    # ------------------------------------------------------------------
    # 0. Fail-loud guard BEFORE anything destructive: fractional or sub-hour
    #    rows cannot honestly round back to INTEGER. Same posture as 050's
    #    refusal to set NOT NULL over NULL rows - investigate first, then
    #    normalize deliberately.
    # ------------------------------------------------------------------
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM monitoring_schedules
                WHERE cadence_hours < 1 OR cadence_hours <> trunc(cadence_hours)
            ) THEN
                RAISE EXCEPTION
                    'monitoring_schedules holds fractional or sub-hour cadence_hours; cannot restore the INTEGER shape without inventing values - normalize rows before downgrading 052';
            END IF;
        END
        $$;
        """
    )

    # ------------------------------------------------------------------
    # 1. Drop the current CHECK, restore 021's type behind a probe, and
    #    re-add 021's exact BETWEEN spelling behind the folded probe.
    # ------------------------------------------------------------------
    op.execute(
        "ALTER TABLE monitoring_schedules DROP CONSTRAINT IF EXISTS monitoring_schedules_cadencerange;"
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'monitoring_schedules'
                  AND column_name = 'cadence_hours'
                  AND data_type = 'double precision'
            ) THEN
                ALTER TABLE monitoring_schedules
                    ALTER COLUMN cadence_hours TYPE INTEGER
                    USING cadence_hours::integer;
            END IF;
        END
        $$;
        """
    )
    op.execute("""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE lower(conname) = lower('monitoring_schedules_cadencerange')
            ) THEN
                ALTER TABLE monitoring_schedules
                    ADD CONSTRAINT monitoring_schedules_cadencerange
                    CHECK (cadence_hours BETWEEN 1 AND 168);
            END IF;
        END
        $$;
    """)
