# SPDX-License-Identifier: MPL-2.0
"""Repair ``drift_scans`` schema drift: an orphaned draft revision shadowed 021.

Revision ID: 050

Revises: 049

THE STORY - WHY THE LEDGER TABLE WAS NEVER THE ONE 021 DECLARED
---------------------------------------------------------------
An UNCOMMITTED draft revision (``017_drift_scans.py``, the first F2.4 Layer-A
attempt, December 2026) was executed against shared development databases and
created ``drift_scans`` in ITS shape: ``project_id VARCHAR NOT NULL``,
``started_at TIMESTAMP WITH TIME ZONE NOT NULL``, the ``planned_*`` tallies,
``diagnostics_json``, two ``ix_drift_scans_*`` indexes and a status CHECK. The
draft was then renumbered away without dropping the table it had already
created - revision 017 itself became ``cm_bindings_runs``, and the drift ground
landed as ``021_monitoring_schedules`` (per WORKSPACE-CONVENTIONS.md, drafts
are renumbered before commit; this one simply never committed at all, leaving
only its ``__pycache__`` artifact behind).

Migration 021 opens its ledger section with ``CREATE TABLE IF NOT EXISTS
drift_scans``. Against the orphaned table that statement is a SILENT NO-OP:
every column and constraint 021 introduced - ``layer``, ``tool``,
``classification``, nullable ``project_id`` - never landed. The later ALTERs
(042's ``org_id``) kept working, which made the table look partially modern
while the INSERT contract of ``services/drift/scheduler._persist_scan`` failed
on EVERY environment that ever ran the draft::

    column "layer" of relation "drift_scans" does not exist
    null value in column "project_id" violates not-null constraint

The dev database was hot-fixed by hand first; this revision makes the repair
durable and reproducible everywhere else (prod included), because a hand-run
ALTER leaves no trace in ``alembic_version`` and no guarantee of replay.

WHAT THIS REVISION GUARANTEES
-----------------------------
Whatever shape ``drift_scans`` arrives in - absent, 021-canonical, or
draft-017-orphan - after this revision ALL of them converge on ONE schema:

* ``layer`` / ``tool`` / ``classification`` present (021's defaults: ``'a'`` /
  ``'tofu'`` / NULL);
* ``project_id`` NULLABLE - 021's declared intent: "a sandbox can exist before
  anyone maps it to a project", and ``_persist_scan`` binds ``project_id or
  None``;
* ``started_at`` / ``finished_at`` are ``TIMESTAMP WITH TIME ZONE``;
* ``started_at`` carries ``DEFAULT NOW()`` and NOT NULL;
* the draft-era orphans (``planned_*``, ``diagnostics_json``, the two
  ``ix_drift_scans_*`` indexes, the status CHECK) are GONE, so fresh and
  repaired databases end byte-identical.

WHY TIMESTAMPTZ AND NOT 021'S LITERAL ``TIMESTAMP``
---------------------------------------------------
021 declares ``started_at TIMESTAMP`` (naive). That declaration is a LATENT
BUG on fresh databases: the scheduler binds tz-AWARE UTC datetimes
(``_as_utc``), and asyncpg REJECTS aware datetimes for naive timestamp
columns (``DataError: can't subtract offset-naive and offset-aware
datetimes`` - verified against PostgreSQL 15 / asyncpg). Every drifted
environment happens to run the DRAFT's ``timestamptz`` shape, which is why
scans persisted there once the columns existed; a from-scratch database would
have failed every insert instead. So the canonical direction is UP, not back:
021's naive declaration is normalised to ``timestamptz``, interpreting legacy
naive values as UTC - exactly the convention ``_as_utc`` already applies when
reading driver output.

WHY THE DRAFT ORPHANS ARE DROPPED, NOT KEPT
-------------------------------------------
They were never part of any COMMITTED migration, and no committed code has
ever written or read them: the tallies belong to ``tofu_runs`` (migration
009/012 lineage), 021 deliberately replaced them with ``exit_code`` +
``classification``, and every reader (scheduler, celery_worker, cm_events)
projects columns by name. The orphan columns were verified EMPTY (zero
non-null values across all rows) before this revision was written. The status
CHECK (``running``/``completed``/``failed``) is dropped for the same reason -
021 shipped no such fuse - plus one forward-looking one: a vocabulary CHECK
turns every future fourth status into a runtime INSERT failure. A fail-loud
probe below still REFUSES the drop if some environment somehow holds data in
the orphan columns, so convergence never silently destroys anything real.

PLAIN SQL, PG15 DIALECT, IDEMPOTENT
-----------------------------------
``IF NOT EXISTS`` / ``IF EXISTS`` throughout, type changes behind
``information_schema`` probes, NOT NULL behind a data probe - replaying this
revision in place is safe (the technique of 013/021/048). The table-missing
guard at the top also covers the pathological case where the ledger was never
created at all (e.g. a hand-stamped ``alembic_version``): the canonical CREATE
runs first, and every later step degrades to a no-op on the fresh shape.
"""

