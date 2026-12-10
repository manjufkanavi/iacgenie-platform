# SPDX-License-Identifier: MPL-2.0
"""Chat alert channels (P5.5): Slack + Teams webhook columns on ``drift_alert_settings``.

Revision ID: 047

Revises: 046

WHY FOUR COLUMNS AND NOT TWO
----------------------------
F2.8 gave a workspace three ways to hear about drift - bell, email, signed
webhook - and P5.5 extends that CLOSED vocabulary with the two places operations
actually sit: a Slack channel and a Microsoft Teams channel. Neither is a new
delivery mechanism (both are an HTTPS POST to an incoming-webhook URL), so what
changes here is the POLICY ROW, not the transport:

* ``slack_webhook_url`` / ``teams_webhook_url`` (TEXT, NULLABLE) - the endpoint.
  NULL means "never configured", which is a fact the dispatcher records as a
  ``skipped`` delivery rather than discovering at 3am.
* ``slack_enabled`` / ``teams_enabled`` (BOOLEAN, NOT NULL, DEFAULT FALSE) - the
  operator's INTENT, mirroring ``webhook_enabled``/``email_enabled``. Intent and
  configuration are separately stored on purpose: muting Slack for a weekend must
  not destroy the URL somebody pasted twenty minutes of setup into, and a channel
  that is ON with no URL is a misconfiguration worth reporting distinctly from one
  that is OFF. The conservative default holds - nothing LEAVES the building until
  somebody opts in.

TEXT rather than VARCHAR: the generic webhook column predates this pair and uses
VARCHAR; incoming-webhook URLs are long, opaque and never indexed or compared, so
there is no reason to inherit an arbitrary width. Nullable so that "unset" is
NULL and not an empty string that a downstream ``bool()`` would have to guess at.

NO PER-CHANNEL COOLDOWN COLUMNS - DELIBERATE
---------------------------------------------
The card contemplated "any cooldown prefs"; adding ``slack_cooldown_minutes``
would CONTRADICT the requirement that the new channels honour severity floors and
cooldowns IDENTICALLY to the existing ones. Today's cooldown is ONE window per
workspace measured against ``MAX(created_at) WHERE status='sent'`` across every
channel (migration 039, ``_last_successful_delivery``): an alert that went out is
an alert that was heard, wherever it went. Splitting the clock per destination
would turn "did we tell anyone?" into "did we tell each place?", which is a
different product decision and deserves its own card.

SOFT LINKS AGAIN
----------------
Columns on an existing table: no foreign keys, no constraints, no backfill -
every existing row simply gains NULL/false, which IS the safe posture.

SHADE follows 039/042: plain idempotent SQL for PostgreSQL 15
(``ADD COLUMN IF NOT EXISTS`` / ``DROP COLUMN IF EXISTS``) so the revision
replays harmlessly, and a downgrade that removes exactly what the upgrade added.

NUMBERING NOTE (recomputed at authoring time, as WORKSPACE-CONVENTIONS.md demands)
----------------------------------------------------------------------------------
``.venv/bin/python -m alembic heads`` reported ``046`` (scim_provisioning, P5.4)
as the SOLE head and ``ls migrations/versions`` topped out at
``046_scim_provisioning.py``, so this revision takes ``047`` and chains onto
``046``. Alembic walks LINKS, not numerals - whoever lands next relinks.
"""

from alembic import op

# revision identifiers
revision = "047"
# Chains onto the TIP PRESENT ON THE TREE when this was authored: 046
# (scim_provisioning, P5.4). Verified against `.venv/bin/python -m alembic heads`
# rather than assumed - alembic links by ID, never by filename order.
down_revision = "046"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Slack + Teams destinations. Added as PAIRS (intent + endpoint) so the
    # dispatcher can distinguish "off", "on but unconfigured" and "live" - the
    # three states the delivery ledger is supposed to tell apart.
    op.execute("ALTER TABLE drift_alert_settings ADD COLUMN IF NOT EXISTS slack_enabled BOOLEAN NOT NULL DEFAULT FALSE;")
    op.execute("ALTER TABLE drift_alert_settings ADD COLUMN IF NOT EXISTS slack_webhook_url TEXT;")
    op.execute("ALTER TABLE drift_alert_settings ADD COLUMN IF NOT EXISTS teams_enabled BOOLEAN NOT NULL DEFAULT FALSE;")
    op.execute("ALTER TABLE drift_alert_settings ADD COLUMN IF NOT EXISTS teams_webhook_url TEXT;")


def downgrade() -> None:
    # Exact inverse: dropping the columns discards every chat endpoint an
    # operator configured, which is the same irreversible loss 039's rollback
    # documented for email/webhook. Nothing else in the table is disturbed.
    op.execute("ALTER TABLE drift_alert_settings DROP COLUMN IF EXISTS teams_webhook_url;")
    op.execute("ALTER TABLE drift_alert_settings DROP COLUMN IF EXISTS teams_enabled;")
    op.execute("ALTER TABLE drift_alert_settings DROP COLUMN IF EXISTS slack_webhook_url;")
    op.execute("ALTER TABLE drift_alert_settings DROP COLUMN IF EXISTS slack_enabled;")
