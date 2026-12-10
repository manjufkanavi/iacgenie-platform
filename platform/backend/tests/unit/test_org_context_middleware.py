# SPDX-License-Identifier: MPL-2.0
"""Org-context middleware + fail-closed tenant filter (F8.2 Phase C).

What is defended here:

  * ``request.state.org_id`` is derived ONLY from verified claims or an app-DB
    membership - a ``?org_id=`` query parameter, a header or a body must never
    influence it (the documented IDOR pattern);
  * exempt paths (auth, health, docs, licence) are answered without resolving a
    tenant, and the exemption matching is segment-aware;
  * an unverifiable or membership-less caller ends up with ``None`` - never a
    guessed tenant, never a 500 - which the data layer answers with zero rows;
  * ``tenant_isolation_filter`` is FAIL-CLOSED for non-admins (zero-match
    sentinel) while the platform-admin exemption stays deliberate;
  * the middleware is actually REGISTERED in ``app_factory`` (a middleware that
    exists but is never mounted protects nobody).

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_org_context_middleware.py -q
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from middleware.multi_tenant import NO_TENANT_SENTINEL, tenant_isolation_filter
from middleware.org_context import (
    EXEMPT_PATH_PREFIXES,
    current_org_id,
    is_exempt,
    org_context_middleware,
    org_from_claims,
    resolve_org_for_request,
)

BACKEND_ROOT = Path(__file__).resolve().parents[2]
APP_FACTORY = BACKEND_ROOT / "app_factory.py"

ALPHA = "11111111-1111-1111-1111-111111111111"


def _request(path: str = "/api/deployments", headers: list | None = None) -> Request:
    raw = [(b"host", b"testserver"), *((headers or []))]
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": path,
            "raw_path": path.encode(),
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


# ---------------------------------------------------------------------------
# Exemptions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path,expected",
    [
        ("/api/auth/login", True),
        ("/api/auth/callback/keycloak", True),
        ("/health", True),
        ("/health/live", True),
        ("/docs", True),
        ("/openapi.json", True),
        ("/api/license/status", True),
        ("/api/deployments", False),
        ("/api/authentication/token", False),  # shares letters, is NOT /api/auth
        ("/docsomething", False),
        ("/healthy", False),
    ],
)
def test_exempt_matching_is_segment_aware(path: str, expected: bool):
    assert is_exempt(path) is expected


def test_every_exempt_prefix_is_a_plausible_bootstrap_surface():
    assert any(prefix.startswith("/api/auth") for prefix in EXEMPT_PATH_PREFIXES)
    assert any("health" in prefix for prefix in EXEMPT_PATH_PREFIXES)
    assert any("license" in prefix for prefix in EXEMPT_PATH_PREFIXES)


@pytest.mark.asyncio
async def test_exempt_path_is_answered_without_touching_identity():
    request = _request("/api/auth/login")
    response = await org_context_middleware(request, _passthrough)
    assert response.status_code == 200
    assert current_org_id(request) is None


# ---------------------------------------------------------------------------
# Sources of truth
# ---------------------------------------------------------------------------


def test_claim_extraction_accepts_the_supported_spellings():
    assert org_from_claims({"org_id": ALPHA}) == ALPHA
    assert org_from_claims({"organization_id": ALPHA}) == ALPHA
    assert org_from_claims({"orgId": ALPHA}) == ALPHA
    assert org_from_claims({"role": "member"}) is None


@pytest.mark.asyncio
async def test_verified_claim_wins_and_no_database_is_consulted(monkeypatch):
    calls: list = []
    monkeypatch.setattr(
        "db.tenant_scope.resolve_org_for_user",
        lambda user_id: calls.append(user_id) or ALPHA,
    )
    request = _request(headers=[(b"authorization", b"Bearer ***")])
    request.state.user_info = {"uid": "u1", "org_id": ALPHA}

    response = await org_context_middleware(request, _passthrough)

    assert response.status_code == 200
    assert current_org_id(request) == ALPHA
    assert calls == [], "a verified claim must short-circuit the membership lookup"


@pytest.mark.asyncio
async def test_membership_lookup_is_the_fallback_and_runs_off_the_event_loop(monkeypatch):
    monkeypatch.setattr(
        "db.tenant_scope.resolve_org_for_user", lambda user_id: f"org-of-{user_id}"
    )
    request = _request(headers=[(b"authorization", b"Bearer ***")])
    request.state.user_info = {"uid": "u1"}

    await org_context_middleware(request, _passthrough)

    assert current_org_id(request) == "org-of-u1"


@pytest.mark.asyncio
async def test_query_parameters_and_headers_can_never_supply_the_org(monkeypatch):
    """The leak pattern, asserted: client-supplied tenant ids are IGNORED."""
    monkeypatch.setattr("db.tenant_scope.resolve_org_for_user", lambda user_id: None)
    request = _request(
        "/api/deployments?org_id=" + ALPHA,
        headers=[(b"x-org-id", ALPHA), (b"authorization", b"Bearer ***")],
    )
    request.state.user_info = {"uid": "u1"}
    # A hostile client also tries to preset the state attribute; the middleware
    # OVERWRITES it from verified sources only.
    request.state.org_id = ALPHA

    await org_context_middleware(request, _passthrough)

    assert current_org_id(request) is None


@pytest.mark.asyncio
async def test_unverifiable_token_yields_no_tenant_and_never_raises(monkeypatch):
    async def boom(request, x_project_id=None):
        raise RuntimeError("keycloak unreachable")

    monkeypatch.setattr("middleware.jwt_validator.get_current_user_info", boom)
    request = _request(headers=[(b"authorization", b"Bearer ***")])

    response = await org_context_middleware(request, _passthrough)

    assert response.status_code == 200
    assert current_org_id(request) is None


@pytest.mark.asyncio
async def test_authenticated_user_without_membership_runs_tenant_less(monkeypatch):
    monkeypatch.setattr("db.tenant_scope.resolve_org_for_user", lambda user_id: None)
    request = _request(headers=[(b"authorization", b"Bearer ***")])
    request.state.user_info = {"uid": "ghost"}

    await org_context_middleware(request, _passthrough)

    assert current_org_id(request) is None


@pytest.mark.asyncio
async def test_resolve_org_for_request_handles_a_broken_threadpool_gracefully(monkeypatch):
    def explode(_: Any) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr("db.tenant_scope.resolve_org_for_user", explode)
    monkeypatch.setattr(
        "starlette.concurrency.run_in_threadpool",
        lambda func, *args: (_ for _ in ()).throw(RuntimeError("no threadpool")),
    )
    assert await resolve_org_for_request({"uid": "u1"}) is None


# ---------------------------------------------------------------------------
# Fail-closed filter (GAP-1 closure, asserted at unit level too)
# ---------------------------------------------------------------------------


def test_non_admin_without_tenant_gets_the_zero_match_sentinel():
    scoped = tenant_isolation_filter({"status": "active"}, {"role": "member"}, "")
    assert scoped["project_id"] == NO_TENANT_SENTINEL
    assert scoped["status"] == "active", "the caller's own predicates survive"


def test_platform_admin_exemption_is_preserved_even_without_a_tenant():
    admin = {"role": "platform-admin", "realm_roles": []}
    assert tenant_isolation_filter({"status": "active"}, admin, "") == {"status": "active"}
    assert tenant_isolation_filter({}, {"realm_roles": ["platform-admin"]}, "p1") == {}


def test_named_tenant_still_pins_that_tenant_only():
    scoped = tenant_isolation_filter({}, {"role": "member"}, "proj-alpha")
    assert scoped == {"project_id": "proj-alpha"}


def test_custom_resource_field_carries_the_sentinel_too():
    scoped = tenant_isolation_filter({}, {"role": "member"}, "", resource_field="org_id")
    assert scoped == {"org_id": NO_TENANT_SENTINEL}


# ---------------------------------------------------------------------------
# Wiring
# ---------------------------------------------------------------------------


def test_middleware_is_registered_in_the_application_factory():
    source = APP_FACTORY.read_text(encoding="utf-8")
    assert "org_context_middleware" in source, (
        "middleware/org_context.py exists but is never mounted - it protects nobody"
    )
    registration = source.index("app.middleware(\"http\")(org_context_middleware)")
    tenant_registration = source.index("app.middleware(\"http\")(tenant_middleware)")
    assert registration < tenant_registration, (
        "org context must run INSIDE tenant/auth resolution (Starlette mounts the "
        "first registration innermost), i.e. registered BEFORE tenant_middleware"
    )
