# SPDX-License-Identifier: MPL-2.0
"""

Email Service for Iacgenie AI

Handles transactional email sending with templates and delivery tracking

Features:

- Pluggable REST transports: SendGrid (historic) and SMTP2GO (F8.5), selected
  by EMAIL_PROVIDER (auto|sendgrid|smtp2go); log-only "would send" degradation
  when no provider key is configured

- HTML email templates using Jinja2

- Retry logic with exponential backoff

- Delivery status tracking in database

"""

import logging
import os
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)

# Try to import SendGrid

try:
    from sendgrid import SendGridAPIClient
    from sendgrid.helpers.mail import (
        From,
        HTMLContent,
        Mail,
        MailSettings,
        PlainTextContent,
        SandBoxMode,
        Subject,
        To,
    )

    SENDGRID_AVAILABLE = True
except ImportError:
    logger.warning("SendGrid not installed. Install with: pip install sendgrid")
    SENDGRID_AVAILABLE = False
try:
    import httpx

    HTTPX_AVAILABLE = True
except ImportError:
    logger.warning("httpx not installed. Install with: pip install httpx")
    HTTPX_AVAILABLE = False
try:
    from jinja2 import Template
except ImportError:
    logger.warning("Jinja2 not installed. Install with: pip install jinja2")
    _Template: Any = None  # type: ignore[misc,assignment,no-redef]
    Template: Any = None  # type: ignore[misc,assignment,no-redef]


@dataclass
class EmailDeliveryResult:
    """Result of email delivery attempt"""

    success: bool
    message_id: str | None = None
    error_message: str | None = None
    status_code: int = 0
    timestamp: datetime = field(default_factory=datetime.utcnow)
    retry_count: int = 0


