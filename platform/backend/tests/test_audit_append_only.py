# SPDX-License-Identifier: MPL-2.0
"""GAP-AUD-1 fence: the audit-log surface must be APPEND-ONLY.

A deletable audit trail is a compliance red flag (docs/SOC2-CONTROLS.md,
GAP-AUD-1). ST-8 removed the DELETE endpoint and ``delete_audit_log``
service method from ``routers/audit_logs.py``; these tests keep it that way:

1. SOURCE FENCE - the audit module source contains no delete decorator or
   delete function.
2. ROUTE-TABLE CHECK - neither the (currently unmounted) ``routers.audit_logs``
   router nor the LIVE ``crud.audit_logs_router`` exposes a DELETE method.
3. SURFACE CHECK - a bare app with only the mounted audit router answers
   ``DELETE /api/audit-logs/`` with 405 (method routing resolves before
   dependencies, so no auth overrides are needed).

Run with::

    cd platform/backend && .venv/bin/python -m pytest tests/test_audit_append_only.py -q
"""

import os
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("SECRET_KEY", "***")

from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import audit_logs as audit_logs_module
from routers import crud as crud_module


def test_audit_logs_module_has_no_delete_path():
    """Source fence: no DELETE route or delete service method may return."""
    source = (BACKEND_ROOT / "routers" / "audit_logs.py").read_text(encoding="utf-8")
    assert "@router.delete" not in source
    assert "delete_audit_log" not in source


def test_mounted_audit_router_exposes_no_delete_method():
    """Route-table check on BOTH audit routers (dead module + live crud router)."""
    routers_to_check = {
        "routers.audit_logs.router": audit_logs_module.router,
        "routers.crud.audit_logs_router": crud_module.audit_logs_router,
    }
    for name, router in routers_to_check.items():
        for route in router.routes:
            methods = getattr(route, "methods", None) or set()
            assert "DELETE" not in methods, (
                f"GAP-AUD-1 regression: {name} exposes DELETE on {getattr(route, 'path', '?')}"
            )


def test_delete_request_is_rejected_by_mounted_surface():
    """The live mounted surface rejects DELETE with 405 Method Not Allowed."""
    app = FastAPI()
    app.include_router(crud_module.audit_logs_router)
    client = TestClient(app)
    response = client.delete("/api/audit-logs/")
    assert response.status_code == 405
