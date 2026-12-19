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
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # platform/backend

import routers.pipeline  # noqa: E402  (imported eagerly so patches land on the same module object)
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


@pytest.fixture(autouse=True)
def _disable_catalog_guardrail(monkeypatch):
    """T6 guardrail is exercised in test_suggestion_guardrail.py; neutralize it here so the
    router/parse/degradation tests are unaffected (fail-open == filter skipped)."""
    monkeypatch.setattr("services.prompt_suggestions.load_catalog", lambda *a, **k: None)
    import services.prompt_suggestions as ps
    ps.reset_guardrail_index_cache()


@pytest.fixture(autouse=True)
def _reset_t7_caches():
    """T7 hygiene: prefix/digest caches never leak across tests in this file."""
    import services.prompt_suggestions as ps
    ps.reset_prefix_cache()
    ps.reset_digest_cache()
    yield
    ps.reset_prefix_cache()
    ps.reset_digest_cache()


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


class _CapturingService:
    """AsyncMock-style stand-in for routers.prompt_suggestions.generate_prompt_suggestions."""

    def __init__(self):
        self.calls = []

    async def __call__(self, prompt, model_config, provider="aws", cm_tool="none", output_type="opentofu"):
        self.calls.append({"prompt": prompt, "provider": provider, "cm_tool": cm_tool, "output_type": output_type})
        return ([{"label": "X", "template": "T", "category": "compute"}], None)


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
    assert captured_kwargs["max_tokens"] == 200
    assert captured_kwargs["timeout"] == 4.0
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


# ---------------------------------------------------------------------------
# Card T1: preference-aware suggestions (provider / cm_tool / output_type)
# ---------------------------------------------------------------------------


def _wire_happy(monkeypatch) -> TestClient:
    """Auth'd client whose FakeDbProvider resolves exactly one valid model config."""
    monkeypatch.setattr("app_factory.db_provider", FakeDbProvider(model_configs=[VALID_MODEL_CONFIG]))
    return TestClient(_build_app())


