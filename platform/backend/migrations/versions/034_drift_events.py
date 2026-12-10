# SPDX-License-Identifier: MPL-2.0
"""Normalized drift events: what a probe MEANT, not merely what it reported
(EVOLUTION-PLAN F2.5).

Revision ID: 034

Revises: 033

WHY THIS TABLE EXISTS ON TOP OF ``drift_scans``
-----------------------------------------------
Migration 021 said it outright: ``drift_scans`` is "flat and tool-shaped on
purpose - this is what the runner REPORTED, not yet what it MEANT". A row there
answers *did this sandbox change?* (exit code 2, yes/no). It cannot answer the
three questions an operator actually asks: WHICH resource changed, WHICH
attribute moved, and HOW MUCH it matters. Turning a verdict into something a
human (or the guarded remediation loop) can act on is F2.5's job - the card that
finally lands that normalization.

``drift_events`` is therefore CHILD-SHAPED, not replacement-shaped: one row per
RESOURCE affected by one scan, hanging off the scan that observed it via
``scan_id``. The raw ledger stays authoritative and untouched - dropping this
table loses the interpretation, never the observation.

WHAT MAKES AN EVENT ROW HONEST
------------------------------
* ``resource_address`` is NULLABLE. Text plan output is sometimes unparsable
  (provider quirks, truncated tails), and a scan that came back
  ``drift_detected`` must never be silently LOSSY: the producer writes ONE
  AGGREGATE EVENT with a NULL address rather than emitting nothing. Absent
  address means "we know something differed here, we could not say what".
* ``attribute_diff`` is TEXT holding a JSON array
  (``[{"attribute", "before", "after"}]``) and is NULL when the plan text did
  not yield attributes. Raw strings, no type inference: a plan prints
  ``"80"`` vs ``80`` depending on the attribute type, and guessing a coercion
  would fabricate precision the tool never offered. JSON-plan enrichment
  (``tofu show -json``) is a follow-up; the column already fits it.
* ``severity`` is a HEURISTIC (``low|medium|high|critical``), derived from the
  action plus how many attributes moved - see
  :func:`services.drift.events.severity_for_action`. It ranks attention; it is
  not a measurement, and nothing here pretends otherwise.
* ``status`` opens at ``'open'`` and travels a CLOSED vocabulary
  (``open|acknowledged|snoozed|resolved``). Acknowledge/snooze/resolve are
  OPERATOR facts stamped with who and when, so a triaged event explains itself
  months later instead of merely looking old.
* ``detected_at`` is COPIED from the parent scan's ``finished_at`` rather than
  minted at insert time: the event happened when the probe finished, however
  late the normalizer ran (a retried scan must not age its own findings).
* ``source`` defaults to ``'tofu'`` because Layer A is the only producer today;
  the column exists so F2.7 (AWS Config) and F2.9 (configuration management)
  can contribute events without a migration or a second table.

SOFT LINKS, TWICE OVER
---------------------------
Neither ``scan_id`` here nor ``drift_event_id`` over in ``remediation_proposals``
(migration 023) carries a FOREIGN KEY - deliberately, and for the reasons 023
already documents: joins are analytical, rows are appended by a worker that must
never fail because of referential policing, and the house style (013/016/017/
019/022) keeps ids as application-generated VARCHAR hex so a soft join is the
native grain. What F2.5 CLOSES is the dangling-reference complaint in 023: the
ids remediation proposals cite now RESOLVE against a real table.

SHAPE follows 021/023: plain SQL for PostgreSQL 15, ``CREATE TABLE IF NOT
EXISTS`` so the revision replays harmlessly, ``IF NOT EXISTS`` indexes. VARCHAR
ids, TIMESTAMP moments, TEXT for JSON payloads.

NUMBERING NOTE (why this is 034 and not the 032 the F2.5 plan sketched)
-----------------------------------------------------------------------
Alembic walks LINKS, not integers, and the plan for this card was written when
``031_rollback_artifacts`` was the tip of the committed chain. During authoring
TWO parallel workstreams landed above it in this checkout (``032_import_sessions``
and ``033_import_artifacts``, both F6.x), so neither ``032`` nor ``033`` was free;
claiming a numeral twice - or forking the graph beside somebody else's head -
breaks ``alembic upgrade head`` for EVERY checkout sharing the tree. This
revision therefore takes the next free numeral and chains onto the tip that was
actually on the tree, exactly as WORKSPACE-CONVENTIONS.md prescribes.

WHOEVER LANDS LAST RELINKS: if either neighbour is renumbered or withdrawn
before merge, re-point ``down_revision`` at whatever head replaces it. Links,
not numerals - and ``tests/unit/test_drift_migration_chain.py`` fails loudly if
this file ever chains onto a revision that does not exist.
"""

