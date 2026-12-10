# SPDX-License-Identifier: MPL-2.0
"""HMAC-signed ingestion for the OPTIONAL AWS Config/EventBridge relay (F7.2).

PRODUCT STANCE FIRST
--------------------
Continuous monitoring in IaCGenie is PULL-BY-DEFAULT: the platform reaches out to
cloud APIs with read-only credentials, which survives firewalls, NAT, air-gaps
and VPCs with no inbound rules whatsoever. This module implements the OPT-IN
counterpart described in ``platform/docs/EVOLUTION-PLAN.md`` §F7 design 1(b): a
small customer-account stack (Config recorder -> EventBridge -> signing Lambda)
that PUSHES notifications to ``POST /api/monitoring/webhooks/aws-config`` for
near-real-time freshness. Push augments the poll; it never replaces it, and an
installation that ignores this module entirely loses nothing but latency.

SECURITY POSTURE (the whole point of the file)
----------------------------------------------
Anyone who learns the webhook URL could otherwise invent plausible-looking
configuration events and steer remediation proposals towards attacker-chosen
resources. So the endpoint authenticates by SIGNATURE, not by network position:

* **Algorithm**: HMAC-SHA256 over ``ascii(timestamp) + b"." + raw_body``. The
  timestamp is INSIDE the signed material, so it cannot be swapped to resurrect
  an old request. One canonical formulation lives here and is shared by the
  customer-side Lambda (``templates/cfn/lambda_forwarder.py``), the operator test
  sender (``scripts/send_test_aws_config_event.py``) and this verifier - signer
  and verifier physically cannot drift apart.
* **Constant-time comparison**: :func:`hmac.compare_digest`, never ``==``. A
  byte-at-a-time early-out would leak the expected digest one character per
  request to anybody willing to spray traffic.
* **Replay window**: ±:data:`REPLAY_WINDOW_SECONDS`. A captured request dies
  after five minutes instead of living forever; the window is wide enough to
  absorb clock skew and EventBridge's own retry delays.
* **Weak or absent secret disables the relay**: fewer than
  :data:`MIN_SECRET_LENGTH` characters are refused outright, so a forgotten placeholder
  becomes an honest 503 rather than a publicly forgeable endpoint.
* **The secret is never logged**, echoed in an error body or written to a row.
  Rows store ``signature_scheme`` and the payload, never keys.

DOCUMENTED VOCABULARY (instead of a CHECK constraint)
-----------------------------------------------------
``detail_type`` and ``compliance_type`` originate at AWS and grow without
asking us (see the ``aws_config_events`` migration for why a CHECK here
would be actively harmful).
Today the feed carries:

* ``detail_type``: ``"Config Configuration Item Change"`` (drift signal) and
  ``"Config Rules Compliance Change"`` (policy signal) - the two event types the
  customer-side EventBridge rule selects on.
* ``message_type``: ``"ConfigurationItemChangeNotification"`` and
  ``"ComplianceChangeNotification"``.
* ``compliance_type``: ``"COMPLIANT"``, ``"NON_COMPLIANT"``, ``"NOT_APPLICABLE"``,
  ``"INSUFFICIENT_DATA"``.

Unknown values are STORED, not rejected: an unfamiliar enum is information, not
corruption. Parsing here is correspondingly defensive - every extractor tolerates
``None``, non-dicts and unexpected shapes, because a partially-understood
notification still deserves a row and a 200.

Data access is duck-typed and optional, exactly like :mod:`services.policy.budget_gate`:
whatever object exposes ``execute_query`` / ``execute_command`` will do, and
:meth:`relay_status` degrades to ``None`` fields rather than raising when the
table has not been migrated yet.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Contract constants (shared vocabulary with the Lambda + the test sender)
# ---------------------------------------------------------------------------

#: Environment variable holding the shared HMAC secret (PLATFORM side).
ENV_SECRET = "AWS_CONFIG_WEBHOOK_SECRET"

#: Header carrying the unix-second timestamp that participates in the signature.
HEADER_TIMESTAMP = "X-IaCGenie-Timestamp"

#: Header carrying ``sha256=<lowercase hex>`` over the canonical signing input.
HEADER_SIGNATURE = "X-IaCGenie-Signature"

#: Mandatory prefix on the signature header value.
SIGNATURE_PREFIX = "sha256="

#: Replay tolerance in seconds. Wide enough for clock skew and EventBridge
#: retries; narrow enough that a leaked request stops working quickly.
REPLAY_WINDOW_SECONDS = 300

#: Below this length a secret is treated as a placeholder and DISABLES the relay.
MIN_SECRET_LENGTH = 16

#: Value recorded in ``aws_config_events.signature_scheme``.
SIGNATURE_SCHEME = "hmac-sha256"

#: Failure codes carried by :class:`RelaySignatureError` (stable strings: the
#: router maps them straight onto HTTP responses, operators grep for them).
CODE_MISSING_HEADERS = "MISSING_SIGNATURE_HEADERS"
CODE_BAD_FORMAT = "BAD_SIGNATURE_FORMAT"
CODE_STALE_TIMESTAMP = "TIMESTAMP_OUT_OF_WINDOW"
CODE_MISMATCH = "SIGNATURE_MISMATCH"


# ---------------------------------------------------------------------------
# Secret resolution
# ---------------------------------------------------------------------------


def get_relay_secret() -> Optional[str]:
    """The shared webhook secret, or ``None`` when the relay is effectively off.

    Read from the environment ON EVERY CALL (deliberately not cached at import
    time): tests monkeypatch the variable without reloading modules, and an
    operator rotating the value behind a restarted worker should not need a code
    change. A secret shorter than :data:`MIN_SECRET_LENGTH` is reported as
    ABSENT rather than honoured - a weak shared key is worse than no relay,
    because it looks configured while offering forgery. Logging is left to the
    caller (the router explains the situation once per request, with advice).
    """
    raw = os.getenv(ENV_SECRET, "") or ""
    if len(raw.strip()) < MIN_SECRET_LENGTH:
        return None
    return raw


def sign_payload(secret: str, timestamp: str, body: str) -> str:
    """Produce the ``sha256=<hex>`` header value for one delivery.

    CANONICAL FORMULATION - the single definition everybody shares: the signing
    input is ``ascii(timestamp) + b"." + utf-8(body)``, hashed with HMAC-SHA256
    under the shared secret and rendered lowercase-hex behind
    :data:`SIGNATURE_PREFIX`. Bytes go in, not re-encoded JSON: whoever signs
    must sign the exact bytes that travel on the wire, or a proxy that
    reformats the body breaks verification. Used by the customer-side Lambda, by
    ``scripts/send_test_aws_config_event.py`` and asserted against the verifier
    in the unit tests, so divergence is impossible by construction.
    """
    digest = hmac.new(
        secret.encode("utf-8"),
        timestamp.encode("utf-8") + b"." + body.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"{SIGNATURE_PREFIX}{digest}"


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


class RelaySignatureError(Exception):
    """Signature rejection, tagged with a stable machine-readable ``code``.

    Attributes:
        code: One of ``MISSING_SIGNATURE_HEADERS``, ``BAD_SIGNATURE_FORMAT``,
            ``TIMESTAMP_OUT_OF_WINDOW``, ``SIGNATURE_MISMATCH``. Carried verbatim
            into the HTTP error body so an operator (or EventBridge's DLQ
            forensics) knows WHICH defence fired instead of reading prose.
    """

    def __init__(self, message: str, code: str) -> None:
        """Store the human message plus the stable code."""
        super().__init__(message)
        self.code = code


def _header_lookup(headers: Mapping[str, str]) -> Dict[str, str]:
    """Lower-case every header name once, so lookups are case-insensitive.

    HTTP header names are case-insensitive and starlette already normalises them,
    but a hand-rolled client (or a test double) may not, and a signature check
    that silently misses a header would answer 401 to a legitimate delivery.
    """
    lowered: Dict[str, str] = {}
    try:
        items = headers.items()
    except AttributeError:
        return lowered
    for key, value in items:
        lowered.setdefault(str(key).lower(), "" if value is None else str(value))
    return lowered


def verify_webhook_request(
    *,
    raw_body: bytes,
    headers: Mapping[str, str],
    secret: str,
    now: Optional[float] = None,
) -> None:
    """Raise unless this request is authentically ours.

    Checks happen cheapest-first (headers present, format sane, timestamp fresh,
    digest equal) so a misconfigured sender gets the most actionable complaint
    rather than a cryptic mismatch. The digest comparison is CONSTANT TIME
    (:func:`hmac.compare_digest`) - comparing digests with ``==`` would leak the
    expected value progressively. The recomputation covers the RAW BYTES exactly
    as received: decoding/re-encoding the JSON would reserialise whitespace and
    key order, turning a faithful delivery into a spurious 401.

    Args:
        raw_body: Exact bytes posted by the sender.
        headers: Incoming headers (names matched case-insensitively).
        secret: Shared secret previously distributed out-of-band.
        now: Clock override for deterministic tests; defaults to ``time.time()``.

    Raises:
        RelaySignatureError: With one of the four documented ``code`` values.
    """
    lowered = _header_lookup(headers)
    timestamp_raw = lowered.get(HEADER_TIMESTAMP.lower(), "").strip()
    signature_raw = lowered.get(HEADER_SIGNATURE.lower(), "").strip()

    if not timestamp_raw or not signature_raw:
        raise RelaySignatureError(
            f"Both '{HEADER_TIMESTAMP}' and '{HEADER_SIGNATURE}' headers are required.",
            CODE_MISSING_HEADERS,
        )

    if not signature_raw.startswith(SIGNATURE_PREFIX):
        raise RelaySignatureError(
            f"Signature must start with '{SIGNATURE_PREFIX}'.",
            CODE_BAD_FORMAT,
        )
    supplied_hex = signature_raw[len(SIGNATURE_PREFIX):].strip()
    try:
        # bytes.fromhex is the strictest available hex decoder: odd lengths,
        # spaces and stray characters all raise instead of yielding mush.
        bytes.fromhex(supplied_hex)
    except ValueError as exc:
        raise RelaySignatureError(
            f"Signature hex after '{SIGNATURE_PREFIX}' is not parsable.",
            CODE_BAD_FORMAT,
        ) from exc

    try:
        timestamp_value = int(timestamp_raw)
    except (TypeError, ValueError) as exc:
        raise RelaySignatureError(
            f"'{HEADER_TIMESTAMP}' must be integer unix seconds.",
            CODE_STALE_TIMESTAMP,
        ) from exc

    reference = time.time() if now is None else float(now)
    if abs(reference - timestamp_value) > REPLAY_WINDOW_SECONDS:
        raise RelaySignatureError(
            f"Timestamp outside the {REPLAY_WINDOW_SECONDS}s replay window.",
            CODE_STALE_TIMESTAMP,
        )

    expected = hmac.new(
        secret.encode("utf-8"),
        timestamp_raw.encode("utf-8") + b"." + bytes(raw_body or b""),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, supplied_hex):
        raise RelaySignatureError(
            "Signature does not match the payload; the shared secret is wrong "
            "or the body was altered in flight.",
            CODE_MISMATCH,
        )


# ---------------------------------------------------------------------------
# Defensive parsing of the two documented AWS Config envelopes
# ---------------------------------------------------------------------------

#: Flat-column vocabulary produced by :func:`parse_config_event` (always all
#: present, each str-or-None, so callers never branch on missing keys).
EVENT_FIELDS: Sequence[str] = (
    "event_source",
    "detail_type",
    "message_type",
    "aws_account",
    "aws_region",
    "resource_type",
    "resource_id",
    "config_rule_name",
    "compliance_type",
)

#: Ordered candidate locations per output field. EARLIEST WINS: the nested
#: ``detail.configurationItem`` shape of a configuration-item notification is
#: consulted before the flat ``detail`` shape of a compliance-change
#: notification, and bare top-level EventBridge claims (``source``,
#: ``detail-type``, ``account``, ``region``) act as the last resort for
#: hand-built or trimmed envelopes.
_FIELD_PATHS: Dict[str, Sequence[Sequence[str]]] = {
    "event_source": (
        ("detail", "configurationItem", "eventSource"),
        ("detail", "eventSource"),
        ("source",),
    ),
    "detail_type": (
        ("detail", "configurationItem", "detailType"),
        ("detail", "detailType"),
        ("detail-type",),
    ),
    "message_type": (
        ("detail", "messageType"),
        ("detail", "configurationItem", "messageType"),
        ("messageType",),
    ),
    "aws_account": (
        ("detail", "configurationItem", "accountId"),
        ("detail", "configurationItem", "awsAccountId"),
        ("detail", "awsAccountId"),
        ("account",),
    ),
    "aws_region": (
        ("detail", "configurationItem", "awsRegion"),
        ("detail", "awsRegion"),
        ("region",),
    ),
    "resource_type": (
        ("detail", "configurationItem", "resourceType"),
        ("detail", "resourceType"),
    ),
    "resource_id": (
        ("detail", "configurationItem", "resourceId"),
        ("detail", "resourceId"),
    ),
    "config_rule_name": (
        ("detail", "configRuleName"),
        ("configRuleName",),
    ),
    "compliance_type": (
        ("detail", "newEvaluationResult", "complianceType"),
        ("detail", "newEvaluation", "complianceType"),
    ),
}


def _scalar_text(value: Any) -> Optional[str]:
    """Flatten one AWS scalar into a column-safe string, or ``None``.

    Containers are REFUSED rather than stringified: ``str({...})`` would park a
    repr fragment in a VARCHAR column that nobody can query afterwards. Blanks
    collapse to ``None`` so "present but empty" and "absent" behave alike.
    """
    if value is None or isinstance(value, (dict, list, tuple, set)):
        return None
    text = str(value).strip()
    return text or None


def _walk_path(node: Any, parts: Sequence[str]) -> Any:
    """Follow dotted keys through arbitrary junk, answering ``None`` on any miss."""
    current = node
    for part in parts:
        if not isinstance(current, dict):
            return None
        current = current.get(part)
        if current is None:
            return None
    return current


def parse_config_event(envelope: Any) -> Dict[str, Optional[str]]:
    """Extract the flat columns from an EventBridge-wrapped Config notification.

    DEFENSIVE BY CONTRACT: this never raises. ``{}``, ``{"detail": None}``, a
    list, a string, ``None`` - all produce an all-``None`` dictionary rather than
    a traceback, because the ingestion ledger's job is to preserve WHAT ARRIVED
    (see ``payload_json``) and a notification this parser has not met yet is
    still worth a row. Anything genuinely interesting in an unrecognised shape is
    recoverable from the stored raw body.

    Covers the two documented envelopes:

    * ``"Config Rules Compliance Change"`` - ``detail.messageType``
      (``ComplianceChangeNotification``), ``detail.configRuleName``,
      ``detail.resourceType``/``resourceId``, ``detail.awsRegion``,
      ``detail.awsAccountId`` and ``detail.newEvaluationResult.complianceType``.
    * ``"Config Configuration Item Change"`` - ``detail.messageType``
      (``ConfigurationItemChangeNotification``) with the resource facts nested
      under ``detail.configurationItem``.

    Returns:
        Dictionary with every key of :data:`EVENT_FIELDS`, each ``str`` or ``None``.
    """
    parsed: Dict[str, Optional[str]] = {field: None for field in EVENT_FIELDS}
    if not isinstance(envelope, dict):
        return parsed
    try:
        for field in EVENT_FIELDS:
            for path in _FIELD_PATHS[field]:
                value = _scalar_text(_walk_path(envelope, path))
                if value is not None:
                    parsed[field] = value
                    break
    except Exception as exc:  # noqa: BLE001 - parsing must never break ingestion
        logger.warning("aws config event parsing degraded unexpectedly: %s", exc)
    return parsed


# ---------------------------------------------------------------------------
# Driver plumbing (private replica of services.policy.budget_gate's helpers)
# ---------------------------------------------------------------------------


async def _execute(adapter: Any, sql: str, params: Optional[Dict[str, Any]] = None) -> Any:
    """Run SQL through whichever verb the adapter exposes (sync or async).

    Private replica of :func:`services.policy.budget_gate._execute` - copied
    rather than imported so this module keeps its own dependency graph trivial
    (a webhook ingest path should not import a budget policy module). Verb order
    and ``named-placeholder`` parameters match that helper and the ``*_SQL``
    constants beside it, deliberately.
    """
    for verb in ("execute_query", "execute_command"):
        runner = getattr(adapter, verb, None)
        if runner is None:
            continue
        result = runner(sql, params or {})
        if hasattr(result, "__await__"):
            return await result
        return result
    raise RuntimeError("adapter exposes neither execute_query nor execute_command")


def normalise_rows(result: Any) -> List[Any]:
    """Normalise a driver result into a list of rows (tolerant of shapes).

    Replica of :func:`services.policy.budget_gate.normalise_rows` (attribution in
    :func:`_execute`): cursors, mappings, sequences and ``None`` all appear in
    this codebase's adapters, and the ledger only asks "was anything there?".
    """
    if result is None:
        return []
    if isinstance(result, (list, tuple)):
        return list(result)
    fetch_all = getattr(result, "fetchall", None)
    if callable(fetch_all):
        try:
            return list(fetch_all())
        except TypeError:
            return []
    return [result]


def row_cell(row: Any, column: str, index: int = 0) -> Any:
    """Read one column out of a driver row (mapping, sequence or attributes).

    Replica of :func:`services.policy.budget_gate.row_cell` (attribution in
    :func:`_execute`).
    """
    if row is None:
        return None
    if isinstance(row, dict):
        return row.get(column)
    if isinstance(row, (list, tuple)):
        return row[index] if len(row) > index else None
    return getattr(row, column, None)


# ---------------------------------------------------------------------------
# Statements (named placeholders + column-explicit, exactly like budget_gate)
# ---------------------------------------------------------------------------

_FINGERPRINT_EXISTS_SQL = "SELECT 1 FROM aws_config_events WHERE fingerprint = %(fingerprint)s"

_INSERT_EVENT_SQL = """
            INSERT INTO aws_config_events (
                id, fingerprint, project_id, event_source, detail_type,
                message_type, aws_account, aws_region, resource_type,
                resource_id, config_rule_name, compliance_type,
                signature_scheme, payload_json, received_at
            ) VALUES (
                %(id)s, %(fingerprint)s, %(project_id)s, %(event_source)s,
                %(detail_type)s, %(message_type)s, %(aws_account)s,
                %(aws_region)s, %(resource_type)s, %(resource_id)s,
                %(config_rule_name)s, %(compliance_type)s, %(signature_scheme)s,
                %(payload_json)s, %(received_at)s
            )
