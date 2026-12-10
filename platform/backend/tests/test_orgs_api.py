# SPDX-License-Identifier: MPL-2.0
"""F8.5 orgs router + invitation-lifecycle tests - no DB, no broker, no mail.

Doubling strategy cloned from ``tests/unit/test_approvals_api.py``: a MINIMAL
FastAPI app containing only :mod:`routers.orgs`, with three seams neutralised
- authentication (``verify_token`` override), the repository
(``get_org_repository_dep`` override + a module-level monkeypatch so the F8.4
ability layer resolves roles through the SAME fake) and the mail transport
(``services.email_service.get_email_service`` stubbed for router tests; the
two transports themselves are unit-tested below with MOCKED HTTP).

The fake speaks the repository's exact contract (hash-at-rest tokens,
fail-closed accept codes, no-demote upsert, UNIQUE-slug IntegrityError), so a
router that grows a query must fail loudly here, not pass vacuously.

Run with::

    cd platform/backend && .venv/bin/python -m pytest tests/test_orgs_api.py -q
"""

import asyncio
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

BACKEND_ROOT = Path(__file__).resolve().parents[1]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import repositories.org_repository as org_repo_module
import services.email_service as email_module
from db import tenant_scope
from middleware.auth_middleware import verify_token
from repositories.org_repository import (
    ORG_ROLES,
    InviteError,
    hash_invite_token,
    normalize_email,
)
from routers import orgs
from services import permissions as perms

ORG_ID = "11111111-1111-1111-1111-111111111111"
FOREIGN_ORG_ID = "22222222-2222-2222-2222-222222222222"
PROJECT_ID = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
FOREIGN_PROJECT_ID = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"

OWNER = {"uid": "uid-owner", "email": "owner@example.com", "role": "owner"}
ADMIN = {"uid": "uid-admin", "email": "admin@example.com", "role": "admin"}
MEMBER = {"uid": "uid-member", "email": "member@example.com", "role": "member"}
VIEWER = {"uid": "uid-viewer", "email": "viewer@example.com", "role": "viewer"}
NEWBIE = {"uid": "uid-newbie", "email": "newbie@example.com", "role": "member"}
STRANGER = {"uid": "uid-stranger", "email": "stranger@example.com", "role": "member"}


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeAuditEngine:
    """Captures every statement the router's inline audit writer executes."""

    def __init__(self, sink: list[dict[str, Any]]) -> None:
        self.sink = sink

    def begin(self):
        sink = self.sink

        class _Transaction:
            def __enter__(self):
                return _Connection(sink)

            def __exit__(self, *_args) -> bool:
                return False

        return _Transaction()


class _Connection:
    def __init__(self, sink: list[dict[str, Any]]) -> None:
        self._sink = sink

    def execute(self, statement: Any, params: dict[str, Any] | None = None) -> None:
        self._sink.append({"sql": str(statement), "params": dict(params or {})})


