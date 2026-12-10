# SPDX-License-Identifier: MPL-2.0
"""Migration-graph hygiene for the F2.3 state-version ledger (revision 028).

Companion to ``tests/unit/test_remediation_migration_chain.py``: alembic walks
LINKS, not integers, so a duplicate revision id or a forked chain stays invisible
until ``alembic upgrade head`` detonates on somebody's laptop. Everything here is
parsed with :mod:`ast` and plain text - no database, no alembic runtime, no
network - which is exactly why it can run in the ordinary unit suite.

Guards encoded:

  * ``028`` exists, declares ``revision = "028"`` matching its filename prefix,
    and chains onto ``027`` (the head that was on the tree when it was authored);
  * the WHOLE graph still has ONE head, and walking DOWN from 028 traverses
    028 -> 027 -> 026 -> 025 (the F2.x spine). The head is deliberately NOT
    pinned: parallel workstreams legitimately stack ABOVE this revision (029
    already does), and linking is what matters, not the tip;
  * the ledger table, both indexes, the sequence-uniqueness constraint and the
    CLOSED trigger vocabulary are all present, and the downgrade drops them;
  * the Core ``Table`` mirror in ``db.adapters.postgres_adapter`` stayed in sync.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_state_versions_migration_chain.py -q
"""

import ast
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

MIGRATIONS_DIR = BACKEND_ROOT / "migrations" / "versions"
ADAPTER_PATH = BACKEND_ROOT / "db" / "adapters" / "postgres_adapter.py"

#: Revision introducing the ledger and the F2.x spine beneath it.
LEDGER_REVISION = "028"
SPINE = ("028", "027", "026", "025")

#: Closed trigger vocabulary, mirrored by the CHECK in 028, the service constants
#: in ``services/state_versions.py`` and the router's manual-snapshot path.
TRIGGER_VOCABULARY = ("apply", "manual", "pre_restore")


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
    path = MIGRATIONS_DIR / f"{LEDGER_REVISION}_state_versions.py"
    assert path.is_file(), f"migration {LEDGER_REVISION}_state_versions.py must exist"
    return path.read_text(encoding="utf-8")


def test_ledger_revision_chains_onto_the_head_it_was_written_against():
    """028 revises 027 - the number is read off the tree, the link decides order."""
    path = MIGRATIONS_DIR / f"{LEDGER_REVISION}_state_versions.py"
    revision, down_revision = _revision_literals(path)

    assert (revision, down_revision) == (LEDGER_REVISION, "027")


def test_graph_has_one_head_and_the_ledger_walks_down_the_f2_spine():
    """Single head (wherever the tip is) + 028 -> 027 -> 026 -> 025 beneath it."""
    revisions, revises = _graph()

    heads = {revision for revision in revisions if revision not in set(revises.values())}
    assert len(heads) == 1, f"forked migration chain: heads={sorted(heads)}"
    assert LEDGER_REVISION in revisions

    # Reachability: the ledger must sit UNDER the single head, not beside it.
    walked: List[str] = []
    cursor: Optional[str] = next(iter(heads))
    while cursor:
        walked.append(cursor)
        cursor = revises.get(cursor)
    assert LEDGER_REVISION in walked, f"{LEDGER_REVISION} is unreachable from {sorted(heads)}"

    # And downward, the F2.x spine is consecutive.
    descent: List[str] = []
    cursor = LEDGER_REVISION
    while cursor:
        descent.append(cursor)
        cursor = revises.get(cursor)
    assert descent[: len(SPINE)] == list(SPINE), descent


def test_no_two_migrations_claim_the_same_revision():
    revisions, _ = _graph()
    claims: Dict[str, List[str]] = {}
    for path in sorted(MIGRATIONS_DIR.glob("[0-9]*.py")):
        revision, _ = _revision_literals(path)
        if revision:
            claims.setdefault(revision, []).append(path.name)
    collisions = {rev: files for rev, files in claims.items() if len(files) > 1}
    assert not collisions, f"duplicate revision ids: {collisions}"


def test_revision_literal_matches_its_filename_prefix():
    """House rule (WORKSPACE-CONVENTIONS.md): ``021_x.py`` declares ``021``."""
    mismatches = []
    for path in sorted(MIGRATIONS_DIR.glob("[0-9]*.py")):
        revision, _ = _revision_literals(path)
        prefix = path.name.split("_", 1)[0]
        if revision and revision.isdigit() and revision != prefix:
            mismatches.append(f"{path.name} declares revision {revision!r}")
    assert not mismatches, "; ".join(mismatches)


