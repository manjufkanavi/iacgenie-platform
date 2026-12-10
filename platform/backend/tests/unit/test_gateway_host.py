# SPDX-License-Identifier: MPL-2.0
"""VFY: a model config aimed at ``host.docker.internal`` stops earning a 403.

THE BUG BEING PINNED DOWN
-------------------------
The backend runs in a container; the inference daemon (Splash, Ollama, LM
Studio...) runs on the HOST bound to ``127.0.0.1:8000``. Configs therefore carry
``http://host.docker.internal:8000/v1``, and httpx/OpenAI/LiteLLM faithfully
derive ``Host: host.docker.internal:8000`` from it. Several host daemons VET
that header against their loopback binding and reply 403 - a credential-shaped
lie about a header the operator never wrote. ``utils.gateway_host`` supplies
``Host: 127.0.0.1:<port>`` instead, and every call site folds it UNDER its own
headers so an explicit operator value still wins.

The alias alone still left the naive path broken: the wizard HINTS
``http://127.0.0.1:8000/v1`` - the URL the operator uses on their HOST - and
inside the container that address is the backend itself, so the probe died with
"connection refused" before any header mattered. ``effective_base_url`` removes
the choice entirely: loopback input is dialled as ``host.docker.internal`` and
leaves with the loopback Host attached, so neither Docker networking nor a
hand-written header is ever required.

SCHEME (why the assertions below are trustworthy)
-------------------------------------------------
Part one drives the helper DIRECTLY - it is pure, so the truth about alias
matching, default ports and precedence is observable without any fixture. Part
two proves the wiring: ``httpx.AsyncClient`` is replaced by a RECORDING stub
(pattern copied from ``tests/unit/test_model_connectivity.py``), so the probe's
own header pipeline runs verbatim and the captured request headers are the ones
that would hit the wire. NO SOCKET IS EVER OPENED and no daemon is consulted.

Run with::

    cd platform/backend && .venv/bin/python -m pytest tests/unit/test_gateway_host.py -q
"""

import sys
from pathlib import Path
from typing import Any, Self

import httpx
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from models.base import ModelConfig
from models.custom import CustomProvider
from services import model_connectivity
from utils.gateway_host import (
    HOST_GATEWAY_ALIASES,
    effective_base_url,
    gateway_host_override,
)

# NB: reached through the module, never imported as ``test_connection`` - a
# bare ``test_*`` name in this file would be COLLECTED as a test of its own.
probe = model_connectivity.test_connection

GATEWAY_URL = "http://host.docker.internal:8000/v1"

#: Exactly what an operator types: the URL they use in a terminal on the host.
LOOPBACK_URL = "http://127.0.0.1:8000/v1"

#: What an operator who KNOWS what they are doing would type themselves.
HOSTILE = {"Host": "evil.example"}


# ---------------------------------------------------------------------------
# Part 1: the helper itself
# ---------------------------------------------------------------------------


def test_a_gateway_alias_gets_the_loopback_host_header() -> None:
    assert gateway_host_override(GATEWAY_URL) == {"Host": "127.0.0.1:8000"}


def test_podmans_spelling_of_the_same_alias_is_covered() -> None:
    assert gateway_host_override("http://host.containers.internal:8000/v1") == {
        "Host": "127.0.0.1:8000"
    }
    assert HOST_GATEWAY_ALIASES >= {"host.docker.internal", "host.containers.internal"}


@pytest.mark.parametrize("spelling", ["Host", "host", "HOST", "HoSt"])
def test_an_explicit_operator_host_always_wins(spelling: str) -> None:
    """Any casing of an operator-supplied Host silences the shim outright."""
    assert gateway_host_override(GATEWAY_URL, {spelling: "gateway.internal"}) == {}
    assert gateway_host_override(GATEWAY_URL, {"host": "gateway.internal"}) == {}


def test_an_ordinary_endpoint_is_left_exactly_as_it_was() -> None:
    assert gateway_host_override("https://api.openai.com/v1") == {}
    assert gateway_host_override("https://api.openai.com/v1", {"Accept": "*/*"}) == {}


def test_https_through_the_gateway_defaults_to_443() -> None:
    assert gateway_host_override("https://host.docker.internal/v1") == {
        "Host": "127.0.0.1:443"
    }


def test_plain_http_without_a_port_defaults_to_80() -> None:
    assert gateway_host_override("http://host.docker.internal/v1") == {
        "Host": "127.0.0.1:80"
    }