class EmailService:
    """
    Email service for transactional emails (SendGrid or SMTP2GO REST transport)
    Features:
    - Provider selector (EMAIL_PROVIDER=auto|sendgrid|smtp2go, F8.5)
    - HTML email templates
    - Retry logic (max 3 retries with exponential backoff)
    - Sandboxing for development
    - Delivery tracking
    - Log-only degradation when no provider key is configured (never raises
      into callers just because mail is unconfigured)
    """

    def __init__(self) -> None:
        from config.email import get_email_settings

        email_cfg = get_email_settings()
        self.api_key = os.getenv("SENDGRID_API_KEY", "") or email_cfg.SENDGRID_API_KEY
        self.from_email = os.getenv("EMAIL_FROM_ADDRESS", "noreply@iacgenie.ai")
        # F8.5: SMTP2GO REST transport (alongside - never replacing - SendGrid).
        self.provider_selector = (
            os.getenv("EMAIL_PROVIDER", "") or email_cfg.EMAIL_PROVIDER or "auto"
        ).strip().lower()
        self.smtp2go_api_key = (
            os.getenv("SMTP2GO_API_KEY", "") or email_cfg.SMTP2GO_API_KEY or ""
        ).strip()
        self.smtp2go_endpoint = (
            (os.getenv("SMTP2GO_API_BASE_URL", "") or email_cfg.SMTP2GO_API_BASE_URL)
            .rstrip("/")
            + "/email/send"
        )
        self.is_sandbox = os.getenv("SENDGRID_SANDBOX", "false").lower() == "true"
        self.max_retries = int(os.getenv("EMAIL_MAX_RETRIES", "3"))
        self.base_retry_delay = float(os.getenv("EMAIL_RETRY_DELAY", "1.0"))
        self._client: SendGridAPIClient | None = None
        if SENDGRID_AVAILABLE and self.api_key:
            try:
                self._client = SendGridAPIClient(self.api_key)
                logger.info(f"SendGrid initialized (sandbox={self.is_sandbox})")
            except Exception as e:  # noqa: BLE001 - init degrades quiet
                logger.error(f"Failed to initialize SendGrid: {e}")
        # Email templates (will be loaded from files or fallback to inline)
        self._templates: dict[str, str] = {}
        self._load_templates()

    def _load_templates(self) -> None:
        """Load email templates from environment or use inline defaults"""
        # Check for template file paths
        self.verification_template_path = os.getenv(
            "EMAIL_VERIFICATION_TEMPLATE_PATH",
            "backend/templates/verification_email.html",
        )
        self.password_reset_template_path = os.getenv(
            "EMAIL_PASSWORD_RESET_TEMPLATE_PATH",
            "backend/templates/password_reset_email.html",
        )
        self.invitation_template_path = os.getenv(
            "EMAIL_INVITATION_TEMPLATE_PATH", "backend/templates/invitation_email.html"
        )
        # Inline templates as fallback
        ver_t = (
            "<!DOCTYPE html>\n"
            "<html>\n"
            "<head>\n"
            '    <meta charset="UTF-8">\n'
            "    <title>Verify Your Email - Iacgenie AI</title>\n"
            "</head>\n"
            '<body style="font-family: Arial, sans-serif; '
            "line-height: 1.6; color: #333; "
            "max-width: 600px; margin: 0 auto; "
            'padding: 20px;">\n'
            '    <div style="background: '
            "linear-gradient(135deg, #f6d365 0%, "
            "#fda085 100%); padding: 30px; "
            "text-align: center; "
            'border-radius: 10px 10px 0 0;">\n'
            '        <h1 style="color: white; margin: 0;">'
            "Iacgenie AI</h1>\n"
            '        <p style="color: white; margin: 5px 0 0;">'
            "Infrastructure as Code Generation Platform</p>\n"
            "    </div>\n"
            '    <div style="background: #f9f9f9; padding: 30px; '
            'border-radius: 0 0 10px 10px;">\n'
            "        <h2>Verify Your Email Address</h2>\n"
            "        <p>Hello {{ user_name or 'there' }},</p>\n"
            "        <p>Thank you for signing up with "
            "Iacgenie AI! Please verify your email address "
            "to complete your registration and get started "
            "with our platform.</p>\n"
            '        <div style="text-align: center; '
            'margin: 30px 0;">\n'
            '            <a href="{{ verification_url }}" '
            'style="background: linear-gradient(135deg, '
            "#f6d365 0%, #fda085 100%); color: white; "
            "padding: 15px 30px; text-decoration: none; "
            'border-radius: 5px; font-weight: bold;">'
            "Verify Email Address</a>\n"
            "        </div>\n"
            '        <p style="font-size: 14px; color: #666;">'
            "Or copy and paste this link into your browser:</p>\n"
            '        <p style="font-size: 12px; color: #999; '
            'word-break: break-all;">'
            "{{ verification_url }}</p>\n"
            '        <hr style="border: none; '
            'border-top: 1px solid #ddd; margin: 30px 0;">\n'
            '        <p style="font-size: 12px; color: #999;">\n'
            "            If you didn't create an account with "
            "Iacgenie AI, please ignore this email.<br>\n"
            "            This verification link will expire "
            "in 24 hours.\n"
            "        </p>\n"
            "    </div>\n"
            '    <div style="text-align: center; padding: 20px; '
            'color: #999;">\n'
            "        <p>Iacgenie AI - Making Infrastructure "
            "Code Easy</p>\n"
            "    </div>\n"
            "</body>\n"
            "</html>\n"
        )
        pwd_t = (
            "<!DOCTYPE html>\n"
            "<html>\n"
            "<head>\n"
            '    <meta charset="UTF-8">\n'
            "    <title>Reset Your Password - Iacgenie AI</title>\n"
            "</head>\n"
            '<body style="font-family: Arial, sans-serif; '
            "line-height: 1.6; color: #333; "
            "max-width: 600px; margin: 0 auto; "
            'padding: 20px;">\n'
            '    <div style="background: '
            "linear-gradient(135deg, #f6d365 0%, "
            "#fda085 100%); padding: 30px; "
            "text-align: center; "
            'border-radius: 10px 10px 0 0;">\n'
            '        <h1 style="color: white; margin: 0;">'
            "Iacgenie AI</h1>\n"
            '        <p style="color: white; margin: 5px 0 0;">'
            "Infrastructure as Code Generation Platform</p>\n"
            "    </div>\n"
            '    <div style="background: #f9f9f9; padding: 30px; '
            'border-radius: 0 0 10px 10px;">\n'
            "        <h2>Reset Your Password</h2>\n"
            "        <p>Hello {{ user_name or 'there' }},</p>\n"
            "        <p>We received a request to reset your "
            "password for your Iacgenie AI account.</p>\n"
            '        <div style="text-align: center; '
            'margin: 30px 0;">\n'
            '            <a href="{{ reset_url }}" '
            'style="background: linear-gradient(135deg, '
            "#f6d365 0%, #fda085 100%); color: white; "
            "padding: 15px 30px; text-decoration: none; "
            'border-radius: 5px; font-weight: bold;">'
            "Reset Password</a>\n"
            "        </div>\n"
            '        <p style="font-size: 14px; color: #666;">'
            "Or copy and paste this link into your browser:</p>\n"
            '        <p style="font-size: 12px; color: #999; '
            'word-break: break-all;">{{ reset_url }}</p>\n'
            '        <div style="background: #fff3cd; padding: '
            '15px; border-radius: 5px; margin-top: 20px;">\n'
            '            <p style="color: #856404; margin: 0;">'
            "This link will expire in 2 hours.</p>\n"
            "        </div>\n"
            '        <hr style="border: none; '
            'border-top: 1px solid #ddd; margin: 30px 0;">\n'
            '        <p style="font-size: 12px; color: #999;">\n'
            "            If you didn't request a password reset, "
            "please ignore this email.<br>\n"
            "            Your current password will remain "
            "unchanged.\n"
            "        </p>\n"
            "    </div>\n"
            '    <div style="text-align: center; padding: 20px; '
            'color: #999;">\n'
            "        <p>Iacgenie AI - Making Infrastructure "
            "Code Easy</p>\n"
            "    </div>\n"
            "</body>\n"
            "</html>\n"
        )
        inv_t = (
            "<!DOCTYPE html>\n"
            "<html>\n"
            "<head>\n"
            '    <meta charset="UTF-8">\n'
            "    <title>You've Been Invited - Iacgenie AI</title>\n"
            "</head>\n"
            '<body style="font-family: Arial, sans-serif; '
            "line-height: 1.6; color: #333; "
            "max-width: 600px; margin: 0 auto; "
            'padding: 20px;">\n'
            '    <div style="background: '
            "linear-gradient(135deg, #f6d365 0%, "
            "#fda085 100%); padding: 30px; "
            "text-align: center; "
            'border-radius: 10px 10px 0 0;">\n'
            '        <h1 style="color: white; margin: 0;">'
            "Iacgenie AI</h1>\n"
            '        <p style="color: white; margin: 5px 0 0;">'
            "Infrastructure as Code Generation Platform</p>\n"
            "    </div>\n"
            '    <div style="background: #f9f9f9; padding: 30px; '
            'border-radius: 0 0 10px 10px;">\n'
            "        <h2>You've Been Invited to Join "
            "Iacgenie AI</h2>\n"
            "        <p>Hello {{ user_name or 'there' }},</p>\n"
            "        <p><strong>{{ inviter_name }}</strong> "
            "has invited you to join their Iacgenie AI "
            "team with <strong>{{ role }}</strong> access.</p>\n"
            '        <div style="text-align: center; '
            'margin: 30px 0;">\n'
            '            <a href="{{ invitation_url }}" '
            'style="background: linear-gradient(135deg, '
            "#f6d365 0%, #fda085 100%); color: white; "
            "padding: 15px 30px; text-decoration: none; "
            'border-radius: 5px; font-weight: bold;">'
            "Join Team</a>\n"
            "        </div>\n"
            '        <p style="font-size: 14px; color: #666;">'
            "Or copy and paste this link into your browser:</p>\n"
            '        <p style="font-size: 12px; color: #999; '
            'word-break: break-all;">'
            "{{ invitation_url }}</p>\n"
            '        <div style="background: #d1ecf1; padding: '
            '15px; border-radius: 5px; margin-top: 20px;">\n'
            '            <p style="color: #0c5460; margin: 0;">'
            "Create your Iacgenie AI account to complete your "
            "invitation.</p>\n"
            "        </div>\n"
            '        <hr style="border: none; '
            'border-top: 1px solid #ddd; margin: 30px 0;">\n'
            '        <p style="font-size: 12px; color: #999;">\n'
            "            This invitation will expire in 7 days.<br>\n"
            "            If you didn't expect to receive this "
            "invitation, please ignore this email.\n"
            "        </p>\n"
            "    </div>\n"
            '    <div style="text-align: center; padding: 20px; '
            'color: #999;">\n'
            "        <p>Iacgenie AI - Making Infrastructure "
            "Code Easy</p>\n"
            "    </div>\n"
            "</body>\n"
            "</html>\n"
        )
        self._inline_templates = {
            "verification": ver_t,
            "password_reset": pwd_t,
            "invitation": inv_t,
        }

    def _get_template(self, template_name: str) -> str:
        """Get email template content"""
        if template_name in self._templates:
            return self._templates[template_name]
        # Try to load from file first
        template_path = None
        if template_name == "verification":
            template_path = self.verification_template_path
        elif template_name == "password_reset":
            template_path = self.password_reset_template_path
        elif template_name == "invitation":
            template_path = self.invitation_template_path
        if template_path:
            try:
                with open(template_path, "r") as f:
                    content = f.read()
                    self._templates[template_name] = content
                    return content
            except FileNotFoundError:
                logger.warning(
                    f"Template file not found: {template_path}. Using inline template."
                )
            except Exception as e:  # noqa: BLE001 - inline fallback
                logger.error(f"Failed to load template {template_path}: {e}")
        # Return inline template
        return self._inline_templates.get(template_name, "")

    def _render_template(self, template_name: str, context: dict[str, Any]) -> str:
        """Render email template with context"""
        if Template is None:
            logger.error("Jinja2 is not installed")
            return "Please install Jinja2: pip install jinja2"
        template_content = self._get_template(template_name)
        template = Template(template_content)
        # nosemgrep: python.flask.security.xss.audit.direct-use-of-jinja2.direct-use-of-jinja2
        return template.render(**context)

    def active_provider(self) -> str | None:
        """Which transport would run RIGHT NOW (``None`` = log-only mode).

        ``EMAIL_PROVIDER`` forces a choice; ``auto`` (default) keeps the
        historic precedence - SendGrid when usable, then SMTP2GO - so existing
        deployments see no behaviour change. A forced provider without its key
        degrades to log-only instead of raising (F8.5 contract: issuing an
        invitation must never 500 because mail is unconfigured).
        """
        selector = (self.provider_selector or "auto").strip().lower()
        if selector == "sendgrid":
            return "sendgrid" if self.api_key else None
        if selector == "smtp2go":
            return "smtp2go" if self.smtp2go_api_key else None
        # auto: SendGrid first (historic behaviour), then SMTP2GO.
        if self.api_key and SENDGRID_AVAILABLE and self._client:
            return "sendgrid"
        if self.smtp2go_api_key and HTTPX_AVAILABLE:
            return "smtp2go"
        return None

    async def _send_email_direct(
        self, to_email: str, subject: str, html_content: str
    ) -> EmailDeliveryResult:
        """Dispatch to the active transport (F8.5: SendGrid OR SMTP2GO)."""
        provider = self.active_provider()
        if provider == "smtp2go":
            return await self._send_email_via_smtp2go(to_email, subject, html_content)
        return await self._send_email_via_sendgrid(to_email, subject, html_content)

    async def _send_email_via_smtp2go(
        self, to_email: str, subject: str, html_content: str
    ) -> EmailDeliveryResult:
        """Deliver via the SMTP2GO v3 REST endpoint (F8.5).

        ``POST https://api.smtp2go.com/v3/email/send`` authenticated with the
        ``X-Smtp2go-Api-Key`` header (credentials per
        infra/docs/INFRA-CICD-PLAN.md - OpenBao-managed, never logged). The
        API answers 200 with ``{"data": {"message_id": ...}}`` on success.
        """
        if not HTTPX_AVAILABLE:
            return EmailDeliveryResult(
                success=False, error_message="httpx not installed"
            )
        if not self.smtp2go_api_key:
            return EmailDeliveryResult(
                success=False, error_message="SMTP2GO API key not configured"
            )
        payload = {
            "sender": self.from_email,
            "to": [to_email],
            "subject": subject,
            "html_body": html_content,
            "text_body": self._strip_html(html_content),
        }
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.post(
                    self.smtp2go_endpoint,
                    json=payload,
                    headers={
                        "Content-Type": "application/json",
                        "X-Smtp2go-Api-Key": self.smtp2go_api_key,
                    },
                )
            body: dict[str, Any] = {}
            try:
                parsed = response.json()
                if isinstance(parsed, dict):
                    body = parsed
            except ValueError:
                body = {}
            data = body.get("data")
            if not isinstance(data, dict):
                data = {}
            message_id = data.get("message_id")
            succeeded = response.status_code == 200 and bool(
                message_id or body.get("success", False)
            )
            if succeeded:
                error_message: str | None = None
            else:
                error_message = (
                    body.get("errors")
                    or body.get("error")
                    or f"HTTP {response.status_code}"
                )
            return EmailDeliveryResult(
                success=succeeded,
                message_id=message_id,
                error_message=error_message,
                status_code=response.status_code,
            )
        except Exception as e:  # noqa: BLE001 - fault => result
            logger.error(f"Failed to send email via SMTP2GO: {e}")
            return EmailDeliveryResult(success=False, error_message=str(e))

    async def _send_email_via_sendgrid(
        self, to_email: str, subject: str, html_content: str
    ) -> EmailDeliveryResult:
        """Send email directly via SendGrid API"""
        if not self._client:
            logger.error("SendGrid client not initialized")
            return EmailDeliveryResult(
                success=False, error_message="SendGrid API key not configured"
            )
        try:
            message = Mail(
                from_email=From(self.from_email),
                to_emails=To(to_email),
                subject=Subject(subject),
                plain_text_content=PlainTextContent(self._strip_html(html_content)),
                html_content=HTMLContent(html_content),
            )
            # Enable sandbox mode for testing
            if self.is_sandbox:
                message.mail_settings = MailSettings(
                    sandbox_mode=SandBoxMode(enable=True)
                )
            response = self._client.send(message)
            return EmailDeliveryResult(
                success=response.status_code == 202,
                message_id=response.headers.get("x-message-id"),
                status_code=response.status_code,
            )
        except Exception as e:  # noqa: BLE001 - SDK fault => result
            logger.error(f"Failed to send email: {e}")
            return EmailDeliveryResult(success=False, error_message=str(e))

    def _strip_html(self, html: str) -> str:
        """Strip HTML tags from content for plain text version"""
        import re

        clean = re.compile("<.*?>")
        return re.sub(clean, "", html)

    async def send_verification_email(
        self, to_email: str, verification_url: str, user_name: str | None = None
    ) -> EmailDeliveryResult:
        """Send email verification link"""
        if self.active_provider() is None:
            logger.warning(
                f"No email provider configured. "
                f"Would send verification to {to_email}"
            )
            return EmailDeliveryResult(
                success=True,
                error_message="Email service not configured (sandbox mode)",
            )
        subject = "Verify Your Email - Iacgenie AI"
        html_content = self._render_template(
            "verification",
            {"user_name": user_name, "verification_url": verification_url},
        )
        return await self._send_email_with_retry(to_email, subject, html_content)

    async def send_password_reset_email(
        self, to_email: str, reset_url: str, user_name: str | None = None
    ) -> EmailDeliveryResult:
        """Send password reset link"""
        if self.active_provider() is None:
            logger.warning(
                f"No email provider configured. Would send reset email to {to_email}"
            )
            return EmailDeliveryResult(
                success=True,
                error_message="Email service not configured (sandbox mode)",
            )
        subject = "Reset Your Password - Iacgenie AI"
        html_content = self._render_template(
            "password_reset", {"user_name": user_name, "reset_url": reset_url}
        )
        return await self._send_email_with_retry(to_email, subject, html_content)

    async def send_invitation_email(
        self,
        to_email: str,
        invitation_url: str,
        user_name: str | None = None,
        inviter_name: str | None = None,
        role: str = "user",
    ) -> EmailDeliveryResult:
        """Send team invitation email"""
        if self.active_provider() is None:
            logger.warning(
                f"No email provider configured. Would send invitation to {to_email}"
            )
            return EmailDeliveryResult(
                success=True,
                error_message="Email service not configured (sandbox mode)",
            )
        subject = "You've Been Invited to Iacgenie AI"
        html_content = self._render_template(
            "invitation",
            {
                "user_name": user_name,
                "inviter_name": inviter_name or "A team member",
                "invitation_url": invitation_url,
                "role": role,
            },
        )
        return await self._send_email_with_retry(to_email, subject, html_content)

    async def _send_email_with_retry(
        self, to_email: str, subject: str, html_content: str
    ) -> EmailDeliveryResult:
        """Send email with retry logic"""
        last_result = None
        for attempt in range(self.max_retries + 1):
            result = await self._send_email_direct(to_email, subject, html_content)
            if result.success:
                logger.info(f"Email sent successfully to {to_email}")
                return result
            last_result = result
            logger.warning(
                f"Email attempt {attempt + 1} failed: {result.error_message}"
            )
            if attempt < self.max_retries:
                delay = self.base_retry_delay * (2**attempt)
                import asyncio

                logger.info(f"Retrying in {delay} seconds...")
                await asyncio.sleep(delay)
        logger.error(f"All email delivery attempts failed for {to_email}")
        return last_result  # type: ignore

    async def send_email(
        self, to_email: str, subject: str, html_content: str
    ) -> EmailDeliveryResult:
        """Generic email sending method"""
        if self.active_provider() is None:
            logger.warning(f"No email provider configured. Would send to {to_email}")
            return EmailDeliveryResult(
                success=True, error_message="Email service not configured"
            )
        return await self._send_email_with_retry(to_email, subject, html_content)

    def is_configured(self) -> bool:
        """Check if a transport can actually deliver right now"""
        return self.active_provider() is not None

    def get_provider_name(self) -> str:
        """Get the email provider that would run (human spelling)"""
        provider = self.active_provider()
        if provider == "sendgrid":
            return "SendGrid"
        if provider == "smtp2go":
            return "SMTP2GO"
        return "Not Configured"


# Global instance


email_service = EmailService()


async def get_email_service() -> EmailService:
    """Get email service instance"""
    global email_service
    if not hasattr(email_service, "initialized"):
        email_service = EmailService()
    return email_service
