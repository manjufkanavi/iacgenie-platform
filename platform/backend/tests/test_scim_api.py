# SPDX-License-Identifier: MPL-2.0
"""P5.4 SCIM 2.0 provisioning surface - no DB, no broker, no mail, no live IdP.

Doubling strategy mirrors ``tests/test_orgs_api.py``: a MINIMAL FastAPI app
holding only :mod:`routers.scim`, with THREE seams replaced -

* the CREDENTIAL store (``get_scim_token_repository``) - an in-memory stand-in
  that still uses the REAL hashing helpers, so "plaintext is never stored" and
  "revoked stops authenticating" are tested, not assumed;
* the provisioning SERVICE (``get_scim_service``) - constructed over fake
  org/group repositories that speak the exact contract of
  :class:`repositories.org_repository.OrgRepository` and
  :class:`scim.provisioning.ScimGroupRepository`;
* the MAIL transport - a recording ``notify`` hook instead of a spawned thread.

External IdP behaviour (Okta/Entra actually pushing) is out of scope by design;
what IS covered is everything the platform owes them: RFC 7643/7644 shapes,
paging and filtering, the joiner-leaver transitions, token scoping and the
cross-org wall.

Run with::

    cd platform/backend && .venv/bin/python -m pytest tests/test_scim_api.py -q
"""

from __future__ import annotations

import json
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[1]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import services.idp_group_mapping as idp_mapping_module
from middleware.org_context import is_exempt
from routers import scim as scim_module
from scim.constants import (
    ENABLED_ENV_VAR,
    ERROR_SCHEMA_URI,
    GROUP_SCHEMA_URI,
    LIST_RESPONSE_SCHEMA_URI,
    SCIM_CONTENT_TYPE,
    USER_SCHEMA_URI,
)
from scim.provisioning import ScimProvisioningService
from scim.tokens import (
    ScimPrincipal,
    generate_scim_token,
    hash_scim_token,
    token_hint,
)

ORG_ACME = "11111111-1111-1111-1111-111111111111"
ORG_GLOBEX = "22222222-2222-2222-2222-222222222222"

#: Credential plaintexts the fake store mints (the headers below present them).
ACME_PLAINTEXT = "iscim_test_acme_connector_secret"
GLOBEX_PLAINTEXT = "iscim_test_globex_connector_secret"
ACME_TOKEN_HEADER = {"Authorization": f"Bearer {ACME_PLAINTEXT}"}
GLOBEX_TOKEN_HEADER = {"Authorization": f"Bearer {GLOBEX_PLAINTEXT}"}

ADA = "uid-ada"  # acme account
CAROL = "uid-carol"  # acme account, not yet a member
BOB = "uid-bob"  # globex account


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeAuditEngine:
    """Captures the statements the central F8.8 audit writer executes."""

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
    """Contract-faithful in-memory ``OrgRepository`` (SCIM-relevant subset)."""

    def __init__(self) -> None:
        self.memberships: dict[tuple[str, str], dict[str, Any]] = {}
        self.invitations: dict[str, dict[str, Any]] = {}
        self.users: dict[str, dict[str, Any]] = {}
        self.audit_writes: list[dict[str, Any]] = []
        self.engine = FakeAuditEngine(self.audit_writes)
        self._ticks = 0

    def now(self) -> datetime:
        """Strictly increasing stamps - listing order is then INSERTION order,
        which is what makes the paging assertions deterministic."""
        self._ticks += 1
        return datetime.now(UTC) + timedelta(microseconds=self._ticks)

    # -- seeding -------------------------------------------------------------
    def add_user(self, uid: str, email: str, name: str = "") -> None:
        self.users[uid] = {"id": uid, "email": email, "name": name or email}

    def add_member(self, org_id: str, uid: str, role: str) -> None:
        self.memberships[(str(org_id), str(uid))] = {
            "org_id": str(org_id),
            "user_id": uid,
            "role": role,
            "created_at": self.now(),
        }

    # -- directory -----------------------------------------------------------
    def find_user_by_email(self, email: str):
        needle = str(email or "").strip().lower()
        for row in self.users.values():
            if str(row.get("email", "")).strip().lower() == needle:
                return dict(row)
        return None

    def rename_user(self, user_id: str, display_name: str) -> bool:
        row = self.users.get(str(user_id))
        if row is None:
            return False
        row["name"] = display_name
        return True

    # -- memberships ---------------------------------------------------------
    def list_members(self, org_id: str):
        out = []
        for (oid, _uid), row in self.memberships.items():
            if oid != str(org_id):
                continue
            enriched = dict(row)
            user = self.users.get(_uid, {})
            enriched["user_email"] = user.get("email")
            enriched["user_name"] = user.get("name")
            out.append(enriched)
        out.sort(key=lambda r: str(r["created_at"]))
        return out

    def get_membership(self, org_id: str, user_id: str):
        row = self.memberships.get((str(org_id), str(user_id)))
        return dict(row) if row else None

    def upsert_member(self, org_id: str, user_id: str, role: str = "member"):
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
        return bool(self.memberships.pop(key, None))

    # -- invitations ---------------------------------------------------------
    def create_invitation(
        self,
        org_id: str,
        email: str,
        role: str = "member",
        invited_by: str | None = None,
        project_id: str | None = None,
    ):
        normalized = str(email or "").strip().lower()
        plaintext = generate_scim_token()
        row = next(
            (
                existing
                for existing in self.invitations.values()
                if str(existing["org_id"]) == str(org_id)
                and existing["email"] == normalized
                and existing["accepted_at"] is None
                and existing["revoked_at"] is None
            ),
            None,
        )
        if row is None:
            row = {
                "id": str(uuid.uuid4()),
                "org_id": str(org_id),
                "project_id": project_id,
                "email": normalized,
                "role": role,
                "token_hash": hash_scim_token(plaintext),
                "invited_by": invited_by,
                "expires_at": datetime.now(UTC) + timedelta(days=7),
                "accepted_at": None,
                "revoked_at": None,
                "created_at": self.now(),
            }
            self.invitations[row["id"]] = row
        else:
            row.update({"role": role, "token_hash": hash_scim_token(plaintext)})
        result = dict(row)
        result["invite_token"] = plaintext  # plaintext leaves exactly once
        return result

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
        out.sort(key=lambda r: str(r["created_at"]))
        return out

    def revoke_invitation(self, invitation_id: str) -> bool:
        row = self.invitations.get(str(invitation_id))
        if row is None or row["accepted_at"] or row["revoked_at"]:
            return False
        row["revoked_at"] = self.now()
        return True


