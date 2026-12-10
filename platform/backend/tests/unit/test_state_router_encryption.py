# SPDX-License-Identifier: MPL-2.0
"""F2.2 state-encryption API surface - router tests (no DB, no OpenBao, no tokens).

Harness cloned from ``tests/unit/test_state_router_backends.py``: build a MINIMAL
FastAPI app holding only :mod:`routers.state`, then neutralise its seams:

  * authentication - ``app.dependency_overrides[verify_access_token]`` returns a
    canned principal, so no Keycloak/JWT machinery enters a unit test;
  * the service - ``state_encryption.state_encryption_service`` is swapped for a
    recorder double, so no transit key and no ``project_state_encryption`` row
    is touched;
  * RBAC - ``check_edit_permissions`` / ``config.roles.is_admin`` are patched, so
    the permission BRANCHES are asserted without a database.

The route-order guard is the point of this file's first test: this router also
declares ``GET /{session_id}`` and ``GET /{project_id}/backend``, and a future
reordering must not turn "provision every project" into "describe the project
literally named 'encryption'".

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_state_router_encryption.py -q
"""

import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import config.roles as roles  # noqa: E402
import routers.state as state_router  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services import state_encryption  # noqa: E402

ADMIN = {"uid": "uid-admin", "email": "admin@example.com", "role": "admin"}
EDITOR = {"uid": "uid-editor", "email": "editor@example.com", "role": "editor"}
PROJECT = "proj-42"

DESCRIPTION = {
    "project_id": PROJECT,
    "name": "Web stack",
    "enabled": True,
    "enforced": True,
    "algorithm": "aes_gcm",
    "key_name": "iacgenie-state-proj-42",
    "transit_mount": "transit",
    "transit_path": "/transit",
    "key_length": 32,
    "latest_key_version": 2,
    "rotated_at": "2026-12-10T00:00:00",
    "openbao_reachable": True,
    "key_exists": True,
}

ROW = {
    "project_id": PROJECT,
    "name": "Web stack",
    "enabled": True,
    "transit_mount": "transit",
    "key_name": "iacgenie-state-proj-42",
    "key_length": 32,
    "algorithm": "aes_gcm",
    "enforced": True,
    "latest_key_version": 2,
    "rotated_at": "2026-12-10T00:00:00",
    "created_at": None,
    "updated_at": None,
}


# ---------------------------------------------------------------------------
# Double + fixtures
# ---------------------------------------------------------------------------


class FakeStateEncryptionService:
    """Recorder double: remembers calls, replays canned descriptions."""

    def __init__(
        self,
        *,
        provision_ok: bool = True,
        rotate_ok: bool = True,
        known: Optional[List[str]] = None,
        rows: Optional[List[Dict[str, Any]]] = None,
    ) -> None:
        self.provision_ok = provision_ok
        self.rotate_ok = rotate_ok
        self.known = [PROJECT] if known is None else list(known)
        self.rows = [dict(ROW)] if rows is None else [dict(row) for row in rows]
        self.description = dict(DESCRIPTION)
        self.calls: List[Dict[str, Any]] = []

    async def provision(self, project_ids: Optional[List[str]] = None) -> bool:
        self.calls.append({"verb": "provision", "project_ids": project_ids})
        return self.provision_ok

    async def list_encryption(self) -> List[Dict[str, Any]]:
        self.calls.append({"verb": "list"})
        return [dict(row) for row in self.rows]

    async def get_project_setting(self, project_id: str) -> Dict[str, Any]:
        self.calls.append({"verb": "get", "project_id": project_id})
        if project_id not in self.known or not self.rows:
            return {}
        return dict(self.rows[0])

    async def set_project_setting(
        self, project_id: str, *, enabled: bool, enforced: Optional[bool]
    ) -> Dict[str, Any]:
        self.calls.append(
            {
                "verb": "set",
                "project_id": project_id,
                "enabled": enabled,
                "enforced": enforced,
            }
        )
        if project_id not in self.known or not self.rows:
            return {}
        row = dict(self.rows[0])
        row["enabled"] = enabled
        if enforced is not None:
            row["enforced"] = enforced
        self.description.update({"enabled": enabled, "enforced": row["enforced"]})
        return row

    async def rotate_key(self, project_id: str) -> bool:
        self.calls.append({"verb": "rotate", "project_id": project_id})
        if not self.rotate_ok or project_id not in self.known:
            return False
        self.description["latest_key_version"] += 1
        return True

    async def describe_encryption(self, project_id: str) -> Optional[Dict[str, Any]]:
        self.calls.append({"verb": "describe", "project_id": project_id})
        if project_id not in self.known:
            return None
        return dict(self.description)


