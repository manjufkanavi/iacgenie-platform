# SPDX-License-Identifier: MPL-2.0
"""Configuration Management: ``cm_bindings`` + ``cm_runs`` (EVOLUTION-PLAN F1.2).

Revision ID: 017

Revises: 016

WHAT CONFIGURATION MANAGEMENT ADDS TO THE PLATFORM
--------------------------------------------------
OpenTofu (F2) declares WHAT a fleet looks like; configuration management decides
HOW machines get and stay that way. This migration supplies the two tables the
F1.2 API surface (:mod:`routers.cm`) and its Celery executor
(:mod:`services.cm_runner`) need:

* :table:`cm_bindings` - the DECLARATION of intent: which tool manages this
  project's servers (``ansible`` | ``chef`` | ``puppet``), where those servers
  are (``inventory``), how to invoke the tool (``config``) and where its
  credentials live (``secret_ref``). One row per named binding, unique per
  ``(project_id, name)`` so a dashboard cannot accidentally fork "web-tier" into
  two competing truths.
* :table:`cm_runs` - the RECORD of every attempt: converged, verified or
  dry-run. Each row freezes the exact ``argv`` vector that was executed, the
  image tag it ran under, the exit code, a bounded log tail and timings.

WHY THE ARGV VECTOR IS STORED ON EVERY RUN
------------------------------------------
A configuration-management run mutates REAL machines. Six weeks later, when an
operator asks "what actually happened to prod-web-3?", the answer must be
reconstructable from the row alone: :column:`cm_runs.argv` is the literal
argument vector handed to ``docker run`` (never a shell string), and
:column:`cm_runs.image` names the PINNED runner image tag from
``infra/runner-images/versions.env``. Reproducing a run therefore means pulling
one tag and executing one argv - not archaeology through worker logs.

SECRETS LIVE BEHIND A POINTER, NEVER IN A ROW
---------------------------------------------
:column:`cm_bindings.secret_ref` holds an OpenBao KV PATH. The value is fetched
inside the worker at run time and handed to the runner container as a single
``CM_SECRET`` environment variable; it is never written to ``cm_runs``, never
returned by the API and never logged (house rule: paths and counts only). Storing
material next to a project id would turn a database dump into a credential leak.

LOG TAILS ARE BOUNDED ON PURPOSE
--------------------------------
:column:`cm_runs.log_tail` keeps the LAST 64 KB of merged stdout/stderr - enough
to diagnose a failure, far too little to let a chatty converge fill the database.
Full fidelity belongs to the WebSocket stream (:mod:`routers.ws_pipeline`), which
delivers every line as it happens; the row is the durable residue, not the tape.

Shape choices follow migrations 0001/012-016: VARCHAR ids carrying application-generated
UUID hex (no DB sequences), TIMESTAMP instants, JSONB only where the payload
genuinely evolves (inventories, configs, argv vectors, summaries). Plain,
idempotent SQL (``CREATE TABLE IF NOT EXISTS`` / ``CREATE INDEX IF NOT EXISTS``)
targeting PostgreSQL 15, so the revision stays safe to replay; CHECK constraints
have no ``IF NOT EXISTS`` form, hence the ``pg_constraint`` probe introduced by
migration 013.
"""

from alembic import op

# revision identifiers
revision = "017"
down_revision = "016"
branch_labels = None
depends_on = None


#: Supported configuration managers. Mirrored by services/cm_runner.py
#: (SUPPORTED_CM_TYPES) and by routers/cm.py (Literal[...] on BindingCreate).
_CM_TYPE_VALUES = "'ansible', 'chef', 'puppet'"

#: Run flavours recorded in ``cm_runs.kind``. ``dry-run`` rows are written by the
#: synchronous API path, ``converge``/``verify`` by the Celery tasks.
_RUN_KIND_VALUES = "'converge', 'verify', 'dry-run'"

#: Lifecycle of a run. ``cancelled`` is reserved for future cancellation support;
#: it is enumerated HERE so introducing it is not a schema change.
_RUN_STATUS_VALUES = "'queued', 'running', 'succeeded', 'failed', 'cancelled'"


