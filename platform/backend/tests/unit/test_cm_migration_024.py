# SPDX-License-Identifier: MPL-2.0
"""F1.5 migration 024 - repository coordinates on ``cm_bindings`` (no database).

The assertion strategy mirrors ``test_cm_api.test_migration_017_...`` but goes one
step further: instead of grepping the source, this REPLACES ``alembic.op`` with a
recorder and inspects the SQL the revision actually emits. A migration that
compiles but forgets a column is exactly the bug a source grep waves through.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_cm_migration_024.py -q
"""

import importlib.util
import sys
from pathlib import Path
from typing import List

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
MIGRATION_PATH = BACKEND_ROOT / "migrations" / "versions" / "024_cm_repo_binding.py"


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
    spec = importlib.util.spec_from_file_location("cm_repo_binding_migration", MIGRATION_PATH)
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


def test_upgrade_adds_every_coordinate_idempotently(migration):
    module, recorder = migration

    module.upgrade()
    sql = recorder.joined()

    assert "ALTER TABLE cm_bindings ADD COLUMN IF NOT EXISTS repo_url VARCHAR(512)" in sql
    assert "ALTER TABLE cm_bindings ADD COLUMN IF NOT EXISTS repo_branch VARCHAR(255)" in sql
    assert "ALTER TABLE cm_bindings ADD COLUMN IF NOT EXISTS repo_subdir VARCHAR(512)" in sql
    assert (
        "ALTER TABLE cm_bindings ADD COLUMN IF NOT EXISTS inventory_mode "
        "VARCHAR(32) NOT NULL DEFAULT 'tofu_outputs'" in sql
    )


def test_upgrade_pins_the_inventory_mode_vocabulary_via_pg_constraint(migration):
    module, recorder = migration

    module.upgrade()
    sql = recorder.joined()

    # CHECK has no IF NOT EXISTS spelling, so the probe is the guard.
    assert "pg_constraint" in sql
    assert "ck_cm_bindings_inventory_mode" in sql
    assert "CHECK (inventory_mode IN ('tofu_outputs', 'manual'))" in sql


def test_downgrade_removes_the_guard_then_the_columns(migration):
    module, recorder = migration

    module.downgrade()
    sql = recorder.joined()

    assert "pg_constraint" in sql
    assert "DROP CONSTRAINT ck_cm_bindings_inventory_mode" in sql
    for column in ("repo_url", "repo_branch", "repo_subdir", "inventory_mode"):
        assert f"ALTER TABLE cm_bindings DROP COLUMN IF EXISTS {column}" in sql
    # Constraint FIRST: dropping the column underneath it strands the guard.
    assert sql.index("DROP CONSTRAINT") < sql.index("DROP COLUMN IF EXISTS repo_url")


def test_the_revision_chains_onto_the_current_head(migration):
    module, _recorder = migration

    assert module.revision == "024"
    assert module.down_revision == "022"  # committed head at author-commit time; later siblings chain onto 024
    assert module.branch_labels is None
    assert module.depends_on is None


def test_the_docstring_admits_the_lossy_downgrade():
    """House honesty rule: a destructive revert is stated, not implied."""
    text = MIGRATION_PATH.read_text(encoding="utf-8")

    assert "LOSES DATA" in text
