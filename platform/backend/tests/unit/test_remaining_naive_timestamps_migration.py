# SPDX-License-Identifier: MPL-2.0
"""Regression fence for the remaining-naive-timestamps migration 055 (kanban T15).

The drift + remediation + approval + observation lane stamps AWARE UTC
datetimes into columns that migrations 021/022/023/029/038/040 declared as
naive ``TIMESTAMP``. On any stock database asyncpg refuses the bind
(``DataError``) - every proposal INSERT, approval stamp, change-window,
escalation, CM fact capture, shadow-infra snapshot and AWS-config relay row
dies before commit; production was still affected at authoring time (dev
``remediation_proposals`` was aligned MANUALLY during T12, which is why the
live 500 stopped reproducing there). Migration 055 reshapes all fourteen
columns across seven tables to ``TIMESTAMPTZ`` behind a per-column
``data_type`` probe, mirroring 053's fix for ``drift_events`` and 054's for
the notification lane. The writers were already correct - this revision is
the WHOLE database-side change, which makes it exactly the kind of change
that silently rots when someone later "simplifies" a probe away.

Two fences guard it, same posture as test_notification_timestamps_migration.py:

1. SOURCE fences (always run, no DB): revision identity, single-head graph at
   055, the type-change probe, the ``AT TIME ZONE 'UTC'`` conversion clause, a
   literal for every table/column pair in the map, replay-safety markers on
   both legs, the mirrored downgrade, and map-equality with the migration's
   own ``_TIMESTAMP_COLUMNS`` (the completeness fence).
2. LIVE-schema fence (opt-in, ``IACGENIE_TEST_DATABASE_URL``): after a real
   ``alembic upgrade head``, every mapped column must be
   ``timestamp with time zone``.
"""

from __future__ import annotations

import ast
import os
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend

MIGRATIONS_DIR = BACKEND_ROOT / "migrations" / "versions"
TIMESTAMP_FILE = "055_drift_remediation_timestamps_timestamptz.py"

#: The full column map 055 must cover: every drift/remediation/approval/
#: observation-lane timestamp 021/022/023/029/038/040 declared as naive
#: TIMESTAMP with an AWARE writer. All fourteen columns on all seven tables.
#: MUST equal the migration's own _TIMESTAMP_COLUMNS (fence below).
_TIMESTAMP_COLUMNS = {
    "remediation_proposals": ("created_at", "updated_at", "approved_at"),
    "change_windows": ("created_at",),
    "proposal_escalations": ("created_at", "resolved_at"),
    "monitoring_schedules": ("created_at", "updated_at"),
    "cm_fact_snapshots": ("captured_at",),
    "shadow_infra_snapshots": ("scan_started_at", "scan_finished_at", "created_at", "updated_at"),
    "aws_config_events": ("received_at",),
}

_LIVE_DSN_ENV = "IACGENIE_TEST_DATABASE_URL"


# ---------------------------------------------------------------------------
# Migration-graph helpers (same self-contained technique as the chain fences)
# ---------------------------------------------------------------------------


def _revision_literals(path: Path) -> tuple:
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


def _heads() -> list:
    revisions: dict = {}
    parents: set = set()
    for path in sorted(MIGRATIONS_DIR.glob("[0-9]*.py")):
        revision, down = _revision_literals(path)
        if not revision:
            continue
        revisions[revision] = path.name
        if down:
            parents.add(down)
    return sorted(set(revisions) - parents)


def _timestamp_source() -> str:
    return (MIGRATIONS_DIR / TIMESTAMP_FILE).read_text(encoding="utf-8")


def _function_source(name: str) -> str:
    """Raw source of one top-level function, sliced by its recorded line span."""
    text = _timestamp_source()
    lines = text.splitlines()
    tree = ast.parse(text)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return "\n".join(lines[node.lineno - 1 : node.end_lineno])
    raise AssertionError(f"migration 055 must define {name}()")


def _upgrade_source() -> str:
    return _function_source("upgrade")


def _downgrade_source() -> str:
    return _function_source("downgrade")


def _migration_column_map() -> dict:
    """The migration's own _TIMESTAMP_COLUMNS literal, parsed from source."""
    tree = ast.parse(_timestamp_source())
    for node in tree.body:
        target = value = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        if isinstance(target, ast.Name) and target.id == "_TIMESTAMP_COLUMNS":
            return {k: tuple(v) for k, v in ast.literal_eval(value).items()}
    raise AssertionError("migration 055 must declare _TIMESTAMP_COLUMNS")


# ---------------------------------------------------------------------------
# Revision identity + graph shape
# ---------------------------------------------------------------------------


def test_timestamp_revision_exists_and_chains_onto_054() -> None:
    path = MIGRATIONS_DIR / TIMESTAMP_FILE
    assert path.is_file(), f"{TIMESTAMP_FILE} must exist"
    revision, down = _revision_literals(path)
    assert revision == "055"
    assert down == "054"


