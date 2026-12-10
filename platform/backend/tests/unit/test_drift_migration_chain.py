"""Migration-graph hygiene for the F2.5 drift-event table (revision 034).

Companion to ``test_remediation_migration_chain.py`` and
``test_state_versions_migration_chain.py``: alembic walks LINKS, not integers, so
a duplicate revision id or a forked chain stays invisible until
``alembic upgrade head`` detonates on somebody's laptop. On 2026-12-10 THREE
files claimed revision ``020``, and this very card nearly re-used ``032`` - a
numeral another workstream's ``032_import_sessions`` already held. Everything
here is parsed with :mod:`ast` and plain text: no database, no alembic runtime,
no network, which is exactly why it can run in the ordinary unit suite.

Guards encoded:

  * ``034`` exists, declares ``revision = "034"`` matching its filename prefix,
    and chains onto the revision that was the TIP of the tree when it was
    authored (links, not numerals - see the module docstring of the migration);
  * the WHOLE graph still has ONE head and no cycles, and walking DOWN from 033
    traverses the spine it sits on. The head is deliberately NOT pinned: parallel
    workstreams legitimately stack above this revision;
  * revision ``018`` stays UNREFERENCED - it is a reserved gap (deferred to
    F2.4), and filling it would rewrite history for every existing checkout;
  * the table, its three indexes and every column the router selects are present,
    the downgrade drops them, and NO foreign key sneaks in (soft refs are the
    documented house style, cf. migrations 021/023);
  * ``routers/drift._EVENT_COLUMNS`` and the DDL agree column for column.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_drift_migration_chain.py -q
"""

import ast
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

MIGRATIONS_DIR = BACKEND_ROOT / "migrations" / "versions"
ROUTER_PATH = BACKEND_ROOT / "routers" / "drift.py"

#: The revision this card introduces, and the spine beneath it.
DRIFT_REVISION = "034"
MIGRATION_FILE = f"{DRIFT_REVISION}_drift_events.py"

#: Reserved-for-drift-history gap. Never referenced, never reused.
RESERVED_GAP = "018"

#: Columns the normalized table owes the router, the worker and the auditor.
REQUIRED_COLUMNS = (
    "id VARCHAR NOT NULL",
    "workspace_id VARCHAR NOT NULL",
    "project_id VARCHAR",
    "source VARCHAR NOT NULL DEFAULT 'tofu'",
    "scan_id VARCHAR",
    "resource_address VARCHAR",
    "action VARCHAR",
    "attribute_diff TEXT",
    "severity VARCHAR NOT NULL DEFAULT 'medium'",
    "status VARCHAR NOT NULL DEFAULT 'open'",
    "detected_at TIMESTAMP",
    "created_at TIMESTAMP NOT NULL",
    "updated_at TIMESTAMP NOT NULL",
    "acknowledged_by VARCHAR",
    "acknowledged_at TIMESTAMP",
    "snoozed_until TIMESTAMP",
    "resolved_by VARCHAR",
    "resolved_at TIMESTAMP",
    "resolution_note TEXT",
)

