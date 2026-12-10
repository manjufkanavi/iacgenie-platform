# SPDX-License-Identifier: MPL-2.0
"""VFY: ``GET /api/llm-health`` probes the provider FROM THE SERVER, honestly.

Scheme (documented because it constrains the assertions): NO socket is ever
opened. ``httpx.AsyncClient`` is replaced by a RECORDING stub via monkeypatch -
the house pattern from ``tests/unit/test_model_connectivity.py`` - so the relay's
own logic (loopback rewrite, Host shim, timeout plumbing, verdict shaping) runs
verbatim while the "provider" is a canned status code or a raised transport
fault. The HTTP surface is then driven through ``TestClient`` with the auth
dependency overridden (same idiom as ``test_model_connectivity.client_for``).

Why these particular assertions matter: the bug this kills is a BROWSER asking
its own machine for ``http://127.0.0.1:8000/models``. The proof that the fix
really moves the dial is therefore twofold - the URL that leaves the process
must name Docker's host gateway, and the ``Host`` header must name the address
the host daemon actually bound to. Neither is observable from the response
alone, so both are read off the recorded request.

Run with::

    cd platform/backend && .venv/bin/python -m pytest tests/unit/test_llm_health_endpoint.py -q
"""

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, Self
from urllib.parse import urlparse

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from middleware.auth_middleware import verify_token
from routers import llm_health

#: Exactly what an operator types (their own machine's view of Splash/Ollama).
LOOPBACK_URL = "http://127.0.0.1:8000/v1"

#: What the backend must DIAL instead: Docker's published host-gateway alias.
GATEWAY_URL = "http://host.docker.internal:8000/v1"

MODELS_URL = f"{GATEWAY_URL}/models"

PUBLIC_URL = "https://api.example.com/v1"

UID = "uid-operator"

VERDICT_KEYS = {"reachable", "status_code", "latency_ms", "detail", "url"}


# ---------------------------------------------------------------------------
# Transport double (house stub pattern)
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


def client_with_stub_auth() -> TestClient:
    """The router mounted on a bare app with the auth dependency neutralised.

    ``verify_access_token`` IS ``verify_token`` (backwards-compat alias in
    middleware/auth_middleware.py), so overriding the latter covers the route.
    """
    app = FastAPI()
    app.include_router(llm_health.router)
    app.dependency_overrides[verify_token] = lambda: {
        "uid": UID,
        "email": "operator@example.com",
        "role": "owner",
    }
    return TestClient(app, raise_server_exceptions=False)


# ---------------------------------------------------------------------------
# Where the dial actually goes
# ---------------------------------------------------------------------------


async def test_loopback_input_is_dialed_through_the_host_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = install_gateway(monkeypatch, lambda url, kwargs: _response(200))

    result = await llm_health.probe_provider(LOOPBACK_URL)

    dialed = calls["gets"][0]["url"]
    assert dialed == MODELS_URL
    # Half one: the CONNECT TARGET left the loopback behind ...
    assert urlparse(dialed).hostname == "host.docker.internal"
    # ... and half two: the Host HEADER still names the loopback-bind the host
    # daemon vets, or the very same request comes back a bare 403.
    assert calls["gets"][0]["headers"]["Host"] == "127.0.0.1:8000"

    assert result["reachable"] is True
    assert result["status_code"] == 200
    assert result["url"] == GATEWAY_URL
    assert isinstance(result["latency_ms"], int) and result["latency_ms"] >= 0
    assert result["detail"]


async def test_public_endpoints_keep_their_own_host_and_get_no_shim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = install_gateway(monkeypatch, lambda url, kwargs: _response(200))

    result = await llm_health.probe_provider(PUBLIC_URL)

    assert calls["gets"][0]["url"] == f"{PUBLIC_URL}/models"
    assert "Host" not in calls["gets"][0]["headers"]
    assert result["url"] == PUBLIC_URL
    assert result["reachable"] is True


async def test_a_compose_service_name_is_left_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = install_gateway(monkeypatch, lambda url, kwargs: _response(200))

    await llm_health.probe_provider("http://vllm:8000/v1")

    assert calls["gets"][0]["url"] == "http://vllm:8000/v1/models"


# ---------------------------------------------------------------------------
# Honesty: faults are verdicts, refusals are named
# ---------------------------------------------------------------------------


