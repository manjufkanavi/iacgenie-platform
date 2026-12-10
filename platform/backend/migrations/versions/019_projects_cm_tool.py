# SPDX-License-Identifier: MPL-2.0
"""Projects pick a configuration manager: ``projects.cm_tool`` (EVOLUTION-PLAN F1.3).

Revision ID: 019

Revises: 017

WHY THE CHOICE LIVES ON THE PROJECT ROW
---------------------------------------
Migration 017 taught the platform HOW to talk to a configuration manager
(``cm_bindings`` / ``cm_runs`` driven by :mod:`services.cm_runner`). What it did
NOT decide is WHETHER a given project wants configuration management at all.
That decision belongs to the project, not to the pipeline invocation: the same
stack deployed into staging and into production should not have to declare the
tool twice, and an operator who picks ``ansible`` for a project expects every
later deploy to converge it.

So ``projects.cm_tool`` is the SINGLE switch the pipeline reads. Its value
decides the shape of the run:

* ``'none'`` (the default, and what every pre-existing project gets) - the
  pipeline ends at APPLY exactly as it did before this revision existed;
* ``'ansible'`` | ``'chef'`` | ``'puppet'`` - the pipeline grows the optional
  CONFIGURE and VERIFY stages wired in F1.3, which resolve a
  :table:`cm_bindings` row for the project and drive the pinned runner image.

WHY NOT NULL
------------
NULL would force every consumer to distinguish "unset" from "explicitly none"
while meaning the SAME thing operationally. A NOT NULL column with a ``'none'``
default makes the existing rows correct on arrival and removes the branch.

THE VOCABULARY IS PINNED TWICE, ON PURPOSE
------------------------------------------
:column:`projects.cm_tool` repeats the CHECK constraint that guards
:column:`cm_bindings.cm_type` (migration 017). The duplication is deliberate:
the binding table constrains rows the API writes directly, this one constrains
the value a USER chooses in settings, and both boundaries must reject a typo
loudly. Adding a tool is a coordinated change - extend this CHECK, the binding
CHECK, :data:`services.cm_runner.SUPPORTED_CM_TYPES` and the validator in
:data:`routers.crud` in the same breath.

Shape follows migrations 013/017/018 exactly: plain SQL for PostgreSQL 15
(``ADD COLUMN IF NOT EXISTS`` for the column, which is replay-safe on its own),
plus the named ``pg_constraint`` probe for the CHECK, which has no
``IF NOT EXISTS`` spelling. Like its neighbours the constraint name is written
UNQUOTED, so PostgreSQL folds it to ``projects_cmtoolallowed``; reverting through
``alembic downgrade -1`` and upgrading again is therefore the reliable way to
replay this revision in place.
"""

from alembic import op

# revision identifiers
revision = "019"
down_revision = "017"  # 018 (drift) deferred to F2.4; chain skips the gap
branch_labels = None
depends_on = None


#: Name of the vocabulary CHECK on ``projects.cm_tool``. Named so the guarded DO
#: block below can detect it on replay (CHECK has no ``IF NOT EXISTS`` form).
_CM_TOOL_CONSTRAINT = "projects_cmToolAllowed"

#: Tool vocabulary. Mirrors services/cm_runner.SUPPORTED_CM_TYPES plus the
#: explicit "no configuration management" sentinel stored as the column default.
_CM_TOOLS = "'none', 'ansible', 'chef', 'puppet'"

#: Sentinel value written for every project that predates this revision.
_DEFAULT_CM_TOOL = "none"


def upgrade() -> None:
    # ------------------------------------------------------------------
    # projects.cm_tool - the per-project configuration-manager choice
    # ------------------------------------------------------------------
    # NOT NULL DEFAULT 'none': pre-existing projects keep behaving exactly as
    # they did before F1.3 (their pipelines stop at APPLY), and readers never
    # branch on NULL-versus-empty.
    op.execute(
        "ALTER TABLE projects "
        "ADD COLUMN IF NOT EXISTS cm_tool VARCHAR NOT NULL "
        f"DEFAULT '{_DEFAULT_CM_TOOL}'"
    )

    # Same probe-as-guard technique as migrations 013/018: a typo ('anisible')
    # must fail on WRITE rather than mint a silent fifth state that the
    # pipeline would interpret as "managed by something unknown".
    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = '{_CM_TOOL_CONSTRAINT}'
            ) THEN
                ALTER TABLE projects
                    ADD CONSTRAINT {_CM_TOOL_CONSTRAINT}
                    CHECK (cm_tool IN ({_CM_TOOLS}));
            END IF;
        END
        $$;
    """)


def downgrade() -> None:
    # Constraint first, then the column: dropping the column underneath its
    # constraint would leave the guard dangling. Reverting discards every
    # project's configuration-management choice - irreversible by nature, and
    # worth saying out loud.
    op.execute(
        f"ALTER TABLE projects DROP CONSTRAINT IF EXISTS {_CM_TOOL_CONSTRAINT}"
    )
    op.execute("ALTER TABLE projects DROP COLUMN IF EXISTS cm_tool")