def test_ledger_table_pins_every_column_the_service_depends_on():
    """Columns are the CONTRACT between migration 028 and the service/router."""
    text = _migration_text()
    # The migration interpolates its table name from ``_TABLE`` (house style), so
    # the assertions target the TEMPLATE plus the constant it expands to.
    assert '_TABLE = "state_versions"' in text
    assert "CREATE TABLE IF NOT EXISTS {_TABLE}" in text
    for column in (
        "id            VARCHAR PRIMARY KEY",
        "project_id    VARCHAR NOT NULL",
        "REFERENCES projects(id) ON DELETE CASCADE",
        "session_id    VARCHAR",
        "version_seq   INTEGER NOT NULL",
        # Bucket default is interpolated from ``_DEFAULT_BUCKET`` (documented as
        # repeating services.state_backend.state_bucket), so assert the template.
        "bucket        VARCHAR NOT NULL DEFAULT '{_DEFAULT_BUCKET}'",
        "object_key    VARCHAR NOT NULL",
        "sha256        CHAR(64) NOT NULL",
        "size_bytes    BIGINT NOT NULL",
        "triggered_by  VARCHAR NOT NULL",
        "actor_uid     VARCHAR",
        "is_archive    BOOLEAN NOT NULL DEFAULT FALSE",
        "retained_until TIMESTAMP",
        "created_at    TIMESTAMP NOT NULL DEFAULT NOW()",
    ):
        assert column in text, f"migration 028 is missing {column!r}"


def test_sequence_is_unique_and_the_trigger_vocabulary_is_closed():
    """Dense per-project sequences + a CHECK that refuses invented triggers."""
    text = _migration_text()
    assert "CONSTRAINT uq_state_versions_seq UNIQUE (project_id, version_seq)" in text
    check = re.search(r"CHECK\s*\(\s*triggered_by\s+IN\s*\((?P<values>[^)]*)\)", text, re.I)
    assert check, "migration 028 must constrain triggered_by with a CHECK ... IN (...)"
    enumerated = re.findall(r"'([a-z_]+)'", check.group("values"))
    assert tuple(enumerated) == TRIGGER_VOCABULARY, enumerated


def test_both_lookups_are_indexed_and_the_cleanup_index_is_partial():
    """Dashboard read (per project, newest first) + pruner read (horizon only)."""
    text = _migration_text()
    assert "idx_state_versions_project_created" in text
    assert "ON {_TABLE} (project_id, created_at DESC)" in text
    assert "idx_state_versions_pruned" in text
    assert "ON {_TABLE} (retained_until) WHERE retained_until IS NOT NULL" in text


def test_downgrade_drops_the_indexes_then_the_table_but_never_storage():
    """Same stance as 025: a migration never deletes objects out of MinIO."""
    text = _migration_text()
    body = text[text.index("def downgrade()") :]
    assert body.index("DROP INDEX IF EXISTS idx_state_versions_pruned") < body.index(
        "DROP INDEX IF EXISTS idx_state_versions_project_created"
    )
    assert "DROP TABLE IF EXISTS {_TABLE}" in body
    # Storage survives on purpose: no client call, no import, nothing that could
    # reach MinIO from inside a downgrade. (The prose MAY mention MinIO.)
    lowered = body.lower()
    for forbidden in ("remove_object", "delete_object", "import ", "minio("):
        assert forbidden not in lowered, f"downgrade must not touch storage: {forbidden!r}"


def test_postgres_adapter_mirrors_the_ledger_table():
    """The adapter owns the schema shape like every other core table (F2.1 habit)."""
    text = ADAPTER_PATH.read_text(encoding="utf-8")
    assert 'self.state_versions_table = Table(\n            "state_versions",' in text
    for column in (
        'Column("id", String, primary_key=True)',
        'Column("project_id", String, nullable=False)',
        'Column("version_seq", Integer, nullable=False)',
        'Column("sha256", String(length=64), nullable=False)',
        'Column("size_bytes", BigInteger, nullable=False)',
        'Column("triggered_by", String, nullable=False)',
        'Column("is_archive", Boolean, nullable=False, default=False)',
        'Column("retained_until", DateTime)',
    ):
        assert column in text, f"postgres_adapter is missing mirror fragment {column!r}"