async def test_a_refused_socket_is_a_verdict_naming_the_fault(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(url: str, kwargs: dict) -> Any:
        raise httpx.ConnectError("connection refused")

    install_gateway(monkeypatch, refuse)

    result = await llm_health.probe_provider(LOOPBACK_URL)

    assert result["reachable"] is False
    assert result["status_code"] is None
    assert "connection refused" in result["detail"].lower()
    assert result["url"] == GATEWAY_URL


async def test_a_hung_provider_times_out_instead_of_hanging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def hang(url: str, kwargs: dict) -> Any:
        raise httpx.ConnectTimeout("timed out")

    install_gateway(monkeypatch, hang)

    result = await llm_health.probe_provider(LOOPBACK_URL)

    assert result["reachable"] is False
    assert result["status_code"] is None
    assert "timed out" in result["detail"].lower()


async def test_an_exotic_fault_still_answers_rather_than_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def explode(url: str, kwargs: dict) -> Any:
        raise RuntimeError("socket exploded")

    install_gateway(monkeypatch, explode)

    result = await llm_health.probe_provider(LOOPBACK_URL)

    assert result["reachable"] is False
    assert result["status_code"] is None
    assert isinstance(result["detail"], str) and result["detail"]


async def test_five_hundred_means_up_but_unhealthy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_gateway(monkeypatch, lambda url, kwargs: _response(503))

    result = await llm_health.probe_provider(LOOPBACK_URL)

    assert result["reachable"] is False
    assert result["status_code"] == 503
    assert "503" in result["detail"]


async def test_a_live_server_that_refuses_is_reachable_with_the_status_spelled_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_gateway(monkeypatch, lambda url, kwargs: _response(401))

    result = await llm_health.probe_provider(LOOPBACK_URL)

    assert result["reachable"] is True
    assert result["status_code"] == 401
    assert "401" in result["detail"]


async def test_a_blank_base_url_opens_no_socket_at_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = install_gateway(monkeypatch, lambda url, kwargs: _response(200))

    result = await llm_health.probe_provider("   ")

    assert result["reachable"] is False
    assert result["status_code"] is None
    assert calls["gets"] == []
    assert calls["clients"] == []


async def test_the_timeout_budge_can_be_shortened_but_never_lengthened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = install_gateway(monkeypatch, lambda url, kwargs: _response(200))

    monkeypatch.setenv(llm_health.PROBE_TIMEOUT_ENV_VAR, "3")
    await llm_health.probe_provider(LOOPBACK_URL)
    assert calls["clients"][0]["timeout"] == 3.0

    monkeypatch.setenv(llm_health.PROBE_TIMEOUT_ENV_VAR, "9999")
    await llm_health.probe_provider(LOOPBACK_URL)
    assert calls["clients"][1]["timeout"] == llm_health.PROBE_TIMEOUT_CEIL_SECONDS

    monkeypatch.setenv(llm_health.PROBE_TIMEOUT_ENV_VAR, "not-a-number")
    await llm_health.probe_provider(LOOPBACK_URL)
    assert calls["clients"][2]["timeout"] == llm_health.DEFAULT_PROBE_TIMEOUT_SECONDS


# ---------------------------------------------------------------------------
# HTTP seam: GET /api/llm-health
# ---------------------------------------------------------------------------


def test_the_route_answers_200_with_the_documented_json_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = install_gateway(monkeypatch, lambda url, kwargs: _response(200))

    response = client_with_stub_auth().get(
        "/api/llm-health", params={"base_url": LOOPBACK_URL}
    )

    assert response.status_code == 200
    body = response.json()
    assert set(body) == VERDICT_KEYS
    assert body["reachable"] is True
    assert body["status_code"] == 200
    assert isinstance(body["latency_ms"], int)
    assert isinstance(body["detail"], str) and body["detail"]
    assert body["url"] == GATEWAY_URL
    # The browser asked for its own loopback; the SERVER rewrote the destination.
    assert calls["gets"][0]["url"] == MODELS_URL
    assert calls["gets"][0]["headers"]["Host"] == "127.0.0.1:8000"


def test_a_dead_provider_is_reported_by_the_route_without_crashing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(url: str, kwargs: dict) -> Any:
        raise httpx.ConnectError("connection refused")

    install_gateway(monkeypatch, refuse)

    response = client_with_stub_auth().get(
        "/api/llm-health", params={"base_url": LOOPBACK_URL}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["reachable"] is False
    assert body["status_code"] is None
    assert body["detail"]


def test_the_route_demands_a_token_like_every_other_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_gateway(monkeypatch, lambda url, kwargs: _response(200))

    app = FastAPI()
    app.include_router(llm_health.router)
    anonymous = TestClient(app, raise_server_exceptions=False)

    response = anonymous.get("/api/llm-health", params={"base_url": LOOPBACK_URL})

    assert response.status_code == 401


def test_base_url_is_required(monkeypatch: pytest.MonkeyPatch) -> None:
    install_gateway(monkeypatch, lambda url, kwargs: _response(200))

    response = client_with_stub_auth().get("/api/llm-health")

    assert response.status_code == 422
