# SPDX-License-Identifier: MPL-2.0
"""U0.2 / P0-5 - auth rate limiter: email+IP keying, progressive backoff, honest 429.

What is defended here:

  * two accounts behind one IP each get an independent login budget (the live
    incident: ~7 brute-force attempts against one account locked out EVERY
    login from that host for 300s);
  * the email component of the key is case-normalized;
  * repeated blocked attempts on an auth endpoint escalate retry_after
    (window base, doubling per consecutive trip, capped at one hour) and a
    successful auth clears the streak;
  * non-auth endpoints ignore the email entirely (shared IP budget, no
    backoff counter);
  * ``extract_auth_email`` never trusts oversized/malformed bodies and does
    not buffer a body larger than MAX_AUTH_BODY_BYTES;
  * the middleware answers auth-endpoint 429s with a humanized message while
    keeping the flat body contract + Retry-After header, and leaves the
    generic "Too many requests." wording untouched elsewhere.

Run with::

    cd platform/backend && .venv/bin/python -m pytest tests/unit/test_rate_limiting_auth_keys.py -q
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, Optional

import pytest
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from middleware import rate_limiting
from middleware.rate_limiting import (
    MAX_AUTH_BACKOFF_SECONDS,
    RateLimiter,
    extract_auth_email,
    rate_limit_middleware,
)


def _make_request(
    path: str = "/api/auth/login",
    method: str = "POST",
    body: bytes = b"",
    client_ip: str = "10.0.0.1",
    extra_headers: Optional[Dict[str, str]] = None,
    receive_body: bool = True,
) -> Request:
    async def receive():
        if not receive_body:
            raise AssertionError("body must not be read for oversized requests")
        return {"type": "http.request", "body": body, "more_body": False}

    raw = [(b"host", b"testserver")] + [
        (k.encode(), v.encode()) for k, v in (extra_headers or {}).items()
    ]
    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "scheme": "http",
        "server": ("testserver", 80),
        "client": (client_ip, 54321),
        "headers": Headers(raw=raw).raw,
    }
    return Request(scope, receive)


def _limiter() -> RateLimiter:
    # Ping to port 1 is refused fast -> memory fallback; the explicit
    # assignment + cache clears make the memory path deterministic.
    lim = RateLimiter(redis_url="redis://127.0.0.1:1/0")
    lim.redis_client = None
    lim._memory_cache.clear()
    lim._backoff_cache.clear()
    return lim


def _login(email: str) -> Request:
    return _make_request(body=json.dumps({"email": email}).encode())


def test_same_ip_different_emails_independent_budgets():
    limiter = _limiter()
    for _ in range(5):
        result = limiter.check_rate_limit(_login("a@x.com"), email="a@x.com")
        assert result["allowed"] is True
    assert limiter.check_rate_limit(_login("a@x.com"), email="a@x.com")["allowed"] is False
    # A different account behind the SAME IP keeps its full fresh budget.
    other = limiter.check_rate_limit(_login("b@x.com"), email="b@x.com")
    assert other["allowed"] is True
    assert other["remaining"] == 4


def test_same_email_ip_trips_limit():
    limiter = _limiter()
    for _ in range(5):
        limiter.check_rate_limit(_login("a@x.com"), email="a@x.com")
    result = limiter.check_rate_limit(_login("a@x.com"), email="a@x.com")
    assert result["allowed"] is False
    assert result["limit"] == 5
    assert result["window"] == 300
    assert result["retry_after"] > 0
    assert result["reset_time"] > int(time.time())
    client_key = result["client_key"]
    assert "a@x.com" in client_key
    assert "10.0.0.1" in client_key


def test_email_key_is_case_normalized():
    limiter = _limiter()
    for _ in range(5):
        result = limiter.check_rate_limit(_login("Alice@X.com"), email="Alice@X.com")
        assert result["allowed"] is True
    assert limiter.check_rate_limit(_login("alice@x.com"), email="alice@x.com")[
        "allowed"
    ] is False


def test_backoff_escalates_and_caps():
    limiter = _limiter()
    for _ in range(5):
        limiter.check_rate_limit(_login("a@x.com"), email="a@x.com")
    retry_afters = []
    for _ in range(6):
        result = limiter.check_rate_limit(_login("a@x.com"), email="a@x.com")
        assert result["allowed"] is False
        retry_afters.append(result["retry_after"])
    # First block uses the window base; each consecutive trip doubles it and
    # the escalation is capped at MAX_AUTH_BACKOFF_SECONDS.
    assert retry_afters[0] == 300
    assert retry_afters[1:4] == [600, 1200, 2400]
    assert max(retry_afters) <= MAX_AUTH_BACKOFF_SECONDS
    assert retry_afters[-1] == MAX_AUTH_BACKOFF_SECONDS


def test_successful_auth_clears_backoff():
    limiter = _limiter()
    for _ in range(5):
        limiter.check_rate_limit(_login("a@x.com"), email="a@x.com")
    first_block = limiter.check_rate_limit(_login("a@x.com"), email="a@x.com")
    assert first_block["allowed"] is False
    limiter._clear_backoff(
        limiter._backoff_key(first_block["client_key"], "POST:/api/auth/login")
    )
    second_block = limiter.check_rate_limit(_login("a@x.com"), email="a@x.com")
    assert second_block["allowed"] is False
    # Back to the base scale instead of the escalated 600.
    assert second_block["retry_after"] < 600


def test_non_auth_endpoint_ignores_email():
    limiter = _limiter()
    for _ in range(10):
        result = limiter.check_rate_limit(
            _make_request(path="/api/admin/", method="GET"), email="a@x.com"
        )
        assert result["allowed"] is True
    # Off the auth list the email is ignored -> shared IP budget blocks both.
    blocked = limiter.check_rate_limit(
        _make_request(path="/api/admin/", method="GET"), email="b@x.com"
    )
    assert blocked["allowed"] is False
    assert limiter._backoff_cache == {}


async def test_extract_auth_email():
    valid = _make_request(body=json.dumps({"email": "Alice@X.com"}).encode())
    assert await extract_auth_email(valid) == "alice@x.com"

    invalid_json = _make_request(body=b"not-json{{")
    assert await extract_auth_email(invalid_json) is None

    empty_obj = _make_request(body=json.dumps({}).encode())
    assert await extract_auth_email(empty_obj) is None

    wrong_type = _make_request(body=json.dumps({"email": 42}).encode())
    assert await extract_auth_email(wrong_type) is None

    oversized = _make_request(
        body=b"x" * 99999,
        extra_headers={"content-length": "99999"},
        receive_body=False,
    )
    assert await extract_auth_email(oversized) is None


async def test_middleware_429_shape_and_message(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(rate_limiting, "rate_limiter", _limiter())
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.delenv("TESTING", raising=False)

    async def call_next(request: Request) -> Any:
        return PlainTextResponse("ok")

    # Exhaust the auth-endpoint budget via the patched global limiter.
    limiter = rate_limiting.rate_limiter
    for _ in range(5):
        limiter.check_rate_limit(_login("a@x.com"), email="a@x.com")
    response = await rate_limit_middleware(_login("a@x.com"), call_next)
    assert response.status_code == 429
    body = json.loads(response.body)
    assert body["message"].startswith("Too many attempts")
    assert "retry_after" in body
    assert "Retry-After" in response.headers

    # Non-auth endpoints keep the generic wording after exhausting their own
    # budget (GET:/api/models is limited to 100/hour).
    models_request = _make_request(path="/api/models", method="GET")
    for _ in range(100):
        limiter.check_rate_limit(models_request)
    generic_response = await rate_limit_middleware(models_request, call_next)
    assert generic_response.status_code == 429
    generic_body = json.loads(generic_response.body)
    assert generic_body["message"].startswith("Too many requests.")