""".strip()

_COUNT_EVENTS_SQL = "SELECT COUNT(*) FROM aws_config_events"
_COUNT_RESOURCES_SQL = "SELECT COUNT(DISTINCT resource_id) FROM aws_config_events"
_LAST_EVENT_SQL = "SELECT MAX(received_at) FROM aws_config_events"

#: Substrings identifying a UNIQUE violation across the drivers this platform
#: ships (PostgreSQL wording, psycopg/sqlite3 wording and the SQLSTATE). Losing
#: the race to a redelivery is BENIGN, so it must be recognisable by text alone
#: - adapters differ in exception types and none of them agree on attributes.
_DUPLICATE_MARKERS = (
    "duplicate key",
    "unique constraint",
    "23505",
    "unique constraint failed",
)


def _looks_like_duplicate(exc: BaseException) -> bool:
    """True when ``exc`` is a UNIQUE violation rather than a genuine fault."""
    text = f"{type(exc).__name__} {exc}".lower()
    return any(marker in text for marker in _DUPLICATE_MARKERS)


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


async def store_event(
    db: Any,
    parsed: Dict[str, Optional[str]],
    *,
    raw_body: bytes,
    fingerprint: str,
    project_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Persist one verified notification, collapsing redeliveries.

    Check-then-insert on the content fingerprint: an existing row answers
    ``{"duplicate": True, ...}`` WITHOUT inserting, so a redelivered event costs
    a SELECT. The unique index is still the real guarantee - two concurrent
    deliveries can both pass the check, and the loser's IntegrityError is caught
    and translated into the same duplicate answer (a lost race to a redelivery
    is noise, not an outage).

    EVERY OTHER FAILURE PROPAGATES. That asymmetry is the design: a swallowed
    storage fault would make the router answer 200 for an event that vanished,
    EventBridge would mark the delivery successful and the notification would be
    gone forever. Propagating lets the router answer 503, which makes
    EventBridge RETRY - a delayed event is recoverable, a silently dropped one
    is not.

    Args:
        db: Adapter exposing ``execute_query``/``execute_command``.
        parsed: Output of :func:`parse_config_event` (extra keys ignored).
        raw_body: Original request bytes, stored verbatim in ``payload_json``.
        fingerprint: SHA-256 hex of ``raw_body`` (computed by the router).
        project_id: Optional attribution hint from the webhook query string.

    Returns:
        ``{"duplicate": bool, "fingerprint": str, "event_row_id": str | None}``.
    """
    existing = normalise_rows(
        await _execute(db, _FINGERPRINT_EXISTS_SQL, {"fingerprint": fingerprint})
    )
    if existing:
        return {"duplicate": True, "fingerprint": fingerprint, "event_row_id": None}

    row_id = str(uuid.uuid4())
    params: Dict[str, Any] = {
        "id": row_id,
        "fingerprint": fingerprint,
        "project_id": project_id or None,
        "event_source": parsed.get("event_source"),
        "detail_type": parsed.get("detail_type"),
        "message_type": parsed.get("message_type"),
        "aws_account": parsed.get("aws_account"),
        "aws_region": parsed.get("aws_region"),
        "resource_type": parsed.get("resource_type"),
        "resource_id": parsed.get("resource_id"),
        "config_rule_name": parsed.get("config_rule_name"),
        "compliance_type": parsed.get("compliance_type"),
        "signature_scheme": SIGNATURE_SCHEME,
        # errors="replace": a truncated upload must still be diagnosable, and
        # replacing invalid bytes beats refusing a legitimately signed delivery.
        "payload_json": (raw_body or b"").decode("utf-8", errors="replace"),
        "received_at": datetime.now(timezone.utc),
    }
    try:
        await _execute(db, _INSERT_EVENT_SQL, params)
    except Exception as exc:  # noqa: BLE001 - classified below, then re-raised
        if _looks_like_duplicate(exc):
            logger.info(
                "aws config event %s arrived concurrently; treating as duplicate",
                fingerprint[:12],
            )
            return {"duplicate": True, "fingerprint": fingerprint, "event_row_id": None}
        raise
    return {"duplicate": False, "fingerprint": fingerprint, "event_row_id": row_id}


