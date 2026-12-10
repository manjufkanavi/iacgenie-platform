# SPDX-License-Identifier: MPL-2.0
"""
Clouds Router

Discovery endpoint for the cloud dimension introduced by F5.1: which clouds the
platform supports structurally, which one a new project defaults to, and which
verbs each cloud adapter actually implements today.

Read-only and cheap — it answers from the adapter registry, never from the DB,
so it doubles as a "did my deploy pick up the new adapters?" smoke check.

Authentication: Keycloak-issued JWT verified by auth_middleware (same pattern as
routers/cloud_credentials.py).
"""

import logging

from typing import Any, Dict

from fastapi import APIRouter, Depends

from middleware.auth_middleware import verify_access_token

from services.cloud_adapters.registry import (
    DEFAULT_CLOUD,
    SUPPORTED_CLOUDS,
    adapter_capabilities,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/clouds", tags=["clouds"])


@router.get("")
async def list_supported_clouds(
    user: Dict[str, Any] = Depends(verify_access_token),
) -> Dict[str, Any]:
    """Advertise the supported clouds and their adapter capabilities."""
    try:
        return {
            "default": DEFAULT_CLOUD.value,
            "supported": [cloud.value for cloud in SUPPORTED_CLOUDS],
            "adapters": adapter_capabilities(),
        }
    except Exception as e:  # pragma: no cover - defensive, registry is static
        logger.error(f"Failed to build cloud capability advertisement: {e}")
        raise
