# SPDX-License-Identifier: MPL-2.0
"""F8.4 ability map + enforcement tests - policy AND plumbing.

Three layers are pinned here, because a bug in any one of them leaks privilege:

1. THE VOCABULARY BRIDGE, in BOTH directions. ``services/permissions.py`` must
   agree with ``config/roles.py`` (backend) and with
   ``platform/frontend/constants/roles.ts`` (canonical owner/admin/member/viewer).
   A one-directional mapping silently promotes or demotes whoever crosses it, so
   every authoritative role is asserted as a ROUND TRIP.
2. THE POLICY MATRIX - role x action x override x environment. Includes the
   platform-admin bypass (the isolation suite depends on it) and the destructive
   registry, including an explicit census of the actions that deliberately sit
   below the admin floor so a deviation cannot multiply unnoticed.
3. THE ENFORCEMENT SURFACE - ``GET /api/abilities/me`` and ``require_ability``
   driven through ``TestClient`` with ``verify_token`` patched, asserting the
   403 envelope and that the refusal happens BEFORE the handler runs.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_permissions.py -q
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import config.roles as backend_roles
import services.permissions as perms
from middleware.auth_middleware import verify_token
from routers.abilities import require_ability, resolve_environment
from services.permissions import (
    CANONICAL_TO_BACKEND,
    DESTRUCTIVE_ACTIONS,
    InsufficientPermission,
)

# ---------------------------------------------------------------------------
# Cast of characters (one per rung of the ladder, in every spelling we meet)
# ---------------------------------------------------------------------------

VIEWER = {"uid": "u-viewer", "email": "viewer@example.com", "role": "viewer"}
MEMBER = {"uid": "u-member", "email": "member@example.com", "role": "member"}
LEGACY_USER = {"uid": "u-legacy", "email": "legacy@example.com", "role": "user"}
PROJECT_ADMIN = {"uid": "u-padmin", "email": "padmin@example.com", "role": "project-admin"}
LEGACY_ADMIN = {"uid": "u-ladmin", "email": "ladmin@example.com", "role": "admin"}
PLATFORM_ADMIN = {
    "uid": "u-root",
    "email": "root@example.com",
    "role": "platform-admin",
    "realm_roles": ["platform-admin"],
}
REALM_OPERATOR = {"uid": "u-realm", "email": "realm@example.com", "role": "member",
                  "realm_roles": ["platform-admin"]}
UNKNOWN = {"uid": "u-odd", "email": "odd@example.com", "role": "incident-responder"}

PROJECT = "proj-42"
ORG = "org-alpha"


# ---------------------------------------------------------------------------
# Doubles for the tenancy layer
# ---------------------------------------------------------------------------


class FakeOrgRepository:
    """Minimal stand-in for ``repositories.OrgRepository``.

    Speaks only the three methods the resolver touches; anything else raises so
    a growing resolver fails LOUDLY here instead of passing vacuously.
    """

    def __init__(
        self,
        *,
        overrides: list[dict[str, Any]] | None = None,
        membership: dict[str, Any] | None = None,
        explode: bool = False,
    ) -> None:
        self._overrides = overrides or []
        self._membership = membership
        self.explode = explode
        self.calls: list[str] = []

    def _boom(self) -> None:
        if self.explode:
            raise RuntimeError("tenancy schema missing")

    def list_user_overrides(self, user_id: str) -> list[dict[str, Any]]:
        self.calls.append("overrides")
        self._boom()
        return [dict(row) for row in self._overrides]

    def get_membership(self, org_id: str, user_id: str) -> dict[str, Any] | None:
        self.calls.append("membership")
        self._boom()
        return dict(self._membership) if self._membership else None

    def __getattr__(self, item: str) -> Any:
        raise AttributeError(f"FakeOrgRepository has no {item!r}")


@pytest.fixture(autouse=True)
def _offline_tenancy(monkeypatch: pytest.MonkeyPatch):
    """No test may touch a real database.

    The resolver is best-effort BY DESIGN, which in a unit run means "queries a
    schema that is not here". Swapping the repository for an empty fake keeps
    the suite hermetic and the log quiet; tests that care about overrides pass
    their own ``repository=`` and are unaffected.
    """
    perms.reset_lookups()
    monkeypatch.setattr(
        perms, "_repository", lambda injected=None: injected if injected is not None else FakeOrgRepository()
    )
    yield
    perms.reset_lookups()


# ===========================================================================
# 1. Vocabulary bridge - BOTH directions
# ===========================================================================


def test_backend_hierarchy_translates_to_the_frontend_canonical_set() -> None:
    assert perms.to_canonical_role("platform-admin") == "owner"
    assert perms.to_canonical_role("project-admin") == "admin"
    assert perms.to_canonical_role("member") == "member"


def test_backend_legacy_quartet_translates_through_config_roles_semantics() -> None:
    # config.ROLE_MAP is the authority: admin=>platform-admin, developer=>project-admin,
    # reviewer/user=>member. The bridge must not invent a private interpretation.
    assert perms.to_canonical_role("admin") == perms.to_canonical_role(
        backend_roles.ROLE_MAP["admin"]
    )
    assert perms.to_canonical_role("developer") == perms.to_canonical_role(
        backend_roles.ROLE_MAP["developer"]
    )
    assert perms.to_canonical_role("reviewer") == perms.to_canonical_role(
        backend_roles.ROLE_MAP["reviewer"]
    )
    assert perms.to_canonical_role("user") == perms.to_canonical_role(
        backend_roles.ROLE_MAP["user"]
    )
    assert (perms.to_canonical_role("admin"), perms.to_canonical_role("developer")) == (
        "owner",
        "admin",
    )


def test_canonical_roles_translate_back_into_the_backend_vocabulary() -> None:
    assert perms.to_backend_role("owner") == "platform-admin"
    assert perms.to_backend_role("admin") == "project-admin"
    assert perms.to_backend_role("member") == "member"
    assert perms.to_backend_role("viewer") == "viewer"


@pytest.mark.parametrize("role", ["platform-admin", "project-admin", "member"])
def test_bridge_round_trips_every_authoritative_backend_role(role: str) -> None:
    assert perms.to_backend_role(perms.to_canonical_role(role)) == role


@pytest.mark.parametrize("role", ["owner", "admin", "member", "viewer"])
def test_bridge_round_trips_every_canonical_role(role: str) -> None:
    assert perms.to_canonical_role(perms.to_backend_role(role)) == role


def test_canonical_vocabulary_matches_the_frontend_module_exactly() -> None:
    """The FE list is copied here verbatim - drift in either direction is a bug."""
    frontend_values = ["owner", "admin", "member", "viewer"]  # constants/roles.ts ROLE_VALUES
    assert list(perms.CANONICAL_ROLE_LADDER) == list(reversed(frontend_values))
    assert set(CANONICAL_TO_BACKEND) == set(frontend_values)


@pytest.mark.parametrize(
    "spelling,expected",
    [
        ("Platform Admin", "owner"),
        ("PLATFORMADMIN", "owner"),
        ("site-admin", "owner"),
        ("Administrator", "admin"),
        ("editor", "member"),
        ("reader", "viewer"),
        ("Guest", "viewer"),
    ],
)
def test_spelling_tolerance(spelling: str, expected: str) -> None:
    assert perms.to_canonical_role(spelling) == expected


@pytest.mark.parametrize("raw", [None, "", "wizard", 42, {"role": "admin"}])
def test_unknown_spellings_degrade_to_member_like_the_frontend(raw: Any) -> None:
    # constants/roles.ts falls back to 'member'; so do we - one agreement, or
    # the two halves of the platform disagree about what an odd badge means.
    assert perms.to_canonical_role(raw) == "member"


def test_rank_orders_the_ladder_least_privileged_first() -> None:
    assert perms.role_rank("viewer") < perms.role_rank("member") < perms.role_rank("admin") < perms.role_rank("owner")
    assert perms.is_admin_role("project-admin") is True
    assert perms.is_admin_role("admin") is True  # legacy admin == platform-admin
    assert perms.is_admin_role("member") is False
    assert perms.is_admin_role("viewer") is False


# ===========================================================================
# 2. Effective-role precedence: override > membership > token
# ===========================================================================


def test_project_override_beats_membership_and_token() -> None:
    repo = FakeOrgRepository(
        overrides=[{"project_id": PROJECT, "role": "project-admin"}],
        membership={"org_id": ORG, "user_id": MEMBER["uid"], "role": "member"},
    )
    evidence = perms.resolve_effective_role(MEMBER, project_id=PROJECT, org_id=ORG, repository=repo)
    assert evidence.role == "admin"
    assert evidence.source == perms.SOURCE_OVERRIDE
    assert evidence.overrides == ({"project_id": PROJECT, "role": "project-admin"},)


def test_membership_beats_the_token_role() -> None:
    repo = FakeOrgRepository(membership={"org_id": ORG, "user_id": MEMBER["uid"], "role": "project-admin"})
    evidence = perms.resolve_effective_role(VIEWER, project_id=PROJECT, org_id=ORG, repository=repo)
    assert evidence.role == "admin"
    assert evidence.source == perms.SOURCE_MEMBERSHIP


def test_token_role_is_the_last_resort() -> None:
    evidence = perms.resolve_effective_role(
        PROJECT_ADMIN, project_id=PROJECT, org_id=ORG, repository=FakeOrgRepository()
    )
    assert evidence.role == "admin"
    assert evidence.source == perms.SOURCE_JWT
    assert evidence.presented == "project-admin"


def test_an_override_on_ANOTHER_project_does_not_promote_here() -> None:
    repo = FakeOrgRepository(overrides=[{"project_id": "somewhere-else", "role": "platform-admin"}])
    evidence = perms.resolve_effective_role(MEMBER, project_id=PROJECT, org_id=ORG, repository=repo)
    assert evidence.role == "member"
    assert evidence.source == perms.SOURCE_JWT


def test_broken_tenancy_layer_degrades_to_the_token_role_never_to_a_crash() -> None:
    repo = FakeOrgRepository(explode=True)
    evidence = perms.resolve_effective_role(PLATFORM_ADMIN, project_id=PROJECT, org_id=ORG, repository=repo)
    assert evidence.role == "owner"
    assert evidence.source == perms.SOURCE_JWT


def test_failed_lookups_switch_off_and_reset_rearms_them() -> None:
    repo = FakeOrgRepository(explode=True)
    perms.resolve_effective_role(MEMBER, project_id=PROJECT, org_id=ORG, repository=repo)
    calls_after_failure = len(repo.calls)

    second = FakeOrgRepository()
    perms._mark_lookup_unavailable("test")
    evidence = perms.resolve_effective_role(MEMBER, project_id=PROJECT, org_id=ORG, repository=second)
    assert evidence.source == perms.SOURCE_JWT
    assert len(repo.calls) == calls_after_failure  # no further probing of the broken repo

    perms.reset_lookups()
    assert perms._lookups_disabled() is False


def test_anonymous_caller_has_no_identity_but_still_gets_a_safe_answer() -> None:
    evidence = perms.resolve_effective_role({}, project_id=PROJECT, org_id=ORG, repository=FakeOrgRepository())
    assert evidence.source == perms.SOURCE_NONE
    assert perms.can({}, "project:create", evidence=evidence) is False


# ===========================================================================
# 3. Policy matrix - role x action x environment
# ===========================================================================


MATRIX_CASES: list[tuple] = [
    # (caller, action, environment, expected)
    (VIEWER, "project:create", None, False),
    (MEMBER, "project:create", None, True),
    (LEGACY_USER, "project:create", None, True),
    (PROJECT_ADMIN, "project:update", None, True),
    (VIEWER, "project:delete", None, False),
    (MEMBER, "project:delete", None, False),
    (PROJECT_ADMIN, "project:delete", None, True),
    (LEGACY_ADMIN, "project:delete", None, True),
    (PLATFORM_ADMIN, "project:delete", None, True),
    # environment elevation: teardown is an errand in staging, an OWNER errand in prod
    (MEMBER, "deployment:teardown", "staging", False),
    (PROJECT_ADMIN, "deployment:teardown", "staging", True),
    (PROJECT_ADMIN, "deployment:teardown", "production", False),
    (LEGACY_ADMIN, "deployment:teardown", "production", True),
    (PLATFORM_ADMIN, "deployment:teardown", "production", True),
    # readers may never mutate, whatever the target
    (VIEWER, "tofu:apply", "development", False),
    (MEMBER, "tofu:apply", "development", True),
    (MEMBER, "tofu:apply", "production", False),
    (PROJECT_ADMIN, "tofu:apply", "production", False),  # prod elevates apply to owner
    (PROJECT_ADMIN, "tofu:apply", "staging", True),
    (MEMBER, "state:delete", None, False),
    (PROJECT_ADMIN, "state:delete", None, True),
    (MEMBER, "member:remove", None, False),
    (PROJECT_ADMIN, "member:remove", None, True),
    (MEMBER, "license:deactivate", None, False),
    (PROJECT_ADMIN, "license:deactivate", None, True),
    (MEMBER, "change-window:create", None, False),
    (PROJECT_ADMIN, "change-window:create", None, True),
    (MEMBER, "drift:scan", None, True),
    (VIEWER, "drift:scan", None, False),
]


@pytest.mark.parametrize("caller,action,environment,expected", MATRIX_CASES)
def test_policy_matrix(caller: dict[str, Any], action: str, environment: str | None, expected: bool) -> None:
    assert perms.can(caller, action, environment=environment, repository=FakeOrgRepository()) is expected


def test_platform_admin_keeps_the_cross_org_bypass() -> None:
    """Deliberate DECISION, pinned by the isolation suite - do not narrow it."""
    for action in ("project:delete", "deployment:teardown", "license:deactivate"):
        assert perms.can(PLATFORM_ADMIN, action, environment="production", repository=FakeOrgRepository()) is True
    # ...and however the operator arrives: realm claim, or an override.
    assert perms.can(REALM_OPERATOR, "state:delete", repository=FakeOrgRepository()) is True
    promoted = FakeOrgRepository(overrides=[{"project_id": PROJECT, "role": "platform-admin"}])
    assert perms.can(MEMBER, "project:delete", project_id=PROJECT, repository=promoted) is True


def test_undeclared_action_is_denied_loudly() -> None:
    assert perms.can(PLATFORM_ADMIN, "rocket:launch", repository=FakeOrgRepository()) is False
    assert perms.is_known_action("rocket:launch") is False


def test_abilities_for_covers_the_whole_map_once() -> None:
    snapshot = perms.abilities_for(MEMBER, repository=FakeOrgRepository())
    assert set(snapshot) == set(perms.ALL_ACTIONS)
    assert snapshot["project:create"] is True
    assert snapshot["project:delete"] is False


# ===========================================================================
# 4. Destructive registry
# ===========================================================================


MANDATORY_DESTRUCTIVE = {
    "project:delete",
    "project:archive",
    "deployment:teardown",
    "tofu:apply",
    "remediation:approve",
    "tofu:rollback",
    "state:restore",
    "state:delete",
    "member:remove",
    "org:invite-revoke",
    "license:deactivate",
}


def test_registry_contains_every_action_the_card_names() -> None:
    assert MANDATORY_DESTRUCTIVE <= DESTRUCTIVE_ACTIONS


def test_destructive_actions_require_admin_unless_a_written_reason_says_otherwise() -> None:
    """Deviation census: below-admin floors must carry a note, and the set is PINNED."""
    for action in sorted(DESTRUCTIVE_ACTIONS):
        ability = perms.get_ability(action)
        assert ability is not None
        if not perms.meets_role(ability.min_role, "admin"):
            assert (ability.floor_note or "").strip(), f"{action} sits below admin with no reason"
    assert set(perms.DESTRUCTIVE_BELOW_ADMIN_FLOOR) == {
        "state:restore",
        "tofu:apply",
        "tofu:destroy",
        "tofu:rollback",
    }


def test_every_declared_action_is_unique_and_well_formed() -> None:
    ids = [ability.id for ability in perms.ABILITIES]
    assert len(ids) == len(set(ids))
    assert all(":" in identifier for identifier in ids)
    assert perms.required_role("nonsense:action") == "admin"  # undeclared => safest floor


def test_insufficient_permission_carries_the_facts_an_audit_row_needs() -> None:
    with pytest.raises(InsufficientPermission) as caught:
        perms.require_role_for(MEMBER, "project:delete", repository=FakeOrgRepository())
    facts = caught.value.as_dict()
    assert facts["action"] == "project:delete"
    assert facts["required_role"] == "admin"
    assert facts["destructive"] is True


# ===========================================================================
# 5. Enforcement surface (TestClient, verify_token patched)
# ===========================================================================


def _client_for(router: Any, principal: dict[str, Any]) -> TestClient:
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[verify_token] = lambda: dict(principal)
    return TestClient(app, raise_server_exceptions=False)


def test_abilities_me_answers_the_contract_the_dashboard_reads() -> None:
    from routers.abilities import router as abilities_router

    client = _client_for(abilities_router, MEMBER)
    body = client.get("/api/abilities/me").json()

    assert body["role"] == "member"
    assert body["role_source"] == perms.SOURCE_JWT
    assert body["overrides"] == []
    assert body["can"]["project:create"] is True
    assert body["can"]["project:delete"] is False
    assert body["destructive"]["project:delete"] is True
    assert set(body["can"]) == set(perms.ALL_ACTIONS)


def test_abilities_me_reflects_a_project_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """Override-aware end to end: the /me payload must show the PROMOTED role."""
    from routers.abilities import router as abilities_router

    repo = FakeOrgRepository(
        overrides=[{"project_id": PROJECT, "role": "project-admin"}],
        membership={"org_id": ORG, "user_id": MEMBER["uid"], "role": "member"},
    )
    monkeypatch.setattr(perms, "_repository", lambda injected=None: repo)

    client = _client_for(abilities_router, MEMBER)
    client.headers.update({"X-Project-ID": PROJECT})
    body = client.get("/api/abilities/me").json()

    assert body["role"] == "admin"
    assert body["role_source"] == perms.SOURCE_OVERRIDE
    assert body["overrides"] == [{"project_id": PROJECT, "role": "project-admin"}]  # serialised
    assert body["can"]["project:delete"] is True


def test_project_delete_refuses_a_viewer_before_the_handler_runs() -> None:
    from routers.projects import router as projects_router

    client = _client_for(projects_router, VIEWER)
    response = client.delete(f"/api/projects/{PROJECT}")

    assert response.status_code == 403
    detail = response.json()["detail"]
    assert detail["code"] == "INSUFFICIENT_PERMISSIONS"
    assert detail["action"] == "project:delete"
    assert detail["required_role"] == "admin"
    assert detail["destructive"] is True


def test_project_update_admits_a_member_and_refuses_a_viewer() -> None:
    from routers.projects import router as projects_router

    viewer = _client_for(projects_router, VIEWER)
    assert viewer.put(f"/api/projects/{PROJECT}", json={"name": "x"}).status_code == 403

    member = _client_for(projects_router, MEMBER)
    # Past the ability floor the handler reports the missing adapter - the point
    # is that authorization did NOT answer 403.
    assert member.put(f"/api/projects/{PROJECT}", json={"name": "x"}).status_code != 403


def test_tofu_stage_selector_maps_apply_to_its_own_ability() -> None:
    from routers.tofu import router as tofu_router

    viewer = _client_for(tofu_router, VIEWER)
    response = viewer.post("/api/tofu/sess-1/apply", json={})
    assert response.status_code == 403
    assert response.json()["detail"]["action"] == "tofu:apply"

    planner = _client_for(tofu_router, VIEWER)
    assert planner.post("/api/tofu/sess-1/plan", json={}).status_code == 403


def _blocked_by_the_ability_layer(response: Any) -> bool:
    """True only for OUR refusal - a router's own 403 is a different answer."""
    if response.status_code != 403:
        return False
    detail = response.json().get("detail")
    return isinstance(detail, dict) and detail.get("code") == "INSUFFICIENT_PERMISSIONS"


