"""PROPERTY P2 -- missing tenant => 0 rows. MIXED OUTCOMES ARE BY DESIGN.

Today only HALF of P2 holds:

  * the ROUTER BOUNDARY is fail-closed: ``require_project_id`` answers 400
    MISSING_PROJECT_ID when no tenant context exists (test 20, passes);
  * the QUERY FILTER is fail-OPEN: ``tenant_isolation_filter`` hands back the
    UNMODIFIED query when project_id is falsy, so a non-admin caller who reaches
    a query path without a tenant sees EVERY tenant's rows (GAP-1).

Tests 17/18 encode the DESIRED fail-closed contract as tracked xfails; test 19
pins TODAY's gap behaviour so the gate fires if anyone changes it in EITHER
direction. Remediation procedure lives in README.md (fix -> 17/18 XPASS -> flip
both to strict=True -> delete test 19).

Test 21 pins GAP-2 (``PersistenceAdapter.list_sessions(user_id=None)`` has no
tenant floor) for the F8.2 follow-up.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException
from starlette.datastructures import Headers
from starlette.requests import Request

from middleware.multi_tenant import tenant_isolation_filter
from middleware.tenant_middleware import require_project_id

GAP1_XFAIL_REASON = (
    "GAP-1 (F8.3): tenant_isolation_filter is fail-open when project_id missing "
    "-- research template requires 0-rows fail-closed. Tracked for F8.2/F8.4. "
    "Flip to strict=True when fixed."
)


def _build_request(headers: list) -> Request:
    """ASGI scope without any X-Project-ID header unless one is supplied."""
    raw = [(b"host", b"testserver"), *headers]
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


# ---------------------------------------------------------------------------
# 17/18 -- desired fail-closed contract (tracked xfails)
# ---------------------------------------------------------------------------


@pytest.mark.xfail(strict=False, reason=GAP1_XFAIL_REASON)
def test_filter_fail_closed_when_tenant_missing(tenants):
    """P2: a non-admin with NO tenant context must get a ZERO-MATCH query.

    Operationalised as: the returned filter pins ``resource_field`` to a sentinel
    that cannot match real data. Current implementation returns the input query
    verbatim ({} pin) -> assertion fails -> tracked xfail.
    """
    scoped = tenant_isolation_filter({"status": "active"}, tenants["a"]["claims"], "")
    assert scoped.get("project_id") is not None


@pytest.mark.xfail(strict=False, reason=GAP1_XFAIL_REASON)
def test_sql_zero_rows_when_tenant_missing(adapter, tenants, seeded_deployments, scoped_reader):
    """P2: with no tenant context the SQL layer must yield 0 rows, not 10.

    Current implementation leaves the select unfiltered -> 10 rows -> xfail.
    """
    rows = scoped_reader(adapter.deployments_table, {}, tenants["a"]["claims"], "")
    assert len(rows) == 0


# ---------------------------------------------------------------------------
# 19 -- regression PIN of today's (gap) behaviour
# ---------------------------------------------------------------------------


def test_current_fail_open_behavior_PINNED_as_regression_guard(
    adapter, tenants, seeded_deployments, scoped_reader
):
    """PIN GAP-1 exactly as it behaves TODAY, in BOTH directions.

    Why this "wrong" assertion exists: the merge gate must catch a CHANGE in
    either direction. If somebody makes the filter fail-closed, THIS test fails
    by design -- that is the signal to (a) flip tests 17/18 to strict=True and
    (b) delete this pin (procedure repeated in README.md). If somebody widens the
    gap further, the pin fails too. Either way a silent tenant-surface change
    cannot land unnoticed.
    """
    # Filter half: no tenant => query returned untouched (fail-open).
    assert tenant_isolation_filter({"status": "active"}, tenants["a"]["claims"], "") == {
        "status": "active"
    }
    # SQL half: consequently a tenant-less read leaks every tenant's rows.
    rows = scoped_reader(adapter.deployments_table, {}, tenants["a"]["claims"], "")
    assert len(rows) == 10
    assert {r["project_id"] for r in rows} == {"proj-alpha", "proj-beta"}


# ---------------------------------------------------------------------------
# 20 -- the boundary guard that DOES work (sync FastAPI dependency)
# ---------------------------------------------------------------------------


def test_require_project_id_dependency_rejects_missing():
    """P2 (enforced half): the router boundary rejects a tenant-less request with 400."""
    request = _build_request([])  # no X-Project-ID header, no request.state.project_id

    with pytest.raises(HTTPException) as excinfo:
        require_project_id(request)  # sync dependency -- no await

    assert excinfo.value.status_code == 400
    assert excinfo.value.detail["code"] == "MISSING_PROJECT_ID"

    # Happy path: the very same dependency happily serves a header-bearing request.
    ok_request = _build_request([(b"x-project-id", b"proj-alpha")])
    assert require_project_id(ok_request) == "proj-alpha"


# ---------------------------------------------------------------------------
# 21 -- GAP-2: session_states has no tenant floor
# ---------------------------------------------------------------------------


def test_list_sessions_without_user_pin_GAP2(adapter):
    """GAP-2 PIN: ``list_sessions(user_id=None)`` returns EVERY tenant's sessions.

    ``session_states`` carries no project_id column at all, so the adapter offers
    no tenant floor when the caller forgets ``user_id``. Pinned here so the F8.2
    follow-up (org-scoped session listing) is a visible, deliberate change.
    """
    table = adapter.session_states_table
    with adapter.session_factory() as session:
        for letter, user in (("a", "user-a"), ("b", "user-b")):
            session.execute(
                table.insert().values(
                    id=str(uuid.uuid4()),
                    build_id=f"build-{letter}",
                    user_id=user,
                    prompt=f"pin-{letter}",
                    status="CREATED",
                )
            )
        session.commit()

    # Unpinned call crosses the tenant boundary (GAP-2).
    assert len(adapter.list_sessions()) == 2
    assert {row["user_id"] for row in adapter.list_sessions()} == {"user-a", "user-b"}
    # Pinned call is correctly scoped.
    assert len(adapter.list_sessions(user_id="user-a")) == 1
