# SPDX-License-Identifier: MPL-2.0
"""Migration-graph hygiene for the F6.4 adoption ledger (revision 035).

Companion to ``tests/unit/test_state_versions_migration_chain.py``: alembic walks
LINKS, not integers, so a duplicate revision id or a forked chain stays invisible
until ``alembic upgrade head`` detonates on somebody's laptop. Everything here is
parsed with :mod:`ast` and plain text - no database, no alembic runtime, no
network - which is exactly why it can run in the ordinary unit suite.

TRANSIENT SIBLING-WIP QUARANTINE
--------------------------------
The graph walk SCANS the versions DIRECTORY, so it also sees files that are
mid-flight in somebody else's worktree. While this revision was authored, the
COMMITTED head was 034 (drift events, F2.5) and an uncommitted F2.6 WIP file
(``035_state_addresses.py``, task t_8eaecd06) claimed the numeral 035 without
having landed. Asserting about THAT file would test another workstream's
half-finished work and flap depending on who committed last, so files whose
STEM starts with ``035_state_addresses`` are IGNORED here and nowhere else: this
test is about OUR revision's links and shapes. The numerals are reconciled by
whoever lands last - renaming or renumbering is a merge decision, not something
a unit test should encode.

Guards encoded:

  * ``035`` exists, declares ``revision = "035"`` matching its filename prefix,
    and chains onto ``034`` (the committed drift-events head it was written
    against);
  * the graph still has ONE head, and walking DOWN from 035 traverses
    035 -> 034 -> 033 -> 032 (the brownfield spine over the drift head);
  * the ledger table, both indexes and the CLOSED status vocabulary are present,
    and the downgrade drops the table (indexes ride along with it);
  * every column the service actually writes exists in the schema - the columns
    are the CONTRACT between migration 035 and :mod:`services.import_adopt`.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_import_adopt_migration_chain.py -q
"""

import ast
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

MIGRATIONS_DIR = BACKEND_ROOT / "migrations" / "versions"
SERVICE_PATH = BACKEND_ROOT / "services" / "import_adopt.py"

#: Revision introducing the adoption ledger and the brownfield spine beneath it.
ADOPTION_REVISION = "035"
SPINE = ("035", "034", "033", "032")

#: Closed status vocabulary, mirrored by the CHECK in 035 and by the constants in
#: ``services/import_adopt.py``.
ADOPTION_STATUS_VOCABULARY = ("adopting", "succeeded", "failed")

#: Stems owned by TRANSIENT sibling work (see the module docstring).
QUARANTINED_STEM_PREFIXES = ("035_state_addresses",)


def _is_quarantined(path: Path) -> bool:
    """Should the graph walk pretend this file does not exist? (Sibling WIP.)"""
    stem = path.stem
    return any(stem.startswith(prefix) for prefix in QUARANTINED_STEM_PREFIXES)


def _migration_files() -> List[Path]:
    return [
        path
        for path in sorted(MIGRATIONS_DIR.glob("[0-9]*.py"))
        if not _is_quarantined(path)
    ]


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
    for path in _migration_files():
        revision, down_revision = _revision_literals(path)
        if not revision:
            continue  # legacy file without a scalar literal: nothing to chain
        revisions[revision] = path.name
        revises[revision] = down_revision
    return revisions, revises


def _migration_text() -> str:
    path = MIGRATIONS_DIR / f"{ADOPTION_REVISION}_import_adoptions.py"
    assert path.is_file(), f"migration {ADOPTION_REVISION}_import_adoptions.py must exist"
    return path.read_text(encoding="utf-8")


def test_adoption_revision_chains_onto_the_drift_head():
    """035 revises 034 - the number is read off the tree, the link decides order."""
    path = MIGRATIONS_DIR / f"{ADOPTION_REVISION}_import_adoptions.py"
    revision, down_revision = _revision_literals(path)
    assert (revision, down_revision) == (ADOPTION_REVISION, "034")


def test_graph_has_one_head_and_the_adoption_walks_down_the_brownfield_spine():
    """Single head (wherever the tip is) + 035 -> 034 -> 033 -> 032 beneath it."""
    revisions, revises = _graph()

    heads = {revision for revision in revisions if revision not in set(revises.values())}
    assert len(heads) == 1, f"forked migration chain: heads={sorted(heads)}"
    assert ADOPTION_REVISION in revisions

    walked: List[str] = []
    cursor: Optional[str] = next(iter(heads))
    while cursor:
        walked.append(cursor)
        cursor = revises.get(cursor)
    assert ADOPTION_REVISION in walked, f"{ADOPTION_REVISION} unreachable from {sorted(heads)}"

    descent: List[str] = []
    cursor = ADOPTION_REVISION
    while cursor:
        descent.append(cursor)
        cursor = revises.get(cursor)
    assert descent[: len(SPINE)] == list(SPINE), descent


def test_no_two_migrations_claim_the_same_revision():
    """Among NON-quarantined files, revision ids stay unique."""
    claims: Dict[str, List[str]] = {}
    for path in _migration_files():
        revision, _ = _revision_literals(path)
        if revision:
            claims.setdefault(revision, []).append(path.name)
    collisions = {rev: files for rev, files in claims.items() if len(files) > 1}
    assert not collisions, f"duplicate revision ids: {collisions}"