def test_backward_compatible_old_body_defaults(monkeypatch):
    """New test 1: OLD body (no new fields) behaves as today — defaults aws/none/opentofu."""
    client = _wire_happy(monkeypatch)

    captured: Dict[str, Any] = {}

    async def fake_acompletion(**kwargs):
        captured.update(kwargs)
        return FakeCompletionResponse(VALID_SUGGESTIONS_JSON)

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    response = client.post(
        "/api/prompt-suggestions",
        json={"prompt": "eks", "project_id": "proj-123"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["degraded"] is None
    assert len(body["suggestions"]) == 2

    user_msg = captured["messages"][1]["content"]
    assert "Cloud provider: aws" in user_msg
    assert "Configuration management: none" in user_msg
    assert "Output type: opentofu" in user_msg

    system_msg = captured["messages"][0]["content"]
    assert "multi-cloud" in system_msg
    # The 'none' persona forbids CM jargon. (Tool NAMES appear inside the prohibition
    # clause itself, so assert on distinctive CM vocabulary instead of the raw names.)
    assert "NO configuration-management tool elected" in system_msg
    for token in ("playbook", "cookbook", "recipe", "handler"):
        assert token not in system_msg.lower(), f"{token} leaked into the none-persona"


def test_new_optional_fields_accepted_and_forwarded(monkeypatch):
    """New test 2: provider/cm_tool/output_type hints flow through to the messages."""
    client = _wire_happy(monkeypatch)

    captured: Dict[str, Any] = {}

    async def fake_acompletion(**kwargs):
        captured.update(kwargs)
        return FakeCompletionResponse(VALID_SUGGESTIONS_JSON)

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    response = client.post(
        "/api/prompt-suggestions",
        json={
            "prompt": "  eks cluster  ",
            "project_id": "proj-123",
            "provider": "gcp",
            "cm_tool": "ansible",
            "output_type": "kubernetes",
        },
    )

    assert response.status_code == 200, response.text
    user_msg = captured["messages"][1]["content"]
    assert "Cloud provider: gcp" in user_msg
    assert "Configuration management: ansible" in user_msg
    assert "Output type: kubernetes" in user_msg
    assert "eks cluster" in user_msg  # stripped prompt reaches the USER message

    system_msg = captured["messages"][0]["content"]
    assert "Compute Engine" in system_msg  # GCP whitelist
    assert "Ansible" in system_msg  # CM vocabulary


def test_cm_tool_client_hint_wins_over_project_row(client_with_auth: TestClient, monkeypatch):
    """New test 3: precedence — client cm_tool hint beats the project row; helper NOT called."""
    monkeypatch.setattr("app_factory.db_provider", FakeDbProvider(model_configs=[VALID_MODEL_CONFIG]))
    mock_resolve = AsyncMock(return_value="chef")
    monkeypatch.setattr("routers.pipeline._resolve_project_cm_tool", mock_resolve)
    svc = _CapturingService()
    monkeypatch.setattr("routers.prompt_suggestions.generate_prompt_suggestions", svc)

    response = client_with_auth.post(
        "/api/prompt-suggestions",
        json={"prompt": "eks", "project_id": "proj-123", "cm_tool": "puppet"},
    )

    assert response.status_code == 200
    assert svc.calls[-1]["cm_tool"] == "puppet"
    mock_resolve.assert_not_awaited()


def test_cm_tool_resolved_from_project_when_absent(client_with_auth: TestClient, monkeypatch):
    """New test 4: no cm_tool hint → project row fills in via _resolve_project_cm_tool."""
    monkeypatch.setattr("app_factory.db_provider", FakeDbProvider(model_configs=[VALID_MODEL_CONFIG]))
    mock_resolve = AsyncMock(return_value="ansible")
    monkeypatch.setattr("routers.pipeline._resolve_project_cm_tool", mock_resolve)
    svc = _CapturingService()
    monkeypatch.setattr("routers.prompt_suggestions.generate_prompt_suggestions", svc)

    response = client_with_auth.post(
        "/api/prompt-suggestions",
        json={"prompt": "eks", "project_id": "proj-123"},
    )

    assert response.status_code == 200
    assert svc.calls[-1]["cm_tool"] == "ansible"
    mock_resolve.assert_awaited_once_with("proj-123")


def test_cm_tool_resolution_failure_degrades_to_none(client_with_auth: TestClient, monkeypatch):
    """New test 5: HTTPException 422 from a corrupt election is swallowed → cm_tool 'none', never 422 out."""
    monkeypatch.setattr("app_factory.db_provider", FakeDbProvider(model_configs=[VALID_MODEL_CONFIG]))
    mock_resolve = AsyncMock(
        side_effect=HTTPException(
            status_code=422,
            detail={"error": "VALIDATION_ERROR", "code": "UNSUPPORTED_CM_TOOL"},
        )
    )
    monkeypatch.setattr("routers.pipeline._resolve_project_cm_tool", mock_resolve)
    svc = _CapturingService()
    monkeypatch.setattr("routers.prompt_suggestions.generate_prompt_suggestions", svc)

    response = client_with_auth.post(
        "/api/prompt-suggestions",
        json={"prompt": "eks", "project_id": "proj-123"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["degraded"] is None
    assert svc.calls[-1]["cm_tool"] == "none"


def test_provider_from_project_row(client_with_auth: TestClient, monkeypatch):
    """New test 6: projects.cloud wins over an absent hint; azure persona applied."""
    monkeypatch.setattr("app_factory.db_provider", FakeDbProvider(model_configs=[VALID_MODEL_CONFIG]))
    monkeypatch.setattr(
        "routers.prompt_suggestions._resolve_project_cloud", AsyncMock(return_value="azure")
    )

    captured: Dict[str, Any] = {}

    async def fake_acompletion(**kwargs):
        captured.update(kwargs)
        return FakeCompletionResponse(VALID_SUGGESTIONS_JSON)

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    response = client_with_auth.post(
        "/api/prompt-suggestions",
        json={"prompt": "vm", "project_id": "proj-123"},
    )

    assert response.status_code == 200
    assert "- Cloud provider: azure" in captured["messages"][1]["content"]
    assert "Virtual Machines" in captured["messages"][0]["content"]  # Azure whitelist


def test_provider_hint_fallback_when_project_unreadable(client_with_auth: TestClient, monkeypatch):
    """New test 7: unreadable project row → client hint fills in; no hint → default 'aws'."""
    monkeypatch.setattr("app_factory.db_provider", FakeDbProvider(model_configs=[VALID_MODEL_CONFIG]))
    monkeypatch.setattr(
        "routers.prompt_suggestions._resolve_project_cloud", AsyncMock(return_value=None)
    )
    svc = _CapturingService()
    monkeypatch.setattr("routers.prompt_suggestions.generate_prompt_suggestions", svc)

    response_a = client_with_auth.post(
        "/api/prompt-suggestions",
        json={"prompt": "eks", "project_id": "proj-123", "provider": "gcp"},
    )
    assert response_a.status_code == 200
    assert svc.calls[-1]["provider"] == "gcp"

    response_b = client_with_auth.post(
        "/api/prompt-suggestions",
        json={"prompt": "eks", "project_id": "proj-123"},
    )
    assert response_b.status_code == 200
    assert svc.calls[-1]["provider"] == "aws"


def test_invalid_hints_normalized_or_ignored(client_with_auth: TestClient, monkeypatch):
    """New test 8: hints are strip()+lower()'d; invalid hints are ignored leniently (never 422)."""
    monkeypatch.setattr("app_factory.db_provider", FakeDbProvider(model_configs=[VALID_MODEL_CONFIG]))
    svc = _CapturingService()
    monkeypatch.setattr("routers.prompt_suggestions.generate_prompt_suggestions", svc)
    # No adapter in the unit-test env → both project reads degrade to hints/defaults.

    response = client_with_auth.post(
        "/api/prompt-suggestions",
        json={"prompt": "eks", "project_id": "proj-123", "provider": "GCP "},
    )
    assert response.status_code == 200
    assert svc.calls[-1]["provider"] == "gcp"

    response = client_with_auth.post(
        "/api/prompt-suggestions",
        json={"prompt": "eks", "project_id": "proj-123", "provider": "oracle"},
    )
    assert response.status_code == 200
    assert svc.calls[-1]["provider"] == "aws"

    response = client_with_auth.post(
        "/api/prompt-suggestions",
        json={"prompt": "eks", "project_id": "proj-123", "cm_tool": "Chef"},
    )
    assert response.status_code == 200
    assert svc.calls[-1]["cm_tool"] == "chef"

    response = client_with_auth.post(
        "/api/prompt-suggestions",
        json={"prompt": "eks", "project_id": "proj-123", "cm_tool": "cfengine"},
    )
    assert response.status_code == 200
    assert svc.calls[-1]["cm_tool"] == "none"


@pytest.mark.parametrize(
    "provider,token",
    [("aws", "EC2"), ("gcp", "Compute Engine"), ("azure", "Virtual Machines")],
)
async def test_persona_mentions_all_three_providers(provider: str, token: str, monkeypatch):
    """New test 9: each provider persona names real services + the multi-cloud role phrase."""
    captured: Dict[str, Any] = {}

    async def fake_acompletion(**kwargs):
        captured.update(kwargs)
        return FakeCompletionResponse(VALID_SUGGESTIONS_JSON)

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    from services.prompt_suggestions import generate_prompt_suggestions

    suggestions, degraded = await generate_prompt_suggestions(
        "test", VALID_MODEL_CONFIG, provider=provider, cm_tool="none", output_type="opentofu"
    )

    assert degraded is None
    assert len(suggestions) == 2
    system_msg = captured["messages"][0]["content"]
    assert token in system_msg
    assert "configuration-management engineer" in system_msg


@pytest.mark.parametrize(
    "cm_tool,tokens",
    [
        ("ansible", ["ansible", "playbook"]),
        ("chef", ["chef", "cookbook", "recipe"]),
        ("puppet", ["puppet", "module", "class"]),
    ],
)
async def test_persona_cm_tool_vocabulary(cm_tool: str, tokens: List[str], monkeypatch):
    """New test 10: each CM persona carries its tool's distinctive vocabulary."""
    captured: Dict[str, Any] = {}

    async def fake_acompletion(**kwargs):
        captured.update(kwargs)
        return FakeCompletionResponse(VALID_SUGGESTIONS_JSON)

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    from services.prompt_suggestions import generate_prompt_suggestions

    suggestions, degraded = await generate_prompt_suggestions(
        "test", VALID_MODEL_CONFIG, provider="aws", cm_tool=cm_tool, output_type="opentofu"
    )

    assert degraded is None
    system_lower = captured["messages"][0]["content"].lower()
    for token in tokens:
        assert token.lower() in system_lower, f"{token} missing from {cm_tool} persona"


async def test_persona_none_carries_no_cm_jargon(monkeypatch):
    """New test 10b: the 'none' persona pushes plain OS-level setup and no CM vocabulary.

    (Raw tool names ARE named in the prohibition clause of the byte-stable persona,
    so this asserts on distinctive CM vocabulary markers instead.)
    """
    captured: Dict[str, Any] = {}

    async def fake_acompletion(**kwargs):
        captured.update(kwargs)
        return FakeCompletionResponse(VALID_SUGGESTIONS_JSON)

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    from services.prompt_suggestions import generate_prompt_suggestions

    suggestions, degraded = await generate_prompt_suggestions(
        "test", VALID_MODEL_CONFIG, provider="aws", cm_tool="none", output_type="opentofu"
    )

    assert degraded is None
    system_lower = captured["messages"][0]["content"].lower()
    assert "cloud-init" in system_lower
    for token in ("playbook", "cookbook", "recipe", "handler"):
        assert token not in system_lower, f"{token} leaked into the none-persona"


def test_system_prompt_byte_stable_per_combo():
    """New test 11: SYSTEM prompt is deterministic per (provider, cm_tool); unknown falls back."""
    from services.prompt_suggestions import _build_system_prompt

    assert _build_system_prompt("aws", "ansible") == _build_system_prompt("aws", "ansible")
    assert _build_system_prompt("aws", "ansible") != _build_system_prompt("aws", "chef")
    assert _build_system_prompt("oracle", "none") == _build_system_prompt("aws", "none")


def test_user_message_tail_layout(client_with_auth: TestClient, monkeypatch):
    """New test 12: SYSTEM first, USER second; dynamic prefs tail lives AFTER the prompt."""
    client = _wire_happy(monkeypatch)

    captured: Dict[str, Any] = {}

    async def fake_acompletion(**kwargs):
        captured.update(kwargs)
        return FakeCompletionResponse(VALID_SUGGESTIONS_JSON)

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)

    response = client.post(
        "/api/prompt-suggestions",
        json={"prompt": "eks", "project_id": "proj-123"},
    )

    assert response.status_code == 200
    messages = captured["messages"]
    assert messages[0]["role"] == "system"
    assert messages[1]["role"] == "user"
    user_content = messages[1]["content"]
    assert user_content.startswith("eks")
    assert user_content.index("eks") < user_content.index("[Resolved preferences]")
