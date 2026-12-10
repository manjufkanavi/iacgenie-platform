# SPDX-License-Identifier: MPL-2.0
"""

Licensing Configuration (F9.4)

Typed declaration of the Instance-ID-bound licensing knobs consumed by
:mod:`services.license_service`, :mod:`middleware.license_guard` and
:mod:`routers.license`.  Follows the ``config/storage_config.py`` /
``config/database.py`` pydantic-settings pattern (flat UPPER_CASE fields bound
straight from the environment, ``extra="ignore"``).

Environment variables
---------------------
LICENSE_PUBLIC_KEY               Path to the issuer's public key file (what
                                 ``infra/docker-compose/docker-compose.base.yml``
                                 ships: ``./data/licenses/license-public.pem``),
                                 OR the inline key material itself - PEM
                                 (SubjectPublicKeyInfo) or raw base64 Ed25519
                                 public key (32 bytes). A value naming an
                                 existing readable file is loaded from disk;
                                 anything else is taken verbatim.
LICENSE_PUBLIC_KEY_FILE          Explicit path-only alternative. Consulted when
                                 ``LICENSE_PUBLIC_KEY`` is empty.
LICENSE_STATE_DIR                Directory holding ``instance.id`` and
                                 ``license.lic``.  Defaults to
                                 ``<backend>/var/licensing``.  DEPLOYMENT NOTE:
                                 this MUST live on a persistent volume - losing
                                 ``instance.id`` orphans every issued grant.
LICENSE_READ_ONLY_UNTIL_ACTIVATED "true"/"1"/"yes"/"on" turns on hard
                                 enforcement (mutations rejected with 403
                                 LICENSING_REQUIRED).  Anything else - INCLUDING
                                 AN ABSENT VARIABLE - keeps the warn-only
                                 default, so a community install is never bricked
                                 by a stray export.
LICENSE_PRODUCT_NAME             Product identity grants are checked against
                                 (wildcard grants may carry "*").

Keys are STRINGS on purpose: an unparsable value must degrade to the documented
default (warn-only) instead of exploding at import time, which would take the
whole API down over a licensing typo.

The verification key is the LICENSE-signing key and is deliberately SEPARATE
from the offline-bundle signer key produced by F9.1 (``keys/signer-public.pem``):
different trust domain, different rotation cadence, different custodian.  See
platform/docs/LICENSING.md.
"""

import os
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

from config.logging import get_logger

logger = get_logger("license.config")

# Get the directory where this script is located
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# platform/backend - the default home of the licensing state directory
BACKEND_ROOT = os.path.dirname(SCRIPT_DIR)

#: Truthy spellings accepted for the enforcement toggle (case-insensitive).
_TRUTHY_VALUES = ("1", "true", "yes", "on")


class LicenseSettings(BaseSettings):
    """Configuration for offline, Instance-ID-bound licensing."""

    model_config = SettingsConfigDict(
        case_sensitive=False,
        extra="ignore",  # Ignore unrelated environment variables
    )

    #: Verification key: a PATH to the key file or the inline key material.
    #: Empty => fall back to ``LICENSE_PUBLIC_KEY_FILE``.
    LICENSE_PUBLIC_KEY: str = ""
    #: Explicit path to the verification key file (fallback for the above).
    LICENSE_PUBLIC_KEY_FILE: str = ""
    #: Where instance.id / license.lic live. Empty => <backend>/var/licensing.
    LICENSE_STATE_DIR: str = ""
    #: Hard-enforcement switch. Warn-only unless explicitly truthy.
    LICENSE_READ_ONLY_UNTIL_ACTIVATED: str = "false"
    #: Product identity expected inside a grant.
    LICENSE_PRODUCT_NAME: str = "iacgenie"

    @property
    def state_dir(self) -> Path:
        """Resolved licensing state directory (creates nothing)."""
        raw = (self.LICENSE_STATE_DIR or "").strip()
        return Path(raw) if raw else Path(BACKEND_ROOT) / "var" / "licensing"

    @property
    def read_only_until_activated(self) -> bool:
        """True only for an explicit truthy toggle - never by omission."""
        return (self.LICENSE_READ_ONLY_UNTIL_ACTIVATED or "").strip().lower() in _TRUTHY_VALUES

    @property
    def product_name(self) -> str:
        """Product identity grants are validated against."""
        return (self.LICENSE_PRODUCT_NAME or "").strip() or "iacgenie"

    def public_key_material(self) -> str | None:
        """Verification key material: inline value first, then the file.

        ``LICENSE_PUBLIC_KEY`` speaks BOTH spellings - the compose stack exports
        a PATH (``./data/licenses/license-public.pem``) while a hand-rolled
        deployment may export the key inline. A single-line value that names an
        existing readable file is loaded from disk; PEM/base64 blobs (which span
        lines or start with ``-----``) are returned verbatim.
        """
        inline = (self.LICENSE_PUBLIC_KEY or "").strip()
        if inline:
            if "\n" not in inline and not inline.startswith("-----"):
                candidate = Path(inline).expanduser()
                if candidate.is_file():
                    try:
                        return candidate.read_text(encoding="utf-8")
                    except OSError as exc:
                        logger.warning("LICENSE_PUBLIC_KEY unreadable (%s): %s", inline, exc)
                        return None
            return inline
        key_file = (self.LICENSE_PUBLIC_KEY_FILE or "").strip()
        if key_file:
            path = Path(key_file)
            if path.is_file():
                return path.read_text(encoding="utf-8")
            logger.warning("LICENSE_PUBLIC_KEY_FILE points at missing file: %s", key_file)
        return None


# Global configuration instance (declared defaults / import-time environment).
license_settings = LicenseSettings()

# Relevant env keys, used to detect drift between the cached instance below and
# the live process environment (tests flip these freely via monkeypatch).
_ENV_KEYS: tuple[str, ...] = (
    "LICENSE_PUBLIC_KEY",
    "LICENSE_PUBLIC_KEY_FILE",
    "LICENSE_STATE_DIR",
    "LICENSE_READ_ONLY_UNTIL_ACTIVATED",
    "LICENSE_PRODUCT_NAME",
)

_cached_signature: tuple[str, ...] | None = None
_cached_settings: LicenseSettings | None = None


def runtime_settings() -> LicenseSettings:
    """Licensing settings reflecting the CURRENT environment.

    Unlike the import-time :data:`license_settings` singleton this re-reads the
    environment whenever a ``LICENSE_*`` variable changed, so callers that must
    honour a flipped toggle (the guard middleware, the status endpoint) never act
    on a stale snapshot. Results are cached per environment signature because
    the guard asks on every mutating request.
    """
    global _cached_signature, _cached_settings

    signature = tuple(os.environ.get(key, "") for key in _ENV_KEYS)
    if _cached_settings is None or _cached_signature != signature:
        _cached_settings = LicenseSettings()
        _cached_signature = signature
    return _cached_settings
