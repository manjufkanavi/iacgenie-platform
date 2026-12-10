# SPDX-License-Identifier: MPL-2.0
"""Shared LLM error classification for retry decisions.

Classifies exceptions as retryable (transient) or fatal (permanent) based on
exception type, status code, and message patterns. Used by:

- clarify_agent retry loop
- celery_worker transient error detection
- llm_proxy circuit breaker
- models/base.py request retry logic

Retryable: connection errors, timeouts, 429 rate limits, transient 5xx (500/502/503/504)
Fatal: 4xx client errors (except 429), 507 (model too large), config errors, "not served"
"""

import logging
from typing import Any

logger = logging.getLogger(__name__)

# Exception type patterns (case-insensitive substring match on type name)
RETRYABLE_TYPE_PATTERNS = [
    "timeout",
    "connection",
    "apiconnection",
    "ratelimit",
    "servicunavailable",
]

FATAL_TYPE_PATTERNS = [
    "authentication",
    "authorization",
    "permission",
    "notfound",
    "badrequest",
    "invalidrequest",
]

# Status codes
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
FATAL_STATUS_CODES = {400, 401, 403, 404, 507}

# Message patterns (case-insensitive substring match)
RETRYABLE_MESSAGE_PATTERNS = [
    "timeout",
    "connection",
    "temporarily unavailable",
    "service unavailable",
    "rate limit",
    "429",
    "500",
    "502",
    "503",
    "504",
    # Malformed / incomplete model OUTPUT is transient: the next completion
    # usually conforms. These must NOT default to fatal, or a single bad
    # generation kills the whole session on attempt 1.
    "is_complete",
    "invalid json schema",
    "failed to parse llm response",
    "empty choices",
    "returned empty",
    "must contain",
    "must be a json",
    "options array",
]

FATAL_MESSAGE_PATTERNS = [
    "507",
    "does not fit",
    "memory ceiling",
    "not served",
    "model not found",
    "invalid api key",
    "unauthorized",
    "forbidden",
    "not found",
    "bad request",
    "configuration",
]


def classify_llm_error(exc: BaseException) -> str:
    """Classify an LLM exception as 'retryable' or 'fatal'.

    Returns:
        "retryable" for transient errors that may succeed on retry
        "fatal" for permanent errors that will fail again

    Classification order:
        1. Check exception type name against patterns
        2. Check status_code attribute if present
        3. Check string representation against message patterns
        4. Default to "fatal" for unknown errors (conservative)
    """
    exc_type_name = type(exc).__name__.lower()
    exc_str = str(exc).lower()

    # 1. Check type name patterns (most specific first)
    for pattern in FATAL_TYPE_PATTERNS:
        if pattern in exc_type_name:
            logger.debug(f"Classified {type(exc).__name__} as fatal (type pattern: {pattern})")
            return "fatal"

    for pattern in RETRYABLE_TYPE_PATTERNS:
        if pattern in exc_type_name:
            logger.debug(f"Classified {type(exc).__name__} as retryable (type pattern: {pattern})")
            return "retryable"

    # 2. Check status_code attribute
    status_code = getattr(exc, "status_code", None)
    if status_code is not None:
        try:
            code = int(status_code)
            if code in FATAL_STATUS_CODES:
                logger.debug(f"Classified {type(exc).__name__} as fatal (status {code})")
                return "fatal"
            if code in RETRYABLE_STATUS_CODES:
                logger.debug(f"Classified {type(exc).__name__} as retryable (status {code})")
                return "retryable"
        except (ValueError, TypeError):
            pass

    # 3. Check message patterns (check fatal patterns first — more specific)
    for pattern in FATAL_MESSAGE_PATTERNS:
        if pattern in exc_str:
            logger.debug(f"Classified {type(exc).__name__} as fatal (message pattern: {pattern})")
            return "fatal"

    for pattern in RETRYABLE_MESSAGE_PATTERNS:
        if pattern in exc_str:
            logger.debug(f"Classified {type(exc).__name__} as retryable (message pattern: {pattern})")
            return "retryable"

    # 4. Default to fatal for unknown errors (conservative — avoid retry storms)
    logger.debug(f"Classified {type(exc).__name__} as fatal (unknown error, conservative default)")
    return "fatal"


def is_retryable_error(exc: BaseException) -> bool:
    """Convenience wrapper: returns True if error is retryable."""
    return classify_llm_error(exc) == "retryable"


def is_fatal_error(exc: BaseException) -> bool:
    """Convenience wrapper: returns True if error is fatal."""
    return classify_llm_error(exc) == "fatal"