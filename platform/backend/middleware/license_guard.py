# SPDX-License-Identifier: MPL-2.0
"""F9.4 — Read-only-until-activated guard (Callman pattern).

When ``LICENSE_READ_ONLY_UNTIL_ACTIVATED`` is enabled and the installation
has no valid license (or the license is expired beyond its grace window),
mutating HTTP requests are rejected with 403 LICENSING_REQUIRED.

Safety properties:
* Default posture is warn-only — the middleware is a pass-through unless the
  operator explicitly opts in, so an unlicensed community install is never
  bricked by accident.
* Auth, license administration, health and docs endpoints are exempt so an
  admin can always reach /api/license/activate to fix the situation.
* WebSockets/SSE and safe methods (GET/HEAD/OPTIONS) are never blocked.
"""

from __future__ import annotations

import logging

from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

logger = logging.getLogger(__name__)

_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

#: Prefixes that stay reachable even in read-only mode.
EXEMPT_PREFIXES = (
    "/api/license",       # activation/administration itself
    "/api/auth",          # login must work to administer the license
    "/api/health",
    "/health",
    "/api/metrics",
    "/docs",
    "/redoc",
    "/openapi.json",
)


class ReadOnlyUntilActivatedMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if request.method.upper() not in _MUTATING_METHODS:
            return await call_next(request)

        path = request.url.path
        if any(path.startswith(prefix) for prefix in EXEMPT_PREFIXES):
            return await call_next(request)

        # Imported lazily so unit tests / tooling can exercise the module
        # without dragging in the full service stack.
        from services import license_service

        if not license_service.enforcement_enabled():
            return await call_next(request)

        state = license_service.evaluate_now()
        if license_service.mutations_allowed(state):
            return await call_next(request)

        logger.warning("Blocked %s %s — licensing state=%s", request.method, path, state.state)
        return JSONResponse(
            status_code=403,
            content={
                "error": "LICENSING_REQUIRED",
                "message": (
                    "This installation is read-only: no valid license is active"
                    + (" (grace period elapsed)" if state.state == "expired" else "")
                    + ". An administrator must upload a license at /api/license/activate."
                ),
                "code": "LICENSING_REQUIRED",
                "license_state": state.state,
                "detail": state.warning,
            },
        )