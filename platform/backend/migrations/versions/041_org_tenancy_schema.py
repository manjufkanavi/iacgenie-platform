# SPDX-License-Identifier: MPL-2.0
"""Org tenancy schema (F8.1): organizations, memberships, invitations,
project role overrides, and ``projects.org_id`` with a default-org backfill.

Revision ID: 041

Revises: 040

WHY THESE TABLES EXIST
----------------------
F8 turns a single-operator platform into a MULTI-USER one. Keycloak stays the
AUTHENTICATION layer - sessions, tokens, identities - while org membership,
invites and roles live HERE, in the app DB, as the authorization source of
truth (EVOLUTION-PLAN §F8 design 1). Mapping IdP groups onto tenancy would tie
every self-hosted Keycloak ceremony to a product decision, so the platform owns
the answer to "who is in which organisation, and what may they do?".

Four tables and one column, all of them NEW:

    organizations          id, name, slug, plan, created_at
    org_memberships        org_id, user_id, role            (UNIQUE org+user)
    invitations            org_id, project_id?, email, role, token_hash,
                           expires_at, accepted_at, revoked_at
    project_role_overrides user_id, project_id, role        (UNIQUE user+proj)
    projects.org_id        UUID FK -> organizations (nullable for now)

WHAT MAKES THIS REVISION SAFE TO LAND EARLY
-------------------------------------------
It is STRICTLY ADDITIVE. Row-Level Security is deliberately NOT enabled here:
policies are meaningless until every writer path stamps ``org_id``, so they ship
with F8.2 on top of this skeleton. Likewise no router consumes these tables yet
(that is F8.5) - landing the schema first lets the tenancy cards build on a
stable foundation instead of racing a moving one.

Because the column starts NULLABLE, tightening it to NOT NULL is a later,
separate decision taken once writers are proven; this revision refuses to guess.

REAL FOREIGN KEYS, ON PURPOSE
-----------------------------
The F2 families (021/023/034/036/038/039/040) keep references SOFT because they
are append-only ANALYTICS: a worker must never lose a row to referential
policing, and a March snapshot stays meaningful after the events it counted are
triaged away. These tables are the opposite grain - they ARE the authorization
decision - so integrity wins and the links are hard:

* deleting an organization cascades its memberships, invitations and (through
  the project) its overrides, leaving no half-owned principals behind;
* ``projects.org_id`` is ``ON DELETE RESTRICT`` so an organisation cannot
  dissolve out from under the projects it contains;
* ``user_id``/``project_id`` are ``VARCHAR(255)`` because ``users.id`` and
  ``projects.id`` have been application-generated VARCHAR since 0001 - the
  bounding length is declared on OUR side, never retro-fitted onto theirs;
* organisation ids are UUID throughout, including the deterministic backfill
  constant below.

IDs are UUID here rather than the house VARCHAR hex because these rows are
created by authenticated actors at human rate, not by a high-volume writer, and
a tenant key benefits from being unguessable and globally unique.

ROLE VOCABULARIES ARE ENFORCED, UNLIKE THEIR ANALYTICS COUSINS
--------------------------------------------------------------
034/036 keep enum-shaped statuses in DOCUMENTATION rather than CHECK clauses:
an analytics writer must never stall a pipeline over a spelling nit. Role
columns sit on the other side of that line - they FEED the authorization
decision, so a misspelled role would be stored smiling and then grant
nothing, the quietest failure mode there is. Hence three CHECK constraints,
with the same closed vocabulary mirrored in
:mod:`repositories.org_repository` (``ORG_ROLES``) so bad input is refused
in Python before the database is ever consulted.

THE PARTIAL UNIQUE INDEX IS A PRODUCT DECISION
----------------------------------------------
``ux_invitations_pending_org_email`` makes (org_id, email) unique WHILE an
invitation is pending. Two admins inviting the same address therefore collapse
into one live invite instead of spamming two emails, and a resend refreshes that
row in place. Scoping the predicate to ``accepted_at IS NULL AND revoked_at IS
NULL`` keeps history intact: consumed and withdrawn invites accumulate freely,
so the audit trail of who was asked when survives.

Only the SHA-256 DIGEST of the emailed link token is stored (written by
:mod:`repositories.org_repository`); the plaintext leaves the system exactly
once, inside the invite email.

BACKFILL - FOLDING THE PRE-TENANCY INSTALL BASE IN
--------------------------------------------------
Every existing deployment has users and projects but no concept of an
organisation. Rather than leave that population ownerless when RLS arrives, the
revision creates ONE default organisation with a FIXED uuid and slug
``default``, points every existing project at it, and admits every existing
user - PROJECT CREATORS become ``owner``, everybody else ``member`` - so no
pre-tenancy principal is orphaned. Each statement is idempotent, so replaying
the revision converges instead of duplicating.

SHAPE follows 034/036/039/040: plain SQL for PostgreSQL 15, ``CREATE TABLE IF NOT
EXISTS`` so the revision replays harmlessly, ``IF NOT EXISTS`` indexes,
``ON CONFLICT`` for the backfill, ``TIMESTAMP WITH TIME ZONE`` for moments.

NUMBERING NOTE (verified at implementation time, as WORKSPACE-CONVENTIONS.md demands)
------------------------------------------------------------------------------------
The draft of this card was carried as ``013_org_tenancy_schema`` - written before
the F-series settled, and since COLLIDING with the committed ``013_cloud_seams``.
At authoring time ``.venv/bin/python -m alembic heads`` reported ``040`` as the
sole head and ``ls migrations/versions`` topped out at
``040_shadow_infra_snapshots``, so this revision takes the next free numeral,
``041``, and chains onto ``040``. As always ALEMBIC WALKS LINKS, NOT NUMERALS:
whoever lands last relinks - if a parallel workstream stacks above ``040`` before
this merges, re-point ``down_revision`` at whichever head actually replaces it
rather than forking the graph beside it.
"""