def test_filename_prefix_matches_its_revision_id() -> None:
    assert TIMESTAMP_FILE.startswith("055_"), "filename prefix must match revision id"


def test_graph_still_has_exactly_one_head() -> None:
    # Head advanced 054 -> 055 by T15 (remaining drift/remediation-lane
    # timestamps TIMESTAMPTZ), then 055 -> 056 by T4 (notifications.proposal_id
    # link), then 056 -> 057 by t_5f0211bb (projects CM sandbox + drift
    # columns); the graph must stay single-head - never two
    # tips, always one chain.
    heads = _heads()
    assert heads == ["060"], f"unexpected heads: {heads}"  # bumped from 059 by card T4


def test_fence_map_equals_the_migrations_own_map() -> None:
    # Completeness fence: a silently dropped column here (or there) is the
    # exact failure this card exists to fix. Both maps must agree verbatim.
    assert _migration_column_map() == _TIMESTAMP_COLUMNS


# ---------------------------------------------------------------------------
# Source fences: upgrade leg
# ---------------------------------------------------------------------------


def test_upgrade_casts_every_lane_timestamp_to_timestamptz_behind_a_probe() -> None:
    text = _upgrade_source()
    # Probe first: replaying on an already-aligned database must be a no-op.
    assert "information_schema.columns" in text
    assert "data_type <> 'timestamp with time zone'" in text
    assert "TYPE TIMESTAMPTZ USING" in text
    # Naive values are read AS UTC (the containers' own frame), per 053/054.
    assert "AT TIME ZONE ''UTC''" in text
    # EVERY table/column pair in the map needs a literal in the upgrade leg -
    # a silently dropped column is the exact failure this card exists to fix.
    for table, columns in _TIMESTAMP_COLUMNS.items():
        assert f"table_name = '{table}'" in text, f"missing table literal: {table}"
        for column in columns:
            assert f"'{column}'" in text, f"missing column literal: {table}.{column}"


def test_upgrade_is_replay_safe_by_construction() -> None:
    text = _upgrade_source()
    # The markers that make "upgrade twice" a no-op, statically, per table.
    assert "DO $$" in text
    assert "IF EXISTS" in text
    assert "information_schema.columns" in text
    assert "data_type <> 'timestamp with time zone'" in text


# ---------------------------------------------------------------------------
# Source fences: downgrade leg (mirrored, deliberately lossy like 053/054)
# ---------------------------------------------------------------------------


def test_downgrade_is_replay_safe_and_reverses_the_reshape() -> None:
    text = _downgrade_source()
    # Same probe discipline on the way back down.
    assert "DO $$" in text
    assert "IF EXISTS" in text
    assert "data_type = 'timestamp with time zone'" in text
    # Reversal: back to naive TIMESTAMP, reading each value as UTC (drops the
    # zone label, keeps the instant - the pre-055 contract, same tradeoff 053).
    assert "TYPE TIMESTAMP USING" in text
    assert "AT TIME ZONE ''UTC''" in text
    for table, columns in _TIMESTAMP_COLUMNS.items():
        assert f"table_name = '{table}'" in text, f"missing table literal: {table}"
        for column in columns:
            assert f"'{column}'" in text, f"missing column literal: {table}.{column}"


# ---------------------------------------------------------------------------
# Live-schema fence (opt-in; needs a database migrated through 055)
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.skipif(
    not os.environ.get(_LIVE_DSN_ENV),
    reason=f"set {_LIVE_DSN_ENV}=postgresql+asyncpg://... to run the live schema fence",
)
def test_live_database_carries_timestamptz_on_the_whole_lane() -> None:
    """After ``alembic upgrade head``, every mapped column must be timestamptz."""
    import asyncio

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    dsn = os.environ[_LIVE_DSN_ENV]  # create_async_engine wants the +asyncpg dialect intact

    async def _inspect() -> dict:
        engine = create_async_engine(dsn)
        try:
            async with engine.connect() as conn:
                rows = (
                    await conn.execute(
                        text(
                            "SELECT table_name, column_name, data_type "
                            "FROM information_schema.columns "
                            "WHERE table_name IN ('remediation_proposals', "
                            "'change_windows', 'proposal_escalations', "
                            "'monitoring_schedules', 'cm_fact_snapshots', "
                            "'shadow_infra_snapshots', 'aws_config_events')"
                        )
                    )
                ).all()
            return {(row[0], row[1]): row[2] for row in rows}
        finally:
            await engine.dispose()

    types = asyncio.run(_inspect())
    for table, columns in _TIMESTAMP_COLUMNS.items():
        for column in columns:
            assert types.get((table, column)) == "timestamp with time zone", (
                f"{table}.{column} is not timestamptz after upgrade head"
            )
