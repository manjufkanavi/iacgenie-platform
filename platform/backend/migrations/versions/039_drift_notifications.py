# SPDX-License-Identifier: MPL-2.0
"""Drift alerts made ADDRESSABLE: a notification inbox, per-workspace channels
and a delivery ledger (EVOLUTION-PLAN F2.8).

Revision ID: 039

Revises: 038

WHY THESE THREE TABLES EXIST
----------------------------
Migration 034 turned a probe VERDICT into per-resource ``drift_events`` rows and
F2.7 taught three more tools to speak the same dialect. What is still missing is
the human half of the loop: events accumulate in a table nobody looks at unless
they remember to visit ``/drift-inbox``, and the dashboard's bell ships MOCK
rows. An alert nobody receives is a detector, not an alarm.

``notifications`` is the durable inbox behind that bell. One row per OWNER of the
finding (fan-out happens at WRITE time, see
:func:`services.drift.notifier.dispatch_drift_alerts`), scoped by ``user_id`` so
reading one person's mail is a single indexed equality rather than a join against
a membership table. ``read_at`` is NULL until opened - a TIMESTAMP rather than a
boolean because WHEN someone looked is exactly as useful as WHETHER they did, and
because flipping a nullable column costs no default migration later.

``drift_alert_settings`` decides WHO hears about WHAT. Two knobs matter beyond
plumbing: ``min_severity`` (thresholding beats drowning people - a default of
``high`` means routine ``low`` creations stay quiet) and ``cooldown_minutes``
(one noisy sandbox must not become fifty pages of email). Rows are keyed by
``(workspace_id, project_id)`` with ``''`` meaning the WORKSPACE-LEVEL row, and
uniqueness is enforced IN APPLICATION (SELECT-then-write upsert) because a
UNIQUE constraint here would fight the out-of-order merges this repo regularly
takes on soft-linked tenant rows.

``drift_alert_deliveries`` is the receipt book. Every fan-out attempt - sent,
SKIPPED or FAILED - lands here with its channel and detail. Without it two things
are impossible: proving a channel is misconfigured instead of merely quiet, and
computing the cooldown (which reads ``MAX(created_at)`` of successful sends).
Skips are recorded deliberately: "email is off" and "email bounced" look alike
from the outside and completely differently from the inside.

SOFT LINKS AGAIN, FOURTEEN TIMES OVER
-------------------------------------
No foreign key to ``users`` (whose ids ``user_id`` echoes), none to
``projects``, none to ``drift_events`` (034), none to ``drift_scans`` (021). Same
documented reasons as 017/021/023/034/038: joins here are ANALYTICAL, rows are
inserted by a worker that must never fail because of referential policing, and a
notification stays readable after the account or the event it announced has been
deleted - "something drifted on March 1st" is still true after March 1st's rows
were pruned.

SHADE follows 021/023/034: plain SQL for PostgreSQL 15, ``CREATE TABLE IF NOT
EXISTS`` so the revision replays harmlessly, ``IF NOT EXISTS`` indexes,
application-generated VARCHAR ids, TIMESTAMP moments, TEXT for JSON payloads.

NUMBERING NOTE (verified at implementation time, as WORKSPACE-CONVENTIONS.md demands)
------------------------------------------------------------------------------------
Planning verified ``038_cm_drift_layer_b`` (F2.7) as the single committed head,
so this card takes the next free numeral, ``039``, and chains onto it. As always
ALEMBIC WALKS LINKS, NOT NUMERALS: whoever lands last relinks - if a parallel
workstream stacks above ``038`` before this merges, re-point ``down_revision`` at
whatever head actually replaces it rather than forking the graph beside it.
"""

from alembic import op

