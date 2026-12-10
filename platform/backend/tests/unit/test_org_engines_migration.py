# SPDX-License-Identifier: MPL-2.0
"""Migration-graph + idempotence hygiene for the P5.8 engine registry (049).

Same family as ``test_drift_migration_chain.py`` / ``test_budget_gate.py``:
alembic walks LINKS, not integers, and a duplicated revision id or a forked
chain stays invisible until ``alembic upgrade head`` detonates on somebody's
laptop. Everything here is parsed with :mod:`ast` and plain text - no database,
no alembic runtime, no network - which is exactly why it runs in the unit suite.

Guards encoded:

  * ``049`` exists, declares ``revision = "049"`` matching its filename prefix,
    and chains onto the revision that was the TIP when it was authored (048);
  * the WHOLE graph still has ONE head (the head itself is deliberately NOT
    pinned - parallel workstreams legitimately stack above this revision);
  * the DDL is IDEMPOTENT and replay-safe: ``CREATE TABLE IF NOT EXISTS``,
    ``CREATE INDEX IF NOT EXISTS``, named-CHECK guards through ``pg_constraint``
    (CHECK has no IF NOT EXISTS) and an ``ON CONFLICT DO NOTHING`` backfill;
  * the backfill registers every PRE-EXISTING org as ``shared`` - the mass-market
    default - without ever demoting a row an operator already promoted;
  * the card is ADDITIVE ONLY: no ``ALTER``/``DROP`` against a pre-existing
    table, so reverting it cannot lose tenant data;
  * the vocabulary in the DDL matches the constants in ``db/engine_router.py``
    (a renamed kind in one place and not the other is a silent mis-route);
  * the columns the router SELECTs exist in the DDL;
  * the provisioner script is syntactically valid, executable, refuses a DSN as
    ``--dsn-ref``, and its ``--dry-run`` plan mentions the registry upsert
    without contacting anything.

Run with::

    cd platform/backend && .venv/bin/python -m pytest tests/unit/test_org_engines_migration.py -q
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
REPO_ROOT = BACKEND_ROOT.parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

MIGRATIONS_DIR = BACKEND_ROOT / "migrations" / "versions"
CARD_REVISION = "049"
CARD_PARENT = "048"
MIGRATION_FILE = MIGRATIONS_DIR / f"{CARD_REVISION}_org_engines_registry.py"
ROUTER_FILE = BACKEND_ROOT / "db" / "engine_router.py"
PROVISIONER = REPO_ROOT / "scripts" / "provision_dedicated_db.sh"

ORG_UUID = "11111111-1111-1111-1111-111111111111"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _module_source(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _revision_map() -> Dict[str, Optional[str]]:
    """``{revision: down_revision}`` for every numbered migration file."""
    revisions: Dict[str, Optional[str]] = {}
    for path in sorted(MIGRATIONS_DIR.glob("[0-9]*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        rev = down = None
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
                rev = literal
            else:
                down = literal
        if rev:
            revisions[rev] = down
    return revisions


def _statements(fn_name: str = "upgrade") -> str:
    """Every SQL fragment ``fn_name`` can emit, helpers included.

    The migration factors the CHECK-constraint probe into a local helper (the
    idiom of 013/015/048), so a naive walk of ``upgrade`` alone would miss the
    constraints entirely and the test would pass vacuously. Here the traversal
    follows local calls transitively and harvests every string constant, which
    keeps f-string interpolations (``{constraint}``) visible as the surrounding
    literal text they contribute.
    """
    tree = ast.parse(_module_source(MIGRATION_FILE))
    helpers = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
    if fn_name not in helpers:
        raise AssertionError(f"migration declares no {fn_name}()")

    # Constraint names live in module-level constants (``_ENGINE_KIND_CHECK``);
    # resolve those references too, or the vocabulary checks pass vacuously.
    constants: Dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and isinstance(node.value, ast.Constant):
                if isinstance(node.value.value, str):
                    constants[target.id] = node.value.value

    pending = [fn_name]
    visited = set()
    chunks: List[str] = []
    while pending:
        name = pending.pop()
        if name in visited or name not in helpers:
            continue
        visited.add(name)
        for node in ast.walk(helpers[name]):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                chunks.append(node.value)
            elif isinstance(node, ast.Name) and node.id in constants:
                chunks.append(constants[node.id])
            elif isinstance(node, ast.Call):
                callee = node.func
                if isinstance(callee, ast.Name) and callee.id in helpers:
                    pending.append(callee.id)
    return "\n".join(chunks)


def _checks() -> Dict[str, str]:
    """``{constraint name: CHECK expression}`` as ``upgrade`` installs them.

    Matching on loose substrings is not enough: ``'dedicated'`` also appears in
    the ref-required constraint and ``'active'`` in the backfill, so a CHECK
    that LOST a vocabulary value would still pass. Parsing the ``_add_check``
    calls pins each constraint to its own expression.
    """
    tree = ast.parse(_module_source(MIGRATION_FILE))
    constants: Dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and isinstance(node.value, ast.Constant):
                if isinstance(node.value.value, str):
                    constants[target.id] = node.value.value

    found: Dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef) or node.name != "upgrade":
            continue
        for call in ast.walk(node):
            if not isinstance(call, ast.Call) or getattr(call.func, "id", "") != "_add_check":
                continue
            if len(call.args) < 2:
                continue
            name_node, expr_node = call.args[0], call.args[1]
            name = (
                constants.get(name_node.id)
                if isinstance(name_node, ast.Name)
                else getattr(name_node, "value", None)
            )
            expression = getattr(expr_node, "value", None)
            if isinstance(name, str) and isinstance(expression, str):
                found[name] = expression
    return found


def _in_values(expression: str) -> List[str]:
    """Values of an ``IN (...)`` list, quotes stripped."""
    match = re.search(r"IN\s*\(([^)]*)\)", expression)
    assert match, f"no IN-list in {expression!r}"
    return [item.strip().strip("'") for item in match.group(1).split(",")]


# ---------------------------------------------------------------------------
# 1. Graph hygiene
# ---------------------------------------------------------------------------


def test_migration_file_exists_and_is_numbered_like_its_revision():
    assert MIGRATION_FILE.is_file(), "P5.8 registry migration is missing"
    assert MIGRATION_FILE.name.startswith(f"{CARD_REVISION}_")


def test_card_chains_onto_the_tip_it_was_authored_against():
    revisions = _revision_map()

    assert CARD_REVISION in revisions, "revision 049 not declared"
    assert revisions[CARD_REVISION] == CARD_PARENT


def test_whole_graph_still_has_exactly_one_head():
    """Not pinned to 049: later cards stack above it by design."""
    revisions = _revision_map()

    heads = {rev for rev in revisions if rev not in set(revisions.values())}

    assert len(heads) == 1, f"expected exactly one migration head, got {sorted(heads)}"


def test_no_duplicate_revision_ids():
    seen: Dict[str, List[str]] = {}
    for path in sorted(MIGRATIONS_DIR.glob("[0-9]*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target = node.targets[0]
                if isinstance(target, ast.Name) and target.id == "revision":
                    if isinstance(node.value, ast.Constant):
                        seen.setdefault(str(node.value.value), []).append(path.name)

    duplicates = {rev: files for rev, files in seen.items() if len(files) > 1}

    assert duplicates == {}, f"duplicate revision ids: {duplicates}"


# ---------------------------------------------------------------------------
# 2. Idempotence / replay safety
# ---------------------------------------------------------------------------


def test_table_creation_is_conditional():
    assert "CREATE TABLE IF NOT EXISTS org_engines" in _statements()


def test_index_creation_is_conditional():
    assert "CREATE INDEX IF NOT EXISTS ix_org_engines_engine_kind" in _statements()


def test_constraints_are_added_through_a_name_probe():
    """CHECK has no IF NOT EXISTS - the pg_constraint probe is the idiom."""
    sql = _statements()

    assert "pg_constraint" in sql
    checks = _checks()
    for constraint in (
        "org_engines_engine_kind_allowed",
        "org_engines_status_allowed",
        "org_engines_dsn_ref_not_a_dsn",
        "org_engines_dsn_ref_required_when_dedicated",
    ):
        assert constraint in checks, f"named CHECK {constraint} missing"


def test_unique_constraint_pins_one_engine_per_org():
    ddl = _statements()

    assert "CONSTRAINT org_engines_org_id_key UNIQUE (org_id)" in ddl
    assert "org_id UUID NOT NULL REFERENCES organizations (id) ON DELETE CASCADE" in ddl


def test_backfill_registers_every_existing_org_as_shared_and_is_replay_safe():
    sql = _statements()

    assert "INSERT INTO org_engines" in sql
    assert "FROM organizations" in sql
    assert "'shared'" in sql
    assert "ON CONFLICT (org_id) DO NOTHING" in sql, (
        "a re-run must converge, not duplicate or demote a promoted org"
    )


def test_downgrade_removes_only_what_upgrade_created():
    sql = _statements("downgrade")

    assert "DROP TABLE IF EXISTS org_engines" in sql
    assert "DROP INDEX IF EXISTS ix_org_engines_engine_kind" in sql
    assert "organizations" not in sql, "the downgrade must not touch the org table"


# ---------------------------------------------------------------------------
# 3. Additive-only (rolling this card back cannot lose tenant data)
# ---------------------------------------------------------------------------


def test_upgrade_touches_no_pre_existing_table():
    sql = _statements()

    assert "ALTER TABLE organizations" not in sql
    assert "ALTER TABLE org_memberships" not in sql
    assert "DROP TABLE" not in sql
    assert "DELETE FROM" not in sql


def test_registry_rejects_a_plaintext_dsn_structurally():
    """The strongest guarantee in the card lives in the DDL, not in review."""
    sql = _statements()

    assert "org_engines_dsn_ref_not_a_dsn" in sql
    assert "position('://' IN dsn_ref) = 0" in sql
    # A dedicated row must carry a pointer; a shared row must not imply one.
    assert "(engine_kind = 'dedicated') = (dsn_ref IS NOT NULL" in sql


def test_dsn_column_is_documented_as_a_pointer():
    source = _module_source(MIGRATION_FILE)

    assert "dsn_ref" in source
    assert "POINT" in source.upper() or "pointer" in source.lower()


# ---------------------------------------------------------------------------
# 4. DDL <-> router agreement
# ---------------------------------------------------------------------------


def test_router_reads_only_columns_the_ddl_defines():
    ddl = _statements()
    router = _module_source(ROUTER_FILE)

    select = re.search(r"_REGISTRY_SQL\s*=\s*\"\"\"(.*?)\"\"\"", router, re.DOTALL)
    assert select, "engine_router._REGISTRY_SQL not found"
    projection = re.search(r"SELECT\s+(.*?)\s+FROM", select.group(1), re.DOTALL)
    assert projection, "cannot parse the registry projection"

    for column in (item.strip() for item in projection.group(1).split(",")):
        assert column in ddl, f"router selects {column!r} but the DDL does not define it"
    assert "FROM org_engines" in select.group(1)


def test_engine_kind_check_lists_exactly_shared_and_dedicated():
    from db import engine_router as er

    expression = _checks()["org_engines_engine_kind_allowed"]

    assert _in_values(expression) == [er.ENGINE_SHARED, er.ENGINE_DEDICATED]


def test_status_check_lists_exactly_the_three_lifecycle_states():
    from db import engine_router as er

    expression = _checks()["org_engines_status_allowed"]

    assert _in_values(expression) == [
        er.STATUS_PROVISIONING,
        er.STATUS_ACTIVE,
        er.STATUS_RETIRED,
    ]


def test_router_knows_every_vocabulary_value_the_ddl_permits():
    from db import engine_router as er

    checks = _checks()
    allowed_kinds = set(_in_values(checks["org_engines_engine_kind_allowed"]))
    allowed_statuses = set(_in_values(checks["org_engines_status_allowed"]))

    assert {er.ENGINE_SHARED, er.ENGINE_DEDICATED} == allowed_kinds
    assert {er.STATUS_PROVISIONING, er.STATUS_ACTIVE, er.STATUS_RETIRED} == allowed_statuses


def test_router_defaults_agree_with_the_column_defaults():
    ddl = _statements()
    from db import engine_router as er

    assert "engine_kind VARCHAR(32) NOT NULL DEFAULT 'shared'" in ddl
    assert "status VARCHAR(32) NOT NULL DEFAULT 'active'" in ddl
    assert er.ENGINE_SHARED == "shared"
    assert er.STATUS_ACTIVE == "active"


# ---------------------------------------------------------------------------
# 5. Provisioner script
# ---------------------------------------------------------------------------


def test_provisioner_exists_and_is_executable():
    assert PROVISIONER.is_file(), "scripts/provision_dedicated_db.sh is missing"
    assert os.access(PROVISIONER, os.X_OK), "provisioner must be executable"


def test_provisioner_parses_as_bash():
    result = subprocess.run(["bash", "-n", str(PROVISIONER)], capture_output=True, text=True)

    assert result.returncode == 0, result.stderr


def test_provisioner_upserts_the_registry_with_a_pointer_not_a_dsn():
    source = PROVISIONER.read_text(encoding="utf-8")

    assert "INSERT INTO org_engines" in source
    assert "ON CONFLICT (org_id) DO UPDATE" in source
    assert "'dedicated'" in source
    # The pointer is a parameter; a literal connection string is refused.
    assert "--dsn-ref must be a secret-store pointer, never a DSN" in source


def test_provisioner_never_echoes_the_generated_password():
    source = PROVISIONER.read_text(encoding="utf-8")

    assert "echo \"$NEW_PASSWORD\"" not in source
    assert "echo $NEW_PASSWORD" not in source
    # It travels through the environment, which ps cannot read.
    assert "PGPASSWORD" in source


def test_provisioner_dry_run_plans_the_registry_upsert_offline():
    result = subprocess.run(
        [
            "bash",
            str(PROVISIONER),
            "--org",
            ORG_UUID,
            "--slug",
            "acme",
            "--dry-run",
            "--skip-backup-entry",
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "HOME": str(REPO_ROOT)},
    )

    combined = result.stdout + result.stderr

    assert result.returncode == 0, combined[-2000:]
    assert "INSERT INTO org_engines" in combined
    assert "CREATE DATABASE iacgenie_acme" in combined
    assert "openbao:secret/data/org-engines/acme#dsn" in combined
    assert "dry_run=1" in combined


def test_provisioner_refuses_a_dsn_as_the_reference():
    result = subprocess.run(
        [
            "bash",
            str(PROVISIONER),
            "--org",
            ORG_UUID,
            "--slug",
            "acme",
            "--dsn-ref",
            "postgresql://user:pass@host:5432/db",
            "--dry-run",
        ],
        capture_output=True,
        text=True,
    )

    assert result.returncode != 0
    assert "never a DSN" in result.stderr


@pytest.mark.parametrize(
    "extra,message",
    [
        ([], "--org"),
        (["--org", ORG_UUID], "--slug"),
        (["--org", "not-a-uuid", "--slug", "acme"], "UUID"),
        (["--org", ORG_UUID, "--slug", "Acme Corp"], "--slug"),
    ],
)
def test_provisioner_validates_its_inputs(extra, message):
    result = subprocess.run(
        ["bash", str(PROVISIONER), "--dry-run", *extra], capture_output=True, text=True
    )

    assert result.returncode != 0
    assert message in result.stderr


def test_ansible_snippets_ship_as_a_proposal_only():
    """Ansible is SSOT: the automation ships as documentation, never applied."""
    proposal = REPO_ROOT / "scripts" / "PROPOSAL-ansible-dedicated-db-snippets.md"

    assert proposal.is_file(), "the Ansible task-snippet proposal is missing"
    text = proposal.read_text(encoding="utf-8")

    assert "PROPOSAL ONLY" in text
    assert "infra/ansible/**" in text
    # ...and the card really did not touch the live-infra tree.
    changed = subprocess.run(
        ["git", "diff", "--name-only", "HEAD", "--", "infra/ansible"],
        capture_output=True,
        text=True,
        cwd=str(REPO_ROOT),
        check=False,
    )
    assert changed.stdout.strip() == "", "P5.8 must not modify infra/ansible/**"
    assert "iacgenie_dedicated_enabled" in text
