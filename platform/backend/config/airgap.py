# SPDX-License-Identifier: MPL-2.0
"""

Air-gap Mode Configuration (EVOLUTION-PLAN F9.8)

Typed declaration of the ``AIRGAP_MODE`` switch consumed by
:mod:`services.pricing.sync` (the pricing package's ONLY external-talk point),
:mod:`routers.cost` (refresh refusal + freshness surfacing) and the offline
bundle runtime (``bundle.sh``). Follows the ``config/license.py`` /
``config/storage_config.py`` pydantic-settings pattern: a flat UPPER_CASE field
bound straight from the environment, ``extra="ignore"``, and a runtime accessor
that re-reads the environment instead of trusting an import-time snapshot.

Environment variables
---------------------
AIRGAP_MODE    "1"/"true"/"yes"/"on" DECLARES A DISCONNECTED INSTALLATION:
               ``services.pricing.sync.fetch_and_ingest`` then refuses to dial
               the public AWS price API BEFORE opening a socket, and
               ``POST /api/cost/pricing/refresh`` answers 409. Prices reach the
               box the offline way instead - a versioned snapshot document
               (``scripts/export_price_snapshots.py``) shipped inside the release
               bundle and replayed through
               ``POST /api/cost/pricing/import-snapshots``.

               Anything else - INCLUDING AN ABSENT VARIABLE - keeps the platform
               online-capable, so a typo or a missing export never silently
               disables every price refresh.

WHY A SETTINGS OBJECT AND NOT A BARE ``os.getenv``
--------------------------------------------------
Three call sites ask the same question (the sync guard, the router, the status
endpoint that TELLS THE USER about the stance). One typed accessor keeps their
reading of the toggle identical, and lets tests inject an environment instead of
mutating ``os.environ`` globally. See platform/docs/AIRGAP.md for the procedure.
"""

import os

from pydantic_settings import BaseSettings, SettingsConfigDict

from config.logging import get_logger

logger = get_logger("airgap.config")

#: Truthy spellings accepted for the toggle (case-insensitive). Kept in step
#: with ``services.pricing.sync._AIRGAP_TRUTHY`` - the pricing guard reads the
#: same variable with the same vocabulary, and a unit test pins the agreement so
#: the two readers can never drift apart.
AIRGAP_TRUTHY_VALUES: tuple[str, ...] = ("1", "true", "yes", "on")

_TRUTHY_VALUES = AIRGAP_TRUTHY_VALUES


class AirGapSettings(BaseSettings):
    """Configuration for disconnected (air-gapped) installations."""

    model_config = SettingsConfigDict(
        case_sensitive=False,
        extra="ignore",  # Ignore unrelated environment variables
    )

    #: Disconnection switch. Warn-free default: OFF (online capable).
    AIRGAP_MODE: str = "false"

    @property
    def enabled(self) -> bool:
        """True only for an explicit truthy toggle - never by omission."""
        return (self.AIRGAP_MODE or "").strip().lower() in _TRUTHY_VALUES


#: Import-time singleton (declarative default / boot-time environment).
airgap_settings = AirGapSettings()

#: Env keys watched by :func:`runtime_airgap_settings` (drift detection).
_ENV_KEYS: tuple[str, ...] = ("AIRGAP_MODE",)

_cached_signature: tuple[str, ...] | None = None
_cached_settings: AirGapSettings | None = None


def runtime_airgap_settings() -> AirGapSettings:
    """Air-gap settings reflecting the CURRENT environment.

    Cached per environment signature: the cost router asks on every status poll,
    and an operator flipping ``AIRGAP_MODE`` mid-session must see the new stance
    immediately rather than after a restart.
    """
    global _cached_signature, _cached_settings

    signature = tuple(os.environ.get(key, "") for key in _ENV_KEYS)
    if _cached_settings is None or _cached_signature != signature:
        _cached_settings = AirGapSettings()
        _cached_signature = signature
    return _cached_settings


def airgap_mode_enabled() -> bool:
    """Convenience predicate: is this installation air-gapped right now?"""
    return runtime_airgap_settings().enabled