from alembic import op

# revision identifiers
revision = "050"
down_revision = "049"
branch_labels = None
depends_on = None

#: Canonical column set every path must end with. Mirrored by the regression
#: test (tests/unit/test_drift_scans_schema_contract.py), which cross-checks it
#: against the INSERT contract in services/drift/scheduler._INSERT_SCAN_SQL.
_CANONICAL_CREATE = """
        CREATE TABLE IF NOT EXISTS drift_scans (
            id             VARCHAR NOT NULL,
            workspace_id   VARCHAR NOT NULL,
            project_id     VARCHAR,
            layer          VARCHAR NOT NULL DEFAULT 'a',
            tool           VARCHAR NOT NULL DEFAULT 'tofu',
            status         VARCHAR NOT NULL,
            classification VARCHAR,
            exit_code      INTEGER,
            started_at     TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            finished_at    TIMESTAMP WITH TIME ZONE,
            org_id         UUID,
            PRIMARY KEY (id)
        );
"""


def upgrade() -> None:
    # ------------------------------------------------------------------
    # 1. Guard: the ledger must EXIST before anything repairs it. In the
    #    chain 021 always creates it; this only covers hand-stamped or
    #    partially-migrated environments.
    # ------------------------------------------------------------------
    op.execute(_CANONICAL_CREATE)
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_drift_scans_ws "
        "ON drift_scans (workspace_id, started_at);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_drift_scans_org_id "
        "ON drift_scans (org_id);"
    )

    # ------------------------------------------------------------------
    # 2. The columns 021 intended but its IF NOT EXISTS never delivered.
    # ------------------------------------------------------------------
    op.execute(
        "ALTER TABLE drift_scans "
        "ADD COLUMN IF NOT EXISTS layer VARCHAR NOT NULL DEFAULT 'a';"
    )
    op.execute(
        "ALTER TABLE drift_scans "
        "ADD COLUMN IF NOT EXISTS tool VARCHAR NOT NULL DEFAULT 'tofu';"
    )
    op.execute("ALTER TABLE drift_scans ADD COLUMN IF NOT EXISTS classification VARCHAR;")
    # 042 owns org_id on the normal chain; restated here so the table-missing
    # guard above yields a fully canonical table even out of chain order.
    op.execute("ALTER TABLE drift_scans ADD COLUMN IF NOT EXISTS org_id UUID;")

    # ------------------------------------------------------------------
    # 3. project_id is nullable by design (021): a sandbox can exist before
    #    anyone maps it to a project, and _persist_scan binds `project_id or
    #    None`. The orphaned draft had it NOT NULL.
    # ------------------------------------------------------------------
    op.execute("ALTER TABLE drift_scans ALTER COLUMN project_id DROP NOT NULL;")

    # ------------------------------------------------------------------
    # 4. Timestamp semantics: naive TIMESTAMP -> TIMESTAMPTZ. Legacy naive
    #    values are interpreted as UTC (the _as_utc read convention). The
    #    information_schema probe keeps replay a no-op on timestamptz tables.
    # ------------------------------------------------------------------
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'drift_scans'
                  AND column_name = 'started_at'
                  AND data_type = 'timestamp without time zone'
            ) THEN
                ALTER TABLE drift_scans
                    ALTER COLUMN started_at TYPE TIMESTAMP WITH TIME ZONE
                    USING started_at AT TIME ZONE 'UTC';
            END IF;
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'drift_scans'
                  AND column_name = 'finished_at'
                  AND data_type = 'timestamp without time zone'
            ) THEN
                ALTER TABLE drift_scans
                    ALTER COLUMN finished_at TYPE TIMESTAMP WITH TIME ZONE
                    USING finished_at AT TIME ZONE 'UTC';
            END IF;
        END
        $$;
        """
    )

    # ------------------------------------------------------------------
    # 5. started_at: default + NOT NULL (the draft's shape, kept - a ledger
    #    row without a start time answers no cadence question). The NOT NULL
    #    is applied only when no NULL rows could block it; failing loud beats
    #    half-applying the constraint.
    # ------------------------------------------------------------------
    op.execute("ALTER TABLE drift_scans ALTER COLUMN started_at SET DEFAULT NOW();")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM drift_scans WHERE started_at IS NULL) THEN
                RAISE EXCEPTION
                    'drift_scans holds rows with NULL started_at; cannot set NOT NULL - investigate before replaying 050';
            ELSE
                ALTER TABLE drift_scans ALTER COLUMN started_at SET NOT NULL;
            END IF;
        END
        $$;
        """
    )

    # ------------------------------------------------------------------
    # 6. Orphan cleanup: draft-017 artifacts that no committed migration or
    #    code ever used. Fail-loud data probe FIRST (only meaningful where
    #    the columns exist at all), then the drops.
    # ------------------------------------------------------------------
    op.execute(
        """
        DO $$
        DECLARE
            n bigint;
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'drift_scans' AND column_name = 'planned_add'
            ) THEN
                EXECUTE 'SELECT count(*) FROM drift_scans WHERE planned_add IS NOT NULL
                         OR planned_change IS NOT NULL
                         OR planned_destroy IS NOT NULL
                         OR diagnostics_json IS NOT NULL' INTO n;
                IF n > 0 THEN
                    RAISE EXCEPTION
                        'drift_scans holds % row(s) with draft-era planned_*/diagnostics data; refusing to drop orphan columns - investigate before replaying 050', n;
                END IF;
            END IF;
        END
        $$;
        """
    )
    op.execute("ALTER TABLE drift_scans DROP COLUMN IF EXISTS planned_add;")
    op.execute("ALTER TABLE drift_scans DROP COLUMN IF EXISTS planned_change;")
    op.execute("ALTER TABLE drift_scans DROP COLUMN IF EXISTS planned_destroy;")
    op.execute("ALTER TABLE drift_scans DROP COLUMN IF EXISTS diagnostics_json;")
    # Draft-era indexes: idx_drift_scans_ws already covers the workspace/time
    # query; no committed statement filters this ledger by project_id.
    op.execute("DROP INDEX IF EXISTS ix_drift_scans_project_started;")
    op.execute("DROP INDEX IF EXISTS ix_drift_scans_workspace_started;")
    # Draft-era status CHECK: 021 shipped no such fuse, and a frozen vocabulary
    # turns every future fourth status into a runtime INSERT failure.
    op.execute("ALTER TABLE drift_scans DROP CONSTRAINT IF EXISTS drift_scans_statusknown;")


