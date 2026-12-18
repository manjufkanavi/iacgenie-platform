# SPDX-License-Identifier: MPL-2.0
"""Drift-event waiver expiry + targeted remediation lineage (kanban t_c9124b1c).

Revision ID: 058

Revises: 057

WHY THESE COLUMNS EXIST
-----------------------
Two operator promises the drift lane could not keep before now:

* ``drift_events.waiver_expires_at`` TIMESTAMPTZ - when a WAIVER stops
  protecting its event. NULL means "waived without expiry": a deliberate
  indefinite mute, read at API time by the effective-status derivation (an
  expired waiver resurfaces as ``open`` with no cron required). The status
  vocabulary itself needs NO schema change: ``drift_events.status`` has carried
  no CHECK constraint since migration 034, so the new ``'waived'`` /
  ``'dismissed'`` words are API-edge decisions, exactly like ``accepted``.
* ``cm_runs.target_host`` VARCHAR - the single host a targeted remediate
  converge must limit itself to; NULL = whole inventory (the pre-existing
  behaviour of every run this table ever held).
* ``cm_runs.source_event_id`` VARCHAR - audit lineage: the drift event that
  triggered this remediate run. Soft reference by design (house style from
  migrations 021/023): joins are analytical, never policed by the DB.

SHAPE follows 037/057: plain SQL for PostgreSQL 15 with ``ADD COLUMN IF NOT
EXISTS`` on every column (replay-safe on its own) and ``DROP COLUMN IF EXISTS``
on downgrade, so the revision is fully reversible.
"""

from alembic import op

# revision identifiers
revision = "058"
down_revision = "057"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Nullable on purpose: NULL is a MEANINGFUL state here - either "waived
    # without expiry" (deliberate indefinite mute) or "not waived at all".
    op.execute(
        "ALTER TABLE drift_events ADD COLUMN IF NOT EXISTS waiver_expires_at TIMESTAMPTZ;"
    )

    # NULL = the whole inventory. A targeted remediate names ONE host; every
    # pre-existing run keeps converging everything it always converged.
    op.execute("ALTER TABLE cm_runs ADD COLUMN IF NOT EXISTS target_host VARCHAR;")

    # The drift event behind a remediate run (NULL for hand-pushed runs).
    # Lineage for the audit trail, not a foreign key - see module docstring.
    op.execute("ALTER TABLE cm_runs ADD COLUMN IF NOT EXISTS source_event_id VARCHAR;")


def downgrade() -> None:
    # Fully reversible: dropping the columns discards waiver expiries and
    # remediation lineage, which is inherent to reverting this card.
    op.execute("ALTER TABLE drift_events DROP COLUMN IF EXISTS waiver_expires_at")
    op.execute("ALTER TABLE cm_runs DROP COLUMN IF EXISTS target_host")
    op.execute("ALTER TABLE cm_runs DROP COLUMN IF EXISTS source_event_id")