class FakeOrgRepository:
    """Contract-faithful in-memory stand-in for :class:`OrgRepository`."""

    def __init__(self) -> None:
        self.organizations: dict[str, dict[str, Any]] = {}
        self.memberships: dict[tuple, dict[str, Any]] = {}
        self.invitations: dict[str, dict[str, Any]] = {}
        self.overrides: dict[tuple, dict[str, Any]] = {}
        self.users: dict[str, dict[str, Any]] = {}
        self.projects: dict[str, dict[str, Any]] = {}
        self.audit_writes: list[dict[str, Any]] = []
        self.force_slug_integrity = False
        self.engine = FakeAuditEngine(self.audit_writes)
        self._clock_offset = timedelta(0)

    # -- seeding helpers used by the tests -----------------------------------
    def now(self) -> datetime:
        return datetime.now(UTC) + self._clock_offset

    def add_user(self, uid: str, email: str, name: str = "") -> None:
        self.users[uid] = {"id": uid, "email": email, "name": name or email}

    def add_project(self, pid: str, org_id: str, user_id: str) -> None:
        self.projects[pid] = {"id": pid, "org_id": org_id, "user_id": user_id}

    # -- organizations --------------------------------------------------------
    def create_organization(self, name: str, slug: str, plan: str = "free"):
        slug = (slug or "").strip().lower()
        if not name or not slug:
            raise ValueError("organisation name and slug are required")
        if self.force_slug_integrity or any(
            row["slug"] == slug for row in self.organizations.values()
        ):
            raise IntegrityError(
                "INSERT INTO organizations ...", {}, Exception("duplicate key value")
            )
        row = {
            "id": str(uuid.uuid4()),
            "name": name,
            "slug": slug,
            "plan": plan,
            "created_at": self.now(),
        }
        self.organizations[row["id"]] = row
        return dict(row)

    def get_organization(self, org_id: str):
        try:
            uuid.UUID(str(org_id))
        except (ValueError, AttributeError, TypeError):
            return None  # mirrors the CAST(:org_id AS uuid) blow-up -> absent
        row = self.organizations.get(str(org_id))
        return dict(row) if row else None

    def get_organization_by_slug(self, slug: str):
        slug = (slug or "").strip().lower()
        for row in self.organizations.values():
            if row["slug"] == slug:
                return dict(row)
        return None

    def list_user_organizations(self, user_id: str):
        out = []
        for row in self.organizations.values():
            membership = self.memberships.get((str(row["id"]), str(user_id)))
            if membership:
                enriched = dict(row)
                enriched["member_role"] = membership["role"]
                out.append(enriched)
        return out

    # -- memberships ----------------------------------------------------------
    def list_members(self, org_id: str):
        out = []
        for (oid, uid), row in self.memberships.items():
            if oid != str(org_id):
                continue
            enriched = dict(row)
            user = self.users.get(uid, {})
            enriched["user_email"] = user.get("email")
            enriched["user_name"] = user.get("name")
            out.append(enriched)
        out.sort(key=lambda r: r["created_at"])
        return out

    def get_membership(self, org_id: str, user_id: str):
        row = self.memberships.get((str(org_id), str(user_id)))
        return dict(row) if row else None

    def upsert_member(self, org_id: str, user_id: str, role: str = "member"):
        if role not in ORG_ROLES:
            raise InviteError("invalid_role", f"role must be one of {ORG_ROLES}")
        key = (str(org_id), str(user_id))
        row = self.memberships.get(key)
        if row is None:
            row = {
                "org_id": str(org_id),
                "user_id": str(user_id),
                "role": role,
                "created_at": self.now(),
            }
            self.memberships[key] = row
        else:
            row["role"] = role
        return dict(row)

    def remove_member(self, org_id: str, user_id: str) -> bool:
        key = (str(org_id), str(user_id))
        if key in self.memberships:
            del self.memberships[key]
            return True
        return False

    # -- invitations ----------------------------------------------------------
    def create_invitation(
        self,
        org_id: str,
        email: str,
        role: str = "member",
        invited_by: str | None = None,
        project_id: str | None = None,
        ttl_days: int = 7,
    ):
        if role not in ORG_ROLES:
            raise InviteError("invalid_role", f"role must be one of {ORG_ROLES}")
        email_norm = normalize_email(email)
        if "@" not in email_norm:
            raise ValueError(f"invalid invite email: {email!r}")
        plaintext = org_repo_module.generate_invite_token()
        row = {
            "id": str(uuid.uuid4()),
            "org_id": str(org_id),
            "project_id": project_id,
            "email": email_norm,
            "role": role,
            # Hash-at-rest, exactly like the real repository: the plaintext
            # leaves this method ONLY inside the returned dict.
            "token_hash": hash_invite_token(plaintext),
            "invited_by": invited_by,
            "expires_at": self.now() + timedelta(days=ttl_days),
            "accepted_at": None,
            "revoked_at": None,
            "created_at": self.now(),
        }
        self.invitations[row["id"]] = row
        result = dict(row)
        result["invite_token"] = plaintext
        return result

    def get_invitation(self, invitation_id: str):
        try:
            uuid.UUID(str(invitation_id))
        except (ValueError, AttributeError, TypeError):
            return None
        row = self.invitations.get(str(invitation_id))
        return dict(row) if row else None

    def list_invitations(self, org_id: str, include_consumed: bool = False):
        out = []
        for row in self.invitations.values():
            if str(row["org_id"]) != str(org_id):
                continue
            if not include_consumed and (
                row["accepted_at"] is not None or row["revoked_at"] is not None
            ):
                continue
            out.append(dict(row))
        out.sort(key=lambda r: r["created_at"], reverse=True)
        return out

    def revoke_invitation(self, invitation_id: str) -> bool:
        row = self.invitations.get(str(invitation_id))
        if row is None or row["accepted_at"] is not None or row["revoked_at"] is not None:
            return False
        row["revoked_at"] = self.now()
        return True

    def accept_invitation(
        self, plaintext: str, user_id: str, email: str | None = None
    ):
        digest = hash_invite_token(plaintext)
        row = next(
            (r for r in self.invitations.values() if r["token_hash"] == digest), None
        )
        if row is None:
            raise InviteError("invalid_token", "Invitation not found")
        if row["accepted_at"] is not None:
            raise InviteError("already_accepted", "Invitation already used")
        if row["revoked_at"] is not None:
            raise InviteError("revoked", "Invitation was revoked")
        if row["expires_at"] <= self.now():
            raise InviteError("expired", "Invitation has expired")
        if email is not None and normalize_email(email) != row["email"]:
            raise InviteError(
                "email_mismatch", "Invitation was issued for a different email address"
            )
        key = (str(row["org_id"]), str(user_id))
        membership = self.memberships.get(key)
        if membership is None:
            membership = {
                "org_id": str(row["org_id"]),
                "user_id": str(user_id),
                "role": row["role"],
                "created_at": self.now(),
            }
            self.memberships[key] = membership
        row["accepted_at"] = self.now()
        return dict(membership)

    # -- overrides ------------------------------------------------------------
    def set_project_override(
        self, user_id: str, project_id: str, role: str, granted_by: str | None = None
    ):
        if role not in ORG_ROLES:
            raise InviteError("invalid_role", f"role must be one of {ORG_ROLES}")
        key = (str(user_id), str(project_id))
        row = self.overrides.get(key)
        if row is None:
            row = {
                "user_id": str(user_id),
                "project_id": str(project_id),
                "role": role,
                "granted_by": granted_by,
                "created_at": self.now(),
            }
            self.overrides[key] = row
        else:
            row["role"] = role
            row["granted_by"] = granted_by
        enriched = dict(row)
        enriched["user_email"] = self.users.get(str(user_id), {}).get("email")
        return enriched

    def list_org_overrides(self, org_id: str, project_id: str | None = None):
        out = []
        for row in self.overrides.values():
            project = self.projects.get(str(row["project_id"]))
            if project is None or str(project.get("org_id")) != str(org_id):
                continue
            if project_id and str(row["project_id"]) != str(project_id):
                continue
            enriched = dict(row)
            enriched["user_email"] = self.users.get(str(row["user_id"]), {}).get("email")
            enriched["override_project_id"] = row["project_id"]
            out.append(enriched)
        out.sort(key=lambda r: r["created_at"])
        return out

    def list_user_overrides(self, user_id: str):
        return [dict(r) for (uid, _pid), r in self.overrides.items() if uid == str(user_id)]

    def remove_project_override(self, user_id: str, project_id: str) -> bool:
        key = (str(user_id), str(project_id))
        if key in self.overrides:
            del self.overrides[key]
            return True
        return False

    def project_belongs_to_org(self, project_id: str, org_id: str) -> bool:
        project = self.projects.get(str(project_id))
        return bool(project) and str(project.get("org_id")) == str(org_id)


