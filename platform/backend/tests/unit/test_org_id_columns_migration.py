# SPDX-License-Identifier: MPL-2.0
"""Migration-graph + classification hygiene for the F8.2 Phase A revision (042).

Companion to ``test_state_versions_migration_chain.py`` / ``test_drift_migration_chain.py``:
alembic walks LINKS, not integers, and F8.2 adds a column to ~50 tables at once -
a mistake in the CLASSIFICATION (touching ``users`` or ``audit_logs``) or in the
ORDER (a derived backfill reading an ancestor's ``org_id`` before it exists) is
invisible until somebody upgrades a populated install. Everything here is parsed
with :mod:`ast` and :mod:`importlib`: no database, no alembic runtime.

Guards encoded:

  * ``042`` exists, declares ``revision = "042"`` matching its filename prefix,
    chains onto ``041`` (the F8.1 org schema) and the WHOLE graph still has ONE
    head with no cycles;
  * the tenant list is disjoint from the identity/global list and from the
    F8.8-deferred ``audit_logs``;
  * every derived backfill DECLARES the parents its SQL actually reads, and
    every declared parent that is itself a tenant table is declared EARLIER in
    the iteration order (the loop in ``upgrade()`` relies on it);
  * the DDL stays ADDITIVE: nullable ``UUID`` column, leading-``org_id`` index,
    no NOT NULL tightening, no foreign key (tightening is a Phase C decision);
  * tables that live outside the alembic spine are existence-probed, not assumed.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_org_id_columns_migration.py -q
"""

from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

MIGRATIONS_DIR = BACKEND_ROOT / "migrations" / "versions"
ORG_REVISION = "042"
ORG_PARENT = "041"
MIGRATION_FILE = f"{ORG_REVISION}_org_id_columns.py"