@pytest.mark.parametrize(
    "junk",
    [None, "", "   ", "not-a-url", "http://host.docker.internal:notaPort/v1"],
)
def test_degenerate_input_yields_no_header_rather_than_a_crash(junk: Any) -> None:
    """A half-typed Base URL must degrade to 'send what httpx computes'."""
    assert gateway_host_override(junk) == {}


def test_other_existing_headers_do_not_suppress_the_shim() -> None:
    assert gateway_host_override(GATEWAY_URL, {"Authorization": "Bearer sk-x"}) == {
        "Host": "127.0.0.1:8000"
    }


# ---------------------------------------------------------------------------
# Part 1b: loopback input - the URL the operator ALREADY has on their laptop
# ---------------------------------------------------------------------------


def test_a_typed_loopback_url_is_dialled_through_the_gateway() -> None:
    """127.0.0.1 inside the container is the BACKEND, never the host daemon."""
    assert effective_base_url(LOOPBACK_URL) == GATEWAY_URL


@pytest.mark.parametrize(
    ("typed", "dialed"),
    [
        ("http://localhost:1234/v1", "http://host.docker.internal:1234/v1"),
        ("http://[::1]:8000/v1", "http://host.docker.internal:8000/v1"),
        ("http://[::1]/v1", "http://host.docker.internal/v1"),
        ("http://LOCALHOST:8000/v1", "http://host.docker.internal:8000/v1"),
    ],
)
def test_every_loopback_spelling_meets_the_same_destination(
    typed: str, dialed: str
) -> None:
    """IPv4, IPv6-bracketed and plain ``localhost`` are one destination."""
    assert effective_base_url(typed) == dialed


@pytest.mark.parametrize(
    "keep",
    [
        "http://vllm:8000",
        "https://api.openai.com/v1",
        "http://lan-box.local:11434/v1",
        GATEWAY_URL,
    ],
)
def test_anything_that_is_not_loopback_travels_unchanged(keep: str) -> None:
    """Compose service names and public APIs must not be dragged along."""
    assert effective_base_url(keep) == keep


@pytest.mark.parametrize(
    "junk", [None, "", "   ", "not a url", "http://127.0.0.1:notaport/v1"]
)
def test_unparsable_input_returns_verbatim_and_never_raises(junk: Any) -> None:
    """A mangled Base URL is a message to render, not a stack trace."""
    assert effective_base_url(junk) == junk


def test_translate_then_shim_is_the_whole_story() -> None:
    """One motion: typed loopback in, alias dialled, loopback Host attached."""
    assert gateway_host_override(effective_base_url(LOOPBACK_URL), {}) == {
        "Host": "127.0.0.1:8000"
    }


# ---------------------------------------------------------------------------
# Part 2: the wiring - what the probe ACTUALLY puts on the wire
# ---------------------------------------------------------------------------


def install_gateway(monkeypatch: pytest.MonkeyPatch) -> dict:
    """Record every ``GET`` the probe makes; answer 200 to all of them."""

    calls: dict = {"gets": []}

    class StubClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *exc_info: object) -> bool:
            return False

        async def get(self, url: str, **kwargs: Any) -> Any:
            calls["gets"].append({"url": url, **kwargs})
            return httpx.Response(200, json={"data": [{"id": "m1"}]})

    monkeypatch.setattr(httpx, "AsyncClient", StubClient)
    return calls


def sent_host(calls: dict) -> str | None:
    """The Host header of the recorded request, matched ignoring case."""
    headers = calls["gets"][0]["headers"]
    for key, value in headers.items():
        if str(key).lower() == "host":
            return value
    return None


async def test_probe_reaches_the_gateway_alias_with_a_loopback_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the shim this request dies with 403 before the key is judged."""
    calls = install_gateway(monkeypatch)

    result = await probe(
        {"base_url": GATEWAY_URL, "api_key": "sk-local", "headers": {}}
    )

    assert result["success"] is True
    assert sent_host(calls) == "127.0.0.1:8000"


async def test_an_explicit_probe_host_still_outvotes_the_shim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = install_gateway(monkeypatch)

    cfg = {"base_url": GATEWAY_URL, "api_key": "sk-local", "headers": HOSTILE}
    await probe(cfg)

    assert sent_host(calls) == "evil.example"


async def test_a_public_endpoint_keeps_deriving_its_own_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The shim must stay invisible outside Docker's gateway names."""
    calls = install_gateway(monkeypatch)

    await probe({"base_url": "https://api.openai.com/v1", "api_key": "sk-x"})

    assert sent_host(calls) is None
