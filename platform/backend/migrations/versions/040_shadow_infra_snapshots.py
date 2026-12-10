# SPDX-License-Identifier: MPL-2.0
"""``shadow_infra_snapshots``: the audit trail for Layer-B AWS Config pulls (F2.9).

Revision ID: 040

Revises: 039

WHY THIS TABLE EXISTS
---------------------
Layers A and B answer DIFFERENT questions. Layer A (:mod:`services.drift.scheduler`)
asks *"did anything I declared change?"*; Layer B asks *"does anything exist that
I never declared?"*. The second question can only be answered against a COMPLETE
inventory, and an inventory is a SNAPSHOT: it is true of one moment and silently
wrong an hour later. Writing findings without recording the snapshot that produced
them would leave two unanswerable questions hanging over the drift inbox -
"when did we last look?" and "why did this resource stop showing up?".

So every pull records one row here: how much AWS reported, how much correlated
against ``state_addresses`` (migration 036), how much was therefore SHADOW, and
whether the scan completed. Counts rather than payloads - the resources
themselves land in ``drift_events`` (034) where triage already reads them, and a
multi-megabyte configuration dump in an analytics table is a liability nobody
queries.

WHAT EACH COLUMN IS FOR
-----------------------
* ``total_resources`` / ``matched_resources`` / ``shadow_resources`` - the
  arithmetic an operator sanity-checks at a glance. ``shadow > total`` is
  impossible; ``matched + shadow != total`` means the correlation degraded, which
  is exactly the kind of thing that must stay visible instead of being averaged
  away. NULLABLE because a scan that died mid-pagination knows neither number.
* ``status`` - the closed vocabulary ``{'running','completed','failed'}``. A row
  is inserted BEFORE the first API call and updated afterwards, so a crash leaves
  a ``running`` row behind: an abandoned scan is information (someone pressed the
  button and the worker vanished), not a mystery. Spelled out here rather than
  enforced with a CHECK because 034/036 established that vocabularies live in
  documentation for this family of tables.
* ``error_detail`` - TEXT holding WHY a scan failed, without failing the whole
  feature. Absence of credentials, a throttled paginator and a missing table are
  three different conversations with an operator and all three deserve a row.
* ``scan_started_at`` / ``scan_finished_at`` - TIMESTAMPS, naive-UTC by house
  convention. Finished stays NULL while a scan runs, which doubles as the liveness
  signal for the ``running`` rows above.

SOFT LINKS, AGAIN
-----------------
No foreign key to ``projects`` (whose id ``project_id`` echoes) and none to
``drift_events`` although the two are read together constantly. Same documented
reasons as 021/023/034/036/038/039: joins here are ANALYTICAL, rows are written by
a worker that must never fail because of referential policing, and a snapshot of
March 1st stays meaningful after the events it counted have been triaged away.
``project_id`` is nullable on purpose - a workspace can be scanned before anyone
attributes it to a project, and inventing an empty-string sentinel would make
"unattributed" unmatchable.

SHADE follows 034/036/039: plain SQL for PostgreSQL 15, ``CREATE TABLE IF NOT
EXISTS`` so the revision replays harmlessly, ``IF NOT EXISTS`` indexes,
application-generated VARCHAR ids, TIMESTAMP moments, TEXT for free-form detail.

NUMBERING NOTE (verified at implementation time, as WORKSPACE-CONVENTIONS.md demands)
------------------------------------------------------------------------------------
``git ls-files migrations/versions`` showed ``039_drift_notifications`` (F2.8) as
the highest COMMITTED revision, and walking every ``down_revision`` link confirmed
it is the single graph head - so this card takes the next free numeral, ``040``,
and chains onto it. As always ALEMBIC WALKS LINKS, NOT NUMERALS: whoever lands
last relinks - if a parallel workstream stacks above ``039`` before this merges,
re-point ``down_revision`` at whatever head actually replaces it rather than
forking the graph beside it.
"""

from alembic import op

# revision identifiers
revision = "040"
# Chains onto the TIP PRESENT ON THE TREE when this was authored: 039
# (drift_notifications, F2.8). Verified against `git ls-files migrations/versions`
# and by walking the down_revision links, not assumed - alembic links by ID, never
# by filename order (WORKSPACE-CONVENTIONS.md). Whoever lands after us relinks.
down_revision = "039"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ------------------------------------------------------------------
    # shadow_infra_snapshots - one row per Layer-B inventory pull (F2.9)
    # --------------------------------------------------------------
    # Appended, never rewritten: a snapshot is a claim about what AWS reported at
    # one moment, and rewriting it would erase the difference between "the estate
    # shrank" and "our scan broke halfway". The ONLY columns a later write touches
    # are the completion trio (finished_at, status, error_detail) plus the counters
    # that were unknown while the scan ran.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS shadow_infra_snapshots (
            id                 VARCHAR NOT NULL,
            workspace_id       VARCHAR NOT NULL,
            project_id         VARCHAR,
            scan_started_at    TIMESTAMP NOT NULL,
            scan_finished_at   TIMESTAMP,
            total_resources    INTEGER,
            matched_resources  INTEGER,
            shadow_resources   INTEGER,
            status             VARCHAR NOT NULL DEFAULT 'running',
            error_detail       TEXT,
            created_at         TIMESTAMP NOT NULL,
            updated_at         TIMESTAMP NOT NULL,
            PRIMARY KEY (id)
        );
        """
    )

    # The trending read: "how has this sandbox's shadow count moved?", newest
    # first. Leads with workspace_id and orders by START time (not insert time) so
    # a retried scan still charts chronologically.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_shadow_snapshots_ws_started "
        "ON shadow_infra_snapshots (workspace_id, scan_started_at DESC);"
    )

    # The operational read: "which scans are stuck in 'running', which failed
    # overnight?" - the query an operator runs when the inbox suddenly goes quiet.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_shadow_snapshots_status "
        "ON shadow_infra_snapshots (status, scan_started_at DESC);"
    )


def downgrade() -> None:
    # Discards the scan HISTORY - and with it the only record of when Layer B last
    # looked and what it saw. Findings already promoted into ``drift_events``
    # (034) SURVIVE, so triage continues; what is lost is the ability to explain
    # the trend line. Indexes are dropped explicitly for readability even though
    # the table drop would take them along (ordering mirrors 021/034/039).
    op.execute("DROP INDEX IF EXISTS ix_shadow_snapshots_status;")
    op.execute("DROP INDEX IF EXISTS ix_shadow_snapshots_ws_started;")
    op.execute("DROP TABLE IF EXISTS shadow_infra_snapshots;")
