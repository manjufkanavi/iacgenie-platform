# SPDX-License-Identifier: MPL-2.0
"""T1 prompt-suggestions endpoint — router-level tests (no DB, no network, no litellm).

Strategy cloned from ``tests/unit/test_cost_api.py``: build a MINIMAL FastAPI app
containing only :mod:`routers.prompt_suggestions`, then neutralise the three seams:

  * authentication — ``app.dependency_overrides[verify_access_token]`` hands back a
    canned user, so no Keycloak/JWT machinery is dragged into a unit test;
  * the DB adapter — ``monkeypatch.setattr("app_factory.db_provider", FakeDbProvider)``
    returns canned model configs or empty lists;
  * litellm — ``monkeypatch.setattr("litellm.acompletion", fake_acompletion)`` returns
    canned JSON responses or raises exceptions.

Nothing here touches a socket: model configs come from fakes, LLM responses from stubs.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_prompt_suggestions_api.py -q
"""

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # platform/backend

import routers.prompt_suggestions as prompt_suggestions  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402

TEST_USER = {"uid": "uid-prompt-tester", "email": "prompt@example.com", "role": "admin"}

VALID_MODEL_CONFIG = {
    "provider": "openai",
    "model_name": "gpt-4",
    "api_key": "sk-test-key",
    "base_url": "https://api.openai.com/v1",
    "max_tokens": 400,
    "temperature": 0.2,
    "timeout": 8.0,
}

