# SPDX-License-Identifier: MPL-2.0
"""Cloud seams: ``projects.cloud`` + ``cloud_credentials.kind`` (EVOLUTION-PLAN F5.1).

Revision ID: 013

Revises: 012

Why a column and not a code path: the platform is AWS-FIRST BY DESIGN, but the
multi-cloud story must be structural from day one. HashiCorp explicitly warns
against a universal cloud DSL (Crossplane/kro experiments show flipping a cloud
field on a LIVE resource deletes-and-recreates it), so we standardise the
INTERFACE, not the implementation: every project declares which cloud it targets
(``projects.cloud``, default ``aws``) and every credential records WHICH KIND of
vendor identity it carries (``cloud_credentials.kind``). Adapters keyed off these
two values (services/cloud_adapters) then let GCP/Azure slot in during Wave 4
WITHOUT rewriting routers, services or runners — the seam is data, discovered by
``GET /api/clouds``.

Credential-kind enumeration (design item 5 of F5): OpenBao stores credential
*kinds*, because the clouds differ fundamentally — AWS assume-role/access-key ·
GCP service-account key / workload-identity federation · Azure Entra federated
credential / SP secret. Pinning the set in the database rejects typos at the
boundary instead of letting a bad kind surface as an opaque auth failure much
later. Mirrors ``SUPPORTED_CREDENTIAL_KINDS`` in
``services/cloud_adapters/registry.py`` (kept in one place, checked by
``tests/unit/test_cloud_seams.py``).

Plain, idempotent SQL (``ADD COLUMN IF NOT EXISTS`` / guarded ``DO`` blocks /
``DROP ... IF EXISTS``) targeting PostgreSQL 15, in the style of migration 012,
so the revision stays safe to replay: CHECK constraints have no ``IF NOT
EXISTS`` form, hence the ``pg_constraint`` probe.
"""

from alembic import op


# revision identifiers
revision = "013"
down_revision = "012"
branch_labels = None
depends_on = None


# Allowed values, mirrored by services/cloud_adapters/registry.py.
_SUPPORTED_CLOUD_VALUES = "'aws', 'gcp', 'azure'"
_SUPPORTED_KIND_VALUES = (
    "'aws_assume_role', 'aws_access_key', 'gcp_sa_key', "
    "'gcp_wif', 'azure_entra_fed', 'azure_sp_secret'"
)


def upgrade() -> None:
    # Cloud dimension: every project targets exactly one cloud; AWS is the
    # default so existing rows and clients keep working unchanged.
    op.execute(
        "ALTER TABLE projects "
        "ADD COLUMN IF NOT EXISTS cloud VARCHAR NOT NULL DEFAULT 'aws'"
    )

    # Reject unknown clouds at the boundary (CHECK constraints cannot be created
    # with IF NOT EXISTS, so probe pg_constraint by name first).
    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'projects_cloudSupported'
            ) THEN
                ALTER TABLE projects
                    ADD CONSTRAINT projects_cloudSupported
                    CHECK (cloud IN ({_SUPPORTED_CLOUD_VALUES}));
            END IF;
        END
        $$;
    """)

    # Credential kind: which flavour of vendor identity this row carries.
    op.execute(
        "ALTER TABLE cloud_credentials "
        "ADD COLUMN IF NOT EXISTS kind VARCHAR NOT NULL DEFAULT 'aws_access_key'"
    )

    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'cloud_credentials_kindAllowed'
            ) THEN
                ALTER TABLE cloud_credentials
                    ADD CONSTRAINT cloud_credentials_kindAllowed
                    CHECK (kind IN ({_SUPPORTED_KIND_VALUES}));
            END IF;
        END
        $$;
    """)


def downgrade() -> None:
    # Constraints first: dropping a column that a CHECK depends on is legal but
    # leaves the constraint dangling in intent, so remove both explicitly.
    op.execute(
        "ALTER TABLE cloud_credentials DROP CONSTRAINT IF EXISTS "
        "cloud_credentials_kindAllowed"
    )
    op.execute("ALTER TABLE projects DROP CONSTRAINT IF EXISTS projects_cloudSupported")
    op.execute("ALTER TABLE cloud_credentials DROP COLUMN IF EXISTS kind")
    op.execute("ALTER TABLE projects DROP COLUMN IF EXISTS cloud")
