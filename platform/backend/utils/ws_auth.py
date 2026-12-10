# SPDX-License-Identifier: MPL-2.0
"""Shared WebSocket authentication helper (VFY-4.1 security review).

Verifies the local HS256 JWT presented via the ``token`` query parameter or
the ``Authorization: Bearer`` header — the same contract used by
``routers/workflow.py::_verify_ws_token``.

WebSocket handlers MUST call :func:`authenticate_websocket` BEFORE
``websocket.accept()``. On failure the handler should
``await websocket.close(code=1008)`` and return: Starlette then rejects the
handshake with HTTP 403 and no application data ever flows to the caller.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import HTTPException

logger = logging.getLogger(__name__)


async def authenticate_websocket(websocket: Any) -> Dict[str, Any]:
    """Return ``{"uid", "email", "role"}`` or raise HTTPException(401).

    Token sources, in order: ``?token=<jwt>`` query parameter, then the
    ``Authorization: Bearer <jwt>`` header.
    """
    from utils.jwt_utils import verify_token as verify_local_token, TokenExpiredError

    token = None
    try:
        token = websocket.query_params.get("token")
    except Exception:  # pragma: no cover - exotic websocket doubles
        token = None
    if not token:
        try:
            header_val = websocket.headers.get("authorization")
            if header_val and header_val.startswith("Bearer "):
                token = header_val.split(" ", 1)[1]
        except Exception:  # pragma: no cover
            token = None
    if not token:
        raise HTTPException(
            status_code=401,
            detail={
                "error": "AUTHENTICATION_REQUIRED",
                "message": "Token required",
            },
        )
    try:
        payload = verify_local_token(token)
    except TokenExpiredError:
        raise HTTPException(
            status_code=401,
            detail={"error": "TOKEN_EXPIRED", "message": "Token has expired"},
        )
    except Exception:
        raise HTTPException(
            status_code=401,
            detail={
                "error": "INVALID_TOKEN",
                "message": "Token verification failed",
            },
        )
    user_id = payload.get("sub")
    email = payload.get("email")
    role = payload.get("role", "user")
    if not user_id or not email:
        raise HTTPException(
            status_code=401,
            detail={
                "error": "INVALID_TOKEN",
                "message": "Token missing required claims",
            },
        )
    return {"uid": user_id, "email": email, "role": role}