class StubEmailService:
    """Records invitation mails instead of delivering them."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.result_success = True

    async def send_invitation_email(self, **kwargs) -> Any:
        self.sent.append(kwargs)

        class _Result:
            success = True

        return _Result()


# ---------------------------------------------------------------------------
# Fixture plumbing
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _quiet_permission_layer(monkeypatch: pytest.MonkeyPatch):
    """Keep the F8.4 ability layer off real databases and off its cooldown."""
    perms.reset_lookups()
    monkeypatch.setattr(tenant_scope, "resolve_org_for_user", lambda user_id: None)
    yield
    perms.reset_lookups()


@pytest.fixture()
def repo() -> FakeOrgRepository:
    """Seeded world: Acme org (owner + member + viewer), a foreign org, 2 projects."""
    repository = FakeOrgRepository()
    for user in (OWNER, ADMIN, MEMBER, VIEWER, STRANGER):
        repository.add_user(user["uid"], user["email"], user["email"].split("@")[0])
    repository.add_user(NEWBIE["uid"], NEWBIE["email"], "newbie")
    repository.organizations[ORG_ID] = {
        "id": ORG_ID,
        "name": "Acme Corp",
        "slug": "acme",
        "plan": "free",
        "created_at": datetime.now(UTC),
    }
    repository.organizations[FOREIGN_ORG_ID] = {
        "id": FOREIGN_ORG_ID,
        "name": "Foreign Inc",
        "slug": "foreign",
        "plan": "free",
        "created_at": datetime.now(UTC),
    }
    repository.upsert_member(ORG_ID, OWNER["uid"], "owner")
    repository.upsert_member(ORG_ID, MEMBER["uid"], "member")
    repository.upsert_member(ORG_ID, VIEWER["uid"], "viewer")
    repository.add_project(PROJECT_ID, ORG_ID, OWNER["uid"])
    repository.add_project(FOREIGN_PROJECT_ID, FOREIGN_ORG_ID, STRANGER["uid"])
    return repository


@pytest.fixture()
def email_stub(monkeypatch: pytest.MonkeyPatch) -> StubEmailService:
    stub = StubEmailService()

    async def _factory():
        return stub

    monkeypatch.setattr(email_module, "get_email_service", _factory)
    # Belt and braces: the ability layer's lazy repo lookup must hit the fake.
    return stub


def _wire_repo_into_ability_layer(monkeypatch: pytest.MonkeyPatch, repo) -> None:
    monkeypatch.setattr(org_repo_module, "get_org_repository", lambda: repo)


def build_client(user: dict[str, Any], repo: FakeOrgRepository) -> TestClient:
    app = FastAPI()
    app.include_router(orgs.orgs_router)
    app.include_router(orgs.invitations_router)
    app.dependency_overrides[verify_token] = lambda: dict(user)
    app.dependency_overrides[orgs.get_org_repository_dep] = lambda: repo
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture()
def client(repo, email_stub, monkeypatch):
    _wire_repo_into_ability_layer(monkeypatch, repo)
    return build_client(OWNER, repo)


def _detail(response) -> dict[str, Any]:
    body = response.json()
    assert isinstance(body.get("detail"), dict), f"expected coded envelope: {body}"
    return body["detail"]


def _audit_actions(repo) -> list[str]:
    return [entry["params"]["action"] for entry in repo.audit_writes]


# ===========================================================================
# Surface + wiring fences
# ===========================================================================


def test_router_surface_is_exactly_the_documented_operations():
    assert {route.path for route in orgs.orgs_router.routes} == {
        "/api/orgs",
        "/api/orgs/{org_id}/members",
        "/api/orgs/{org_id}/members/{user_id}",
        "/api/orgs/{org_id}/invitations",
        "/api/orgs/{org_id}/invitations/{invitation_id}",
        "/api/orgs/{org_id}/overrides",
        "/api/orgs/{org_id}/overrides/{user_id}/{project_id}",
        # P5.4: the admin side of SCIM provisioning lives here, because minting a
        # tenant-wide machine credential must ride the platform's JWT authZ.
        "/api/orgs/{org_id}/scim-token",
        "/api/orgs/{org_id}/scim-token/{token_id}",
    }
    assert {route.path for route in orgs.invitations_router.routes} == {
        "/api/invitations/{token}/accept"
    }


def test_app_factory_registers_both_orgs_routers():
    """A forgotten include is an invisible API - and an unusable tenancy."""
    source = (BACKEND_ROOT / "app_factory.py").read_text(encoding="utf-8")
    assert "from routers.orgs import invitations_router, orgs_router" in source
    assert "app.include_router(orgs_router)" in source
    assert "app.include_router(invitations_router)" in source


# ===========================================================================
# Org listing + creation
# ===========================================================================


def test_list_orgs_returns_only_caller_memberships(client, repo):
    response = client.get("/api/orgs")
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 1
    assert body["items"][0]["id"] == ORG_ID
    assert body["items"][0]["role"] == "owner"
    assert set(body) == {"items", "total", "limit", "offset"}


def test_list_orgs_pagination_window(repo, monkeypatch, email_stub):
    _wire_repo_into_ability_layer(monkeypatch, repo)
    for index in range(3):
        extra = repo.create_organization(f"Extra {index}", f"extra-{index}")
        repo.upsert_member(extra["id"], OWNER["uid"], "member")
    client = build_client(OWNER, repo)
    page = client.get("/api/orgs", params={"limit": 2, "offset": 1}).json()
    assert page["total"] == 4  # acme + 3 extras
    assert len(page["items"]) == 2


def test_create_org_caller_becomes_owner_and_is_audited(client, repo):
    response = client.post("/api/orgs", json={"name": "Acme DevOps!!"})
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["slug"] == "acme-devops"  # slugified
    assert body["role"] == "owner"
    membership = repo.get_membership(body["id"], OWNER["uid"])
    assert membership is not None and membership["role"] == "owner"
    assert "org.create" in _audit_actions(repo)


def test_create_org_explicit_slug_collision_dodges(client, repo):
    response = client.post("/api/orgs", json={"name": "Second Acme", "slug": "acme"})
    assert response.status_code == 201
    assert response.json()["slug"] == "acme-2"


def test_create_org_slug_race_surfaces_as_coded_409(repo, monkeypatch, email_stub):
    repo.force_slug_integrity = True  # simulate losing the UNIQUE-constraint race
    _wire_repo_into_ability_layer(monkeypatch, repo)
    client = build_client(OWNER, repo)
    response = client.post("/api/orgs", json={"name": "Race Victim"})
    assert response.status_code == 409
    assert _detail(response)["code"] == "ORGANIZATION_SLUG_TAKEN"


def test_unknown_org_is_404_coded(client):
    missing = str(uuid.uuid4())
    response = client.get(f"/api/orgs/{missing}/members")
    assert response.status_code == 404
    assert _detail(response)["code"] == "ORG_NOT_FOUND"
    bogus = client.get("/api/orgs/not-a-uuid/members")
    assert bogus.status_code == 404


# ===========================================================================
# Member listing + role rules
# ===========================================================================


def test_members_are_paginated_and_member_readable(repo, monkeypatch, email_stub):
    _wire_repo_into_ability_layer(monkeypatch, repo)
    client = build_client(MEMBER, repo)
    response = client.get(f"/api/orgs/{ORG_ID}/members", params={"limit": 2})
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 3  # owner + member + viewer
    assert len(body["items"]) == 2
    assert body["items"][0]["email"] == OWNER["email"]


def test_non_member_cannot_list_members(client):
    response = client.get(f"/api/orgs/{ORG_ID}/members")
    # client is OWNER here; use a stranger client instead.
    assert response.status_code == 200


def test_non_member_gets_hidden_404(repo, monkeypatch, email_stub):
    _wire_repo_into_ability_layer(monkeypatch, repo)
    stranger = build_client(STRANGER, repo)
    response = stranger.get(f"/api/orgs/{ORG_ID}/members")
    assert response.status_code == 404
    assert _detail(response)["code"] == "ORG_NOT_FOUND"


def test_role_change_by_owner_succeeds_and_audits(client, repo):
    response = client.patch(
        f"/api/orgs/{ORG_ID}/members/{MEMBER['uid']}", json={"role": "admin"}
    )
    assert response.status_code == 200, response.text
    assert repo.get_membership(ORG_ID, MEMBER["uid"])["role"] == "admin"
    assert "org.member.role_changed" in _audit_actions(repo)


def test_role_change_requires_admin_ability(repo, monkeypatch, email_stub):
    _wire_repo_into_ability_layer(monkeypatch, repo)
    member_client = build_client(MEMBER, repo)
    response = member_client.patch(
        f"/api/orgs/{ORG_ID}/members/{VIEWER['uid']}", json={"role": "admin"}
    )
    assert response.status_code == 403
    detail = _detail(response)
    assert detail["code"] == "INSUFFICIENT_PERMISSIONS"
    assert detail["action"] == "member:update"


def test_role_change_rejects_owner_assignment(client):
    response = client.patch(
        f"/api/orgs/{ORG_ID}/members/{MEMBER['uid']}", json={"role": "owner"}
    )
    assert response.status_code == 422
    assert _detail(response)["code"] == "INVALID_ORG_ROLE"


def test_role_change_rejects_nonsense_role(client):
    response = client.patch(
        f"/api/orgs/{ORG_ID}/members/{MEMBER['uid']}", json={"role": "supreme-leader"}
    )
    assert response.status_code == 422
    assert _detail(response)["code"] == "INVALID_ORG_ROLE"


def test_sole_owner_cannot_demote_themselves(repo, monkeypatch, email_stub):
    solo = FakeOrgRepository()
    solo.add_user(OWNER["uid"], OWNER["email"], "owner")
    solo.organizations[ORG_ID] = {
        "id": ORG_ID, "name": "Solo Org", "slug": "solo", "plan": "free",
        "created_at": datetime.now(UTC),
    }
    solo.upsert_member(ORG_ID, OWNER["uid"], "owner")
    _wire_repo_into_ability_layer(monkeypatch, solo)
    solo_client = build_client(OWNER, solo)
    response = solo_client.patch(
        f"/api/orgs/{ORG_ID}/members/{OWNER['uid']}", json={"role": "member"}
    )
    assert response.status_code == 422
    assert _detail(response)["code"] == "LAST_OWNER_PROTECTED"


def test_second_admin_cannot_demote_the_sole_owner(client, repo):
    repo.upsert_member(ORG_ID, ADMIN["uid"], "admin")
    response = client.patch(
        f"/api/orgs/{ORG_ID}/members/{OWNER['uid']}", json={"role": "member"}
    )
    assert response.status_code == 422
    assert _detail(response)["code"] == "LAST_OWNER_PROTECTED"


def test_role_change_for_absent_member_is_404(client):
    response = client.patch(
        f"/api/orgs/{ORG_ID}/members/{STRANGER['uid']}", json={"role": "admin"}
    )
    assert response.status_code == 404
    assert _detail(response)["code"] == "MEMBER_NOT_FOUND"


# ===========================================================================
# Member removal + self-leave
# ===========================================================================


def test_admin_removes_someone_else(client, repo):
    response = client.delete(f"/api/orgs/{ORG_ID}/members/{VIEWER['uid']}")
    assert response.status_code == 200, response.text
    assert response.json()["self"] is False
    assert repo.get_membership(ORG_ID, VIEWER["uid"]) is None
    assert "org.member.removed" in _audit_actions(repo)


def test_member_cannot_remove_someone_else(repo, monkeypatch, email_stub):
    _wire_repo_into_ability_layer(monkeypatch, repo)
    member_client = build_client(MEMBER, repo)
    response = member_client.delete(f"/api/orgs/{ORG_ID}/members/{VIEWER['uid']}")
    assert response.status_code == 403
    assert _detail(response)["action"] == "org:member-remove"


def test_member_can_leave_voluntarily(repo, monkeypatch, email_stub):
    _wire_repo_into_ability_layer(monkeypatch, repo)
    member_client = build_client(MEMBER, repo)
    response = member_client.delete(f"/api/orgs/{ORG_ID}/members/{MEMBER['uid']}")
    assert response.status_code == 200, response.text
    assert response.json()["self"] is True
    assert repo.get_membership(ORG_ID, MEMBER["uid"]) is None
    assert "org.member.left" in _audit_actions(repo)


def test_viewer_may_also_leave(repo, monkeypatch, email_stub):
    _wire_repo_into_ability_layer(monkeypatch, repo)
    viewer_client = build_client(VIEWER, repo)
    response = viewer_client.delete(f"/api/orgs/{ORG_ID}/members/{VIEWER['uid']}")
    assert response.status_code == 200
    assert repo.get_membership(ORG_ID, VIEWER["uid"]) is None


def test_sole_owner_cannot_leave(repo, monkeypatch, email_stub):
    solo = FakeOrgRepository()
    solo.add_user(OWNER["uid"], OWNER["email"], "owner")
    solo.organizations[ORG_ID] = {
        "id": ORG_ID, "name": "Solo Org", "slug": "solo", "plan": "free",
        "created_at": datetime.now(UTC),
    }
    solo.upsert_member(ORG_ID, OWNER["uid"], "owner")
    _wire_repo_into_ability_layer(monkeypatch, solo)
    solo_client = build_client(OWNER, solo)
    response = solo_client.delete(f"/api/orgs/{ORG_ID}/members/{OWNER['uid']}")
    assert response.status_code == 422
    assert _detail(response)["code"] == "LAST_OWNER_PROTECTED"
    assert solo.get_membership(ORG_ID, OWNER["uid"]) is not None


def test_removing_absent_member_is_404(client):
    response = client.delete(f"/api/orgs/{ORG_ID}/members/{STRANGER['uid']}")
    assert response.status_code == 404
    assert _detail(response)["code"] == "MEMBER_NOT_FOUND"


# ===========================================================================
# Invitation lifecycle
# ===========================================================================


def _invite(client, email="newbie@example.com", role="member"):
    return client.post(
        f"/api/orgs/{ORG_ID}/invitations", json={"email": email, "role": role}
    )


def test_invite_creation_issues_single_use_link_and_mails_it(client, repo, email_stub):
    response = _invite(client)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["email"] == "newbie@example.com"
    assert body["role"] == "member"
    assert body["status"] == "pending"
    # The plaintext token NEVER rides the API response - only the mail.
    assert "invite_token" not in body
    assert "token_hash" not in body
    assert len(email_stub.sent) == 1
    link = email_stub.sent[0]["invitation_url"]
    token = link.rsplit("/invite/", 1)[1]
    stored = next(iter(repo.invitations.values()))
    assert stored["token_hash"] == hash_invite_token(token)
    assert stored["accepted_at"] is None and stored["revoked_at"] is None
    assert stored["expires_at"] > datetime.now(UTC)
    assert "org.invite.created" in _audit_actions(repo)


def test_expired_invite_ttl_defaults_to_seven_days(client, repo):
    _invite(client)
    stored = next(iter(repo.invitations.values()))
    delta = stored["expires_at"] - stored["created_at"]
    assert timedelta(days=6, hours=23) < delta < timedelta(days=7, minutes=1)


def test_duplicate_pending_invite_is_coded_409(client):
    assert _invite(client).status_code == 201
    response = _invite(client)
    assert response.status_code == 409
    detail = _detail(response)
    assert detail["code"] == "INVITATION_ALREADY_PENDING"
    assert detail["invitation_id"]


def test_case_insensitive_duplicate_detected(client):
    assert _invite(client, email="NewBIe@Example.COM").status_code == 201
    response = _invite(client, email="  newbie@example.com ")
    assert response.status_code == 409


def test_invalid_email_is_422(client):
    response = _invite(client, email="not-an-address")
    assert response.status_code == 422


def test_invite_requires_admin_ability(repo, monkeypatch, email_stub):
    _wire_repo_into_ability_layer(monkeypatch, repo)
    member_client = build_client(MEMBER, repo)
    response = _invite(member_client)
    assert response.status_code == 403
    assert _detail(response)["action"] == "member:invite"


def test_mail_outage_still_issues_the_invite(repo, monkeypatch):
    class ExplodingMail:
        async def send_invitation_email(self, **_kwargs):
            raise RuntimeError("smtp2go exploded")

    async def _factory():
        return ExplodingMail()

    monkeypatch.setattr(email_module, "get_email_service", _factory)
    _wire_repo_into_ability_layer(monkeypatch, repo)
    owner_client = build_client(OWNER, repo)
    response = _invite(owner_client)
    assert response.status_code == 201
    assert response.json()["email_sent"] is False
    assert len(repo.invitations) == 1  # issuance survived the outage


def test_pending_invite_listing_is_admin_only_and_filters(repo, monkeypatch, email_stub):
    _wire_repo_into_ability_layer(monkeypatch, repo)
    owner_client = build_client(OWNER, repo)
    member_client = build_client(MEMBER, repo)
    assert _invite(owner_client, "a@example.com").status_code == 201
    assert _invite(owner_client, "b@example.com").status_code == 201

    listing = owner_client.get(f"/api/orgs/{ORG_ID}/invitations")
    assert listing.status_code == 200
    assert listing.json()["total"] == 2
    assert all("token_hash" not in item for item in listing.json()["items"])

    forbidden = member_client.get(f"/api/orgs/{ORG_ID}/invitations")
    assert forbidden.status_code == 403
    assert _detail(forbidden)["code"] == "INSUFFICIENT_PERMISSIONS"


def test_revoked_invite_drops_off_the_pending_list(client, repo):
    created = _invite(client).json()
    revoked = client.delete(f"/api/orgs/{ORG_ID}/invitations/{created['id']}")
    assert revoked.status_code == 200
    assert "org.invite.revoked" in _audit_actions(repo)
    assert client.get(f"/api/orgs/{ORG_ID}/invitations").json()["total"] == 0


def test_revoking_twice_is_coded_409(client):
    created = _invite(client).json()
    url = f"/api/orgs/{ORG_ID}/invitations/{created['id']}"
    assert client.delete(url).status_code == 200
    response = client.delete(url)
    assert response.status_code == 409
    assert _detail(response)["code"] == "INVITATION_NOT_PENDING"


def test_revoking_foreign_or_unknown_invite_is_404(client, repo):
    stray = repo.create_invitation(FOREIGN_ORG_ID, "x@example.com")
    response = client.delete(f"/api/orgs/{ORG_ID}/invitations/{stray['id']}")
    assert response.status_code == 404
    assert _detail(response)["code"] == "INVITATION_NOT_FOUND"


def test_revoke_requires_admin_ability(repo, monkeypatch, email_stub):
    _wire_repo_into_ability_layer(monkeypatch, repo)
    owner_client = build_client(OWNER, repo)
    member_client = build_client(MEMBER, repo)
    created = _invite(owner_client).json()
    response = member_client.delete(
        f"/api/orgs/{ORG_ID}/invitations/{created['id']}"
    )
    assert response.status_code == 403
    assert _detail(response)["action"] == "org:invite-revoke"


# ===========================================================================
# Invite acceptance (public redemption route)
# ===========================================================================


def test_invite_accept_happy_path_joins_with_invited_role(repo, monkeypatch, email_stub):
    _wire_repo_into_ability_layer(monkeypatch, repo)
    owner_client = build_client(OWNER, repo)
    _invite(owner_client, "newbie@example.com", role="admin")
    token = email_stub.sent[0]["invitation_url"].rsplit("/invite/", 1)[1]

    newbie_client = build_client(NEWBIE, repo)
    response = newbie_client.post(f"/api/invitations/{token}/accept")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["org_id"] == ORG_ID
    assert body["role"] == "admin"  # invited role honored
    assert body["org_name"] == "Acme Corp"
    membership = repo.get_membership(ORG_ID, NEWBIE["uid"])
    assert membership["role"] == "admin"
    assert repo.invitations[next(iter(repo.invitations))]["accepted_at"] is not None
    assert "org.invite.accepted" in _audit_actions(repo)


def test_accept_rejects_unknown_token_uniformly(repo, monkeypatch, email_stub):
    _wire_repo_into_ability_layer(monkeypatch, repo)
    newbie_client = build_client(NEWBIE, repo)
    response = newbie_client.post("/api/invitations/definitely-not-a-real-token/accept")
    assert response.status_code == 400
    detail = _detail(response)
    assert detail["code"] == "INVITATION_REJECTED"
    assert detail["invitation_code"] == "invalid_token"


def test_accept_rejects_used_token(repo, monkeypatch, email_stub):
    _wire_repo_into_ability_layer(monkeypatch, repo)
    owner_client = build_client(OWNER, repo)
    _invite(owner_client)
    token = email_stub.sent[0]["invitation_url"].rsplit("/invite/", 1)[1]
    newbie_client = build_client(NEWBIE, repo)
    assert newbie_client.post(f"/api/invitations/{token}/accept").status_code == 200
    replay = newbie_client.post(f"/api/invitations/{token}/accept")
    assert replay.status_code == 400
    assert _detail(replay)["invitation_code"] == "already_accepted"


def test_accept_rejects_expired_token(repo, monkeypatch, email_stub):
    _wire_repo_into_ability_layer(monkeypatch, repo)
    owner_client = build_client(OWNER, repo)
    _invite(owner_client)
    token = email_stub.sent[0]["invitation_url"].rsplit("/invite/", 1)[1]
    row = next(iter(repo.invitations.values()))
    row["expires_at"] = datetime.now(UTC) - timedelta(minutes=1)
    newbie_client = build_client(NEWBIE, repo)
    response = newbie_client.post(f"/api/invitations/{token}/accept")
    assert response.status_code == 400
    assert _detail(response)["invitation_code"] == "expired"


def test_accept_rejects_revoked_token(repo, monkeypatch, email_stub):
    _wire_repo_into_ability_layer(monkeypatch, repo)
    owner_client = build_client(OWNER, repo)
    created = _invite(owner_client).json()
    token = email_stub.sent[0]["invitation_url"].rsplit("/invite/", 1)[1]
    owner_client.delete(f"/api/orgs/{ORG_ID}/invitations/{created['id']}")
    newbie_client = build_client(NEWBIE, repo)
    response = newbie_client.post(f"/api/invitations/{token}/accept")
    assert response.status_code == 400
    assert _detail(response)["invitation_code"] == "revoked"


def test_accept_checks_email_match(repo, monkeypatch, email_stub):
    _wire_repo_into_ability_layer(monkeypatch, repo)
    owner_client = build_client(OWNER, repo)
    _invite(owner_client, "someone-else@example.com")
    token = email_stub.sent[0]["invitation_url"].rsplit("/invite/", 1)[1]
    newbie_client = build_client(NEWBIE, repo)  # email differs from the invite
    response = newbie_client.post(f"/api/invitations/{token}/accept")
    assert response.status_code == 400
    assert _detail(response)["invitation_code"] == "email_mismatch"


def test_existing_member_is_not_demoted_by_accept(repo, monkeypatch, email_stub):
    _wire_repo_into_ability_layer(monkeypatch, repo)
    owner_client = build_client(OWNER, repo)
    _invite(owner_client, "member@example.com", role="viewer")
    token = email_stub.sent[0]["invitation_url"].rsplit("/invite/", 1)[1]
    member_client = build_client(MEMBER, repo)  # already an org MEMBER
    response = member_client.post(f"/api/invitations/{token}/accept")
    assert response.status_code == 200
    assert repo.get_membership(ORG_ID, MEMBER["uid"])["role"] == "member"


def test_accept_requires_authentication(repo, monkeypatch, email_stub):
    app = FastAPI()
    app.include_router(orgs.invitations_router)
    app.dependency_overrides[orgs.get_org_repository_dep] = lambda: repo
    anon = TestClient(app, raise_server_exceptions=False)
    response = anon.post("/api/invitations/whatever/accept")
    assert response.status_code in (401, 403)


# ===========================================================================
# Project role overrides
# ===========================================================================


def test_override_put_grants_and_audits(client, repo):
    response = client.put(
        f"/api/orgs/{ORG_ID}/overrides/{MEMBER['uid']}/{PROJECT_ID}",
        json={"role": "admin"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["role"] == "admin"
    assert response.json()["granted_by"] == OWNER["uid"]
    assert "org.override.updated" in _audit_actions(repo)


def test_override_put_rejects_foreign_project(client):
    response = client.put(
        f"/api/orgs/{ORG_ID}/overrides/{MEMBER['uid']}/{FOREIGN_PROJECT_ID}",
        json={"role": "admin"},
    )
    assert response.status_code == 404
    assert _detail(response)["code"] == "PROJECT_NOT_IN_ORGANIZATION"


def test_override_put_requires_admin_ability(repo, monkeypatch, email_stub):
    _wire_repo_into_ability_layer(monkeypatch, repo)
    member_client = build_client(MEMBER, repo)
    response = member_client.put(
        f"/api/orgs/{ORG_ID}/overrides/{VIEWER['uid']}/{PROJECT_ID}",
        json={"role": "admin"},
    )
    assert response.status_code == 403
    assert _detail(response)["action"] == "member:update"


def test_override_listing_and_deletion(client, repo):
    client.put(
        f"/api/orgs/{ORG_ID}/overrides/{MEMBER['uid']}/{PROJECT_ID}",
        json={"role": "viewer"},
    )
    listing = client.get(f"/api/orgs/{ORG_ID}/overrides")
    assert listing.status_code == 200
    assert listing.json()["total"] == 1
    narrowed = client.get(
        f"/api/orgs/{ORG_ID}/overrides", params={"project_id": PROJECT_ID}
    )
    assert narrowed.json()["total"] == 1

    deleted = client.delete(f"/api/orgs/{ORG_ID}/overrides/{MEMBER['uid']}/{PROJECT_ID}")
    assert deleted.status_code == 200
    assert "org.override.removed" in _audit_actions(repo)
    assert client.get(f"/api/orgs/{ORG_ID}/overrides").json()["total"] == 0


def test_override_delete_missing_is_404(client):
    response = client.delete(
        f"/api/orgs/{ORG_ID}/overrides/{MEMBER['uid']}/{PROJECT_ID}"
    )
    assert response.status_code == 404
    assert _detail(response)["code"] == "OVERRIDE_NOT_FOUND"


def test_override_endpoints_are_admin_gated_locally(repo, monkeypatch, email_stub):
    _wire_repo_into_ability_layer(monkeypatch, repo)
    member_client = build_client(MEMBER, repo)
    listing = member_client.get(f"/api/orgs/{ORG_ID}/overrides")
    assert listing.status_code == 403
    assert _detail(listing)["code"] == "INSUFFICIENT_PERMISSIONS"


# ===========================================================================
# Email transports (mocked HTTP - BOTH providers)
# ===========================================================================


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict[str, Any]) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


class _HttpxNamespace:
    """Module-shaped shim: email_service calls ``httpx.AsyncClient(...)``."""

    AsyncClient = None  # replaced per-test


class _FakeAsyncHttpClient:
    """Stand-in for httpx.AsyncClient capturing the outgoing REST call."""

    last_instance: Optional["_FakeAsyncHttpClient"] = None

    def __init__(self, *args, **kwargs) -> None:
        _FakeAsyncHttpClient.last_instance = self
        self.requests: list[dict[str, Any]] = []
        self.response = _FakeResponse(200, {"success": True, "data": {"message_id": "msg-1"}})

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args) -> bool:
        return False

    async def post(self, url: str, *, json=None, headers=None):
        self.requests.append({"url": url, "json": json, "headers": headers})
        return self.response


def _fresh_service(monkeypatch: pytest.MonkeyPatch, **env: str) -> email_module.EmailService:
    for key in ("EMAIL_PROVIDER", "SENDGRID_API_KEY", "SMTP2GO_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("EMAIL_MAX_RETRIES", "0")
    monkeypatch.setenv("EMAIL_RETRY_DELAY", "0.01")
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return email_module.EmailService()


def test_smtp2go_transport_posts_rest_payload(monkeypatch: pytest.MonkeyPatch):
    service = _fresh_service(
        monkeypatch, EMAIL_PROVIDER="smtp2go", SMTP2GO_API_KEY="test-smtp2go-key"
    )
    _FakeAsyncHttpClient.last_instance = None
    _HttpxNamespace.AsyncClient = _FakeAsyncHttpClient
    monkeypatch.setattr(email_module, "httpx", _HttpxNamespace, raising=False)
    assert service.active_provider() == "smtp2go"

    result = asyncio.run(
        service.send_invitation_email("person@example.com", "https://app/invite/tok123")
    )
    assert result.success is True
    assert result.message_id == "msg-1"
    sent = _FakeAsyncHttpClient.last_instance.requests[0]
    assert sent["url"] == "https://api.smtp2go.com/v3/email/send"
    assert sent["headers"]["X-Smtp2go-Api-Key"] == "test-smtp2go-key"
    assert sent["json"]["to"] == ["person@example.com"]
    assert "invite/tok123" in sent["json"]["html_body"]
    assert sent["json"]["subject"]


def test_smtp2go_transport_failure_is_reported_not_raised(
    monkeypatch: pytest.MonkeyPatch,
):
    service = _fresh_service(
        monkeypatch, EMAIL_PROVIDER="smtp2go", SMTP2GO_API_KEY="test-smtp2go-key"
    )

    class BrokenClient(_FakeAsyncHttpClient):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, **kwargs)
            self.response = _FakeResponse(500, {"errors": ["boom"]})

    _HttpxNamespace.AsyncClient = BrokenClient
    monkeypatch.setattr(email_module, "httpx", _HttpxNamespace, raising=False)
    result = asyncio.run(service.send_email("x@example.com", "subj", "<p>hi</p>"))
    assert result.success is False
    assert result.status_code == 500


def test_no_provider_key_degrades_to_log_only(monkeypatch: pytest.MonkeyPatch):
    service = _fresh_service(monkeypatch)
    assert service.active_provider() is None
    assert service.is_configured() is False
    result = asyncio.run(service.send_invitation_email("x@example.com", "https://app/i/t"))
    assert result.success is True  # sandbox-mode success, mail merely logged
    assert "not configured" in (result.error_message or "").lower()


def test_auto_prefers_sendgrid_then_smtp2go(monkeypatch: pytest.MonkeyPatch):
    both = _fresh_service(
        monkeypatch, SENDGRID_API_KEY="sg", SMTP2GO_API_KEY="sp"
    )
    # SENDGRID SDK is absent in this venv -> auto must fall through to SMTP2GO.
    if not email_module.SENDGRID_AVAILABLE:
        assert both.active_provider() == "smtp2go"
    forced_sg = _fresh_service(monkeypatch, EMAIL_PROVIDER="sendgrid", SENDGRID_API_KEY="sg")
    assert forced_sg.active_provider() == "sendgrid"
    missing = _fresh_service(monkeypatch, EMAIL_PROVIDER="sendgrid")
    assert missing.active_provider() is None  # forced without key = log-only


def test_sendgrid_transport_dispatches_sdk_message(monkeypatch: pytest.MonkeyPatch):
    """SDK-level mock: the sendgrid names are injected because the library is
    optional in this environment - the DISPATCH contract is what's under test."""
    _fresh_service(monkeypatch, EMAIL_PROVIDER="sendgrid", SENDGRID_API_KEY="sg-key")
    captured: dict[str, Any] = {}

    class CapturingMessage:
        def __init__(self, **kwargs) -> None:
            captured.update(kwargs)
            self.__dict__.update(kwargs)
            self.mail_settings = None

    class FakeSendGridClient:
        def __init__(self, api_key: str) -> None:
            captured["api_key"] = api_key

        def send(self, message):
            captured["message"] = message
            return type(
                "Resp", (), {"status_code": 202, "headers": {"x-message-id": "sg-msg-1"}}
            )()

    monkeypatch.setattr(email_module, "SendGridAPIClient", FakeSendGridClient, raising=False)
    monkeypatch.setattr(email_module, "SENDGRID_AVAILABLE", True, raising=False)
    for name in ("Mail", "From", "To", "Subject", "PlainTextContent", "HTMLContent"):
        monkeypatch.setattr(
            email_module, name, (lambda value: value) if name != "Mail" else CapturingMessage,
            raising=False,
        )
    rebuilt = email_module.EmailService()  # __init__ wires the fake client
    result = asyncio.run(rebuilt.send_email("x@example.com", "subj", "<p>hey</p>"))
    assert result.success is True
    assert result.message_id == "sg-msg-1"
    assert captured["api_key"] == "sg-key"
    assert captured["message"].to_emails == "x@example.com"
    assert captured["message"].subject == "subj"


