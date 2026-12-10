# SPDX-License-Identifier: MPL-2.0
"""Logging configuration for Agent Executor."""

import logging

import sys

from typing import Any, Optional

from .config import config


class _CorrelationFieldFilter(logging.Filter):
    """Guarantee correlation fields exist so LOG_FORMAT never explodes.

    config.LOG_FORMAT interpolates %(session_id)s / %(build_id)s; records
    without those attrs made the formatter raise KeyError/ValueError and
    SWALLOW the real log line (GEN-BUG item 3). Defaults keep the format
    intact for every record.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if not hasattr(record, "session_id"):
            record.session_id = "-"
        if not hasattr(record, "build_id"):
            record.build_id = "-"
        return True


def setup_logging() -> Any:
    """Set up logging configuration for the application."""
    # Get log level from config or default to INFO
    log_level = getattr(config, "LOG_LEVEL", "INFO")
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter(config.LOG_FORMAT))
    handler.addFilter(_CorrelationFieldFilter())
    # Configure root logger
    logging.basicConfig(
        level=getattr(logging, log_level.upper(), logging.INFO),
        handlers=[handler],
    )
    # Defensive: also filter at the root logger so propagated records from
    # libraries always carry the correlation fields.
    root = logging.getLogger()
    if not any(isinstance(f, _CorrelationFieldFilter) for f in root.filters):
        root.addFilter(_CorrelationFieldFilter())
    # Create logger for this module
    logger = logging.getLogger(__name__)
    return logger


# Create a global logger instance


logger = setup_logging()


def log_info(message: str, extra: Optional[dict] = None) -> None:
    """Log an info message with optional extra context."""
    logger.info(message, extra=extra or {})


def log_debug(message: str, extra: Optional[dict] = None) -> None:
    """Log a debug message with optional extra context."""
    logger.debug(message, extra=extra or {})


def log_error(message: str, extra: Optional[dict] = None) -> None:
    """Log an error message with optional extra context."""
    logger.error(message, extra=extra or {})


def log_warning(message: str, extra: Optional[dict] = None) -> None:
    """Log a warning message with optional extra context."""
    logger.warning(message, extra=extra or {})


def log_critical(message: str, extra: Optional[dict] = None) -> None:
    """Log a critical message with optional extra context."""
    logger.critical(message, extra=extra or {})


__all__ = [
    "setup_logging",
    "_CorrelationFieldFilter",
    "logger",
    "log_info",
    "log_debug",
    "log_error",
    "log_warning",
    "log_critical",
]
