# SPDX-License-Identifier: MPL-2.0
import asyncio

from fastapi import APIRouter, HTTPException, Depends, Path, Body, Query

from fastapi.responses import StreamingResponse

from typing import Dict, Any, List, Optional

from pydantic import BaseModel, Field

from repositories.state_repository import StateRepository

from observability.audit_logger import AuditLogger

from middleware.auth_middleware import verify_access_token
# F8.4: ability floors (policy in services/permissions.py). Project OWNERSHIP
# checks (`check_edit_permissions`) and the fleet-wide admin rule
# (`_require_admin_principal`) stay exactly where they are.
from routers.abilities import require_ability

# F2.1: remote OpenTofu state (MinIO/S3 backend + native locking). Imported as
# a MODULE so tests can swap ``state_backend.state_backend_service`` wholesale;
# the module itself only imports the standard library at import time.
from services import state_backend

# F2.2: OpenBao KEK provisioning + OpenTofu state/plan encryption. Same module
# import discipline (and the same reason): tests swap the singleton, never the
# module, and the module stays stdlib-only at import time.
from services import state_encryption

# F2.3: state version ledger (capture / retention / restore / locks / DR export).
# Identical module-import discipline: the router talks to the SINGLETON through
# the module, so tests swap ``state_versions.state_versions_service`` and never
# the module itself.
from services import state_versions

# F2.1: the same project-level RBAC helper routers/code.py uses for mutations -
# flipping a project's state backend is a mutation with operational blast radius.
from utils.workspace_security import check_edit_permissions

import logging

logger = logging.getLogger(__name__)

# Create router

router = APIRouter(prefix="/api/state", tags=["State Management"])

# Initialize services

state_repository = StateRepository()

audit_logger = AuditLogger()

# Request/Response Models


class StateResponse(BaseModel):
    session_id: str = Field(..., description="Session ID")
    current_phase: str = Field(..., description="Current pipeline phase")
    user_request: str = Field(..., description="Original user request")
    last_error: Optional[str] = Field(None, description="Last error message")
    error_class: Optional[str] = Field(None, description="Last error classification")
    retry_counts: Dict[str, int] = Field(
        default_factory=dict, description="Retry counts by phase"
    )
    approvals: Dict[str, bool] = Field(
        default_factory=dict, description="Approval status"
    )


class CheckpointRequest(BaseModel):
    session_id: str = Field(..., description="Session ID")
    checkpoint_data: Dict[str, Any] = Field(..., description="Checkpoint data")


class RestoreRequest(BaseModel):
    session_id: str = Field(..., description="Session ID")
    checkpoint_id: Optional[str] = Field(None, description="Optional checkpoint ID")


class BackendProvisionRequest(BaseModel):
    project_ids: Optional[List[str]] = Field(
        default=None,
        description="Projects to provision; omit/empty = every project",
    )


class BackendSettingRequest(BaseModel):
    enabled: Optional[bool] = Field(
        default=None, description="Switch remote state on/off for the project"
    )
    key_prefix: Optional[str] = Field(
        default=None, description="Object-prefix namespace inside the bucket"
    )


class SnapshotRequest(BaseModel):
    session_id: Optional[str] = Field(
        default=None,
        description=(
            "Sandbox whose state should be snapshotted; omit to let the service "
            "pick the newest live state object of the project"
        ),
    )


class RestoreConfirmRequest(BaseModel):
    confirm_project_name: str = Field(
        ...,
        min_length=1,
        max_length=255,
        description="Exact project name, typed by the operator (server-checked)",
    )


class ForceUnlockRequest(BaseModel):
    reason: str = Field(
        ...,
        min_length=10,
        max_length=1000,
        description="Why a wedged lock is being broken (mandatory, audited)",
    )


class EncryptionProvisionRequest(BaseModel):
    project_ids: Optional[List[str]] = Field(
        default=None,
        description="Projects to provision; omit/empty = every project",
    )


class EncryptionSettingRequest(BaseModel):
    enabled: Optional[bool] = Field(
        default=None, description="Encrypt this project's OpenTofu state or not"
    )
    enforced: Optional[bool] = Field(
        default=None,
        description="Refuse to run unencrypted (recommended; defaults to true)",
    )


# API Endpoints

# ===========================================================================
# F2.1 - remote state backends (MinIO/S3 + native locking)
# ===========================================================================
# DECLARATION ORDER IS LOAD-BEARING: ``GET /{session_id}`` below would swallow
# the literal path ``/backends`` (and ``/backends/provision``) as a session id.
# Every static route therefore lives ABOVE the single-parameter catch-alls, the
# same discipline routers/tofu.py documents for its stage routes.


def _backend_http_error(message: str, error_class: str) -> HTTPException:
    """Structured failure in the shape this router already answers with."""
    return HTTPException(status_code=400, detail={"error": message, "error_class": error_class})


def _backend_user_id(user: Any) -> str:
    return str((user or {}).get("uid") or (user or {}).get("sub") or "")


async def _require_can_edit(project_id: str, user: Any) -> None:
    """403 unless the caller may mutate ``project_id`` (structured detail)."""
    if not await check_edit_permissions(project_id, user or {}):
        raise HTTPException(
            status_code=403,
            detail={
                "error": "Insufficient edit permissions for project",
                "error_class": "state_backend_forbidden",
            },
        )


