# SPDX-License-Identifier: MPL-2.0
"""F1.3 Gitea leg - mocked HTTP, no forge, no sockets.

:httpx.AsyncClient is swapped for a double that records the request it was handed
and replies with a scripted status/body, so the assertions are about COORDINATES
(URL, method, headers) and about the degradation contract:

  * unconfigured  -> ``None`` and NO request at all;
  * 404 / 5xx     -> ``None`` (the stage falls back to the binding's own playbook);
  * network fault -> ``None``;
  * 200           -> the raw body, verbatim.

And the security rule that matters most in this module: the bearer token is
NEVER written to a log line, an exception message or a URL.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_gitea_client.py -q
"""

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services import gitea_client  # noqa: E402

TOKEN = "***"
BODY = "- hosts: all\n  command: uptime\n"


# ---------------------------------------------------------------------------
# Double for the HTTP layer
# ---------------------------------------------------------------------------


class FakeResponse:
    def __init__(self, status_code: int = 200, text: str = BODY) -> None:
        self.status_code = status_code
        self.text = text


class FakeClient:
    """Records requests; replays a scripted response or raises a scripted error."""

    calls: List[Dict[str, Any]] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.init_kwargs = kwargs
        self.timeout = kwargs.get("timeout")

    async def __aenter__(self) -> "FakeClient":
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        return None

    async def request(
        self,
        method: str,
        url: str,
        headers: Optional[Dict[str, str]] = None,
        json: Optional[Dict[str, Any]] = None,
    ) -> Any:
        record = {
            "method": method,
            "url": url,
            "headers": dict(headers or {}),
            "json": json,
        }
        type(self).calls.append(record)
        scripted = SCRIPTED.pop(0) if SCRIPTED else FakeResponse()
        if isinstance(scripted, Exception):
            raise scripted
        return scripted


