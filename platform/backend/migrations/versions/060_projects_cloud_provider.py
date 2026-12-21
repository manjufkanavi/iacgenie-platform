# SPDX-License-Identifier: MPL-2.0
"""Project-level cloud provider: ``projects.cloud_provider`` (kanban t_08b102d0).

Revision ID: 060

Revises: 059

WHY THIS COLUMN LIVES ON THE PROJECT ROW
----------------------------------------
Before T4 the cloud provider was GENERATOR RUNTIME STATE ONLY: the topbar CLOUD
segment flipped ``generatorConfig.provider`` for the next run, a page reload
lost the choice, and Settings had no say at all - so the topbar and the
settings panel could disagree about the workspace's tool identity. The CM tool
already made this journey (``projects.cm_tool``, migration 019): ONE election
per project, persisted on the row. T4 gives the cloud provider the same
posture.

* ``cloud_provider`` VARCHAR(16) NOT NULL DEFAULT 'aws' - every pre-existing
  project lands on 'aws', the value it implicitly carried before this column
  existed (same posture as 019's cm_tool and 051's deployment_mode: readers
  never branch on NULL-versus-default).
* The CHECK below pins the vocabulary at WRITE time, mirroring the
  double-pin rationale of 019: a typo must fail loudly at the boundary, not
  mint a silent fourth provider the generators would interpret as "unknown
  cloud". The API answers a structured 422 BEFORE the database ever sees a
  bad word (routers/projects.validate_workspace_combination); this CHECK is
  the second fence.

THE MATRIX IS UNRESTRICTED, ON PURPOSE
--------------------------------------
ALL combinations are supported: {aws, gcp, azure} x {none, ansible, chef,
puppet} = 12 pairs, zero cross-field restrictions. Infra is always OpenTofu
regardless of provider, and the CM tools are cloud-neutral config layers on
pinned runner images (services/cm_runner.SUPPORTED_CM_TYPES has no
cloud-specific gating). Do NOT invent gcp+chef / azure+puppet exclusions.

NOTE: ``cm_tool`` ALREADY EXISTS (migration 019) together with its vocabulary
CHECK (``projects_cmToolAllowed``). This revision adds ONLY ``cloud_provider``
- the cm_tool column is deliberately NOT re-added or re-pinned here.

SHAPE follows 019/051/057 exactly: plain SQL for PostgreSQL 15,
``ADD COLUMN IF NOT EXISTS`` for the column (replay-safe on its own), plus
the named ``pg_constraint`` probe for the CHECK, which has no ``IF NOT
EXISTS`` spelling. Constraint name written UNQUOTED like 019, so PostgreSQL
folds it to lower case; ``alembic downgrade -1`` then upgrade again is the
reliable in-place replay.
"""

from alembic import op

# revision identifiers
revision = "060"
down_revision = "059"
branch_labels = None
depends_on = None


#: Name of the vocabulary CHECK on ``projects.cloud_provider``. Named so the
#: guarded DO block below can detect it on replay (CHECK has no IF NOT EXISTS).
_CLOUD_PROVIDER_CONSTRAINT = "projects_cloud_provider_allowed"

#: Provider vocabulary. Mirrors middleware/validation.CLOUD_PROVIDERS and the
#: frontend CloudProvider enum (aws/gcp/azure); extend all three in one breath.
_CLOUD_PROVIDERS = "'aws', 'gcp', 'azure'"

#: Sentinel written for every project that predates this revision.
_DEFAULT_CLOUD_PROVIDER = "aws"


def upgrade() -> None:
    # ------------------------------------------------------------------
    # projects.cloud_provider - the per-project cloud election
    # ------------------------------------------------------------------
    # NOT NULL DEFAULT 'aws': pre-existing projects keep generating for AWS
    # exactly as they did before T4, and readers never branch on
    # NULL-versus-'aws'.
    op.execute(
        "ALTER TABLE projects "
        "ADD COLUMN IF NOT EXISTS cloud_provider VARCHAR(16) NOT NULL "
        f"DEFAULT '{_DEFAULT_CLOUD_PROVIDER}'"
    )

    # Same probe-as-guard technique as migrations 019/057: a typo ('gce')
    # must fail on WRITE rather than mint a silent fourth provider.
    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = '{_CLOUD_PROVIDER_CONSTRAINT}'
            ) THEN
                ALTER TABLE projects
                    ADD CONSTRAINT {_CLOUD_PROVIDER_CONSTRAINT}
                    CHECK (cloud_provider IN ({_CLOUD_PROVIDERS}));
            END IF;
        END
        $$;
    """)


def downgrade() -> None:
    # Constraint first, then the column: dropping the column underneath its
    # CHECK would leave the guard dangling. Reverting discards every
    # project's cloud-provider choice - irreversible by nature, and worth
    # saying out loud.
    op.execute(
        f"ALTER TABLE projects DROP CONSTRAINT IF EXISTS {_CLOUD_PROVIDER_CONSTRAINT}"
    )
    op.execute("ALTER TABLE projects DROP COLUMN IF EXISTS cloud_provider")