def upgrade() -> None:
    # ------------------------------------------------------------------
    # cm_bindings - declarative intent, one row per managed binding
    # ------------------------------------------------------------------
    # JSONB (not JSON) because these payloads are QUERIED and filtered by the
    # API (host/group aggregation, argv auditing) and evolve independently of
    # the surrounding columns. Defaults are '{}' rather than NULL so consumers
    # never branch on "missing inventory" versus "empty inventory".
    op.execute("""
        CREATE TABLE IF NOT EXISTS cm_bindings (
            id          VARCHAR(64) PRIMARY KEY,
            project_id  VARCHAR(64) NOT NULL,
            name        VARCHAR(128) NOT NULL,
            cm_type     VARCHAR(16) NOT NULL,
            inventory   JSONB NOT NULL DEFAULT '{}'::jsonb,
            config      JSONB NOT NULL DEFAULT '{}'::jsonb,
            secret_ref  VARCHAR(256),
            enabled     BOOLEAN NOT NULL DEFAULT TRUE,
            created_by  VARCHAR(64),
            created_at  TIMESTAMP NOT NULL DEFAULT now(),
            updated_at  TIMESTAMP NOT NULL DEFAULT now(),
            CONSTRAINT uq_cm_bindings_project_name UNIQUE (project_id, name)
        )
    """)

    # Tool vocabulary pinned at the boundary: a binding claiming cm_type
    # 'saltstack' has no runner image (infra/runner-images/) and would fail
    # obscurely at execution time. Refusing it on insert is cheaper and louder.
    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'cm_bindings_cmTypeAllowed'
            ) THEN
                ALTER TABLE cm_bindings
                    ADD CONSTRAINT cm_bindings_cmTypeAllowed
                    CHECK (cm_type IN ({_CM_TYPE_VALUES}));
            END IF;
        END
        $$;
    """)

    # Bindings are listed per project constantly; the UNIQUE pair above already
    # backs that read, this one serves the "enabled bindings for project" filter
    # used by the inventory aggregator.
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_cm_bindings_project_enabled "
        "ON cm_bindings (project_id, enabled)"
    )

    # ------------------------------------------------------------------
    # cm_runs - the audit trail of every execution attempt
    # ------------------------------------------------------------------
    # NOTE: intentionally NO foreign key to cm_bindings. Deleting a binding must
    # not delete the evidence of what it once ran against real hardware; the
    # binding_id stays as a plain reference for exactly that reason.
    op.execute("""
        CREATE TABLE IF NOT EXISTS cm_runs (
            id              VARCHAR(64) PRIMARY KEY,
            project_id      VARCHAR(64) NOT NULL,
            binding_id      VARCHAR(64) NOT NULL,
            kind            VARCHAR(16) NOT NULL,
            status          VARCHAR(16) NOT NULL DEFAULT 'queued',
            image           VARCHAR(191),
            argv            JSONB,
            exit_code       INTEGER,
            log_tail        TEXT,
            summary         JSONB,
            celery_task_id  VARCHAR(64),
            error           VARCHAR(512),
            created_by      VARCHAR(64),
            started_at      TIMESTAMP,
            finished_at     TIMESTAMP,
            created_at      TIMESTAMP NOT NULL DEFAULT now()
        )
    """)

    # Kind and status are closed vocabularies: 'qued' or 'suceeded' must fail on
    # insert rather than become states no reader enumerates.
    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'cm_runs_kindAllowed'
            ) THEN
                ALTER TABLE cm_runs
                    ADD CONSTRAINT cm_runs_kindAllowed
                    CHECK (kind IN ({_RUN_KIND_VALUES}));
            END IF;
        END
        $$;
    """)
    op.execute(f"""
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint WHERE conname = 'cm_runs_statusAllowed'
            ) THEN
                ALTER TABLE cm_runs
                    ADD CONSTRAINT cm_runs_statusAllowed
                    CHECK (status IN ({_RUN_STATUS_VALUES}));
            END IF;
        END
        $$;
    """)

    # History is read as "the last N runs for this project", newest first; the
    # composite descending index serves exactly that page (DESC matches the ORDER
    # BY so the planner walks the index instead of sorting the table).
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_cm_runs_project_created "
        "ON cm_runs (project_id, created_at DESC)"
    )
    # Drill-in read: "everything this binding ever did".
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_cm_runs_binding ON cm_runs (binding_id)"
    )


def downgrade() -> None:
    # Constraints first (dropping a table would strand their intent), then the
    # run ledger, then the declarations. Indexes die with their tables.
    op.execute(
        "ALTER TABLE cm_runs DROP CONSTRAINT IF EXISTS cm_runs_statusAllowed"
    )
    op.execute("ALTER TABLE cm_runs DROP CONSTRAINT IF EXISTS cm_runs_kindAllowed")
    op.execute("DROP TABLE IF EXISTS cm_runs")
    op.execute(
        "ALTER TABLE cm_bindings DROP CONSTRAINT IF EXISTS cm_bindings_cmTypeAllowed"
    )
    op.execute("DROP TABLE IF EXISTS cm_bindings")
