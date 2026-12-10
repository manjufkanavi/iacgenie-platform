# SPDX-License-Identifier: MPL-2.0
"""Autonomy ladder + whitelist engine (F7.10).

Revision ID: 030

Revises: 029

WHY THESE SHAPES
----------------
EVOLUTION-PLAN F7 design step 7 pins the autonomy ladder ("opt-in per project
+ severity: Level 0 report-only (default) -> Level 1 propose-with-approval ->
Level 2 auto-remediate whitelisted cosmetic classes after N consecutive
approvals -> Level 3 never auto-apply structural/security changes, ever, by
default"). This revision adds exactly the three durable facts that ladder
needs, plus the two ADD-only columns that let a proposal DECLARE which class
it belongs to:

1. ``autonomy_settings`` — the PER-PROJECT dial. One row per project; a
   MISSING row means the default (level 0, report-only), so upgrading this
   revision changes nothing for existing projects until an administrator
   opts in. ``level`` is CHECK-constrained to 0..3; ``auto_after_n_approvals``
   (the "N consecutive approvals" threshold that earns a class auto-approval
   at level >= 2) is constrained to 1..50 — a threshold of 0 or 1 would make
   "earned" autonomy indistinguishable from blind autonomy.

2. ``remediation_whitelist`` — the WHITELIST ENGINE's curated ledger. Each
   row binds a ``class_key`` (the drift/violation class, e.g. ``tag-drift``,
   ``naming-convention``) to a ``category`` from the closed vocabulary
   ``cosmetic | operational | structural | security``. The category is what
   the ladder reads: level 2 auto-approves whitelisted COSMETIC classes only;
   level 3 extends to OPERATIONAL; STRUCTURAL and SECURITY are protected at
   EVERY level (the engine fails closed — a protected-category entry may
   still exist for inventory/reporting, it is simply never auto-eligible).
   ``UNIQUE (project_id, class_key)`` keeps one declaration per class per
   project; ``enabled`` lets an administrator park an entry without losing
   its history (a parked entry is NOT auto-eligible).

3. ``remediation_class_streaks`` — the earned-trust LEDGER. One row per
   (project, class): ``consecutive_approvals`` counts the human approvals a
   class has accrued SINCE ITS LAST REJECTION (a rejection resets to 0 —
   trust is re-earned, not averaged); ``total_approvals`` /
   ``total_rejections`` / ``total_auto_approvals`` are lifetime counters for
   the settings view; timestamps disclose when trust moved. Auto-approvals
   bump ``total_auto_approvals`` only — they never inflate the streak that
   earned them.

4. ``remediation_proposals.class_key`` / ``class_category`` — ADD-only,
   nullable (the 023/029 house rule: rows drafted before this revision keep
   NULL = unclassified = NEVER auto-eligible, rather than being backfilled
   with a guessed class). ``class_category`` snapshots the whitelist
   category AT CLASSIFICATION TIME for audit honesty; the engine still
   re-reads the LIVE whitelist entry at decision time, so deleting or
   parking an entry immediately revokes eligibility.

Shape follows migrations 023/027/029: plain SQL for PostgreSQL 15,
``CREATE TABLE IF NOT EXISTS`` and inline CHECKs so the revision replays
harmlessly, VARCHAR application-generated UUID ids, no sequences, composite
PRIMARY KEYs spelled inline. ``ADD COLUMN IF NOT EXISTS`` (PostgreSQL 9.6+)
keeps the ALTERs replay-safe. Downgrade is destructive by nature (it drops
every configured ladder, whitelist and streak) and mirrors 029's posture.

Chaining note: 029 (approval flow, F7.8) is the current head; this revision
stacks onto it. The migration-chain test walks the FILESYSTEM and demands a
single head — 030 keeps that invariant.
"""

from alembic import op

revision = "030"
down_revision = "029"


