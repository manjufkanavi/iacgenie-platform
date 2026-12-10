# SPDX-License-Identifier: MPL-2.0
"""Graph + schema hygiene for the F2.6 ``state_addresses`` table (revision 036).

Companion to ``test_drift_migration_chain.py`` / ``test_state_versions_migration_chain.py``:
alembic walks LINKS, not integers, so a duplicate revision id or a forked chain
stays invisible until ``alembic upgrade head`` detonates on somebody's laptop.
Everything here is parsed with :mod:`ast` and plain text - no database, no
alembic runtime, no network - which is exactly why it can run in the ordinary
unit suite.

Guards encoded:

  * ``036`` exists, declares ``revision = "036"`` matching its filename prefix
    (WORKSPACE-CONVENTIONS.md), and chains onto a revision that EXISTS;
  * walking DOWN from 036 is acyclic and reaches the F2.x spine beneath it;
  * the table, its unique index, its three lookup indexes and every column the
    service selects are present, and the downgrade drops them;
  * NO foreign key sneaks in (soft refs are the documented house style, cf.
    migrations 021/023/034);
  * ``services.state_addresses._COLUMNS`` and the DDL agree column for column,
    and the upsert's conflict target IS the unique index - the two halves of the
    idempotency guarantee, checked against each other.

Global graph uniqueness is deliberately NOT asserted here: this file guards THIS
revision, and a parallel workstream's uncommitted draft squatting a neighbouring
numeral is their reconciliation to make (see 034's own NUMBERING NOTE).

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_state_addresses_migration_chain.py -q
"""

import ast
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services import state_addresses as sa  # noqa: E402

MIGRATIONS_DIR = BACKEND_ROOT / "migrations" / "versions"

#: The revision this card introduces.
REVISION = "036"
MIGRATION_FILE = f"{REVISION}_state_addresses.py"

#: Columns the table owes the extractor, the readers and the auditor.
REQUIRED_COLUMNS = (
    "id VARCHAR NOT NULL",
    "workspace_id VARCHAR NOT NULL",
    "project_id VARCHAR",
    "resource_address VARCHAR NOT NULL",
    "resource_type VARCHAR",
    "cloud_id VARCHAR",
    "arn VARCHAR",
    "cm_node VARCHAR",
    "PRIMARY KEY (id)",
    "first_seen TIMESTAMP NOT NULL",
    "last_seen TIMESTAMP NOT NULL",
    "created_at TIMESTAMP NOT NULL",
    "updated_at TIMESTAMP NOT NULL",
)

#: Index name -> the clause as it appears INSIDE ONE string literal (the
#: migration wraps long statements across adjacent literals, exactly as 034
#: does, so the assertion matches a fragment rather than a wrapped sentence).
INDEXES = (
    ("uniq_state_addresses_ws_addr", "ON state_addresses (workspace_id, resource_address)"),
    ("idx_state_addresses_cloud", "ON state_addresses (cloud_id)"),
    ("idx_state_addresses_cm_node", "ON state_addresses (cm_node)"),
    ("idx_state_addresses_project", "ON state_addresses (project_id)"),
)


# ---------------------------------------------------------------------------
# Graph introspection (stdlib only)
# ---------------------------------------------------------------------------


def _revision_literals(path: Path) -> Tuple[Optional[str], Optional[str]]:
    """Pull the scalar ``revision`` / ``down_revision`` literals out of a file."""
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


def _graph() -> Tuple[Dict[str, str], Dict[str, Optional[str]]]:
    """Map ``revision -> filename`` and ``revision -> down_revision``."""
    revisions: Dict[str, str] = {}
    revises: Dict[str, Optional[str]] = {}
    for path in sorted(MIGRATIONS_DIR.glob("[0-9]*.py")):
        revision, down_revision = _revision_literals(path)
        if not revision:
            continue  # legacy file without a scalar literal: nothing to chain
        revisions[revision] = path.name
        revises[revision] = down_revision
    return revisions, revises


def _migration_text() -> str:
    path = MIGRATIONS_DIR / MIGRATION_FILE
    assert path.is_file(), f"migration {MIGRATION_FILE} must exist"
    return path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Graph hygiene
# ---------------------------------------------------------------------------


def test_this_revision_exists_and_matches_its_filename():
    path = MIGRATIONS_DIR / MIGRATION_FILE
    assert path.is_file(), f"migration {MIGRATION_FILE} must exist"

    revision, _ = _revision_literals(path)

    assert revision == REVISION
    assert MIGRATION_FILE.split("_", 1)[0] == REVISION


def test_it_chains_onto_a_revision_that_actually_exists():
    """Links, not numerals: the parent must RESOLVE."""
    revisions, revises = _graph()

    _, down_revision = _revision_literals(MIGRATIONS_DIR / MIGRATION_FILE)

    assert down_revision, "state_addresses must chain onto a parent"
    assert down_revision != REVISION, "a revision cannot revise itself"
    assert down_revision in revisions, (
        f"{REVISION} chains onto {down_revision}, which no migration declares"
    )
    assert revises[REVISION] == down_revision


