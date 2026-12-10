# SPDX-License-Identifier: MPL-2.0
"""F9.4 — License router: status, offline activation, deactivation.

All endpoints live under /api/license. Activation and deactivation require
admin privileges; status is readable by any authenticated user so the UI can
render expiry banners. Everything is offline/local — no phone-home.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from middleware.auth_middleware import require_admin, verify_token
from services import license_service
from services.license_service import LicenseError

# F8.8: licensing mutations join the central audit trail. Licensing is
# INSTALLATION-GLOBAL (the org-context middleware exempts /api/license), so
# these rows are written with org_id=None and fall under the documented
# global-event visibility rule: platform operators see them.
from services.audit import log_admin_action
# F8.4: one vocabulary for the destructive verb (require_admin stays as the
# belt to the ability's braces).
from routers.abilities import require_ability

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/license", tags=["License"])


class ActivateLicenseRequest(BaseModel):
    """Body for offline activation: the full signed envelope text."""

    license_text: str = Field(
        ...,
        description="Complete contents of the signed license file (JSON envelope with Ed25519 signature)",
    )


def _audit_license_event(
    request: Request | None,
    actor: str,
    action: str,
    details: dict[str, Any],
) -> None:
    """Best-effort central audit row (services.audit never raises)."""
    log_admin_action(
        actor,
        None,  # installation-global event: no org attribution exists
        action,
        "license",
        None,
        details,
        ip=(request.client.host if request and request.client else None),
        ua=(request.headers.get("user-agent") if request else None),
    )


def _http_error(exc: LicenseError) -> HTTPException:
    status = 400
    if exc.code in ("NO_PUBLIC_KEY", "CRYPTO_UNAVAILABLE"):
        status = 503
    return HTTPException(status_code=status, detail={"error": exc.code, "message": exc.message})


@router.get("/status")
async def get_license_status(_principal: dict[str, Any] = Depends(verify_token)) -> dict[str, Any]:
    """Current licensing state: validity, expiry countdown, grace, warnings."""
    try:
        return license_service.evaluate_now().as_dict()
    except LicenseError as exc:
        raise _http_error(exc) from exc


@router.get("/binding-request")
async def get_binding_request(admin: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
    """Data a vendor needs to issue a grant bound to THIS installation."""
    try:
        instance_id = license_service.get_instance_id()
        fingerprint = None
        key_material = license_service.configured_public_key()
        if key_material:
            try:
                fingerprint = license_service.public_key_fingerprint(key_material)
            except LicenseError:
                fingerprint = None
        return {
            "instance_id": instance_id,
            "algorithm": "Ed25519",
            "issuer_key_fingerprint": fingerprint,
            "accepts_wildcard_instance": True,
        }
    except LicenseError as exc:
        raise _http_error(exc) from exc


@router.post("/activate")
async def activate_license(
    body: ActivateLicenseRequest,
    request: Request,
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    """Offline activation: validate signature + Instance-ID binding, then store."""
    actor = str(admin.get("uid", "unknown"))
    try:
        state = license_service.activate_license(body.license_text, actor=actor)
    except LicenseError as exc:
        logger.warning("License activation rejected for actor=%s: %s — %s", actor, exc.code, exc.message)
        raise _http_error(exc) from exc
    # F8.8: successful activation is audited centrally (rejections above are
    # logged; the trail records what CHANGED the installation's state).
    _audit_license_event(
        request,
        actor,
        "license.activated",
        {
            "edition": state.as_dict().get("edition"),
            "expires_at": state.as_dict().get("expires_at"),
            "instance_bound": True,
        },
    )
    return {
        "message": "License activated",
        "state": state.as_dict(),
    }


# F8.4: dropping the installed licence is destructive.
@router.delete(
    "",
    dependencies=[Depends(require_ability("license:deactivate"))],
)
async def deactivate_license(
    request: Request,
    admin: dict[str, Any] = Depends(require_admin),
) -> dict[str, Any]:
    """Remove the stored license (installation reverts to unlicensed state)."""
    actor = str(admin.get("uid", "unknown"))
    try:
        removed = license_service.clear_license(actor=actor)
    except LicenseError as exc:
        raise _http_error(exc) from exc
    # F8.8: dropping the installed licence is destructive - audited centrally.
    _audit_license_event(
        request,
        actor,
        "license.deactivated",
        {"removed": bool(removed)},
    )
    return {"removed": removed, "state": license_service.evaluate_now().as_dict()}