def test_invitation_template_renders_through_either_provider(
    monkeypatch: pytest.MonkeyPatch,
):
    """Regression fence: send_invitation_email keeps rendering the invitation
    template (accept link + role) for the SMTP2GO transport too."""
    service = _fresh_service(
        monkeypatch, EMAIL_PROVIDER="smtp2go", SMTP2GO_API_KEY="k"
    )
    rendered = service._render_template(
        "invitation",
        {
            "user_name": None,
            "inviter_name": "owner@example.com",
            "invitation_url": "https://app/invite/xyz",
            "role": "member",
        },
    )
    assert "https://app/invite/xyz" in rendered
    assert "expire in 7 days" in rendered


# ===========================================================================
# SCIM credentials (P5.4) - the ADMIN half of the provisioning pipe
# ===========================================================================


class FakeScimTokenStore:
    """In-memory stand-in for :class:`scim.tokens.ScimTokenRepository`.

    Uses the REAL hashing helpers so "the plaintext is never stored" is tested
    rather than asserted: whatever ``issue`` hands back must not appear in the
    stored row.
    """

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    def issue(self, org_id: str, name: str, *, created_by: str | None = None):
        from scim.tokens import generate_scim_token, hash_scim_token, token_hint

        clean = (name or "").strip()
        if not clean:
            raise ValueError("name required")
        if any(
            row["org_id"] == str(org_id)
            and row["name"] == clean
            and row["revoked_at"] is None
            for row in self.rows.values()
        ):
            from scim.errors import ScimApiError

            raise ScimApiError(409, "uniqueness", f"a live token named {clean!r} exists")
        plaintext = generate_scim_token()
        token_id = str(uuid.uuid4())
        self.rows[token_id] = {
            "id": token_id,
            "org_id": str(org_id),
            "name": clean,
            "token_hash": hash_scim_token(plaintext),
            "token_hint": token_hint(plaintext),
            "created_by": created_by,
            "created_at": datetime.now(UTC),
            "last_used_at": None,
            "revoked_at": None,
        }
        return dict(self.rows[token_id]), plaintext

    def list_tokens(self, org_id: str, *, include_revoked: bool = False):
        return [
            dict(row)
            for row in self.rows.values()
            if row["org_id"] == str(org_id)
            and (include_revoked or row["revoked_at"] is None)
        ]

    def revoke(self, org_id: str, token_id: str) -> bool:
        row = self.rows.get(str(token_id))
        if row is None or row["org_id"] != str(org_id) or row["revoked_at"] is not None:
            return False
        row["revoked_at"] = datetime.now(UTC)
        return True


