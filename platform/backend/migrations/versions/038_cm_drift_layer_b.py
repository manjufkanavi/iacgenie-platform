# SPDX-License-Identifier: MPL-2.0
"""Configuration-management drift (Layer B): advisory flag, source index, fact snapshots (F2.7).

Revision ID: 038

Revises: 037

WHY THIS REVISION EXISTS
------------------------
Migration 034 created ``drift_events.source`` explicitly so producers OTHER than
the OpenTofu sandbox sweeper could contribute rows without a second table, and
migration 021 gave ``drift_scans`` its ``layer`` + ``tool`` columns for exactly
the same expansion. F2.7 is that expansion arriving: per-tool adapters turn
configuration-management VERIFY output (ansible ``--check --diff``, chef InSpec
reports / why-run client logs, puppet ``bolt show --noop`` + PuppetDB fact
deltas) into the SAME normalized event rows, tagged ``source`` in
``{'chef','puppet','ansible'}`` and ledgers as ``layer = 'b'``.

Only TWO things had to change underneath, and both are additive.

``advisory_only`` - WHAT A SIMULATED RUN IS WORTH
-------------------------------------------------
Layer A's plan output is a proof: OpenTofu compared refreshed state against the
code and printed what differs. Several Layer-B signals are NOT proofs. A chef
client in why-run mode announces what it WOULD do; nothing was measured against
a real system, and Chef's own documentation is careful to say the same. Folding
that announcement into the same undifferentiated queue as a proven divergence
would train operators to distrust the inbox, so the column distinguishes
"EVIDENCE" (FALSE, the default, every Layer-A row) from "SIMULATION" (TRUE).
NOT NULL DEFAULT FALSE rather than nullable: a NULL boolean would force every
reader to decide whether "unknown" meant "advised" or "proved", and the honest
answer for a pre-037 row is simply FALSE.

``idx_drift_events_source`` - THE READ LAYER B CREATES
------------------------------------------------------
Until now the table had exactly one producer, so filtering by ``source`` was
pointless work. With four, the dashboard's first question becomes "show me the
CONFIGURATION-MANAGEMENT drift", ordered newest first - which is precisely
``WHERE source IN (...) ORDER BY detected_at DESC`` and which would otherwise
seq-scan an ever-growing findings table. Leading column is ``source`` so the
index also serves the equality filter alone.

``cm_fact_snapshots`` - OPT-IN CONFIGURATION MEMORY
---------------------------------------------------
Fact drift ("the package version changed on forty nodes overnight") is invisible
to a noop run: the run reports what WOULD change given the facts it sees, never
how those facts moved. Detecting that requires remembering yesterday's facts.
One row per capture - append-only, keyed by ``(binding_id, captured_at)`` - is
the cheapest memory that works: the newest snapshot is the baseline the next
capture diffs against, and the older ones stay as the history that explains why
a value started drifting. Facts are JSONB because they are a heterogeneous bag
read wholesale, not queried field by field.

SOFT LINKS, THIRD TIME OVER
---------------------------
No foreign key to ``cm_bindings`` (whose ids ``binding_id`` echoes), none to
``projects``, none to ``drift_events``. Same reasons 017/021/023/034 already
document: joins here are ANALYTICAL, rows are appended by a worker that must
never fail because of referential policing, and a snapshot remains meaningful
even after the binding it described has been deleted - the drift story of a
retired fleet is still the drift story.

SHAPE follows 017/034: plain SQL for PostgreSQL 15, ``ADD COLUMN IF NOT
EXISTS`` / ``CREATE TABLE IF NOT EXISTS`` / ``IF NOT EXISTS`` indexes so the
revision replays harmlessly, application-generated VARCHAR ids, TIMESTAMP
moments, JSONB for structured payloads.

NUMBERING NOTE (verified at implementation time, as WORKSPACE-CONVENTIONS.md demands)
------------------------------------------------------------------------------------
Planning saw ``036_state_addresses`` as the tip of the committed chain and
sketched ``037`` for this card. By the time it was WRITTEN, a parallel
workstream had committed ``037_repo_adoption`` (F6.5) on top of ``036``, so
``037`` was no longer free: claiming it twice - or forking the graph beside
somebody else's head - breaks ``alembic upgrade head`` for EVERY checkout
sharing the tree. This revision therefore takes the next free numeral above the
highest COMMITTED one (``038``) and chains onto the head that is actually there
(``037``). Alembic walks LINKS, not numerals: whoever lands last relinks - if a
parallel workstream stacks above this one, or withdraws 037 before merge,
re-point ``down_revision`` at whatever head actually replaces it.
"""

from alembic import op

# revision identifiers
revision = "038"
# Chains onto the TIP PRESENT ON THE TREE when this was authored: 037
# (repo_adoption) committed above 036 while this card was being written, so the
# numeral moved instead of colliding. Alembic links by ID, never by filename
# order - see the NUMBERING NOTE in the module docstring.
down_revision = "037"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ------------------------------------------------------------------
    # drift_events.advisory_only - EVIDENCE versus SIMULATION
    # --------------------------------------------------------------
    # FALSE for every Layer-A row (a tofu plan is a proof) and for puppet/
    # ansible observations, which compare real systems; TRUE only for the chef
    # why-run announcements, where the tool simulated rather than measured.
    # Backfilled implicitly by the DEFAULT: existing rows read FALSE.
    op.execute(
        "ALTER TABLE drift_events "
        "ADD COLUMN IF NOT EXISTS advisory_only BOOLEAN NOT NULL DEFAULT FALSE;"
    )

    # The Layer-B read: "configuration-management drift, newest first". Leads
    # with source so the equality filter alone is covered too.
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_drift_events_source "
        "ON drift_events (source, detected_at);"
    )

    # ------------------------------------------------------------------
    # cm_fact_snapshots - remembered configuration, one capture per row
    # ------------------------------------------------------------------
    # Append-only: a newer capture never rewrites an older one, so "when did
    # this value start drifting?" stays answerable. ``facts`` defaults to '{}'
    # rather than NULL so readers never branch on "missing facts" versus "empty
    # facts" (same posture as cm_bindings.inventory/config in 017).
    op.execute("""
        CREATE TABLE IF NOT EXISTS cm_fact_snapshots (
            id          VARCHAR(64) PRIMARY KEY,
            project_id  VARCHAR(64) NOT NULL,
            binding_id  VARCHAR(64) NOT NULL,
            cm_type     VARCHAR(16) NOT NULL,
            facts       JSONB NOT NULL DEFAULT '{}'::jsonb,
            captured_at TIMESTAMP NOT NULL,
            created_at  TIMESTAMP NOT NULL DEFAULT now()
        )
    """)

    # The only read this table has: "the newest snapshot for this binding"
    # (composite so the planner walks the index instead of sorting the table).
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_cm_fact_snapshots_binding "
        "ON cm_fact_snapshots (binding_id, captured_at)"
    )


def downgrade() -> None:
    # Reverse order. Dropping the column erases the evidence/simulation
    # distinction along with every Layer-B event's advisory flag; the events
    # themselves survive (they are Layer A/B facts either way), and so does the
    # drift ledger. Snapshot history is discarded irreversibly - it is a cache
    # of the managed fleet's own facts, regenerable by capturing anew.
    op.execute("DROP INDEX IF EXISTS ix_cm_fact_snapshots_binding;")
    op.execute("DROP TABLE IF EXISTS cm_fact_snapshots;")
    op.execute("DROP INDEX IF EXISTS idx_drift_events_source;")
    op.execute("ALTER TABLE drift_events DROP COLUMN IF EXISTS advisory_only;")