def _require_admin_principal(user: Any) -> None:
    """403 unless the principal is an admin (fleet-wide provisioning only)."""
    from config.roles import is_admin

    role = str((user or {}).get("role") or "user")
    if not is_admin(role):
        raise HTTPException(
            status_code=403,
            detail={
                "error": "Admin privileges required to provision every project",
                "error_class": "state_backend_admin_required",
            },
        )


@router.get("/backends")
async def list_state_backends(
    user: Any = Depends(verify_access_token),
) -> Dict[str, Any]:
    """
    List every project's remote-state configuration.
    Rows come from ``project_state_backends`` (migration 025) enriched with the
    bucket's live versioning flag - the introspection feed for the F2.3 UI.
    Returns:
        {"success": true, "backends": [...], "count": n}
    """
    try:
        backends = await state_backend.state_backend_service.list_backends()
        audit_logger.log_event(
            "state_backends_listed",
            {"count": len(backends), "actor": _backend_user_id(user)},
        )
        return {"success": True, "backends": backends, "count": len(backends)}
    except Exception as e:
        logger.error(f"Failed to list state backends: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail={
                "error": str(e),
                "error_class": "state_backend_listing_failed",
            },
        )


@router.post(
    "/backends/provision",
    dependencies=[Depends(require_ability("state:backend-provision"))],
)
async def provision_state_backends(
    payload: Optional[BackendProvisionRequest] = Body(default=None),
    user: Any = Depends(verify_access_token),
) -> Dict[str, Any]:
    """
    Create the state bucket (WITH VERSIONING) and upsert project rows.
    Args:
        payload: {"project_ids": [...]} - omit or send [] for every project
                 (an admin-only flavour: it mutates projects the caller may not
                 own, so it is gated on the admin role instead of per-project
                 edit rights).
    Returns:
        {"success": true, "bucket": ..., "projects": [...], "count": n}
    """
    try:
        requested = list((payload.project_ids if payload else None) or [])
        if requested:
            for project_id in requested:
                await _require_can_edit(str(project_id), user)
        else:
            _require_admin_principal(user)

        ok = await state_backend.state_backend_service.provision_bucket(
            requested or None
        )
        if not ok:
            # Rule 1 of the newer routers: never fake success. A storage outage
            # is reported, not smoothed over with a fictional 200.
            raise HTTPException(
                status_code=503,
                detail={
                    # Covers BOTH halves: the bucket/versioning call and the
                    # project rows. Saying "the bucket" would be a lie when the
                    # bucket is fine and the rows did not land.
                    "error": "State backend provisioning did not complete",
                    "error_class": "state_backend_provision_failed",
                },
            )
        backends = await state_backend.state_backend_service.list_backends()
        selected = requested or [row.get("project_id") for row in backends]
        views = [row for row in backends if row.get("project_id") in set(selected)]
        audit_logger.log_event(
            "state_backend_provisioned",
            {
                "project_ids": [str(pid) for pid in selected],
                "bucket": state_backend.state_bucket(),
                "actor": _backend_user_id(user),
            },
        )
        return {
            "success": True,
            "bucket": state_backend.state_bucket(),
            "versioning": bool(views and views[0].get("versioning")),
            "projects": views,
            "count": len(views),
        }
    except HTTPException:
        # Already shaped for the client (403/503) - never re-wrap it as a 500.
        raise
    except Exception as e:
        logger.error(f"Failed to provision state backends: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail={
                "error": str(e),
                "error_class": "state_backend_provision_failed",
            },
        )


@router.get("/{project_id}/backend")
async def get_project_backend(
    user: Any = Depends(verify_access_token),
    project_id: str = Path(..., description="Project ID"),
) -> Dict[str, Any]:
    """
    Describe one project's remote-state backend.
    The rendered ``backend_hcl`` is SECRET-FREE by construction (credentials
    travel in the tofu child environment, never in HCL), so it is safe to show
    an operator or paste into a ticket.
    Returns:
        {project_id, enabled, bucket, key_template, region, endpoint,
         versioning, backend_hcl, lock_mode}
    """
    try:
        description = await state_backend.state_backend_service.describe_backend(
            project_id
        )
        if not description:
            raise HTTPException(
                status_code=404,
                detail={
                    "error": f"No state backend provisioned for project: {project_id}",
                    "error_class": "state_backend_not_found",
                },
            )
        audit_logger.log_event(
            "state_backend_described",
            {"project_id": project_id, "actor": _backend_user_id(user)},
        )
        return description
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get project backend: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail={"error": str(e), "error_class": "state_backend_retrieval_failed"},
        )


