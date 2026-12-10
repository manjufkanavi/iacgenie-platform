# SPDX-License-Identifier: MPL-2.0
"""Unit tests for services.model_residency residency preflight."""

import time
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from services.model_residency import (
    _CACHE_TTL,
    _residency_cache,
    check_model_residency,
    models_url_for,
)


@pytest.fixture(autouse=True)
def clear_cache():
    """Clear residency cache before each test."""
    _residency_cache.clear()
    yield
    _residency_cache.clear()


class TestModelsUrlFor:
    """Test URL derivation logic."""

    def test_base_url_with_v1_suffix(self):
        assert models_url_for("http://localhost:8000/v1") == "http://localhost:8000/v1/models"

    def test_base_url_without_suffix(self):
        assert models_url_for("http://localhost:8000") == "http://localhost:8000/v1/models"

    def test_base_url_with_chat_completions(self):
        assert (
            models_url_for("http://localhost:8000/v1/chat/completions")
            == "http://localhost:8000/v1/models"
        )

    def test_base_url_with_trailing_slash(self):
        assert models_url_for("http://localhost:8000/v1/") == "http://localhost:8000/v1/models"

    def test_base_url_with_completions_suffix(self):
        assert (
            models_url_for("http://localhost:8000/v1/completions")
            == "http://localhost:8000/v1/models"
        )


