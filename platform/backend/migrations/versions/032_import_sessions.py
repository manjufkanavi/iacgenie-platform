# SPDX-License-Identifier: MPL-2.0
"""Brownfield import sessions + discovered-resource inventory (EVOLUTION-PLAN F6.1).

Revision ID: 032

Revises: 031

WHY THESE SHAPES
----------------
EVOLUTION-PLAN F6 turns IaCGenie from "greenfield generator only" into a
platform that can also ADOPT infrastructure people already run. Steps 1-2 of
that plan are the backend halves of the wizard: (1) open an IMPORT SESSION
against one cloud account+region, (2) discover what is actually there and hand
the operator an inventory they can tick through before anything is generated.
This revision adds exactly the two durable facts those steps need; the
generation artefacts (``import_artifacts``) and the adoption ledger
(``import_adoptions``) belong to F6.3/F6.4 and are DELIBERATELY ABSENT here --
a table nobody writes is a lie about shipped scope.

1. ``import_sessions`` -- one row per "look at this account" request.
   ``cloud_account_ref`` points at the ``cloud_credentials.id`` the scan
   ASSUMED (never at a credential blob: secrets live in OpenBao, and pointing
   the session at an id keeps rotation/reissuing possible without touching the
   session history). ``cloud`` defaults to ``aws`` because the platform is
   AWS-first by design (F5.1) while keeping multi-cloud structurally possible.
   ``services_requested`` is NULLABLE on purpose: NULL means "everything the
   scanner supports", an empty list would mean "scan nothing", and collapsing
   the two would make a silent typo indistinguishable from a wide-open scan.
   ``tag_filters`` stores the narrowing predicate the operator chose.
   ``status`` is CHECK-constrained to
   ``pending | scanning | scanned | failed`` -- the four states the lifecycle
   really has. Anything else (``done``, ``complete``, ``errored``) would leave
   readers guessing whether the row is terminal; a CHECK makes illegal states
   unwritable instead of merely unlikely.
   ``summary_counts`` (``{service: resource_count}``) and ``total_resources``
   are denormalised together so the session LIST view never has to COUNT the
   inventory table per row; ``errors`` is the PARTIAL-FAILURE ledger
   (``[{service, resource_type?, error}]``) because one throttled Describe*
   call must not erase the findings of the seven services that answered.

2. ``import_inventory`` -- what the scan SAW, one row per discovered resource,
   GROUPED BY SERVICE (``service`` + ``resource_type``) so the UI can render
   "EC2: 6 · S3: 2 · IAM: 3" without inventing taxonomy in JavaScript.
   ``cloud_id`` is the VENDOR-native identifier (``i-...``, a queue URL tail,
   a role name) rather than a synthetic surrogate: F6.3+ must be able to take
   an inventoried resource straight back to the console/API that produced it.
   ``arn``/``name``/``region`` are nullable descriptive extras (some services
   expose no ARN, e.g. DynamoDB tables); ``tags_json`` keeps the tags the
   scanner managed to observe, best-effort -- several list APIs return none,
   and pretending otherwise would fabricate drift evidence later.
   ``selected`` is the STEP-2 TICKET: the flag F6.3+ consumes when the
   operator chooses which discovered resources become Terraform. Default
   FALSE, because discovering something is not consent to adopt it.
   ``UNIQUE (session_id, service, resource_type, cloud_id)`` is what makes a
   re-scan replaceable: the scanner deletes a session's rows and rewrites
   them, and the constraint guarantees a duplicated listing can never appear
   twice in the operator's checklist.

Shape follows migrations 023/027/029/030: plain SQL for PostgreSQL 15,
``CREATE TABLE IF NOT EXISTS`` + ``CREATE INDEX IF NOT EXISTS`` and inline
constraints so the revision replays harmlessly, VARCHAR application-generated
UUID ids, no sequences, PRIMARY KEYs spelled inline. Naive UTC timestamps,
matching every other table in this lineage.

Downgrade is destructive by nature (it discards every session and every
discovered row) and mirrors 030's posture: indexes and tables come down in
reverse creation order, guarded with ``IF EXISTS`` throughout.

Chaining note: 031 (rollback artifacts, F7.9) is the head this stacks onto;
the migration-chain test walks the FILESYSTEM and demands a single head --
032 keeps that invariant.
"""

from alembic import op

revision = "032"
down_revision = "031"


def upgrade() -> None:
    # ------------------------------------------------------------------
    # import_sessions - one row per brownfield scan request (F6.1)
    # --------------------------------------------------------------
    op.execute("""
        CREATE TABLE IF NOT EXISTS import_sessions (
            id VARCHAR NOT NULL,
            project_id VARCHAR NOT NULL,
            cloud_account_ref VARCHAR NOT NULL,
            cloud VARCHAR NOT NULL DEFAULT 'aws',
            region VARCHAR NOT NULL,
            status VARCHAR NOT NULL DEFAULT 'pending',
            services_requested JSON,
            tag_filters JSON,
            summary_counts JSON,
            total_resources INTEGER NOT NULL DEFAULT 0,
            errors JSON,
            created_by VARCHAR,
            created_at TIMESTAMP NOT NULL,
            updated_at TIMESTAMP,
            PRIMARY KEY (id),
            CONSTRAINT import_sessions_statusKnown CHECK (
                status IN ('pending', 'scanning', 'scanned', 'failed')
            )
        )
    """)

    # The session list view is always "newest first, for one project".
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_import_sessions_project "
        "ON import_sessions (project_id, created_at DESC)"
    )

    # ------------------------------------------------------------------
    # import_inventory - what the scan saw, grouped by service (F6.1)
    # --------------------------------------------------------------
    op.execute("""
        CREATE TABLE IF NOT EXISTS import_inventory (
            id VARCHAR NOT NULL,
            session_id VARCHAR NOT NULL,
            service VARCHAR NOT NULL,
            resource_type VARCHAR NOT NULL,
            cloud_id VARCHAR NOT NULL,
            name VARCHAR,
            arn VARCHAR,
            region VARCHAR,
            tags_json JSON,
            selected BOOLEAN NOT NULL DEFAULT FALSE,
            discovered_at TIMESTAMP NOT NULL,
            PRIMARY KEY (id),
            CONSTRAINT uq_import_inventory_session_resource UNIQUE (
                session_id, service, resource_type, cloud_id
            )
        )
    """)

    # Inventory reads are always scoped to one session, usually one service.
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_import_inventory_session "
        "ON import_inventory (session_id, service)"
    )


def downgrade() -> None:
    # Reverse order, guarded everywhere: reverting throws away every import
    # session and every discovered resource (the sessions themselves are the
    # subject of this revision, so nothing older is touched).
    op.execute("DROP INDEX IF EXISTS idx_import_inventory_session")
    op.execute("DROP TABLE IF EXISTS import_inventory")
    op.execute("DROP INDEX IF EXISTS idx_import_sessions_project")
    op.execute("DROP TABLE IF EXISTS import_sessions")
