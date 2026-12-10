# SPDX-License-Identifier: MPL-2.0
"""Regression guard for the PostgreSQL DSN properties (F9.2 migrator gate).

``alembic upgrade head`` runs behind the offline-bundle installer's one-off
migrator service, and ``migrations/env.py::get_url()`` builds its URL from
``DatabaseSettings.postgres_url``. When that property emitted a placeholder
instead of the configured password, EVERY authenticated migration failed — the
installer could never bring a host up. These tests pin the properties:

  * the configured password reaches the DSN (encoded, never a literal marker);
  * DSN metacharacters (``@ : / #``) survive encoding;
  * an empty password yields the credential-less form;
  * the sync and async forms agree on host/port/database.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_database_url_properties.py -q
"""

from __future__ import annotations

from config.database import DatabaseSettings


def _settings(password: str) -> DatabaseSettings:
    """DatabaseSettings with an explicit password (no ambient env involved)."""
    return DatabaseSettings(
        DATABASE_PROVIDER="postgres",
        POSTGRES_HOST="db.internal",
        POSTGRES_PORT=5432,
        POSTGRES_DATABASE="iacgenie",
        POSTGRES_USER="iacgenie",
        POSTGRES_PASSWORD=password,
    )


def test_password_is_embedded_not_placeholder() -> None:
    url = _settings("s3cr3t-value").postgres_url
    assert "s3cr3t-value" in url
    assert "***" not in url.split("@")[0], "password slot must never be a placeholder"


def test_dsn_metacharacters_are_percent_encoded() -> None:
    url = _settings("p@ss:w/rd#1").postgres_url
    # userinfo section = everything between "://" and the last "@" before host
    userinfo = url.split("://", 1)[1].rsplit("@", 1)[0]
    assert userinfo == "iacgenie:p%40ss%3Aw%2Frd%231"
    assert url.endswith("/iacgenie?sslmode=prefer")


def test_empty_password_omits_credentials() -> None:
    assert (
        _settings("").postgres_url
        == "postgresql://iacgenie@db.internal:5432/iacgenie?sslmode=prefer"
    )


def test_sync_and_async_forms_agree_on_target() -> None:
    settings = _settings("plain-pass")
    sync_url, async_url = settings.postgres_url, settings.postgres_async_url
    for fragment in ("db.internal:5432", "iacgenie"):
        assert fragment in sync_url
        assert fragment in async_url
    assert sync_url.startswith("postgresql://")
    assert async_url.startswith("postgresql+asyncpg://")