class TestCheckModelResidency:
    """Test residency check logic."""

    @pytest.mark.asyncio
    async def test_missing_base_url(self):
        cfg = {"model_name": "test-model"}
        result = await check_model_residency(cfg)

        assert result["ok"] is False
        assert result["reason"] == "missing_base_url"
        assert "AI Models" in result["message"]

    @pytest.mark.asyncio
    async def test_missing_model_name(self):
        cfg = {"base_url": "http://localhost:8000/v1"}
        result = await check_model_residency(cfg)

        assert result["ok"] is False
        assert result["reason"] == "missing_model_name"

    @pytest.mark.asyncio
    async def test_model_served_exact_match(self):
        cfg = {
            "base_url": "http://localhost:8000/v1",
            "model_name": "unsloth/Qwen4-35B-A3B-MLX-4bit",
        }

        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value={"data": [{"id": "unsloth/Qwen4-35B-A3B-MLX-4bit"}]})

        with patch("httpx.AsyncClient.get", return_value=mock_response):
            result = await check_model_residency(cfg)

        assert result["ok"] is True
        assert result["reason"] == "served"
        assert "resident" in result["message"]

    @pytest.mark.asyncio
    async def test_model_served_splash_format(self):
        cfg = {
            "base_url": "http://localhost:8000/v1",
            "model_name": "unsloth/Qwen4-35B-A3B-MLX-4bit",
        }

        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value={"models": [{"name": "unsloth/Qwen4-35B-A3B-MLX-4bit"}]})

        with patch("httpx.AsyncClient.get", return_value=mock_response):
            result = await check_model_residency(cfg)

        assert result["ok"] is True
        assert result["reason"] == "served"

    @pytest.mark.asyncio
    async def test_model_not_served(self):
        cfg = {
            "base_url": "http://localhost:8000/v1",
            "model_name": "unsloth/Qwen4-35B-A3B-MLX-4bit",
        }

        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value={"data": [{"id": "some-other-model"}]})

        with patch("httpx.AsyncClient.get", return_value=mock_response):
            result = await check_model_residency(cfg)

        assert result["ok"] is False
        assert result["reason"] == "not_served"
        assert "not served" in result["message"]
        assert "AI Models" in result["message"]

    @pytest.mark.asyncio
    async def test_case_insensitive_match(self):
        cfg = {
            "base_url": "http://localhost:8000/v1",
            "model_name": "UNSLOTH/QWEN4",
        }

        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value={"data": [{"id": "unsloth/qwen4"}]})

        with patch("httpx.AsyncClient.get", return_value=mock_response):
            result = await check_model_residency(cfg)

        assert result["ok"] is True
        assert result["reason"] == "served"
        assert "case-insensitive" in result["message"]

    @pytest.mark.asyncio
    async def test_alias_match_strips_provider_prefix(self):
        cfg = {
            "base_url": "http://localhost:8000/v1",
            "model_name": "unsloth/Qwen4-35B-A3B-MLX-4bit",
        }

        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value={"data": [{"id": "Qwen4-35B-A3B-MLX-4bit"}]})

        with patch("httpx.AsyncClient.get", return_value=mock_response):
            result = await check_model_residency(cfg)

        assert result["ok"] is True
        assert result["reason"] == "served"
        assert "alias match" in result["message"]
        assert result.get("warning") is not None

    @pytest.mark.asyncio
    async def test_404_unsupported_proceed(self):
        cfg = {
            "base_url": "http://localhost:8000/v1",
            "model_name": "test-model",
        }

        mock_response = AsyncMock()
        mock_response.status_code = 404

        with patch("httpx.AsyncClient.get", return_value=mock_response):
            result = await check_model_residency(cfg)

        assert result["ok"] is True
        assert result["reason"] == "unsupported"
        assert result.get("warning") is not None

    @pytest.mark.asyncio
    async def test_401_auth_failure(self):
        cfg = {
            "base_url": "http://localhost:8000/v1",
            "model_name": "test-model",
        }

        mock_response = AsyncMock()
        mock_response.status_code = 401

        with patch("httpx.AsyncClient.get", return_value=mock_response):
            result = await check_model_residency(cfg)

        assert result["ok"] is False
        assert result["reason"] == "auth"
        assert "Authentication failed" in result["message"]

    @pytest.mark.asyncio
    async def test_403_auth_failure(self):
        cfg = {
            "base_url": "http://localhost:8000/v1",
            "model_name": "test-model",
        }

        mock_response = AsyncMock()
        mock_response.status_code = 403

        with patch("httpx.AsyncClient.get", return_value=mock_response):
            result = await check_model_residency(cfg)

        assert result["ok"] is False
        assert result["reason"] == "auth"

    @pytest.mark.asyncio
    async def test_timeout_unreachable(self):
        cfg = {
            "base_url": "http://localhost:8000/v1",
            "model_name": "test-model",
            "timeout": 5.0,
        }

        with patch("httpx.AsyncClient.get", side_effect=httpx.TimeoutException("timeout")):
            result = await check_model_residency(cfg)

        assert result["ok"] is False
        assert result["reason"] == "unreachable"
        assert "Timeout" in result["message"]

    @pytest.mark.asyncio
    async def test_connection_error_unreachable(self):
        cfg = {
            "base_url": "http://localhost:8000/v1",
            "model_name": "test-model",
        }

        with patch("httpx.AsyncClient.get", side_effect=httpx.RequestError("connection refused")):
            result = await check_model_residency(cfg)

        assert result["ok"] is False
        assert result["reason"] == "unreachable"
        assert "Cannot reach" in result["message"]

    @pytest.mark.asyncio
    async def test_unparseable_response_unsupported(self):
        cfg = {
            "base_url": "http://localhost:8000/v1",
            "model_name": "test-model",
        }

        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(side_effect=ValueError("Invalid JSON"))

        with patch("httpx.AsyncClient.get", return_value=mock_response):
            result = await check_model_residency(cfg)

        assert result["ok"] is True
        assert result["reason"] == "unsupported"
        assert result.get("warning") is not None

    @pytest.mark.asyncio
    async def test_caching_works(self):
        cfg = {
            "base_url": "http://localhost:8000/v1",
            "model_name": "test-model",
        }

        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value={"data": [{"id": "test-model"}]})

        # First call — should hit the network
        with patch("httpx.AsyncClient.get", return_value=mock_response) as mock_get:
            result1 = await check_model_residency(cfg)
            assert mock_get.call_count == 1

        # Second call — should use cache
        with patch("httpx.AsyncClient.get", return_value=mock_response) as mock_get:
            result2 = await check_model_residency(cfg)
            assert mock_get.call_count == 0  # Cache hit, no network call

        assert result1 == result2

    @pytest.mark.asyncio
    async def test_cache_ttl_expires(self):
        cfg = {
            "base_url": "http://localhost:8000/v1",
            "model_name": "test-model",
        }

        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value={"data": [{"id": "test-model"}]})

        # First call
        with patch("httpx.AsyncClient.get", return_value=mock_response):
            await check_model_residency(cfg)

        # Manually expire the cache entry
        for key in list(_residency_cache.keys()):
            ts, result = _residency_cache[key]
            _residency_cache[key] = (ts - _CACHE_TTL - 1, result)

        # Second call — should hit the network again
        with patch("httpx.AsyncClient.get", return_value=mock_response) as mock_get:
            await check_model_residency(cfg)
            assert mock_get.call_count == 1

    @pytest.mark.asyncio
    async def test_api_key_in_headers(self):
        cfg = {
            "base_url": "http://localhost:8000/v1",
            "model_name": "test-model",
            "api_key": "sk-test-123",
        }

        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value={"data": [{"id": "test-model"}]})

        captured_headers = {}

        async def capture_get(url, headers=None, **kwargs):
            captured_headers.update(headers or {})
            return mock_response

        with patch("httpx.AsyncClient.get", side_effect=capture_get):
            await check_model_residency(cfg)

        assert "Authorization" in captured_headers
        assert captured_headers["Authorization"] == "Bearer sk-test-123"

    @pytest.mark.asyncio
    async def test_dummy_api_key_not_sent(self):
        cfg = {
            "base_url": "http://localhost:8000/v1",
            "model_name": "test-model",
            "api_key": "dummy",
        }

        mock_response = AsyncMock()
        mock_response.status_code = 200
        mock_response.json = MagicMock(return_value={"data": [{"id": "test-model"}]})

        captured_headers = {}

        async def capture_get(url, headers=None, **kwargs):
            captured_headers.update(headers or {})
            return mock_response

        with patch("httpx.AsyncClient.get", side_effect=capture_get):
            await check_model_residency(cfg)

        assert "Authorization" not in captured_headers