# ---------------------------------------------------------------------------
# Status (operator-visible health of the optional feed)
# ---------------------------------------------------------------------------


def _iso_or_none(value: Any) -> Optional[str]:
    """Render a driver timestamp as ISO text (passing strings through untouched)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        stamp = value
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp.isoformat()
    return str(value)


async def relay_status(db: Any) -> Dict[str, Any]:
    """Summarise the relay for an owner/admin dashboard tile.

    HONEST DEGRADATION: ``configured`` reflects the environment and is ALWAYS
    truthful - it tells the operator whether the platform can accept deliveries
    at all. The counters are best effort: a database that is unreachable, or a
    deployment that has not run the ``aws_config_events`` migration yet, yields
    ``None`` fields plus a logged warning instead of an exception. Reporting
    ``0`` events would be a lie indistinguishable from "nothing has arrived";
    ``None`` says "unknown".
    """
    status: Dict[str, Any] = {
        "configured": get_relay_secret() is not None,
        "total_events": None,
        "distinct_resources": None,
        "last_event_at": None,
    }
    if db is None:
        logger.warning("aws config relay status requested without a database adapter")
        return status

    for key, sql in (
        ("total_events", _COUNT_EVENTS_SQL),
        ("distinct_resources", _COUNT_RESOURCES_SQL),
    ):
        try:
            rows = normalise_rows(await _execute(db, sql))
            cell = row_cell(rows[0], key) if rows else None
            status[key] = int(cell) if cell is not None else None
        except Exception as exc:  # noqa: BLE001 - unknown beats a stack trace
            logger.warning("aws config relay counter '%s' unreadable: %s", key, exc)

    try:
        rows = normalise_rows(await _execute(db, _LAST_EVENT_SQL))
        status["last_event_at"] = _iso_or_none(row_cell(rows[0], "last_event_at") if rows else None)
    except Exception as exc:  # noqa: BLE001 - same degradation as the counters
        logger.warning("aws config relay last-event probe unreadable: %s", exc)

    return status


__all__: Sequence[str] = (
    "CODE_BAD_FORMAT",
    "CODE_MISSING_HEADERS",
    "CODE_MISMATCH",
    "CODE_STALE_TIMESTAMP",
    "ENV_SECRET",
    "EVENT_FIELDS",
    "HEADER_SIGNATURE",
    "HEADER_TIMESTAMP",
    "MIN_SECRET_LENGTH",
    "REPLAY_WINDOW_SECONDS",
    "SIGNATURE_PREFIX",
    "SIGNATURE_SCHEME",
    "RelaySignatureError",
    "get_relay_secret",
    "normalise_rows",
    "parse_config_event",
    "relay_status",
    "row_cell",
    "sign_payload",
    "store_event",
    "verify_webhook_request",
)
