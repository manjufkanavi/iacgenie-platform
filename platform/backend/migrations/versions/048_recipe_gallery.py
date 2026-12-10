# SPDX-License-Identifier: MPL-2.0
"""Recipe gallery + marketplace groundwork (P5.6): ownership, visibility,
moderation, ratings and version lineage on the F3.2 ``recipes`` catalog.

Revision ID: 048

Revises: 047

WHAT CHANGES AND WHY
--------------------
Migration 015 created ``recipes`` as a PRIVATE warehouse for the Architect
agent: rows were seeded from the curated file catalog and read by the agent
only. P5.6 evolves the same table into a browsable GALLERY - community
submission, moderation, ratings, versioning and org-scoped audiences - without
breaking the constrained-generation doctrine that motivated 015:

* ``org_id`` (UUID, NULLABLE, FK -> organizations.id) - WHOSE recipe this is.
  NULL keeps the platform-curated seeds tenant-less forever; community rows
  carry the submitting org so ``visibility='org'`` rows have an audience.
* ``visibility`` ('private' | 'org' | 'public', default 'private') - the
  AUDIENCE. Conservative default: a brand-new row is invisible until its
  author widens it AND moderation clears it. The CHECK is probed through
  ``pg_constraint`` because CHECK has no IF NOT EXISTS (technique of 013/015).
* ``moderation_status`` ('pending' | 'approved' | 'rejected', default
  'pending') + ``moderated_at`` / ``moderated_by`` - the COMMUNITY SUBMISSION
  funnel. Nothing user-authored reaches the gallery without approval; the moderator
  and the moment are stamped on the row, not buried in an audit log far away.
* ``submitted_by`` (VARCHAR, NULLABLE) - the contributing user id. NULL marks
  platform-curated rows, which the backfill below promotes to public+approved:
  shipping a recipe through the repo review IS its moderation.
* ``category`` (VARCHAR, NULLABLE) - coarse shelf label for browse facets.
* ``version`` (INTEGER, default 1) + ``parent_recipe_id`` (self-FK) - LINEAGE.
  A new version INSERTS a fresh row pointing at its predecessor; nothing is
  overwritten, so every released parameterization stays reproducible. The
  gallery derives "current head" as ``NOT EXISTS (approved child)`` - a
  pending or rejected child never blanks the shelf while re-review is in
  flight, and an approved child retires its parent automatically.
* ``rating_avg`` / ``rating_count`` - denormalised aggregates served straight
  off the card; the authoritative rows live in :table:`recipe_ratings`.

:table:`recipe_tags` normalises tags into ``(recipe_id, tag)`` pairs: tagging
is many-to-many, the composite PK makes duplicates impossible, and the tag
index backs "everything tagged X" without JSON-array archaeology.

:table:`recipe_ratings` stores one vote per user per recipe -
``UNIQUE (recipe_id, user_id)`` is the enforcement, not a hope - with a 1-5
CHECK range. Aggregates on ``recipes`` are recomputed from this table on every
write, so they can lag in presentation but never contradict the votes.

MARKETPLACE PUBLISHING IS DELIBERATELY ABSENT. Publishing to an external
marketplace is an EE candidate (ee/README.md backlog): the core gallery ends
at the moderated row; the promote-on-approve hook lives in
``services/recipe_marketplace.py`` as a registered-sink seam, inert by default.

Backward compatibility: every added column is nullable or defaulted, so the
Architect agent's seeding/upsert path (015) and every existing reader keep
working untouched. Plain idempotent SQL for PostgreSQL 15
(``IF NOT EXISTS`` everywhere it exists), shade of 015/041/047.

NUMBERING NOTE (recomputed at authoring time, as WORKSPACE-CONVENTIONS.md demands)
----------------------------------------------------------------------------------
``.venv/bin/python -m alembic heads`` reported ``047`` (slack_teams_alert_
channels, P5.5) as the sole head, so this revision takes ``048`` and chains onto
``047``. Alembic walks LINKS, not numerals - whoever lands next relinks.
"""