def test_walk_from_this_revision_is_acyclic_and_reaches_the_spine():
    _, revises = _graph()
    walked: List[str] = []
    cursor: Optional[str] = REVISION
    while cursor:
        walked.append(cursor)
        cursor = revises.get(cursor)

    assert walked[0] == REVISION
    assert len(set(walked)) == len(walked), f"cycle in the migration chain: {walked}"
    for position, revision in enumerate(walked[:-1]):
        assert revises.get(revision) == walked[position + 1]
    # The F2.x spine beneath this wave stays contiguous.
    assert "031" in walked, f"031 is unreachable from {REVISION}: {walked}"


# ---------------------------------------------------------------------------
# Table shape
# ---------------------------------------------------------------------------


def test_migration_creates_and_drops_the_table():
    text = _migration_text()

    assert "CREATE TABLE IF NOT EXISTS state_addresses" in text
    assert "DROP TABLE IF EXISTS state_addresses" in text


def test_migration_pins_every_required_column():
    """Whitespace-collapsing, exactly as the drift chain test does: alignment
    padding is typography, not schema."""
    text = " ".join(_migration_text().split())

    for column in REQUIRED_COLUMNS:
        assert " ".join(column.split()) in text, f"migration {REVISION} misses {column!r}"


def test_cm_node_source_is_a_closed_vocabulary_with_a_safe_default():
    """The column that makes an operator's override survive a refresh."""
    text = " ".join(_migration_text().split())

    assert "cm_node_source VARCHAR NOT NULL DEFAULT 'derived'" in text
    assert "CHECK (cm_node_source IN ('derived', 'manual'))" in text
    # ...and the service speaks the same two words.
    assert {sa.CM_NODE_SOURCE_DERIVED, sa.CM_NODE_SOURCE_MANUAL} == {"derived", "manual"}


def test_every_lookup_index_exists():
    text = _migration_text()

    for name, clause in INDEXES:
        assert name in text, f"missing index {name}"
        assert clause in text, f"index {name} is not built {clause}"
    # The identity constraint must be UNIQUE - a plain index would let one
    # sandbox describe one address twice and make every correlation ambiguous.
    assert "CREATE UNIQUE INDEX IF NOT EXISTS uniq_state_addresses_ws_addr" in text


def test_downgrade_drops_indexes_before_the_table():
    text = _migration_text()
    downgrade = text[text.index("def downgrade") :]

    for name, _ in INDEXES:
        assert f"DROP INDEX IF EXISTS {name}" in downgrade
    assert "DROP TABLE IF EXISTS state_addresses" in downgrade
    assert downgrade.index("DROP INDEX") < downgrade.index("DROP TABLE")


def test_references_stay_soft():
    """House style (021/023/034): joins are analytical, never policed by the DB."""
    upper = _migration_text().upper()

    assert "FOREIGN KEY (" not in upper, "state_addresses must not declare a foreign key"
    assert "REFERENCES" not in upper, "no foreign-key REFERENCES may appear here"


# ---------------------------------------------------------------------------
# Schema and code must not drift apart
# ---------------------------------------------------------------------------


def test_service_columns_are_all_in_the_ddl():
    """A rename in EITHER file must fail here rather than at 3am in production."""
    import re

    ddl_columns = set(
        re.findall(
            r"^\s+(\w+)\s+(?:VARCHAR|CHAR|TEXT|TIMESTAMP|DATE|INTEGER|BIGINT|BOOLEAN|JSON|JSONB)\b",
            _migration_text(),
            re.MULTILINE,
        )
    )
    service_columns = set(sa._COLUMNS)

    assert service_columns, "the service declares no mapping columns"
    assert service_columns <= ddl_columns, (
        f"service selects columns the table does not have: {sorted(service_columns - ddl_columns)}"
    )
    assert len(sa._COLUMNS) == len(set(sa._COLUMNS)), "duplicate column in the service tuple"


def test_the_upsert_conflicts_on_exactly_the_unique_index():
    """Idempotent refresh depends on those two agreeing character for character."""
    text = _migration_text()
    conflict_target = sa._UPSERT_ADDRESS_SQL.split("ON CONFLICT (")[1].split(")")[0]

    assert f"ON state_addresses ({conflict_target})" in " ".join(text.split())
    assert conflict_target == "workspace_id, resource_address"


def test_refresh_never_deletes_a_row():
    """Staleness is observable; destruction would erase the explanation."""
    assert "DELETE FROM state_addresses" not in sa._UPSERT_ADDRESS_SQL.upper()
    assert not any(
        "DELETE FROM state_addresses" in statement.upper()
        for statement in (
            sa._UPSERT_ADDRESS_SQL,
            sa._INSERT_STUB_SQL,
            sa._SET_CM_NODE_SQL,
            sa._RESET_CM_NODE_SQL,
        )
    )
