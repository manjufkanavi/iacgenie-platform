# SPDX-License-Identifier: MPL-2.0
"""Regression fence for the cadence floor migration 052 (kanban T3).

The floor moved from 1 hour to 10 minutes: ``monitoring_schedules.cadence_hours``
casts INTEGER -> DOUBLE PRECISION and the range CHECK is re-added with a
``1.0 / 6.0`` lower bound. The scheduler was already float-safe, so this
revision is the WHOLE database-side change - which makes it exactly the kind of
change that silently rots when someone later "simplifies" a probe away.

Two fences guard it, same posture as test_drift_scans_schema_contract.py:

1. SOURCE fences (always run, no DB): revision identity, single-head graph,
   the type-change probe, the constraint drop/re-add, the exact floor literal,
   the fail-loud fractional-row downgrade, and the replay-safety markers.
2. LIVE-schema fence (opt-in, ``IACGENIE_TEST_DATABASE_URL``): after a real
   ``alembic upgrade head``, the column must be ``double precision`` and the
   range constraint must exist.
"""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend

MIGRATIONS_DIR = BACKEND_ROOT / "migrations" / "versions"
FLOOR_FILE = "052_cadence_floor_ten_minutes.py"

_LIVE_DSN_ENV = "IACGENIE_TEST_DATABASE_URL"


# ---------------------------------------------------------------------------
# Migration-graph helpers (same technique as the other chain fences)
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


def _floor_source() -> str:
    return (MIGRATIONS_DIR / FLOOR_FILE).read_text(encoding="utf-8")


def _function_source(name: str) -> str:
    """Raw source of one top-level function, sliced by its recorded line span."""
    lines = _floor_source().splitlines()
    tree = ast.parse(_floor_source())
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return "\n".join(lines[node.lineno - 1 : node.end_lineno])
    raise AssertionError(f"migration 052 must define {name}()")


def _downgrade_source() -> str:
    return _function_source("downgrade")


# ---------------------------------------------------------------------------
# Revision identity + graph shape
# ---------------------------------------------------------------------------


def test_floor_revision_exists_and_chains_onto_051() -> None:
    path = MIGRATIONS_DIR / FLOOR_FILE
    assert path.is_file(), f"{FLOOR_FILE} must exist"
    revision, down = _revision_literals(path)
    assert revision == "052"
    assert down == "051"


def test_filename_prefix_matches_its_revision_id() -> None:
    assert FLOOR_FILE.startswith("052_"), "filename prefix must match revision id"


def test_graph_still_has_exactly_one_head() -> None:
    # Head advanced 052 -> 053 by the T8 E2E hotfix (drift_events TIMESTAMPTZ),
    # -> 054 by T13 (notification timestamps TIMESTAMPTZ), -> 055 by T15
    # (remaining drift/remediation-lane timestamps TIMESTAMPTZ), -> 056 by T4
    # (notifications.proposal_id link), -> 057 by t_5f0211bb (projects CM
    # sandbox + drift columns); the cadence-floor fence still requires exactly
    # one head, now 057.
    heads = _heads()
    assert heads == ["060"], f"unexpected heads: {heads}"  # bumped from 059 by card T4


# ---------------------------------------------------------------------------
# Source fences: upgrade leg
# ---------------------------------------------------------------------------


def test_upgrade_casts_integer_to_double_precision_behind_a_probe() -> None:
    text = _function_source("upgrade")
    # Probe first: replaying on an already-floored database must be a no-op.
    assert "information_schema.columns" in text
    assert "data_type = 'integer'" in text
    assert "ALTER COLUMN cadence_hours TYPE DOUBLE PRECISION" in text
    assert "cadence_hours::double precision" in text


def test_upgrade_drops_and_re_adds_the_range_constraint_with_the_new_floor() -> None:
    text = _function_source("upgrade")
    # The old 1h..168h CHECK goes away unconditionally (idempotent spelling).
    assert "DROP CONSTRAINT IF EXISTS monitoring_schedules_cadencerange" in text
    # Re-added behind the lower()-folded pg_constraint probe (021's replay lesson).
    assert "pg_constraint" in text
    assert "lower(conname) = lower(" in text
    # The floor is the DIVISION, not a decimal literal: SQL 1.0/6.0 == Python
    # 1/6 under IEEE-754, so both fuses accept exactly ten minutes.
    assert "cadence_hours >= 1.0 / 6.0" in text
    assert "cadence_hours <= 168" in text
    # A decimal approximation would REJECT the exact 1/6 value - never ship it.
    assert "0.1666" not in text and "0.1667" not in text


def test_upgrade_is_replay_safe_by_construction() -> None:
    text = _floor_source()
    # The three markers that make "upgrade twice" a no-op, statically:
    assert "IF EXISTS" in text  # the drop constraint leg
    assert "information_schema" in text  # the type-change probe
    assert "IF NOT EXISTS (" in text  # the pg_constraint probe


# ---------------------------------------------------------------------------
# Source fences: downgrade leg (fail-loud, deliberately lossy)
# ---------------------------------------------------------------------------


def test_downgrade_refuses_fractional_or_sub_hour_rows_loudly() -> None:
    text = _downgrade_source()
    assert "RAISE EXCEPTION" in text, "downgrade must fail loudly, not round silently"
    # The guard probes both failure modes: sub-hour AND fractional.
    assert "cadence_hours < 1" in text
    assert "trunc(cadence_hours)" in text


def test_downgrade_restores_the_021_shape_behind_probes() -> None:
    text = _downgrade_source()
    assert "ALTER COLUMN cadence_hours TYPE INTEGER" in text
    assert "data_type = 'double precision'" in text
    assert "CHECK (cadence_hours BETWEEN 1 AND 168)" in text
    assert "DROP CONSTRAINT IF EXISTS monitoring_schedules_cadencerange" in text


# ---------------------------------------------------------------------------
# Live-schema fence (opt-in; needs a database migrated through 052)
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.skipif(
    not os.environ.get(_LIVE_DSN_ENV),
    reason=f"set {_LIVE_DSN_ENV}=postgresql+asyncpg://... to run the live schema fence",
)
def test_live_database_carries_the_ten_minute_floor() -> None:
    """``alembic upgrade head`` then inspect column type + constraint."""
    import asyncio

    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    dsn = os.environ[_LIVE_DSN_ENV]  # create_async_engine wants the +asyncpg dialect intact

    async def _inspect() -> dict:
        engine = create_async_engine(dsn)
        try:
            async with engine.connect() as conn:
                data_type = (
                    await conn.execute(
                        text(
                            "SELECT data_type FROM information_schema.columns "
                            "WHERE table_name = 'monitoring_schedules' "
                            "AND column_name = 'cadence_hours'"
                        )
                    )
                ).scalar()
                constraint = (
                    await conn.execute(
                        text(
                            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                            "WHERE lower(conname) = lower('monitoring_schedules_cadencerange')"
                        )
                    )
                ).scalar()
            return {"data_type": data_type, "constraint": constraint or ""}
        finally:
            await engine.dispose()

    state = asyncio.run(_inspect())
    assert state["data_type"] == "double precision", state
    normalized = re.sub(r"\s+", " ", state["constraint"]).lower()
    assert "cadence_hours" in normalized
    assert "168" in normalized
    # The stored definition carries the division EXPANDED by the planner; just
    # assert the floor is at or below ten minutes plus epsilon, not the syntax.
    bounds = re.findall(r"-?\d+\.?\d*(?:e-?\d+)?", normalized)
    floors = [float(b) for b in bounds if float(b) < 1.0]
    assert floors and min(floors) <= (1.0 / 6.0) + 1e-9, state