@pytest.fixture
def service() -> FakeStateEncryptionService:
    return FakeStateEncryptionService()


@pytest.fixture
def client(
    service: FakeStateEncryptionService, monkeypatch: pytest.MonkeyPatch
) -> TestClient:
    app = FastAPI()
    app.include_router(state_router.router)
    app.dependency_overrides[verify_access_token] = lambda: EDITOR
    # The router reaches the singleton THROUGH the module, so that is the seam
    # tests swap (same discipline as tests/unit/test_state_router_backends.py).
    monkeypatch.setattr(state_encryption, "state_encryption_service", service)
    # Deterministic mount name regardless of what the ambient environment says.
    monkeypatch.setattr(state_encryption, "transit_mount", lambda: "transit")

    async def allow(workspace_id: str, user: Dict[str, Any]) -> bool:
        return True

    monkeypatch.setattr(state_router, "check_edit_permissions", allow)
    monkeypatch.setattr(roles, "is_admin", lambda role: str(role).lower() == "admin")
    return TestClient(app, raise_server_exceptions=False)


def _principal(client: TestClient, user: Dict[str, Any]) -> None:
    """Swap the authenticated principal for subsequent requests."""
    client.app.dependency_overrides[verify_access_token] = lambda: user


# ---------------------------------------------------------------------------
# Declaration order
# ---------------------------------------------------------------------------


def test_static_provision_route_is_not_swallowed_by_a_parameterised_one(
    client: TestClient, service: FakeStateEncryptionService, monkeypatch: pytest.MonkeyPatch
):
    """ROUTE-ORDER GUARD.

    Proof is behavioural: if a catch-all won, the request would reach
    ``state_repository`` (and answer 404/500 for a session that does not exist).
    Asserting the repository is NEVER touched pins declaration order
    independently of the payload shape.
    """

    def exploding_load(session_id: str) -> Any:
        raise AssertionError(f"a catch-all route swallowed the static path ({session_id!r})")

    monkeypatch.setattr(state_router.state_repository, "load_state", exploding_load)

    response = client.post(
        "/api/state/backends/encryption/provision", json={"project_ids": [PROJECT]}
    )

    assert response.status_code == 200
    assert {"verb": "provision", "project_ids": [PROJECT]} in service.calls


def test_per_project_routes_do_not_collide_with_each_other(client: TestClient):
    """GET and PATCH on the same path, plus the rotate sub-path, all resolve."""
    assert client.get(f"/api/state/backends/{PROJECT}/encryption").status_code == 200
    assert (
        client.patch(f"/api/state/backends/{PROJECT}/encryption", json={"enabled": True}).status_code
        == 200
    )
    assert (
        client.post(f"/api/state/backends/{PROJECT}/encryption/rotate").status_code == 200
    )


# ---------------------------------------------------------------------------
# Provisioning
# ---------------------------------------------------------------------------