INDEXES = (
    ("idx_drift_events_ws", "ON drift_events (workspace_id, detected_at)"),
    ("idx_drift_events_proj_status", "ON drift_events (project_id, status)"),
    ("idx_drift_events_scan", "ON drift_events (scan_id)"),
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


def _heads(revises: Dict[str, Optional[str]]) -> List[str]:
    return sorted({revision for revision in _graph()[0] if revision not in set(revises.values())})


def _walk_down(revision: str, revises: Dict[str, Optional[str]]) -> List[str]:
    """Follow ``down_revision`` links upwards-through-history from ``revision``."""
    walked: List[str] = []
    cursor: Optional[str] = revision
    while cursor:
        walked.append(cursor)
        cursor = revises.get(cursor)
    return walked


def _migration_text() -> str:
    path = MIGRATIONS_DIR / MIGRATION_FILE
    assert path.is_file(), f"migration {MIGRATION_FILE} must exist"
    return path.read_text(encoding="utf-8")


def _router_columns() -> Tuple[str, ...]:
    """Read ``_EVENT_COLUMNS`` out of the router WITHOUT importing FastAPI."""
    tree = ast.parse(ROUTER_PATH.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
        elif isinstance(node, ast.AnnAssign):
            target = node.target  # annotated declaration: _EVENT_COLUMNS: Tuple[...] = (...)
        else:
            continue
        if not isinstance(target, ast.Name) or target.id != "_EVENT_COLUMNS":
            continue
        if isinstance(node.value, (ast.Tuple, ast.List)):
            return tuple(str(el.value) for el in node.value.elts)
    raise AssertionError("routers/drift.py must declare a tuple named _EVENT_COLUMNS")


# ---------------------------------------------------------------------------
# Graph hygiene
# ---------------------------------------------------------------------------


def test_no_two_migrations_claim_the_same_revision():
    """The near-miss this card avoided: 032 was already spoken for."""
    revisions: Dict[str, str] = {}
    collisions: List[str] = []
    for path in sorted(MIGRATIONS_DIR.glob("[0-9]*.py")):
        revision, _ = _revision_literals(path)
        if not revision:
            continue
        if revision in revisions:
            collisions.append(f"{revisions[revision]} and {path.name} both declare {revision!r}")
        revisions[revision] = path.name
    assert not collisions, "duplicate alembic revision ids: " + "; ".join(collisions)


def test_there_is_exactly_one_head():
    """One head, or ``upgrade head`` is a coin toss between branches."""
    _, revises = _graph()
    heads = _heads(revises)
    assert len(heads) == 1, f"expected exactly one migration head, got {heads}"


def test_filename_prefix_matches_its_revision_id():
    """Convention from WORKSPACE-CONVENTIONS.md: ``033_x.py`` declares ``033``."""
    mismatches = []
    for path in sorted(MIGRATIONS_DIR.glob("[0-9]*.py")):
        revision, _ = _revision_literals(path)
        prefix = path.name.split("_", 1)[0]
        if revision and revision.isdigit() and revision != prefix:
            mismatches.append(f"{path.name} declares revision {revision!r}")
    assert not mismatches, "; ".join(mismatches)


def test_drift_revision_chains_onto_the_tip_it_was_written_against():
    """033 revises whatever was the head of the tree at authoring time.

    The plan sketched ``032``; by the time it was written ``032_import_sessions``
    and ``033_import_artifacts`` already existed, so the numeral moved instead of
    forking the graph beside somebody else's head. What
    matters is that the link RESOLVES - alembic walks ids, never filenames.
    """
    path = MIGRATIONS_DIR / MIGRATION_FILE
    assert path.is_file(), f"migration {MIGRATION_FILE} must exist"
    revision, down_revision = _revision_literals(path)

    assert revision == DRIFT_REVISION
    assert down_revision, "the drift-events revision must chain onto a parent"
    assert down_revision != DRIFT_REVISION, "a revision cannot revise itself"

    revisions, revises = _graph()
    assert down_revision in revisions, (
        f"{DRIFT_REVISION} chains onto {down_revision}, which no migration declares"
    )
    assert revises[DRIFT_REVISION] == down_revision


def test_walk_from_the_drift_revision_is_linear_and_reaches_the_spine():
    """No cycles, and the F2.x spine beneath it is still contiguous."""
    revisions, revises = _graph()
    walked = _walk_down(DRIFT_REVISION, revises)

    assert walked[0] == DRIFT_REVISION
    assert len(set(walked)) == len(walked), f"cycle in the migration chain: {walked}"
    # Every link that points at a revision must find one, until the base.
    for position, revision in enumerate(walked[:-1]):
        parent = revises.get(revision)
        assert parent in revisions, f"{revision} chains onto unknown {parent}"
        assert walked[position + 1] == parent
    # 031 (rollback artifacts) is the last COMMITTED head beneath this wave; it
    # is reachable whenever every numeric revision stacked above it is present.
    # Legacy files declare slug ids (``001_create_oauth_tables``), so only digit
    # ids participate in the arithmetic.
    spines_above = [
        revision
        for revision in walked[1:]
        if revision.isdigit() and int(revision) > 31 and revision in revisions
    ]
    if "031" in revisions and len(spines_above) == sum(
        1 for revision in walked[1:] if revision.isdigit() and int(revision) > 31
    ):
        assert "031" in walked, f"031 is unreachable from {DRIFT_REVISION}: {walked}"


def test_reserved_gap_018_is_still_referenced_by_nobody():
    """018 was reserved for drift history and DEFERRED; filling it rewrites history."""
    _, revises = _graph()
    assert RESERVED_GAP not in revises.values(), (
        f"revision {RESERVED_GAP} is a reserved gap and must stay unreferenced"
    )


# ---------------------------------------------------------------------------
# Table shape
# ---------------------------------------------------------------------------


def test_migration_creates_and_drops_the_drift_events_table():
    text = _migration_text()

    assert "CREATE TABLE IF NOT EXISTS drift_events" in text
    assert "DROP TABLE IF EXISTS drift_events" in text


def test_migration_pins_every_required_column():
    """The columns the router, the worker and the auditor all depend upon.

    Compared against whitespace-COLLAPSED text: this migration aligns its column
    declarations for readability (``id               VARCHAR NOT NULL``), and a
    spelling test that cared about padding would be testing tabs, not schema.
    """
    text = " ".join(_migration_text().split())

    for column in REQUIRED_COLUMNS:
        assert " ".join(column.split()) in text, (
            f"migration {DRIFT_REVISION} is missing column {column!r}"
        )


def test_lookup_indexes_exist():
    """The three reads the API performs each earn an index."""
    text = _migration_text()

    for name, clause in INDEXES:
        assert name in text, f"missing index {name}"
        assert clause in text, f"index {name} is not built {clause}"


def test_references_stay_soft():
    """House style (021/023): joins are analytical, never policed by the DB."""
    upper = _migration_text().upper()

    assert "FOREIGN KEY (" not in upper, "drift_events must not declare a foreign key"
    assert "REFERENCES" not in upper, "no foreign-key REFERENCES may appear here"


def test_router_and_ddl_agree_on_the_column_set():
    """A rename in EITHER file must fail here rather than at 3am in production."""
    # Column declarations live inside the op.execute() SQL literal, indented for
    # readability; match "name TYPE" rather than betting on the indentation width.
    ddl_columns = set(
        re.findall(
            r"^\s+(\w+)\s+(?:VARCHAR|CHAR|TEXT|TIMESTAMP|DATE|INTEGER|BIGINT|BOOLEAN|JSON|JSONB)\b",
            _migration_text(),
            re.MULTILINE,
        )
    )
    router_columns = set(_router_columns())

    assert router_columns, "the router declares no event columns"
    assert router_columns <= ddl_columns, (
        f"router selects columns the table does not have: {sorted(router_columns - ddl_columns)}"
    )
    assert len(_router_columns()) == len(set(_router_columns())), "duplicate column in router"


def test_service_vocabulary_matches_the_router_and_the_migration():
    """One vocabulary, three spellings - they must not drift apart."""
    from services.drift import events

    text = _migration_text()

    for status in events.EVENT_STATUSES:
        assert f"'{status}'" in text or status in text
    for severity in events.SEVERITY_LEVELS:
        assert f"'{severity}'" in text or severity in text
    assert events.SOURCE_TOFU in text
    assert '"open"' in ROUTER_PATH.read_text(encoding="utf-8")