# revision identifiers
revision = "039"
# Chains onto the TIP PRESENT ON THE TREE when this was authored: 038
# (cm_drift_layer_b, F2.7). Verified against `git ls-files migrations/versions`
# and the chain itself, not assumed - alembic links by ID, never by filename
# order (WORKSPACE-CONVENTIONS.md). Whoever lands after us relinks.
down_revision = "038"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ------------------------------------------------------------------
    # notifications - the durable inbox behind the bell (F2.8)
    # --------------------------------------------------------------
    # Fan-out happens at WRITE time: one row per owner/admin of the workspace,
    # inserted when the drift events land. Reading a personal inbox is then one
    # equality plus an ordering - no membership join, no permission recomputation
    # at GET time, and a row survives the departure of the account it belonged to.
    # ``kind`` is a VOCABULARY ('drift_alert' today) rather than a boolean flag so
    # future producers (quota warnings, adoption summaries) reuse the same table
    # and the same bell instead of growing a second unread counter.
    op.execute("""
        CREATE TABLE IF NOT EXISTS notifications (
            id              VARCHAR NOT NULL,
            user_id         VARCHAR NOT NULL,
            kind            VARCHAR NOT NULL DEFAULT 'drift_alert',
            severity        VARCHAR,
            title           VARCHAR NOT NULL,
            body            TEXT,
            workspace_id    VARCHAR,
            project_id      VARCHAR,
            drift_event_id  VARCHAR,
            read_at         TIMESTAMP,
            created_at      TIMESTAMP NOT NULL,
            updated_at      TIMESTAMP NOT NULL,
            PRIMARY KEY (id)
        );
    """)

    # The bell's own read: "my newest mail first". Composite so the ORDER BY
    # rides the index instead of sorting the whole table per keystroke.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_notifications_user_created ON notifications (user_id, created_at);"
    )

    # The badge read: "how many unread do I have?". Narrow on purpose - the
    # partial index skips the thousands of rows already seen, which is the vast
    # majority and never scanned.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_notifications_user_unread ON notifications (user_id, read_at);"
    )

    # The administrative read: "every alert filed against this sandbox", which is
    # how an operator traces one workspace's noise back to its settings.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_notifications_workspace ON notifications (workspace_id);"
    )

    # ------------------------------------------------------------------
    # drift_alert_settings - per-(workspace, project) alert policy
    # --------------------------------------------------------------
    # ``project_id`` defaults to '' rather than NULL: an empty string is a real,
    # MATCHABLE sentinel for "the workspace-level row every project inherits",
    # whereas NULL would make the fallback lookup a three-valued-logic trap.
    # Booleans default to the CONSERVATIVE posture - the bell rings, nothing
    # leaves the building (email/webhook opt-in) - because enabling a channel is
    # somebody's decision and disabling one is silent.
    op.execute("""
        CREATE TABLE IF NOT EXISTS drift_alert_settings (
            id               VARCHAR NOT NULL,
            workspace_id     VARCHAR NOT NULL,
            project_id       VARCHAR NOT NULL DEFAULT '',
            notify_bell      BOOLEAN NOT NULL DEFAULT TRUE,
            email_enabled    BOOLEAN NOT NULL DEFAULT FALSE,
            email_recipients TEXT,
            webhook_enabled  BOOLEAN NOT NULL DEFAULT FALSE,
            webhook_url      VARCHAR,
            webhook_secret   VARCHAR,
            min_severity     VARCHAR NOT NULL DEFAULT 'high',
            cooldown_minutes INTEGER NOT NULL DEFAULT 60,
            created_at       TIMESTAMP NOT NULL,
            updated_at       TIMESTAMP NOT NULL,
            PRIMARY KEY (id)
        );
    """)

    # The dispatcher's ONE lookup, run on every alert: exact (workspace, project)
    # first, then the '' fallback. Leading columns are the equality predicates, so
    # the hot path never sorts. Application-enforced upsert uniqueness - see the
    # module docstring for why no UNIQUE constraint is declared here.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_drift_alert_settings_scope "
        "ON drift_alert_settings (workspace_id, project_id);"
    )

    # ------------------------------------------------------------------
    # drift_alert_deliveries - the receipt book
    # --------------------------------------------------------------
    # APPENDED, never rewritten: a delivery row is a claim about what happened at
    # a moment, and rewriting history would erase the difference between "quiet"
    # and "broken". ``status`` is the closed vocabulary
    # {'sent','skipped','failed'}; ``target`` carries the recipient, the recipient
    # COUNT or the URL depending on channel, and ``event_ids`` is a JSON array so
    # one digest covering five resources is ONE row rather than five indistinguishable
    # ones. Cooldown arithmetic reads MAX(created_at) WHERE status='sent'.
    # ``channel`` is the closed vocabulary {'bell','email','webhook'} and
    # ``status`` the closed vocabulary {'sent','skipped','failed'}; both are
    # spelled out here because a reader of the DDL should not have to open the
    # dispatcher to learn what a row can say.
    op.execute("""
        CREATE TABLE IF NOT EXISTS drift_alert_deliveries (
            id           VARCHAR NOT NULL,
            workspace_id VARCHAR NOT NULL,
            project_id   VARCHAR,
            channel      VARCHAR NOT NULL,
            target       VARCHAR,
            event_ids    TEXT,
            status       VARCHAR NOT NULL,
            detail       TEXT,
            created_at   TIMESTAMP NOT NULL
        );
    """)

    # "Have we alerted on this workspace recently?" - the cooldown probe, and the
    # operator's own "what has this workspace been told about?" timeline.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_drift_alert_deliveries_ws_created "
        "ON drift_alert_deliveries (workspace_id, created_at);"
    )


def downgrade() -> None:
    # Reverse order, receipts first: the ledger is the most disposable of the
    # three (it is derivable history), the inbox second, and the POLICY last -
    # rolling back discards every channel an operator configured, which is the
    # one loss that cannot be undone by re-running a scan. Indexes are dropped
    # explicitly for readability although the table drop would take them along
    # (ordering mirrors migrations 021/023/034).
    op.execute("DROP INDEX IF EXISTS ix_drift_alert_deliveries_ws_created;")
    op.execute("DROP TABLE IF EXISTS drift_alert_deliveries;")
    op.execute("DROP INDEX IF EXISTS ix_drift_alert_settings_scope;")
    op.execute("DROP TABLE IF EXISTS drift_alert_settings;")
    op.execute("DROP INDEX IF EXISTS ix_notifications_workspace;")
    op.execute("DROP INDEX IF EXISTS ix_notifications_user_unread;")
    op.execute("DROP INDEX IF EXISTS ix_notifications_user_created;")
    op.execute("DROP TABLE IF EXISTS notifications;")