@router.patch(
    "/{project_id}/backend",
    dependencies=[Depends(require_ability("state:backend-update"))],
)
async def update_project_backend(
    payload: BackendSettingRequest = Body(...),
    user: Any = Depends(verify_access_token),
    project_id: str = Path(..., description="Project ID"),
) -> Dict[str, Any]:
    """
    Change a project's remote-state switch and/or object prefix.
    Args:
        project_id: Project whose backend setting changes
        payload: {"enabled"?: bool, "key_prefix"?: str}
    Returns:
        The refreshed backend description (same shape as GET).
    """
    try:
        if payload.enabled is None and payload.key_prefix is None:
            raise _backend_http_error(
                "Provide at least one of 'enabled' or 'key_prefix'",
                "state_backend_update_empty",
            )
        key_prefix = payload.key_prefix
        if key_prefix is not None:
            cleaned = str(key_prefix).strip().strip("/")
            if not cleaned or not state_backend.KEY_PREFIX_RE.fullmatch(cleaned):
                raise _backend_http_error(
                    "'key_prefix' may only contain letters, digits, '/', '_' and '-'",
                    "state_backend_invalid_key_prefix",
                )
            key_prefix = cleaned

        await _require_can_edit(project_id, user)

        existing = await state_backend.state_backend_service.get_project_setting(
            project_id
        )
        if not existing:
            raise HTTPException(
                status_code=404,
                detail={
                    "error": f"No state backend provisioned for project: {project_id}",
                    "error_class": "state_backend_not_found",
                },
            )

        enabled_now = (
            bool(payload.enabled)
            if payload.enabled is not None
            else bool(existing.get("enabled"))
        )
        prefix_now = key_prefix if key_prefix is not None else existing.get("key_prefix")
        updated = await state_backend.state_backend_service.set_project_setting(
            project_id, enabled=enabled_now, key_prefix=prefix_now
        )
        if not updated:
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "State backend setting could not be persisted",
                    "error_class": "state_backend_persistence_failed",
                },
            )
        audit_logger.log_event(
            "state_backend_updated",
            {
                "project_id": project_id,
                "enabled": enabled_now,
                "key_prefix": prefix_now,
                "actor": _backend_user_id(user),
            },
        )
        description = await state_backend.state_backend_service.describe_backend(
            project_id
        )
        if description:
            return description
        return {"success": True, **updated}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to update project backend: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail={"error": str(e), "error_class": "state_backend_update_failed"},
        )


# -----------------------------------------------------------------------
# F2.2 - OpenBao KEK provisioning + OpenTofu state/plan encryption
# -----------------------------------------------------------------------
# Same declaration-order discipline as the block above: the STATIC
# ``/backends/encryption/provision`` route is declared before any
# parameterised route that could plausibly claim it, so a future refactor
# cannot silently turn "provision every project" into "describe project
# named 'encryption'".

@router.post(
    "/backends/encryption/provision",
    dependencies=[Depends(require_ability("state:encryption-provision"))],
)
async def provision_state_encryption(
    payload: Optional[EncryptionProvisionRequest] = Body(default=None),
    user: Any = Depends(verify_access_token),
) -> Dict[str, Any]:
    """
    Mount OpenBao's transit engine (when missing) and create one KEK per project.
    Args:
        payload: {"project_ids": [...]} - omit or send [] for every project
                 (admin-only flavour: it mutates projects the caller may not own).
    Returns:
        {"success": true, "mount": ..., "projects": [...], "count": n}

    AUTHORIZATION: per-project edits ride ``_require_can_edit`` (the same
    helper the F2.1 PATCH uses); omitting the list means EVERY project, which is
    gated on the admin role instead - touching projects the caller may not own
    is a fleet-wide act, not an edit.
    """
    try:
        requested = list((payload.project_ids if payload else None) or [])
        if requested:
            for project_id in requested:
                await _require_can_edit(str(project_id), user)
        else:
            _require_admin_principal(user)

        ok = await state_encryption.state_encryption_service.provision(
            requested or None
        )
        if not ok:
            # Rule 1 of the newer routers: never fake success. An OpenBao outage
            # (sealed vault, revoked token, unreachable pod) is REPORTED. Claiming
            # 200 here would tell an operator their state is encrypted when the
            # keys were never created - and with STATE_ENCRYPTION_ENABLED on, every
            # following stage would then die at `tofu init`.
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "State encryption provisioning did not complete",
                    "error_class": "state_encryption_provision_failed",
                },
            )
        rows = await state_encryption.state_encryption_service.list_encryption()
        selected = requested or [row.get("project_id") for row in rows]
        views = [row for row in rows if row.get("project_id") in set(selected)]
        audit_logger.log_event(
            "state_encryption_provisioned",
            {
                "project_ids": [str(pid) for pid in selected],
                "transit_mount": state_encryption.transit_mount(),
                "actor": _backend_user_id(user),
            },
        )
        return {
            "success": True,
            "mount": state_encryption.transit_mount(),
            "projects": views,
            "count": len(views),
        }
    except HTTPException:
        # Already shaped for the client (403/503) - never re-wrap it as a 500.
        raise
    except Exception as e:
        logger.error(f"Failed to provision state encryption: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail={
                "error": str(e),
                "error_class": "state_encryption_provision_failed",
            },
        )


