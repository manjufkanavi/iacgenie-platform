# SPDX-License-Identifier: MPL-2.0
"""F8.7 admin surface: ``routers/idp_mapping.py``.

Doubling strategy cloned from ``tests/unit/test_orgs_api.py`` /
``tests/unit/test_license_router.py``: a MINIMAL FastAPI app carrying only this
router, with three seams neutralised - authentication (``verify_token``), the
DAO (``get_idp_mapping_repository_dep``) and the tenancy layer behind
``require_ability`` (``services.permissions._repository``). No database, no
broker, no mail.

Contract pinned here:
* READS are open to any authenticated caller; WRITES need the admin floor
  (``identity:mapping-manage``) and answer ``INSUFFICIENT_PERMISSIONS`` below it;
* bad input is a 422 with a coded reason, a missing row a 404, and an unusable
  store a 503 - an operational problem is never dressed up as bad input;
* every mutation writes ONE audit row through the central F8.8 writer with
  ``org_id=None`` (installation-level action - attributing it to a tenant would
  be a lie);
* ``/preview`` echoes the CALLER'S OWN groups only.

Run with::

    cd platform/backend && .venv/bin/python -m pytest tests/unit/test_idp_mapping_router.py -q
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import services.permissions as perms  # noqa: E402
from middleware.auth_middleware import verify_token  # noqa: E402
from routers import idp_mapping as mod  # noqa: E402
from routers.idp_mapping import idp_mapping_router  # noqa: E402
from services.idp_group_mapping import (  # noqa: E402
    MappedRole,
    InvalidGroupNameError,
    normalize_group_name,
)

ADMIN = {"uid": "u-admin", "email": "admin@example.com", "role": "admin"}
MEMBER = {"uid": "u-member", "email": "member@example.com", "role": "member"}

ROW = {
    "id": "11111111-1111-1111-1111-111111111111",
    "idp_group": "platform-leads",
    "role": "admin",
    "enabled": True,
    "note": "Realm leads get admin",
    "created_at": "2026-01-01T00:00:00+00:00",
    "updated_at": "2026-01-01T00:00:00+00:00",
}
OTHER_ROW = {**ROW, "id": "22222222-2222-2222-2222-222222222222", "idp_group": "contractors", "role": "viewer"}


class FakeMappingRepository:
    """Speaks the DAO's contract; records every call for assertions."""

    def __init__(
        self,
        rows: list[dict[str, Any]] | None = None,
        *,
        explode: bool = False,
    ) -> None:
        self.rows = list(rows) if rows is not None else [dict(ROW)]
        self.explode = explode
        #: The router hands this to the audit writer (co-located pool contract).
        self.engine = None
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.deleted: list[str] = []

    def _boom(self, op: str) -> None:
        self.calls.append((op, {}))
        if self.explode:
            raise RuntimeError("relation \"idp_group_mappings\" does not exist")

    def list_mappings(self, *, include_disabled: bool = True) -> list[dict[str, Any]]:
        self.calls.append(("list", {"include_disabled": include_disabled}))
        if self.explode:
            raise RuntimeError("relation \"idp_group_mappings\" does not exist")
        rows = self.rows if include_disabled else [r for r in self.rows if r.get("enabled")]
        return [dict(row) for row in rows]

    def get_mapping_by_id(self, mapping_id: str) -> dict[str, Any] | None:
        self.calls.append(("get", {"id": mapping_id}))
        if self.explode:
            raise RuntimeError("boom")
        for row in self.rows:
            if str(row["id"]) == str(mapping_id):
                return dict(row)
        return None

    def upsert_mapping(
        self, group: str, role: str, *, enabled: bool = True, note: str | None = None
    ) -> dict[str, Any]:
        self.calls.append(
            ("upsert", {"group": group, "role": role, "enabled": enabled, "note": note})
        )
        if self.explode:
            raise RuntimeError("boom")
        # Faithful to the DAO: a blank/overlong name is refused HERE, so the
        # router's translation into a coded 422 is what gets exercised.
        cleaned = normalize_group_name(group)
        if not cleaned or len(cleaned) > mod.GROUP_NAME_MAX_LENGTH:
            raise InvalidGroupNameError(f"idp_group is required ({group!r})")
        for row in self.rows:
            if row["idp_group"].casefold() == group.casefold():
                row.update({"role": role, "enabled": enabled, "note": note})
                return dict(row)
        row = {**ROW, "id": "33333333-3333-3333-3333-333333333333", "idp_group": group,
               "role": role, "enabled": enabled, "note": note}
        self.rows.append(row)
        return dict(row)

    def delete_mapping(self, mapping_id: str) -> bool:
        self.calls.append(("delete", {"id": mapping_id}))
        if self.explode:
            raise RuntimeError("boom")
        before = len(self.rows)
        self.rows = [r for r in self.rows if str(r["id"]) != str(mapping_id)]
        self.deleted.append(str(mapping_id))
        return len(self.rows) != before