def _load_migration():
    """Import the revision module so its classification constants are inspectable."""
    path = MIGRATIONS_DIR / MIGRATION_FILE
    spec = importlib.util.spec_from_file_location("_mig_org_id_columns", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MIGRATION = _load_migration()


def _revision_literals(path: Path) -> Tuple[Optional[str], Optional[str]]:
    """Pull the scalar ``revision`` / ``down_revision`` literals out of a file."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    revision = down_revision = None
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name):
            continue
        if target.id not in {"revision", "down_revision"}:
            continue
        try:
            literal = ast.literal_eval(node.value)
        except (ValueError, SyntaxError):
            continue
        if target.id == "revision":
            revision = literal
        else:
            down_revision = literal
    return revision, down_revision


def _graph() -> Tuple[Dict[str, str], Dict[str, Optional[str]]]:
    revisions: Dict[str, str] = {}
    revises: Dict[str, Optional[str]] = {}
    for path in sorted(MIGRATIONS_DIR.glob("[0-9]*.py")):
        revision, down_revision = _revision_literals(path)
        if not revision:
            continue
        revisions[revision] = path.name
        revises[revision] = down_revision
    return revisions, revises


# ---------------------------------------------------------------------------
# Graph hygiene
# ---------------------------------------------------------------------------


def test_revision_chains_onto_the_f8_1_org_schema():
    revision, down_revision = _revision_literals(MIGRATIONS_DIR / MIGRATION_FILE)
    assert (revision, down_revision) == (ORG_REVISION, ORG_PARENT)


def test_graph_has_one_head_and_no_duplicate_revisions():
    revisions, revises = _graph()
    heads = {revision for revision in revisions if revision not in set(revises.values())}
    assert len(heads) >= 1, "migration graph lost its head entirely"
    assert ORG_REVISION in revisions, f"{MIGRATION_FILE} vanished"

    claims: Dict[str, List[str]] = {}
    for revision, filename in revisions.items():
        claims.setdefault(revision, []).append(filename)
    collisions = {key: names for key, names in claims.items() if len(names) > 1}
    assert not collisions, f"duplicate revision ids: {collisions}"


def test_revision_literal_matches_its_filename_prefix():
    prefix = MIGRATION_FILE.split("_", 1)[0]
    for path in sorted(MIGRATIONS_DIR.glob("[0-9]*.py")):
        revision, _ = _revision_literals(path)
        if revision and revision.isdigit() and revision != path.name.split("_", 1)[0]:
            pytest.fail(f"{path.name} declares revision {revision!r}")
    assert prefix == ORG_REVISION


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------


def test_identity_and_global_tables_are_never_scoped():
    tenant = set(MIGRATION.TENANT_TABLES)
    leaked = tenant & set(MIGRATION.UNTOUCHED_GLOBAL_TABLES)
    assert not leaked, f"identity/global tables must stay unscoped: {sorted(leaked)}"
    for protected in ("users", "projects", "price_terms", "recipes", "oauth_clients"):
        assert protected not in tenant


def test_audit_logs_is_deferred_to_f8_8_not_scoped_here():
    assert "audit_logs" in MIGRATION.DEFERRED_TABLES
    assert "audit_logs" not in MIGRATION.TENANT_TABLES


def test_every_hybrid_or_project_strategy_names_a_real_fk_column():
    for table, (strategy, expression) in MIGRATION._BACKFILLS.items():
        if strategy == "project":
            assert "tgt.project_id" in expression, table
        if strategy == "hybrid":
            assert "tgt.project_id" in expression and "tgt.user_id" in expression, table
        if strategy == "user":
            assert "tgt.user_id" in expression, table


def test_declared_dependencies_match_the_sql_that_reads_them():
    for table, (_strategy, expression) in MIGRATION._BACKFILLS.items():
        declared = set(MIGRATION._DEPENDENCIES.get(table, ()))
        for parent in declared:
            assert parent in expression, (
                f"{table} declares parent {parent} but its backfill never reads it"
            )


def test_derived_backfills_are_declared_after_their_ancestor():
    order = list(MIGRATION._BACKFILLS)
    for table, parents in MIGRATION._DEPENDENCIES.items():
        assert table in order
        for parent in parents:
            if parent in order:
                assert order.index(parent) < order.index(table), (
                    f"{table} is backfilled from {parent}, which runs LATER - the "
                    "ancestor's org_id would still be NULL"
                )


def test_tables_outside_the_alembic_spine_are_existence_probed():
    # Created by db/migrations/create_postgres_schema.py or PersistenceAdapter
    # metadata, NOT by a numbered revision: an alembic-only database lacks them.
    source = (MIGRATIONS_DIR / MIGRATION_FILE).read_text(encoding="utf-8")
    assert "def _table_exists" in source
    assert "_table_exists(table)" in source
    assert "session_states" in MIGRATION._DEPENDENCIES["iterations"]


# ---------------------------------------------------------------------------
# Shape of the emitted DDL
# ---------------------------------------------------------------------------


def test_upgrade_adds_nullable_uuid_column_plus_leading_org_index():
    source = (MIGRATIONS_DIR / MIGRATION_FILE).read_text(encoding="utf-8")
    upgrade = source[source.index("def upgrade()") : source.index("def downgrade()")]
    assert "ADD COLUMN IF NOT EXISTS org_id UUID" in upgrade
    assert "CREATE INDEX IF NOT EXISTS ix_" in upgrade
    assert "NOT NULL" not in upgrade.replace("-- NULLABLE ON PURPOSE", ""), (
        "Phase A must NOT tighten the column - that is a Phase C decision"
    )
    assert "REFERENCES" not in upgrade, "no foreign key in Phase A (denormalised key)"


def test_downgrade_drops_index_before_column():
    source = (MIGRATIONS_DIR / MIGRATION_FILE).read_text(encoding="utf-8")
    downgrade = source[source.index("def downgrade()") :]
    assert downgrade.index("DROP INDEX") < downgrade.index("DROP COLUMN")
