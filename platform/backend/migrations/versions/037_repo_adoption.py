# SPDX-License-Identifier: MPL-2.0
"""Repo-adoption evaluations: bring YOUR OWN IaC code under governance (F6.5).

Revision ID: 037

Revises: 036

WHY THIS REVISION EXISTS
------------------------
F6.1 (032) and F6.3 (033) cover the SCAN-then-GENERATE direction: the platform
discovers live resources, invents configuration for them and offers import
blocks. F6.5 runs the road in OPPOSITE direction - the organisation already has
OpenTofu/Terraform code in a Gitea repository and wants to know whether that
code is worth adopting as-is or regenerating. The unit of work is therefore an
EVALUATION ROW HERE: one pointed attempt at one (repo, branch, path) triple,
owned by a project, answered by a machine-readable report and finally closed by
a HUMAN decision. Nothing in F6.1/F6.3's tables describes that shape - an
``import_sessions`` row is about a CLOUD ACCOUNT, not about a directory someone
already wrote - so a fourth noun is warranted rather than a fifth status bolted
onto somebody else's lifecycle.

Four shapes deserve a paragraph each.

1. TARGET COORDINATES (``repo`` + ``branch`` + ``path``). ``repo`` is the
   ``owner/name`` slug exactly as the Gitea REST API takes it; ``branch`` is any
   ref the forge will resolve (branch, tag or sha); ``path`` is the
   repo-relative DIRECTORY holding the IaC, defaulting to ``'.'``. Keeping the
   triple verbatim matters: an evaluation must be able to say which commit-tree
   it judged, and re-pointing the same row at a different ref later would make
   the stored report meaningless. No foreign key to a repository table - this
   lineage spells relationships in application code (precedent: 032's
   ``import_inventory``, 033's ``import_artifacts``), and plenty of adopted code
   lives in repositories the platform has never heard of.

2. THE EVALUATION ITSELF is three JSON columns and one status.
   ``files_collected`` is the honest manifest of what entered the sandbox
   (``[{path, bytes, sha256}]``) so a reviewer can prove the verdict was about
   THESE bytes; ``report_json`` is the whole F6.5 report (provider-version
   mismatch analysis, sandbox init/validate/plan legs, the import offer);
   ``errors`` is the failure ledger (``[{phase, error}]``) that every other
   table in this family carries - a row that failed must explain itself rather
   than merely look unfinished. Statuses travel a CLOSED vocabulary
   (``pending | evaluating | evaluated | failed``): the first two are the async
   handshake with the Celery worker, the last two are terminal, and failure
   stays ONE terminal state explained by ``errors`` instead of being multiplied
   into per-phase variants (the 033 argument, repeated).

3. ``cloud_account_ref`` + ``region`` are OPTIONAL COORDINATES, and they earn
   their columns by enabling the import OFFER. Only when the operator supplies
   both does the evaluator bother asking whether the project has live-resource
   scans it could generate import blocks against; leaving them NULL means
   "evaluate the code, say nothing about my account", which is a legitimate
   stance for a team that has not wired credentials yet. Nullable, therefore,
   and the report says plainly when the offer was withheld for lack of them.

4. THE DECISION BLOCK (``decision``, ``decided_by``, ``decided_at``,
   ``decision_notes``) is deliberately IMMUTABLE ONCE WRITTEN. The whole point
   of the path is that a human decides adopt-as-is versus regenerate and that
   six months later the record still says who decided, when, and why. The CHECK
   admits NULL (undecided) plus exactly the two outcomes the service knows
   (``adopt_as_is | regenerate``); the service enforces immutability in code
   because a mutable decision column invites quiet rewrites.

Downgrade is destructive by nature (it discards every evaluation and every
recorded decision) and, like 032's and 033's, guarded with ``IF EXISTS``
throughout. There is no widening of anybody else's constraint here: 037 only
adds a table, so rolling it back touches nothing F6.1/F6.3/F6.4 depend on.

Chaining note: 036 (state_addresses correlation layer, F2.6) is the head this
stacks onto -- 035 (import_adoptions, F6.4) and 036 landed while this revision
was drafted, hence the renumber from the 035 originally reserved; the
migration-chain test walks the FILESYSTEM and demands a single head -
037 keeps that invariant.
"""

from alembic import op

revision = "037"
down_revision = "036"


def upgrade() -> None:
    # ------------------------------------------------------------------
    # repo_adoption_evaluations - one pointer at somebody's IaC (F6.5)
    # --------------------------------------------------------------
    # Idempotent CREATE + application-generated VARCHAR ids + inline PK/CHECK,
    # exactly like 032/033: no sequences, no ORM identity, replay-harmless.
    op.execute("""
        CREATE TABLE IF NOT EXISTS repo_adoption_evaluations (
            id VARCHAR NOT NULL,
            project_id VARCHAR NOT NULL,
            repo VARCHAR NOT NULL,
            branch VARCHAR NOT NULL,
            path VARCHAR NOT NULL DEFAULT '.',
            cloud_account_ref VARCHAR,
            region VARCHAR,
            status VARCHAR NOT NULL DEFAULT 'pending',
            files_collected JSON,
            report_json JSON,
            decision VARCHAR,
            decided_by VARCHAR,
            decided_at TIMESTAMP,
            decision_notes VARCHAR,
            errors JSON,
            created_by VARCHAR,
            created_at TIMESTAMP NOT NULL,
            updated_at TIMESTAMP,
            PRIMARY KEY (id),
            CONSTRAINT repo_adoption_statusKnown CHECK (
                status IN ('pending', 'evaluating', 'evaluated', 'failed')
            ),
            CONSTRAINT repo_adoption_decisionKnown CHECK (
                decision IS NULL OR decision IN ('adopt_as_is', 'regenerate')
            )
        )
    """)

    # Every read of this table is "this project's evaluations, newest first" -
    # the DESC mirrors that ordering so the listing never needs a sort step.
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_repo_adoption_project "
        "ON repo_adoption_evaluations (project_id, created_at DESC)"
    )


def downgrade() -> None:
    # Index first, then the table it indexes (reverse creation order, guarded
    # everywhere). Discarding the rows - including recorded decisions - is the
    # POINT of a downgrade here; nothing downstream of this table exists yet.
    op.execute("DROP INDEX IF EXISTS idx_repo_adoption_project")
    op.execute("DROP TABLE IF EXISTS repo_adoption_evaluations")