from alembic import op

# revision identifiers
revision = "048"
# Chains onto the tip present on the tree at authoring time: 047
# (slack_teams_alert_channels, P5.5). Verified via `alembic heads`, not
# inherited - alembic links by ID, never by filename order.
down_revision = "047"
branch_labels = None
depends_on = None


_VISIBILITY_CHECK = "recipes_visibility_allowed"
_MODERATION_CHECK = "recipes_moderation_status_allowed"
_RATING_VALUE_CHECK = "recipe_ratings_value_range"
_ORG_FKEY = "recipes_org_id_fkey"
_PARENT_FKEY = "recipes_parent_recipe_id_fkey"


def _add_check(table: str, constraint: str, expression: str) -> None:
    """Add a named CHECK constraint iff absent (CHECK lacks IF NOT EXISTS)."""
    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = '{constraint}'
            ) THEN
                ALTER TABLE {table}
                    ADD CONSTRAINT {constraint} CHECK ({expression});
            END IF;
        END
        $$;
    """)


def _add_foreign_key(table: str, constraint: str, definition: str) -> None:
    """Add a named FK iff absent (same probe-as-name technique)."""
    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = '{constraint}'
            ) THEN
                ALTER TABLE {table} ADD CONSTRAINT {constraint} {definition};
            END IF;
        END
        $$;
    """)