def test_state_delete_is_admin_only_and_state_snapshot_is_not() -> None:
    from routers.state import router as state_router

    member = _client_for(state_router, MEMBER)
    assert _blocked_by_the_ability_layer(member.delete("/api/state/sess-1")) is True

    # Snapshot clears the ability floor; whatever the router then says (it owns
    # project edit rights, unpatched here) is NOT an ability refusal.
    assert _blocked_by_the_ability_layer(
        member.post("/api/state/proj-42/versions/snapshot", json={})
    ) is False

    admin = _client_for(state_router, PROJECT_ADMIN)
    assert _blocked_by_the_ability_layer(admin.delete("/api/state/sess-1")) is False


def test_change_window_creation_is_admin_only_with_the_ability_error_code() -> None:
    from routers.approvals import router as approvals_router

    member = _client_for(approvals_router, MEMBER)
    # The approvals router carries NO prefix of its own - it is mounted UNDER
    # /api/remediation by routers/remediation.py, so standalone it is bare.
    response = member.post("/change-windows", json={"project_id": PROJECT})
    assert response.status_code == 403
    # Discriminator: the ABILITY layer answered, not the router's own manager rule.
    assert response.json()["detail"]["code"] == "INSUFFICIENT_PERMISSIONS"


def test_decorator_accepts_static_and_selected_values() -> None:
    app = FastAPI()

    @app.post("/static", dependencies=[Depends(require_ability("project:delete"))])
    async def _static() -> dict[str, str]:
        return {"ok": "static"}

    @app.post("/selected/{kind}", dependencies=[Depends(require_ability(lambda request: f"project:{request.path_params['kind']}"))])
    async def _selected() -> dict[str, str]:
        return {"ok": "selected"}

    app.dependency_overrides[verify_token] = lambda: dict(PROJECT_ADMIN)
    client = TestClient(app)
    assert client.post("/static").status_code == 200
    assert client.post("/selected/delete").status_code == 200
    assert client.post("/selected/create").status_code == 200

    app.dependency_overrides[verify_token] = lambda: dict(MEMBER)
    assert client.post("/static").status_code == 403
    assert client.post("/selected/create").status_code == 200


def test_environment_resolution_order() -> None:
    from types import SimpleNamespace

    class _Req:
        def __init__(self, state: Any, headers: dict[str, str], query: dict[str, str]) -> None:
            self.state = SimpleNamespace(**state)
            self.headers = headers
            self.query_params = query

    state_wins = _Req({"environment": "production"}, {"x-environment": "staging"}, {"environment": "development"})
    assert resolve_environment(state_wins) == "production"  # type: ignore[arg-type]

    header_wins = _Req({}, {"x-environment": "staging"}, {"environment": "development"})
    assert resolve_environment(header_wins) == "staging"  # type: ignore[arg-type]

    query_used = _Req({}, {}, {"environment": "development"})
    assert resolve_environment(query_used) == "development"  # type: ignore[arg-type]

    assert resolve_environment(_Req({}, {}, {})) is None  # type: ignore[arg-type]