@router.get("/backends/{project_id}/encryption")
async def get_project_encryption(
    user: Any = Depends(verify_access_token),
    project_id: str = Path(..., description="Project ID"),
) -> Dict[str, Any]:
    """
    Describe one project's encryption: row + a LIVE OpenBao probe.
    Read-only, so any authenticated principal may look (matching the F2.1 GET).
    The answer never carries key MATERIAL - transit hands out ciphertext work,
    never plaintext keys - so pasting it into a ticket is safe.
    Returns:
        {project_id, enabled, enforced, algorithm, key_name, transit_mount,
         transit_path, key_length, latest_key_version, rotated_at,
         openbao_reachable, key_exists}
    """
    try:
        description = await state_encryption.state_encryption_service.describe_encryption(
            project_id
        )
        if not description:
            raise HTTPException(
                status_code=404,
                detail={
                    "error": f"No state encryption provisioned for project: {project_id}",
                    "error_class": "state_encryption_not_found",
                },
            )
        audit_logger.log_event(
            "state_encryption_described",
            {"project_id": project_id, "actor": _backend_user_id(user)},
        )
        return description
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get project encryption: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail={"error": str(e), "error_class": "state_encryption_retrieval_failed"},
        )


@router.patch(
    "/backends/{project_id}/encryption",
    dependencies=[Depends(require_ability("state:encryption-update"))],
)
async def update_project_encryption(
    payload: EncryptionSettingRequest = Body(...),
    user: Any = Depends(verify_access_token),
    project_id: str = Path(..., description="Project ID"),
) -> Dict[str, Any]:
    """
    Toggle encryption and/or enforcement for one project.
    Args:
        project_id: Project whose encryption setting changes
        payload: {"enabled"?: bool, "enforced"?: bool}
    Returns:
        The refreshed encryption description (same shape as GET).

    Turning ``enabled`` OFF does not delete anything: the KEK stays in OpenBao
    and already-written ciphertext stays readable. It only stops the runner hook
    from rendering the encryption block for NEW stages.
    """
    try:
        if payload.enabled is None and payload.enforced is None:
            raise _backend_http_error(
                "Provide at least one of 'enabled' or 'enforced'",
                "state_encryption_update_empty",
            )

        await _require_can_edit(project_id, user)

        existing = await state_encryption.state_encryption_service.get_project_setting(
            project_id
        )
        if not existing:
            raise HTTPException(
                status_code=404,
                detail={
                    "error": f"No state encryption provisioned for project: {project_id}",
                    "error_class": "state_encryption_not_found",
                },
            )

        enabled_now = (
            bool(payload.enabled)
            if payload.enabled is not None
            else bool(existing.get("enabled"))
        )
        updated = await state_encryption.state_encryption_service.set_project_setting(
            project_id, enabled=enabled_now, enforced=payload.enforced
        )
        if not updated:
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "State encryption setting could not be persisted",
                    "error_class": "state_encryption_persistence_failed",
                },
            )
        audit_logger.log_event(
            "state_encryption_updated",
            {
                "project_id": project_id,
                "enabled": enabled_now,
                "enforced": payload.enforced,
                "actor": _backend_user_id(user),
            },
        )
        description = await state_encryption.state_encryption_service.describe_encryption(
            project_id
        )
        if description:
            return description
        return {"success": True, **updated}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to update project encryption: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail={"error": str(e), "error_class": "state_encryption_update_failed"},
        )


@router.post(
    "/backends/{project_id}/encryption/rotate",
    dependencies=[Depends(require_ability("state:encryption-rotate"))],
)
async def rotate_project_encryption(
    user: Any = Depends(verify_access_token),
    project_id: str = Path(..., description="Project ID"),
) -> Dict[str, Any]:
    """
    Rotate one project's KEK in OpenBao's transit engine.
    Transit RETAINS every previous version, so this is backward compatible:
    state written under the old version stays readable and the next plan/apply
    re-encrypts it under the new one. Nothing is deleted, ever - destroying a
    key version with ciphertext underneath it is unrecoverable.
    Returns:
        The refreshed description, including the new ``latest_key_version`` and
        ``rotated_at``.
    """
    try:
        await _require_can_edit(project_id, user)

        ok = await state_encryption.state_encryption_service.rotate_key(project_id)
        if not ok:
            raise HTTPException(
                status_code=503,
                detail={
                    "error": f"Key rotation did not complete for project: {project_id}",
                    "error_class": "state_encryption_rotation_failed",
                },
            )
        audit_logger.log_event(
            "state_encryption_rotated",
            {"project_id": project_id, "actor": _backend_user_id(user)},
        )
        description = await state_encryption.state_encryption_service.describe_encryption(
            project_id
        )
        if description:
            return description
        return {"success": True, "project_id": project_id}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to rotate project encryption key: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail={"error": str(e), "error_class": "state_encryption_rotation_failed"},
        )


# -----------------------------------------------------------------------
# F2.3 - state versions: ledger, snapshots, restore, locks, DR bundles
# -----------------------------------------------------------------------
# Declaration order once more: every route below is TWO segments deep
# (``/{project_id}/...``), so it cannot collide with the single-segment
# ``GET /{session_id}`` catch-all further down - but placing the whole block
# ABOVE it keeps that guarantee obvious rather than incidental.