VALID_SUGGESTIONS_JSON = """[
  {"label":"EKS cluster","template":"Deploy an EKS cluster","category":"compute"},
  {"label":"S3 bucket","template":"Create an S3 bucket","category":"storage"}
]"""


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeDbProvider:
    """Just enough SQL for the prompt-suggestions router's two queries."""

    def __init__(
        self,
        model_configs: Optional[List[Dict[str, Any]]] = None,
        single_config: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.model_configs = model_configs or []
        self.single_config = single_config
        # Call recording for resolution-order assertions (test 9)
        self.get_calls: List[Dict[str, Any]] = []
        self.list_calls: List[Dict[str, Any]] = []

    async def get_model_config(self, uid: str, project_id: str, config_id: str):
        """Return single_config if provided, else None. Records the call."""
        self.get_calls.append({"uid": uid, "project_id": project_id, "config_id": config_id})
        return self.single_config

    async def list_model_configs(self, uid: str, project_id: str) -> List[Dict[str, Any]]:
        """Return model_configs list. Records the call."""
        self.list_calls.append({"uid": uid, "project_id": project_id})
        return self.model_configs


class FakeCompletionResponse:
    """Stub for litellm.ModelResponse."""

    def __init__(self, content: str):
        self.choices = [type("Choice", (), {"message": type("Message", (), {"content": content})})()]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _build_app(db_provider: Any = None) -> FastAPI:
    app = FastAPI()
    app.include_router(prompt_suggestions.router)
    app.dependency_overrides[verify_access_token] = lambda: dict(TEST_USER)
    return app


@pytest.fixture()
def client_with_auth() -> TestClient:
    """Authenticated client with no model configs (degraded path)."""
    return TestClient(_build_app())


@pytest.fixture()
def client_without_auth() -> TestClient:
    """Unauthenticated client (401 path)."""
    app = FastAPI()
    app.include_router(prompt_suggestions.router)
    # NO dependency_overrides → verify_access_token will fail → 401
    return TestClient(app)


# ---------------------------------------------------------------------------
# Happy Path (Test Cases 1, 3)
# ---------------------------------------------------------------------------


def test_happy_path_returns_valid_suggestions(client_with_auth: TestClient, monkeypatch):
    """Test 1: Fake acompletion returns valid JSON array → 200, suggestions parsed, degraded None, kwargs asserted."""
    fake_db = FakeDbProvider(model_configs=[VALID_MODEL_CONFIG])
    monkeypatch.setattr("app_factory.db_provider", fake_db)

    captured_kwargs = {}

    async def fake_acompletion(**kwargs):
        captured_kwargs.update(kwargs)
        return FakeCompletionResponse(VALID_SUGGESTIONS_JSON)

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    response = client_with_auth.post(
        "/api/prompt-suggestions",
        json={
            "prompt": "eks",
            "project_id": "proj-123",
            "model_config_id": None,
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["degraded"] is None
    assert len(body["suggestions"]) == 2
    assert body["suggestions"][0]["label"] == "EKS cluster"
    assert body["suggestions"][1]["category"] == "storage"

    # Assert acompletion kwargs (§4.4 params)
    assert captured_kwargs["temperature"] == 0.2
    assert captured_kwargs["max_tokens"] == 300
    assert captured_kwargs["timeout"] == 20.0
    assert captured_kwargs["num_retries"] == 0
    assert captured_kwargs["chat_template_kwargs"] == {"enable_thinking": False}
    # response_format deliberately ABSENT: json_object mode conflicts with the
    # JSON-array persona contract (see services/prompt_suggestions.py NOTE).
    assert "response_format" not in captured_kwargs
    assert "api_base" in captured_kwargs  # effective_base_url applied


def test_partial_validity_drops_invalid_items(client_with_auth: TestClient, monkeypatch):
    """Test 3: 2 good items + 1 bad → 200 with 2 good items, degraded None."""
    fake_db = FakeDbProvider(model_configs=[VALID_MODEL_CONFIG])
    monkeypatch.setattr("app_factory.db_provider", fake_db)

    mixed_json = """[
      {"label":"Good 1","template":"Template 1","category":"compute"},
      {"label":"","template":"Bad 2","category":"compute"},
      {"label":"Good 3","template":"Template 3","category":"storage"}
    ]"""

    async def fake_acompletion(**kwargs):
        return FakeCompletionResponse(mixed_json)

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    response = client_with_auth.post(
        "/api/prompt-suggestions",
        json={"prompt": "test", "project_id": "proj-123"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["degraded"] is None
    assert len(body["suggestions"]) == 2  # Only the 2 valid items
    assert body["suggestions"][0]["label"] == "Good 1"
    assert body["suggestions"][1]["label"] == "Good 3"


# ---------------------------------------------------------------------------
# Malformed JSON (Test Case 2)
# ---------------------------------------------------------------------------


def test_malformed_json_returns_empty_with_degraded(client_with_auth: TestClient, monkeypatch):
    """Test 2: Malformed JSON from model → 200, suggestions == [], degraded == 'malformed_json'."""
    fake_db = FakeDbProvider(model_configs=[VALID_MODEL_CONFIG])
    monkeypatch.setattr("app_factory.db_provider", fake_db)

    async def fake_acompletion(**kwargs):
        return FakeCompletionResponse("sorry, I can't help with that")

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    response = client_with_auth.post(
        "/api/prompt-suggestions",
        json={"prompt": "test", "project_id": "proj-123"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["suggestions"] == []
    assert body["degraded"] == "malformed_json"


def test_object_wrapper_tolerated(client_with_auth: TestClient, monkeypatch):
    """Model emits {"suggestions": [...]} instead of a bare array → still parsed."""
    fake_db = FakeDbProvider(model_configs=[VALID_MODEL_CONFIG])
    monkeypatch.setattr("app_factory.db_provider", fake_db)

    wrapped = json.dumps({"suggestions": json.loads(VALID_SUGGESTIONS_JSON)})

    async def fake_acompletion(**kwargs):
        return FakeCompletionResponse(wrapped)

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    response = client_with_auth.post(
        "/api/prompt-suggestions",
        json={"prompt": "test", "project_id": "proj-123"},
    )

    assert response.status_code == 200
    body = response.json()
    assert len(body["suggestions"]) >= 1
    assert body["degraded"] is None



# ---------------------------------------------------------------------------
# Unauthenticated (Test Case 4)
# ---------------------------------------------------------------------------


def test_unauthenticated_returns_401(client_without_auth: TestClient):
    """Test 4: No auth override → 401."""
    response = client_without_auth.post(
        "/api/prompt-suggestions",
        json={"prompt": "test"},
    )

    assert response.status_code == 401


# ---------------------------------------------------------------------------
# No Model Config (Test Case 5)
# ---------------------------------------------------------------------------


def test_no_model_config_returns_degraded_and_never_calls_acompletion(client_with_auth: TestClient, monkeypatch):
    """Test 5: Fake db returns [] → 200, degraded == 'no_model_config', acompletion NEVER called."""
    fake_db = FakeDbProvider(model_configs=[])
    monkeypatch.setattr("app_factory.db_provider", fake_db)

    acompletion_called = False

    async def fake_acompletion(**kwargs):
        nonlocal acompletion_called
        acompletion_called = True
        return FakeCompletionResponse(VALID_SUGGESTIONS_JSON)

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    response = client_with_auth.post(
        "/api/prompt-suggestions",
        json={"prompt": "test", "project_id": "proj-123"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["suggestions"] == []
    assert body["degraded"] == "no_model_config"
    assert not acompletion_called, "acompletion should NEVER be called when no model config exists"


# ---------------------------------------------------------------------------
# Prompt Length Cap (Test Case 6)
# ---------------------------------------------------------------------------


def test_prompt_501_chars_returns_422(client_with_auth: TestClient):
    """Test 6a: {"prompt": "x"*501} → 422."""
    response = client_with_auth.post(
        "/api/prompt-suggestions",
        json={"prompt": "x" * 501, "project_id": "proj-123"},
    )

    assert response.status_code == 422


def test_prompt_empty_string_returns_422(client_with_auth: TestClient):
    """Test 6b: {"prompt": ""} → 422 (min_length)."""
    response = client_with_auth.post(
        "/api/prompt-suggestions",
        json={"prompt": "", "project_id": "proj-123"},
    )

    assert response.status_code == 422


def test_prompt_whitespace_only_returns_200_empty(client_with_auth: TestClient, monkeypatch):
    """Test 6c: Whitespace-only → 200 empty (stripped server-side)."""
    fake_db = FakeDbProvider(model_configs=[VALID_MODEL_CONFIG])
    monkeypatch.setattr("app_factory.db_provider", fake_db)

    async def fake_acompletion(**kwargs):
        return FakeCompletionResponse(VALID_SUGGESTIONS_JSON)

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    response = client_with_auth.post(
        "/api/prompt-suggestions",
        json={"prompt": "   ", "project_id": "proj-123"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["suggestions"] == []
    assert body["degraded"] is None


# ---------------------------------------------------------------------------
# Model Call Raises (Test Cases 7, 8)
# ---------------------------------------------------------------------------


def test_connection_error_returns_model_error(client_with_auth: TestClient, monkeypatch):
    """Test 7: Fake acompletion raises ConnectionError → 200, degraded == 'model_error'."""
    fake_db = FakeDbProvider(model_configs=[VALID_MODEL_CONFIG])
    monkeypatch.setattr("app_factory.db_provider", fake_db)

    async def fake_acompletion(**kwargs):
        raise ConnectionError("Connection refused")

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    response = client_with_auth.post(
        "/api/prompt-suggestions",
        json={"prompt": "test", "project_id": "proj-123"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["suggestions"] == []
    assert body["degraded"] == "model_error"


def test_timeout_error_returns_timeout(client_with_auth: TestClient, monkeypatch):
    """Test 8: Timeout-shaped error → degraded == 'timeout'."""
    fake_db = FakeDbProvider(model_configs=[VALID_MODEL_CONFIG])
    monkeypatch.setattr("app_factory.db_provider", fake_db)

    async def fake_acompletion(**kwargs):
        raise TimeoutError("Request timed out after 8 seconds")

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    response = client_with_auth.post(
        "/api/prompt-suggestions",
        json={"prompt": "test", "project_id": "proj-123"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["suggestions"] == []
    assert body["degraded"] == "timeout"


# ---------------------------------------------------------------------------
# Resolution Order (Test Case 9)
# ---------------------------------------------------------------------------


def test_resolution_order_get_then_list(client_with_auth: TestClient, monkeypatch):
    """Test 9: model_config_id given → get_model_config called with (uid, project_id, config_id); no id → list_model_configs first row used."""
    # Case A: model_config_id provided → get_model_config called
    single_config = VALID_MODEL_CONFIG
    fake_db_a = FakeDbProvider(single_config=single_config)
    monkeypatch.setattr("app_factory.db_provider", fake_db_a)

    async def fake_acompletion(**kwargs):
        return FakeCompletionResponse(VALID_SUGGESTIONS_JSON)

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    response_a = client_with_auth.post(
        "/api/prompt-suggestions",
        json={
            "prompt": "test",
            "project_id": "proj-123",
            "model_config_id": "cfg-456",
        },
    )

    assert response_a.status_code == 200
    body_a = response_a.json()
    assert body_a["degraded"] is None
    assert len(body_a["suggestions"]) > 0

    # Case A resolution-order assertions: get_model_config called EXACTLY ONCE with
    # (uid=TEST_USER["uid"], project_id="proj-123", config_id="cfg-456")
    assert len(fake_db_a.get_calls) == 1
    assert fake_db_a.get_calls[0] == {
        "uid": TEST_USER["uid"],
        "project_id": "proj-123",
        "config_id": "cfg-456",
    }

    # Case B: no model_config_id → list_model_configs first row used
    fake_db_b = FakeDbProvider(model_configs=[VALID_MODEL_CONFIG])
    monkeypatch.setattr("app_factory.db_provider", fake_db_b)

    response_b = client_with_auth.post(
        "/api/prompt-suggestions",
        json={"prompt": "test", "project_id": "proj-123"},
    )

    assert response_b.status_code == 200
    body_b = response_b.json()
    assert body_b["degraded"] is None
    assert len(body_b["suggestions"]) > 0

    # Case B resolution-order assertions: list_model_configs called with
    # (uid=TEST_USER["uid"], project_id="proj-123"); get_model_config NOT called.
    assert len(fake_db_b.list_calls) == 1
    assert fake_db_b.list_calls[0] == {"uid": TEST_USER["uid"], "project_id": "proj-123"}
    assert fake_db_b.get_calls == []
