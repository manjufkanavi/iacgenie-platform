# SPDX-License-Identifier: MPL-2.0
"""Regression fence for the ``drift_scans`` schema contract (t_51d6352d).

The defect this card exists for: an uncommitted draft revision created
``drift_scans`` out-of-band; migration 021's ``CREATE TABLE IF NOT EXISTS``
then became a silent no-op, so ``layer``/``tool``/``classification`` never
landed and ``project_id`` stayed NOT NULL - and every drift-scan INSERT from
``services/drift/scheduler._persist_scan`` failed on every affected database.

Two fences guard the recurrence:

1. SOURCE fences (always run): repair revision 050 must contain every
   contract element, and every column named in the scheduler's INSERT
   contract must exist in 050's canonical table shape. This is the exact
   code-vs-DB pairing that drifted before.
2. LIVE-schema fence (opt-in, ``IACGENIE_TEST_DATABASE_URL``): asserts the
   migrated database actually carries the contract - columns, types,
   nullability, defaults, indexes - with zero draft-era orphans.
"""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend

MIGRATIONS_DIR = BACKEND_ROOT / "migrations" / "versions"
REPAIR_FILE = "050_drift_scans_schema_repair.py"
ORIGIN_FILE = "021_monitoring_schedules.py"
SCHEDULER_FILE = BACKEND_ROOT / "services" / "drift" / "scheduler.py"

_LIVE_DSN_ENV = "IACGENIE_TEST_DATABASE_URL"


# ---------------------------------------------------------------------------
# Migration-graph helpers (same technique as test_scim_core / test_idp_group_mapping)
# ---------------------------------------------------------------------------


def _revision_literals(path: Path) -> tuple[str | None, str | None]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    revision = down_revision = None
    for node in tree.body:
        target = value = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        if not isinstance(target, ast.Name) or target.id not in {"revision", "down_revision"}:
            continue
        literal = value.value if isinstance(value, ast.Constant) else None
        if target.id == "revision":
            revision = literal
        else:
            down_revision = literal
    return revision, down_revision


def test_repair_revision_exists_and_chains_onto_049() -> None:
    path = MIGRATIONS_DIR / REPAIR_FILE
    assert path.is_file(), f"{REPAIR_FILE} must exist"
    revision, down = _revision_literals(path)
    assert revision == "050"
    assert down == "049"


def test_graph_still_has_exactly_one_head_at_052() -> None:
    # Head bumped 050 -> 051 by kanban ST-3 (projects.deployment_mode), then
    # 051 -> 052 by kanban T3 (cadence floor 10 minutes), then 052 -> 053 by
    # T8, then 053 -> 054 by T13 (notification timestamps TIMESTAMPTZ), then
    # 054 -> 055 by T15 (remaining drift/remediation-lane timestamps
    # TIMESTAMPTZ); this fence guards single-head, not the specific revision.

    revisions: dict[str, str] = {}
    parents: set[str] = set()
    for p in sorted(MIGRATIONS_DIR.glob("[0-9]*.py")):
        revision, down = _revision_literals(p)
        if not revision:
            continue
        revisions[revision] = p.name
        if down:
            parents.add(down)
    heads = sorted(set(revisions) - parents)
    # Last bump: 056 -> 057 by t_5f0211bb (projects CM sandbox + drift columns).
    assert heads == ["060"], f"unexpected heads: {heads}"  # bumped from 059 by card T4


# ---------------------------------------------------------------------------
# Source fences: the repair text must carry every contract element
# ---------------------------------------------------------------------------


def _repair_source() -> str:
    return (MIGRATIONS_DIR / REPAIR_FILE).read_text(encoding="utf-8")


def test_repair_is_idempotent_and_covers_the_missing_columns() -> None:
    text = _repair_source()
    # Table-missing guard: the canonical CREATE must run before any ALTER.
    assert "CREATE TABLE IF NOT EXISTS drift_scans" in text
    # The three columns 021's IF NOT EXISTS never delivered.
    assert "ADD COLUMN IF NOT EXISTS layer VARCHAR NOT NULL DEFAULT 'a'" in text
    assert "ADD COLUMN IF NOT EXISTS tool VARCHAR NOT NULL DEFAULT 'tofu'" in text
    assert "ADD COLUMN IF NOT EXISTS classification VARCHAR" in text
    # project_id nullable again (021's declared intent).
    assert "ALTER COLUMN project_id DROP NOT NULL" in text
    # timestamptz normalisation (asyncpg rejects aware datetimes on naive columns).
    assert "TIMESTAMP WITH TIME ZONE" in text
    assert "AT TIME ZONE 'UTC'" in text


def test_repair_removes_draft_orphans_with_a_fail_loud_probe() -> None:
    text = _repair_source()
    for orphan in ("planned_add", "planned_change", "planned_destroy", "diagnostics_json"):
        assert f"DROP COLUMN IF EXISTS {orphan}" in text
    assert "DROP INDEX IF EXISTS ix_drift_scans_project_started" in text
    assert "DROP INDEX IF EXISTS ix_drift_scans_workspace_started" in text
    assert "DROP CONSTRAINT IF EXISTS drift_scans_statusknown" in text
    # The drops must be gated by a data probe that refuses to destroy real rows.
    assert "RAISE EXCEPTION" in text
    assert "refusing to drop orphan columns" in text


def test_origin_migration_masking_mechanism_stays_visible() -> None:
    """021's IF NOT EXISTS is WHAT masked the orphan - keep the lesson findable."""
    text = (MIGRATIONS_DIR / ORIGIN_FILE).read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS drift_scans" in text


