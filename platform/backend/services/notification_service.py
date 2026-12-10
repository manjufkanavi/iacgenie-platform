# SPDX-License-Identifier: MPL-2.0
"""

Notification Service

Provides an abstraction for sending out-of-band notifications such as emails and OTPs.

"""

import logging

from abc import ABC, abstractmethod

from typing import Any, Dict, NamedTuple, Optional


from services.smtp2go_email_service import get_smtp2go_email_service

logger = logging.getLogger(__name__)


class NotificationManager(ABC):
    """Abstract interface for sending notifications"""

    @abstractmethod
    async def send_otp_email(
        self,
        to_email: str,
        otp: str,
        verify_url: Optional[str] = None,
        user_name: Optional[str] = None,
    ) -> Any:
        pass

    @abstractmethod
    async def send_password_reset_email(
        self, to_email: str, reset_url: str, user_name: Optional[str] = None
    ) -> Any:
        pass


class ConsoleNotificationManager(NotificationManager):
    """Notification manager for local development that logs to the console"""

    async def send_otp_email(
        self,
        to_email: str,
        otp: str,
        verify_url: Optional[str] = None,
        user_name: Optional[str] = None,
    ) -> Any:
        logger.info("=== CONSOLE NOTIFICATION ===")
        logger.info(f"To: {to_email}")
        logger.info(f"OTP: {otp}")
        if verify_url:
            logger.info(f"Verify URL: {verify_url}")
        logger.info("============================")
        # Simulate SMTP2GO EmailDeliveryResult

        class MockResult:
            success = True
            error_message = None

        return MockResult()

    async def send_password_reset_email(
        self, to_email: str, reset_url: str, user_name: Optional[str] = None
    ) -> Any:
        logger.info("=== CONSOLE NOTIFICATION ===")
        logger.info(f"To: {to_email}")
        logger.info(f"Password Reset URL: {reset_url}")
        logger.info("============================")

        class MockResult:
            success = True
            error_message = None

        return MockResult()


class SMTPNotificationManager(NotificationManager):
    """Notification manager for production that uses SMTP2GO"""

    async def send_otp_email(
        self,
        to_email: str,
        otp: str,
        verify_url: Optional[str] = None,
        user_name: Optional[str] = None,
    ) -> Any:
        smtp_service = await get_smtp2go_email_service()
        return await smtp_service.send_otp_email(
            to_email=to_email, otp=otp, verify_url=verify_url, user_name=user_name
        )

    async def send_password_reset_email(
        self, to_email: str, reset_url: str, user_name: Optional[str] = None
    ) -> Any:
        smtp_service = await get_smtp2go_email_service()
        return await smtp_service.send_password_reset_email(
            to_email=to_email, reset_url=reset_url, user_name=user_name
        )


# Global instances


console_notification_manager = ConsoleNotificationManager()

smtp_notification_manager = SMTPNotificationManager()


def get_notification_manager(env: str = "prod") -> NotificationManager:
    """Factory to get the appropriate notification manager based on environment"""
    if env == "dev" or env == "test":
        return console_notification_manager
    return smtp_notification_manager


# ===========================================================================
# Org-scoped notification feed (U0.1 discharged by F8.2)
# ===========================================================================
#
# U0.1 (EVOLUTION-PLAN, priority P0-2) recorded a CROSS-TENANT NOTIFICATION LEAK:
# the bell read narrowed by ``user_id`` alone. That is safe for a user who belongs
# to exactly one organisation and useless as a defence for one who belongs to
# several - the same person id in two tenants would surface both inboxes, and any
# future shared/service account would surface everything.
#
# The fix belongs HERE, next to the notification abstraction, rather than being
# re-implemented per caller: one function composes the scope, every feed consults
# it. Composition rules:
#
#   * the OWNER predicate is unconditional - a bell is personal;
#   * the ORG predicate is added whenever the caller's organisation is KNOWN, and
#     that knowledge comes only from a VERIFIED source (JWT claim or app-DB
#     membership, published by ``middleware/org_context`` onto
#     ``request.state.org_id``). Never from a query parameter or a header;
#   * when the org is genuinely unknown the function says so (``scoped is False``)
#     instead of silently widening: callers log it, and the engine-level backstop
#     (ROW LEVEL SECURITY, migration 043) returns zero rows for a session with no
#     ``app.current_org_id`` anyway. Defence in depth, with the weaker layer
#     labelled as such rather than mistaken for the stronger one.


class FeedScope(NamedTuple):
    """Composed predicate for one notification feed query."""

    #: SQL fragment suitable for a ``WHERE`` clause (no leading keyword).
    clause: str
    #: Bind parameters referenced by :attr:`clause`.
    params: Dict[str, Any]
    #: False when no organisation could be verified - callers should log.
    scoped: bool


def feed_scope(user_id: Any, org_id: Optional[Any] = None) -> FeedScope:
    """Build the ``WHERE`` fragment confining a notification feed to one owner.

    >>> feed_scope("u1", "11111111-1111-1111-1111-111111111111").clause
    'user_id = %(user_id)s AND org_id = %(org_id)s'

    Binding names mirror the COLUMN names (``user_id`` / ``org_id``) rather than a
    prefixed private vocabulary: every adapter in this platform - including the
    dict-based test doubles - matches on the column-named placeholders, and a
    fragment that renames them would silently stop being understood.
    """
    if not user_id:
        raise ValueError("feed_scope requires a user_id - an ownerless feed is a leak")
    clause = "user_id = %(user_id)s"
    params: Dict[str, Any] = {"user_id": str(user_id)}
    if org_id:
        clause += " AND org_id = %(org_id)s"
        params["org_id"] = str(org_id)
        return FeedScope(clause=clause, params=params, scoped=True)
    return FeedScope(clause=clause, params=params, scoped=False)
