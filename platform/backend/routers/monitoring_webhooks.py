# SPDX-License-Identifier: MPL-2.0
"""Monitoring intake: the OPTIONAL AWS Config/EventBridge relay (EVOLUTION-PLAN F7.2).

=========================================================  ===============================
``POST /api/monitoring/webhooks/aws-config``               Receive one signed delivery.
``GET  /api/monitoring/webhooks/aws-config/status``        Is the relay armed? What landed?
``GET  /api/monitoring/webhooks/aws-config/template``      Download the customer stack.
=========================================================  ===============================

PULL STAYS THE DEFAULT
----------------------
IaCGenie monitors cloud accounts by POLLING with read-only credentials: outbound
traffic only, no inbound port, works behind a firewall and in an air-gapped
site. This router is the opt-in NEAR-REAL-TIME AUGMENTATION from design 1(b) of
``platform/docs/EVOLUTION-PLAN.md`` §F7 - a customer-account stack pushes AWS
Config notifications here so findings show up in seconds instead of minutes.
Installing it is a choice; ignoring it costs latency and nothing else. See
``platform/docs/AWS_CONFIG_RELAY.md``.

HMAC IS THE AUTHENTICATION FOR THE INGESTION ROUTE
--------------------------------------------------
``POST /webhooks/aws-config`` deliberately carries NO user-JWT dependency. The
caller is a Lambda in the CUSTOMER'S AWS account, not a human with a session, and
there is no identity to federate: authenticity comes from an HMAC-SHA256
signature over ``ascii(timestamp) + b"." + raw_body`` with a shared secret held in
SSM Parameter Store (customer side) and in the environment (platform side). Every
OTHER route here is an OPERATOR surface and does require
:func:`~middleware.auth_middleware.verify_access_token` plus an owner/admin role -
the download button hands out infrastructure code and the status tile leaks
account telemetry.

COEXISTENCE WITH THE SCHEDULES ROUTER
-------------------------------------
This module shares the ``/api/monitoring`` URL prefix with the F7.1 schedules
router (:mod:`routers.monitoring`). FastAPI mounts both happily; the paths here
are namespaced under ``/webhooks/aws-config[...]`` so neither shadows the other.
They are separate modules ON PURPOSE: the ingestion surface has a completely
different authentication story (machine signature vs. user JWT) and mixing them
in one file invites someone to bolt ``Depends(verify_access_token)`` onto the
webhook and break every customer relay at once.

RULES THIS MODULE REFUSES TO BREAK
----------------------------------
1. UNSIGNED IS UNPROCESSED. Bad or missing signature = 401 with a stable code;
   the body is never parsed, never stored, never logged.
2. NEVER FAKE ACCEPTANCE. No database = 503 ``STORAGE_UNAVAILABLE``, which makes
   EventBridge RETRY the delivery. Answering 200 for an event we could not write
   would silently delete a finding.
3. REDISPATCH IS IDEMPOTENT. Dedupe happens on the SHA-256 fingerprint of the
   raw body, so a redelivery answers 200 ``duplicate: true`` and writes nothing.
4. THE SECRET IS NEVER ECHOED. Errors name the headers and the formula, never
   the key material.

House style: the DB adapter is resolved LAZILY behind an injectable dependency
(as in :mod:`routers.cm` / :mod:`routers.budget`) so this module imports - and
tests - on a machine with no database drivers installed.
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from middleware.auth_middleware import verify_access_token
from services.aws_config_relay import (
    ENV_SECRET,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    REPLAY_WINDOW_SECONDS,
    SIGNATURE_PREFIX,
    RelaySignatureError,
    get_relay_secret,
    parse_config_event,
    relay_status,
    store_event,
    verify_webhook_request,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/monitoring", tags=["Monitoring"])

#: Roles permitted to read relay status or download the customer stack. Mirrors
#: :data:`routers.cm.MANAGER_ROLES` / :data:`routers.budget.MANAGER_ROLES`
#: (owner/admin) - same vocabulary, same idiom - kept module-local so this router
#: stays independently importable and independently testable.
LOCAL_MANAGER_ROLES = ("owner", "admin")

#: Repo-relative home of the downloadable CloudFormation template, resolved from
#: THIS FILE (backend root = ``parents[1]``) so the endpoint behaves identically
#: from a source checkout and from the container image.
_TEMPLATE_PATH = Path(__file__).resolve().parents[1] / "templates" / "cfn" / "aws_config_relay.yaml"

#: Filename offered to browsers downloading the template.
_TEMPLATE_FILENAME = "iacgenie-aws-config-relay.yaml"


# ---------------------------------------------------------------------------
# Adapter plumbing (lazy + duck-typed, exactly like routers.cm.get_cm_adapter)
# ---------------------------------------------------------------------------


def _current_adapter() -> Optional[Any]:
    """Live DB adapter, or ``None`` when this process has no database."""
    try:
        from db.db_provider import db_provider  # imported lazily on purpose
    except Exception:  # noqa: BLE001 - any import fault degrades to "no db"
        logger.debug("db_provider unavailable - monitoring relay runs without persistence")
        return None

    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        return None
    if not any(hasattr(adapter, verb) for verb in ("execute_query", "execute_command")):
        return None
    return adapter


async def get_monitoring_adapter() -> Optional[Any]:
    """Injectable DB seam (override in tests so nothing touches a socket).

    Named after the module rather than the feature - like :func:`routers.cm.get_cm_adapter`
    - so a test can pin "this process has no database" with one override entry.
    """
    return _current_adapter()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _http(status_code: int, code: str, message: str) -> HTTPException:
    """Structured error in the shape every consumer of this API already parses.

    Identical nesting to :func:`routers.cm._http`: ``{"error": <code>,
    "message": <prose>, "code": <code>}``. The code appearing under two keys
    looks redundant and is deliberate - older frontends read ``error``, newer
    ones read ``code``, and a webhook consumer reads neither but greps logs.
    """
    return HTTPException(
        status_code=status_code, detail={"error": code, "message": message, "code": code}
    )


def _require_manager(user: Optional[Dict[str, Any]]) -> None:
    """403 unless the caller is an owner/admin (operator surfaces only).

    Entitlement that cannot be PROVED is a denial: a missing/blank role is
    treated exactly like a lower-privileged one.
    """
    role = str((user or {}).get("role") or "").lower()
    if role not in LOCAL_MANAGER_ROLES:
        raise _http(
            403,
            "ROLE_FORBIDDEN",
            "Only project owners and admins can inspect or download the "
            "monitoring relay artefacts.",
        )


def _signature_message(code: str) -> str:
    """Corrective prose for a rejected signature - actionable, never leaky.

    Names the headers and the signing formula (both are PUBLIC knowledge: they
    appear in the docs and in the customer-side Lambda) but never hints at the
    secret itself, so a 401 doubles as usable troubleshooting.
    """
    if code == "SIGNATURE_MISMATCH":
        return (
            "Signature does not match. Compute HMAC-SHA256 over "
            "'<timestamp>' + '.' + the raw request bytes with the shared secret, "
            f"send the lowercase hex digest as '{SIGNATURE_PREFIX}<hex>' in "
            f"'{HEADER_SIGNATURE}' and the same timestamp as '{HEADER_TIMESTAMP}'. "
            "A mismatch almost always means the two sides hold different secrets."
        )
    if code == "TIMESTAMP_OUT_OF_WINDOW":
        return (
            f"The delivery timestamp is outside the {REPLAY_WINDOW_SECONDS}s replay "
            f"window; send the current unix epoch seconds in '{HEADER_TIMESTAMP}' "
            "and check clock synchronisation on both sides."
        )
    if code == "BAD_SIGNATURE_FORMAT":
        return (
            f"'{HEADER_SIGNATURE}' must be formatted as "
            f"'{SIGNATURE_PREFIX}<lowercase sha256 hex digest>'."
        )
    return (
        f"Both '{HEADER_TIMESTAMP}' and '{HEADER_SIGNATURE}' headers are required "
        "on every delivery."
    )


# ---------------------------------------------------------------------------
# POST /webhooks/aws-config - machine-to-machine, authenticated by HMAC only
# ---------------------------------------------------------------------------


@router.post("/webhooks/aws-config")
async def receive_aws_config_event(
    request: Request,
    adapter: Optional[Any] = Depends(get_monitoring_adapter),
) -> Dict[str, Any]:
    """Accept one HMAC-signed AWS Config notification from the customer relay.

    NO AUTH DEPENDENCY HERE, ON PURPOSE: the sender is a Lambda in the customer's
    account and authenticates with a signature rather than a session cookie. The
    pipeline is deliberately ordered cheapest-and-most-dangerous first:

    1. Refuse to run at all when the shared secret is unset or too weak
       (503 ``RELAY_NOT_CONFIGURED``) - an unarmed relay must not accept mail.
    2. Verify the signature over the RAW BYTES (401 with a precise code). Until
       this passes, the body is inert: not parsed, not stored, not logged.
    3. Parse the envelope defensively; malformed JSON is a 400
       ``INVALID_ENVELOPE`` (retrying it will not improve it, so the sender must
       fix its serialiser rather than have EventBridge hammer us).
    4. Persist with fingerprint dedupe; ANY storage fault is a 503
       ``STORAGE_UNAVAILABLE`` so EventBridge retries instead of dropping a
       finding on the floor.

    An optional ``?project_id=`` query parameter attributes the event to a
    project - the CFN ``WebhookUrl`` parameter may carry it, which spares
    operators a post-ingestion mapping step.
    """
    secret = get_relay_secret()
    if secret is None:
        raise _http(
            503,
            "RELAY_NOT_CONFIGURED",
            "The optional AWS Config relay is not armed: set the platform-side "
            f"shared secret in the environment variable '{ENV_SECRET}' (minimum 16 "
            "characters, e.g. `openssl rand -hex 32`) and restart the backend.",
        )

    raw = await request.body()
    try:
        verify_webhook_request(raw_body=raw, headers=request.headers, secret=secret)
    except RelaySignatureError as exc:
        logger.warning("rejecting unsigned aws-config delivery: %s", exc.code)
        raise _http(401, exc.code, _signature_message(exc.code)) from exc

    try:
        envelope = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise _http(
            400,
            "INVALID_ENVELOPE",
            "Body must be a UTF-8 encoded JSON object describing an AWS Config "
            "event delivered by EventBridge.",
        ) from exc
    if not isinstance(envelope, dict):
        raise _http(
            400,
            "INVALID_ENVELOPE",
            "Envelope must be a JSON object (a single EventBridge event), not an "
            "array or a scalar.",
        ) from None

    # Attribution hook: the CFN WebhookUrl may carry ?project_id=... so events
    # land pre-tagged. Absent or blank simply means "unattributed" - never an
    # error, because an unattributed event is still worth keeping.
    project_id = (request.query_params.get("project_id") or "").strip() or None
    fingerprint = hashlib.sha256(raw).hexdigest()
    parsed = parse_config_event(envelope)

    if adapter is None:
        raise _http(
            503,
            "STORAGE_UNAVAILABLE",
            "No database adapter is connected, so the event cannot be recorded. "
            "EventBridge will retry this delivery; restore the database to drain "
            "the backlog.",
        )

    try:
        stored = await store_event(
            adapter,
            parsed,
            raw_body=raw,
            fingerprint=fingerprint,
            project_id=project_id,
        )
    except Exception as exc:  # noqa: BLE001 - 503 keeps EventBridge retrying
        logger.exception("failed to persist aws-config delivery %s", fingerprint[:12])
        raise _http(
            503,
            "STORAGE_UNAVAILABLE",
            "The event could not be written to storage. EventBridge will retry "
            "this delivery; investigate the database.",
        ) from exc

    logger.info(
        "aws-config delivery %s recorded (duplicate=%s, resource=%s)",
        fingerprint[:12],
        stored.get("duplicate"),
        parsed.get("resource_id"),
    )
    return {
        "accepted": True,
        "duplicate": bool(stored.get("duplicate")),
        "fingerprint": fingerprint,
        "detail_type": parsed.get("detail_type"),
        "resource_id": parsed.get("resource_id"),
        "event_row_id": stored.get("event_row_id"),
        "project_id": project_id,
    }


# ---------------------------------------------------------------------------
# GET /webhooks/aws-config/status - operator surface (owner/admin)
# ---------------------------------------------------------------------------


@router.get("/webhooks/aws-config/status")
async def aws_config_relay_tile(
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_monitoring_adapter),
) -> Dict[str, Any]:
    """Report whether the relay is armed and what it has received.

    Owner/admin only: the counters are account telemetry, and ``configured`` tells
    even a low-privileged observer whether the door is open at all. Counters
    degrade to ``None`` (never a misleading ``0``) when the ledger is unreadable -
    see :func:`services.aws_config_relay.relay_status`.
    """
    _require_manager(user)
    status = await relay_status(adapter)
    status.update(
        {
            "template_endpoint": "/api/monitoring/webhooks/aws-config/template",
            "docs_path": "platform/docs/AWS_CONFIG_RELAY.md",
            "replay_window_seconds": REPLAY_WINDOW_SECONDS,
        }
    )
    return status


# ---------------------------------------------------------------------------
# GET /webhooks/aws-config/template - operator surface (owner/admin)
# ---------------------------------------------------------------------------


@router.get("/webhooks/aws-config/template")
async def aws_config_template_download(
    user: Dict[str, Any] = Depends(verify_access_token),
) -> Response:
    """Serve the customer-account CloudFormation template as a download.

    Shipping the template THROUGH the API (rather than telling operators to fish
    it out of a release tarball) guarantees the stack they deploy matches the
    platform version that will parse its events. It is served as an attachment so
    browsers save it under a meaningful name instead of rendering YAML. The file
    contains NO secret - only the NAME of the SSM parameter that holds one.
    """
    _require_manager(user)
    try:
        body = _TEMPLATE_PATH.read_text(encoding="utf-8")
    except OSError as exc:
        logger.error("relay template missing at %s", _TEMPLATE_PATH)
        raise _http(
            500,
            "TEMPLATE_MISSING",
            "The CloudFormation template is not installed in this deployment; "
            "take it from the repository path "
            "platform/backend/templates/cfn/aws_config_relay.yaml.",
        ) from exc

    return Response(
        content=body,
        media_type="application/x-yaml",
        headers={
            "Content-Disposition": f'attachment; filename="{_TEMPLATE_FILENAME}"',
        },
    )


__all__ = (
    "LOCAL_MANAGER_ROLES",
    "get_monitoring_adapter",
    "router",
)