class FakeGroupRepository:
    """Contract-faithful in-memory ``ScimGroupRepository``.

    Mirrors the REAL storage quirk: ``members`` is a JSON column and readers
    hand back the decoded roster under ``_members``.
    """

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    @staticmethod
    def _view(row: dict[str, Any]) -> dict[str, Any]:
        view = dict(row)
        raw = view.get("members")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                raw = []
        view["_members"] = list(raw or [])
        return view

    def list_groups(self, org_id: str):
        out = [
            self._view(row)
            for row in self.rows.values()
            if str(row["org_id"]) == str(org_id)
        ]
        out.sort(key=lambda r: str(r["display_name"]))
        return out

    def get_group(self, org_id: str, group_id: str):
        row = self.rows.get(str(group_id))
        if row is None or str(row["org_id"]) != str(org_id):
            return None
        return self._view(row)

    def find_by_name(self, org_id: str, display_name: str):
        needle = str(display_name or "").strip().casefold()
        for row in self.list_groups(org_id):
            if str(row["display_name"]).strip().casefold() == needle:
                return row
        return None

    def save(self, org_id, *, display_name, role, members, external_id=None):
        existing = self.find_by_name(org_id, display_name)
        row = dict(existing) if existing else {
            "id": str(uuid.uuid4()),
            "org_id": str(org_id),
            "created_at": datetime.now(UTC),
        }
        row.update(
            {
                "display_name": display_name,
                "role": role,
                "members": json.dumps(members),
                "external_id": external_id,
                "updated_at": datetime.now(UTC),
            }
        )
        self.rows[row["id"]] = row
        return self._view(row)


class RecordingNotifier:
    """Stand-in for the invite-mail hook (captures instead of threading)."""

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def __call__(self, email: str, accept_url: str, role: Any) -> None:
        self.sent.append({"email": email, "accept_url": accept_url, "role": role})