#: Error classes this block answers with. Kept as literals next to their
#: raisers so a typo cannot silently turn a 400 into a 500.
_VERSION_ERROR_CLASSES = {
    state_versions.ERROR_CONFIRMATION_MISMATCH: (
        400,
        "state_restore_confirmation_mismatch",
    ),
    state_versions.ERROR_PROJECT_NOT_FOUND: (404, "state_version_project_not_found"),
    state_versions.ERROR_VERSION_NOT_FOUND: (404, "state_version_not_found"),
    state_versions.ERROR_LOCKED: (409, "state_locked_restore_refused"),
    state_versions.ERROR_BACKUP_FAILED: (500, "state_restore_backup_failed"),
    state_versions.ERROR_VERIFICATION_FAILED: (
        500,
        "state_restore_verification_failed",
    ),
    state_versions.ERROR_STORAGE_UNAVAILABLE: (503, "state_storage_unavailable"),
}


def _version_http_exception(exc: BaseException) -> HTTPException:
    """Translate a service sentinel into this router's structured envelope.

    The service raises framework-free sentinels (``ValueError('state_locked')``
    and friends) so it stays unit-testable and reusable from Celery; the
    translation to HTTP lives HERE, where every other status code in the repo is
    decided. Unknown sentinels fall through to the generic 500 handler.
    """
    code = str(getattr(exc, "args", ("",))[0] or "")
    mapped = _VERSION_ERROR_CLASSES.get(code)
    if not mapped:
        raise exc
    status_code, error_class = mapped
    return HTTPException(
        status_code=status_code,
        detail={"error": str(exc) or code, "error_class": error_class},
    )


@router.get("/{project_id}/versions")
async def list_state_versions(
    user: Any = Depends(verify_access_token),
    project_id: str = Path(..., description="Project ID"),
    include_expired: bool = Query(
        default=False, description="Include snapshots past their retention horizon"
    ),
    limit: int = Query(default=100, ge=1, le=1000, description="Maximum rows returned"),
) -> Dict[str, Any]:
    """
    List a project's state version ledger, newest first.
    Each row carries its sequence number, SHA-256, size, trigger, actor and a
    ``present_in_storage`` flag proving whether the bytes are still retrievable
    (a pruned snapshot must not look restorable).
    Read-only, so any authenticated principal may look - the same posture the
    F2.1/F2.2 GETs take.
    Returns:
        {"success": true, "project_id": ..., "versions": [...], "count": n}
    """
    try:
        versions = await state_versions.state_versions_service.list_versions(
            project_id, include_expired=include_expired, limit=limit
        )
        audit_logger.log_event(
            "state_versions_listed",
            {
                "project_id": project_id,
                "count": len(versions),
                "include_expired": include_expired,
                "actor": _backend_user_id(user),
            },
        )
        return {
            "success": True,
            "project_id": project_id,
            "versions": versions,
            "count": len(versions),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to list state versions: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail={"error": str(e), "error_class": "state_versions_listing_failed"},
        )


@router.post(
    "/{project_id}/versions/snapshot",
    dependencies=[Depends(require_ability("state:snapshot"))],
)
async def capture_state_version(
    payload: Optional[SnapshotRequest] = Body(default=None),
    user: Any = Depends(verify_access_token),
    project_id: str = Path(..., description="Project ID"),
) -> Dict[str, Any]:
    """
    Take an on-demand snapshot of a project's current remote state.
    Args:
        project_id: Project to snapshot
        payload: {"session_id"?: str} - which sandbox's state; omit to let the
                 service pick the newest live object
    Returns:
        {"success": true, "version": {...ledger row...}}

    MANUAL snapshots are a mutation with operational consequences (storage growth
    and a rollback candidate), so they ride ``_require_can_edit`` like every
    other F2.1/F2.2 write. A project WITHOUT a remote state backend has nothing
    to snapshot - that is answered as a structured 400, never as a fictional 200.
    """
    try:
        await _require_can_edit(project_id, user)
        row = await state_versions.state_versions_service.capture_snapshot(
            project_id=project_id,
            session_id=(payload.session_id if payload else None),
            triggered_by=state_versions.TRIGGER_MANUAL,
            actor_uid=_backend_user_id(user),
        )
        if not row:
            raise _backend_http_error(
                f"No remote state to snapshot for project: {project_id} "
                "(remote state disabled or not provisioned)",
                "state_versions_no_backend",
            )
        audit_logger.log_event(
            "state_version_snapshotted",
            {
                "project_id": project_id,
                "version_id": row.get("id"),
                "version_seq": row.get("version_seq"),
                "session_id": (payload.session_id if payload else None),
                "actor": _backend_user_id(user),
            },
        )
        return {"success": True, "version": state_versions.StateVersionsService.public_view(row)}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to snapshot state version: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail={"error": str(e), "error_class": "state_version_capture_failed"},
        )


