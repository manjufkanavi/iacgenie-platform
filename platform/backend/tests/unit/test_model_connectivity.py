# SPDX-License-Identifier: MPL-2.0
"""VFY: the model-config "Test Connection" button tells the TRUTH.

Scheme (documented because it constrains the assertions): NO socket is ever
opened. ``httpx.AsyncClient`` is replaced by a RECORDING stub via monkeypatch,
so the probe's own logic - URL normalisation, header precedence, timeout
plumbing, verdict shaping - is exercised verbatim while the "gateway" is a
canned status code or a raised transport fault. The router layer is then driven
through ``TestClient`` with ``verify_token`` overridden (pattern copied from
``tests/unit/test_permissions.py``) and the DB seam replaced by a double that
owns the project, which is all ``check_admin_or_owner`` asks for.

Run with::

    cd platform/backend && .venv/bin/python -m pytest tests/unit/test_model_connectivity.py -q
"""

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Self

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from middleware.auth_middleware import verify_token
from routers import crud
from services import model_connectivity
from services.model_connectivity import (
    BASE_PATH_SUGGESTION,
    KEY_AUTH_SUGGESTION,
    REACHABILITY_SUGGESTION,
    models_url_for,
)

# NB: reached through the module, never imported as ``test_connection`` - a
# bare ``test_*`` name in this file would be COLLECTED as a test of its own.
probe = model_connectivity.test_connection

PROJECT_ID = "proj-live-test"
UID = "uid-operator"

GOOD_CFG = {
    "provider": "custom",
    "model_name": "meta-llama/Llama-3.1-70B",
    "base_url": "https://gateway.internal/v1",
    "api_key": "sk-real-key",
    "timeout": 120,
}


# ---------------------------------------------------------------------------
# Transport doubles
# ---------------------------------------------------------------------------


def _response(status_code: int) -> httpx.Response:
    return httpx.Response(status_code, json={"data": [{"id": "m1"}]})


def install_gateway(
    monkeypatch: pytest.MonkeyPatch, responder: Callable[[str, dict], Any]
) -> dict:
    """Swap ``httpx.AsyncClient`` for a recorder fed by ``responder``.

    Returns the call log: ``clients`` (constructor kwargs) and ``gets``
    (URL + per-call kwargs, headers included).
    """
    calls: dict = {"clients": [], "gets": []}

    class StubClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            calls["clients"].append(kwargs)

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc_info: object) -> bool:
            return False

        async def get(self, url: str, **kwargs: Any) -> Any:
            calls["gets"].append({"url": url, **kwargs})
            return responder(url, kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", StubClient)
    return calls


# ---------------------------------------------------------------------------
# Verdicts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "base_url,expected",
    [
        ("https://gw/v1/", "https://gw/v1/models"),
        ("https://gw/v1", "https://gw/v1/models"),
        ("https://gw/v1/chat/completions", "https://gw/v1/models"),
        ("https://gw/v1/chat/completions///", "https://gw/v1/models"),
        ("", ""),
    ],
)
def test_base_urls_all_land_on_the_models_route(base_url: str, expected: str) -> None:
    assert models_url_for(base_url) == expected


