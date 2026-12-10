# SPDX-License-Identifier: MPL-2.0
"""Optional AWS Config/EventBridge relay: ``aws_config_events`` (EVOLUTION-PLAN F7.2).

Revision ID: 022

Revises: 021

WHY THIS TABLE EXISTS AT ALL
----------------------------
Pull-based polling stays the IaCGenie DEFAULT for continuous monitoring: the
platform reaches OUT to the cloud APIs with read-only credentials, which works
behind a firewall, in an air-gapped site and in a VPC with no inbound rules.
F7.2 adds an OPT-IN counterpart - a customer-account stack that pushes AWS
Config notifications to ``POST /api/monitoring/webhooks/aws-config`` for
near-real-time freshness. Push is a courtesy, never a requirement, so nothing
about the default path depends on this table existing.

:table:`aws_config_events` is the landing pad for that optional feed: ONE APPEND-ONLY
ROW PER ACCEPTED EVENT. Nothing in the codebase updates or deletes these rows,
which is what makes the feed auditable - "when did AWS tell us this bucket went
public?" stays answerable for the life of the deployment, independent of whether
any later processing acted on the notification.

DEDUPLICATION IS A CONTENT FINGERPRINT, NOT AN AWS MESSAGE ID
-------------------------------------------------------------
EventBridge and Lambda give NO delivery-once guarantee: a target can be retried
after a timeout, a DLQ redrive replays batches, and an operator re-running the
test sender obviously reproduces the same event. Rather than trust a producer
supplied identifier (which may be absent, reused or forged along with the rest
of the body), the platform hashes the RAW REQUEST BODY it actually received
(SHA-256, hex) and enforces uniqueness on that hash. Redelivery therefore costs
a wasted SELECT instead of a duplicated ledger row - and the original bytes stay
recoverable from ``payload_json`` for anyone who needs to re-parse a notification
whose shape predated this parser.

WHAT IS DELIBERATELY *NOT* CONSTRAINED HERE
-------------------------------------------
``detail_type`` and ``compliance_type`` carry NO CHECK constraint. That is a
conscious inversion of the house habit (see the CHECKs guarding
``budget_decisions.decision`` in 016 and ``projects.cm_tool`` in 019): those
vocabularies are OURS, so pinning them catches typos. These two come from AWS.
AWS Config introduces message types and compliance states continuously, and a
customer may run managed rules that emit values nobody at IaCGenie has ever seen.
A CHECK here would turn "brand new AWS enum" into a rejected INSERT, which the
router reports as 503, which makes EventBridge retry the SAME undeliverable
batch forever - wedged ingestion caused purely by our own strictness. The
vocabulary is therefore DOCUMENTED (module docstring of
:mod:`services.aws_config_relay`, ``platform/docs/AWS_CONFIG_RELAY.md``) and
validated by the application, where an unfamiliar value degrades to "stored,
typed loosely" instead of "feed dead". Columns that describe OUR domain (ids,
scheme, timestamps) are constrained normally; columns that mirror AWS are free.

Shape follows migrations 013/016/017/019 exactly: plain SQL for PostgreSQL 15,
``CREATE TABLE IF NOT EXISTS`` plus ``CREATE INDEX IF NOT EXISTS`` so the
revision is safe to replay, VARCHAR ids (application-generated UUID strings, no
DB sequences), TIMESTAMP instants and TEXT payloads rather than JSONB - the raw
body is preserved BYTE-FOR-BYTE, and casting it to JSONB would normalise away
exactly the formatting differences a forensic reader cares about.
"""

from alembic import op

# revision identifiers
revision = "022"
down_revision = "021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # ------------------------------------------------------------------
    # aws_config_events - the append-only ingestion ledger
    # ------------------------------------------------------------------
    # Column order mirrors the INSERT statement in
    # services.aws_config_relay.store_event, so a reader can compare the two
    # side by side without hunting. Everything except ``id``, ``fingerprint``,
    # ``signature_scheme`` and ``payload_json`` is nullable ON PURPOSE: a
    # notification whose shape this parser has never seen must still land (the
    # raw body is the durable record), and refusing it would kill the feed.
    op.execute("""
        CREATE TABLE IF NOT EXISTS aws_config_events (
            id VARCHAR NOT NULL,
            fingerprint CHAR(64) NOT NULL,
            project_id VARCHAR,
            event_source VARCHAR,
            detail_type VARCHAR,
            message_type VARCHAR,
            aws_account VARCHAR,
            aws_region VARCHAR,
            resource_type VARCHAR,
            resource_id VARCHAR,
            config_rule_name VARCHAR,
            compliance_type VARCHAR,
            signature_scheme VARCHAR NOT NULL DEFAULT 'hmac-sha256',
            payload_json TEXT NOT NULL,
            received_at TIMESTAMP,
            PRIMARY KEY (id)
        )
    """)

    # The dedupe guarantee. UNIQUE (not merely indexed) because two concurrent
    # deliveries of one redelivered event WILL race past a check-then-insert;
    # letting the database lose the race is cheaper and safer than a lock.
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ux_aws_config_events_fingerprint "
        "ON aws_config_events (fingerprint)"
    )

    # Dashboard reads are always "recent activity for this project" or "everything
    # ordered by arrival"; this composite serves both halves of that sentence.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_aws_config_events_project_received "
        "ON aws_config_events (project_id, received_at)"
    )

    # Resource-centric questions ("show me everything heard about vol-abc") are
    # the join key F2.x drift correlation will use, so index it from day one.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_aws_config_events_resource "
        "ON aws_config_events (resource_id)"
    )

    # NO CHECK CONSTRAINTS on detail_type / compliance_type - see the module
    # docstring. Short version: those vocabularies BELONG TO AWS and grow
    # without asking us; rejecting an unseen value would make the webhook answer
    # 503 and wedge EventBridge retries indefinitely. Documented instead.


def downgrade() -> None:
    # Indexes first, table second: dropping the table would take its indexes
    # with it, but leaving the explicit drops here keeps the reversal readable
    # and mirrors the ordering used by migration 016 (constraint/index before
    # table). Reverting throws away every ingested notification - irreversible
    # by nature, and worth stating out loud.
    op.execute("DROP INDEX IF EXISTS ux_aws_config_events_fingerprint")
    op.execute("DROP INDEX IF EXISTS ix_aws_config_events_project_received")
    op.execute("DROP INDEX IF EXISTS ix_aws_config_events_resource")
    op.execute("DROP TABLE IF EXISTS aws_config_events")
