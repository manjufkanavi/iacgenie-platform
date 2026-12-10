# SPDX-License-Identifier: MPL-2.0
"""Versioned rollback artifact triads: ``rollback_artifacts`` (EVOLUTION-PLAN F7.9).

Revision ID: 031

Revises: 030

THE DESIGN SENTENCE THIS IMPLEMENTS
-----------------------------------
Step 6 of the F7 design ("Execute & rollback") asks for a *versioned artifact
snapshot (state + code + plan)* taken BEFORE an approved apply, so the one-click
rollback promised on the Proposal Card restores a WHOLE UNIT instead of guessing:
the state that was live at the moment the plan was drawn up, the HCL that
produced that plan, and the plan a human actually signed. This revision adds the
LEDGER for those triads - one row per snapshot, addressed by a dense per-project
sequence number - while the bytes themselves live in MinIO under
``<prefix>/_rollbacks/<project>/<stamp>-<uid8>/`` (or on the sandbox filesystem
when the F2.1 remote-state backend is switched off).

WHY A DEDICATED TABLE INSTEAD OF RIDING F2.3'S ``state_versions``
-----------------------------------------------------------------
``state_versions`` (migration 028) indexes STATE BYTES ONLY: one object key, one
digest, one trigger word. An F7.9 rollback needs THREE payloads bound to ONE
identity, plus the provenance of the approval that authorises the apply this
triad guards (``approved_plan_sha256``, ``apply_run_id``). Bolted onto 028 that
means either triplet columns nobody else in the schema understands, or a second
join-heavy satellite - and 028 is OWNED BY A DIFFERENT WORKSTREAM anyway (F2.3
ships its own service, router and nightly retention beat). Two narrow ledgers
cost a handful of duplicated digest columns and buy independent lifecycles: F2.3
prunes state versions on a 30-day/horizon policy, F7.9 artifacts are governed by
the proposal they protect. Neither has to migrate for the other.

COLUMN SEMANTICS (what the service in ``services/rollback_artifacts.py`` promises)
---------------------------------------------------------------------------------
* ``purpose`` - PINDED VOCABULARY via inline CHECK (replay safety, same trick as
  migrations 023/027/028): ``pre_apply`` = the triad captured before an approved
  apply this row protects; ``pre_restore`` = the SAFETY BACKUP taken AUTOMATICALLY
  immediately BEFORE a rollback executes, so that rolling back is itself
  reversible (undo-the-undo is a supported operation, not a hope).
* ``storage`` + ``locator`` - where the members live, and HOW to read the
  locator. ``minio`` => ``locator`` is an object-key PREFIX inside
  ``state_bucket``; ``fs`` => ``locator`` is a path RELATIVE to the tofu
  workspace root. Relative on purpose: server topology (mount points, hostnames,
  container layouts) must never leak into the database, or every dump becomes
  hostage to one machine's arrangement. Member names inside a locator are FIXED
  (``terraform.tfstate``, ``code.tar.gz``, ``plan.json``, ``manifest.json``) -
  the ledger does not store four more pointers for zero information gain.
* ``state_present`` FALSE with NULL ``state_sha256``/``state_size_bytes`` means
  THERE WAS NO PRIOR STATE - the very first apply of a brand-new stack. The row
  still exists, because the code and the plan matter even then (rolling forward
  from nothing is still a decision somebody made).
* ``code_sha256``/``code_size_bytes``/``code_file_count`` - digest and census of
  the HCL tarball (bounded by the same file-count and per-file caps the sandbox
  snapshot enforces, so a runaway workspace cannot inflate the bucket).
* ``plan_sha256``/``plan_size_bytes`` - the plan document captured alongside the
  apply. ``approved_plan_sha256`` is the SEMANTIC DIGEST OF THE APPROVED PLAN:
  the bindings-audit answer to "which approval authorised the apply this triad
  protects?". Nullable independently of ``plan_sha256`` - a triad can legitimately
  guard an apply whose plan predates caching.
* ``apply_run_id`` - soft link to the ``tofu_runs`` row of the guarded apply.
  Deliberately WITHOUT a foreign key: runs and artifacts are written by different
  waves (Celery worker vs API request) and a constraint would couple their
  lifetimes, exactly as migrations 023/027 argued for their own soft links.
* ``actor_uid`` - who asked for the capture (blank = automated/system).
* ``rolled_back_at``/``rolled_back_by`` - CONSUMPTION MARKERS recording precisely
  WHEN this triad was restored (and by whom), so "how often was this fix
  reverted?" is a query rather than an archaeology exercise.
* ``restored_from_id`` - on a ``pre_restore`` row, the artifact whose rollback
  TRIGGERED this backup; walking the chain reconstructs the undo history.
* ``retained_until`` - pruning horizon; NULL means KEEP. Reserved for a future
  retention beat task: F7.9 captures and restores, it does NOT prune (deleting a
  rollback point automatically is a policy decision, not a side effect).
* ``(project_id, artifact_seq)`` UNIQUE - sequences are dense and monotonic per
  project, so "artifact 7 of proj-42" means one thing. Concurrent writers race
  on ``MAX(artifact_seq) + 1`` and lose HERE; the service recomputes and retries
  ONCE rather than silently dropping a rollback point (same doctrine as 028).
* ``project_id`` cascades: a deleted project must not strand rows describing
  backups nobody can reach any more.

Shape follows migrations 013/016/017/019/022/023/025/027/028: plain idempotent
SQL for PostgreSQL 15 (``CREATE TABLE IF NOT EXISTS``), VARCHAR ids that are
application-generated UUID hex strings (no sequences - rows are inserted from
several processes and a client-visible identifier must not depend on a grant).

CHAIN NOTE: revision 031 revises 030 (F7.10 ``autonomy_ladder``), which revises
029 (F7.8 ``approval_flow``), which revises 028 (F2.3 ``state_versions``), which
revises 027 (F7.6 ``gate_results``). 028/029 are COMMITTED on origin/main; 030
landed from a parallel workstream. Alembic resolves IDS, not numerals: the chain
is LINEAR (027 <- 028 <- 029 <- 030 <- 031), one head. Verify with the
migration-chain test (``tests/unit/test_remediation_migration_chain.py``) or
``alembic heads`` - expect ``031`` alone.

NUMBERING COLLISION, RESOLVED WHILE AUTHORING: a parallel F7.10 workstream
claimed the SAME integer (030) in this shared checkout before this revision was
renumbered. F7.10 KEEPS 030 (its router/service code was already written against
that id); F7.9 yields and takes 031 revising 030 - only the identifier moved, no
column or index here changed. Announced on card t_fe5108e9 so neither side
renumber underneath the other; the chain test is the guard rail that notices.

THIS DOWNGRADE LOSES THE LEDGER, NOT THE ARTIFACTS: reverting drops the table, so
the triads already sitting in MinIO/on disk become undiscoverable through the API.
Deleting those objects would be an operator decision - this migration never
touches storage, the stance 025 and 028 took before it.
"""