async def test_http_200_is_verified_and_timed(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = install_gateway(monkeypatch, lambda url, kwargs: _response(200))

    result = await probe(dict(GOOD_CFG))

    assert result["success"] is True
    assert result["status_code"] == 200
    assert isinstance(result["response_time_ms"], int)
    assert result["response_time_ms"] >= 0
    assert result["message"].startswith("Connection verified (")
    assert result["message"].endswith(" ms)")
    assert result["suggestions"] == []
    assert calls["gets"][0]["url"] == "https://gateway.internal/v1/models"


async def test_http_401_fails_and_names_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    install_gateway(monkeypatch, lambda url, kwargs: _response(401))

    result = await probe(dict(GOOD_CFG))

    assert result["success"] is False
    assert result["status_code"] == 401
    assert "401" in result["message"]
    assert KEY_AUTH_SUGGESTION in result["suggestions"]


async def test_http_404_blames_the_path(monkeypatch: pytest.MonkeyPatch) -> None:
    install_gateway(monkeypatch, lambda url, kwargs: _response(404))

    result = await probe(dict(GOOD_CFG))

    assert result["success"] is False
    assert BASE_PATH_SUGGESTION in result["suggestions"]


async def test_dead_endpoint_blames_where_the_server_sits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(url: str, kwargs: dict) -> Any:
        raise httpx.ConnectError("connection refused", request=None)

    install_gateway(monkeypatch, refuse)

    result = await probe(dict(GOOD_CFG))

    assert result["success"] is False
    assert result["status_code"] is None
    assert REACHABILITY_SUGGESTION in result["suggestions"]


async def test_any_other_fault_still_answers_instead_of_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def explode(url: str, kwargs: dict) -> Any:
        raise RuntimeError("socket exploded")

    install_gateway(monkeypatch, explode)

    result = await probe(dict(GOOD_CFG))

    assert result["success"] is False
    assert result["status_code"] is None
    assert isinstance(result["message"], str) and result["message"]


async def test_missing_base_url_never_opens_a_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = install_gateway(monkeypatch, lambda url, kwargs: _response(200))

    result = await probe({"api_key": "sk-x"})

    assert result["success"] is False
    assert result["status_code"] is None
    assert calls["gets"] == []
    assert calls["clients"] == []


# ---------------------------------------------------------------------------
# What we actually put on the wire
# ---------------------------------------------------------------------------


async def test_operator_headers_are_merged_last(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = install_gateway(monkeypatch, lambda url, kwargs: _response(200))

    cfg = dict(GOOD_CFG, headers={"Host": "gateway.internal", "X-Tenant": "atlas"})
    await probe(cfg)

    sent = calls["gets"][0]["headers"]
    assert sent["Host"] == "gateway.internal"
    assert sent["X-Tenant"] == "atlas"
    assert sent["Content-Type"] == "application/json"
    assert sent["Authorization"] == "Bearer sk-real-key"


async def test_an_override_can_replace_the_authorization_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = install_gateway(monkeypatch, lambda url, kwargs: _response(200))

    await probe(dict(GOOD_CFG, headers={"authorization": "Bearer bespoke"}))

    sent = calls["gets"][0]["headers"]
    auth = [value for key, value in sent.items() if key.lower() == "authorization"]
    assert auth == ["Bearer bespoke"]


async def test_configured_timeout_is_handed_to_httpx(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = install_gateway(monkeypatch, lambda url, kwargs: _response(200))

    await probe(dict(GOOD_CFG, timeout=7))

    assert calls["clients"][0]["timeout"] == float(7)


async def test_absent_timeout_falls_back_to_a_positive_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = install_gateway(monkeypatch, lambda url, kwargs: _response(200))

    await probe({"base_url": "https://gw/v1", "api_key": "sk-x"})

    assert calls["clients"][0]["timeout"] == model_connectivity.DEFAULT_TIMEOUT_SECONDS


# ---------------------------------------------------------------------------
# Router seam: POST /api/model-configs/{project_id}/test-body
# ---------------------------------------------------------------------------


class OwnerDouble:
    """Owns the project - the only thing ``check_admin_or_owner`` inspects."""

    async def get_project(self, user_id: str, project_id: str) -> dict | None:
        return {"id": project_id, "owner_id": user_id}


def client_for(double: Any = None) -> TestClient:
    app = FastAPI()
    app.include_router(crud.model_configs_router)
    app.dependency_overrides[crud.get_db] = lambda: double or OwnerDouble()
    app.dependency_overrides[verify_token] = lambda: {
        "uid": UID,
        "email": "operator@example.com",
        "role": "owner",
    }
    return TestClient(app, raise_server_exceptions=False)


BODY = {
    "provider": "custom",
    "model_name": "meta-llama/Llama-3.1-70B",
    "base_url": "https://gateway.internal/v1/chat/completions",
    "api_key": "sk-real-key",
    "timeout": 45,
    "headers": {"Host": "gateway.internal"},
    "metadata": {"purpose": "wizard smoke"},
}


def test_test_body_probes_the_gateway_it_was_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = install_gateway(monkeypatch, lambda url, kwargs: _response(200))

    response = client_for().post(f"/api/model-configs/{PROJECT_ID}/test-body", json=BODY)

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["success"] is True
    assert result["status_code"] == 200
    assert calls["gets"][0]["url"] == "https://gateway.internal/v1/models"
    assert calls["gets"][0]["headers"]["Host"] == "gateway.internal"
    assert calls["clients"][0]["timeout"] == 45.0


def test_a_bad_key_is_a_VERDICT_not_an_http_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_gateway(monkeypatch, lambda url, kwargs: _response(401))

    response = client_for().post(f"/api/model-configs/{PROJECT_ID}/test-body", json=BODY)

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["success"] is False
    assert result["status_code"] == 401
    assert KEY_AUTH_SUGGESTION in result["suggestions"]


def test_the_probe_is_shared_so_tests_can_swap_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    canned = {
        "success": False,
        "message": "Could not reach the endpoint: dns failure",
        "response_time_ms": 3,
        "status_code": None,
        "suggestions": [REACHABILITY_SUGGESTION],
    }

    async def fake_probe(cfg: dict) -> dict:
        return dict(canned)

    monkeypatch.setattr(model_connectivity, "test_connection", fake_probe)

    response = client_for().post(f"/api/model-configs/{PROJECT_ID}/test-body", json=BODY)

    assert response.status_code == 200
    assert response.json()["result"] == canned
