# SPDX-License-Identifier: MPL-2.0
"""Integration tests for repositories.org_repository + migration 041 (F8.1).

Runs against a REAL PostgreSQL that has already been brought to head by
``alembic upgrade head``. Gated behind an env var so the default unit run
never needs a database:

    IACGENIE_ORG_TEST_DB_URL=postgresql+psycopg2://user:***@host:5432/db \
        pytest tests/test_org_repository_integration.py

The fixture truncates the tenancy tables and seeds synthetic users/projects
before every test, so runs are repeatable and isolated from any dev data.
"""

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from repositories.org_repository import (
    InviteError,
    OrgRepository,
    hash_invite_token,
)

DB_URL = os.environ.get("IACGENIE_ORG_TEST_DB_URL")

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not DB_URL, reason="IACGENIE_ORG_TEST_DB_URL not set"),
]


@pytest.fixture(scope="module")
def engine():
    eng = create_engine(DB_URL, echo=False, future=True)
    yield eng
    eng.dispose()


@pytest.fixture()
def repo(engine):
    """Truncate tenancy tables, seed users/projects, hand back a repository."""
    with engine.begin() as conn:
        conn.execute(text(
            "TRUNCATE project_role_overrides, invitations, org_memberships RESTART IDENTITY"
        ))
        # projects.org_id FK is ON DELETE RESTRICT — clear projects first.
        conn.execute(text("DELETE FROM projects"))
        conn.execute(text("DELETE FROM organizations"))
        conn.execute(text("DELETE FROM users"))
        # Restore the migration-041 backfilled default org so the fixture
        # reproduces the post-migration state on ANY database.
        conn.execute(text(
            "INSERT INTO organizations (id, name, slug, plan) VALUES "
            "('00000000-0000-0000-0000-00000000f801', 'Default Organization', "
            "'default', 'free') ON CONFLICT (id) DO NOTHING"
        ))
        # Synthetic pre-tenancy world: 2 users, 1 project owned by user-1.
        conn.execute(text(
            "INSERT INTO users (id, email, name, role) VALUES "
            "('u-1', 'alice@example.com', 'Alice', 'user'), "
            "('u-2', 'bob@example.com', 'Bob', 'user')"
        ))
        conn.execute(text(
            "INSERT INTO projects (id, user_id, name, status) VALUES "
            "('p-1', 'u-1', 'Demo Stack', 'active')"
        ))
    return OrgRepository(engine=engine)


@pytest.fixture()
def org(repo):
    """A freshly created organisation (distinct from the backfilled default)."""
    return repo.create_organization("Acme Corp", "acme")


def _expire_now(engine, invitation_row):
    """Force an invitation into the past (expiry-path testing)."""
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE invitations SET expires_at = :ts WHERE id = CAST(:id AS uuid)"),
            {
                "ts": datetime.now(UTC) - timedelta(hours=1),
                "id": str(invitation_row["id"]),
            },
        )


class TestOrganizationBasics:
    def test_default_org_exists_after_migration(self, repo):
        default = repo.get_default_organization()
        assert default is not None
        assert default["slug"] == "default"

    def test_create_get_roundtrip(self, repo, org):
        fetched = repo.get_organization(str(org["id"]))
        assert fetched["name"] == "Acme Corp"
        assert fetched["slug"] == "acme"
        assert fetched["plan"] == "free"

    def test_duplicate_slug_rejected(self, repo, org):
        # ``organizations.slug`` carries a UNIQUE constraint, so the second
        # insert dies at the driver as an IntegrityError - asserted narrowly so
        # an unrelated failure cannot masquerade as the rejection under test.
        with pytest.raises(IntegrityError):
            repo.create_organization("Impostor", "acme")


class TestMemberships:
    def test_upsert_then_change_role(self, repo, org):
        row = repo.upsert_member(str(org["id"]), "u-1", "member")
        assert row["role"] == "member"
        row = repo.upsert_member(str(org["id"]), "u-1", "admin")
        assert row["role"] == "admin"
        members = repo.list_members(str(org["id"]))
        assert [(m["user_id"], m["role"]) for m in members] == [("u-1", "admin")]

    def test_remove_member(self, repo, org):
        repo.upsert_member(str(org["id"]), "u-2", "viewer")
        assert repo.remove_member(str(org["id"]), "u-2") is True
        assert repo.get_membership(str(org["id"]), "u-2") is None
        assert repo.remove_member(str(org["id"]), "u-2") is False


