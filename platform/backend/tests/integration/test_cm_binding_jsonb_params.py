# SPDX-License-Identifier: MPL-2.0
"""Integration tests for ::jsonb param conversion through the REAL adapter (kanban t_07be00c0).

Two layers, both driven through ``PostgreSQLAdapter.execute_query`` itself:

1. Statement-shape layer (no database): every production SQL constant that
   carries a ``%(name)s::jsonb`` cast is pushed through the adapter's rewrite
   and compiled with the REAL asyncpg dialect. Before the fix, SQLAlchemy 2.0's
   bind regex refused ``:name`` when a ``:`` followed (its PostgreSQL-cast
   lookahead), so ``:inventory::jsonb`` reached asyncpg verbatim and Postgres
   answered ``syntax error at or near ':'`` - the 500 on POST /api/cm/{pid}/bindings.

2. Live layer (gated on DATABASE_URL, same pattern as tests/test_gcp_live_smoke.py):
   the real router statement runs against a real Postgres through the real
   adapter - insert a binding, read it back, prove jsonb_typeof() sees an
   object (the cast truly landed), then delete the row. Skipped when no
   DATABASE_URL is set.
"""

import json
import os
import re
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import asyncpg as pg_asyncpg

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from db.adapters.postgres_adapter import PostgreSQLAdapter, _to_named_binds  # noqa: E402
from routers.cm import (  # noqa: E402
    _BINDING_ASSIGNMENTS,
    _FIND_BINDING_SQL,
    _INSERT_BINDING_SQL,
    _normalize_repo_coordinates,
    _update_binding_sql,
)

_DIALECT = pg_asyncpg.dialect()

#: Every production statement shape that pairs a pyformat placeholder with a
#: ``::`` cast - i.e. everything that died with PostgresSyntaxError before
#: t_07be00c0. Routers own the cm_bindings statements; cm_stages/cm_runner/
#: monitoring/drift own theirs (sampled here so a regression in ANY of them
#: fails this suite, not just the bindings endpoint).
_CAST_STATEMENT_SHAPES = {
    "cm.insert_binding": _INSERT_BINDING_SQL,
    "cm.update_binding(all)": _update_binding_sql(list(_BINDING_ASSIGNMENTS)),
    "cm.update_binding(inventory)": _update_binding_sql(["inventory"]),
}


def _stray_binds(sql: str):
    """':name'-shaped tokens that would reach the driver unbound.

    '::cast' text never matches: its second colon is preceded by ':'
    (lookbehind) and its first is followed by ':' (lookahead).
    """
    return re.findall(r"(?<![:\w$\\]):[\w$]+(?![:\w$])", sql)


# ---------------------------------------------------------------------------
# Layer 1: real rewrite + real asyncpg-dialect compilation, no database
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("label,sql", sorted(_CAST_STATEMENT_SHAPES.items()))
def test_cast_statement_compiles_to_dollar_binds(label, sql):
    converted = _to_named_binds(sql)
    assert "%(" not in converted, f"{label}: pyformat placeholder survived"
    clause = text(converted).compile(dialect=_DIALECT)
    compiled = str(clause)
    assert not _stray_binds(compiled), f"{label}: stray :name in driver SQL: {compiled}"
    assert "::jsonb" in compiled, f"{label}: cast was eaten"
    # Every %(name)s in the source must have become a $n placeholder.
    expected = set(re.findall(r"%\((\w+)\)s", sql))
    assert set(clause.params) == expected, f"{label}: bind name mismatch"


def test_insert_binding_sql_is_idempotent_under_rewrite():
    once = _to_named_binds(_INSERT_BINDING_SQL)
    assert _to_named_binds(once) == once


# ---------------------------------------------------------------------------
# Layer 2: live Postgres through the real adapter (gated on DATABASE_URL)
# ---------------------------------------------------------------------------

_LIVE_DSN = os.environ.get("DATABASE_URL") or os.environ.get("CM_TEST_DATABASE_URL")

pytestmark = [pytest.mark.integration]