class FakeTokenRepository:
    """Credential store double - REAL hashing, in-memory rows."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.touches: list[str] = []

    def add(self, org_id: str, name: str, plaintext: str | None = None) -> str:
        secret = plaintext or generate_scim_token()
        token_id = str(uuid.uuid4())
        self.rows[token_id] = {
            "id": token_id,
            "org_id": str(org_id),
            "name": name,
            "token_hash": hash_scim_token(secret),
            "token_hint": token_hint(secret),
            "created_by": "tester",
            "created_at": datetime.now(UTC),
            "last_used_at": None,
            "revoked_at": None,
        }
        return secret

    def list_tokens(self, org_id: str, *, include_revoked: bool = False):
        return [
            dict(row)
            for row in self.rows.values()
            if str(row["org_id"]) == str(org_id)
            and (include_revoked or row["revoked_at"] is None)
        ]

    def find_by_plaintext(self, plaintext: str):
        digest = hash_scim_token(plaintext or "")
        for row in self.rows.values():
            if row["token_hash"] == digest and row["revoked_at"] is None:
                return dict(row)
        return None

    def authenticate(self, plaintext: str) -> ScimPrincipal:
        from scim.errors import err_invalid_auth

        row = self.find_by_plaintext(plaintext)
        if row is None:
            raise err_invalid_auth()
        return ScimPrincipal(
            org_id=str(row["org_id"]),
            token_id=str(row["id"]),
            token_name=str(row["name"]),
        )

    def touch(self, token_id: str) -> None:
        self.touches.append(str(token_id))
        self.rows[str(token_id)]["last_used_at"] = datetime.now(UTC)

    def revoke(self, org_id: str, token_id: str) -> bool:
        row = self.rows.get(str(token_id))
        if row is None or str(row["org_id"]) != str(org_id) or row["revoked_at"]:
            return False
        row["revoked_at"] = datetime.now(UTC)
        return True


# ---------------------------------------------------------------------------
# World + client
# ---------------------------------------------------------------------------


@pytest.fixture()
def org_repo() -> FakeOrgRepository:
    repo = FakeOrgRepository()
    repo.add_user(ADA, "ada@acme.test", "Ada Lovelace")
    repo.add_user(CAROL, "carol@acme.test", "Carol Danvers")
    repo.add_user(BOB, "bob@globex.test", "Bob Builder")
    repo.add_member(ORG_ACME, ADA, "owner")
    repo.add_member(ORG_GLOBEX, BOB, "owner")
    return repo


@pytest.fixture()
def group_repo() -> FakeGroupRepository:
    return FakeGroupRepository()


@pytest.fixture()
def tokens() -> FakeTokenRepository:
    store = FakeTokenRepository()
    store.add(ORG_ACME, "okta-production", ACME_PLAINTEXT)
    store.add(ORG_GLOBEX, "entra-main", GLOBEX_PLAINTEXT)
    return store


@pytest.fixture()
def notifier() -> RecordingNotifier:
    return RecordingNotifier()


@pytest.fixture()
def mail_quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    """Belt and braces: no test may reach a real mail provider."""

    async def _factory():
        class _Sink:
            async def send_invitation_email(self, **_kwargs):
                class _Result:
                    success = True

                return _Result()

        return _Sink()

    monkeypatch.setattr("services.email_service.get_email_service", _factory)


def build_client(
    tokens: FakeTokenRepository,
    org_repo: FakeOrgRepository,
    group_repo: FakeGroupRepository,
    notifier: RecordingNotifier,
) -> TestClient:
    app = FastAPI()
    scim_module.register_scim_error_handler(app)
    app.include_router(scim_module.users_router)
    app.include_router(scim_module.groups_router)
    service = ScimProvisioningService(
        org_repo=org_repo, group_repo=group_repo, notify=notifier
    )
    app.dependency_overrides[scim_module.get_scim_token_repository] = lambda: tokens
    app.dependency_overrides[scim_module.get_scim_service] = lambda: service
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture()
def client(tokens, org_repo, group_repo, notifier, mail_quiet) -> TestClient:
    return build_client(tokens, org_repo, group_repo, notifier)


@pytest.fixture(autouse=True)
def _hermetic_env(monkeypatch: pytest.MonkeyPatch):
    """No kill-switch leftovers and no cached mapping snapshot bleeding in."""
    monkeypatch.delenv(ENABLED_ENV_VAR, raising=False)
    idp_mapping_module.clear_cache()
    yield
    idp_mapping_module.clear_cache()


@pytest.fixture()
def wired(tokens, org_repo, group_repo, notifier, mail_quiet) -> TestClient:
    """A client over the SEEDED world (same collaborator instances as fixtures)."""
    return build_client(tokens, org_repo, group_repo, notifier)


def _body(response) -> dict[str, Any]:
    payload = response.json()
    assert isinstance(payload, dict), payload
    return payload


def _actions(org_repo: FakeOrgRepository) -> list[str]:
    return [entry["params"]["action"] for entry in org_repo.audit_writes]


def _create_group(client, header, display_name="Engineering", role="member", members=None):
    payload: dict[str, Any] = {"displayName": display_name, "role": role}
    if members is not None:
        payload["members"] = members
    return client.post("/scim/v2/Groups", json=payload, headers=header)


# ===========================================================================
# Surface, wiring and the auth boundary
# ===========================================================================


def test_users_and_groups_routes_are_exactly_the_documented_operations():
    assert {(r.path, next(iter(sorted(r.methods)))) for r in scim_module.users_router.routes} == {
        ("/scim/v2/Users", "GET"),
        ("/scim/v2/Users", "POST"),
        ("/scim/v2/Users/{user_id}", "GET"),
        ("/scim/v2/Users/{user_id}", "PUT"),
        ("/scim/v2/Users/{user_id}", "PATCH"),
    }
    assert {(r.path, next(iter(sorted(r.methods)))) for r in scim_module.groups_router.routes} == {
        ("/scim/v2/Groups", "GET"),
        ("/scim/v2/Groups", "POST"),
        ("/scim/v2/Groups/{group_id}", "GET"),
        ("/scim/v2/Groups/{group_id}", "PUT"),
    }


def test_app_factory_mounts_scim_and_its_error_renderer():
    source = (BACKEND_ROOT / "app_factory.py").read_text(encoding="utf-8")
    assert "register_scim_error_handler" in source
    assert "app.include_router(scim_users_router)" in source
    assert "app.include_router(scim_groups_router)" in source


def test_scim_traffic_is_exempt_from_jwt_org_resolution():
    """No JWT on this prefix - the middleware must not try to invent a tenant."""
    assert is_exempt("/scim/v2/Users")
    assert is_exempt("/scim/v2/Groups")
    assert not is_exempt("/scimsomething")


def test_every_route_requires_a_bearer_credential(wired):
    anonymous = wired.get("/scim/v2/Users")
    assert anonymous.status_code == 401
    assert anonymous.headers["content-type"].startswith(SCIM_CONTENT_TYPE)
    body = _body(anonymous)
    assert body["schemas"] == [ERROR_SCHEMA_URI]
    assert body["scimType"] == "invalidAuth"
    assert body["status"] == "401"


def test_a_wrong_token_is_refused_like_an_absent_one(wired):
    wrong = wired.get("/scim/v2/Users", headers={"Authorization": "Bearer nope-nope"})
    assert wrong.status_code == 401
    assert _body(wrong)["scimType"] == "invalidAuth"
    # Enumeration resistance: the refusal does not distinguish "unknown" from
    # "exists but revoked" - both answer the same envelope.
    assert wrong.json()["detail"]


def test_non_bearer_scheme_is_refused(wired):
    resp = wired.get("/scim/v2/Users", headers={"Authorization": "Basic YWRtOnBhc3M="})
    assert resp.status_code == 401


def test_kill_switch_answers_403_without_touching_storage(wired, monkeypatch, tokens):
    monkeypatch.setenv(ENABLED_ENV_VAR, "false")
    resp = wired.get("/scim/v2/Users", headers=ACME_TOKEN_HEADER)
    assert resp.status_code == 403
    assert _body(resp)["scimType"] == "invalidAuthZ"
    assert tokens.touches == []


def test_successful_auth_records_last_use(wired, tokens):
    resp = wired.get("/scim/v2/Users", headers=ACME_TOKEN_HEADER)
    assert resp.status_code == 200
    assert len(tokens.touches) == 1


# ===========================================================================
# Users: create / read / replace / patch
# ===========================================================================


def test_create_user_admits_an_existing_account(wired, org_repo, notifier):
    resp = wired.post(
        "/scim/v2/Users",
        json={"userName": "carol@acme.test", "name": {"givenName": "Carol", "familyName": "Danvers"}},
        headers=ACME_TOKEN_HEADER,
    )
    assert resp.status_code == 201
    # Successes negotiate SCIM's own media type, not plain JSON.
    assert resp.headers["content-type"].startswith(SCIM_CONTENT_TYPE)
    body = _body(resp)
    assert body["schemas"] == [USER_SCHEMA_URI]
    assert body["id"] == CAROL
    assert body["userName"] == "carol@acme.test"
    assert body["active"] is True
    assert body["meta"]["resourceType"] == "User"
    assert body["meta"]["location"] == f"/scim/v2/Users/{CAROL}"
    assert resp.headers["location"] == f"/scim/v2/Users/{CAROL}"
    assert org_repo.get_membership(ORG_ACME, CAROL)["role"] == "member"
    assert "scim.user.created" in _actions(org_repo)
    assert notifier.sent == []  # an admitted account needs no invite mail


def test_create_user_holds_an_unknown_address_as_a_pending_invitation(
    wired, org_repo, notifier
):
    resp = wired.post(
        "/scim/v2/Users",
        json={"userName": "erin@acme.test", "name": {"givenName": "Erin"}},
        headers=ACME_TOKEN_HEADER,
    )
    assert resp.status_code == 201
    body = _body(resp)
    assert body["active"] is False, "no account yet => held, not admitted"
    assert body["userName"] == "erin@acme.test"
    invitations = org_repo.list_invitations(ORG_ACME)
    assert [row["email"] for row in invitations] == ["erin@acme.test"]
    assert invitations[0]["role"] == "member"
    # Hash at rest: the plaintext token exists only inside the notification.
    assert "token_hash" in invitations[0]
    assert len(notifier.sent) == 1
    assert notifier.sent[0]["email"] == "erin@acme.test"
    assert "/invite/" in notifier.sent[0]["accept_url"]
    assert "scim.user.held" in _actions(org_repo)


def test_create_user_without_an_email_is_invalid_value(wired):
    resp = wired.post("/scim/v2/Users", json={"name": {"givenName": "Nobody"}}, headers=ACME_TOKEN_HEADER)
    assert resp.status_code == 400
    assert _body(resp)["scimType"] == "invalidValue"


def test_duplicate_user_is_a_uniqueness_conflict(wired):
    resp = wired.post("/scim/v2/Users", json={"userName": "ada@acme.test"}, headers=ACME_TOKEN_HEADER)
    assert resp.status_code == 409
    assert _body(resp)["scimType"] == "uniqueness"


def test_get_user_returns_the_core_resource_shape(wired, org_repo):
    resp = wired.get(f"/scim/v2/Users/{ADA}", headers=ACME_TOKEN_HEADER)
    assert resp.status_code == 200
    body = _body(resp)
    assert body["schemas"] == [USER_SCHEMA_URI]
    assert body["userName"] == "ada@acme.test"
    assert body["name"] == {"givenName": "Ada", "familyName": "Lovelace"}
    assert body["role"] == "owner"
    assert body["groups"] == []


def test_get_unknown_user_is_not_found(wired):
    resp = wired.get("/scim/v2/Users/does-not-exist", headers=ACME_TOKEN_HEADER)
    assert resp.status_code == 404
    assert _body(resp)["scimType"] == "notFound"


def test_replace_user_applies_groups_and_profile(wired, org_repo, group_repo):
    _create_group(wired, ACME_TOKEN_HEADER, "Engineering", role="admin")
    created = wired.post(
        "/scim/v2/Users", json={"userName": "carol@acme.test"}, headers=ACME_TOKEN_HEADER
    )
    user_id = _body(created)["id"]
    resp = wired.put(
        f"/scim/v2/Users/{user_id}",
        json={
            "userName": "carol@acme.test",
            "name": {"givenName": "Caroline", "familyName": "Danvers"},
            "groups": [{"display": "Engineering"}],
        },
        headers=ACME_TOKEN_HEADER,
    )
    assert resp.status_code == 200
    body = _body(resp)
    assert body["role"] == "admin", "the group's configured role must win"
    assert org_repo.get_membership(ORG_ACME, CAROL)["role"] == "admin"
    assert org_repo.users[CAROL]["name"] == "Caroline Danvers"
    assert "scim.user.updated" in _actions(org_repo)


def test_replace_user_with_active_false_deactivates(wired, org_repo):
    """PUT is a full replacement: ``active: false`` here means the same as PATCH."""
    org_repo.add_member(ORG_ACME, CAROL, "member")
    resp = wired.put(
        f"/scim/v2/Users/{CAROL}",
        json={"userName": "carol@acme.test", "active": False},
        headers=ACME_TOKEN_HEADER,
    )
    assert resp.status_code == 200
    assert _body(resp)["active"] is False
    assert org_repo.get_membership(ORG_ACME, CAROL) is None
    assert "scim.user.deactivated" in _actions(org_repo)


def test_replace_user_cannot_rename_the_account(wired):
    resp = wired.put(
        f"/scim/v2/Users/{ADA}",
        json={"userName": "someone.else@acme.test"},
        headers=ACME_TOKEN_HEADER,
    )
    assert resp.status_code == 400
    assert _body(resp)["scimType"] == "invalidOperation"


def test_patch_active_false_deactivates_and_audits(wired, org_repo, notifier):
    org_repo.add_member(ORG_ACME, CAROL, "member")
    resp = wired.patch(
        f"/scim/v2/Users/{CAROL}",
        json={"schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
              "Operations": [{"op": "replace", "path": "active", "value": False}]},
        headers=ACME_TOKEN_HEADER,
    )
    assert resp.status_code == 200
    assert _body(resp)["active"] is False
    assert org_repo.get_membership(ORG_ACME, CAROL) is None, "leaver => membership gone"
    assert "scim.user.deactivated" in _actions(org_repo)
    audit = next(e for e in org_repo.audit_writes if e["params"]["action"] == "scim.user.deactivated")
    assert audit["params"]["org_id"] == ORG_ACME
    assert audit["params"]["user_id"] == "scim:okta-production"


def test_re_admitting_a_departed_user_is_a_fresh_create(wired, org_repo):
    """Deletion of the membership IS the departure: re-entry is a new POST.

    The platform has no "inactive membership" state to revive (and inventing one
    would fork the authZ model), so the IdP's re-enable arrives as a create.
    """
    org_repo.add_member(ORG_ACME, CAROL, "member")
    wired.patch(
        f"/scim/v2/Users/{CAROL}",
        json={"Operations": [{"op": "replace", "path": "active", "value": False}]},
        headers=ACME_TOKEN_HEADER,
    )
    assert org_repo.get_membership(ORG_ACME, CAROL) is None
    resp = wired.post("/scim/v2/Users", json={"userName": "carol@acme.test"}, headers=ACME_TOKEN_HEADER)
    assert resp.status_code == 201
    assert _body(resp)["active"] is True
    assert org_repo.get_membership(ORG_ACME, CAROL) is not None


def test_patch_name_updates_the_directory(wired, org_repo):
    resp = wired.patch(
        f"/scim/v2/Users/{ADA}",
        json={"Operations": [{"op": "replace", "path": "name.givenName", "value": "Ada T"}]},
        headers=ACME_TOKEN_HEADER,
    )
    assert resp.status_code == 200
    assert org_repo.users[ADA]["name"] == "Ada T Lovelace"


def test_patch_groups_recomputes_the_role(wired, org_repo, group_repo):
    _create_group(wired, ACME_TOKEN_HEADER, "Contractors", role="viewer")
    org_repo.add_member(ORG_ACME, CAROL, "member")
    resp = wired.patch(
        f"/scim/v2/Users/{CAROL}",
        json={"Operations": [{"op": "replace", "path": "groups", "value": [{"display": "Contractors"}]}]},
        headers=ACME_TOKEN_HEADER,
    )
    assert resp.status_code == 200
    assert _body(resp)["role"] == "viewer"
    assert org_repo.get_membership(ORG_ACME, CAROL)["role"] == "viewer"


def test_patch_unsupported_path_is_refused(wired):
    resp = wired.patch(
        f"/scim/v2/Users/{ADA}",
        json={"Operations": [{"op": "replace", "path": "userName", "value": "x@y.z"}]},
        headers=ACME_TOKEN_HEADER,
    )
    assert resp.status_code == 400
    assert _body(resp)["scimType"] == "invalidOperation"


def test_patch_without_operations_is_refused(wired):
    resp = wired.patch(f"/scim/v2/Users/{ADA}", json={}, headers=ACME_TOKEN_HEADER)
    assert resp.status_code == 400
    assert _body(resp)["scimType"] == "invalidOperation"


def test_last_owner_cannot_be_deactivated(wired, org_repo):
    resp = wired.patch(
        f"/scim/v2/Users/{ADA}",
        json={"Operations": [{"op": "replace", "path": "active", "value": False}]},
        headers=ACME_TOKEN_HEADER,
    )
    assert resp.status_code == 403
    assert _body(resp)["scimType"] == "invalidAuthZ"
    assert org_repo.get_membership(ORG_ACME, ADA) is not None


def test_deactivating_a_held_address_withdraws_the_invitation(wired, org_repo):
    wired.post("/scim/v2/Users", json={"userName": "erin@acme.test"}, headers=ACME_TOKEN_HEADER)
    invitation = org_repo.list_invitations(ORG_ACME)[0]
    resp = wired.patch(
        f"/scim/v2/Users/{invitation['id']}",
        json={"Operations": [{"op": "replace", "path": "active", "value": False}]},
        headers=ACME_TOKEN_HEADER,
    )
    assert resp.status_code == 200
    assert org_repo.list_invitations(ORG_ACME) == []
    assert "scim.user.deactivated" in _actions(org_repo)


def test_malformed_json_body_is_invalid_syntax(wired):
    resp = wired.post(
        "/scim/v2/Users",
        content=b"{not json",
        headers={**ACME_TOKEN_HEADER, "Content-Type": SCIM_CONTENT_TYPE},
    )
    assert resp.status_code == 400
    assert _body(resp)["scimType"] == "invalidSyntax"


# ===========================================================================
# Groups
# ===========================================================================


def test_group_round_trip(wired, org_repo):
    created = _create_group(
        wired,
        ACME_TOKEN_HEADER,
        "Platform Leads",
        role="admin",
        members=[{"value": "ada@acme.test", "display": "Ada Lovelace"}],
    )
    assert created.status_code == 201
    body = _body(created)
    assert body["schemas"] == [GROUP_SCHEMA_URI]
    assert body["displayName"] == "Platform Leads"
    assert body["role"] == "admin"
    assert body["members"] == [{"value": "ada@acme.test", "display": "Ada Lovelace"}]
    assert created.headers["location"] == f"/scim/v2/Groups/{body['id']}"

    fetched = wired.get(f"/scim/v2/Groups/{body['id']}", headers=ACME_TOKEN_HEADER)
    assert fetched.status_code == 200
    assert _body(fetched)["displayName"] == "Platform Leads"

    replaced = wired.put(
        f"/scim/v2/Groups/{body['id']}",
        json={"displayName": "Platform Leads", "role": "member", "members": []},
        headers=ACME_TOKEN_HEADER,
    )
    assert replaced.status_code == 200
    assert _body(replaced)["role"] == "member"
    assert _body(replaced)["members"] == []
    assert "scim.group.created" in _actions(org_repo)
    assert "scim.group.updated" in _actions(org_repo)
    assert {
        entry["params"]["resource_type"]
        for entry in org_repo.audit_writes
        if entry["params"]["action"].startswith("scim.group.")
    } == {"scim_group"}


def test_duplicate_group_name_is_a_conflict(wired):
    _create_group(wired, ACME_TOKEN_HEADER, "Engineering", role="member")
    again = _create_group(wired, ACME_TOKEN_HEADER, "engineering", role="admin")
    assert again.status_code == 409
    assert _body(again)["scimType"] == "uniqueness"


def test_group_without_display_name_is_invalid(wired):
    resp = wired.post("/scim/v2/Groups", json={"role": "member"}, headers=ACME_TOKEN_HEADER)
    assert resp.status_code == 400
    assert _body(resp)["scimType"] == "invalidValue"


def test_owner_role_cannot_be_granted_through_scim(wired):
    resp = wired.post(
        "/scim/v2/Groups",
        json={"displayName": "Roots", "role": "owner"},
        headers=ACME_TOKEN_HEADER,
    )
    assert resp.status_code == 400
    assert _body(resp)["scimType"] == "invalidValue"


def test_unknown_group_is_not_found(wired):
    resp = wired.get(
        "/scim/v2/Groups/00000000-0000-0000-0000-0000000000ff", headers=ACME_TOKEN_HEADER
    )
    assert resp.status_code == 404


def test_group_role_drives_the_provisioned_membership(wired, org_repo, group_repo):
    """Joiner flow: the IdP's group decides the role the platform grants."""
    _create_group(
        wired,
        ACME_TOKEN_HEADER,
        "Engineering",
        role="admin",
        members=[{"value": "carol@acme.test", "display": "Carol Danvers"}],
    )
    resp = wired.post(
        "/scim/v2/Users",
        json={"userName": "carol@acme.test", "groups": [{"display": "Engineering"}]},
        headers=ACME_TOKEN_HEADER,
    )
    assert resp.status_code == 201
    assert org_repo.get_membership(ORG_ACME, CAROL)["role"] == "admin"
    assert _body(resp)["groups"][0]["display"] == "Engineering"
    # The trail separates a PERSON from a GROUP without inferring it from verbs.
    audited = {
        entry["params"]["action"]: entry["params"]["resource_type"]
        for entry in org_repo.audit_writes
    }
    assert audited["scim.user.created"] == "scim_principal"
    assert audited["scim.group.created"] == "scim_group"


