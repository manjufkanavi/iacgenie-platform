# SPDX-License-Identifier: MPL-2.0
"""Link bell notifications to the proposal that rang them (kanban T4).

Revision ID: 056

Revises: 055

WHY THIS EXISTS
---------------
Migration 039 made ``notifications.kind`` a VOCABULARY ("'drift_alert' today")
precisely so future producers reuse the same table and the same bell instead of
growing a second unread counter. The remediation lane is its first producer
outside drift detection: ``POST /api/remediation/proposals`` rings the project's
owners/admins with ``kind='proposal_created'``, ``severity='info'`` once the
draft is queued. That row must name the proposal it announces, and
``notifications`` had no column to carry it - ``drift_event_id`` links the
TRIGGER, not the RECEIPT. This revision adds the single additive link:
``proposal_id VARCHAR NULL``.

NULLABLE ON PURPOSE: every pre-056 row (all ``drift_alert``s ever written) has
no proposal, and a proposal commissioned without a drift event still owes the
bell nothing extra - an absent link is the honest value, never an empty-string
lie. Additive and nullable, so every existing reader/writer is untouched and a
replay converges (``IF NOT EXISTS``, the 042/051 spelling).

NUMBERING NOTE: 056 is the next FREE integer above the highest committed
revision in ``migrations/versions/`` at authoring time - the chain (sole head =
055) was verified against the tree via ``alembic heads`` immediately before
landing, NOT assumed. If another card lands above 055 first, whoever lands next
relinks ``down_revision`` per house convention (alembic walks LINKS, not
integers).
"""

from alembic import op

# revision identifiers
revision = "056"
down_revision = "055"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ------------------------------------------------------------------
    # One additive column, replay-safe on its own (042/051 spelling).
    # VARCHAR unbounded like every other id column on this table (039);
    # no index: the feed reads per USER, nothing queries per proposal yet.
    # ------------------------------------------------------------------
    op.execute("ALTER TABLE notifications ADD COLUMN IF NOT EXISTS proposal_id VARCHAR;")


def downgrade() -> None:
    op.execute("ALTER TABLE notifications DROP COLUMN IF EXISTS proposal_id;")
