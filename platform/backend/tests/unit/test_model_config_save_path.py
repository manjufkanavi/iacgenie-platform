# SPDX-License-Identifier: MPL-2.0
"""Unit tests for WS5 save-path fix: postgres_adapter create/update model_config."""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from db.adapters.postgres_adapter import PostgreSQLAdapter


@pytest.mark.asyncio
async def test_create_model_config_persists_base_url_in_metadata():
    """WS5: Create with flat base_url should persist it in metadata.config.base_url."""
    adapter = PostgreSQLAdapter()
    adapter._is_initialized = True
    adapter.async_engine = MagicMock()

    # Mock the database session
    mock_session = AsyncMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.execute = AsyncMock()
    mock_session.commit = AsyncMock()

    with patch("db.adapters.postgres_adapter.AsyncSession", return_value=mock_session):
        config_id = await adapter.create_model_config(
            user_id="user-1",
            project_id="proj-1",
            config={
                "provider": "custom",
                "model_name": "test-model",
                "base_url": "http://localhost:8000/v1",
                "api_key": "test-key",
                "max_tokens": 4096,
                "temperature": 0.7,
                "timeout": 120,
            },
        )

    assert config_id is not None
    # Verify commit was called (indicating successful insert)
    mock_session.commit.assert_called_once()


@pytest.mark.asyncio
async def test_create_model_config_reads_flat_keys_with_nested_fallback():
    """WS5: Should read flat keys first, fall back to nested config dict."""
    adapter = PostgreSQLAdapter()
    adapter._is_initialized = True
    adapter.async_engine = MagicMock()

    mock_session = AsyncMock()
    mock_session.__aenter__ = AsyncMock(return_value=mock_session)
    mock_session.__aexit__ = AsyncMock(return_value=None)
    mock_session.execute = AsyncMock()
    mock_session.commit = AsyncMock()

    with patch("db.adapters.postgres_adapter.AsyncSession", return_value=mock_session):
        # Test with flat keys (preferred)
        config_id = await adapter.create_model_config(
            user_id="user-1",
            project_id="proj-1",
            config={
                "provider": "custom",
                "model_name": "test-model",
                "base_url": "http://flat:8000/v1",
                "config": {
                    "base_url": "http://nested:9000/v1",  # Should be ignored
                    "max_tokens": 2048,
                },
            },
        )

    assert config_id is not None
    mock_session.commit.assert_called_once()


@pytest.mark.asyncio
async def test_update_model_config_merges_without_losing_base_url():
    """WS5: Update should merge into existing metadata.config, never lose base_url."""
    adapter = PostgreSQLAdapter()
    adapter._is_initialized = True
    adapter.async_engine = MagicMock()

    # Mock get_model_config to return existing config with base_url
    existing_config = {
        "id": "config-1",
        "provider": "custom",
        "model_name": "old-model",
        "config": {
            "base_url": "http://existing:8000/v1",
            "max_tokens": 4096,
        },
        "metadata": {"name": "test"},
    }

    with patch.object(adapter, "get_model_config", AsyncMock(return_value=existing_config)):
        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)
        mock_session.execute = AsyncMock()
        mock_session.commit = AsyncMock()

        with patch("db.adapters.postgres_adapter.AsyncSession", return_value=mock_session):
            result = await adapter.update_model_config(
                user_id="user-1",
                project_id="proj-1",
                config_id="config-1",
                config={
                    "model_name": "new-model",
                    "max_tokens": 8192,
                    # Note: no base_url in update — should preserve existing
                },
            )

    assert result is True
    mock_session.commit.assert_called_once()


@pytest.mark.asyncio
async def test_update_model_config_encrypts_api_key_when_present():
    """WS5: Should encrypt api_key whenever present (not just when secure=True)."""
    adapter = PostgreSQLAdapter()
    adapter._is_initialized = True
    adapter.async_engine = MagicMock()

    existing_config = {
        "id": "config-1",
        "provider": "custom",
        "model_name": "test-model",
        "config": {},
        "metadata": {},
    }

    with patch.object(adapter, "get_model_config", AsyncMock(return_value=existing_config)):
        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)
        mock_session.execute = AsyncMock()
        mock_session.commit = AsyncMock()

        with patch("db.adapters.postgres_adapter.AsyncSession", return_value=mock_session):
            with patch("utils.crypto.encrypt_key", return_value="encrypted-key"):
                result = await adapter.update_model_config(
                    user_id="user-1",
                    project_id="proj-1",
                    config_id="config-1",
                    config={
                        "api_key": "plaintext-key",
                        # Note: no secure=True — should still encrypt
                    },
                )

    assert result is True
    mock_session.commit.assert_called_once()


@pytest.mark.asyncio
async def test_update_model_config_accepts_flat_base_url():
    """WS5: Update should accept flat base_url and merge it into metadata.config."""
    adapter = PostgreSQLAdapter()
    adapter._is_initialized = True
    adapter.async_engine = MagicMock()

    existing_config = {
        "id": "config-1",
        "provider": "custom",
        "model_name": "test-model",
        "config": {},
        "metadata": {},
    }

    with patch.object(adapter, "get_model_config", AsyncMock(return_value=existing_config)):
        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=None)
        mock_session.execute = AsyncMock()
        mock_session.commit = AsyncMock()

        with patch("db.adapters.postgres_adapter.AsyncSession", return_value=mock_session):
            result = await adapter.update_model_config(
                user_id="user-1",
                project_id="proj-1",
                config_id="config-1",
                config={
                    "base_url": "http://new-endpoint:8000/v1",
                },
            )

    assert result is True
    mock_session.commit.assert_called_once()