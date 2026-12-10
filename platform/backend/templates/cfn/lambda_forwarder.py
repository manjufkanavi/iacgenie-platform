# SPDX-License-Identifier: MPL-2.0
"""Customer-side EventBridge -> IaCGenie forwarder (EVOLUTION-PLAN F7.2).

THIS FILE SHIPS INSIDE THE CUSTOMER'S AWS ACCOUNT. It is the source of truth for
the code baked into ``templates/cfn/aws_config_relay.yaml`` (embedded as a
base64 ZIP by ``scripts/gen_cfn_lambda_zip.py``); nothing here imports platform
code, so it stays runnable under the Lambda Python runtime with nothing but the
standard library and the runtime-provided ``boto3``.

WHAT IT DOES - AND WHAT IT REFUSES TO DO
----------------------------------------
It forwards ONE EventBridge-matched ``aws.config`` event per invocation to the
IaCGenie webhook, signing it on the way out. On ANY failure it RAISES: EventBridge
owns the retry policy (see the ``RetryPolicy`` on ``ConfigChangeRule``), and a
silently swallowed error would turn a transient platform outage into a permanently
missing finding. Being boring and lossy-proof is the entire job.

SIGNATURE CONTRACT (must match services.aws_config_relay.verify_webhook_request)
--------------------------------------------------------------------------------
    signature = HMAC_SHA256(key=secret, msg=ascii(timestamp) + "." + body)[hex]
    headers:  X-IaCGenie-Timestamp: <unix seconds>
              X-IaCGenie-Signature: sha256=<hex>

The platform rejects deliveries outside +/-300 seconds, so a frozen Lambda clock
(or a cold-start storm) shows up as a 401 rather than silent staleness.

SECRETS
-------
The shared secret is read from SSM Parameter Store by NAME (never hardcoded, never
passed as a plaintext environment variable) and cached in-process for
``CACHE_TTL_SECONDS`` so a burst of events costs one SSM call, not one per event.
The cache is bounded on age only: on a fetch failure the LAST GOOD VALUE is reused
(availability over purity during an SSM blip), and only a cold function with no
cached value propagates the error. The secret is never logged.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import time
from urllib.request import Request, urlopen

logger = logging.getLogger()
logger.setLevel(logging.INFO)

#: Full https URL of the platform ingestion endpoint, PATH INCLUDED, optionally
#: carrying ``?project_id=...`` for attribution. Required.
WEBHOOK_URL_ENV = "WEBHOOK_URL"

#: SSM Parameter Store parameter NAME holding the shared HMAC secret. Required.
SECRET_PARAM_ENV = "SECRET_PARAMETER_NAME"

#: Optional in-process cache lifetime for the secret (seconds). Default 300.
CACHE_TTL_ENV = "CACHE_TTL_SECONDS"
DEFAULT_CACHE_TTL_SECONDS = 300.0

#: Outbound HTTP timeout. Generous compared to a healthy platform response and
#: short enough that EventBridge's own retry timer governs pathological hangs.
REQUEST_TIMEOUT_SECONDS = 10

#: Process-local memo of the secret. Age-checked on every use; deliberately NOT
#: cleared between invocations because warm containers are precisely where the
#: SSM round trip pays off. Never serialized, never logged.
_SECRET_CACHE = {"secret": None, "fetched_at": 0.0}


def _cache_ttl() -> float:
    """Seconds the fetched secret stays trusted; bad values fall back to default.

    A typo in an environment variable must not disable caching (every event then
    costs an SSM call and burns the account's API quota) nor make the cache
    immortal (rotation would never propagate). Clamped to a sane positive range.
    """
    raw = os.environ.get(CACHE_TTL_ENV, "")
    try:
        ttl = float(str(raw).strip())
    except (TypeError, ValueError):
        return DEFAULT_CACHE_TTL_SECONDS
    if ttl <= 0:
        return DEFAULT_CACHE_TTL_SECONDS
    return min(ttl, 86400.0)


def _get_secret(force_refresh: bool = False) -> str:
    """Return the shared webhook secret, fetching it from SSM when stale.

    ``boto3`` is imported INSIDE this function so the module stays importable -
    and unit-testable - on machines (and CI runners) without the AWS SDK, which
    is the same laziness habit the platform backend applies to its db adapters.

    Degradation order matters: fresh cache > stale cache > raise. Serving a
    slightly-old-but-valid secret during an SSM hiccup keeps findings flowing;
    throwing away a known-good value would manufacture an outage out of a
    dependency blip. With no cached value at all there is nothing honest to sign
    with, so the exception propagates and EventBridge retries.
    """
    now = time.time()
    cached = _SECRET_CACHE.get("secret")
    fetched_at = float(_SECRET_CACHE.get("fetched_at") or 0.0)
    if cached and not force_refresh and (now - fetched_at) < _cache_ttl():
        return str(cached)

    parameter_name = os.environ.get(SECRET_PARAM_ENV, "").strip()
    if not parameter_name:
        raise RuntimeError(f"{SECRET_PARAM_ENV} is not set; cannot resolve the webhook secret.")

    try:
        import boto3  # lazy: Lambda runtime provides it, dev boxes need not

        parameter = boto3.client("ssm").get_parameter(
            Name=parameter_name, WithDecryption=True
        )["Parameter"]["Value"]
    except Exception as exc:  # noqa: BLE001 - decided below, then re-raised
        if cached:
            # Stale beats absent: log the FACT, never the value.
            logger.warning(
                "SSM GetParameter failed (%s); reusing cached secret beyond TTL", exc
            )
            return str(cached)
        raise

    if not str(parameter).strip():
        raise RuntimeError(f"SSM parameter '{parameter_name}' is empty.")

    _SECRET_CACHE["secret"] = parameter
    _SECRET_CACHE["fetched_at"] = now
    return str(parameter)


def _summarise(event: dict) -> str:
    """Best-effort one-line description of the event, for CloudWatch Logs.

    Wrapped in ``try`` because logging must never be the reason a delivery fails:
    an event we cannot describe is still an event worth forwarding.
    """
    try:
        detail = event.get("detail") or {}
        resource = (
            detail.get("resourceId")
            or (detail.get("configurationItem") or {}).get("resourceId")
            or "?"
        )
        return f"{event.get('detail-type')} {resource}"
    except Exception:  # noqa: BLE001 - diagnostics are strictly optional
        return "<unreadable>"


def handler(event, context):  # noqa: ANN001, ARG001 - Lambda signature is fixed
    """Sign and POST one matched ``aws.config`` event to the IaCGenie webhook.

    Args:
        event: The EventBridge event delivered to this function.
        context: Lambda runtime context (unused; kept for the runtime contract).

    Returns:
        ``{"statusCode": <http status>}`` for the invocation log.

    Raises:
        urllib.error.HTTPError: Any non-2xx reply from the platform. Deliberately
            NOT caught - a raised exception is how this function tells
            EventBridge "please retry me according to RetryPolicy".
    """
    webhook_url = os.environ.get(WEBHOOK_URL_ENV, "").strip()
    if not webhook_url:
        raise RuntimeError(f"{WEBHOOK_URL_ENV} is not set; nowhere to forward.")
    if not webhook_url.lower().startswith("https://"):
        # Signing over plaintext would leak the payload AND the signature basis
        # to anyone on the path; refuse instead of downgrading.
        raise RuntimeError(f"{WEBHOOK_URL_ENV} must be an https URL.")

    secret = _get_secret()

    # ---- INVARIANT: the string signed is BYTE-IDENTICAL to the string sent ----
    # Compact + sorted serialization happens ONCE and feeds both the HMAC and the
    # request body. Serializing twice (even deterministically) risks a formatter
    # difference between signature and payload, which the platform would rightly
    # reject as SIGNATURE_MISMATCH.
    body = json.dumps(event, separators=(",", ":"), sort_keys=True)

    timestamp = str(int(time.time()))
    signature = hmac.new(
        secret.encode("utf-8"),
        (timestamp + ".").encode("utf-8") + body.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    request = Request(
        webhook_url,
        data=body.encode("utf-8"),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-IaCGenie-Timestamp": timestamp,
            "X-IaCGenie-Signature": "sha256=" + signature,
            "User-Agent": "IaCGenie-ConfigRelay/1.0",
        },
    )

    logger.info("forwarding aws.config event: %s", _summarise(event or {}))
    with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
        status = int(getattr(response, "status", 200))

    # Non-2xx never reaches here: urlopen raises HTTPError for it, which exits the
    # handler as a failure and triggers the EventBridge retry policy.
    logger.info("webhook accepted event with HTTP %s", status)
    return {"statusCode": status}


__all__ = ("handler",)