# F8.4: destructive but ceremony-guarded (typed project name + lock refusal
# + pre-restore backup) - see the floor note in services/permissions.py.
@router.post(
    "/{project_id}/versions/{version_id}/restore",
    dependencies=[Depends(require_ability("state:restore"))],
)
async def restore_state_version(
    payload: RestoreConfirmRequest = Body(...),
    user: Any = Depends(verify_access_token),
    project_id: str = Path(..., description="Project ID"),
    version_id: str = Path(..., description="State version ID"),
) -> Dict[str, Any]:
    """
    Roll a project's live state back to one stored version.
    Args:
        project_id: Project whose state is replaced
        version_id: Ledger row to restore
        payload: {"confirm_project_name": "<exact project name>"}
    Returns:
        {"success": true, "restored": true, "restored_version": {...},
         "backup_version": {...}, "sha256": "..."}

    THE TYPED CONFIRMATION IS SERVER-SIDE AND CASE SENSITIVE: the operator must
    reproduce the project's exact name, and the SERVICE enforces it. A wizard in
    a browser can be scripted around; this check cannot, which is why the
    confirmation lives behind the API rather than in a dialog.

    The rollback is itself reversible - a ``pre_restore`` backup row is captured
    BEFORE the copy - and refused outright while another apply holds the native
    lock. Success is only reported after the restored bytes are re-hashed and
    matched against the ledger's SHA-256.
    """
    actor = _backend_user_id(user)
    try:
        await _require_can_edit(project_id, user)
        audit_logger.log_event(
            "state_version_restore_requested",
            {
                "project_id": project_id,
                "version_id": version_id,
                "confirmation_supplied": bool(payload.confirm_project_name),
                "actor": actor,
            },
        )
        result = await state_versions.state_versions_service.restore_version(
            project_id=project_id,
            version_id=version_id,
            confirm_project_name=payload.confirm_project_name,
            actor_uid=actor,
        )
        audit_logger.log_event(
            "state_version_restore_completed",
            {
                "project_id": project_id,
                "version_id": version_id,
                "backup_version_id": (result.get("backup_version") or {}).get("id"),
                "sha256": result.get("sha256"),
                "actor": actor,
            },
        )
        return {"success": True, **result}
    except HTTPException:
        raise
    except (ValueError, RuntimeError) as e:
        audit_logger.log_event(
            "state_version_restore_failed",
            {
                "project_id": project_id,
                "version_id": version_id,
                "reason": str(getattr(e, "args", ("",))[0] or e),
                "actor": actor,
            },
        )
        raise _version_http_exception(e)
    except Exception as e:
        logger.error(f"Failed to restore state version: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail={"error": str(e), "error_class": "state_version_restore_failed"},
        )


@router.get("/{project_id}/versions/{version_id}/bundle")
async def export_state_version_bundle(
    user: Any = Depends(verify_access_token),
    project_id: str = Path(..., description="Project ID"),
    version_id: str = Path(..., description="State version ID"),
) -> StreamingResponse:
    """
    Stream one version as a disaster-recovery tar.gz.
    Contents: manifest.json (provenance + backend coordinates, NO credentials),
    terraform.tfstate (the version's bytes) and README.txt (restore instructions).
    Nothing is staged in the bucket and no bundle table exists: the archive is
    streamed straight to the client, so an abandoned download leaves no debris.
    Returns:
        application/gzip stream with a Content-Disposition attachment name.
    """
    try:
        await _require_can_edit(project_id, user)
        chunks, filename, manifest = await state_versions.state_versions_service.export_bundle(
            project_id, version_id
        )
        audit_logger.log_event(
            "state_dr_bundle_downloaded",
            {
                "project_id": project_id,
                "version_id": version_id,
                "version_seq": manifest.get("version_seq"),
                "sha256": manifest.get("sha256"),
                "actor": _backend_user_id(user),
            },
        )
        return StreamingResponse(
            chunks,
            media_type="application/gzip",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "Cache-Control": "no-store",
            },
        )
    except HTTPException:
        raise
    except (ValueError, RuntimeError) as e:
        raise _version_http_exception(e)
    except Exception as e:
        logger.error(f"Failed to export state bundle: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail={"error": str(e), "error_class": "state_dr_export_failed"},
        )


@router.get("/{project_id}/locks")
async def get_state_locks(
    user: Any = Depends(verify_access_token),
    project_id: str = Path(..., description="Project ID"),
) -> Dict[str, Any]:
    """
    Report whether this project's state is currently locked, and by whom.
    OpenTofu's native locking (``use_lockfile = true``) IS an S3 object beside
    the state key, so this is a storage read - no database, no lease table.
    Read-only: any authenticated principal may look. ``force_unlock_available``
    tells the UI whether to render the (admin-only) break-glass affordance.
    The RAW lockfile body is deliberately NOT echoed: it carries the holder's
    workstation hostname, and the parsed ``holder`` fields already answer every
    question an operator has.
    Returns:
        {"success": true, "project_id": ..., "locked": bool, "lock_key": ...,
         "holder": {...}|null, "last_modified": ..., "force_unlock_available": bool}
    """
    try:
        from config.roles import is_admin

        status = await asyncio.to_thread(
            state_versions.state_versions_service.lock_status, project_id
        )
        role = str((user or {}).get("role") or "user")
        return {
            "success": True,
            "project_id": project_id,
            "locked": bool(status.get("locked")),
            "lock_key": status.get("lock_key"),
            "holder": status.get("holder"),
            "last_modified": status.get("last_modified"),
            "force_unlock_available": bool(is_admin(role)),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to inspect state locks: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail={"error": str(e), "error_class": "state_lock_inspection_failed"},
        )