SCRIPTED: List[Any] = []


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fresh env + call log for every test (the client reads env per call)."""
    FakeClient.calls = []
    SCRIPTED.clear()
    monkeypatch.delenv(gitea_client.GITEA_URL_ENV, raising=False)
    monkeypatch.delenv(gitea_client.GITEA_TOKEN_ENV, raising=False)
    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)


def configure(monkeypatch: pytest.MonkeyPatch, url: str = "https://git.example.com") -> None:
    monkeypatch.setenv(gitea_client.GITEA_URL_ENV, url)
    monkeypatch.setenv(gitea_client.GITEA_TOKEN_ENV, TOKEN)


# ---------------------------------------------------------------------------
# configured()
# ---------------------------------------------------------------------------


def test_unconfigured_when_either_half_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    assert gitea_client.configured() is False
    monkeypatch.setenv(gitea_client.GITEA_URL_ENV, "https://git.example.com")
    assert gitea_client.configured() is False
    monkeypatch.delenv(gitea_client.GITEA_URL_ENV)
    monkeypatch.setenv(gitea_client.GITEA_TOKEN_ENV, TOKEN)
    assert gitea_client.configured() is False


def test_configured_with_both_halves(monkeypatch: pytest.MonkeyPatch) -> None:
    configure(monkeypatch)
    assert gitea_client.configured() is True


# ---------------------------------------------------------------------------
# fetch_raw
# ---------------------------------------------------------------------------


async def test_fetch_returns_the_raw_body(monkeypatch: pytest.MonkeyPatch) -> None:
    configure(monkeypatch)
    content = await gitea_client.fetch_raw("acme/web", "main", "playbooks/site.yml")
    assert content == BODY
    call = FakeClient.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == (
        "https://git.example.com/api/v1/repos/acme/web/raw/main/playbooks/site.yml"
    )
    assert call["headers"]["Authorization"] == f"Bearer {TOKEN}"


async def test_trailing_slash_on_the_url_does_not_double_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure(monkeypatch, url="https://git.example.com/")
    await gitea_client.fetch_raw("acme/web", "main", "site.yml")
    assert "//api/" not in FakeClient.calls[0]["url"]


async def test_missing_file_answers_none(monkeypatch: pytest.MonkeyPatch) -> None:
    configure(monkeypatch)
    SCRIPTED.append(FakeResponse(status_code=404, text="not found"))
    assert await gitea_client.fetch_raw("acme/web", "main", "gone.yml") is None


async def test_server_error_answers_none(monkeypatch: pytest.MonkeyPatch) -> None:
    configure(monkeypatch)
    SCRIPTED.append(FakeResponse(status_code=503, text="upstream boom"))
    assert await gitea_client.fetch_raw("acme/web", "main", "site.yml") is None


async def test_network_fault_answers_none(monkeypatch: pytest.MonkeyPatch) -> None:
    configure(monkeypatch)
    SCRIPTED.append(httpx.ConnectError("connection refused"))
    assert await gitea_client.fetch_raw("acme/web", "main", "site.yml") is None


async def test_unconfigured_performs_no_request() -> None:
    assert await gitea_client.fetch_raw("acme/web", "main", "site.yml") is None
    assert FakeClient.calls == []


async def test_incomplete_coordinates_are_refused_locally(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure(monkeypatch)
    assert await gitea_client.fetch_raw("", "main", "site.yml") is None
    assert await gitea_client.fetch_raw("acme/web", "  ", "site.yml") is None
    assert await gitea_client.fetch_raw("acme/web", "main", "") is None
    assert FakeClient.calls == []


async def test_missing_httpx_dependency_degrades_to_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configure(monkeypatch)
    monkeypatch.setitem(sys.modules, "httpx", None)  # forces ImportError on import
    assert await gitea_client.fetch_raw("acme/web", "main", "site.yml") is None


# ---------------------------------------------------------------------------
# put_file (optional leg)
# ---------------------------------------------------------------------------


async def test_put_file_reports_acknowledgement(monkeypatch: pytest.MonkeyPatch) -> None:
    configure(monkeypatch)
    assert await gitea_client.put_file("acme/web", "main", "site.yml", BODY, "ship it") is True
    call = FakeClient.calls[0]
    assert call["method"] == "PUT"
    assert call["url"].endswith("/api/v1/repos/acme/web/contents/site.yml")
    assert call["json"] == {"content": BODY, "message": "ship it", "branch": "main"}


async def test_put_file_defaults_its_commit_message(monkeypatch: pytest.MonkeyPatch) -> None:
    configure(monkeypatch)
    await gitea_client.put_file("acme/web", "main", "site.yml", BODY, "")
    assert FakeClient.calls[0]["json"]["message"].startswith(
        gitea_client.GENERATED_COMMIT_PREFIX
    )


async def test_put_file_reports_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    configure(monkeypatch)
    SCRIPTED.append(FakeResponse(status_code=422, text="precondition failed"))
    assert await gitea_client.put_file("acme/web", "main", "site.yml", BODY, "no") is False


async def test_put_file_is_a_no_op_when_unconfigured() -> None:
    assert await gitea_client.put_file("acme/web", "main", "site.yml", BODY, "x") is False
    assert FakeClient.calls == []


# ---------------------------------------------------------------------------
# Secret hygiene
# ---------------------------------------------------------------------------


async def test_token_never_reaches_the_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    configure(monkeypatch)
    SCRIPTED.append(FakeResponse(status_code=500, text=f"denied for {TOKEN}"))
    with caplog.at_level("DEBUG"):
        await gitea_client.fetch_raw("acme/web", "main", "site.yml")
        await gitea_client.put_file("acme/web", "main", "site.yml", BODY, "x")
    assert TOKEN not in caplog.text
    assert "Bearer" not in caplog.text


async def test_token_travels_only_in_the_header(monkeypatch: pytest.MonkeyPatch) -> None:
    """The credential rides in ``Authorization`` - never in a URL or a body."""
    configure(monkeypatch)
    await gitea_client.fetch_raw("acme/web", "main", "site.yml")
    await gitea_client.put_file("acme/web", "main", "site.yml", BODY, "x")
    assert FakeClient.calls, "the double should have seen both requests"
    for call in FakeClient.calls:
        assert TOKEN not in call["url"]
        assert "?" not in call["url"]
        assert TOKEN not in json.dumps(call["json"] or {})
        assert call["headers"]["Authorization"] == f"Bearer {TOKEN}"


def test_redacted_target_strips_userinfo() -> None:
    assert (
        gitea_client.redacted_target("https://bot:hunter2@git.example.com/acme/web")
        == "https://git.example.com/acme/web"
    )
    assert gitea_client.redacted_target("https://git.example.com") == "https://git.example.com"
    assert gitea_client.redacted_target("") == ""