def upgrade() -> None:
    # ------------------------------------------------------------------
    # recipes - ownership / visibility / moderation / rating / lineage
    # ------------------------------------------------------------------
    # UUID, not VARCHAR: organizations.id is UUID (041) and the FK demands
    # type agreement. NULLABLE because curated platform recipes belong to NO
    # tenant; the backfill below never touches them.
    op.execute("ALTER TABLE recipes ADD COLUMN IF NOT EXISTS org_id UUID;")
    op.execute(
        "ALTER TABLE recipes ADD COLUMN IF NOT EXISTS "
        "visibility VARCHAR NOT NULL DEFAULT 'private';"
    )
    op.execute(
        "ALTER TABLE recipes ADD COLUMN IF NOT EXISTS "
        "moderation_status VARCHAR NOT NULL DEFAULT 'pending';"
    )
    op.execute("ALTER TABLE recipes ADD COLUMN IF NOT EXISTS moderated_at TIMESTAMP;")
    op.execute("ALTER TABLE recipes ADD COLUMN IF NOT EXISTS moderated_by VARCHAR;")
    op.execute("ALTER TABLE recipes ADD COLUMN IF NOT EXISTS submitted_by VARCHAR;")
    op.execute("ALTER TABLE recipes ADD COLUMN IF NOT EXISTS category VARCHAR;")
    op.execute("ALTER TABLE recipes ADD COLUMN IF NOT EXISTS version INTEGER NOT NULL DEFAULT 1;")
    op.execute("ALTER TABLE recipes ADD COLUMN IF NOT EXISTS parent_recipe_id VARCHAR;")
    # Aggregates ride on the row so a gallery card costs ONE read. NUMERIC
    # (not FLOAT): averages are displayed money-adjacent statistics and the
    # rounding must be deterministic across restarts.
    op.execute(
        "ALTER TABLE recipes ADD COLUMN IF NOT EXISTS "
        "rating_avg NUMERIC(4, 2) NOT NULL DEFAULT 0;"
    )
    op.execute(
        "ALTER TABLE recipes ADD COLUMN IF NOT EXISTS "
        "rating_count INTEGER NOT NULL DEFAULT 0;"
    )

    # BACKFILL: rows that predate the gallery were shipped through repository
    # review (the file catalog under services/architect/seeds) - that IS their
    # moderation. Promote exactly those (submitted_by IS NULL) to the public
    # shelf; everything created afterwards enters as pending/private by virtue
    # of the column defaults. Idempotent: re-running converges to the same
    # state and never demotes a row a moderator has since touched.
    op.execute(
        "UPDATE recipes SET visibility = 'public', moderation_status = 'approved' "
        "WHERE submitted_by IS NULL;"
    )

    _add_foreign_key(
        "recipes", _ORG_FKEY,
        "FOREIGN KEY (org_id) REFERENCES organizations (id)",
    )
    _add_foreign_key(
        "recipes", _PARENT_FKEY,
        "FOREIGN KEY (parent_recipe_id) REFERENCES recipes (id)",
    )
    _add_check("recipes", _VISIBILITY_CHECK, "visibility IN ('private', 'org', 'public')")
    _add_check(
        "recipes", _MODERATION_CHECK,
        "moderation_status IN ('pending', 'approved', 'rejected')",
    )

    # Access patterns: the gallery browses by (visibility, status); the
    # moderation queue scans status; lineage walks parent pointers; facets read
    # category; the "my recipes" tab reads submitted_by.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_recipes_visibility_status "
        "ON recipes (visibility, moderation_status);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_recipes_org_id ON recipes (org_id);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_recipes_parent_recipe_id "
        "ON recipes (parent_recipe_id);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_recipes_category ON recipes (category);"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_recipes_submitted_by "
        "ON recipes (submitted_by);"
    )

    # ------------------------------------------------------------------
    # recipe_tags - normalised many-to-many tagging
    # ------------------------------------------------------------------
    op.execute("""
        CREATE TABLE IF NOT EXISTS recipe_tags (
            recipe_id VARCHAR NOT NULL,
            tag VARCHAR NOT NULL,
            PRIMARY KEY (recipe_id, tag)
        )
    """)
    # "everything tagged X" is the tag-cloud/browse entry point; the leading
    # column must be the TAG for that scan to be an index hit.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_recipe_tags_tag ON recipe_tags (tag);"
    )

    # ------------------------------------------------------------------
    # recipe_ratings - one vote per user per recipe, 1..5
    # ------------------------------------------------------------------
    # Keys are application-generated VARCHAR ids (house style since 0001);
    # the UNIQUE pair - not application politeness - is what makes a second
    # vote an UPSERT instead of a duplicate.
    op.execute("""
        CREATE TABLE IF NOT EXISTS recipe_ratings (
            id VARCHAR NOT NULL,
            recipe_id VARCHAR NOT NULL,
            user_id VARCHAR NOT NULL,
            value INTEGER NOT NULL,
            created_at TIMESTAMP,
            updated_at TIMESTAMP,
            PRIMARY KEY (id),
            UNIQUE (recipe_id, user_id),
            FOREIGN KEY (recipe_id) REFERENCES recipes (id)
        )
    """)
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_recipe_ratings_recipe_id "
        "ON recipe_ratings (recipe_id);"
    )
    _add_check("recipe_ratings", _RATING_VALUE_CHECK, "value BETWEEN 1 AND 5")


def downgrade() -> None:
    # Children first, then the widened columns - exact inverse of the upgrade.
    op.execute("DROP TABLE IF EXISTS recipe_ratings;")
    op.execute("DROP TABLE IF EXISTS recipe_tags;")
    # Constraints die with their tables/columns; drop the surviving ones by
    # name first so the column drops cannot be blocked.
    op.execute(f"ALTER TABLE recipes DROP CONSTRAINT IF EXISTS {_PARENT_FKEY};")
    op.execute(f"ALTER TABLE recipes DROP CONSTRAINT IF EXISTS {_ORG_FKEY};")
    op.execute(f"ALTER TABLE recipes DROP CONSTRAINT IF EXISTS {_MODERATION_CHECK};")
    op.execute(f"ALTER TABLE recipes DROP CONSTRAINT IF EXISTS {_VISIBILITY_CHECK};")
    for column in (
        "rating_count",
        "rating_avg",
        "parent_recipe_id",
        "version",
        "category",
        "submitted_by",
        "moderated_by",
        "moderated_at",
        "moderation_status",
        "visibility",
        "org_id",
    ):
        op.execute(f"ALTER TABLE recipes DROP COLUMN IF EXISTS {column};")