class TestInvitationLifecycle:
    def test_issue_stores_only_hash_and_returns_plaintext_once(self, repo, org):
        invite = repo.create_invitation(str(org["id"]), "Carol@Example.com ", role="admin")
        plaintext = invite.pop("invite_token")
        assert plaintext  # returned exactly once, in this call only
        # Stored column is the digest, never the plaintext.
        stored = repo.get_invitation(str(invite["id"]))
        assert stored["token_hash"] == hash_invite_token(plaintext)
        assert plaintext not in str(stored.values())
        assert stored["email"] == "carol@example.com"  # normalized
        assert stored["role"] == "admin"

    def test_expiry_defaults_to_seven_days(self, repo, org):
        invite = repo.create_invitation(str(org["id"]), "dave@example.com")
        delta = invite["expires_at"] - datetime.now(UTC)
        assert timedelta(days=6, hours=23) < delta <= timedelta(days=7)

    def test_resend_replaces_pending_invitation(self, repo, org):
        first = repo.create_invitation(str(org["id"]), "eve@example.com")
        second = repo.create_invitation(str(org["id"]), "eve@example.com", role="viewer")
        assert second["id"] == first["id"]  # same pending row, refreshed
        assert second["invite_token"] != first["invite_token"]
        assert second["role"] == "viewer"
        pendings = repo.list_invitations(str(org["id"]))
        assert len(pendings) == 1

    def test_accept_happy_path(self, repo, org):
        invite = repo.create_invitation(str(org["id"]), "frank@example.com", role="member")
        membership = repo.accept_invitation(
            invite["invite_token"], "u-2", email="frank@example.com"
        )
        assert membership["org_id"] == uuid.UUID(str(org["id"]))
        assert membership["user_id"] == "u-2"
        assert membership["role"] == "member"
        consumed = repo.get_invitation(str(invite["id"]))
        assert consumed["accepted_at"] is not None

    def test_accept_twice_is_rejected(self, repo, org):
        invite = repo.create_invitation(str(org["id"]), "gina@example.com")
        repo.accept_invitation(invite["invite_token"], "u-2")
        with pytest.raises(InviteError) as excinfo:
            repo.accept_invitation(invite["invite_token"], "u-2")
        assert excinfo.value.code == "already_accepted"

    def test_unknown_token_rejected(self, repo):
        with pytest.raises(InviteError) as excinfo:
            repo.accept_invitation("not-a-real-token", "u-1")
        assert excinfo.value.code == "invalid_token"

    def test_expired_token_rejected(self, repo, org, engine):
        invite = repo.create_invitation(str(org["id"]), "hal@example.com")
        _expire_now(engine, invite)
        with pytest.raises(InviteError) as excinfo:
            repo.accept_invitation(invite["invite_token"], "u-2")
        assert excinfo.value.code == "expired"

    def test_revoked_token_rejected(self, repo, org):
        invite = repo.create_invitation(str(org["id"]), "ivy@example.com")
        assert repo.revoke_invitation(str(invite["id"])) is True
        with pytest.raises(InviteError) as excinfo:
            repo.accept_invitation(invite["invite_token"], "u-2")
        assert excinfo.value.code == "revoked"
        # Revoking twice is a no-op, not an error.
        assert repo.revoke_invitation(str(invite["id"])) is False

    def test_email_mismatch_rejected(self, repo, org):
        invite = repo.create_invitation(str(org["id"]), "mallory@example.com")
        with pytest.raises(InviteError) as excinfo:
            repo.accept_invitation(invite["invite_token"], "u-2", email="evil@example.com")
        assert excinfo.value.code == "email_mismatch"
        # Failure left the invitation pending (transaction rolled back).
        assert repo.get_invitation(str(invite["id"]))["accepted_at"] is None

    def test_accept_never_demotes_existing_member(self, repo, org):
        repo.upsert_member(str(org["id"]), "u-2", "owner")
        invite = repo.create_invitation(str(org["id"]), "u-2-email@example.com", role="viewer")
        membership = repo.accept_invitation(invite["invite_token"], "u-2")
        assert membership["role"] == "owner"  # unchanged


class TestProjectRoleOverrides:
    def test_set_list_remove(self, repo):
        row = repo.set_project_override("u-2", "p-1", "admin", granted_by="u-1")
        assert row["role"] == "admin"
        # Upsert replaces, never duplicates.
        repo.set_project_override("u-2", "p-1", "viewer", granted_by="u-1")
        overrides = repo.list_project_overrides("p-1")
        assert [(o["user_id"], o["role"]) for o in overrides] == [("u-2", "viewer")]
        assert repo.list_user_overrides("u-2")[0]["project_id"] == "p-1"
        assert repo.remove_project_override("u-2", "p-1") is True
        assert repo.remove_project_override("u-2", "p-1") is False

    def test_schema_shape_from_migration_041(self, engine):
        with engine.connect() as conn:
            col = conn.execute(text(
                "SELECT column_name, data_type FROM information_schema.columns "
                "WHERE table_name = 'projects' AND column_name = 'org_id'"
            )).first()
            assert col is not None and col[1] == "uuid"
            fk = conn.execute(text(
                "SELECT confrelid::regclass::text FROM pg_constraint "
                "WHERE conrelid = 'projects'::regclass AND contype = 'f'"
            )).fetchall()
            assert ("organizations",) in fk
            # Pending-invite collapse index exists.
            idx = conn.execute(text(
                "SELECT indexname FROM pg_indexes "
                "WHERE tablename = 'invitations' "
                "AND indexname = 'ux_invitations_pending_org_email'"
            )).fetchall()
            assert idx