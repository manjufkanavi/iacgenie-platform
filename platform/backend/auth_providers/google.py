# SPDX-License-Identifier: MPL-2.0
"""
Google OAuth Authentication Provider

Implements AuthProvider interface for Google OAuth 2.0 authentication using ID tokens.
"""

import os
import logging
from typing import Optional

from .base import AuthProvider, AuthResult, AuthErrorType
from db.db_provider import db_provider
from utils.jwt_utils import generate_token

try:
    from google.oauth2 import id_token as google_id_token
    from google.auth.transport import requests as google_requests
    GOOGLE_AUTH_AVAILABLE = True
except ImportError:
    logging.getLogger("auth.google").warning(
        "google-auth not installed - Google OAuth will not function. "
        "Install with: pip install google-auth"
    )
    GOOGLE_AUTH_AVAILABLE = False

from config.logging import get_logger

logger = get_logger("auth.google")


class GoogleAuthProvider(AuthProvider):
    """Google OAuth Authentication Provider using ID token verification"""

    def __init__(self):
        self.provider_name = "google"
        self.db = db_provider

        # Google OAuth credentials from environment
        self.client_id = os.getenv("GOOGLE_CLIENT_ID", "")
        self.client_secret = os.getenv("GOOGLE_CLIENT_SECRET", "")

        if not self.client_id:
            logger.warning(
                "GOOGLE_CLIENT_ID is not set - Google OAuth will not work properly"
            )
        if not self.client_secret:
            logger.warning(
                "GOOGLE_CLIENT_SECRET is not set - Google OAuth will not work properly"
            )

        logger.info("GoogleAuthProvider initialized")

    async def authenticate_with_credentials(self, email: str, password: str) -> AuthResult:
        """
        Google OAuth is SP-initiated -- users authenticate via the Google sign-in button
        which redirects to Google's consent screen. Direct email/password authentication
        is not supported through this provider.

        Args:
            email: User's email address (unused)
            password: User's password (unused)

        Returns:
            AuthResult with error directing to OAuth authorize endpoint
        """
        return self.create_error_result(
            error_type=AuthErrorType.INVALID_CREDENTIALS,
            message="Google authentication requires OAuth flow. Please use the Google sign-in button.",
            status_code=405,
        )

    async def authenticate_with_token(self, token: str) -> AuthResult:
        """
        Authenticate user with a Google ID token.

        Verifies the Google OAuth2 ID token, extracts user info from the payload,
        and creates or looks up a local user record in the database.

        Args:
            token: Google ID token (JWT signed by Google)

        Returns:
            AuthResult with success status and user data or error
        """
        if not GOOGLE_AUTH_AVAILABLE:
            logger.error("google-auth library is not installed")
            return self.create_error_result(
                error_type=AuthErrorType.INTERNAL_ERROR,
                message="Google authentication service is not available",
                status_code=500,
            )

        try:
            # Verify the Google ID token
            idinfo = google_id_token.verify_oauth2_token(
                token, google_requests.Request(), self.client_id
            )

            # Extract user info from the verified token payload
            email = idinfo.get("email")
            if not email:
                logger.warning("Google ID token does not contain an email address")
                return self.create_error_result(
                    error_type=AuthErrorType.INVALID_TOKEN,
                    message="Google token does not contain email",
                    status_code=400,
                )

            email_verified = idinfo.get("email_verified", False)
            google_sub = idinfo.get("sub")  # Google's unique user ID
            display_name = idinfo.get("name", "")

            if not email_verified:
                logger.warning(f"Google user {email} has unverified email")

            # Look up or create user in the database
            user = await self.db.get_user_by_email(email)

            if not user:
                # Create a new user record
                import uuid

                user_id = str(uuid.uuid4())
                user_data = {
                    "id": user_id,
                    "email": email,
                    "name": display_name,
                    "role": "user",
                    "is_active": True,
                    "email_verified": email_verified,
                    "metadata": {
                        "provider": "google",
                        "provider_sub": google_sub,
                        "created_at": __import__("datetime").datetime.utcnow().isoformat(),
                    },
                }

                created_user_id = await self.db.create_user(user_data)
                if not created_user_id:
                    logger.error(f"Failed to create user from Google auth for email {email}")
                    return self.create_error_result(
                        error_type=AuthErrorType.INTERNAL_ERROR,
                        message="Failed to create user account",
                        status_code=500,
                    )

                # Fetch the newly created user
                user = await self.db.get_user(created_user_id)

            # Check if user is active
            if not user.get("is_active", True):  # type: ignore[union-attr]
                logger.warning(f"Google auth failed: User {user['id']} is not active")  # type: ignore[index]
                return self.create_error_result(
                    error_type=AuthErrorType.ACCOUNT_DISABLED,
                    message="Account is disabled",
                    status_code=403,
                )

            # Generate a local JWT session token
            try:
                jwt_token = generate_token(
                    user_id=user["id"],  # type: ignore[index]
                    email=email,
                    role=user.get("role", "user"),  # type: ignore[union-attr]
                )

                logger.info(f"User {user['id']} authenticated via Google OAuth")  # type: ignore[index]

                return self.create_success_result(
                    user={
                        "uid": user["id"],  # type: ignore[index]
                        "email": email,
                        "displayName": display_name or "",
                        "role": user.get("role", "user"),  # type: ignore[union-attr]
                        "emailVerified": email_verified,
                    },
                    token=jwt_token,
                    expires_in=3600,
                )

            except Exception as e:
                logger.error(f"Failed to generate JWT token for Google auth user: {str(e)}")
                return self.create_error_result(
                    error_type=AuthErrorType.INTERNAL_ERROR,
                    message="Failed to generate authentication token",
                    status_code=500,
                )

        except ValueError as e:
            logger.warning(f"Invalid Google ID token: {str(e)}")
            return self.create_error_result(
                error_type=AuthErrorType.INVALID_TOKEN,
                message="Invalid Google token",
                status_code=401,
            )
        except Exception as e:
            logger.error(f"Unexpected error during Google token authentication: {str(e)}")
            return self.create_error_result(
                error_type=AuthErrorType.INTERNAL_ERROR,
                message="Google authentication failed",
                status_code=500,
            )

    async def register_user(self, email: str, password: str, display_name: Optional[str] = None) -> AuthResult:
        """
        Google OAuth does not support direct registration with email/password.
        Users are created automatically during the OAuth flow via authenticate_with_token.

        Args:
            email: User's email address (unused)
            password: User's password (unused)
            display_name: Optional display name (unused)

        Returns:
            AuthResult with 405 Method Not Allowed error
        """
        return self.create_error_result(
            error_type=AuthErrorType.INVALID_CREDENTIALS,
            message="Google authentication does not support direct registration. Please use the Google sign-in button.",
            status_code=405,
        )

    async def verify_token(self, token: str) -> AuthResult:
        """
        Verify a Google ID token by delegating to authenticate_with_token.

        Args:
            token: Google ID token to verify

        Returns:
            AuthResult with verification status and user data or error
        """
        return await self.authenticate_with_token(token)

    async def send_password_reset(self, email: str) -> AuthResult:
        """
        Google OAuth users do not have passwords stored locally. Password resets
        are handled by Google directly through their account settings.

        Args:
            email: User's email address (unused)

        Returns:
            AuthResult with 405 Method Not Allowed error
        """
        return self.create_error_result(
            error_type=AuthErrorType.INVALID_CREDENTIALS,
            message="Google OAuth users manage passwords through Google. Please use Google's password reset flow.",
            status_code=405,
        )

    async def health_check(self) -> bool:
        """
        Check if Google OAuth provider is healthy.

        Returns:
            True if client_id and client_secret are configured, False otherwise
        """
        try:
            if not self.client_id or not self.client_secret:
                logger.error("Google OAuth health check failed: missing credentials")
                return False

            if not GOOGLE_AUTH_AVAILABLE:
                logger.error("Google OAuth health check failed: google-auth library not installed")
                return False

            logger.debug("Google authentication health check passed")
            return True

        except Exception as e:
            logger.error(f"Google authentication health check failed: {str(e)}")
            return False
