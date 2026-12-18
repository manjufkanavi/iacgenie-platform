# SPDX-License-Identifier: MPL-2.0
"""Migration 057 - CM sandbox + drift columns on ``projects`` (kanban t_5f0211bb).

Assertion strategy mirrors ``test_cm_migration_024.py``: instead of grepping the
source, this REPLACES ``alembic.op`` with a recorder and inspects the SQL the
revision actually emits. A migration that compiles but forgets a column is
exactly the bug a source grep waves through.

Fences:
1. REVISION IDENTITY - revision 057, down_revision 056 (the sole head before
   this card landed; 056 was taken by notifications_proposal_id, so the design
   doc's "migration 056" label relinks per house convention).
2. SHAPE - every column present, idempotent (IF NOT EXISTS), correct type,
   NOT NULL / DEFAULT posture as specified by the CM platform design.
3. GUARD - the cm_sim_profile CHECK vocabulary via the pg_constraint probe
   (CHECK has no IF NOT EXISTS spelling).
4. DOWNGRADE - constraint dropped first, then all five columns.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_cm_sandbox_migration.py -q
"""

import ast
import importlib.util
import sys
from pathlib import Path
from typing import List

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
MIGRATIONS_DIR = BACKEND_ROOT / "migrations" / "versions"
MIGRATION_PATH = MIGRATIONS_DIR / "057_cm_sandbox_drift_columns.py"


class OpRecorder:
    """Stands in for ``alembic.op``; keeps every statement it was handed."""

    def __init__(self) -> None:
        self.statements: List[str] = []

    def execute(self, sql: str) -> None:  # noqa: ANN001 - alembic accepts fragments
        self.statements.append(" ".join(str(sql).split()))

    def joined(self) -> str:
        return "\n".join(self.statements)


@pytest.fixture()
def migration():
    """Load the revision module and hand it a recording ``op``."""
    assert MIGRATION_PATH.is_file(), f"missing migration file: {MIGRATION_PATH}"
    spec = importlib.util.spec_from_file_location("cm_sandbox_drift_migration", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)

    recorder = OpRecorder()
    original_op = module.op
    module.op = recorder  # type: ignore[attr-defined]
    try:
        yield module, recorder
    finally:
        module.op = original_op  # type: ignore[attr-defined]


def _revision_literals(path: Path) -> tuple:
    """Read revision / down_revision literals without importing alembic."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id in ("revision", "down_revision"):
                try:
                    found[target.id] = ast.literal_eval(node.value)
                except ValueError:
                    found[target.id] = None
    return found.get("revision"), found.get("down_revision")


# ---------------------------------------------------------------------------
# 1. Revision identity - the chain link, checked from the AST (no DB, no imports)
# ---------------------------------------------------------------------------


def test_revision_identity_links_to_head_056():
    revision, down_revision = _revision_literals(MIGRATION_PATH)
    assert revision == "057"
    # 056 is the sole head this revision must hang from (notifications_proposal_id).
    assert down_revision == "056"


def test_no_other_revision_claims_057():
    """057 must be unique across the versions directory (single head)."""
    claimants = []
    for path in MIGRATIONS_DIR.glob("*.py"):
        revision, _ = _revision_literals(path)
        if revision == "057":
            claimants.append(path.name)
    assert claimants == [MIGRATION_PATH.name]


# ---------------------------------------------------------------------------
# 2. Upgrade shape - every column, idempotent, right type and default
# ---------------------------------------------------------------------------


def test_upgrade_adds_all_five_columns_idempotently(migration):
    module, recorder = migration

    module.upgrade()
    sql = recorder.joined()

    # Sandbox switch: NOT NULL so existing rows are correct on arrival (019 posture).
    assert (
        "ALTER TABLE projects ADD COLUMN IF NOT EXISTS cm_sim_enabled "
        "BOOLEAN NOT NULL DEFAULT FALSE;" in sql
    )
    # Strategy vocabulary column, defaulting to the container-native sandbox.
    assert (
        "ALTER TABLE projects ADD COLUMN IF NOT EXISTS cm_sim_profile "
        "VARCHAR DEFAULT 'container-native';" in sql
    )
    # Drift trio: opt-in flag, daily cadence in minutes, channel bag.
    assert (
        "ALTER TABLE projects ADD COLUMN IF NOT EXISTS cm_drift_enabled "
        "BOOLEAN NOT NULL DEFAULT FALSE;" in sql
    )
    assert (
        "ALTER TABLE projects ADD COLUMN IF NOT EXISTS cm_drift_interval_minutes "
        "INTEGER DEFAULT 1440;" in sql
    )
    assert (
        "ALTER TABLE projects ADD COLUMN IF NOT EXISTS cm_drift_channels "
        """JSONB DEFAULT '["in-app"]'::jsonb;""" in sql
    )


def test_every_add_column_is_replay_safe(migration):
    """No bare ADD COLUMN anywhere - replay must converge (042/051/056 spelling)."""
    module, recorder = migration

    module.upgrade()
    for stmt in recorder.statements:
        if "ADD COLUMN" in stmt:
            assert "ADD COLUMN IF NOT EXISTS" in stmt, stmt


def test_jsonb_default_casts_to_json_not_string(migration):
    module, recorder = migration

    module.upgrade()
    sql = recorder.joined()

    # A VARCHAR-shaped default would store the literal string, breaking JSONB ops.
    assert """'["in-app"]'::jsonb""" in sql


# ---------------------------------------------------------------------------
# 3. Guard - the cm_sim_profile vocabulary CHECK via the pg_constraint probe
# ---------------------------------------------------------------------------


def test_upgrade_pins_the_sim_profile_vocabulary_via_pg_constraint(migration):
    module, recorder = migration

    module.upgrade()
    sql = recorder.joined()

    # CHECK has no IF NOT EXISTS spelling, so the probe is the guard.
    assert "pg_constraint" in sql
    assert "projects_cm_sim_profile_allowed" in sql
    assert (
        "CHECK (cm_sim_profile IN ('container-native', 'tfstate-mirror', 'plan-only'))"
        in sql
    )


# ---------------------------------------------------------------------------
# 4. Downgrade - constraint first, then every column
# ---------------------------------------------------------------------------


def test_downgrade_drops_constraint_before_columns(migration):
    module, recorder = migration

    module.downgrade()
    sql = recorder.joined()

    columns = [
        "cm_sim_enabled",
        "cm_sim_profile",
        "cm_drift_enabled",
        "cm_drift_interval_minutes",
        "cm_drift_channels",
    ]
    constraint_pos = sql.find("DROP CONSTRAINT IF EXISTS projects_cm_sim_profile_allowed")
    assert constraint_pos != -1, "downgrade must drop the CHECK guard"
    for column in columns:
        pos = sql.find(f"DROP COLUMN IF EXISTS {column}")
        assert pos != -1, f"downgrade must drop {column}"
        assert pos > constraint_pos, f"{column} dropped before its constraint"