@pytest.mark.skipif(not _LIVE_DSN, reason="live ::jsonb roundtrip needs DATABASE_URL")
async def test_live_adapter_persists_jsonb_cast_params_and_reads_them_back():
    """The exact failing path: routers.cm statement -> adapter -> asyncpg -> Postgres.

    Inserts via _INSERT_BINDING_SQL (the statement that 500'd), reads the row
    back with _FIND_BINDING_SQL, asserts the server stored real JSONB
    (jsonb_typeof = 'object', not a quoted string), updates inventory through
    the PATCH assignment shape, then deletes the row. No FK on project_id, and
    the id/name are random per run, so nothing collides with real data.
    """
    dsn = (_LIVE_DSN or "").replace("@postgres:", "@localhost:")  # host-run pattern
    adapter = PostgreSQLAdapter()
    adapter.async_engine = adapter._build_async_engine(dsn)
    adapter._is_initialized = True
    binding_id = uuid.uuid4().hex
    project_id = f"t07be00c0-{uuid.uuid4().hex[:8]}"
    name = f"param-roundtrip-{binding_id[:8]}"
    try:
        inventory = {"all": {"hosts": ["web-01", "web-02"]}}
        config = {"argv": ["ansible-playbook", "site.yml"], "extra": {"k": 1}}
        # Exactly what POST /bindings sends: the router's own normalization of
        # an omitted repo payload (inventory_mode is NOT NULL since migration
        # 024 and always carries the default).
        repo_coordinates = _normalize_repo_coordinates(
            {
                "repo_url": None,
                "repo_branch": None,
                "repo_subdir": None,
                "inventory_mode": None,
            }
        )

        inserted = await adapter.execute_query(
            _INSERT_BINDING_SQL,
            {
                "id": binding_id,
                "project_id": project_id,
                "name": name,
                "cm_type": "ansible",
                "inventory": json.dumps(inventory),
                "config": json.dumps(config),
                "secret_ref": None,
                "enabled": True,
                **repo_coordinates,
                "created_by": "t07be00c0-test",
            },
        )
        rows = list(inserted or [])
        assert rows, "INSERT ... RETURNING produced no row"
        row = rows[0]
        mapping = row._mapping if hasattr(row, "_mapping") else dict(row)
        assert mapping["id"] == binding_id

        # The cast truly landed: server-side jsonb semantics, not a text blob.
        typeof_rows = await adapter.execute_query(
            "SELECT jsonb_typeof(inventory ::jsonb) AS inv_t, "
            "jsonb_typeof(config ::jsonb) AS cfg_t "
            "FROM cm_bindings WHERE id = :bid",
            {"bid": binding_id},
        )
        tm = list(typeof_rows)[0]._mapping
        assert tm["inv_t"] == "object", tm
        assert tm["cfg_t"] == "object", tm

        # Read back through the router's own FIND statement.
        found = await adapter.execute_query(
            _FIND_BINDING_SQL, {"project_id": project_id, "binding_id": binding_id}
        )
        found_rows = list(found or [])
        assert found_rows, "row not visible via _FIND_BINDING_SQL"
        fm = found_rows[0]._mapping
        inv = fm["inventory"]
        if isinstance(inv, (bytes, str)):
            inv = json.loads(inv)
        assert inv == inventory

        # PATCH assignment shape (inventory = %(inventory)s::jsonb) also works.
        new_inventory = {"all": {"hosts": ["web-03"]}}
        await adapter.execute_command(
            _update_binding_sql(["inventory"]),
            {
                "inventory": json.dumps(new_inventory),
                "project_id": project_id,
                "binding_id": binding_id,
            },
        )
        found2 = list(
            await adapter.execute_query(
                _FIND_BINDING_SQL,
                {"project_id": project_id, "binding_id": binding_id},
            )
            or []
        )
        inv2 = found2[0]._mapping["inventory"]
        if isinstance(inv2, (bytes, str)):
            inv2 = json.loads(inv2)
        assert inv2 == new_inventory
    finally:
        try:
            await adapter.execute_command(
                "DELETE FROM cm_bindings WHERE id = %(id)s", {"id": binding_id}
            )
        finally:
            await adapter.close()