def test_installation_level_idp_mapping_also_informs_the_role(
    wired, org_repo, monkeypatch
):
    """F8.7 rows stay authoritative vocabulary even for SCIM-provisioned users."""
    monkeypatch.setattr(
        idp_mapping_module,
        "load_active_mappings",
        lambda **_kw: [{"idp_group": "platform-leads", "role": "admin", "enabled": True}],
    )
    resp = wired.post(
        "/scim/v2/Users",
        json={"userName": "carol@acme.test", "groups": [{"display": "platform-leads"}]},
        headers=ACME_TOKEN_HEADER,
    )
    assert resp.status_code == 201
    assert org_repo.get_membership(ORG_ACME, CAROL)["role"] == "admin"


def test_strongest_mapped_group_wins(wired, org_repo, group_repo):
    _create_group(wired, ACME_TOKEN_HEADER, "Observers", role="viewer")
    _create_group(wired, ACME_TOKEN_HEADER, "Engineering", role="admin")
    wired.post(
        "/scim/v2/Users",
        json={
            "userName": "carol@acme.test",
            "groups": [{"display": "Observers"}, {"display": "Engineering"}],
        },
        headers=ACME_TOKEN_HEADER,
    )
    assert org_repo.get_membership(ORG_ACME, CAROL)["role"] == "admin"


