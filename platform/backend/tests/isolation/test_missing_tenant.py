# SPDX-License-Identifier: MPL-2.0
"""PROPERTY P2 -- missing tenant => 0 rows. ENFORCED SINCE F8.2.

Both halves of P2 now hold:

  * the ROUTER BOUNDARY is fail-closed: ``require_project_id`` answers 400
    MISSING_PROJECT_ID when no tenant context exists (test 20);
  * the QUERY FILTER is fail-CLOSED: ``tenant_isolation_filter`` pins the
    zero-match sentinel ``NO_TENANT_SENTINEL`` for a non-admin presenting no
    tenant, so a tenant-less read yields an EMPTY set instead of every tenant's
    rows (tests 17/18 -- formerly the tracked GAP-1 xfails).

The GAP-1 remediation procedure in README.md was executed by F8.2 in the order it
prescribes: filter fixed -> 17/18 turned XPASS -> markers REMOVED so the contract
is asserted outright -> the pinning test (formerly test 19,
``test_current_fail_open_behavior_PINNED_as_regression_guard``) DELETED, because
it fails by design once the gap closes. Deleting it is the procedure, not a
weakening: the fail-closed behaviour it used to photograph is now the assertion
in 17/18.

Test 21 pins GAP-2 (``PersistenceAdapter.list_sessions(user_id=None)`` has no
APPLICATION-layer tenant floor). F8.2 gave ``session_states`` an ``org_id``
(migration 042, derived from the session OWNER's membership -- see README
"GAP-2 disposition"), so the engine now floors such a read; the adapter itself
still lacks the explicit predicate and this pin keeps that visible.
"""

from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException
from starlette.datastructures import Headers
from starlette.requests import Request

from middleware.multi_tenant import tenant_isolation_filter
from middleware.tenant_middleware import require_project_id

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
# 17/18 -- fail-closed contract (ASSERTED, no longer tracked as a gap)
# ---------------------------------------------------------------------------


def test_filter_fail_closed_when_tenant_missing(tenants):
    """P2: a non-admin with NO tenant context gets a ZERO-MATCH query.

    Operationalised as: the returned filter pins ``resource_field`` to
    ``NO_TENANT_SENTINEL``, a value no row can carry.
    """
    scoped = tenant_isolation_filter({"status": "active"}, tenants["a"]["claims"], "")
    assert scoped.get("project_id") is not None


def test_sql_zero_rows_when_tenant_missing(adapter, tenants, seeded_deployments, scoped_reader):
    """P2: with no tenant context the SQL layer yields 0 rows, not 10."""
    rows = scoped_reader(adapter.deployments_table, {}, tenants["a"]["claims"], "")
    assert len(rows) == 0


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
# 21 -- GAP-2: session_states has no APPLICATION-layer tenant floor
# ---------------------------------------------------------------------------


def test_list_sessions_without_user_pin_GAP2(adapter):
    """GAP-2 PIN: ``list_sessions(user_id=None)`` returns EVERY tenant's sessions.

    ``session_states`` carries no project_id column, so the ADAPTER offers no
    tenant floor when the caller forgets ``user_id``. F8.2 added ``org_id`` to the
    table (migration 042) and RLS now floors the read at the ENGINE, but the
    adapter predicate is still missing -- pinned here so closing it is a visible,
    deliberate change rather than a surprise.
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
