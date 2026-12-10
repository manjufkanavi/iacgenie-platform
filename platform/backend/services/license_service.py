# SPDX-License-Identifier: MPL-2.0
"""F9.4 — License service: Instance-ID-bound signed grants, offline activation.

Implements the Plane/Callman-inspired licensing pattern described in
platform/docs/EVOLUTION-PLAN.md (F9, design ref 3):

* Signed license envelopes (Ed25519) whose payload is **bound to the local
  Instance ID**, so reinstalls/upgrades do not invalidate an activation.
* **Offline activation** — the license file is uploaded and validated locally;
  nothing ever phones home (telemetry stays strictly opt-in elsewhere).
* **Expiry semantics** — a 30-day advance expiry warning plus a 14-day grace
  window after ``expires_at`` before the platform flips to expired/read-only.
* **Read-only-until-activated** enforcement hook (see
  ``middleware/license_guard.py``), governed by
  ``LICENSE_READ_ONLY_UNTIL_ACTIVATED`` (default: off → warn-only).

Environment knobs
-----------------
Declared (with types + defaults) in ``config/license.py``; the readers below ask
:data:`config.license.runtime_settings` so a flipped variable takes effect
without a restart.  ``LICENSE_STATE_DIR`` is the one with deployment teeth: it
MUST point at persistent storage or a recreated container regenerates the
instance id and orphans every issued grant.

LICENSE_STATE_DIR                 Where instance.id / license.lic live.
                                  Default: <backend>/var/licensing
LICENSE_PUBLIC_KEY                Path to the issuer's public key file (the
                                  compose default) OR the inline PEM/base64
                                  Ed25519 public key - see config/license.py.
LICENSE_PUBLIC_KEY_FILE           Explicit path alternative, consulted when
                                  LICENSE_PUBLIC_KEY is empty.
LICENSE_READ_ONLY_UNTIL_ACTIVATED "true"/"1"/"yes" enables hard enforcement.
LICENSE_PRODUCT_NAME              Product identity checked in grants
                                  (default: "iacgenie"; grants may use "*").

The signing side (vendor tooling) lives in scripts/license_tool.py.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import threading
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

try:  # pragma: no cover - exercised implicitly everywhere
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )

    _CRYPTO_AVAILABLE = True
    _CRYPTO_ERROR: Exception | None = None
except Exception as exc:  # pragma: no cover  # noqa: BLE001 - degraded crypto must never crash import; callers check _CRYPTO_AVAILABLE
    _CRYPTO_AVAILABLE = False
    _CRYPTO_ERROR = exc

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------
# Constants / policy
# --------------------------------------------------------------------------

# Envelope discriminator: identifies OUR signed-grant format. Vendors embed it
# verbatim (see scripts/license_tool.py); changing it invalidates every issued grant.
FORMAT_MARKER = "iacgenie-license-v1"
PRODUCT_NAME_DEFAULT = "iacgenie"
WARNING_WINDOW_DAYS = 30          # Callman: warn 30 days before expiry
DEFAULT_GRACE_DAYS = 14           # Callman: 14-day grace after expiry
ISSUED_AT_FUTURE_TOLERANCE = timedelta(days=1)

STATE_VALID = "valid"
STATE_EXPIRING_SOON = "expiring_soon"
STATE_IN_GRACE = "grace"
STATE_EXPIRED = "expired"
STATE_NO_LICENSE = "no_license"

#: States in which write operations remain permitted.
_WRITABLE_STATES = frozenset({STATE_VALID, STATE_EXPIRING_SOON, STATE_IN_GRACE})

# Default state dir (<backend>/var/licensing) now lives in config/license.py.
_LOCK = threading.RLock()


class LicenseError(Exception):
    """Raised for any license validation/envelope problem."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# --------------------------------------------------------------------------
# State locations
# --------------------------------------------------------------------------


def _settings():
    """Typed, environment-current view of the licensing knobs.

    Imported lazily so this module stays importable standalone (vendor tooling,
    unit tests) without dragging in the pydantic-settings stack.
    """
    from config.license import runtime_settings

    return runtime_settings()


def state_dir() -> Path:
    """Directory holding instance.id and license.lic (atomic writes)."""
    return _settings().state_dir


