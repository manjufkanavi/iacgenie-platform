# SPDX-License-Identifier: MPL-2.0
"""Cost-gate foundations: versioned price snapshots, parsed terms, cost
assumptions and persisted cost estimates (EVOLUTION-PLAN F3.1a).

Revision ID: 014

Revises: 013

WHY FOUR TABLES AND NOT ONE PRICE CACHE
---------------------------------------
costgate doctrine: a dollar figure shown to a human (or fed to a budget gate)
must be traceable back to the EXACT price dataset it came from, forever. A
mutable ``products.price`` column cannot express that - tomorrow's cheaper list
price retroactively "explains" last quarter's invoice. Therefore prices land in
IMMUTABLE, VERSIONED SNAPPETS (:table:`price_snapshots`) identified by
``(service_code, region, effective_date, source)`` plus a sha256 ``checksum`` of
the raw upstream payload, and every individual rate hangs off a snapshot as a
row in :table:`price_terms`. Re-syncing writes a NEW snapshot; history is never
overwritten, so an estimate produced six months ago can still be reproduced.

WHY TERMS ARE STORED PRE-PARSED (``rate_json`` + ``attribute_hash``)
--------------------------------------------------------------------
An AWS bulk offer file is hundreds of megabytes of nested JSON/CSV that we must
NOT re-download to answer "what does t3.micro cost?". :mod:`services.pricing.parser`
normalises every accepted grant/reservation term into one flat row carrying the
service code, usage type, operation, a hash of the discriminating attributes and
the rate blob. ``attribute_hash`` is the join key the resolver scores against,
which turns matching into indexed lookups instead of a linear scan per quote.

``rate_json`` additionally carries the term's normalised attributes under the
reserved ``_attributes`` key: the table stays narrow (one rate blob per row, no
wide attribute column) while the resolver still recovers the discriminators it
needs to tell ``t3.micro`` from ``t3.medium`` after reloading a snapshot.

WHY ASSUMPTIONS AND ESTIMATES ARE FIRST-CLASS
---------------------------------------------
A monthly total is never purely price times quantity: usage (GB-months stored,
GB-seconds invoked, requests served) is an ASSUMPTION belonging to a project
(:table:`cost_assumptions`, unique per ``(project_id, key)`` so overrides win
over defaults deterministically). The resulting arithmetic is snapshotted in
:table:`cost_estimates` together with ``prices_as_of``, ``coverage_known`` and
``coverage_unknown`` counters - the fail-closed audit trail proving that unknown
prices stayed visibly unknown instead of collapsing into $0.

AIR-GAP BUNDLING AHEAD
----------------------
Because ingestion is confined to :mod:`services.pricing.sync` behind an
injectable transport, shipping a signed bundle of these same tables into a
disconnected installation is a matter of copying rows, not redesigning them.
Nothing in this migration assumes outbound internet access.

Plain, idempotent SQL (``CREATE TABLE IF NOT EXISTS`` / ``CREATE INDEX IF NOT
EXISTS``) targeting PostgreSQL 15, in the style of migrations 012 and 013, so
the revision stays safe to replay. VARCHAR ids everywhere, matching migration
0001 (application-generated UUID strings, not DB sequences).
"""

from alembic import op

# revision identifiers
revision = "014"
down_revision = "013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Immutable price datasets. The natural key doubles as the UPSERT target so
    # re-running a daily sync on the same day refreshes rather than duplicates.
    op.execute("""
        CREATE TABLE IF NOT EXISTS price_snapshots (
            id VARCHAR NOT NULL,
            service_code VARCHAR NOT NULL,
            region VARCHAR NOT NULL,
            effective_date DATE NOT NULL,
            source VARCHAR NOT NULL DEFAULT 'aws_bulk',
            checksum VARCHAR,
            item_count INTEGER,
            created_at TIMESTAMP,
            PRIMARY KEY (id),
            UNIQUE (service_code, region, effective_date, source)
        )
    """)

    # Most recent snapshot per service+region is the hot read path.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_price_snapshots_service_region "
        "ON price_snapshots (service_code, region, effective_date)"
    )

    # Pre-normalised rates hanging off a snapshot. Cascade-delete keeps the
    # delete-then-insert refresh transactional-looking even if a partial write
    # ever happens; the snapshot itself remains the auditable parent.
    op.execute("""
        CREATE TABLE IF NOT EXISTS price_terms (
            id VARCHAR NOT NULL,
            snapshot_id VARCHAR NOT NULL,
            sku VARCHAR,
            service_code VARCHAR NOT NULL,
            usage_type VARCHAR,
            operation VARCHAR,
            attribute_hash VARCHAR,
            rate_json JSON NOT NULL,
            region VARCHAR,
            PRIMARY KEY (id),
            FOREIGN KEY (snapshot_id) REFERENCES price_snapshots (id) ON DELETE CASCADE
        )
    """)

    # Resolver lookups are always scoped to a service+region slice ...
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_price_terms_service_region "
        "ON price_terms (service_code, region)"
    )
    # ... and scored by the discriminating-attribute hash.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_price_terms_attribute_hash "
        "ON price_terms (attribute_hash)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_price_terms_snapshot_id "
        "ON price_terms (snapshot_id)"
    )

    # Project-owned usage assumptions (storage size, invocation volume, ...).
    # Unique per (project_id, key): an operator override simply replaces the
    # shipped default instead of shadowing it with a second competing row.
    op.execute("""
        CREATE TABLE IF NOT EXISTS cost_assumptions (
            id VARCHAR NOT NULL,
            project_id VARCHAR NOT NULL,
            key VARCHAR NOT NULL,
            value JSON NOT NULL,
            updated_at TIMESTAMP,
            PRIMARY KEY (id),
            UNIQUE (project_id, key)
        )
    """)

    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_cost_assumptions_project_id "
        "ON cost_assumptions (project_id)"
    )

    # Persisted estimate documents: the rendered breakdown plus the coverage
    # counters, so a reviewer can see HOW MANY lines were unknowingly priced.
    op.execute("""
        CREATE TABLE IF NOT EXISTS cost_estimates (
            id VARCHAR NOT NULL,
            project_id VARCHAR,
            option_id VARCHAR,
            run_id VARCHAR,
            breakdown_json JSON NOT NULL,
            total_monthly_usd NUMERIC(12, 4),
            prices_as_of DATE,
            coverage_known INTEGER,
            coverage_unknown INTEGER,
            created_at TIMESTAMP,
            PRIMARY KEY (id)
        )
    """)

    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_cost_estimates_project_id "
        "ON cost_estimates (project_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_cost_estimates_run_id ON cost_estimates (run_id)"
    )


def downgrade() -> None:
    # Children before parents so foreign keys never block the drop.
    op.execute("DROP TABLE IF EXISTS cost_estimates")
    op.execute("DROP TABLE IF EXISTS cost_assumptions")
    op.execute("DROP TABLE IF EXISTS price_terms")
    op.execute("DROP TABLE IF EXISTS price_snapshots")