from alembic import op

# revision identifiers
revision = "041"
# Chains onto the TIP PRESENT ON THE TREE when this was authored: 040
# (shadow_infra_snapshots, F2.9). Recomputed via `alembic heads`, not inherited
# from the draft's stale "012" - alembic links by ID, never by filename order
# (WORKSPACE-CONVENTIONS.md). Whoever lands after us relinks.
down_revision = "040"
branch_labels = None
depends_on = None

#: Fixed identifier of the backfilled default organisation. Deterministic so
#: replays converge and operators can reference it without querying.
DEFAULT_ORG_ID = "00000000-0000-0000-0000-00000000f801"

#: Closed role vocabulary shared by memberships, invitations and overrides.
#: Mirrored in Python by ``repositories.org_repository.ORG_ROLES``.
_ROLE_CHECK = "CHECK (role IN ('owner', 'admin', 'member', 'viewer'))"


def upgrade() -> None:
    # ------------------------------------------------------------------
    # organizations - the tenant root
    # --------------------------------------------------------------
    # ``slug`` is the human-facing handle (URLs, the default-org lookup);
    # ``plan`` parks the tier F9 licensing will bill against.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS organizations (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            name VARCHAR(255) NOT NULL,
            slug VARCHAR(255) NOT NULL UNIQUE,
            plan VARCHAR(64) NOT NULL DEFAULT 'free',
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        );
        """
    )

    # ------------------------------------------------------------------
    # org_memberships - the org-scoped authorization source of truth
    # --------------------------------------------------------------
    # Tenant id participates in the UNIQUE constraint on purpose: constraint
    # checks BYPASS RLS (F8.2), so a duplicate-key error raised across tenants
    # would otherwise leak the existence of another org's membership.
    op.execute(f"""
        CREATE TABLE IF NOT EXISTS org_memberships (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            org_id UUID NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
            user_id VARCHAR(255) NOT NULL REFERENCES users (id) ON DELETE CASCADE,
            role VARCHAR(32) NOT NULL DEFAULT 'member' {_ROLE_CHECK},
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            UNIQUE (org_id, user_id)
        );
    """)
    # Member roster read ("show me this org"), and the reverse read
    # ("what am I a member of") - both are per-request hot paths once F8.5 lands.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_org_memberships_org_id "
        "ON org_memberships (org_id);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_org_memberships_user_id "
        "ON org_memberships (user_id);"
    )

    # ------------------------------------------------------------------
    # invitations - expiring, single-use email invites
    # --------------------------------------------------------------
    # ``project_id`` is OPTIONAL: most invites admit someone to the ORGANISATION;
    # the narrower case invites them straight into one workspace with a role
    # attached. Nullable beats an invented sentinel, which would make "org-wide"
    # unmatchable.
    op.execute(f"""
        CREATE TABLE IF NOT EXISTS invitations (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            org_id UUID NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
            project_id VARCHAR(255) REFERENCES projects (id) ON DELETE CASCADE,
            email VARCHAR(255) NOT NULL,
            role VARCHAR(32) NOT NULL DEFAULT 'member' {_ROLE_CHECK},
            token_hash VARCHAR(64) NOT NULL UNIQUE,
            invited_by VARCHAR(255),
            expires_at TIMESTAMP WITH TIME ZONE NOT NULL,
            accepted_at TIMESTAMP WITH TIME ZONE,
            revoked_at TIMESTAMP WITH TIME ZONE,
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW()
        );
    """)
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_invitations_org_id ON invitations (org_id);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_invitations_email ON invitations (email);"
    )
    # Collapse simultaneous PENDING invites for the same org+email: a resend
    # UPSERTs onto this index instead of stacking duplicates. Historical and
    # consumed rows fall outside the predicate and are untouched.
    op.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS ux_invitations_pending_org_email
        ON invitations (org_id, email)
        WHERE accepted_at IS NULL AND revoked_at IS NULL;
    """)

    # ------------------------------------------------------------------
    # project_role_overrides - per-project elevation/demotion layered on
    # top of the org-level membership role (F8 permissions model)
    # --------------------------------------------------------------
    op.execute(f"""
        CREATE TABLE IF NOT EXISTS project_role_overrides (
            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            user_id VARCHAR(255) NOT NULL REFERENCES users (id) ON DELETE CASCADE,
            project_id VARCHAR(255) NOT NULL REFERENCES projects (id) ON DELETE CASCADE,
            role VARCHAR(32) NOT NULL {_ROLE_CHECK},
            granted_by VARCHAR(255),
            created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
            UNIQUE (user_id, project_id)
        );
    """)
    # "Who has an override on THIS project" - the read the project ACL resolves.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_project_role_overrides_project_id "
        "ON project_role_overrides (project_id);"
    )

    # ------------------------------------------------------------------
    # projects.org_id - the project's home tenant
    # --------------------------------------------------------------
    # NULLABLE FOR NOW. Tightening to NOT NULL ships with the F8.2 RLS rollout,
    # once every writer path provably stamps the column. ON DELETE RESTRICT
    # keeps an organisation from dissolving out from under its projects.
    op.execute(
        "ALTER TABLE projects ADD COLUMN IF NOT EXISTS org_id "
        "UUID REFERENCES organizations (id) ON DELETE RESTRICT;"
    )
    op.execute("CREATE INDEX IF NOT EXISTS ix_projects_org_id ON projects (org_id);")

    # ------------------------------------------------------------------
    # Backfill - fold the pre-tenancy install base into one default org
    # --------------------------------------------------------------
    # Idempotent: an existing 'default' slug (however it was minted) short-circuits
    # the insert, and ON CONFLICT absorbs a concurrent replay.
    op.execute(f"""
        INSERT INTO organizations (id, name, slug, plan)
        VALUES ('{DEFAULT_ORG_ID}', 'Default Organization', 'default', 'free')
        ON CONFLICT DO NOTHING;
    """)
    op.execute(f"""
        UPDATE projects
        SET org_id = '{DEFAULT_ORG_ID}'::uuid
        WHERE org_id IS NULL;
    """)
    # Project creators become OWNERS of the default org; every other existing
    # user joins as MEMBER. Replay-safe via ON CONFLICT, so a partially-applied
    # backfill finishes itself rather than double-admitting anybody.
    op.execute(f"""
        INSERT INTO org_memberships (org_id, user_id, role)
        SELECT '{DEFAULT_ORG_ID}'::uuid, u.id,
               CASE WHEN creators.user_id IS NOT NULL THEN 'owner' ELSE 'member' END
        FROM users u
        LEFT JOIN (SELECT DISTINCT user_id FROM projects) creators
               ON creators.user_id = u.id
        ON CONFLICT (org_id, user_id) DO NOTHING;
    """)


def downgrade() -> None:
    # Removes the ENTIRE tenancy footprint: every organisation, membership,
    # invite and override, plus the projects column that pointed at them. There
    # is no data to preserve here - nothing wrote to these tables before F8.5 -
    # but the loss is stated plainly: rolling back discards who was admitted,
    # and the pre-F8 world had no such notion to fall back on. Indexes are
    # dropped explicitly for readability even though the table drops would take
    # theirs along (ordering mirrors 034/039/040).
    op.execute("DROP INDEX IF EXISTS ix_projects_org_id;")
    op.execute("ALTER TABLE projects DROP COLUMN IF EXISTS org_id;")
    op.execute("DROP TABLE IF EXISTS project_role_overrides;")
    op.execute("DROP TABLE IF EXISTS invitations;")
    op.execute("DROP TABLE IF EXISTS org_memberships;")
    op.execute("DROP TABLE IF EXISTS organizations;")