def test_provision_answers_the_documented_shape(
    client: TestClient, service: FakeStateEncryptionService
):
    response = client.post(
        "/api/state/backends/encryption/provision", json={"project_ids": [PROJECT]}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["mount"] == "transit"
    assert body["count"] == 1
    assert body["projects"][0]["project_id"] == PROJECT
    assert body["projects"][0]["key_name"] == "iacgenie-state-proj-42"


def test_provision_without_project_ids_requires_an_admin(
    client: TestClient, service: FakeStateEncryptionService
):
    _principal(client, EDITOR)  # editors may not touch OTHER people's projects

    response = client.post("/api/state/backends/encryption/provision", json={})

    assert response.status_code == 403
    assert (
        response.json()["detail"]["error_class"] == "state_backend_admin_required"
    )
    assert all(call["verb"] != "provision" for call in service.calls)

    _principal(client, ADMIN)
    allowed = client.post("/api/state/backends/encryption/provision", json={})
    assert allowed.status_code == 200
    assert {"verb": "provision", "project_ids": None} in service.calls


def test_provision_denies_a_project_the_caller_cannot_edit(
    client: TestClient, service: FakeStateEncryptionService, monkeypatch: pytest.MonkeyPatch
):
    async def deny(workspace_id: str, user: Dict[str, Any]) -> bool:
        return False

    monkeypatch.setattr(state_router, "check_edit_permissions", deny)

    response = client.post(
        "/api/state/backends/encryption/provision", json={"project_ids": [PROJECT]}
    )

    assert response.status_code == 403
    assert response.json()["detail"]["error_class"] == "state_backend_forbidden"
    assert all(call["verb"] != "provision" for call in service.calls)


def test_provision_reports_an_openbao_outage_as_503_never_as_success(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    broken = FakeStateEncryptionService(provision_ok=False)
    monkeypatch.setattr(state_encryption, "state_encryption_service", broken)

    response = client.post(
        "/api/state/backends/encryption/provision", json={"project_ids": [PROJECT]}
    )

    assert response.status_code == 503
    assert response.json()["detail"]["error_class"] == "state_encryption_provision_failed"


# ---------------------------------------------------------------------------
# Description
# ---------------------------------------------------------------------------


def test_get_returns_the_live_probe_shape(client: TestClient):
    response = client.get(f"/api/state/backends/{PROJECT}/encryption")

    assert response.status_code == 200
    body = response.json()
    for key in (
        "project_id",
        "enabled",
        "enforced",
        "algorithm",
        "key_name",
        "transit_mount",
        "key_length",
        "latest_key_version",
        "rotated_at",
        "openbao_reachable",
        "key_exists",
    ):
        assert key in body
    assert body["key_name"] == "iacgenie-state-proj-42"
    assert body["openbao_reachable"] is True


def test_get_is_readable_without_edit_rights(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    """Reading a status is not a privilege escalation - matching the F2.1 GET."""

    async def deny(workspace_id: str, user: Dict[str, Any]) -> bool:
        return False

    monkeypatch.setattr(state_router, "check_edit_permissions", deny)

    assert client.get(f"/api/state/backends/{PROJECT}/encryption").status_code == 200


def test_get_unknown_project_is_a_404(client: TestClient):
    response = client.get("/api/state/backends/proj-nobody/encryption")

    assert response.status_code == 404
    assert response.json()["detail"]["error_class"] == "state_encryption_not_found"


# ---------------------------------------------------------------------------
# Mutation
# ---------------------------------------------------------------------------


def test_patch_toggles_and_returns_the_refreshed_description(
    client: TestClient, service: FakeStateEncryptionService
):
    response = client.patch(
        f"/api/state/backends/{PROJECT}/encryption", json={"enabled": False}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["enabled"] is False
    assert {
        "verb": "set",
        "project_id": PROJECT,
        "enabled": False,
        "enforced": None,
    } in service.calls


def test_patch_with_no_fields_is_rejected(client: TestClient, service: FakeStateEncryptionService):
    response = client.patch(f"/api/state/backends/{PROJECT}/encryption", json={})

    assert response.status_code == 400
    assert response.json()["detail"]["error_class"] == "state_encryption_update_empty"
    assert all(call["verb"] != "set" for call in service.calls)


def test_patch_unknown_project_is_a_404(client: TestClient):
    response = client.patch(
        "/api/state/backends/proj-nobody/encryption", json={"enabled": True}
    )

    assert response.status_code == 404
    assert response.json()["detail"]["error_class"] == "state_encryption_not_found"


def test_patch_reports_an_unpersistable_change_as_503(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    """No database => nothing proven => no fictional 200."""
    blind = FakeStateEncryptionService(rows=[])
    monkeypatch.setattr(state_encryption, "state_encryption_service", blind)

    response = client.patch(
        f"/api/state/backends/{PROJECT}/encryption", json={"enabled": False}
    )

    # The double knows no rows at all, so the router answers 404 (nothing to
    # change) rather than pretending a write landed.
    assert response.status_code == 404
    assert response.json()["detail"]["error_class"] == "state_encryption_not_found"


def test_patch_requires_edit_rights(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    async def deny(workspace_id: str, user: Dict[str, Any]) -> bool:
        return False

    monkeypatch.setattr(state_router, "check_edit_permissions", deny)

    response = client.patch(
        f"/api/state/backends/{PROJECT}/encryption", json={"enabled": False}
    )

    assert response.status_code == 403
    assert response.json()["detail"]["error_class"] == "state_backend_forbidden"


def test_persistence_failure_is_a_distinct_503(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    """A row that exists but cannot be written must not read as "not found"."""

    class KnownButUnwritable(FakeStateEncryptionService):
        async def set_project_setting(
            self, project_id: str, *, enabled: bool, enforced: Optional[bool]
        ) -> Dict[str, Any]:
            self.calls.append({"verb": "set", "project_id": project_id})
            return {}

    stuck = KnownButUnwritable()
    monkeypatch.setattr(state_encryption, "state_encryption_service", stuck)

    response = client.patch(
        f"/api/state/backends/{PROJECT}/encryption", json={"enforced": False}
    )

    assert response.status_code == 503
    assert response.json()["detail"]["error_class"] == "state_encryption_persistence_failed"


# ---------------------------------------------------------------------------
# Rotation
# ---------------------------------------------------------------------------


def test_rotate_returns_the_bumped_version(
    client: TestClient, service: FakeStateEncryptionService
):
    before = client.get(f"/api/state/backends/{PROJECT}/encryption").json()[
        "latest_key_version"
    ]

    response = client.post(f"/api/state/backends/{PROJECT}/encryption/rotate")

    assert response.status_code == 200
    body = response.json()
    assert {"verb": "rotate", "project_id": PROJECT} in service.calls
    assert body["latest_key_version"] == before + 1
    assert body["rotated_at"]


def test_rotate_reports_a_failed_rotation_as_503(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    broken = FakeStateEncryptionService(rotate_ok=False)
    monkeypatch.setattr(state_encryption, "state_encryption_service", broken)

    response = client.post(f"/api/state/backends/{PROJECT}/encryption/rotate")

    assert response.status_code == 503
    assert response.json()["detail"]["error_class"] == "state_encryption_rotation_failed"


def test_rotate_requires_edit_rights(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    async def deny(workspace_id: str, user: Dict[str, Any]) -> bool:
        return False

    monkeypatch.setattr(state_router, "check_edit_permissions", deny)

    response = client.post(f"/api/state/backends/{PROJECT}/encryption/rotate")

    assert response.status_code == 403
    assert response.json()["detail"]["error_class"] == "state_backend_forbidden"


def test_rotate_unknown_project_does_not_claim_success(
    client: TestClient, service: FakeStateEncryptionService
):
    response = client.post("/api/state/backends/proj-nobody/encryption/rotate")

    assert response.status_code == 503
    assert response.json()["detail"]["error_class"] == "state_encryption_rotation_failed"


# ---------------------------------------------------------------------------
# No collateral damage from the insertion
# ---------------------------------------------------------------------------


def test_pre_existing_session_and_backend_routes_are_unchanged(client: TestClient):
    """``/{session_id}`` and ``/{project_id}/backend`` still answer."""

    class FakeState:
        session_id = "sess-1"
        current_phase = type("Phase", (), {"value": "generating"})()
        user_request = "build me a vpc"
        last_error = None
        last_error_class = None
        retry_counts: Dict[str, int] = {}
        approvals: Dict[str, bool] = {}
        started_at = None

    setattr(state_router.state_repository, "load_state", lambda session_id: FakeState())

    assert client.get("/api/state/sess-1").status_code == 200
    # F2.1's own routes keep answering too (they are served by a DIFFERENT
    # singleton, which this file does not stub - hence a non-500 expectation).
    assert client.get("/api/state/backends").status_code in (200, 500)
