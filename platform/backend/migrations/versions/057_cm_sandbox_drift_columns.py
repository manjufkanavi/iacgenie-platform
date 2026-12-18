# SPDX-License-Identifier: MPL-2.0
"""Project-level CM sandbox + drift knobs: five additive columns on ``projects``.

Revision ID: 057

Revises: 056

WHY THESE COLUMNS LIVE ON THE PROJECT ROW
-----------------------------------------
The CM platform design (docs/CM-PLATFORM-DESIGN.md, features 1-2) moves the
simulation and drift-scheduling decisions from per-binding config into the
project settings panel: ONE switch per project for "run converges in a sandbox"
(:column:`cm_sim_enabled` + :column:`cm_sim_profile`) and ONE switch for
"keep checking for drift on a schedule" (:column:`cm_drift_enabled` +
:column:`cm_drift_interval_minutes` + :column:`cm_drift_channels`). Same posture
as :column:`projects.cm_tool` (migration 019): the choice belongs to the
project, not to each pipeline invocation.

* ``cm_sim_enabled`` BOOLEAN NOT NULL DEFAULT FALSE - every pre-existing project
  keeps deploying exactly as before; readers never branch on NULL-versus-off.
* ``cm_sim_profile`` VARCHAR DEFAULT 'container-native' - which sandbox
  strategy the deploy uses. The vocabulary (``container-native``,
  ``tfstate-mirror``, ``plan-only``) is pinned by the CHECK below, mirroring the
  double-pin rationale of 019: a typo must fail loudly at WRITE time, not mint a
  silent fourth state the runner would interpret as "unknown strategy".
* ``cm_drift_enabled`` BOOLEAN NOT NULL DEFAULT FALSE - opt-in per project.
* ``cm_drift_interval_minutes`` INTEGER DEFAULT 1440 - the daily cadence in
  minutes (one day), matching the sweep scheduler's minute-based arithmetic.
* ``cm_drift_channels`` JSONB DEFAULT '["in-app"]' - where drift alerts route.
  JSONB because the channel set is a heterogeneous bag that grows (in-app,
  email, slack...); the default spells the honest minimum, same ''-default-not-
  NULL posture as ``cm_fact_snapshots.facts`` (038). Cast with ``::jsonb`` so the
  literal lands as JSON, never as a string.

SHAPE follows 019/038/051 exactly: plain SQL for PostgreSQL 15,
``ADD COLUMN IF NOT EXISTS`` for every column (replay-safe on its own), plus
the named ``pg_constraint`` probe for the CHECK, which has no ``IF NOT
EXISTS`` spelling. Constraint name written UNQUOTED like 019, so PostgreSQL
folds it to lower case; ``alembic downgrade -1`` then upgrade again is the
reliable in-place replay.

NUMBERING NOTE: the design doc calls this "migration 056", but 056 was taken by
``056_notifications_proposal_id.py`` before this card landed. Per house
convention (alembic walks LINKS, not integers) this revision relinks: sole head
was 056, so ``down_revision = '056'`` and this file is numbered 057.
"""

from alembic import op

# revision identifiers
revision = "057"
down_revision = "056"
branch_labels = None
depends_on = None


#: Name of the vocabulary CHECK on ``projects.cm_sim_profile``. Named so the
#: guarded DO block below can detect it on replay (CHECK has no IF NOT EXISTS).
_SIM_PROFILE_CONSTRAINT = "projects_cm_sim_profile_allowed"

#: Sandbox-strategy vocabulary. Mirrors services/cm_sim_profiles.PROFILES and
#: the design doc's profile table; extend all three in the same breath.
_SIM_PROFILES = "'container-native', 'tfstate-mirror', 'plan-only'"


def upgrade() -> None:
    # ------------------------------------------------------------------
    # Deployment sandbox: enabled flag + strategy
    # ------------------------------------------------------------------
    # NOT NULL DEFAULT FALSE: pre-057 projects keep real deploys, so existing
    # rows are correct on arrival and no reader distinguishes unset from off.
    op.execute(
        "ALTER TABLE projects "
        "ADD COLUMN IF NOT EXISTS cm_sim_enabled BOOLEAN NOT NULL DEFAULT FALSE;"
    )

    # Nullable on purpose: NULL means "not chosen yet" and the runner falls back
    # to the container-native default; once written, the CHECK pins the words.
    op.execute(
        "ALTER TABLE projects "
        "ADD COLUMN IF NOT EXISTS cm_sim_profile VARCHAR "
        "DEFAULT 'container-native';"
    )

    # Same probe-as-guard technique as migrations 013/019/024: a typo
    # ('container_native') must fail on WRITE rather than mint a silent fourth
    # state the sandbox runner would have to guess about.
    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = '{_SIM_PROFILE_CONSTRAINT}'
            ) THEN
                ALTER TABLE projects
                    ADD CONSTRAINT {_SIM_PROFILE_CONSTRAINT}
                    CHECK (cm_sim_profile IN ({_SIM_PROFILES}));
            END IF;
        END
        $$;
    """)

    # ------------------------------------------------------------------
    # Drift scheduling: enabled flag + cadence + alert routing
    # ------------------------------------------------------------------
    op.execute(
        "ALTER TABLE projects "
        "ADD COLUMN IF NOT EXISTS cm_drift_enabled BOOLEAN NOT NULL DEFAULT FALSE;"
    )

    # DEFAULT 1440 == one day in minutes, the design's "Daily" cadence. Stored
    # in MINUTES so sub-day schedules (e.g. 360) need no fractional hours.
    op.execute(
        "ALTER TABLE projects "
        "ADD COLUMN IF NOT EXISTS cm_drift_interval_minutes INTEGER DEFAULT 1440;"
    )

    # Channel bag defaults to the honest minimum ``["in-app"]`` rather than NULL
    # so the notifier never branches on "missing channels" versus "none";
    # ::jsonb cast makes the default JSON, never a quoted string (038 posture).
    op.execute(
        "ALTER TABLE projects "
        """ADD COLUMN IF NOT EXISTS cm_drift_channels JSONB DEFAULT '["in-app"]'::jsonb;"""
    )


def downgrade() -> None:
    # Constraint first, then columns: dropping a column underneath its CHECK
    # would leave the guard dangling. Reverting discards every project's
    # sandbox/drift choices - irreversible by nature, and worth saying out loud.
    op.execute(
        f"ALTER TABLE projects DROP CONSTRAINT IF EXISTS {_SIM_PROFILE_CONSTRAINT}"
    )
    op.execute("ALTER TABLE projects DROP COLUMN IF EXISTS cm_sim_enabled")
    op.execute("ALTER TABLE projects DROP COLUMN IF EXISTS cm_sim_profile")
    op.execute("ALTER TABLE projects DROP COLUMN IF EXISTS cm_drift_enabled")
    op.execute("ALTER TABLE projects DROP COLUMN IF EXISTS cm_drift_interval_minutes")
    op.execute("ALTER TABLE projects DROP COLUMN IF EXISTS cm_drift_channels")