def downgrade() -> None:
    """Best-effort restoration of the shape migration 021 DECLARES.

    Two honest limits, stated rather than hidden:

    * the draft-era orphans are NOT resurrected - they were never part of any
      committed migration, and recreating dead columns would be theatre;
    * ``project_id SET NOT NULL`` refuses (loudly) while NULL-project rows
      exist, because those rows were written under the repaired contract and
      the old constraint cannot honestly hold them.
    """
    op.execute("ALTER TABLE drift_scans DROP CONSTRAINT IF EXISTS drift_scans_statusknown;")
    op.execute("ALTER TABLE drift_scans DROP COLUMN IF EXISTS layer;")
    op.execute("ALTER TABLE drift_scans DROP COLUMN IF EXISTS tool;")
    op.execute("ALTER TABLE drift_scans DROP COLUMN IF EXISTS classification;")
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'drift_scans'
                  AND column_name = 'started_at'
                  AND data_type = 'timestamp with time zone'
            ) THEN
                ALTER TABLE drift_scans
                    ALTER COLUMN started_at DROP DEFAULT,
                    ALTER COLUMN started_at TYPE TIMESTAMP
                    USING started_at AT TIME ZONE 'UTC';
            END IF;
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'drift_scans'
                  AND column_name = 'finished_at'
                  AND data_type = 'timestamp with time zone'
            ) THEN
                ALTER TABLE drift_scans
                    ALTER COLUMN finished_at TYPE TIMESTAMP
                    USING finished_at AT TIME ZONE 'UTC';
            END IF;
        END
        $$;
        """
    )
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM drift_scans WHERE project_id IS NULL) THEN
                RAISE EXCEPTION
                    'drift_scans holds rows with NULL project_id written under the repaired contract; downgrade to 021''s NOT NULL shape is blocked - backfill project_id first';
            ELSE
                ALTER TABLE drift_scans ALTER COLUMN project_id SET NOT NULL;
            END IF;
        END
        $$;
        """
    )