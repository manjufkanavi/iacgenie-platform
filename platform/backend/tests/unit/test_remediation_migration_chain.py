# SPDX-License-Identifier: MPL-2.0
"""Migration-graph hygiene for the remediation wave (EVOLUTION-PLAN F7.3).

Alembic walks LINKS, not integers, so a duplicate revision id or a branched
chain is invisible until ``alembic upgrade head`` detonates on somebody's laptop.
On 2026-12-10 THREE files claimed revision ``020`` (``cm_preview_runs`` landed
first and kept the number; ``monitoring_schedules`` and the untracked
``aws_config_events`` draft collided with it). This test is the guard rail that
keeps that from recurring: it parses every migration with :mod:`ast` - no
database, no alembic runtime, no network - and inspects the resulting graph.

Graph-walking idiom borrowed from ``tests/unit/test_budget_gate.py``; the
assertions here are STRICTER on purpose, because a single-head invariant is what
makes "upgrade to latest" meaningful for everyone sharing the checkout.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_remediation_migration_chain.py -q
"""

import ast
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

MIGRATIONS_DIR = BACKEND_ROOT / "migrations" / "versions"

#: The seven lifecycle states of a proposal, mirrored by the CHECK in migration
#: 023, ``routers/remediation.PROPOSAL_STATUSES`` and the frontend union in
#: ``platform/frontend/services/remediationService.ts``. Three spellings of one
#: vocabulary; this test insists the schema copy stays complete.
PROPOSAL_STATUSES = (
    "drafted",
    "gated",
    "rejected",
    "approved",
    "applied",
    "rolled_back",
    "expired",
)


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


def test_no_two_migrations_claim_the_same_revision():
    """The 2026-12-10 regression: three files all declaring ``revision = "020"``."""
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
    revisions, revises = _graph()
    heads = sorted({revision for revision in revisions if revision not in set(revises.values())})
    assert len(heads) == 1, f"expected exactly one migration head, got {heads}"


def test_filename_prefix_matches_its_revision_id():
    """Convention from WORKSPACE-CONVENTIONS.md: ``021_x.py`` declares ``021``."""
    mismatches = []
    for path in sorted(MIGRATIONS_DIR.glob("[0-9]*.py")):
        revision, _ = _revision_literals(path)
        prefix = path.name.split("_", 1)[0]
        if revision and revision.isdigit() and revision != prefix:
            mismatches.append(f"{path.name} declares revision {revision!r}")
    assert not mismatches, "; ".join(mismatches)


def test_chain_contains_the_remediation_wave_in_order():
    """019 -> 020 -> 021 -> 022 -> 024 -> 023, each chaining onto its parent.

    024 (F1.5 cm_repo_binding) landed BETWEEN the drafting of 022 and 023 and
    declared that later siblings chain onto IT; alembic walks links, so the
    remediation wave sits above 024 rather than directly above 022."""
    revisions, revises = _graph()
    for revision in ("019", "020", "021", "022", "023", "024"):
        assert revision in revisions, f"migration {revision} is missing ({revisions})"
    assert revises["020"] == "019"
    assert revises["021"] == "020", "monitoring schedules must chain onto cm_preview_runs"
    assert revises["022"] == "021"
    assert revises["024"] == "022"
    assert revises["023"] == "024", "remediation proposals must chain onto the then-head 024"
    # Walking DOWN from the head must traverse the wave consecutively. Later
    # features may sit ABOVE 023 (that is the point of chaining), so the wave is
    # located rather than assumed to start at the tip.
    heads = {revision for revision in revisions if revision not in set(revises.values())}
    cursor = heads.pop()
    walked: List[str] = []
    while cursor:
        walked.append(cursor)
        cursor = revises.get(cursor)
    assert "023" in walked, f"023 is unreachable from the head {heads}: {walked}"
    offset = walked.index("023")
    assert walked[offset : offset + 6] == ["023", "024", "022", "021", "020", "019"], walked


def test_remediation_migration_creates_the_expected_table():
    """Migration 023 owns ``remediation_proposals`` - and only that table."""
    path = MIGRATIONS_DIR / "023_remediation_proposals.py"
    assert path.is_file(), "migration 023_remediation_proposals.py must exist"
    text = path.read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS remediation_proposals" in text
    assert "DROP TABLE IF EXISTS remediation_proposals" in text
    revision, down_revision = _revision_literals(path)
    # 024 (F1.5) landed mid-authoring and claimed the head seat; 023 chains
    # onto it per its own "siblings chain onto me" comment (links, not numerals).
    assert (revision, down_revision) == ("023", "024")


def test_remediation_migration_pins_every_required_column():
    """The columns the router, the worker and the UI all depend upon."""
    text = (MIGRATIONS_DIR / "023_remediation_proposals.py").read_text(encoding="utf-8")
    for column in (
        "id VARCHAR NOT NULL",
        "project_id VARCHAR NOT NULL",
        "drift_event_id VARCHAR",
        "status VARCHAR NOT NULL DEFAULT 'drafted'",
        "title VARCHAR",
        "summary TEXT",
        "reasoning TEXT",
        "expected_outcome TEXT",
        "diff_unified TEXT",
        "diff_files_json TEXT",
        "blast_radius_json TEXT",
        "context_manifest_json TEXT",
        "draft_error TEXT",
        "created_by_agent VARCHAR NOT NULL DEFAULT 'remediation-agent'",
        "created_at TIMESTAMP NOT NULL",
        "updated_at TIMESTAMP",
        "approved_by VARCHAR",
        "approved_at TIMESTAMP",
        "window_ok BOOLEAN",
    ):
        assert column in text, f"migration 023 is missing column {column!r}"
    # Soft reference on purpose: F2.5's drift_events table does not exist yet.
    # Compared against the SQL spellings (parenthesised) so the docstring - which
    # EXPLAINS the absence - does not trip the assertion meant to catch its use.
    upper = text.upper()
    assert "FOREIGN KEY (" not in upper, "drift_event_id must stay a soft reference"
    assert "REFERENCES" not in upper, "no foreign-key REFERENCES may appear in migration 023"


def test_status_check_enumerates_the_closed_vocabulary():
    """Seven statuses, spelled identically to the frontend union."""
    text = (MIGRATIONS_DIR / "023_remediation_proposals.py").read_text(encoding="utf-8")
    check = re.search(r"CHECK\s*\(\s*status\s+IN\s*\((?P<values>[^)]*)\)", text, re.IGNORECASE)
    assert check, "migration 023 must constrain status with a CHECK ... IN (...)"
    enumerated = re.findall(r"'([a-z_]+)'", check.group("values"))
    assert tuple(enumerated) == PROPOSAL_STATUSES, enumerated


def test_lookup_indexes_exist():
    """Dashboard reads are per-project and per-status; both are indexed."""
    text = (MIGRATIONS_DIR / "023_remediation_proposals.py").read_text(encoding="utf-8")
    assert "idx_remediation_proposals_project" in text
    assert "ON remediation_proposals (project_id)" in text
    assert "idx_remediation_proposals_status" in text
    assert "ON remediation_proposals (status)" in text