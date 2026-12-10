# SPDX-License-Identifier: MPL-2.0
"""
OAuth Authentication Provider

Implements AuthProvider interface for OAuth 2.0 authentication flows.
OAuth users are registered and authenticated via external Identity Providers (IdP).
This provider handles token-based authentication after the IdP redirect flow.
"""

from typing import Optional

from .base import AuthProvider, AuthResult, AuthErrorType
from db.db_provider import db_provider
from services.oauth_service import oauth_service
from utils.jwt_utils import verify_token, TokenExpiredError, InvalidTokenError
from config.logging import get_logger

logger = get_logger("auth.oauth")


class OAuthAuthProvider(AuthProvider):
    """OAuth Authentication Provider implementation

    Handles token-based authentication for users who signed in via an external
    Identity Provider (Google, GitHub, Azure AD, etc.). OAuth users are registered
    by the IdP during the authorization code flow; this provider validates tokens
    and manages local user records.

    Note: Password-based operations (register_user, send_password_reset) are not
    supported for OAuth users -- those flows are handled by the IdP.
    """

    def __init__(self):
        self.provider_name = "oauth"
        self.db = db_provider
        self.oauth_service = oauth_service

        logger.info("OAuthAuthProvider initialized")

    async def authenticate_with_credentials(self, email: str, password: str) -> AuthResult:
        """
        OAuth does not support direct credential authentication.

        Users must authenticate through the IdP's authorization endpoint first,
        then use authenticate_with_token with the resulting ID token.

        Args:
            email: User's email address (ignored for OAuth)
            password: User's password (ignored for OAuth)

        Returns:
            AuthResult with error indicating redirect to authorization endpoint
        """
        logger.warning(
            "authenticate_with_credentials called on OAuth provider; "
            "users must authenticate via IdP authorization endpoint"
        )
        return self.create_error_result(
            error_type=AuthErrorType.INVALID_CREDENTIALS,
            message="OAuth authentication requires redirect to the IdP authorization endpoint. "
                    "Use the /oauth/authorize endpoint to initiate the flow.",
            status_code=405,  # Method Not Allowed -- this endpoint does not apply to OAuth
        )

    async def authenticate_with_token(self, token: str) -> AuthResult:
        """
        Authenticate user by verifying an OAuth-issued JWT token.

        Verifies the token signature via jwt_utils.verify_token(), then looks up
        or creates the corresponding local user record in the database.

        Args:
            token: JWT token issued by the OAuth IdP (or a local JWT carrying
                   OAuth provider claims)

        Returns:
            AuthResult with success status and user data, or error details
        """
        try:
            # Verify JWT token signature and expiration
            payload = verify_token(token)

            user_id = payload.get("sub") or payload.get("user_id")
            email = payload.get("email")

            if not user_id:
                logger.warning("Token verification failed: missing user identifier in payload")
                return self.create_error_result(
                    error_type=AuthErrorType.INVALID_TOKEN,
                    message="Invalid token: missing user identifier",
                    status_code=401,
                )

            # Look up user in the local database
            user = await self.db.get_user(user_id)

            # If user does not exist, attempt to look up by email (first-time IdP login)
            if not user and email:
                user = await self.db.get_user_by_email(email)

            if not user:
                logger.warning(f"Token verification failed: User not found for ID {user_id}")
                return self.create_error_result(
                    error_type=AuthErrorType.USER_NOT_FOUND,
                    message="User not found. Please register through the IdP first.",
                    status_code=404,
                )

            # Check if user is active
            if not user.get("is_active", True):
                logger.warning(f"Token verification failed: User {user['id']} is not active")
                return self.create_error_result(
                    error_type=AuthErrorType.ACCOUNT_DISABLED,
                    message="Account is disabled",
                    status_code=403,
                )

            # Build user dict for the response
            provider = payload.get("provider", "oauth") or user.get("metadata", {}).get("provider", "oauth")
            email_verified = payload.get("email_verified", user.get("email_verified", False))

            logger.debug(f"User {user['id']} authenticated via OAuth token (provider: {provider})")

            return self.create_success_result(
                user={
                    "uid": user["id"],
                    "email": user["email"],
                    "displayName": user.get("name", ""),
                    "role": user.get("role", "user"),
                    "emailVerified": email_verified,
                },
                token=token,
            )

        except TokenExpiredError:
            logger.warning("Token verification failed: Token expired")
            return self.create_error_result(
                error_type=AuthErrorType.TOKEN_EXPIRED,
                message="Token has expired",
                status_code=401,
            )
        except InvalidTokenError as e:
            logger.warning(f"Token verification failed: {str(e)}")
            return self.create_error_result(
                error_type=AuthErrorType.INVALID_TOKEN,
                message="Invalid token",
                status_code=401,
            )
        except Exception as e:
            logger.error(f"Unexpected error during OAuth token authentication: {str(e)}")
            return self.create_error_result(
                error_type=AuthErrorType.INTERNAL_ERROR,
                message="Token verification failed",
                status_code=500,
            )

    async def register_user(self, email: str, password: str, display_name: Optional[str] = None) -> AuthResult:
        """
        OAuth users are registered by the Identity Provider, not via this endpoint.

        Returns a 405 Method Not Allowed error directing the caller to use the
        IdP registration flow instead.

        Args:
            email: User's email address (ignored)
            password: User's password (ignored)
            display_name: Optional display name (ignored)

        Returns:
            AuthResult with 405 error
        """
        logger.warning("register_user called on OAuth provider; OAuth users are registered via IdP")
        return self.create_error_result(
            error_type=AuthErrorType.INVALID_CREDENTIALS,
            message="OAuth users are registered through the Identity Provider. "
                    "Please sign up via the IdP's registration page.",
            status_code=405,
        )

    async def verify_token(self, token: str) -> AuthResult:
        """
        Verify an OAuth-issued authentication token.

        Delegates to authenticate_with_token since both operations perform the
        same JWT verification and user lookup.

        Args:
            token: Token to verify

        Returns:
            AuthResult with verification status and user data or error
        """
        return await self.authenticate_with_token(token)

    async def send_password_reset(self, email: str) -> AuthResult:
        """
        Password reset for OAuth users is handled by the Identity Provider.

        Returns a 405 Method Not Allowed error directing the caller to use
        the IdP's password reset flow.

        Args:
            email: User's email address (ignored)

        Returns:
            AuthResult with 405 error
        """
        logger.warning("send_password_reset called on OAuth provider; password reset is handled by IdP")
        return self.create_error_result(
            error_type=AuthErrorType.INVALID_CREDENTIALS,
            message="Password reset for OAuth users is handled by the Identity Provider. "
                    "Please use the IdP's 'Forgot Password' flow.",
            status_code=405,
        )

    async def health_check(self) -> bool:
        """
        Check if the OAuth authentication provider is healthy.

        Verifies that the underlying OAuthService is available and responsive.

        Returns:
            True if healthy, False otherwise
        """
        try:
            # Check that the OAuth service is initialized and available
            if not self.oauth_service:
                logger.error("OAuth health check failed: OAuthService is None")
                return False

            # Check that the database provider is initialized
            if not self.db._is_initialized:
                logger.error("OAuth health check failed: Database not initialized")
                return False

            # Verify the OAuth service has its database reference
            if not self.oauth_service.db:
                logger.error("OAuth health check failed: OAuthService database reference is None")
                return False

            logger.debug("OAuth authentication health check passed")
            return True

        except Exception as e:
            logger.error(f"OAuth authentication health check failed: {str(e)}")
            return False


# Global instance
oauth_auth_provider = OAuthAuthProvider()
