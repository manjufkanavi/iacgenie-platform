# SPDX-License-Identifier: MPL-2.0
"""PROPERTY P1 -- cross-tenant read => 0 rows.

Four layers of APPLICATION-layer isolation, sitting underneath the engine-level
ROW LEVEL SECURITY that F8.2 added (migrations 042/043 + db/tenant_scope.py):

  Group 1  predicate  : middleware.multi_tenant.check_project_access
  Group 2  filter     : middleware.multi_tenant.tenant_isolation_filter
  Group 3  SQL        : real PersistenceAdapter tables on a temp SQLite DB
  Group 4  middleware : middleware.multi_tenant.enforce_project_isolation
                        (directly awaited -- see the Group 4 note below)

Every test here MUST PASS: this is the part of tenancy that is genuinely
enforced today, and the gate exists so it can never silently regress.
"""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from middleware.multi_tenant import (
    check_project_access,
    enforce_project_isolation,
    tenant_isolation_filter,
)


# ---------------------------------------------------------------------------
# Group 1 -- predicate level (real check_project_access)
# ---------------------------------------------------------------------------


def test_member_of_alpha_denied_beta(tenants):
    """P1: cross-tenant read => 0 rows -- alpha member may not enter beta's project."""
    claims = tenants["a"]["claims"]
    assert check_project_access(claims, "proj-beta") is False


def test_member_of_alpha_allowed_own_project(tenants):
    """P1: cross-tenant read => 0 rows -- alpha member legitimately sees alpha."""
    claims = tenants["a"]["claims"]
    assert check_project_access(claims, "proj-alpha") is True


def test_empty_project_id_is_permissive_BY_DESIGN(tenants):
    """P1: empty project_id => True is DELIBERATE current semantics, not an endorsement.

    ``check_project_access`` treats "no project filter requested" as permitted
    because router-level ``require_project_id`` dependencies are the intended
    guard for those routes. It is asserted here purely so the day someone
    tightens it, they meet a failing test and make a CONSCIOUS decision. The
    fail-CLOSED desire for a missing tenant is covered by P2
    (``test_missing_tenant.py``, GAP-1).
    """
    claims = tenants["a"]["claims"]
    assert check_project_access(claims, "") is True


def test_platform_admin_bypasses(tenants):
    """P1: platform-admin exemption is intentional and reachable cross-tenant."""
    assert check_project_access(tenants["admin"], "proj-beta") is True


def test_developer_assigned_projects(tenants):
    """P1: developers/reviewers are limited to their assigned_projects list."""
    claims = {
        "uid": "user-d",
        "email": "d@example.com",
        "role": "developer",
        "assigned_projects": ["proj-beta"],
        "realm_roles": [],
    }
    assert check_project_access(claims, "proj-beta") is True
    assert check_project_access(claims, "proj-alpha") is False


def test_unrelated_member_denied(tenants):
    """P1: a member of NEITHER tenant gets nothing from either side."""
    claims = {
        "uid": "user-x",
        "email": "x@example.com",
        "role": "member",
        "project_id": "proj-x",
        "realm_roles": [],
    }
    assert check_project_access(claims, "proj-alpha") is False
    assert check_project_access(claims, "proj-beta") is False


# ---------------------------------------------------------------------------
# Group 2 -- filter level (real tenant_isolation_filter)
# ---------------------------------------------------------------------------


def test_filter_pins_own_project_and_never_other(tenants):
    """P1: the filter pins the CALLER's project and can never name another tenant."""
    scoped = tenant_isolation_filter({"status": "active"}, tenants["a"]["claims"], "proj-alpha")
    assert scoped["project_id"] == "proj-alpha"
    assert "proj-beta" not in scoped.values()


def test_filter_does_not_mutate_original(tenants):
    """P1: scoping returns a COPY -- callers' query dicts survive untouched."""
    query = {"status": "active"}
    scoped = tenant_isolation_filter(query, tenants["a"]["claims"], "proj-alpha")
    assert query == {"status": "active"}
    assert scoped is not query


def test_custom_resource_field(tenants):
    """P1: the pin lands on the configured FK column (org_id etc.), not hardcoded."""
    scoped = tenant_isolation_filter(
        {}, tenants["a"]["claims"], "proj-alpha", resource_field="org_id"
    )
    assert scoped["org_id"] == "proj-alpha"
    assert "project_id" not in scoped


def test_admin_filter_unchanged(tenants):
    """P1: platform-admin is exempt -- the query comes back WITHOUT any tenant pin."""
    result = tenant_isolation_filter({"status": "active"}, tenants["admin"], "proj-alpha")
    assert result == {"status": "active"}
    assert "project_id" not in result


# ---------------------------------------------------------------------------
# Group 3 -- SQL level against the REAL PersistenceAdapter tables
# ---------------------------------------------------------------------------


def test_scoped_read_sees_zero_foreign_rows(adapter, tenants, seeded_deployments, scoped_reader):
    """P1: cross-tenant read => 0 rows -- alpha's scoped SELECT returns only alpha."""
    rows = scoped_reader(adapter.deployments_table, {}, tenants["a"]["claims"], "proj-alpha")
    assert len(rows) == 5
    assert all(r["project_id"] == "proj-alpha" for r in rows)
    assert not any(r["project_id"] == "proj-beta" for r in rows)
    assert {r["id"] for r in rows} == set(seeded_deployments["alpha_ids"])