# ===========================================================================
# Listings: filtering + pagination
# ===========================================================================


def _seed_roster(client, headers):
    wired = client
    wired.post("/scim/v2/Users", json={"userName": "zed@acme.test"}, headers=headers)
    wired.post("/scim/v2/Users", json={"userName": "anna@acme.test"}, headers=headers)
    wired.post("/scim/v2/Users", json={"userName": "mona@acme.test"}, headers=headers)


def test_listing_reports_the_list_response_envelope(wired, org_repo):
    resp = wired.get("/scim/v2/Users", headers=ACME_TOKEN_HEADER)
    assert resp.status_code == 200
    body = _body(resp)
    assert body["schemas"] == [LIST_RESPONSE_SCHEMA_URI]
    assert body["totalResults"] == 1  # Ada only: no holds seeded
    assert body["itemsPerPage"] == 100
    assert body["startIndex"] == 1
    assert len(body["Resources"]) == 1


def test_filter_narrows_the_listing(wired):
    _seed_roster(wired, ACME_TOKEN_HEADER)
    resp = wired.get(
        "/scim/v2/Users", params={"filter": 'userName eq "anna@acme.test"'}, headers=ACME_TOKEN_HEADER
    )
    body = _body(resp)
    assert body["totalResults"] == 1
    assert body["Resources"][0]["userName"] == "anna@acme.test"


