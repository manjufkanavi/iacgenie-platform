# SPDX-License-Identifier: MPL-2.0
"""Unit tests for llm.error_classification shared classifier."""

import pytest

from llm.error_classification import classify_llm_error, is_fatal_error, is_retryable_error


class TestRetryableErrors:
    """Errors that should be retried (transient)."""

    def test_timeout_error(self):
        exc = TimeoutError("Request timed out")
        assert classify_llm_error(exc) == "retryable"
        assert is_retryable_error(exc)

    def test_connection_error(self):
        exc = ConnectionError("Connection refused")
        assert classify_llm_error(exc) == "retryable"
        assert is_retryable_error(exc)

    def test_rate_limit_429_status(self):
        class RateLimitError(Exception):
            status_code = 429

        exc = RateLimitError("Rate limit exceeded")
        assert classify_llm_error(exc) == "retryable"
        assert is_retryable_error(exc)

    def test_service_unavailable_503(self):
        class ServiceUnavailableError(Exception):
            status_code = 503

        exc = ServiceUnavailableError("Service temporarily unavailable")
        assert classify_llm_error(exc) == "retryable"
        assert is_retryable_error(exc)

    def test_internal_server_error_500(self):
        class InternalServerError(Exception):
            status_code = 500

        exc = InternalServerError("Internal server error")
        assert classify_llm_error(exc) == "retryable"
        assert is_retryable_error(exc)

    def test_bad_gateway_502(self):
        class BadGatewayError(Exception):
            status_code = 502

        exc = BadGatewayError("Bad gateway")
        assert classify_llm_error(exc) == "retryable"
        assert is_retryable_error(exc)

    def test_gateway_timeout_504(self):
        class GatewayTimeoutError(Exception):
            status_code = 504

        exc = GatewayTimeoutError("Gateway timeout")
        assert classify_llm_error(exc) == "retryable"
        assert is_retryable_error(exc)

    def test_message_contains_temporarily_unavailable(self):
        exc = Exception("Service temporarily unavailable, please retry")
        assert classify_llm_error(exc) == "retryable"

    def test_message_contains_connection_refused(self):
        exc = Exception("Connection refused by host")
        assert classify_llm_error(exc) == "retryable"


class TestFatalErrors:
    """Errors that should NOT be retried (permanent)."""

    def test_model_too_large_507(self):
        class ModelTooLargeError(Exception):
            status_code = 507

        exc = ModelTooLargeError("Model does not fit under memory ceiling")
        assert classify_llm_error(exc) == "fatal"
        assert is_fatal_error(exc)

    def test_bad_request_400(self):
        class BadRequestError(Exception):
            status_code = 400

        exc = BadRequestError("Invalid request parameters")
        assert classify_llm_error(exc) == "fatal"
        assert is_fatal_error(exc)

    def test_unauthorized_401(self):
        class UnauthorizedError(Exception):
            status_code = 401

        exc = UnauthorizedError("Invalid API key")
        assert classify_llm_error(exc) == "fatal"
        assert is_fatal_error(exc)

    def test_forbidden_403(self):
        class ForbiddenError(Exception):
            status_code = 403

        exc = ForbiddenError("Access denied")
        assert classify_llm_error(exc) == "fatal"
        assert is_fatal_error(exc)

    def test_not_found_404(self):
        class NotFoundError(Exception):
            status_code = 404

        exc = NotFoundError("Model not found")
        assert classify_llm_error(exc) == "fatal"
        assert is_fatal_error(exc)

    def test_message_contains_507(self):
        exc = Exception("LiteLLM API error: 507 Model does not fit")
        assert classify_llm_error(exc) == "fatal"

    def test_message_contains_does_not_fit(self):
        exc = Exception("Model 'Qwen4' (34GB) does not fit under memory ceiling")
        assert classify_llm_error(exc) == "fatal"

    def test_message_contains_memory_ceiling(self):
        exc = Exception("Insufficient memory: model exceeds dynamic memory ceiling")
        assert classify_llm_error(exc) == "fatal"

    def test_message_contains_not_served(self):
        exc = Exception("Model 'unsloth/Qwen4' is not served by endpoint")
        assert classify_llm_error(exc) == "fatal"

    def test_message_contains_invalid_api_key(self):
        exc = Exception("Invalid API key provided")
        assert classify_llm_error(exc) == "fatal"

    def test_authentication_error_type(self):
        class AuthenticationError(Exception):
            pass

        exc = AuthenticationError("Auth failed")
        assert classify_llm_error(exc) == "fatal"


class TestEdgeCases:
    """Edge cases and unknown errors."""

    def test_unknown_error_defaults_to_fatal(self):
        """Conservative default: unknown errors are fatal to avoid retry storms."""
        exc = Exception("Some completely unknown error")
        assert classify_llm_error(exc) == "fatal"

    def test_empty_exception(self):
        exc = Exception()
        # Empty string won't match any patterns, defaults to fatal
        assert classify_llm_error(exc) == "fatal"

    def test_status_code_string(self):
        """Status code as string should still be recognized."""

        class StringStatusError(Exception):
            status_code = "429"

        exc = StringStatusError("Rate limited")
        assert classify_llm_error(exc) == "retryable"

    def test_status_code_none(self):
        """None status code should skip status check."""

        class NoStatusError(Exception):
            status_code = None

        exc = NoStatusError("Timeout occurred")
        # Should match on message pattern "timeout"
        assert classify_llm_error(exc) == "retryable"

    def test_mixed_case_patterns(self):
        """Pattern matching should be case-insensitive."""
        exc = Exception("CONNECTION REFUSED")
        assert classify_llm_error(exc) == "retryable"

        exc2 = Exception("MODEL DOES NOT FIT")
        assert classify_llm_error(exc2) == "fatal"