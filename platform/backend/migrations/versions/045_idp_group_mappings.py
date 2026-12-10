# SPDX-License-Identifier: MPL-2.0
"""IdP group -> canonical role mapping table (F8.7).

Revision ID: 045

Revises: 044

WHY THIS TABLE EXISTS
---------------------
Keycloak stays AUTHENTICATION; the app DB stays AUTHORIZATION (EVOLUTION-PLAN
§F8 design 1, delivered by 041/042/043). What F8.7 adds is the narrow bridge
between them: an administrator records "the IdP group ``platform-engineers``
maps to role ``admin``", and a validated token carrying that group earns that
role AS A SUGGESTION when the account first shows up. Nothing here grants
anything on its own - ``org_memberships`` and ``project_role_overrides`` still
decide, and they win (``services.permissions.resolve_effective_role`` ranks
them above any token-derived value; ``middleware.jwt_validator._extract_role``
only reaches for a mapped group when the token asserted no role at all).

Keeping the table in the APP DATABASE rather than in Keycloak is the point of
the card: a self-hosted operator can retune the mapping from the dashboard
(Settings -> SSO) without touching the realm, and an install that never
configures a mapping behaves EXACTLY as it did before F8.7 (the table ships
EMPTY - no seeds, no implicit rules).

SCOPE: INSTANCE-WIDE, NOT TENANT-WIDE
-------------------------------------
Deliberately WITHOUT ``org_id`` (contrast the ~50 tenant tables of 042): the
IdP realm belongs to the INSTALLATION, not to one organisation, so the mapping
is a platform-level fact administered by operators. Folding tenants into it
would mean one realm claiming several conflicting vocabularies - the exact
coupling §F8 rejected. Classification note for 042's ledger: this table joins
``UNTOUCHED_GLOBAL_TABLES`` (alongside ``users``, ``api_keys`` ...), and it
deliberately receives NO RLS policy for the same reason 044 declined one on
``audit_logs``: there is no tenant dimension to isolate.

SHAPE follows 041/044: plain SQL for PostgreSQL 15, ``CREATE TABLE IF NOT
EXISTS`` so the revision replays harmlessly, ``IF NOT EXISTS`` indexes,
application-generated UUIDs, ``TIMESTAMP WITH TIME ZONE`` for moments.

THE CLOSED ROLE VOCABULARY IS ENFORCED HERE TOO
-----------------------------------------------
Identical CHECK to 041's memberships/invitations/overrides, mirrored in Python
by ``services.idp_group_mapping.MAPPABLE_ROLES``. A mapping row feeding the
authorization decision must not be able to store a spelling that resolves to
nothing - the quietest failure mode there is.

CASE-INSENSITIVE UNIQUENESS IS A PYTHON CONCERN
-----------------------------------------------
Keycloak group names are matched case-insensitively at resolve time, but a
functional unique index would bake that collation into the schema (and into
every ``ON CONFLICT`` clause). Instead the plain ``UNIQUE (idp_group)`` stops
exact duplicates and ``IdpGroupMappingRepository.upsert_mapping`` folds a
case/spelling variant onto the existing row. One writer, admin rate, one rule
stated in one place.

NUMBERING NOTE (recomputed at authoring time, as WORKSPACE-CONVENTIONS.md demands)
----------------------------------------------------------------------------------
``.venv/bin/python -m alembic heads`` reported ``044`` (audit_logs org scoping,
F8.8) as the sole head, and ``ls migrations/versions`` topped out at
``044_audit_logs_org_id.py``, so this revision takes ``045`` and chains onto
``044``. Alembic walks LINKS, not numerals: whoever lands after a parallel
workstream relinks ``down_revision`` rather than forking the graph beside it.
"""

from alembic import op

# revision identifiers
revision = "045"
# Tip of the tree when this was authored: 044 (audit_logs.org_id, F8.8).
down_revision = "044"
branch_labels = None
depends_on = None

#: Closed role vocabulary - byte-identical to 041's ``_ROLE_CHECK``.
_ROLE_CHECK = "CHECK (role IN ('owner', 'admin', 'member', 'viewer'))"


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE IF NOT EXISTS idp_group_mappings (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            idp_group VARCHAR(255) NOT NULL UNIQUE,
            role VARCHAR(32) NOT NULL {_ROLE_CHECK},
            enabled BOOLEAN NOT NULL DEFAULT TRUE,
            note VARCHAR(500),
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        );
    """)
    # "Which groups promise role X?" - the read an access review performs, and
    # the index the resolver's ordering leans on.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_idp_group_mappings_role "
        "ON idp_group_mappings (role);"
    )


def downgrade() -> None:
    # Drops the mapping CONFIGURATION only. Nobody was admitted or promoted by
    # this table alone - memberships and overrides survive a rollback untouched,
    # so the blast radius is "administrators re-enter their mapping".
    op.execute("DROP INDEX IF EXISTS ix_idp_group_mappings_role;")
    op.execute("DROP TABLE IF EXISTS idp_group_mappings;")
