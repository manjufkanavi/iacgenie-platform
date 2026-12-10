# SPDX-License-Identifier: MPL-2.0
"""Monitoring schedules + the drift scan ledger (EVOLUTION-PLAN F7.1 / F2.4).

Revision ID: 021

Revises: 020

WHY REVISION 018 IS MISSING FROM THIS CHAIN
-------------------------------------------
It was never lost. 018 was RESERVED for the drift work and deliberately
DEFERRED to F2.4, so 019 chains straight onto 017 (its own ``down_revision``
says so). Alembic walks LINKS, not integers: a hole in the numbering is inert,
whereas renumbering two already-merged revisions would rewrite history for
every checkout that has run them. This revision is where that deferred ground
finally lands.

WHY ``drift_scans`` IS CREATED HERE RATHER THAN WITH F2.5
---------------------------------------------------------
Because the sweeper cannot compute a cadence without a HISTORY to derive it
from. Per-workspace timing is ``last started_at + cadence +/- jitter``, and the
only authority for "last started_at" is an append-only ledger. Ship the sweep
first without that ledger and every tick treats every sandbox as brand new:
everyone is scanned simultaneously, the stagger collapses, and the very burst
the stagger exists to prevent happens on day one. So the FLAT, tool-shaped
history (one row per probe) arrives here, and F2.5 builds its NORMALIZED
``drift_events`` on top of it later - a scan row is the natural parent of the
resource-level events extracted from that scan's plan, and adding that table
does not disturb a single row written today.

WHAT ELSE IS DELIBERATE ABOUT THE SHAPES
----------------------------------------
* ``monitoring_schedules.project_id`` carries a UNIQUE index: cadence is a
  property OF A PROJECT, so "two competing schedules for one project" is a
  contradiction the database should refuse rather than reconcile arbitrarily.
* Cadence and jitter are ranges, not enums (1h..7d per EVOLUTION-PLAN F2.4,
  0..120 minutes of jitter). Too tight a floor hammers providers; too high a
  ceiling makes drift invisible for weeks. Guarded with named CHECKs so a
  hand-written UPDATE cannot smuggle in a value the scheduler mis-handles.
* ``layers_enabled`` / ``cm_adapters`` are JSON with explicit defaults rather
  than boolean columns: the layer vocabulary GROWS (Layer A today, Layer B and
  the CM adapters in F2.7/F2.9), and a JSON bag adds a capability without a
  migration - while the API still pins the recognised keys.
* Timestamps are nullable TIMESTAMPs: a schedule that has been declared but
  never touched must remain representable, and "never scanned" is encoded by
  the ABSENCE of ledger rows rather than by a sentinel epoch.

Shape follows migrations 013/017/019: plain SQL for PostgreSQL 15 with
``IF NOT EXISTS`` everywhere, plus the named ``pg_constraint`` probe for the
CHECKs, which have no ``IF NOT EXISTS`` spelling. As in 019 the constraint names
are written UNQUOTED, so PostgreSQL folds them to lower case
(``monitoring_schedules_cadencerange``).

ONE IMPROVEMENT OVER 019, FOUND BY RUNNING IT: ``conname`` comparisons are
case-SENSITIVE, so probing for the CamelCase literal never matches the folded
name that was actually stored, and a second ``upgrade()`` died trying to add a
constraint that was already there. The probe below therefore folds BOTH sides
(:func:`lower`) - same technique, same unquoted names, but replaying this
revision in place is now genuinely idempotent instead of requiring a
``downgrade -1`` first. Verified against PostgreSQL 15: upgrade, upgrade again,
downgrade, upgrade.
"""

from alembic import op

# revision identifiers
revision = "021"
down_revision = "020"  # 018 stayed unwritten (drift deferred to F2.4); links, not gaps
branch_labels = None
depends_on = None


#: Range guards. Named so the guarded DO blocks below can detect them on replay
#: (CHECK constraints have no ``IF NOT EXISTS`` form). Written unquoted, hence
#: folded to lower case by PostgreSQL - which is why the probe compares with
#: ``lower()`` on both sides rather than trusting the literal's casing.
_CADENCE_RANGE_CONSTRAINT = "monitoring_schedules_cadenceRange"
_JITTER_RANGE_CONSTRAINT = "monitoring_schedules_jitterRange"

#: Legal cadence window in hours: one hour (do not hammer providers) to seven
#: days (weekly is the slowest cadence anybody monitors honestly).
_MIN_CADENCE_HOURS = 1
_MAX_CADENCE_HOURS = 168

#: Jitter spread in minutes. Zero is legal (a project that WANTS a thundering
#: herd of one); 120 caps the amount of slippage a schedule can introduce.
_MIN_JITTER_MINUTES = 0
_MAX_JITTER_MINUTES = 120