def test_both_tenants_disjoint_cover_all(adapter, tenants, seeded_deployments, scoped_reader):
    """P1: the two scoped views are disjoint and together cover the whole table."""
    table = adapter.deployments_table
    alpha = {r["id"] for r in scoped_reader(table, {}, tenants["a"]["claims"], "proj-alpha")}
    beta = {r["id"] for r in scoped_reader(table, {}, tenants["b"]["claims"], "proj-beta")}
    all_ids = set(seeded_deployments["alpha_ids"]) | set(seeded_deployments["beta_ids"])
    assert alpha | beta == all_ids
    assert alpha & beta == set()


def test_raw_table_control_and_fail_closed_sentinel(
    adapter, tenants, seeded_deployments, scoped_reader
):
    """P1 positive CONTROL, paired with the P2 consequence of closing GAP-1.

    Half one proves the FILTER is what enforces isolation: the table genuinely
    holds all 10 rows, so a raw select sees both tenants. Half two records what
    happens to that same read once a caller supplies NO tenant: since F8.2 the
    filter pins ``NO_TENANT_SENTINEL`` and the result is EMPTY. Together they say
    exactly what the isolation rests on -- the data is there, the narrowing is
    what protects it, and a missing narrowing now protects by ABSENCE of rows
    rather than by leaking them (the engine repeats the rule via the RLS policies
    of migration 043).
    """
    table = adapter.deployments_table
    with adapter.session_factory() as session:
        unfiltered = session.execute(table.select()).fetchall()
    assert len(unfiltered) == 10
    assert {row._mapping["id"] for row in unfiltered} == set(
        seeded_deployments["alpha_ids"]
    ) | set(seeded_deployments["beta_ids"])

    tenant_less = scoped_reader(table, {}, tenants["a"]["claims"], "")
    assert tenant_less == []


def test_admin_sees_all_by_design_exemption(adapter, tenants, seeded_deployments, scoped_reader):
    """P1: deliberate platform-admin exemption -- asserted so tightening it is conscious."""
    rows = scoped_reader(
        adapter.deployments_table, {}, tenants["admin"], "proj-alpha"
    )
    assert len(rows) == 10
    assert {r["id"] for r in rows} == set(seeded_deployments["alpha_ids"]) | set(
        seeded_deployments["beta_ids"]
    )


# ---------------------------------------------------------------------------
# Group 4 -- middleware level (DIRECT await, NOT TestClient)
#
# Direct-await is used on purpose: an HTTPException raised INSIDE a
# BaseHTTPMiddleware escapes Starlette's ExceptionMiddleware when driven through
# TestClient, producing routing quirks that say nothing about our predicate.
# Driving ``enforce_project_isolation`` directly tests the real coroutine.
#
# The single sanctioned seam: monkeypatch ``multi_tenant.get_current_user_info``
# (the JWT validator the real ``get_project_context`` calls) so no Keycloak is
# needed. Everything else is production code.
# ---------------------------------------------------------------------------


def _build_request(headers: list) -> Request:
    """Minimal-but-real ASGI scope; Starlette parses headers off ``raw`` bytes."""
    raw = [
        (b"host", b"testserver"),
        (b"authorization", b"Bearer ***"),
        *headers,
    ]
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/deployments",
            "raw_path": b"/api/deployments",
            "query_string": b"",
            "root_path": "",
            "scheme": "http",
            "server": ("testserver", 80),
            "client": ("testserver", 123),
            "headers": Headers(raw=raw).raw,
        }
    )


async def test_middleware_blocks_cross_tenant_403(monkeypatch, tenants):
    """P1: middleware denies a valid alpha token presented against beta's project."""
    state_project = "proj-beta"

    async def fake_jwt_validator(request, x_project_id=None):
        # Mimics the real validator contract: honour the X-Project-ID header
        # onto request.state, then hand back the TOKEN'S claims (alpha's).
        request.state.project_id = state_project
        return tenants["a"]["claims"]

    monkeypatch.setattr("middleware.multi_tenant.get_current_user_info", fake_jwt_validator)

    call_next_ran = {"value": False}

    async def fake_call_next(request):
        call_next_ran["value"] = True
        return PlainTextResponse("should never run")

    request = _build_request([(b"x-project-id", b"proj-beta")])

    with pytest.raises(HTTPException) as excinfo:
        await enforce_project_isolation(request, fake_call_next)

    assert excinfo.value.status_code == 403
    assert excinfo.value.detail["code"] == "PROJECT_ACCESS_DENIED"
    assert call_next_ran["value"] is False


async def test_middleware_allows_own_project_and_echoes_header(monkeypatch, tenants):
    """P1: same-origin request sails through and echoes X-Project-ID back."""

    async def fake_jwt_validator(request, x_project_id=None):
        request.state.project_id = "proj-alpha"
        return tenants["a"]["claims"]

    monkeypatch.setattr("middleware.multi_tenant.get_current_user_info", fake_jwt_validator)

    async def fake_call_next(request):
        return PlainTextResponse("ok")

    request = _build_request([(b"x-project-id", b"proj-alpha")])
    response = await enforce_project_isolation(request, fake_call_next)

    assert response.status_code == 200
    assert response.headers["X-Project-ID"] == "proj-alpha"
    assert request.state.project_id == "proj-alpha"
    assert request.state.user_info["uid"] == "user-a"