from alembic import op

# revision identifiers
revision = "031"
# LINKAGE: alembic walks IDS, not filename order. 030 (F7.10 autonomy_ladder) is
# the current head in this tree; any sibling landing later chains onto THIS one.
down_revision = "030"
branch_labels = None
depends_on = None

#: Table this revision introduces. Spelled once so the CREATE and the two
#: downgrade DROPs can never drift apart.
_TABLE = "rollback_artifacts"


def upgrade() -> None:
    # ------------------------------------------------------------------
    # rollback_artifacts - one appended row per captured state+code+plan triad
    # ------------------------------------------------------------------
    # ``id`` is an application-generated UUID string (house practice), NOT a
    # SERIAL: captures originate in the API request path and in Celery tasks
    # alike, and a client-facing identifier must not depend on a sequence grant.
    op.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {_TABLE} (
            id                   VARCHAR PRIMARY KEY,
            project_id           VARCHAR NOT NULL
                                 REFERENCES projects(id) ON DELETE CASCADE,
            session_id           VARCHAR,
            artifact_seq         INTEGER NOT NULL,
            purpose              VARCHAR NOT NULL,
            storage              VARCHAR NOT NULL,
            locator              VARCHAR NOT NULL,
            state_bucket         VARCHAR,
            state_sha256         CHAR(64),
            state_size_bytes     BIGINT,
            state_present        BOOLEAN NOT NULL DEFAULT TRUE,
            code_sha256          CHAR(64) NOT NULL,
            code_size_bytes      BIGINT NOT NULL,
            code_file_count      INTEGER NOT NULL DEFAULT 0,
            plan_sha256          CHAR(64),
            plan_size_bytes      BIGINT,
            approved_plan_sha256 CHAR(64),
            apply_run_id         VARCHAR,
            actor_uid            VARCHAR,
            rolled_back_at       TIMESTAMP,
            rolled_back_by       VARCHAR,
            restored_from_id     VARCHAR,
            retained_until       TIMESTAMP,
            created_at           TIMESTAMP NOT NULL DEFAULT NOW(),
            CONSTRAINT uq_rollback_artifacts_seq UNIQUE (project_id, artifact_seq),
            CONSTRAINT ck_rollback_artifacts_purpose CHECK (
                purpose IN ('pre_apply', 'pre_restore')
            ),
            CONSTRAINT ck_rollback_artifacts_storage CHECK (
                storage IN ('minio', 'fs')
            )
        );
        """
    )

    # The dashboard read: "every rollback point of this project, newest first".
    op.execute(
        f"CREATE INDEX IF NOT EXISTS idx_rollback_artifacts_project_created "
        f"ON {_TABLE} (project_id, created_at DESC)"
    )

    # The session-scoped read: the sandbox timeline shown next to a proposal.
    op.execute(
        f"CREATE INDEX IF NOT EXISTS idx_rollback_artifacts_session_created "
        f"ON {_TABLE} (session_id, created_at DESC)"
    )


def downgrade() -> None:
    # Indexes first: dropping the table would drop them implicitly, but NAMING
    # them keeps the reversal legible and idempotent under a partial replay.
    op.execute("DROP INDEX IF EXISTS idx_rollback_artifacts_session_created")
    op.execute("DROP INDEX IF EXISTS idx_rollback_artifacts_project_created")
    # Ledger rows only. The triad OBJECTS already written to MinIO / the sandbox
    # filesystem SURVIVE - removing them is an operator decision, never a side
    # effect of migrating backwards (identical stance to 025 and 028).
    op.execute(f"DROP TABLE IF EXISTS {_TABLE}")
