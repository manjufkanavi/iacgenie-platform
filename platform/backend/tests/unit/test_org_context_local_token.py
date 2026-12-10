# SPDX-License-Identifier: MPL-2.0
"""Local HS256 sessions must resolve an org context TOO (two issuers, one caller).

Why this file exists
--------------------
``middleware.org_context._verified_claims`` used to consult ONLY
``middleware.jwt_validator.get_current_user_info``, which speaks Keycloak
RS256/JWKS. A browser holding a LOCAL session token (minted by
``utils.jwt_utils.generate_token``, HS256) therefore died right here with
"Incorrect key type. Expected: 'oct', Received: RSA" - the middleware saw an
anonymous caller, resolved no tenant, and the fail-closed RLS answered every
list with zero rows. Symptom reported by users: 403s and empty screens behind a
perfectly valid login.

What is pinned here
-------------------
  * a REAL locally generated token yields claims shaped EXACTLY like the ones
    the routers publish (``uid``/``user_id``/``email``/``role``), so
    ``resolve_org_for_request`` performs the membership lookup instead of
    giving up;
  * the whole middleware attaches that tenant to ``request.state.org_id``;
  * a token that is not ours - garbage, wrongly signed, expired - is NEVER
    invented into an identity: it falls through to the JWKS verifier and ends
    as ``None`` (fail closed, never raised).

Nothing here touches the network: the JWKS leg is replaced by a recording stub.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_org_context_local_token.py -q
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import PlainTextResponse

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

# ``utils.jwt_utils`` refuses to import without a secret; the developer .env
# usually supplies one, but this file must also run on a bare checkout. Set
# ONLY when absent, and never overwrite a real deployment's secret.
os.environ.setdefault("JWT_SECRET", "unit-test-session-secret-do-not-use-in-prod")

import jwt as pyjwt

from middleware.org_context import (
    _verified_claims,
    current_org_id,
    org_context_middleware,
    resolve_org_for_request,
)
from utils.jwt_utils import JWT_ALGORITHM, generate_token

ALPHA_ORG = "11111111-1111-1111-1111-111111111111"
LOCAL_USER = "u-local-login"
LOCAL_EMAIL = "local.login@example.com"


def _fake_request(token: str | None = None) -> Request:
    raw: list[tuple[bytes, bytes]] = [(b"host", b"testserver")]
    if token is not None:
        raw.append((b"authorization", f"Bearer {token}".encode()))
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/projects",
            "raw_path": b"/api/projects",
            "query_string": b"",
            "root_path": "",
            "scheme": "http",
            "server": ("testserver", 80),
            "client": ("testserver", 123),
            "headers": Headers(raw=raw).raw,
        }
    )


async def _passthrough(request: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


@pytest.fixture
def jwks_stub(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record (and refuse) every visit to the Keycloak leg - no network, ever."""

    visits: list[str] = []

    async def refusing_get_current_user_info(request: Request, x_project_id: Any = None):
        visits.append("fallback")
        raise RuntimeError("keycloak unreachable in unit tests")

    monkeypatch.setattr(
        "middleware.jwt_validator.get_current_user_info", refusing_get_current_user_info
    )
    return visits


# ---------------------------------------------------------------------------
# The local issuer is understood
# ---------------------------------------------------------------------------


async def test_real_local_token_returns_uid_email_and_role(jwks_stub: list[str]):
    token = generate_token(LOCAL_USER, LOCAL_EMAIL, "member")

    claims = await _verified_claims(_fake_request(token))

    assert claims is not None, "a valid local session must not arrive anonymous"
    assert claims["uid"] == LOCAL_USER
    assert claims["email"] == LOCAL_EMAIL
    assert claims["role"] == "member"
    assert jwks_stub == [], "the JWKS verifier must not be asked about OUR tokens"


async def test_shape_matches_the_routers_so_the_membership_lookup_runs(monkeypatch):
    """Downstream contract: ``resolve_org_for_request`` reads ``uid``/``sub``."""
    seen: list[str] = []
    monkeypatch.setattr(
        "db.tenant_scope.resolve_org_for_user",
        lambda user_id: seen.append(user_id) or ALPHA_ORG,
    )
    token = generate_token(LOCAL_USER, LOCAL_EMAIL, "member")
    claims = await _verified_claims(_fake_request(token))

    assert await resolve_org_for_request(claims or {}) == ALPHA_ORG
    assert seen == [LOCAL_USER], "the subject must reach the membership lookup"


async def test_whole_middleware_attaches_the_tenant_of_a_local_login(monkeypatch):
    monkeypatch.setattr(
        "db.tenant_scope.resolve_org_for_user", lambda user_id: ALPHA_ORG
    )
    token = generate_token(LOCAL_USER, LOCAL_EMAIL, "member")
    request = _fake_request(token)

    response = await org_context_middleware(request, _passthrough)

    assert response.status_code == 200
    assert current_org_id(request) == ALPHA_ORG


# ---------------------------------------------------------------------------
# Anything that is NOT our token stays anonymous (never fabricated)
# ---------------------------------------------------------------------------


async def test_garbage_token_falls_through_to_jwks_and_ends_as_none(jwks_stub: list[str]):
    claims = await _verified_claims(_fake_request("not-even-a-jwt"))

    assert claims is None
    assert jwks_stub == ["fallback"], "the SSO leg must stay the fallback"


async def test_hs256_token_signed_with_a_foreign_secret_is_refused(jwks_stub: list[str]):
    forged = pyjwt.encode(
        {"sub": "attacker", "email": "evil@example.com"},
        "some-other-signing-secret-that-we-do-not-hold",
        algorithm=JWT_ALGORITHM,
    )

    assert await _verified_claims(_fake_request(forged)) is None
    assert jwks_stub == ["fallback"]


async def test_expired_local_token_is_not_revived(jwks_stub: list[str]):
    expired = generate_token(LOCAL_USER, LOCAL_EMAIL, "member", expires_in=-60)

    assert await _verified_claims(_fake_request(expired)) is None
    assert jwks_stub == ["fallback"]


async def test_missing_authorization_header_short_circuits_before_any_verifier(
    jwks_stub: list[str],
):
    assert await _verified_claims(_fake_request(None)) is None
    assert jwks_stub == []


async def test_already_resolved_state_still_wins_over_both_verifiers(jwks_stub: list[str]):
    request = _fake_request(generate_token(LOCAL_USER, LOCAL_EMAIL, "member"))
    request.state.user_info = {"uid": "u-from-state", "org_id": ALPHA_ORG}

    assert await _verified_claims(request) == {"uid": "u-from-state", "org_id": ALPHA_ORG}
    assert jwks_stub == []