def upgrade() -> None:
    # ------------------------------------------------------------------
    # autonomy_settings - the per-project ladder dial (F7.10)
    # --------------------------------------------------------------
    op.execute("""
        CREATE TABLE IF NOT EXISTS autonomy_settings (
            project_id VARCHAR NOT NULL,
            level INTEGER NOT NULL DEFAULT 0,
            auto_after_n_approvals INTEGER NOT NULL DEFAULT 3,
            updated_by VARCHAR,
            updated_at TIMESTAMP NOT NULL,
            PRIMARY KEY (project_id),
            CONSTRAINT autonomy_settings_levelRange CHECK (level BETWEEN 0 AND 3),
            CONSTRAINT autonomy_settings_thresholdRange CHECK (
                auto_after_n_approvals BETWEEN 1 AND 50
            )
        )
    """)

    # ------------------------------------------------------------------
    # remediation_whitelist - curated auto-remediation classes
    # --------------------------------------------------------------
    op.execute("""
        CREATE TABLE IF NOT EXISTS remediation_whitelist (
            id VARCHAR NOT NULL,
            project_id VARCHAR NOT NULL,
            class_key VARCHAR NOT NULL,
            category VARCHAR NOT NULL DEFAULT 'cosmetic',
            description TEXT,
            enabled BOOLEAN NOT NULL DEFAULT TRUE,
            added_by VARCHAR,
            created_at TIMESTAMP NOT NULL,
            PRIMARY KEY (id),
            CONSTRAINT remediation_whitelist_categoryKnown CHECK (
                category IN ('cosmetic', 'operational', 'structural', 'security')
            )
        )
    """)

    # One declaration per class per project; also serves the per-project read.
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_remediation_whitelist_project_class "
        "ON remediation_whitelist (project_id, class_key)"
    )

    # ------------------------------------------------------------------
    # remediation_class_streaks - the earned-trust ledger
    # --------------------------------------------------------------
    op.execute("""
        CREATE TABLE IF NOT EXISTS remediation_class_streaks (
            project_id VARCHAR NOT NULL,
            class_key VARCHAR NOT NULL,
            consecutive_approvals INTEGER NOT NULL DEFAULT 0,
            total_approvals INTEGER NOT NULL DEFAULT 0,
            total_rejections INTEGER NOT NULL DEFAULT 0,
            total_auto_approvals INTEGER NOT NULL DEFAULT 0,
            last_decision_at TIMESTAMP,
            last_auto_approved_at TIMESTAMP,
            updated_at TIMESTAMP NOT NULL,
            PRIMARY KEY (project_id, class_key),
            CONSTRAINT remediation_class_streaks_nonNegative CHECK (
                consecutive_approvals >= 0
                AND total_approvals >= 0
                AND total_rejections >= 0
                AND total_auto_approvals >= 0
            )
        )
    """)

    # ------------------------------------------------------------------
    # remediation_proposals - WHICH class a proposal belongs to (ADD-only)
    # --------------------------------------------------------------
    # Nullable on purpose: pre-030 rows and un-classified drafts stay NULL,
    # and the autonomy engine treats NULL as "never auto-eligible" instead of
    # guessing. class_category snapshots the whitelist category at
    # classification time; the engine re-reads the live entry at decision
    # time (fail-closed if the entry was removed or parked since).
    op.execute("ALTER TABLE remediation_proposals ADD COLUMN IF NOT EXISTS class_key VARCHAR")
    op.execute("ALTER TABLE remediation_proposals ADD COLUMN IF NOT EXISTS class_category VARCHAR")


def downgrade() -> None:
    # Irreversible by nature: reverting discards every configured ladder,
    # whitelist declaration and earned-trust streak, and blanks the class
    # columns (the proposals themselves, migration 023, are untouched).
    op.execute("ALTER TABLE remediation_proposals DROP COLUMN IF EXISTS class_category")
    op.execute("ALTER TABLE remediation_proposals DROP COLUMN IF EXISTS class_key")
    op.execute("DROP TABLE IF EXISTS remediation_class_streaks")
    op.execute("DROP INDEX IF EXISTS uq_remediation_whitelist_project_class")
    op.execute("DROP TABLE IF EXISTS remediation_whitelist")
    op.execute("DROP TABLE IF EXISTS autonomy_settings")