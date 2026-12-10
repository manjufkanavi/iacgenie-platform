# SPDX-License-Identifier: MPL-2.0
"""VFY-1.7f - ``StorageConfig`` must honour BARE ``MINIO_*`` env vars.

Live incident (2026-12-08, ``iacgenie_celery_worker``): every supplier of MinIO
config ships *bare* variables (``MINIO_ENDPOINT=minio:9000``,
``MINIO_ACCESS_KEY``, ``MINIO_SECRET_KEY``, ``MINIO_SECURE``) with no
``STORAGE_`` prefix - see ``infra/docker-compose/docker-compose.base.yml``, the
Ansible templates and the baked ``/app/.env``.  ``StorageConfig`` declares
``env_prefix="STORAGE_"``, so pydantic-settings never bound them and the model
silently fell back to ``MINIO_ENDPOINT=http://localhost:9000``.  Inside a
container nothing listens on localhost, hence the ``HTTPConnectionPool``
failures behind every "Failed to upload artifact ... after retries".

The ``_bare_env_compat`` ``model_validator(mode="before")`` closes that gap
while keeping ``STORAGE_`` as the explicit-override namespace.

Covered here (each assertion builds a FRESH ``StorageConfig()`` - the
module-level ``storage_config`` singleton is frozen at import time and must
never be reused):

(a) bare ``MINIO_ENDPOINT`` alone reaches the field;
(b) ``STORAGE_MINIO_ENDPOINT`` beats the bare variable;
(c) with neither set the documented default survives;
(d) bare credentials are honoured likewise;
(e) an explicit constructor keyword argument beats the bare variable.
"""

import pytest

from config.storage_config import StorageConfig

DEFAULT_ENDPOINT = "http://localhost:9000"

# Every field-backed MINIO variable, bare and STORAGE_-prefixed, so a stray
# export from the host shell can never leak between tests.
BARE_VARS = [
    "MINIO_ENDPOINT",
    "MINIO_ACCESS_KEY",
    "MINIO_SECRET_KEY",
    "MINIO_SECURE",
    "MINIO_REGION",
    "MINIO_ARTIFACTS_BUCKET",
    "MINIO_LOGS_BUCKET",
    "MINIO_PLANS_BUCKET",
    "MINIO_OUTPUTS_BUCKET",
]


@pytest.fixture(autouse=True)
def scrub_minio_env(monkeypatch):
    """Start every test from a pristine environment."""
    for name in BARE_VARS:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(f"STORAGE_{name}", raising=False)


class TestBareEnvFallback:
    """Bare ``MINIO_*`` env vars bind when no prefixed/explicit value exists."""

    def test_bare_endpoint_is_honored(self, monkeypatch):
        """(a) The compose-supplied shape alone must win over the default."""
        monkeypatch.delenv("STORAGE_MINIO_ENDPOINT", raising=False)
        monkeypatch.setenv("MINIO_ENDPOINT", "minio:9000")

        assert StorageConfig().MINIO_ENDPOINT == "minio:9000"

    def test_prefixed_env_beats_bare_var(self, monkeypatch):
        """(b) ``STORAGE_`` stays the authoritative override namespace."""
        monkeypatch.setenv("STORAGE_MINIO_ENDPOINT", "stored:9000")
        monkeypatch.setenv("MINIO_ENDPOINT", "minio:9000")

        assert StorageConfig().MINIO_ENDPOINT == "stored:9000"

    def test_defaults_when_nothing_is_set(self, monkeypatch):
        """(c) Absence of both spellings leaves the declared default intact."""
        monkeypatch.delenv("MINIO_ENDPOINT", raising=False)
        monkeypatch.delenv("STORAGE_MINIO_ENDPOINT", raising=False)

        assert StorageConfig().MINIO_ENDPOINT == DEFAULT_ENDPOINT

    def test_explicit_kwarg_beats_bare_var(self, monkeypatch):
        """(e) Constructor kwargs outrank every env spelling."""
        monkeypatch.delenv("STORAGE_MINIO_ENDPOINT", raising=False)
        monkeypatch.setenv("MINIO_ENDPOINT", "minio:9000")

        config = StorageConfig(MINIO_ENDPOINT="kwarg:9000")

        assert config.MINIO_ENDPOINT == "kwarg:9000"


class TestBareCredentialFallback:
    """Same contract for the credential pair, incl. bool coercion."""

    def test_bare_credentials_are_honored(self, monkeypatch):
        """(d) Bare access/secret keys replace the bundled minioadmin defaults."""
        monkeypatch.delenv("STORAGE_MINIO_ACCESS_KEY", raising=False)
        monkeypatch.delenv("STORAGE_MINIO_SECRET_KEY", raising=False)
        monkeypatch.setenv("MINIO_ACCESS_KEY", "iacgenie-access")
        monkeypatch.setenv("MINIO_SECRET_KEY", "iacgenie-secret")

        config = StorageConfig()

        assert config.MINIO_ACCESS_KEY == "iacgenie-access"
        assert config.MINIO_SECRET_KEY == "iacgenie-secret"

    def test_prefixed_credentials_beat_bare_vars(self, monkeypatch):
        """(d)/(b) Prefix precedence also holds for the credential pair."""
        monkeypatch.setenv("STORAGE_MINIO_ACCESS_KEY", "stored-access")
        monkeypatch.setenv("MINIO_ACCESS_KEY", "bare-access")
        monkeypatch.delenv("STORAGE_MINIO_SECRET_KEY", raising=False)
        monkeypatch.setenv("MINIO_SECRET_KEY", "bare-secret")

        config = StorageConfig()

        assert config.MINIO_ACCESS_KEY == "stored-access"
        assert config.MINIO_SECRET_KEY == "bare-secret"

    def test_bare_secure_flag_coerces_to_bool(self, monkeypatch):
        """(d) ``MINIO_SECURE=true`` still lands as a real boolean."""
        monkeypatch.delenv("STORAGE_MINIO_SECURE", raising=False)
        monkeypatch.setenv("MINIO_SECURE", "true")

        assert StorageConfig().MINIO_SECURE is True

    def test_unrelated_minio_keys_do_not_break_validation(self, monkeypatch):
        """Infra-only keys (``MINIO_ROOT_USER``, ...) are ignored, not fatal."""
        monkeypatch.delenv("STORAGE_MINIO_ENDPOINT", raising=False)
        monkeypatch.setenv("MINIO_ROOT_USER", "minioadmin")
        monkeypatch.setenv("MINIO_BUCKET", "iacgenie")
        monkeypatch.setenv("MINIO_ENDPOINT", "minio:9000")

        assert StorageConfig().MINIO_ENDPOINT == "minio:9000"
