# SPDX-License-Identifier: MPL-2.0
"""Router-level tests for ST-6 ``PUT /api/cloud-credentials/{project_id}/{cred_id}``.

Doubling strategy cloned from tests/test_sim_policy_endpoint.py: no database, no
real OpenBao. The seams are neutralised the same way the sibling suite does it:

  * authentication - ``app.dependency_overrides[verify_access_token]`` returns a
    canned admin user (``config/roles.py`` maps ``admin`` -> ``platform-admin``,
    so ``require_admin_or_owner`` passes);
  * the db adapter - a recording double answers ``get_cloud_credentials`` with a
    canned row and records every update/delete call;
  * the secret manager - ``_secret_manager`` is monkeypatched to an in-memory
    OpenBao double keyed by ``(tenant_id, secret_name, provider)``.

The headline test pins the CONFIRMED data-loss fix: a metadata-only PUT (empty
``credentials``) must preserve the stored secret instead of wiping it.

Run with::

    cd platform/backend && python3 -m pytest tests/test_cloud_credentials_router.py -q
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # platform/backend

import routers.cloud_credentials as cloud_credentials_mod  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from modules.secret_store.exceptions import (  # noqa: E402
    SecretNotFoundError,
    SecretAlreadyExistsError,
)

UID = "uid-alice"
PROJECT_ID = "proj-1"
CRED_ID = "cred-1"

SECRET_ACCESS_KEY = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"


# ---------------------------------------------------------------------------
# doubles
# ---------------------------------------------------------------------------


class FakeSecretManager:
    """In-memory OpenBao double keyed by (tenant, name, provider)."""

    def __init__(self):
        self.store = {}  # (tenant_id, secret_name, provider) -> str value
        self.deleted = []

    def create_secret(self, tenant_id, secret_name, value, secret_type="generic",
                      metadata=None, ttl_minutes=None, provider=None):
        key = (tenant_id, secret_name, provider)
        if key in self.store:
            raise SecretAlreadyExistsError(secret_name=secret_name, user_id=tenant_id)
        self.store[key] = value

    def read_secret(self, tenant_id, secret_name, provider=None):
        key = (tenant_id, secret_name, provider)
        if key not in self.store:
            raise SecretNotFoundError(secret_name=secret_name, user_id=tenant_id)
        return SimpleNamespace(value=self.store[key], metadata={}, created_at=None, updated_at=None)

    def delete_secret(self, tenant_id, secret_name, provider=None):
        key = (tenant_id, secret_name, provider)
        if key not in self.store:
            raise SecretNotFoundError(secret_name=secret_name, user_id=tenant_id)
        del self.store[key]
        self.deleted.append(key)


class FakeAdapter:
    """DB adapter double: canned credential row + recording update/delete."""

    def __init__(self, existing=True):
        self.existing = existing
        self.update_calls = []   # (uid, project_id, cred_id, payload)
        self.delete_calls = []
        self.create_calls = []

    async def get_cloud_credentials(self, uid, project_id, cred_id):
        if not self.existing:
            return None
        return {
            "id": cred_id,
            "name": "prod-aws",
            "provider": "aws",
            "is_active": True,
            "metadata": {"name": "prod-aws", "region": "us-east-1"},
            "created_at": None,
            "updated_at": None,
        }

    async def create_cloud_credentials(self, uid, project_id, payload):
        self.create_calls.append((uid, project_id, payload))
        return CRED_ID

    async def update_cloud_credentials(self, uid, project_id, cred_id, payload):
        self.update_calls.append((uid, project_id, cred_id, payload))
        return True

    async def delete_cloud_credentials(self, uid, project_id, cred_id):
        self.delete_calls.append((uid, project_id, cred_id))
        return True


# ---------------------------------------------------------------------------
# fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def fake_sm(monkeypatch):
    sm = FakeSecretManager()
    monkeypatch.setattr(cloud_credentials_mod, "_secret_manager", lambda: sm)
    return sm


@pytest.fixture()
def fake_adapter():
    return FakeAdapter(existing=True)


@pytest.fixture()
def client(fake_adapter, fake_sm):
    app = FastAPI()
    app.include_router(cloud_credentials_mod.router)
    app.dependency_overrides[verify_access_token] = lambda: {"uid": UID, "role": "admin"}
    app.dependency_overrides[cloud_credentials_mod.get_db] = lambda: fake_adapter
    return TestClient(app)


def _create(client):
    resp = client.post(
        f"/api/cloud-credentials/{PROJECT_ID}",
        json={
            "name": "prod-aws",
            "provider": "aws",
            "region": "us-east-1",
            "credentials": {
                "accessKeyId": "AKIAIOSFODNN7EXAMPLE",
                "secretAccessKey": SECRET_ACCESS_KEY,
            },
        },
    )
    assert resp.status_code == 201, resp.text
    return resp


def _put(client, **overrides):
    body = {
        "name": "renamed-ok",
        "provider": "aws",
        "region": "us-west-2",
        "credentials": {},
    }
    body.update(overrides)
    return client.put(f"/api/cloud-credentials/{PROJECT_ID}/{CRED_ID}", json=body)


# ---------------------------------------------------------------------------
# tests
# ---------------------------------------------------------------------------


def test_put_metadata_only_preserves_stored_secret(client, fake_sm):
    """THE data-loss regression: empty credentials on PUT must not wipe."""
    _create(client)
    assert fake_sm.store[(UID, "prod-aws", "aws")]  # seeded

    resp = _put(client)
    assert resp.status_code == 200, resp.text

    stored = json.loads(fake_sm.store[(UID, "renamed-ok", "aws")])
    assert stored["secretAccessKey"] == SECRET_ACCESS_KEY
    assert stored["accessKeyId"] == "AKIAIOSFODNN7EXAMPLE"

    # Metadata (Postgres) update received the renamed payload too.
    db_double = client.app.dependency_overrides[cloud_credentials_mod.get_db]()
    assert db_double.update_calls, "update_cloud_credentials was never called"
    payload = db_double.update_calls[-1][3]
    assert payload["name"] == "renamed-ok"
    assert payload["metadata"]["region"] == "us-west-2"


def test_put_blank_secret_field_keeps_stored_value(client, fake_sm):
    _create(client)
    resp = _put(client, credentials={"secretAccessKey": "   "})
    assert resp.status_code == 200, resp.text

    stored = json.loads(fake_sm.store[(UID, "renamed-ok", "aws")])
    assert stored["secretAccessKey"] == SECRET_ACCESS_KEY


def test_put_new_secret_replaces_stored(client, fake_sm):
    _create(client)
    rotated = "NewRotatedSecretValue/123456789"
    resp = _put(client, credentials={"secretAccessKey": rotated})
    assert resp.status_code == 200, resp.text

    stored = json.loads(fake_sm.store[(UID, "renamed-ok", "aws")])
    assert stored["secretAccessKey"] == rotated
    # Non-secret stored fields survive rotation.
    assert stored["accessKeyId"] == "AKIAIOSFODNN7EXAMPLE"


def test_put_rename_moves_secret_with_merged_value(client, fake_sm):
    _create(client)
    resp = _put(client, name="prod-aws-v2", credentials={})
    assert resp.status_code == 200, resp.text

    stored = json.loads(fake_sm.store[(UID, "prod-aws-v2", "aws")])
    assert stored["secretAccessKey"] == SECRET_ACCESS_KEY
    assert (UID, "prod-aws", "aws") in fake_sm.deleted


def test_put_missing_credential_returns_404(monkeypatch, fake_sm):
    app = FastAPI()
    app.include_router(cloud_credentials_mod.router)
    app.dependency_overrides[verify_access_token] = lambda: {"uid": UID, "role": "admin"}
    app.dependency_overrides[cloud_credentials_mod.get_db] = lambda: FakeAdapter(existing=False)
    client = TestClient(app)

    resp = client.put(
        f"/api/cloud-credentials/{PROJECT_ID}/nope",
        json={"name": "x", "provider": "aws", "region": "us-east-1", "credentials": {}},
    )
    assert resp.status_code == 404
