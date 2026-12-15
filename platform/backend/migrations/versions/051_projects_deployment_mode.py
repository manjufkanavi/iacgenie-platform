# SPDX-License-Identifier: MPL-2.0
"""Projects pick a deployment target: ``projects.deployment_mode`` (kanban ST-3).

Revision ID: 051

Revises: 050

WHY THE CHOICE LIVES ON THE PROJECT ROW
---------------------------------------
Before this revision the AWS / LocalStack / Offline choice existed ONLY in the
browser (localStorage key ``iacgenie_deployment_mode``): invisible to the
backend, per-browser, and silently divergent between teammates and machines.
The safety-critical setting — "Simulation" must not surprise anyone — has to be
a property of the PROJECT, like ``cloud`` (013) and ``cm_tool`` (019) before it.
The pipeline invocation keeps sending ``metadata.deploymentMode`` per run; this
column is the durable SOURCE the frontend hydrates from (sim_target consumption
is a separate card, ST-4).

WHY NOT NULL
------------
NULL would force every consumer to distinguish "unset" from "explicitly aws"
while meaning the SAME thing operationally. ``'aws'`` is the production default
every pre-existing project carried implicitly (it was the browser default), so
existing rows are correct on arrival.

THE VOCABULARY IS PINNED TWICE, ON PURPOSE
------------------------------------------
The CHECK repeats the frontend EnvironmentModeSelector card ids and
``middleware/validation.DeploymentModeValue``: a typo ('LocalStack') must fail
loudly at BOTH boundaries instead of minting a silent fourth state that
simulation wiring would misread.

Shape follows migrations 013/019 exactly: plain SQL for PostgreSQL 15
(``ADD COLUMN IF NOT EXISTS`` for the column, replay-safe on its own), plus the
named ``pg_constraint`` probe for the CHECK, which has no ``IF NOT EXISTS``
spelling. Like 019 the constraint name is written UNQUOTED, so PostgreSQL folds
it to ``projects_deploymentmodeallowed``.
"""

from alembic import op

# revision identifiers
revision = "051"
down_revision = "050"
branch_labels = None
depends_on = None

#: Name of the vocabulary CHECK on ``projects.deployment_mode`` (folded to
#: lowercase by PostgreSQL, house style of 019). Named so the guarded DO block
#: can detect it on replay.
_DEPLOYMENT_MODE_CONSTRAINT = "projects_deploymentModeAllowed"

#: Target vocabulary. Mirrors the frontend EnvironmentModeSelector card ids and
#: middleware/validation.DeploymentModeValue.
_DEPLOYMENT_MODES = "'aws', 'localstack', 'offline'"

#: Value written for every project that predates this revision: production AWS,
#: which is what the browser default always was.
_DEFAULT_DEPLOYMENT_MODE = "aws"


def upgrade() -> None:
    # ------------------------------------------------------------------
    # projects.deployment_mode - the per-project deployment target
    # ------------------------------------------------------------------
    # NOT NULL DEFAULT 'aws': pre-existing projects keep behaving exactly as
    # they did before ST-3, and readers never branch on NULL-versus-value.
    op.execute(
        "ALTER TABLE projects "
        "ADD COLUMN IF NOT EXISTS deployment_mode VARCHAR NOT NULL "
        f"DEFAULT '{_DEFAULT_DEPLOYMENT_MODE}'"
    )

    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = '{_DEPLOYMENT_MODE_CONSTRAINT}'
            ) THEN
                ALTER TABLE projects
                    ADD CONSTRAINT {_DEPLOYMENT_MODE_CONSTRAINT}
                    CHECK (deployment_mode IN ({_DEPLOYMENT_MODES}));
            END IF;
        END
        $$;
    """)


def downgrade() -> None:
    # Constraint first, then the column: dropping the column underneath its
    # constraint would leave the guard dangling. Reverting discards every
    # project's deployment-target choice - irreversible by nature.
    op.execute(
        f"ALTER TABLE projects DROP CONSTRAINT IF EXISTS {_DEPLOYMENT_MODE_CONSTRAINT}"
    )
    op.execute("ALTER TABLE projects DROP COLUMN IF EXISTS deployment_mode")