from alembic import op

# revision identifiers
revision = "034"
# Chains onto the TIP PRESENT ON THE TREE when this was authored. Planning saw
# 031; 032_import_sessions and 033_import_artifacts landed above it meanwhile,
# so both 032 and 033 were taken. Claiming a numeral another revision already
# holds - or branching beside somebody's head - would fork the chain; the numeral
# moves instead, because alembic links by ID, never by filename order. See the
# NUMBERING NOTE in the module docstring.
down_revision = "033"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ------------------------------------------------------------------
    # drift_events - normalized, per-resource findings (F2.5)
    # --------------------------------------------------------------
    # One row per RESOURCE a single scan attributed drift to (plus the
    # aggregate fallback when the plan text yielded nothing attributable).
    # Column order mirrors the INSERT in services/drift/events.record_events_for_scan
    # followed by the triage UPDATEs in routers/drift.py, so a reader can
    # follow a row's life without hopping between files.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS drift_events (
            id               VARCHAR NOT NULL,
            workspace_id     VARCHAR NOT NULL,
            project_id       VARCHAR,
            source           VARCHAR NOT NULL DEFAULT 'tofu',
            scan_id          VARCHAR,
            resource_address VARCHAR,
            action           VARCHAR,
            attribute_diff   TEXT,
            severity         VARCHAR NOT NULL DEFAULT 'medium',
            status           VARCHAR NOT NULL DEFAULT 'open',
            detected_at      TIMESTAMP,
            created_at       TIMESTAMP NOT NULL,
            updated_at       TIMESTAMP NOT NULL,
            acknowledged_by  VARCHAR,
            acknowledged_at  TIMESTAMP,
            snoozed_until    TIMESTAMP,
            resolved_by      VARCHAR,
            resolved_at      TIMESTAMP,
            resolution_note  TEXT,
            PRIMARY KEY (id)
        );
        """
    )

    # The dashboard read: "what has drifted in THIS sandbox, newest first".
    # Leads with workspace_id and orders by DETECTED time (not insert time) so a
    # backlog drained by a slow normalizer still pages chronologically.
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_drift_events_ws "
        "ON drift_events (workspace_id, detected_at);"
    )

    # The triage read: "everything open for this project". Project and status
    # arrive together far more often than either alone, hence the composite.
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_drift_events_proj_status "
        "ON drift_events (project_id, status);"
    )

    # The lineage read: "which events did THIS scan produce?" - also the dedupe
    # guard the producer runs before writing (a retried scan must not double up
    # findings), so it earns an index of its own rather than a seq scan.
    op.execute("CREATE INDEX IF NOT EXISTS idx_drift_events_scan ON drift_events (scan_id);")


def downgrade() -> None:
    # Irreversible by nature: reverting discards every normalized finding and
    # with it every acknowledgement, snooze and resolution attached to them.
    # The underlying drift_scans ledger SURVIVES (migration 021 owns it), so the
    # observations can always be re-normalized by a later scan. Indexes are
    # dropped explicitly for readability even though the table drop would take
    # them along (ordering mirrors migrations 021/023).
    op.execute("DROP INDEX IF EXISTS idx_drift_events_scan;")
    op.execute("DROP INDEX IF EXISTS idx_drift_events_proj_status;")
    op.execute("DROP INDEX IF EXISTS idx_drift_events_ws;")
    op.execute("DROP TABLE IF EXISTS drift_events;")
