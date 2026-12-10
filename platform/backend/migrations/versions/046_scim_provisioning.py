# SPDX-License-Identifier: MPL-2.0
"""SCIM 2.0 provisioning tables (P5.4 / F8.10): ``scim_tokens`` + ``scim_groups``.

Revision ID: 046

Revises: 045

WHY THESE TABLES EXIST
----------------------
Enterprise IdPs (Okta, Entra ID, Google Workspace) drive joiner-leaver flows
over SCIM. They need two things the F8.1 tenancy schema does not carry:

* a CREDENTIAL that authenticates the IdP as the organisation - a bearer token
  scoped to ONE org, stored as a hash, issuable and revocable by an admin
  (``scim_tokens``);
* a place to park the organisation's SCIM GROUPS together with the canonical
  role each group confers (``scim_groups``).

Everything else - who is IN the organisation, with what authority - stays where
F8.1 put it: ``org_memberships``, ``invitations`` and ``project_role_overrides``.
SCIM is a TRANSPORT on top of the tenancy model, not a parallel identity store.

``scim_groups`` IS AN ORG-SCOPED COUSIN OF ``idp_group_mappings`` (045), NOT A
REPLACEMENT FOR IT
------------------------------------------------------------------------------
045 deliberately has no ``org_id``: the IdP realm belongs to the INSTALLATION.
SCIM groups belong to a TENANT - Acme's ``Engineering`` and Globex's
``Engineering`` are different groups with potentially different roles, and one
tenant must never read the other's vocabulary. Hence a second table with a
mandatory ``org_id``, whose rows are folded into the F8.7 resolver's candidate
set (``services.idp_group_mapping.resolve_role_for_groups``) alongside the
installation-wide mappings. The resolver itself is unchanged and still only
SUGGESTS: admissions remain memberships and invitations.

WHICH PEOPLE ARE IN A GROUP IS THE IDP'S ANSWER; WHICH ROLE THEY GET IS OURS
----------------------------------------------------------------------------
``members`` is a JSON array of normalised email addresses, refreshed wholesale
by the IdP on POST/PUT (last-write-wins). Persisting the roster is honest
reporting - the platform holds no user-to-group relation table and inventing one
would duplicate the IdP's own state. The RELATIONAL column is ``role``: the
closed vocabulary CHECK below, identical to 041/045, because it feeds the
authorization decision and a misspelling there would grant nothing quietly.

NO ROW LEVEL SECURITY - DELIBERATE, AND THE SAME ARGUMENT 041 MADE
------------------------------------------------------------------
``scim_tokens`` is looked up BY ITS HASH before any tenant context exists: the
whole point of the table is to answer "which organisation does this bearer
belong to?". A policy keyed on ``app.current_org_id`` would deadlock that
question, exactly as it would for ``organizations`` / ``org_memberships`` /
``invitations`` (043's ``EXCLUDED_FROM_RLS``). Isolation is therefore structural
instead: every statement in ``platform/backend/scim/`` names ``org_id``
explicitly, sourced from the VERIFIED token and never from a request field.
``scim_groups`` follows suit so one pool and one rule serve the pair. Operators
who want belt-and-braces RLS can add it later without a data migration.

SHAPE follows 041/044/045: plain SQL for PostgreSQL 15, ``CREATE TABLE IF NOT
EXISTS`` so the revision replays harmlessly, ``IF NOT EXISTS`` indexes,
application-generated UUIDs, ``TIMESTAMP WITH TIME ZONE`` for moments.

NUMBERING NOTE (recomputed at authoring time, as WORKSPACE-CONVENTIONS.md demands)
----------------------------------------------------------------------------------
``.venv/bin/python -m alembic heads`` reported ``045`` (idp_group_mappings,
F8.7) as the sole head and ``ls migrations/versions`` topped out at
``045_idp_group_mappings.py``, so this revision takes ``046`` and chains onto
``045``. Alembic walks LINKS, not numerals - whoever lands next relinks.
"""

from alembic import op

# revision identifiers
revision = "046"
down_revision = "045"
branch_labels = None
depends_on = None

#: Closed role vocabulary - byte-identical to 041/045 and to
#: ``repositories.org_repository.ORG_ROLES`` / ``services.idp_group_mapping.MAPPABLE_ROLES``.
_ROLE_CHECK = "CHECK (role IN ('owner', 'admin', 'member', 'viewer'))"


def upgrade() -> None:
    # ------------------------------------------------------------------
    # scim_tokens - the org-scoped bearer credential (hash at rest)
    # --------------------------------------------------------------
    # ``token_hash`` is SHA-256 of the plaintext the admin saw exactly once;
    # ``token_hint`` is a short NON-secret prefix so an operator can tell two
    # rotated tokens apart in a listing without exposing either. Revocation is
    # a timestamp, never a DELETE: the audit trail outlives the credential.
    op.execute("""
        CREATE TABLE IF NOT EXISTS scim_tokens (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            org_id UUID NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
            name VARCHAR(255) NOT NULL,
            token_hash VARCHAR(64) NOT NULL UNIQUE,
            token_hint VARCHAR(32) NOT NULL DEFAULT '',
            created_by VARCHAR(255),
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            last_used_at TIMESTAMP WITH TIME ZONE,
            revoked_at TIMESTAMP WITH TIME ZONE
        );
    """)
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_scim_tokens_org_id ON scim_tokens (org_id);"
    )
    # One LIVE credential per name: re-issuing ``okta-production`` supersedes the
    # previous row instead of stacking twins that an operator cannot disambiguate.
    # Scoped to the predicate so revoked history accumulates freely.
    op.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS ux_scim_tokens_live_org_name
        ON scim_tokens (org_id, name)
        WHERE revoked_at IS NULL;
    """)

    # ------------------------------------------------------------------
    # scim_groups - the tenant's SCIM groups and the role each confers
    # --------------------------------------------------------------
    op.execute(f"""
        CREATE TABLE IF NOT EXISTS scim_groups (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            org_id UUID NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
            display_name VARCHAR(255) NOT NULL,
            external_id VARCHAR(255),
            role VARCHAR(32) NOT NULL DEFAULT 'member' {_ROLE_CHECK},
            members JSON NOT NULL DEFAULT '[]'::json,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        );
    """)
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_scim_groups_org_id ON scim_groups (org_id);"
    )
    # Case-sensitive uniqueness mirrors 045's stance: folding case variants onto
    # one row is a WRITER concern (``scim.tokens``/``scim.provisioning`` normalise
    # before inserting), not something baked into the schema.
    op.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS ux_scim_groups_org_display
        ON scim_groups (org_id, display_name);
    """)


def downgrade() -> None:
    # Reverse order; children first is moot here (no FK between the two), but
    # grouping the pair keeps the reversal legible.
    op.execute("DROP INDEX IF EXISTS ux_scim_groups_org_display;")
    op.execute("DROP INDEX IF EXISTS ix_scim_groups_org_id;")
    op.execute("DROP TABLE IF EXISTS scim_groups;")

    op.execute("DROP INDEX IF EXISTS ux_scim_tokens_live_org_name;")
    op.execute("DROP INDEX IF EXISTS ix_scim_tokens_org_id;")
    op.execute("DROP TABLE IF EXISTS scim_tokens;")