# ---------------------------------------------------------------------------
# Code-vs-DB fence: every INSERT-contract column must exist in the canonical shape
# ---------------------------------------------------------------------------


def _insert_contract_columns() -> list[str]:
    """Column list of services/drift/scheduler._INSERT_SCAN_SQL, extracted via AST."""
    tree = ast.parse(SCHEDULER_FILE.read_text(encoding="utf-8"))
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if not isinstance(target, ast.Name) or target.id != "_INSERT_SCAN_SQL":
            continue
        # The constant is a parenthesised concatenation of string literals.
        parts = [elt.value for elt in ast.walk(node.value) if isinstance(elt, ast.Constant)]
        sql = "".join(str(p) for p in parts if isinstance(p, str))
        match = re.search(r"INSERT\s+INTO\s+drift_scans\s*\(([^)]*)\)", sql, re.IGNORECASE)
        assert match, f"could not parse drift_scans INSERT from {SCHEDULER_FILE}: {sql!r}"
        return [c.strip() for c in match.group(1).split(",")]
    raise AssertionError("_INSERT_SCAN_SQL not found in scheduler.py")


def test_every_insert_contract_column_exists_in_canonical_shape() -> None:
    """The original defect: the code INSERTed columns the live table never had."""
    columns = _insert_contract_columns()
    assert columns, "INSERT contract parsed to zero columns"
    canonical = _CANONICAL_BLOCK
    for column in columns:
        assert re.search(rf"\b{column}\s+(VARCHAR|INTEGER|UUID|TIMESTAMP)", canonical), (
            f"column {column!r} from _INSERT_SCAN_SQL is missing from 050's canonical shape"
        )


def _canonical_block() -> str:
    text = _repair_source()
    start = text.index("CREATE TABLE IF NOT EXISTS drift_scans")
    end = text.index(");", start)
    return text[start:end]


_CANONICAL_BLOCK = _canonical_block()


# ---------------------------------------------------------------------------
# Live-schema fence (opt-in): the migrated DB must actually carry the contract
# ---------------------------------------------------------------------------

#: Canonical contract: column -> (type fragment, not-null, has-default)
_CONTRACT_COLUMNS = {
    "id": ("character varying", True, False),
    "workspace_id": ("character varying", True, False),
    "project_id": ("character varying", False, False),  # nullable BY DESIGN (021)
    "layer": ("character varying", True, True),
    "tool": ("character varying", True, True),
    "status": ("character varying", True, False),
    "classification": ("character varying", False, False),
    "exit_code": ("integer", False, False),
    "started_at": ("timestamp with time zone", True, True),
    "finished_at": ("timestamp with time zone", False, False),
    "org_id": ("uuid", False, False),
}

#: Draft-017 artifacts that must NOT survive the repair.
_ORPHAN_COLUMNS = {"planned_add", "planned_change", "planned_destroy", "diagnostics_json"}
_ORPHAN_INDEXES = {"ix_drift_scans_project_started", "ix_drift_scans_workspace_started"}


@pytest.mark.integration
@pytest.mark.skipif(
    not os.environ.get(_LIVE_DSN_ENV),
    reason=f"set {_LIVE_DSN_ENV}=postgresql+asyncpg://... to run the live schema fence",
)
def test_live_database_carries_the_drift_scans_contract() -> None:
    """pg_attribute/pg_indexes inspection of a database migrated through 050."""
    import asyncio

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    dsn = os.environ[_LIVE_DSN_ENV]  # create_async_engine wants the +asyncpg dialect intact

    async def _inspect() -> dict:
        engine = create_async_engine(dsn)
        try:
            async with engine.connect() as conn:
                cols = (
                    await conn.execute(
                        text(
                            "SELECT a.attname, format_type(a.atttypid, a.atttypmod) AS type, "
                            "a.attnotnull, (d.adbin IS NOT NULL) AS has_default "
                            "FROM pg_attribute a "
                            "LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum "
                            "WHERE a.attrelid = 'drift_scans'::regclass "
                            "AND a.attnum > 0 AND NOT a.attisdropped"
                        )
                    )
                ).fetchall()
                idx = (
                    await conn.execute(
                        text("SELECT indexname FROM pg_indexes WHERE tablename = 'drift_scans'")
                    )
                ).fetchall()
            return {
                "columns": {r[0]: (r[1], r[2], r[3]) for r in cols},
                "indexes": {r[0] for r in idx},
            }
        finally:
            await engine.dispose()

    state = asyncio.run(_inspect())
    columns = state["columns"]
    indexes = state["indexes"]

    assert set(columns) == set(_CONTRACT_COLUMNS), (
        f"drift_scans columns drifted: missing={set(_CONTRACT_COLUMNS) - set(columns)}, "
        f"unexpected={set(columns) - set(_CONTRACT_COLUMNS)}"
    )
    for name, (type_fragment, not_null, has_default) in _CONTRACT_COLUMNS.items():
        actual_type, actual_notnull, actual_default = columns[name]
        assert type_fragment in actual_type, f"{name}: type {actual_type!r} !~ {type_fragment!r}"
        assert actual_notnull is not_null, f"{name}: not-null {actual_notnull}, want {not_null}"
        assert actual_default is has_default, f"{name}: default {actual_default}, want {has_default}"

    assert not (set(columns) & _ORPHAN_COLUMNS), "draft-era orphan columns survived the repair"
    assert not (indexes & _ORPHAN_INDEXES), "draft-era orphan indexes survived the repair"
    assert "idx_drift_scans_ws" in indexes, "scheduler hot-path index missing"