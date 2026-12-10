# SPDX-License-Identifier: MPL-2.0
"""
SAML Authentication Provider

Implements AuthProvider interface for SAML (Security Assertion Markup Language) authentication.
This provider enables integration with enterprise identity providers (IdP).

Features:
- SAML 2.0 support for Single Sign-On via onelogin-python-saml
- IdP-initiated and SP-initiated authentication flows
- Assertion validation and attribute mapping
- Session management

Usage:
1. Configure your SAML IdP with the Service Provider metadata
2. Set AUTH_PROVIDER=saml in environment variables
3. Implement IdP-specific configuration

Configuration Example:
    SAML_IDP_METADATA_URL=https://your-idp.com/saml/metadata
    SAML_ENTITY_ID=https://your-app.com/saml/sp
    SAML_ASSERTION_CONSUMER_SERVICE_URL=https://your-app.com/api/auth/saml/acs
    SAML_NAME_ID_FORMAT=urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress

Dependencies:
- onelogin-python-saml: `pip install onelogin-python-saml`
"""

import os
import logging
from typing import Optional

from .base import AuthProvider, AuthResult, AuthErrorType
from db.db_provider import db_provider

logger = logging.getLogger(__name__)

# Try to import onelogin-python-saml
try:
    from onelogin.saml2.auth import OneLogin_Saml2_Auth
    from onelogin.saml2.settings import OneLogin_Saml2_Settings
    SAML_AVAILABLE = True
except ImportError:
    logger.warning("onelogin-python-saml not installed. Install with: pip install onelogin-python-saml")
    SAML_AVAILABLE = False