# ---------------------------------------------------------------------------
# Part 2b: ZERO CONFIGURATION - the wizard's own hint has to just work
# ---------------------------------------------------------------------------


async def test_a_typed_loopback_probe_leaves_through_the_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """cfg headers={} : nothing for the operator to know, nothing to configure."""
    calls = install_gateway(monkeypatch)

    cfg = {"base_url": LOOPBACK_URL, "api_key": "sk-local", "headers": {}}

    result = await probe(cfg)

    assert result["success"] is True
    assert calls["gets"][0]["url"] == "http://host.docker.internal:8000/v1/models"
    assert sent_host(calls) == "127.0.0.1:8000"


async def test_a_typed_loopback_probe_still_defers_to_an_operator_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rewriting the URL must never outrank a header the operator wrote."""
    calls = install_gateway(monkeypatch)

    await probe({"base_url": LOOPBACK_URL, "api_key": "sk-local", "headers": HOSTILE})

    assert calls["gets"][0]["url"].startswith("http://host.docker.internal:")
    assert sent_host(calls) == "evil.example"


async def test_a_loopback_probe_carries_both_halves_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Target AND Host agree: the daemon sees the address it bound to."""
    calls = install_gateway(monkeypatch)

    await probe({"base_url": "http://localhost:1234/v1", "api_key": "sk-local"})

    assert calls["gets"][0]["url"] == "http://host.docker.internal:1234/v1/models"
    assert sent_host(calls) == "127.0.0.1:1234"


# ---------------------------------------------------------------------------
# Part 3: the OTHER call sites share one rule - shim underneath, human on top
# ---------------------------------------------------------------------------


class RecordingProvider(CustomProvider):
    """CustomProvider that never opens a socket; it just writes down headers."""

    def __init__(self, config: Any) -> None:
        super().__init__(config)
        self.sent: list[tuple[str, dict]] = []

    async def _make_request(self, url: str, payload: Any, headers: dict) -> Any:
        self.sent.append((url, headers))
        return {"choices": [{"message": {"content": "ok"}}]}


def provider_for(
    headers: dict | None, base_url: str = GATEWAY_URL
) -> RecordingProvider:
    config = ModelConfig(
        name="splash",
        provider="custom",
        api_key="sk-local",
        base_url=base_url,
        model_name="local/qwen",
        headers=headers,
    )
    return RecordingProvider(config)


async def test_generation_through_the_gateway_rewrites_host() -> None:
    provider = provider_for(None)

    await provider.generate("terraform please")

    assert provider.sent[0][0] == GATEWAY_URL
    assert provider.sent[0][1]["Host"] == "127.0.0.1:8000"


async def test_a_saved_custom_host_header_beats_the_shim() -> None:
    provider = provider_for(dict(HOSTILE))

    await provider.generate("terraform please")

    assert provider.sent[0][1]["Host"] == "evil.example"


def test_the_classifier_transport_folds_the_same_rewrite_in() -> None:
    """``services/architect/intent.py`` hands it to LiteLLM as extra_headers."""
    from services.architect.intent import DefaultLlm

    gateway_llm = DefaultLlm(model="m", base_url=GATEWAY_URL, api_key="sk-x")
    public_llm = DefaultLlm(model="m", base_url="https://api.openai.com/v1")

    assert gateway_llm._kwargs([{"role": "user", "content": "ship"}])[
        "extra_headers"
    ] == {"Host": "127.0.0.1:8000"}
    assert "extra_headers" not in public_llm._kwargs([])


async def test_generation_from_a_typed_loopback_url_also_uses_the_alias() -> None:
    """Same rule on the chat path: nobody retypes the URL after the probe worked."""
    provider = provider_for(None, base_url=LOOPBACK_URL)

    await provider.generate("terraform please")

    assert provider.sent[0][0] == GATEWAY_URL
    assert provider.sent[0][1]["Host"] == "127.0.0.1:8000"


async def test_a_saved_host_header_still_beats_the_loopback_rewrite() -> None:
    provider = provider_for(dict(HOSTILE), base_url=LOOPBACK_URL)

    await provider.generate("terraform please")

    assert provider.sent[0][1]["Host"] == "evil.example"


def test_the_classifier_transport_translates_loopback_before_dialling() -> None:
    from services.architect.intent import DefaultLlm

    llm = DefaultLlm(model="m", base_url=LOOPBACK_URL, api_key="sk-x")

    kwargs = llm._kwargs([{"role": "user", "content": "ship"}])

    assert kwargs["api_base"] == GATEWAY_URL
    assert kwargs["extra_headers"] == {"Host": "127.0.0.1:8000"}
