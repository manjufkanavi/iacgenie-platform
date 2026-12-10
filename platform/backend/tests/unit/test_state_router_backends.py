# SPDX-License-Identifier: MPL-2.0
"""F2.1 state-backend API surface - router tests (no DB, no MinIO, no tokens).

Harness cloned from ``tests/unit/test_cm_api.py``: build a MINIMAL FastAPI app
holding only :mod:`routers.state`, then neutralise its seams:

  * authentication - ``app.dependency_overrides[verify_access_token]`` returns a
    canned principal, so no Keycloak/JWT machinery enters a unit test;
  * the service - ``state_backend.state_backend_service`` is swapped for a
    recorder double, so no bucket and no ``project_state_backends`` table is
    touched;
  * RBAC - ``check_edit_permissions`` / ``config.roles.is_admin`` are patched,
    so the permission BRANCHES are asserted without a database.

The route-order regression guard is the point of this file's first test:
``GET /{session_id}`` is declared in the same router and would happily swallow
``/backends`` as a session id if the declaration order ever regressed.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_state_router_backends.py -q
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
from services import state_backend  # noqa: E402

ADMIN = {"uid": "uid-admin", "email": "admin@example.com", "role": "admin"}
EDITOR = {"uid": "uid-editor", "email": "editor@example.com", "role": "editor"}
PROJECT = "proj-42"

BACKEND_DESCRIPTION = {
    "project_id": PROJECT,
    "enabled": True,
    "bucket": "state",
    "key_template": "iacgenie/states/{project_id}/{session_id}.tfstate",
    "region": "us-east-1",
    "endpoint": "http://minio:9000",
    "versioning": True,
    "backend_hcl": 'terraform {\n  backend "s3" {\n    use_lockfile               = true\n  }\n}\n',
    "lock_mode": "s3-native-lockfile",
}

BACKEND_ROWS = [
    {
        "project_id": PROJECT,
        "name": "Web stack",
        "enabled": True,
        "bucket": "state",
        "key_prefix": "iacgenie/states",
        "versioning": True,
        "created_at": None,
        "updated_at": None,
    }
]


# ---------------------------------------------------------------------------
# Double + fixtures
# ---------------------------------------------------------------------------


class FakeStateBackendService:
    """Recorder double: remembers calls, replays canned rows."""

    def __init__(
        self,
        rows: Optional[List[Dict[str, Any]]] = None,
        *,
        provision_ok: bool = True,
        known: Optional[List[str]] = None,
    ) -> None:
        self.rows = list(rows if rows is not None else BACKEND_ROWS)
        self.provision_ok = provision_ok
        self.known = [PROJECT] if known is None else list(known)
        self.calls: List[Dict[str, Any]] = []

    async def list_backends(self) -> List[Dict[str, Any]]:
        self.calls.append({"verb": "list"})
        return [dict(row) for row in self.rows]

    async def provision_bucket(self, project_ids: Optional[List[str]] = None) -> bool:
        self.calls.append({"verb": "provision", "project_ids": project_ids})
        return self.provision_ok

    async def get_project_setting(self, project_id: str) -> Dict[str, Any]:
        self.calls.append({"verb": "get", "project_id": project_id})
        if project_id not in self.known:
            return {}
        return dict(self.rows[0]) if self.rows else {}

    async def set_project_setting(
        self, project_id: str, *, enabled: bool, key_prefix: Optional[str]
    ) -> Dict[str, Any]:
        self.calls.append(
            {
                "verb": "set",
                "project_id": project_id,
                "enabled": enabled,
                "key_prefix": key_prefix,
            }
        )
        if project_id not in self.known:
            return {}
        row = dict(self.rows[0]) if self.rows else {}
        row.update({"enabled": enabled, "key_prefix": key_prefix})
        return row

    async def describe_backend(self, project_id: str) -> Optional[Dict[str, Any]]:
        self.calls.append({"verb": "describe", "project_id": project_id})
        if project_id not in self.known:
            return None
        return dict(BACKEND_DESCRIPTION)


@pytest.fixture
def service() -> FakeStateBackendService:
    return FakeStateBackendService()


@pytest.fixture
def client(service: FakeStateBackendService, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    app = FastAPI()
    app.include_router(state_router.router)
    app.dependency_overrides[verify_access_token] = lambda: EDITOR
    # The router reaches the singleton THROUGH the module, so that is the seam
    # tests swap (same discipline as tests/unit/test_cm_api.py).
    monkeypatch.setattr(state_backend, "state_backend_service", service)
    # RBAC wide open unless a test narrows it.
    async def allow(workspace_id: str, user: Dict[str, Any]) -> bool:
        return True

    monkeypatch.setattr(state_router, "check_edit_permissions", allow)
    monkeypatch.setattr(roles, "is_admin", lambda role: str(role).lower() == "admin")
    return TestClient(app, raise_server_exceptions=False)


def _principal(client: TestClient, user: Dict[str, Any]) -> None:
    """Swap the authenticated principal for subsequent requests."""
    client.app.dependency_overrides[verify_access_token] = lambda: user


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------


def test_list_backends_answers_200_and_is_not_swallowed_by_the_session_route(
    client: TestClient, service: FakeStateBackendService, monkeypatch: pytest.MonkeyPatch
):
    """ROUTE-ORDER GUARD: ``/{session_id}`` must not eat ``/backends``.

    The strongest proof is behavioural: if the catch-all won, the request would
    reach ``state_repository.load_state`` (and answer 404/500 for a session that
    does not exist). Asserting that the repository is NEVER touched pins the
    declaration order independently of the payload shape.
    """

    def exploding_load(session_id: str) -> Any:
        raise AssertionError(f"catch-all route swallowed /backends ({session_id!r})")

    monkeypatch.setattr(state_router.state_repository, "load_state", exploding_load)

    response = client.get("/api/state/backends")

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["count"] == 1
    assert body["backends"][0]["project_id"] == PROJECT
    assert body["backends"][0]["versioning"] is True
    assert service.calls == [{"verb": "list"}]


def test_list_backends_reports_an_empty_configuration_honestly(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    empty = FakeStateBackendService(rows=[])
    monkeypatch.setattr(state_backend, "state_backend_service", empty)

    response = client.get("/api/state/backends")

    assert response.status_code == 200
    assert response.json() == {"success": True, "backends": [], "count": 0}


# ---------------------------------------------------------------------------
# Provisioning
# ---------------------------------------------------------------------------


def test_provision_creates_the_bucket_and_upserts_requested_projects(
    client: TestClient, service: FakeStateBackendService
):
    response = client.post(
        "/api/state/backends/provision", json={"project_ids": [PROJECT]}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["bucket"] == "state"
    assert body["count"] == 1
    assert body["projects"][0]["project_id"] == PROJECT
    assert body["versioning"] is True
    assert {"verb": "provision", "project_ids": [PROJECT]} in service.calls


def test_provision_without_project_ids_requires_an_admin(
    client: TestClient, service: FakeStateBackendService
):
    _principal(client, EDITOR)  # editors may not touch OTHER people's projects

    response = client.post("/api/state/backends/provision", json={})

    assert response.status_code == 403
    assert response.json()["detail"]["error_class"] == "state_backend_admin_required"
    assert all(call["verb"] != "provision" for call in service.calls)

    _principal(client, ADMIN)
    allowed = client.post("/api/state/backends/provision", json={})
    assert allowed.status_code == 200
    assert {"verb": "provision", "project_ids": None} in service.calls


def test_provision_denies_a_project_the_caller_cannot_edit(
    client: TestClient, service: FakeStateBackendService, monkeypatch: pytest.MonkeyPatch
):
    async def deny(workspace_id: str, user: Dict[str, Any]) -> bool:
        return False

    monkeypatch.setattr(state_router, "check_edit_permissions", deny)

    response = client.post(
        "/api/state/backends/provision", json={"project_ids": [PROJECT]}
    )

    assert response.status_code == 403
    assert response.json()["detail"]["error_class"] == "state_backend_forbidden"
    assert all(call["verb"] != "provision" for call in service.calls)


def test_provision_never_fakes_success_when_storage_is_down(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    down = FakeStateBackendService(provision_ok=False)
    monkeypatch.setattr(state_backend, "state_backend_service", down)

    response = client.post(
        "/api/state/backends/provision", json={"project_ids": [PROJECT]}
    )

    assert response.status_code == 503
    assert response.json()["detail"]["error_class"] == "state_backend_provision_failed"


# ---------------------------------------------------------------------------
# Describe
# ---------------------------------------------------------------------------


def test_describe_returns_the_secret_free_block_and_the_lock_mode(
    client: TestClient, service: FakeStateBackendService
):
    response = client.get(f"/api/state/{PROJECT}/backend")

    assert response.status_code == 200
    body = response.json()
    assert body["project_id"] == PROJECT
    assert body["lock_mode"] == "s3-native-lockfile"
    assert body["versioning"] is True
    assert body["key_template"].startswith("iacgenie/states/")
    assert "use_lockfile               = true" in body["backend_hcl"]
    # The rendered block never carries credentials.
    lowered = body["backend_hcl"].lower()
    for forbidden in ("access_key", "secret", "password"):
        assert forbidden not in lowered


def test_describe_unknown_project_is_a_404(
    client: TestClient, service: FakeStateBackendService
):
    response = client.get("/api/state/proj-nobody/backend")

    assert response.status_code == 404
    assert response.json()["detail"]["error_class"] == "state_backend_not_found"


# ---------------------------------------------------------------------------
# Mutation
# ---------------------------------------------------------------------------


def test_patch_flips_the_switch_and_returns_the_refreshed_description(
    client: TestClient, service: FakeStateBackendService
):
    response = client.patch(f"/api/state/{PROJECT}/backend", json={"enabled": False})

    assert response.status_code == 200
    body = response.json()
    assert body["project_id"] == PROJECT
    assert body["lock_mode"] == "s3-native-lockfile"
    assert {
        "verb": "set",
        "project_id": PROJECT,
        "enabled": False,
        "key_prefix": "iacgenie/states",
    } in service.calls


def test_patch_accepts_a_clean_key_prefix(client: TestClient, service: FakeStateBackendService):
    response = client.patch(
        f"/api/state/{PROJECT}/backend", json={"key_prefix": "org-a/tofu_v2"}
    )

    assert response.status_code == 200
    assert {
        "verb": "set",
        "project_id": PROJECT,
        "enabled": True,
        "key_prefix": "org-a/tofu_v2",
    } in service.calls


@pytest.mark.parametrize(
    "bad_prefix",
    ["../../etc", "with space", "semi;colon", "*", "", "/", "quote'\""],
)
def test_patch_rejects_any_key_prefix_outside_the_allow_list(
    client: TestClient, service: FakeStateBackendService, bad_prefix: str
):
    response = client.patch(
        f"/api/state/{PROJECT}/backend", json={"key_prefix": bad_prefix}
    )

    assert response.status_code == 400
    assert response.json()["detail"]["error_class"] == "state_backend_invalid_key_prefix"
    assert all(call["verb"] != "set" for call in service.calls)


def test_patch_with_no_fields_is_rejected(client: TestClient, service: FakeStateBackendService):
    response = client.patch(f"/api/state/{PROJECT}/backend", json={})

    assert response.status_code == 400
    assert response.json()["detail"]["error_class"] == "state_backend_update_empty"


def test_patch_unknown_project_is_a_404(client: TestClient, service: FakeStateBackendService):
    response = client.patch("/api/state/proj-nobody/backend", json={"enabled": True})

    assert response.status_code == 404
    assert response.json()["detail"]["error_class"] == "state_backend_not_found"


def test_patch_requires_edit_rights(client: TestClient, monkeypatch: pytest.MonkeyPatch):
    async def deny(workspace_id: str, user: Dict[str, Any]) -> bool:
        return False

    monkeypatch.setattr(state_router, "check_edit_permissions", deny)

    response = client.patch(f"/api/state/{PROJECT}/backend", json={"enabled": False})

    assert response.status_code == 403
    assert response.json()["detail"]["error_class"] == "state_backend_forbidden"


# ---------------------------------------------------------------------------
# Legacy routes still resolve (no collateral damage from the insertion)
# ---------------------------------------------------------------------------


def test_pre_existing_session_routes_are_unchanged(client: TestClient):
    """``/{session_id}`` still answers for REAL session ids."""

    class FakeState:
        session_id = "sess-1"
        current_phase = type("Phase", (), {"value": "generating"})()
        user_request = "build me a vpc"
        last_error = None
        last_error_class = None
        retry_counts: Dict[str, int] = {}
        approvals: Dict[str, bool] = {}
        started_at = None

    monkeypatched = setattr  # readability
    monkeypatched(
        state_router.state_repository, "load_state", lambda session_id: FakeState()
    )

    response = client.get("/api/state/sess-1")

    assert response.status_code == 200
    assert response.json()["session_id"] == "sess-1"


# ---------------------------------------------------------------------------
# Persistence surface (F2.1 §6) - same rows, dashboard-friendly spelling
# ---------------------------------------------------------------------------


def test_persistence_state_summary_projects_the_shared_helper(
    service: FakeStateBackendService, monkeypatch: pytest.MonkeyPatch
):
    """``GET /api/persistence/state-summary`` must agree with the state router."""
    import routers.persistence as persistence_router

    monkeypatch.setattr(state_backend, "state_backend_service", service)
    app = FastAPI()
    app.include_router(persistence_router.router)
    app.dependency_overrides[verify_access_token] = lambda: EDITOR
    persistence_client = TestClient(app, raise_server_exceptions=False)

    response = persistence_client.get("/api/persistence/state-summary")

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert body["count"] == 1
    assert body["projects"] == [
        {
            "project_id": PROJECT,
            "name": "Web stack",
            "state_backend_enabled": True,
            "bucket": "state",
            "key_prefix": "iacgenie/states",
            "versioning": True,
        }
    ]