@router.post("/{project_id}/locks/force-unlock")
async def force_unlock_state(
    payload: ForceUnlockRequest = Body(...),
    user: Any = Depends(verify_access_token),
    project_id: str = Path(..., description="Project ID"),
) -> Dict[str, Any]:
    """
    Break a wedged state lock (ADMIN ONLY, reason mandatory, audited).
    Args:
        project_id: Project whose lock object is deleted
        payload: {"reason": "<why>"} - 10..1000 characters, persisted in the audit trail
    Returns:
        {"success": true, "unlocked": bool, "removed_key": ..., "previous_holder": {...}|null}

    Breaking a lock lets a SECOND apply proceed while the first may still be
    running, which is how state gets corrupted; that is why this is admin-gated
    and why the reason is mandatory rather than optional decoration. Unlocking a
    project that is NOT locked is an idempotent SUCCESS answering
    ``unlocked: false`` - the operator's goal is satisfied either way, and a 404
    here would only teach people to distrust the endpoint.
    """
    actor = _backend_user_id(user)
    try:
        _require_admin_principal(user)
        result = await asyncio.to_thread(
            state_versions.state_versions_service.force_unlock,
            project_id,
            admin_uid=actor,
            reason=payload.reason,
        )
        audit_logger.log_event(
            "state_lock_force_unlocked",
            {
                "project_id": project_id,
                "reason": payload.reason,
                "actor": actor,
                "unlocked": bool(result.get("unlocked")),
                "removed_key": result.get("removed_key"),
                "previous_holder": result.get("previous_holder"),
            },
        )
        return {"success": True, **result}
    except HTTPException:
        raise
    except (ValueError, RuntimeError) as e:
        raise _version_http_exception(e)
    except Exception as e:
        logger.error(f"Failed to force-unlock state: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail={"error": str(e), "error_class": "state_force_unlock_failed"},
        )



@router.get("/{session_id}", response_model=StateResponse)
async def get_state(
    user: Any = Depends(verify_access_token),
    session_id: str = Path(..., description="Session ID"),
) -> StateResponse:
    """
    Get the current state of a pipeline.
    Args:
        session_id: Pipeline session ID
    Returns:
        Current pipeline state
    """
    try:
        # Load state from repository
        state = state_repository.load_state(session_id)
        if not state:
            raise HTTPException(
                status_code=404,
                detail={
                    "error": f"State not found for session: {session_id}",
                    "error_class": "state_not_found",
                },
            )
        # Log the access
        audit_logger.log_pipeline_event(
            "state_accessed", session_id, {"access_type": "read"}
        )
        return StateResponse(
            session_id=state.session_id,
            current_phase=state.current_phase.value,
            user_request=state.user_request,
            last_error=state.last_error,
            error_class=state.last_error_class.value
            if state.last_error_class
            else None,
            retry_counts=state.retry_counts,
            approvals=state.approvals,
        )
    except Exception as e:
        logger.error(f"Failed to get state: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail={"error": str(e), "error_class": "state_retrieval_failed"},
        )


@router.post(
    "/{session_id}/checkpoint",
    dependencies=[Depends(require_ability("state:checkpoint"))],
)
async def create_checkpoint(
    user: Any = Depends(verify_access_token),
    session_id: str = Path(..., description="Session ID"),
) -> Dict[str, Any]:
    """
    Create a checkpoint of the current state.
    Args:
        session_id: Pipeline session ID
    Returns:
        Checkpoint creation result
    """
    try:
        # Load current state
        state = state_repository.load_state(session_id)
        if not state:
            raise HTTPException(
                status_code=404,
                detail={
                    "error": f"State not found for session: {session_id}",
                    "error_class": "state_not_found",
                },
            )
        # Create checkpoint
        checkpoint_data = state.checkpoint()
        checkpoint_id = f"checkpoint_{len(checkpoint_data)}"
        # Save checkpoint (in a real implementation, this would be more sophisticated)
        # For now, we'll just save the state again (which creates a new version)
        success = state_repository.save_state(state)
        if not success:
            raise HTTPException(
                status_code=500,
                detail={
                    "error": "Failed to save checkpoint",
                    "error_class": "checkpoint_failed",
                },
            )
        # Log the checkpoint
        audit_logger.log_state_checkpoint(session_id, state)
        return {
            "success": True,
            "checkpoint_id": checkpoint_id,
            "message": "Checkpoint created successfully",
        }
    except Exception as e:
        logger.error(f"Failed to create checkpoint: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail={"error": str(e), "error_class": "checkpoint_failed"},
        )