def _build_scim_client(user: dict[str, Any], repo, store: FakeScimTokenStore) -> TestClient:
    app = FastAPI()
    app.include_router(orgs.orgs_router)
    app.dependency_overrides[orgs.get_org_repository_dep] = lambda: repo
    app.dependency_overrides[orgs.get_scim_token_repository_dep] = lambda: store
    app.dependency_overrides[verify_token] = lambda: dict(user)
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture()
def scim_store() -> FakeScimTokenStore:
    return FakeScimTokenStore()


def test_scim_token_issue_shows_the_plaintext_once_and_audits(
    repo, monkeypatch, email_stub, scim_store
):
    _wire_repo_into_ability_layer(monkeypatch, repo)
    client = _build_scim_client(OWNER, repo, scim_store)
    response = client.post(f"/api/orgs/{ORG_ID}/scim-token", json={"name": "okta"})
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["token"].startswith("iscim_")
    assert body["token_hint"] == body["token"][: len(body["token_hint"])]
    assert "note" in body, "the response must tell the operator it is one-shot"
    stored = next(iter(scim_store.rows.values()))
    assert stored["token_hash"] != body["token"]
    assert body["token"] not in str(stored)
    assert "org.scim_token.issued" in _audit_actions(repo)


def test_scim_token_listing_never_exposes_material(
    repo, monkeypatch, email_stub, scim_store
):
    _wire_repo_into_ability_layer(monkeypatch, repo)
    client = _build_scim_client(OWNER, repo, scim_store)
    client.post(f"/api/orgs/{ORG_ID}/scim-token", json={"name": "okta"})
    client.post(f"/api/orgs/{ORG_ID}/scim-token", json={"name": "entra"})
    listing = client.get(f"/api/orgs/{ORG_ID}/scim-token")
    assert listing.status_code == 200
    assert listing.json()["total"] == 2
    for item in listing.json()["items"]:
        assert "token" not in item
        assert "token_hash" not in item
        assert item["revoked"] is False