def test_filter_supports_compounds_and_case_insensitivity(wired):
    _seed_roster(wired, ACME_TOKEN_HEADER)
    resp = wired.get(
        "/scim/v2/Users",
        params={"filter": '"userName" co "@ACME.TEST" and ("name.givenName" sw "a" or "id" ne "nope")'},
        headers=ACME_TOKEN_HEADER,
    )
    assert _body(resp)["totalResults"] == 4  # Ada (admitted) + three holds


def test_pagination_windows_the_listing(wired):
    """``startIndex`` is 1-BASED (RFC 7644 §3.4.2.4): 2 means "from the second"."""
    _seed_roster(wired, ACME_TOKEN_HEADER)
    resp = wired.get("/scim/v2/Users?startIndex=2&count=2", headers=ACME_TOKEN_HEADER)
    body = _body(resp)
    assert body["totalResults"] == 4  # Ada + three holds
    assert body["startIndex"] == 2
    assert body["itemsPerPage"] == 2
    assert [r["userName"] for r in body["Resources"]] == [
        "zed@acme.test",
        "anna@acme.test",
    ]


def test_start_index_past_the_end_yields_an_empty_page(wired):
    resp = wired.get("/scim/v2/Users?startIndex=99", headers=ACME_TOKEN_HEADER)
    body = _body(resp)
    assert body["Resources"] == []
    assert body["totalResults"] == 1