class EmptyTenancyRepository:
    """No memberships, no overrides: the token role decides (cf. test_permissions)."""

    def list_user_overrides(self, user_id: str) -> list[dict[str, Any]]:
        return []

    def get_membership(self, org_id: str | None, user_id: str) -> dict[str, Any] | None:
        return None


@pytest.fixture
def repo() -> FakeMappingRepository:
    return FakeMappingRepository()


def _wire(app: FastAPI, repo: FakeMappingRepository, holder: dict[str, Any]) -> None:
    """Mount the router with the auth + DAO seams replaced.

    ``dependency_overrides`` keyed on the VERY ``verify_token`` object the routes
    (and ``require_ability``) were built with - the same seam
    ``tests/unit/test_approvals_api.py`` uses, so a handler that grows a second
    auth dependency still resolves through the fake.
    """

    async def _principal(request: Request) -> dict[str, Any]:
        principal = holder.get("principal")
        if principal is None:
            raise HTTPException(status_code=401, detail={"code": "MISSING_TOKEN"})
        return dict(principal)

    app.include_router(idp_mapping_router)
    app.dependency_overrides[verify_token] = _principal
    app.dependency_overrides[mod.get_idp_mapping_repository_dep] = lambda: repo


@pytest.fixture
def client(repo: FakeMappingRepository, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    app = FastAPI()
    holder: dict[str, Any] = {"principal": ADMIN}
    _wire(app, repo, holder)
    monkeypatch.setattr(
        perms, "_repository", lambda injected=None: injected or EmptyTenancyRepository()
    )
    perms.reset_lookups()

    client = TestClient(app)
    client.principal_holder = holder  # type: ignore[attr-defined]
    return client


@pytest.fixture
def audits(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    sink: list[dict[str, Any]] = []
    monkeypatch.setattr(
        mod,
        "log_admin_action",
        lambda actor, org_id, action, resource_type, resource_id=None, details=None, **kw: sink.append(
            {
                "actor": actor,
                "org_id": org_id,
                "action": action,
                "resource_type": resource_type,
                "resource_id": resource_id,
                "details": dict(details or {}),
            }
        ),
    )
    return sink


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


def test_listing_publishes_rows_plus_the_claims_it_consults(client, repo) -> None:
    body = client.get("/api/idp-mappings").json()
    assert body["total"] == 1
    assert body["items"][0]["group"] == "platform-leads"
    assert body["items"][0]["role"] == "admin"
    assert body["consulted_claims"] == list(mod.configured_group_claims())
    assert body["assignable_roles"] == list(mod.MAPPABLE_ROLES)
    assert body["mapping_enabled"] is True


def test_a_member_may_read_the_mapping(client) -> None:
    client.principal_holder["principal"] = MEMBER  # type: ignore[attr-defined]
    assert client.get("/api/idp-mappings").status_code == 200


def test_listing_reports_an_unusable_store_as_an_operational_problem(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = FastAPI()
    _wire(app, FakeMappingRepository(explode=True), {"principal": ADMIN})
    monkeypatch.setattr(
        perms, "_repository", lambda injected=None: injected or EmptyTenancyRepository()
    )
    response = TestClient(app).get("/api/idp-mappings")
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "IDP_MAPPING_STORE_UNAVAILABLE"


# ---------------------------------------------------------------------------
# Writes - the admin floor
# ---------------------------------------------------------------------------


def test_admin_creates_a_mapping_and_it_is_audited(client, repo, audits) -> None:
    response = client.post(
        "/api/idp-mappings",
        json={"group": "platform-leads", "role": "admin", "note": "leads"},
    )
    assert response.status_code == 201
    body = response.json()
    assert body["group"] == "platform-leads"
    assert body["role"] == "admin"
    assert ("upsert", {"group": "platform-leads", "role": "admin", "enabled": True, "note": "leads"}) in repo.calls
    assert audits and audits[0]["action"] == "idp.group_mapping.saved"
    # Installation-level action: no tenant owns it.
    assert audits[0]["org_id"] is None
    assert audits[0]["actor"] == "u-admin"


def test_a_member_may_not_rewrite_the_federation_vocabularly(client, repo) -> None:
    client.principal_holder["principal"] = MEMBER  # type: ignore[attr-defined]
    response = client.post("/api/idp-mappings", json={"group": "x", "role": "admin"})
    assert response.status_code == 403
    detail = response.json()["detail"]
    assert detail["code"] == "INSUFFICIENT_PERMISSIONS"
    assert detail["action"] == "identity:mapping-manage"
    assert repo.calls == []  # refused BEFORE the handler ran


def test_unknown_role_is_a_coded_422(client) -> None:
    response = client.post("/api/idp-mappings", json={"group": "x", "role": "superuser"})
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "INVALID_IDP_ROLE"


def test_blank_group_is_a_coded_422(client) -> None:
    response = client.post("/api/idp-mappings", json={"group": "   ", "role": "member"})
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "INVALID_IDP_GROUP"


def test_updating_an_unknown_row_is_a_404(client) -> None:
    assert client.put("/api/idp-mappings/nope", json={"role": "viewer"}).status_code == 404
    assert client.delete("/api/idp-mappings/nope").status_code == 404


def test_put_parks_a_mapping_without_losing_it(client, repo, audits) -> None:
    response = client.put(f"/api/idp-mappings/{ROW['id']}", json={"enabled": False})
    assert response.status_code == 200
    assert response.json()["enabled"] is False
    assert response.json()["role"] == "admin"  # untouched field survives
    assert audits[0]["action"] == "idp.group_mapping.updated"


def test_delete_removes_the_row_and_is_audited(client, repo, audits) -> None:
    response = client.delete(f"/api/idp-mappings/{ROW['id']}")
    assert response.status_code == 200
    assert response.json() == {"removed": True, "id": ROW["id"]}
    assert repo.deleted == [ROW["id"]]
    assert audits[0]["action"] == "idp.group_mapping.removed"


def test_a_store_outage_while_deleting_is_a_503_not_a_phantom_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """404 would send an operator hunting a row that is perfectly there."""
    app = FastAPI()
    _wire(app, FakeMappingRepository(explode=True), {"principal": ADMIN})
    monkeypatch.setattr(
        perms, "_repository", lambda injected=None: injected or EmptyTenancyRepository()
    )
    response = TestClient(app).delete(f"/api/idp-mappings/{ROW['id']}")
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "IDP_MAPPING_STORE_UNAVAILABLE"


# ---------------------------------------------------------------------------
# Preview - the caller's own groups only
# ---------------------------------------------------------------------------


def test_preview_echoes_the_callers_own_groups_and_suggestion(
    client, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        mod,
        "extract_suggested_role",
        lambda claims, **kw: MappedRole(
            role="admin", group="platform-leads", matched=("platform-leads",)
        ),
    )
    client.principal_holder["principal"] = {  # type: ignore[attr-defined]
        **ADMIN,
        "realm_groups": ["/iacgenie/platform-leads"],
    }
    body = client.get("/api/idp-mappings/preview").json()
    assert body["groups"] == ["/iacgenie/platform-leads"]
    assert body["suggested_role"] == "admin"
    assert body["matched_group"] == "platform-leads"
    assert body["consulted_claims"] == list(mod.configured_group_claims())


def test_preview_of_an_unmapped_caller_suggests_nothing(client) -> None:
    client.principal_holder["principal"] = {  # type: ignore[attr-defined]
        **MEMBER,
        "groups": ["unrelated-team"],
    }
    body = client.get("/api/idp-mappings/preview").json()
    assert body["suggested_role"] is None
    assert body["groups"] == ["unrelated-team"]


# ---------------------------------------------------------------------------
# Wiring sanity (patterns from test_license_router.py / test_drift_api.py)
# ---------------------------------------------------------------------------


def test_app_factory_registers_the_mapping_router() -> None:
    """A forgotten include is an invisible API - and an uneditable mapping."""
    source = (BACKEND_ROOT / "app_factory.py").read_text(encoding="utf-8")
    assert "from routers.idp_mapping import idp_mapping_router" in source
    assert "app.include_router(idp_mapping_router)" in source


def test_router_surface_is_exactly_the_five_documented_operations() -> None:
    assert {route.path for route in idp_mapping_router.routes} == {
        "/api/idp-mappings",
        "/api/idp-mappings/{mapping_id}",
        "/api/idp-mappings/preview",
    }
    assert idp_mapping_router.prefix == "/api/idp-mappings"
    assert idp_mapping_router.tags == ["idp-mapping"]


def test_the_manage_ability_exists_and_sits_at_the_admin_floor() -> None:
    ability = perms.ACTION_INDEX["identity:mapping-manage"]
    assert ability.min_role == perms.CANONICAL_ADMIN
    assert ability.destructive is False
    assert mod.MANAGE_ABILITY == "identity:mapping-manage"