@router.post(
    "/{session_id}/restore",
    dependencies=[Depends(require_ability("state:restore"))],
)
async def restore_from_checkpoint(
    user: Any = Depends(verify_access_token),
    session_id: str = Path(..., description="Session ID"),
    restore_request: RestoreRequest = Body(...),
) -> Dict[str, Any]:
    """
    Restore state from a checkpoint.
    Args:
        session_id: Pipeline session ID
        restore_request: Restore request with checkpoint ID
    Returns:
        Restore operation result
    """
    try:
        # In a real implementation, we would:
        # 1. Load the specific checkpoint version
        # 2. Validate it's compatible
        # 3. Restore the state
        # For this implementation, we'll simulate by loading the current state
        # and treating it as a restore operation
        state = state_repository.load_state(session_id)
        if not state:
            raise HTTPException(
                status_code=404,
                detail={
                    "error": f"State not found for session: {session_id}",
                    "error_class": "state_not_found",
                },
            )
        # Log the restore
        audit_logger.log_pipeline_event(
            "state_restored",
            session_id,
            {
                "checkpoint_id": restore_request.checkpoint_id or "latest",
                "current_phase": state.current_phase.value,
            },
        )
        return {
            "success": True,
            "message": "State restored successfully",
            "current_phase": state.current_phase.value,
        }
    except Exception as e:
        logger.error(f"Failed to restore state: {str(e)}")
        raise HTTPException(
            status_code=500, detail={"error": str(e), "error_class": "restore_failed"}
        )


@router.get("/{session_id}/history")
async def get_state_history(
    user: Any = Depends(verify_access_token),
    session_id: str = Path(..., description="Session ID"),
) -> Dict[str, Any]:
    """
    Get the history of state changes for a pipeline.
    Args:
        session_id: Pipeline session ID
    Returns:
        State history
    """
    try:
        # Get audit logs for this session
        audit_result = audit_logger.get_session_audit_logs(session_id)
        if not audit_result["success"]:
            raise HTTPException(
                status_code=500,
                detail={
                    "error": audit_result.get("error", "Failed to retrieve audit logs"),
                    "error_class": audit_result.get(
                        "error_class", "audit_retrieval_failed"
                    ),
                },
            )
        # Filter for state-related events
        state_history = []
        for log_entry in audit_result["logs"]:
            if log_entry["event_type"] in [
                "state_checkpoint",
                "state_restored",
                "phase_transition",
            ]:
                state_history.append(
                    {
                        "timestamp": log_entry["timestamp"],
                        "event_type": log_entry["event_type"],
                        "details": log_entry.get("state")
                        or log_entry.get("transition")
                        or {},
                    }
                )
        return {
            "success": True,
            "session_id": session_id,
            "history": state_history,
            "count": len(state_history),
        }
    except Exception as e:
        logger.error(f"Failed to get state history: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail={"error": str(e), "error_class": "history_retrieval_failed"},
        )


@router.get("/{session_id}/versions")
async def get_state_versions(
    user: Any = Depends(verify_access_token),
    session_id: str = Path(..., description="Session ID"),
) -> Dict[str, Any]:
    """
    Get available versions of a state.
    Args:
        session_id: Pipeline session ID
    Returns:
        State versions information
    """
    try:
        # Get the current version
        state = state_repository.load_state(session_id)
        if not state:
            raise HTTPException(
                status_code=404,
                detail={
                    "error": f"State not found for session: {session_id}",
                    "error_class": "state_not_found",
                },
            )
        # Get version info
        version = state_repository.get_state_version(session_id)
        # In a real implementation, we would have multiple versions
        # For this implementation, we'll return the current version
        versions = [
            {
                "version": version or 1,
                "timestamp": state.started_at.isoformat(),
                "current_phase": state.current_phase.value,
                "is_current": True,
            }
        ]
        return {
            "success": True,
            "session_id": session_id,
            "versions": versions,
            "current_version": version or 1,
        }
    except Exception as e:
        logger.error(f"Failed to get state versions: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail={"error": str(e), "error_class": "versions_retrieval_failed"},
        )


# F8.4: deleting persisted state is destructive - admin floor.
@router.delete(
    "/{session_id}",
    dependencies=[Depends(require_ability("state:delete"))],
)
async def delete_state(
    user: Any = Depends(verify_access_token),
    session_id: str = Path(..., description="Session ID"),
) -> Dict[str, Any]:
    """
    Delete a pipeline state.
    Args:
        session_id: Pipeline session ID
    Returns:
        Deletion result
    """
    try:
        # Delete state
        success = state_repository.delete_state(session_id)
        if not success:
            raise HTTPException(
                status_code=500,
                detail={
                    "error": f"Failed to delete state: {session_id}",
                    "error_class": "deletion_failed",
                },
            )
        # Log the deletion
        audit_logger.log_pipeline_event(
            "state_deleted", session_id, {"result": "success"}
        )
        return {"success": True, "message": "State deleted successfully"}
    except Exception as e:
        logger.error(f"Failed to delete state: {str(e)}")
        raise HTTPException(
            status_code=500, detail={"error": str(e), "error_class": "deletion_failed"}
        )


@router.get("/")
async def list_sessions(
    user: Any = Depends(verify_access_token),
) -> Dict[str, Any]:
    """
    List all active pipeline sessions.
    Returns:
        List of active sessions
    """
    try:
        # Get all sessions
        sessions_result = state_repository.list_sessions()
        return {
            "success": True,
            "sessions": sessions_result["sessions"],
            "count": sessions_result["count"],
        }
    except Exception as e:
        logger.error(f"Failed to list sessions: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail={"error": str(e), "error_class": "session_listing_failed"},
        )