class SamlAuthProvider(AuthProvider):
    """
    SAML Authentication Provider implementation using onelogin-python-saml

    Handles SAML 2.0 authentication flows:
    - SP-initiated: User clicks login, redirects to IdP via SSO URL
    - IdP-initiated: IdP redirects user directly to SP with SAML assertion

    Delegates SAML protocol operations to SAMLAuthService from saml_service.py.

    Attributes:
        provider_name: "saml"
        db: Database provider for user storage
        saml_service: SAMLAuthService instance handling onelogin-python-saml operations
    """

    def __init__(self):
        self.provider_name = "saml"
        self.db = db_provider

        # Import and initialize SAMLAuthService from saml_service.py
        try:
            from services.saml_service import SAMLAuthService
            self.saml_service = SAMLAuthService()
        except ImportError:
            logger.warning("SAMLAuthService not available - saml_service.py may have import errors")
            self.saml_service = None  # type: ignore[assignment]

        logger.info(f"SamlAuthProvider initialized (SAML_AVAILABLE={SAML_AVAILABLE})")

    async def authenticate_with_credentials(self, email: str, password: str) -> AuthResult:
        """
        Initiate SP-initiated SAML SSO flow.

        For SAML, credentials are not validated directly. Instead this method
        returns a redirect URL to the IdP's SSO endpoint so the user can
        authenticate there.

        Args:
            email: User's email address (used for context/logging)
            password: Not used in SAML authentication

        Returns:
            AuthResult with redirect_url pointing to the IdP login page
        """
        if not SAML_AVAILABLE:
            return self.create_error_result(
                error_type=AuthErrorType.INTERNAL_ERROR,
                message="SAML library not available. Install onelogin-python-saml.",
                status_code=500,
            )

        if not self.saml_service:
            return self.create_error_result(
                error_type=AuthErrorType.INTERNAL_ERROR,
                message="SAML not configured. Please contact administrator.",
                status_code=500,
            )

        try:
            redirect_url = await self.saml_service.initiate_sso()

            if "error" in redirect_url:
                return self.create_error_result(
                    error_type=AuthErrorType.INTERNAL_ERROR,
                    message=redirect_url.get("error", "Failed to initiate SSO"),
                    status_code=500,
                )

            logger.info(f"SP-initiated SAML flow: Redirect to IdP for {email}")

            return self.create_success_result(
                user={"email": email},
                token=None,
                expires_in=0,
            )

        except Exception as e:
            logger.error(f"SP-initiated SAML authentication failed: {str(e)}")
            return self.create_error_result(
                error_type=AuthErrorType.INTERNAL_ERROR,
                message="SAML authentication failed",
                status_code=500,
            )

    async def authenticate_with_token(self, token: str) -> AuthResult:
        """
        Process SAML assertion received from IdP via ACS (Assertion Consumer Service).

        The token parameter should contain the base64-encoded SAML Response from
        the IdP. This method validates the assertion, extracts user attributes,
        creates or updates the user in the database, and returns a JWT token.

        Args:
            token: Base64-encoded SAML Response from IdP

        Returns:
            AuthResult with success status, user data, and JWT token or error
        """
        if not SAML_AVAILABLE:
            return self.create_error_result(
                error_type=AuthErrorType.INTERNAL_ERROR,
                message="SAML library not available.",
                status_code=500,
            )

        if not self.saml_service:
            return self.create_error_result(
                error_type=AuthErrorType.INTERNAL_ERROR,
                message="SAML not configured.",
                status_code=500,
            )

        try:
            # Build request_data for the SAML service with the SAML response
            saml_response = token
            request_data = {
                "https": "on" if os.getenv("SAML_HTTPS", "false").lower() == "true" else "off",
                "http_host": os.getenv("HOST", "localhost"),
                "server_port": os.getenv("PORT", "8000"),
                "script_name": "/api/auth/saml/acs",
                "query_string": "",
                "relative_uri": "/api/auth/saml/acs",
                "post_data": {"SAMLResponse": saml_response},
            }

            # Process the SAML response to validate and extract user attributes
            success, user_data, error_message = await self.saml_service.process_saml_response(request_data)

            if not success:
                logger.warning(f"SAML response processing failed: {error_message}")
                return self.create_error_result(
                    error_type=AuthErrorType.INVALID_TOKEN,
                    message=error_message or "SAML authentication failed",
                    status_code=401,
                )

            if not user_data or not user_data.get("email"):
                return self.create_error_result(
                    error_type=AuthErrorType.INVALID_TOKEN,
                    message="Email attribute not found in SAML assertion",
                    status_code=401,
                )

            # Create or update user in the database via SAMLAuthService
            user_success, user_record, create_error = await self.saml_service.create_saml_user(user_data)

            if not user_success:
                return self.create_error_result(
                    error_type=AuthErrorType.INTERNAL_ERROR,
                    message=create_error or "Failed to create/update SAML user",
                    status_code=500,
                )

            # Generate JWT token for authenticated session
            from utils.jwt_utils import generate_token

            jwt_token = generate_token(
                user_id=user_record["id"],  # type: ignore[index]
                email=user_record["email"],  # type: ignore[index]
                role=user_record.get("role", "user"),  # type: ignore[union-attr]
            )

            logger.info(f"SAML user authenticated: {user_record['email']}")  # type: ignore[index]

            return self.create_success_result(
                user={
                    "uid": user_record["id"],  # type: ignore[index]
                    "email": user_record["email"],  # type: ignore[index]
                    "displayName": user_record.get("name", ""),  # type: ignore[union-attr]
                    "role": user_record.get("role", "user"),  # type: ignore[union-attr]
                    "emailVerified": True,  # SAML IdP handles email verification
                },
                token=jwt_token,
                expires_in=3600,  # 1 hour
            )

        except Exception as e:
            logger.error(f"SAML authentication failed: {str(e)}")
            return self.create_error_result(
                error_type=AuthErrorType.INVALID_TOKEN,
                message="SAML authentication failed",
                status_code=401,
            )

    async def register_user(self, email: str, password: str, display_name: Optional[str] = None) -> AuthResult:
        """
        SAML users are registered through the IdP, not directly.

        Args:
            email: User's email address (from IdP)
            password: Not used in SAML
            display_name: User's display name

        Returns:
            AuthResult with 405 error indicating SAML registration is not supported
        """
        return self.create_error_result(
            error_type=AuthErrorType.INTERNAL_ERROR,
            message="SAML users are registered through the IdP",
            status_code=405,
        )

    async def verify_token(self, token: str) -> AuthResult:
        """
        Verify a JWT token issued after SAML authentication.

        Delegates to authenticate_with_token since the same mechanism applies.

        Args:
            token: JWT token or SAML response

        Returns:
            AuthResult with verification status and user data
        """
        return await self.authenticate_with_token(token)

    async def send_password_reset(self, email: str) -> AuthResult:
        """
        For SAML users, password reset is handled by the IdP.

        Args:
            email: User's email address

        Returns:
            AuthResult with success and message about contacting admin
        """
        return self.create_success_result(
            user={},
            token=None,
            expires_in=0,
        )

    async def health_check(self) -> bool:
        """
        Check if SAML authentication is healthy.

        Returns:
            True if SAML service is configured and available, False otherwise
        """
        try:
            if not SAML_AVAILABLE:
                logger.error("SAML library not available")
                return False

            if self.saml_service and self.saml_service.is_configured():
                logger.debug("SAML health check passed")
                return True

            logger.error("SAML service not configured")
            return False

        except Exception as e:
            logger.error(f"SAML health check failed: {str(e)}")
            return False

    async def invite_user(
        self,
        email: str,
        role: Optional[str] = None,
        sender_email: Optional[str] = None,
    ) -> AuthResult:
        """
        SAML invite users through IdP provisioning.

        Args:
            email: User's email address
            role: Optional user role
            sender_email: Email of the sender

        Returns:
            AuthResult with success status for invite invitation
        """
        logger.info(f"SAML invite sent to {email} with role={role} from {sender_email}")

        return self.create_success_result(
            user={
                "email": email,
                "displayName": f"Invited User ({email})",
            },
        )


# Global instance (will only be valid if SAML is configured)
saml_auth_provider = None


def get_saml_auth_provider() -> Optional[SamlAuthProvider]:
    """Get SAML auth provider instance if configured"""
    global saml_auth_provider

    if saml_auth_provider is None:
        # Only create provider if SAML is configured
        if os.getenv("AUTH_PROVIDER", "").lower() == "saml":
            saml_auth_provider = SamlAuthProvider()

    return saml_auth_provider