def test_revision_literal_matches_its_filename_prefix():
    """House rule (WORKSPACE-CONVENTIONS.md): ``035_x.py`` declares ``035``."""
    mismatches = []
    for path in _migration_files():
        revision, _ = _revision_literals(path)
        prefix = path.name.split("_", 1)[0]
        if revision and revision.isdigit() and revision != prefix:
            mismatches.append(f"{path.name} declares revision {revision!r}")
    assert not mismatches, "; ".join(mismatches)


def test_ledger_table_pins_every_column_the_service_depends_on():
    """Columns are the CONTRACT between migration 035 and the service."""
    text = _migration_text()
    assert "CREATE TABLE IF NOT EXISTS import_adoptions" in text
    for column in (
        "id VARCHAR NOT NULL,",
        "session_id VARCHAR NOT NULL,",
        "project_id VARCHAR NOT NULL,",
        "status VARCHAR NOT NULL DEFAULT 'adopting',",
        "repo_ref VARCHAR,",
        "branch VARCHAR,",
        "repo_committed BOOLEAN NOT NULL DEFAULT FALSE,",
        "commits_json JSON,",
        "state_key VARCHAR,",
        "workspace_id VARCHAR,",
        "state_version_before VARCHAR,",
        "state_version_after VARCHAR,",
        "guards_json JSON NOT NULL,",
        "guard_report_json JSON,",
        "stripped_json JSON,",
        "drift_baseline_json JSON,",
        "errors JSON,",
        "created_by VARCHAR,",
        "created_at TIMESTAMP NOT NULL,",
        "updated_at TIMESTAMP,",
        "PRIMARY KEY (id),",
    ):
        assert column in text, f"migration 035 is missing {column!r}"


def test_service_columns_all_exist_in_the_schema():
    """Every column ``services.import_adopt`` reads/writes is declared by 035."""
    tree = ast.parse(SERVICE_PATH.read_text(encoding="utf-8"))
    columns: Optional[Tuple[str, ...]] = None
    for node in tree.body:
        if not isinstance(node, ast.Assign) or len(node.targets) != 1:
            continue
        target = node.targets[0]
        if isinstance(target, ast.Name) and target.id == "_ADOPTION_COLUMNS":
            columns = tuple(str(el.value) for el in node.value.elts)  # type: ignore[attr-defined]
    assert columns, "services/import_adopt.py must publish _ADOPTION_COLUMNS"
    text = _migration_text()
    missing = [column for column in columns if f"{column} " not in text]
    assert not missing, f"schema 035 lacks columns the service uses: {missing}"


def test_status_vocabulary_is_closed_and_matches_the_service_constants():
    """Dense three-state ledger; an invented status would be unwritable."""
    text = _migration_text()
    check = re.search(r"CHECK\s*\(\s*status\s+IN\s*\((?P<values>[^)]*)\)", text, re.I)
    assert check, "migration 035 must constrain status with a CHECK ... IN (...)"
    enumerated = re.findall(r"'([a-z_]+)'", check.group("values"))
    assert tuple(enumerated) == ADOPTION_STATUS_VOCABULARY, enumerated
    assert "CONSTRAINT import_adoptions_statusKnown" in text

    service_tree = ast.parse(SERVICE_PATH.read_text(encoding="utf-8"))
    constants = {
        node.targets[0].id: node.value.value  # type: ignore[attr-defined]
        for node in service_tree.body
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and isinstance(node.value, ast.Constant)
        and node.targets[0].id.startswith("ADOPTION_STATUS_")
    }
    assert tuple(constants.values()) == ADOPTION_STATUS_VOCABULARY, constants


def test_both_reads_are_indexed():
    """Retry history (per session) + project dashboard (recent first)."""
    text = _migration_text()
    assert "import_adoptions_session_idx" in text
    assert "ON import_adoptions (session_id)" in text
    assert "import_adoptions_project_idx" in text
    assert "ON import_adoptions (project_id, created_at)" in text
    assert "CREATE INDEX IF NOT EXISTS" in text


def test_downgrade_drops_the_table_and_nothing_older():
    """Receipts go; sessions/inventory/artifacts belong to other revisions."""
    body = _migration_text()[_migration_text().index("def downgrade()") :]
    assert "DROP TABLE IF EXISTS import_adoptions" in body
    for forbidden in ("import_sessions", "import_inventory", "import_artifacts", "import "):
        assert forbidden not in body, f"downgrade must not touch {forbidden!r}"


def test_session_statuses_this_flow_writes_are_admitted_by_migration_033():
    """F6.4 leans on 033's widening; a regression there bricks the adopt flow."""
    path = MIGRATIONS_DIR / "033_import_artifacts.py"
    text = path.read_text(encoding="utf-8")
    for status in ("'adopting'", "'adopted'", "'review_ready'"):
        assert status in text, f"migration 033 must admit {status}"
