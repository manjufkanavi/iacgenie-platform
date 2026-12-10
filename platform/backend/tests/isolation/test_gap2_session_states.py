# SPDX-License-Identifier: MPL-2.0
"""GAP-2 DISPOSITION COVERAGE -- ``session_states`` has no ``project_id``.

Every other tenant table is attributed by joining ``projects.org_id``. ``session_states``
has no ``project_id`` column at all, so F8.2 had to CHOOSE a disposition and recorded
it in README "GAP-2 disposition": **INCLUDE the table, attribute it through the session
OWNER's membership** -- not exempt it. Migration ``042_org_id_columns`` implements that
choice with the ``user`` strategy, and the session-descendant families
(``iterations`` / ``artifacts`` / ``tofu_runs`` / ``plan_approvals`` / ``pipelines``)
inherit the same tenant through ``session_id``.

A decision that lives only in prose reverses silently. These two tests pin it from
both sides:

  * STATIC  -- migration 042 classifies ``session_states`` as ``user``-attributed,
    resolves it through ``org_memberships`` (never through a project join, which is
    impossible anyway), and wires the descendants through it. Flipping to an
    exemption -- deleting the entry, or re-pointing it at a project -- trips this.
  * BEHAVIOURAL -- ``db.tenant_scope.resolve_org_for_user`` applies the SAME ordering
    the backfill spells out (org owning the user's projects first, then oldest
    membership, then org id), proved on a throwaway SQLite tenancy schema and tied to
    a real ``session_states`` row: the org a live request resolves to is the org the
    migration stamped on that user's historical sessions.

WHAT IS DELIBERATELY *NOT* CLAIMED HERE
---------------------------------------
``PersistenceAdapter.list_sessions(user_id=None)`` still has no APPLICATION-layer
tenant floor. That stays pinned -- honestly -- by
``test_missing_tenant.py::test_list_sessions_without_user_pin_GAP2``. Under RLS the
engine floors such a read (proved in ``test_rls_enforcement.py``); the adapter
predicate is still missing, and threading it is a deliberate follow-up rather than
something this suite pretends away.
"""

from __future__ import annotations

import importlib.util
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa

from db.tenant_scope import resolve_org_for_user

BACKEND_ROOT = Path(__file__).resolve().parents[2]
ORG_COLUMNS_MIGRATION = BACKEND_ROOT / "migrations" / "versions" / "042_org_id_columns.py"

#: Families whose tenant is inherited from the session they belong to.
SESSION_DESCENDANTS = ("iterations", "artifacts", "tofu_runs", "plan_approvals", "pipelines")

#: Reference instant for the miniature memberships (ordering only, never compared).
BASE_EPOCH = datetime(2024, 1, 1, tzinfo=UTC)

ORG_PRIMARY = str(uuid.UUID("aaaaaaaa-0000-4000-8000-000000000001"))
ORG_LEGACY = str(uuid.UUID("aaaaaaaa-0000-4000-8000-000000000002"))
ORG_SECONDARY = str(uuid.UUID("aaaaaaaa-0000-4000-8000-000000000003"))