#: Column defaults mirrored from routers/monitoring.py - the API answers these
#: same numbers for a project that has never declared a schedule, so the
#: database default and the API default must never drift apart.
_DEFAULT_LAYERS = '{"layer_a": true, "layer_b": false, "cm": false}'


def upgrade() -> None:
    # ------------------------------------------------------------------
    # monitoring_schedules - per-project monitoring posture (F7.1)
    # ------------------------------------------------------------------
    # One row per project (UNIQUE index further down). Columns are NOT NULL
    # with defaults so a partially-filled row is impossible and the scheduler
    # never branches on NULL-versus-zero.
    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS monitoring_schedules (
            id              VARCHAR NOT NULL,
            project_id      VARCHAR NOT NULL,
            cadence_hours   INTEGER NOT NULL DEFAULT 24,
            jitter_minutes  INTEGER NOT NULL DEFAULT 30,
            layers_enabled  JSON    NOT NULL DEFAULT '{_DEFAULT_LAYERS}',
            cm_adapters     JSON    NOT NULL DEFAULT '{{}}',
            enabled         BOOLEAN NOT NULL DEFAULT TRUE,
            created_at      TIMESTAMP,
            updated_at      TIMESTAMP,
            PRIMARY KEY (id)
        );
        """
    )
    # Cadence BELONGS to the project: without this the table happily accumulates
    # rival schedules and the sweep picks whichever row it happens to read first.
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_monitoring_schedules_project "
        "ON monitoring_schedules (project_id);"
    )

    # Same probe-as-guard technique as migrations 013/017/019: a typo must fail
    # on WRITE, not quietly become a cadence the scheduler interprets wrongly.
    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE lower(conname) = lower('{_CADENCE_RANGE_CONSTRAINT}')
            ) THEN
                ALTER TABLE monitoring_schedules
                    ADD CONSTRAINT {_CADENCE_RANGE_CONSTRAINT}
                    CHECK (cadence_hours BETWEEN {_MIN_CADENCE_HOURS} AND {_MAX_CADENCE_HOURS});
            END IF;
        END
        $$;
    """)
    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE lower(conname) = lower('{_JITTER_RANGE_CONSTRAINT}')
            ) THEN
                ALTER TABLE monitoring_schedules
                    ADD CONSTRAINT {_JITTER_RANGE_CONSTRAINT}
                    CHECK (jitter_minutes BETWEEN {_MIN_JITTER_MINUTES} AND {_MAX_JITTER_MINUTES});
            END IF;
        END
        $$;
    """)

    # ------------------------------------------------------------------
    # drift_scans - append-only probe ledger (F2.4 Layer A)
    # ------------------------------------------------------------------
    # Flat and tool-shaped on purpose: this is what the runner REPORTED, not yet
    # what it MEANT. Normalizing rows into DriftEvents is F2.5's job, and doing
    # it later is only safe because the raw verdicts survive here unchanged.
    # ``project_id`` is nullable because a sandbox can exist before anyone maps
    # it to a project (the scheduler then falls back to the default cadence).
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS drift_scans (
            id             VARCHAR NOT NULL,
            workspace_id   VARCHAR NOT NULL,
            project_id     VARCHAR,
            layer          VARCHAR NOT NULL DEFAULT 'a',
            tool           VARCHAR NOT NULL DEFAULT 'tofu',
            status         VARCHAR NOT NULL,
            classification VARCHAR,
            exit_code      INTEGER,
            started_at     TIMESTAMP,
            finished_at    TIMESTAMP,
            PRIMARY KEY (id)
        );
        """
    )
    # The scheduler's hot query is "newest scan for THIS workspace", so the
    # index leads with workspace_id and orders by time - MAX(started_at) per
    # group then reads one index range instead of the whole ledger.
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_drift_scans_ws "
        "ON drift_scans (workspace_id, started_at);"
    )


def downgrade() -> None:
    # Indexes first (dropping a table drops its indexes anyway, but stating it
    # keeps the reversal legible), then the constraints, then the tables.
    # Reverting throws away every monitoring posture and every scan verdict -
    # irreversible by nature, and worth saying out loud.
    op.execute("DROP INDEX IF EXISTS idx_drift_scans_ws;")
    op.execute("DROP INDEX IF EXISTS uq_monitoring_schedules_project;")
    op.execute(
        f"ALTER TABLE monitoring_schedules DROP CONSTRAINT IF EXISTS {_CADENCE_RANGE_CONSTRAINT};"
    )
    op.execute(
        f"ALTER TABLE monitoring_schedules DROP CONSTRAINT IF EXISTS {_JITTER_RANGE_CONSTRAINT};"
    )
    op.execute("DROP TABLE IF EXISTS drift_scans;")
    op.execute("DROP TABLE IF EXISTS monitoring_schedules;")