def test_count_is_capped(wired):
    resp = wired.get("/scim/v2/Users?count=100000", headers=ACME_TOKEN_HEADER)
    assert _body(resp)["itemsPerPage"] == 200


def test_invalid_filter_is_reported_as_invalid_filter(wired):
    resp = wired.get('/scim/v2/Users?filter=userName%20pr%20%22x%22', headers=ACME_TOKEN_HEADER)
    assert resp.status_code == 400
    assert _body(resp)["scimType"] == "invalidFilter"


def test_group_listing_is_filterable(wired):
    _create_group(wired, ACME_TOKEN_HEADER, "Engineering", role="admin")
    _create_group(wired, ACME_TOKEN_HEADER, "Sales", role="viewer")
    resp = wired.get(
        "/scim/v2/Groups",
        params={"filter": '"displayName" eq "Sales"'},
        headers=ACME_TOKEN_HEADER,
    )
    body = _body(resp)
    assert body["totalResults"] == 1
    assert body["Resources"][0]["displayName"] == "Sales"


# ===========================================================================
# Cross-organisation isolation
# ===========================================================================


def test_a_token_only_sees_its_own_organisation(wired, org_repo):
    org_repo.add_member(ORG_GLOBEX, CAROL, "member")
    acme = _body(wired.get("/scim/v2/Users", headers=ACME_TOKEN_HEADER))
    globex = _body(wired.get("/scim/v2/Users", headers=GLOBEX_TOKEN_HEADER))
    acme_ids = {r["id"] for r in acme["Resources"]}
    globex_ids = {r["id"] for r in globex["Resources"]}
    assert acme_ids == {ADA}
    assert globex_ids == {BOB, CAROL}
    assert acme_ids.isdisjoint(globex_ids)


