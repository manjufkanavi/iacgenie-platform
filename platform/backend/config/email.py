# SPDX-License-Identifier: MPL-2.0
"""Transactional-email configuration (EVOLUTION-PLAN F8.5).

Two REST transports share :mod:`services.email_service`:

* **SendGrid** - the historic path (``SENDGRID_API_KEY``).
* **SMTP2GO** - added by F8.5 for the invitation lifecycle. Credentials live
  in OpenBao / the deployment environment per ``infra/docs/INFRA-CICD-PLAN.md``
  (``SMTP2GO_API_KEY``); the REST endpoint is
  ``https://api.smtp2go.com/v3/email/send``.

``EMAIL_PROVIDER`` selects the transport: ``sendgrid`` / ``smtp2go`` force one,
``auto`` (default) prefers SendGrid when its key is present and falls back to
SMTP2GO. With NEITHER key configured the service degrades to a log-only
"would send" path - issuing an invitation must never 500 because a mailbox
provider is absent (dev installs lean on this).
"""

import os

from pydantic_settings import BaseSettings, SettingsConfigDict

from config.logging import get_logger

logger = get_logger("email.config")

# Get the directory where this script is located
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

# The .env file lives in platform/backend (same convention as config/database.py).
ENV_FILE_PATH = os.path.join(os.path.dirname(SCRIPT_DIR), ".env")

# Real environment variables win over the .env file (compose/Docker exports
# must not be clobbered by a stale host-mode .env) - same rule as
# config/database.py.
from dotenv import load_dotenv

load_dotenv(ENV_FILE_PATH, override=False)


class EmailSettings(BaseSettings):
    """Transport selection + credentials for transactional email."""

    model_config = SettingsConfigDict(
        case_sensitive=False,
        extra="ignore",  # Ignore unrelated environment variables
    )

    #: Transport selector: ``auto`` | ``sendgrid`` | ``smtp2go``.
    EMAIL_PROVIDER: str = "auto"
    #: SendGrid API key (historic transport; empty = unavailable).
    SENDGRID_API_KEY: str = ""
    #: SMTP2GO REST API key (F8.5; empty = unavailable). Never logged.
    SMTP2GO_API_KEY: str = ""
    #: SMTP2GO REST base URL (trailing slash expected; v3 API).
    SMTP2GO_API_BASE_URL: str = "https://api.smtp2go.com/v3/"
    #: Visible sender for every transactional mail.
    EMAIL_FROM_ADDRESS: str = "noreply@iacgenie.ai"


# Global configuration instance (declared defaults / import-time environment).
email_settings = EmailSettings()

# Relevant env keys, used to detect drift between the cached instance below and
# the live process environment (tests flip these freely via monkeypatch) -
# same pattern as config/license.py.
_ENV_KEYS: tuple[str, ...] = (
    "EMAIL_PROVIDER",
    "SENDGRID_API_KEY",
    "SMTP2GO_API_KEY",
    "SMTP2GO_API_BASE_URL",
    "EMAIL_FROM_ADDRESS",
)

_cached_signature: tuple[str, ...] | None = None
_cached_settings: EmailSettings | None = None


def get_email_settings() -> EmailSettings:
    """Email settings reflecting the CURRENT environment.

    Cached per environment signature so hot-swapped keys/toggles (tests,
    OpenBao re-injection) are picked up without re-parsing on every send.
    """
    global _cached_signature, _cached_settings

    signature = tuple(os.environ.get(key, "") for key in _ENV_KEYS)
    if _cached_settings is None or _cached_signature != signature:
        _cached_settings = EmailSettings()
        _cached_signature = signature
    return _cached_settings