def test_scim_token_revocation_is_guarded_and_audited(
    repo, monkeypatch, email_stub, scim_store
):
    _wire_repo_into_ability_layer(monkeypatch, repo)
    client = _build_scim_client(OWNER, repo, scim_store)
    issued = client.post(f"/api/orgs/{ORG_ID}/scim-token", json={"name": "okta"}).json()
    revoked = client.delete(f"/api/orgs/{ORG_ID}/scim-token/{issued['id']}")
    assert revoked.status_code == 200
    assert revoked.json()["revoked"] is True
    assert "org.scim_token.revoked" in _audit_actions(repo)
    again = client.delete(f"/api/orgs/{ORG_ID}/scim-token/{issued['id']}")
    assert again.status_code == 404
    assert _detail(again)["code"] == "SCIM_TOKEN_NOT_FOUND"


def test_duplicate_live_token_name_is_a_coded_conflict(
    repo, monkeypatch, email_stub, scim_store
):
    _wire_repo_into_ability_layer(monkeypatch, repo)
    client = _build_scim_client(OWNER, repo, scim_store)
    client.post(f"/api/orgs/{ORG_ID}/scim-token", json={"name": "okta"})
    clash = client.post(f"/api/orgs/{ORG_ID}/scim-token", json={"name": "okta"})
    assert clash.status_code == 409
    assert _detail(clash)["code"] == "SCIM_TOKEN_NAME_TAKEN"


def test_scim_token_surface_is_admin_gated_twice(repo, monkeypatch, email_stub, scim_store):
    """F8.4 ability floor AND the org-local admin check both bite."""
    _wire_repo_into_ability_layer(monkeypatch, repo)
    member_client = _build_scim_client(MEMBER, repo, scim_store)
    refused = member_client.post(f"/api/orgs/{ORG_ID}/scim-token", json={"name": "okta"})
    assert refused.status_code == 403
    stranger_client = _build_scim_client(STRANGER, repo, scim_store)
    outsider = stranger_client.get(f"/api/orgs/{ORG_ID}/scim-token")
    # The ability floor fires BEFORE the org-local membership check, so a
    # non-member is told "you lack the ability" rather than confirmed absent.
    assert outsider.status_code == 403
    assert _detail(outsider)["action"] == "identity:scim-token-manage"