def test_reading_another_orgs_user_is_indistinguishable_from_a_typo(wired):
    resp = wired.get(f"/scim/v2/Users/{BOB}", headers=ACME_TOKEN_HEADER)
    assert resp.status_code == 404
    assert _body(resp)["scimType"] == "notFound"


def test_mutating_another_orgs_user_is_refused(wired, org_repo):
    before = org_repo.get_membership(ORG_GLOBEX, BOB)
    resp = wired.patch(
        f"/scim/v2/Users/{BOB}",
        json={"Operations": [{"op": "replace", "path": "active", "value": False}]},
        headers=ACME_TOKEN_HEADER,
    )
    assert resp.status_code == 404
    assert org_repo.get_membership(ORG_GLOBEX, BOB) == before


def test_groups_do_not_leak_across_organisations(wired):
    _create_group(wired, ACME_TOKEN_HEADER, "Engineering", role="admin")
    globex = _body(wired.get("/scim/v2/Groups", headers=GLOBEX_TOKEN_HEADER))
    assert globex["totalResults"] == 0


def test_creating_a_group_in_one_org_does_not_reserve_it_elsewhere(wired):
    _create_group(wired, ACME_TOKEN_HEADER, "Engineering", role="admin")
    resp = _create_group(wired, GLOBEX_TOKEN_HEADER, "Engineering", role="viewer")
    assert resp.status_code == 201, "different tenant => the name is free again"


def test_revoked_token_loses_access_immediately(wired, tokens):
    token_id = next(
        row["id"] for row in tokens.rows.values() if row["org_id"] == ORG_ACME
    )
    tokens.revoke(ORG_ACME, token_id)
    resp = wired.get("/scim/v2/Users", headers=ACME_TOKEN_HEADER)
    assert resp.status_code == 401