def _load_migration(path: Path, alias: str):
    """Load a revision by FILE PATH (numeric module names are not importable)."""
    spec = importlib.util.spec_from_file_location(alias, path)
    assert spec is not None and spec.loader is not None, f"cannot load {path}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def attribution_engine():
    """Throwaway SQLite stand-in for the 041 tenancy tables.

    Built here rather than borrowed from the shared adapter: the tenancy tables are
    created by MIGRATION 041 (PostgreSQL SQL), not by ``PersistenceAdapter.metadata``,
    so the isolation conftest's database legitimately does not have them.
    """
    engine = sa.create_engine("sqlite://")
    metadata = sa.MetaData()
    sa.Table(
        "organizations",
        metadata,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("slug", sa.String, nullable=True),
    )
    sa.Table(
        "org_memberships",
        metadata,
        sa.Column("user_id", sa.String, nullable=False),
        sa.Column("org_id", sa.String, nullable=False),
        sa.Column("role", sa.String, nullable=True),
        # Modelled as TEXT on purpose: the miniature only has to reproduce the
        # ORDERING the resolver applies, and uniform ISO-8601 UTC strings sort
        # chronologically exactly like timestamps -- without dragging Python's
        # deprecated sqlite3 datetime adapter into the run.
        sa.Column("created_at", sa.String, nullable=True),
    )
    sa.Table(
        "projects",
        metadata,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("user_id", sa.String, nullable=True),
        sa.Column("org_id", sa.String, nullable=True),
    )
    metadata.create_all(engine)

    def iso(day_offset: int) -> str:
        return (BASE_EPOCH + timedelta(days=day_offset)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with engine.begin() as connection:
        connection.execute(
            sa.text("INSERT INTO organizations (id, slug) VALUES (:id, :slug)"),
            [
                {"id": ORG_PRIMARY, "slug": "primary"},
                {"id": ORG_LEGACY, "slug": "legacy"},
                {"id": ORG_SECONDARY, "slug": "secondary"},
            ],
        )
        connection.execute(
            sa.text(
                "INSERT INTO org_memberships (user_id, org_id, role, created_at) "
                "VALUES (:user_id, :org_id, :role, :created_at)"
            ),
            [
                # user-a joined LEGACY first, then PRIMARY -- where her project lives.
                {"user_id": "user-a", "org_id": ORG_LEGACY, "role": "member",
                 "created_at": iso(0)},
                {"user_id": "user-a", "org_id": ORG_PRIMARY, "role": "owner",
                 "created_at": iso(150)},
                # user-b has exactly one membership and owns no projects.
                {"user_id": "user-b", "org_id": ORG_SECONDARY, "role": "member",
                 "created_at": iso(10)},
            ],
        )
        connection.execute(
            sa.text("INSERT INTO projects (id, user_id, org_id) VALUES (:id, :user_id, :org_id)"),
            [{"id": "proj-alpha", "user_id": "user-a", "org_id": ORG_PRIMARY}],
        )

    yield engine
    engine.dispose()


# ---------------------------------------------------------------------------
# Static half -- the recorded decision, as shipped in migration 042
# ---------------------------------------------------------------------------


def test_gap2_session_states_is_included_and_owner_attributed(adapter):
    """GAP-2: ``session_states`` is IN the tenant set, attributed via its OWNER."""
    migration = _load_migration(ORG_COLUMNS_MIGRATION, "_gap2_org_id_columns")

    assert "session_states" in migration._BACKFILLS, (
        "session_states vanished from the 042 backfill map -- that would be the "
        "EXEMPTION this suite records as rejected; see README 'GAP-2 disposition'."
    )
    strategy, expression = migration._BACKFILLS["session_states"]

    # Owner-derived, and provably NOT a project join (the column does not exist).
    assert strategy == "user"
    assert "org_memberships" in expression
    assert "tgt.user_id" in expression
    assert "tgt.project_id" not in expression

    # The session-scoped families inherit the SAME tenant through session_id.
    for table in SESSION_DESCENDANTS:
        child_strategy, child_expression = migration._BACKFILLS[table]
        assert child_strategy == "derived", f"{table} no longer derives from its session"
        assert "session_states" in child_expression, f"{table} lost its session ancestry"

    # Structural premise behind the whole decision: the CORE table definition really
    # has no project_id to attribute by, but it does carry the owner.
    columns = set(adapter.session_states_table.c.keys())
    assert "project_id" not in columns
    assert "user_id" in columns


# ---------------------------------------------------------------------------
# Behavioural half -- the resolver honours the very ordering the backfill uses
# ---------------------------------------------------------------------------


def test_gap2_owner_resolution_matches_the_backfill_ordering(adapter, attribution_engine):
    """GAP-2: a session's tenant is its OWNER's tenant, resolved identically live and retroactively."""
    # Project-owning org outranks the OLDER membership (the rule 042 backfilled with).
    assert resolve_org_for_user("user-a", engine=attribution_engine) == ORG_PRIMARY
    # Sole membership, no projects -> that membership is the answer.
    assert resolve_org_for_user("user-b", engine=attribution_engine) == ORG_SECONDARY
    # Nobody -> no tenant, which RLS answers with zero rows rather than a guess.
    assert resolve_org_for_user("ghost-user", engine=attribution_engine) is None

    # Tie the rule to a REAL row: seed a session for user-a and confirm the org a
    # live request resolves for its owner is the org 042 stamped on that history.
    with adapter.session_factory() as session:
        session.execute(
            adapter.session_states_table.insert().values(
                id=str(uuid.uuid4()),
                build_id="build-gap2-disposition",
                user_id="user-a",
                prompt="who owns this session?",
                status="CREATED",
            )
        )
        session.commit()

    stored = adapter.list_sessions(user_id="user-a")
    assert len(stored) == 1
    assert resolve_org_for_user(stored[0]["user_id"], engine=attribution_engine) == ORG_PRIMARY