def instance_id_path() -> Path:
    return state_dir() / "instance.id"


def license_path() -> Path:
    return state_dir() / "license.lic"


def get_instance_id(create: bool = True) -> str:
    """Stable per-installation identifier (Plane pattern).

    Generated once on first access and persisted; upgrades/reinstalls of the
    application keep the same ID as long as the state dir survives.
    """
    path = instance_id_path()
    with _LOCK:
        if path.exists():
            value = path.read_text(encoding="utf-8").strip()
            if value:
                return value
        if not create:
            raise LicenseError("NO_INSTANCE_ID", "Instance ID has not been initialised yet")
        path.parent.mkdir(parents=True, exist_ok=True)
        value = uuid.uuid4().hex
        tmp = path.with_suffix(".tmp")
        tmp.write_text(value + "\n", encoding="utf-8")
        os.replace(tmp, path)
        logger.info("Generated new licensing instance id %s", value[:8] + "…")
        return value


# --------------------------------------------------------------------------
# Time helpers
# --------------------------------------------------------------------------


def utcnow() -> datetime:
    return datetime.now(UTC)


def _parse_dt(value: str, field_name: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise LicenseError("BAD_PAYLOAD", f"{field_name}: must be a non-empty ISO-8601 string")
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise LicenseError("BAD_PAYLOAD", f"{field_name}: invalid ISO-8601 timestamp ({value!r})") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


# --------------------------------------------------------------------------
# Cryptography (sign / verify)
# --------------------------------------------------------------------------


def _require_crypto() -> None:
    if not _CRYPTO_AVAILABLE:
        raise LicenseError(
            "CRYPTO_UNAVAILABLE",
            f"cryptography package unusable for Ed25519 signing: {_CRYPTO_ERROR}",
        )


def canonical_payload_bytes(payload: dict[str, Any]) -> bytes:
    """Deterministic serialization that the signature covers."""
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def generate_keypair() -> tuple[str, str]:
    """Vendor-side helper: returns (private_pem, public_pem) strings."""
    _require_crypto()
    private = Ed25519PrivateKey.generate()
    private_pem = private.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    public_pem = private.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    return private_pem, public_pem


def _load_private_key(private_pem: str) -> Ed25519PrivateKey:
    _require_crypto()
    try:
        key = serialization.load_pem_private_key(private_pem.encode("utf-8"), password=None)
    except Exception as exc:
        raise LicenseError("BAD_PRIVATE_KEY", f"Cannot load Ed25519 private key: {exc}") from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise LicenseError("BAD_PRIVATE_KEY", "Private key is not an Ed25519 key")
    return key


def _load_public_key(public_pem: str) -> Ed25519PublicKey:
    _require_crypto()
    text = public_pem.strip()
    # Accept raw base64 (32-byte uncompressed Edwards coordinate) as a shortcut.
    if "-----BEGIN" not in text:
        try:
            raw = base64.b64decode(text, validate=True)
        except Exception as exc:
            raise LicenseError("BAD_PUBLIC_KEY", "Public key is neither PEM nor valid base64") from exc
        if len(raw) != 32:
            raise LicenseError("BAD_PUBLIC_KEY", f"Raw public key must be 32 bytes, got {len(raw)}")
        return Ed25519PublicKey.from_public_bytes(raw)
    try:
        key = serialization.load_pem_public_key(text.encode("utf-8"))
    except Exception as exc:
        raise LicenseError("BAD_PUBLIC_KEY", f"Cannot load Ed25519 public key: {exc}") from exc
    if not isinstance(key, Ed25519PublicKey):
        raise LicenseError("BAD_PUBLIC_KEY", "Public key is not an Ed25519 key")
    return key


def public_key_fingerprint(public_pem: str) -> str:
    """Short stable fingerprint of a public key (helps vendors match issuers)."""
    key = _load_public_key(public_pem)
    # Raw encoding pairs with the Raw format - mixing DER/Raw raises inside
    # cryptography, which would surface as a 500 on /binding-request.
    raw = key.public_bytes(encoding=serialization.Encoding.Raw, format=serialization.PublicFormat.Raw)
    return hashlib.sha256(raw).hexdigest()[:16]


def configured_public_key() -> str | None:
    """Return the configured verification public key material (PEM/raw b64).

    Deliberately the LICENSE-signing key, which is a DIFFERENT key from the
    offline-bundle signer (F9.1 ``keys/signer-public.pem``).
    """
    return _settings().public_key_material()


def sign_license_payload(
    payload: dict[str, Any],
    private_pem: str,
    *,
    key_id: str = "primary",
) -> str:
    """Build a signed license envelope (JSON text) covering ``payload``."""
    private = _load_private_key(private_pem)
    signature = private.sign(canonical_payload_bytes(payload))
    envelope = {
        "format": FORMAT_MARKER,
        "format_version": 1,
        "algorithm": "Ed25519",
        "key_id": key_id,
        "payload": payload,
        "signature_b64": base64.b64encode(signature).decode("ascii"),
    }
    return json.dumps(envelope, indent=2, sort_keys=True)


def parse_envelope(license_text: str) -> dict[str, Any]:
    try:
        envelope = json.loads(license_text)
    except json.JSONDecodeError as exc:
        raise LicenseError("BAD_FORMAT", "License file is not valid JSON") from exc
    if not isinstance(envelope, dict):
        raise LicenseError("BAD_FORMAT", "License file must be a JSON object")
    if envelope.get("format") != FORMAT_MARKER:
        raise LicenseError("BAD_FORMAT", f"Unsupported license format: {envelope.get('format')!r}")
    if envelope.get("algorithm") != "Ed25519":
        raise LicenseError("UNSUPPORTED_ALGORITHM", f"Unknown algorithm: {envelope.get('algorithm')!r}")
    for required in ("payload", "signature_b64"):
        if required not in envelope:
            raise LicenseError("BAD_FORMAT", f"License envelope missing '{required}'")
    if not isinstance(envelope["payload"], dict):
        raise LicenseError("BAD_FORMAT", "License payload must be an object")
    try:
        base64.b64decode(envelope["signature_b64"], validate=True)
    except Exception as exc:
        raise LicenseError("BAD_SIGNATURE_ENCODING", "signature_b64 is not valid base64") from exc
    return envelope


def validate_payload_fields(payload: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """Structural + semantic validation of a license payload (pre-signature)."""
    now = now or utcnow()
    required_strings = ("product", "edition", "customer", "instance_id", "issued_at", "expires_at")
    for name in required_strings:
        value = payload.get(name)
        if not isinstance(value, str) or not value.strip():
            raise LicenseError("BAD_PAYLOAD", f"payload.{name}: required non-empty string")
    issued_at = _parse_dt(payload["issued_at"], "payload.issued_at")
    expires_at = _parse_dt(payload["expires_at"], "payload.expires_at")
    if expires_at <= issued_at:
        raise LicenseError("BAD_PAYLOAD", "payload.expires_at must be after payload.issued_at")
    if issued_at > now + ISSUED_AT_FUTURE_TOLERANCE:
        raise LicenseError("BAD_PAYLOAD", "payload.issued_at is implausibly in the future")
    features = payload.get("features", [])
    if not isinstance(features, list) or not all(isinstance(item, str) for item in features):
        raise LicenseError("BAD_PAYLOAD", "payload.features must be a list of strings")
    grace_days = payload.get("grace_days", DEFAULT_GRACE_DAYS)
    if not isinstance(grace_days, int) or grace_days < 0:
        raise LicenseError("BAD_PAYLOAD", "payload.grace_days must be a non-negative integer")
    normalized = dict(payload)
    normalized["_issued_at"] = issued_at.isoformat()
    normalized["_expires_at"] = expires_at.isoformat()
    normalized["_grace_days"] = grace_days
    return normalized


def verify_license(
    license_text: str,
    *,
    public_key_material: str | None = None,
    expected_instance_id: str | None = None,
    expected_product: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Verify signature + binding; return the normalized payload.

    Raises :class:`LicenseError` with a specific ``code`` on any failure:
    BAD_FORMAT / UNSUPPORTED_ALGORITHM / BAD_SIGNATURE / WRONG_INSTANCE /
    WRONG_PRODUCT / BAD_PAYLOAD / NO_PUBLIC_KEY …
    """
    now = now or utcnow()
    envelope = parse_envelope(license_text)
    payload = envelope["payload"]

    product_expected = (expected_product or _settings().product_name or PRODUCT_NAME_DEFAULT).strip()
    granted_product = payload.get("product", "").strip()
    if granted_product not in (product_expected, "*"):
        raise LicenseError("WRONG_PRODUCT", f"License is for product {granted_product!r}, not {product_expected!r}")

    instance_expected = expected_instance_id if expected_instance_id is not None else get_instance_id()
    granted_instance = payload.get("instance_id", "").strip()
    if granted_instance not in ("*", instance_expected):
        raise LicenseError(
            "WRONG_INSTANCE",
            "License is bound to a different Instance ID "
            f"(granted={granted_instance[:8]}…, this installation={instance_expected[:8]}…)",
        )

    key_material = public_key_material if public_key_material is not None else configured_public_key()
    if not key_material:
        raise LicenseError(
            "NO_PUBLIC_KEY",
            "No verification public key configured (set LICENSE_PUBLIC_KEY or LICENSE_PUBLIC_KEY_FILE)",
        )
    public_key = _load_public_key(key_material)
    try:
        public_key.verify(base64.b64decode(envelope["signature_b64"]), canonical_payload_bytes(payload))
    except InvalidSignature as exc:
        raise LicenseError("BAD_SIGNATURE", "License signature does not verify — file altered or forged") from exc
    except Exception as exc:  # pragma: no cover - defensive
        raise LicenseError("SIGNATURE_CHECK_FAILED", f"Signature verification errored: {exc}") from exc

    # Semantic checks AFTER the cryptographic check (never trust unsigned data).
    return validate_payload_fields(payload, now=now)


# --------------------------------------------------------------------------
# Evaluation / status
# --------------------------------------------------------------------------


@dataclass
class LicenseState:
    """Everything the API/UI needs to render licensing status."""

    state: str = STATE_NO_LICENSE
    licensed: bool = False
    instance_id: str = ""
    edition: str | None = None
    customer: str | None = None
    product: str | None = None
    features: list[str] = field(default_factory=list)
    issued_at: str | None = None
    expires_at: str | None = None
    grace_ends_at: str | None = None
    days_until_expiry: int | None = None
    days_in_grace_left: int | None = None
    warning: str | None = None
    error: str | None = None
    enforcement_mode: str = "warn-only"
    activations_supported: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "licensed": self.licensed,
            "instance_id": self.instance_id,
            "edition": self.edition,
            "customer": self.customer,
            "product": self.product,
            "features": self.features,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "grace_ends_at": self.grace_ends_at,
            "days_until_expiry": self.days_until_expiry,
            "days_in_grace_left": self.days_in_grace_left,
            "warning": self.warning,
            "error": self.error,
            "enforcement_mode": self.enforcement_mode,
            "activations_supported": self.activations_supported,
        }


def enforcement_enabled() -> bool:
    """True when read-only-until-activated hard enforcement is switched on.

    Off unless explicitly requested: warn-only is the default posture so an
    unlicensed community install keeps working.
    """
    return _settings().read_only_until_activated


def evaluate_payload(payload: dict[str, Any], *, now: datetime | None = None) -> LicenseState:
    """Compute the lifecycle state for a (already verified) payload."""
    now = now or utcnow()
    issued_at = payload.get("_issued_at") or payload.get("issued_at")
    expires_at = payload.get("_expires_at") or payload.get("expires_at")
    expires_dt = _parse_dt(str(expires_at), "expires_at")
    grace_days = int(payload.get("_grace_days", payload.get("grace_days", DEFAULT_GRACE_DAYS)))
    grace_end = expires_dt + timedelta(days=grace_days)

    st = LicenseState(
        licensed=True,
        edition=payload.get("edition"),
        customer=payload.get("customer"),
        product=payload.get("product"),
        features=list(payload.get("features", [])),
        issued_at=str(issued_at),
        expires_at=expires_dt.isoformat(),
        grace_ends_at=grace_end.isoformat(),
        enforcement_mode="enforce" if enforcement_enabled() else "warn-only",
    )

    if now >= grace_end:
        st.state = STATE_EXPIRED
        st.days_until_expiry = (expires_dt - now).days
        st.days_in_grace_left = 0
        st.warning = (
            f"License expired on {expires_dt.date()} and the {grace_days}-day grace period "
            "has elapsed. Install a renewed license to restore write access."
        )
        return st

    if now >= expires_dt:
        st.state = STATE_IN_GRACE
        st.days_until_expiry = 0
        st.days_in_grace_left = (grace_end - now).days
        st.warning = (
            f"License expired on {expires_dt.date()}. Grace mode: write access remains "
            f"until {grace_end.date()} ({st.days_in_grace_left} day(s) left)."
        )
        return st

    days_left = (expires_dt - now).days
    st.days_until_expiry = days_left
    if days_left <= WARNING_WINDOW_DAYS:
        st.state = STATE_EXPIRING_SOON
        st.warning = f"License expires in {days_left} day(s) ({expires_dt.date()}). Please renew."
    else:
        st.state = STATE_VALID
    return st


def load_active_license(*, now: datetime | None = None) -> dict[str, Any] | None:
    """Load + verify the stored license file, if any. Returns None when absent."""
    path = license_path()
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        logger.error("Cannot read license file %s: %s", path, exc)
        return None
    try:
        return verify_license(text, now=now)
    except LicenseError as exc:
        logger.error("Stored license failed verification (%s): %s", exc.code, exc.message)
        return None


def evaluate_now(*, now: datetime | None = None) -> LicenseState:
    """Full status snapshot for the current installation."""
    now = now or utcnow()
    st = LicenseState(instance_id=_safe_instance_id())
    st.enforcement_mode = "enforce" if enforcement_enabled() else "warn-only"
    try:
        st.activations_supported = bool(configured_public_key())
    except Exception:  # noqa: BLE001 - status probe must never 500; unsupported activations simply report false
        st.activations_supported = False

    payload = load_active_license(now=now)
    if payload is None:
        st.state = STATE_NO_LICENSE
        if enforcement_enabled():
            st.warning = (
                "No license activated. With LICENSE_READ_ONLY_UNTIL_ACTIVATED enabled the "
                "platform is READ-ONLY until a valid license is uploaded."
            )
        return st

    evaluated = evaluate_payload(payload, now=now)
    evaluated.instance_id = st.instance_id
    evaluated.activations_supported = st.activations_supported
    return evaluated


def _safe_instance_id() -> str:
    try:
        return get_instance_id()
    except Exception:  # noqa: BLE001 - unreadable instance id degrades to empty binding, never raises into request path
        return ""


def mutations_allowed(st: LicenseState | None = None) -> bool:
    """Whether write operations are currently permitted (guard predicate)."""
    if not enforcement_enabled():
        return True  # default posture: warn-only, never brick an install
    st = st or evaluate_now()
    return st.state in _WRITABLE_STATES


# --------------------------------------------------------------------------
# Activation store (offline)
# --------------------------------------------------------------------------


def activate_license(license_text: str, *, actor: str = "unknown") -> LicenseState:
    """Validate + persist an uploaded license envelope (offline activation)."""
    # Full verification incl. signature + instance binding happens here.
    payload = verify_license(license_text)
    path = license_path()
    with _LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(license_text, encoding="utf-8")
        os.replace(tmp, path)
    logger.info("License activated (actor=%s, customer=%s, edition=%s)", actor, payload.get("customer"), payload.get("edition"))
    return evaluate_payload(payload)


def clear_license(*, actor: str = "unknown") -> bool:
    """Deactivate: remove the stored license file. Returns True if removed."""
    path = license_path()
    with _LOCK:
        if not path.is_file():
            return False
        path.unlink()
    logger.info("License deactivated (actor=%s)", actor)
    return True


def startup_banner() -> str:
    """Log a one-line licensing status banner at boot; returns the message."""
    st = evaluate_now()
    msg = f"licensing: state={st.state}"
    if st.licensed:
        msg += f" customer={st.customer} edition={st.edition} expires={st.expires_at}"
    if st.warning:
        msg += f" — {st.warning}"
    level = logging.WARNING if st.state in (STATE_EXPIRING_SOON, STATE_IN_GRACE) else (
        logging.ERROR if st.state == STATE_EXPIRED else logging.INFO
    )
    logger.log(level, msg)
    return msg