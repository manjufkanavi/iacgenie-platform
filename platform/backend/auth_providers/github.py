# SPDX-License-Identifier: MPL-2.0
"""
GitHub OAuth Authentication Provider

Implements AuthProvider interface for GitHub OAuth 2.0 authentication using the
authorization code flow to exchange an authorization code for an access token,
then fetching user info from the GitHub API.
"""

import os
import logging
from typing import Optional

from .base import AuthProvider, AuthResult, AuthErrorType
from db.db_provider import db_provider
from utils.jwt_utils import generate_token

try:
    import httpx
    HTTPX_AVAILABLE = True
except ImportError:
    logging.getLogger("auth.github").warning(
        "httpx not installed - GitHub OAuth will not function. "
        "Install with: pip install httpx"
    )
    HTTPX_AVAILABLE = False

from config.logging import get_logger

logger = get_logger("auth.github")


class GitHubAuthProvider(AuthProvider):
    """GitHub OAuth Authentication Provider using authorization code flow"""

    def __init__(self):
        self.provider_name = "github"
        self.db = db_provider

        # GitHub OAuth credentials from environment
        self.client_id = os.getenv("GITHUB_CLIENT_ID", "")
        self.client_secret = os.getenv("GITHUB_CLIENT_SECRET", "")

        if not self.client_id:
            logger.warning(
                "GITHUB_CLIENT_ID is not set - GitHub OAuth will not work properly"
            )
        if not self.client_secret:
            logger.warning(
                "GITHUB_CLIENT_SECRET is not set - GitHub OAuth will not work properly"
            )

        logger.info("GitHubAuthProvider initialized")

    async def authenticate_with_credentials(self, email: str, password: str) -> AuthResult:
        """
        GitHub OAuth is SP-initiated -- users authenticate via the GitHub sign-in button
        which redirects to GitHub's authorization page. Direct email/password authentication
        is not supported through this provider.

        Args:
            email: User's email address (unused)
            password: User's password (unused)

        Returns:
            AuthResult with error directing to OAuth authorize endpoint
        """
        return self.create_error_result(
            error_type=AuthErrorType.INVALID_CREDENTIALS,
            message="GitHub authentication requires OAuth flow. Please use the GitHub sign-in button.",
            status_code=405,
        )

    async def authenticate_with_token(self, token: str) -> AuthResult:
        """
        Authenticate user with a GitHub OAuth authorization code.

        Exchanges the authorization code for an access token via GitHub's OAuth
        token endpoint, then fetches user profile info from the GitHub API.

        Args:
            token: GitHub OAuth authorization code (not a bearer token)

        Returns:
            AuthResult with success status and user data or error
        """
        if not HTTPX_AVAILABLE:
            logger.error("httpx library is not installed")
            return self.create_error_result(
                error_type=AuthErrorType.INTERNAL_ERROR,
                message="GitHub authentication service is not available",
                status_code=500,
            )

        if not self.client_id or not self.client_secret:
            logger.error("GitHub OAuth credentials are not configured")
            return self.create_error_result(
                error_type=AuthErrorType.INTERNAL_ERROR,
                message="GitHub OAuth is not configured",
                status_code=500,
            )

        try:
            # Step 1: Exchange authorization code for access token
            async with httpx.AsyncClient() as client:
                token_response = await client.post(
                    "https://github.com/login/oauth/access_token",
                    json={
                        "client_id": self.client_id,
                        "client_secret": self.client_secret,
                        "code": token,
                    },
                    headers={"Accept": "application/json"},
                )

                if token_response.status_code != 200:
                    logger.warning(
                        f"Failed to exchange GitHub code for token: {token_response.text}"
                    )
                    return self.create_error_result(
                        error_type=AuthErrorType.INVALID_TOKEN,
                        message="Failed to authenticate with GitHub",
                        status_code=401,
                    )

                token_data = token_response.json()
                access_token = token_data.get("access_token")

                if not access_token:
                    logger.warning(
                        f"GitHub token exchange did not return an access token: {token_data}"
                    )
                    return self.create_error_result(
                        error_type=AuthErrorType.INVALID_TOKEN,
                        message="GitHub authentication failed: no access token returned",
                        status_code=401,
                    )

                # Step 2: Fetch user info from GitHub API
                user_response = await client.get(
                    "https://api.github.com/user",
                    headers={"Authorization": f"Bearer {access_token}"},
                )

                if user_response.status_code != 200:
                    logger.warning(
                        f"Failed to fetch GitHub user info: {user_response.text}"
                    )
                    return self.create_error_result(
                        error_type=AuthErrorType.NETWORK_ERROR,
                        message="Failed to fetch user information from GitHub",
                        status_code=502,
                    )

                github_user = user_response.json()
                login = github_user.get("login", "")
                display_name = github_user.get("name", login)
                github_sub = str(github_user.get("id", ""))

                # Step 3: Fetch primary email (GitHub API does not return email on /user endpoint)
                emails_response = await client.get(
                    "https://api.github.com/user/emails",
                    headers={"Authorization": f"Bearer {access_token}"},
                )

                email = None
                if emails_response.status_code == 200:
                    emails_data = emails_response.json()
                    # Find the primary verified email
                    for email_entry in emails_data:
                        if email_entry.get("primary") and email_entry.get("verified"):
                            email = email_entry.get("email")
                            break

                if not email:
                    logger.warning(
                        f"GitHub user {login} has no primary verified email"
                    )
                    return self.create_error_result(
                        error_type=AuthErrorType.INVALID_TOKEN,
                        message="GitHub account has no verified email address",
                        status_code=400,
                    )

                # Step 4: Look up or create user in the database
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
                        "email_verified": True,  # GitHub emails are verified by default
                        "metadata": {
                            "provider": "github",
                            "provider_sub": github_sub,
                            "github_login": login,
                            "created_at": __import__("datetime").datetime.utcnow().isoformat(),
                        },
                    }

                    created_user_id = await self.db.create_user(user_data)
                    if not created_user_id:
                        logger.error(
                            f"Failed to create user from GitHub auth for email {email}"
                        )
                        return self.create_error_result(
                            error_type=AuthErrorType.INTERNAL_ERROR,
                            message="Failed to create user account",
                            status_code=500,
                        )

                    # Fetch the newly created user
                    user = await self.db.get_user(created_user_id)

                # Check if user is active
                if not user.get("is_active", True):  # type: ignore[union-attr]
                    logger.warning(f"GitHub auth failed: User {user['id']} is not active")  # type: ignore[index]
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

                    logger.info(f"User {user['id']} authenticated via GitHub OAuth")  # type: ignore[index]

                    return self.create_success_result(
                        user={
                            "uid": user["id"],  # type: ignore[index]
                            "email": email,
                            "displayName": display_name or "",
                            "role": user.get("role", "user"),  # type: ignore[union-attr]
                            "emailVerified": True,
                        },
                        token=jwt_token,
                        expires_in=3600,
                    )

                except Exception as e:
                    logger.error(
                        f"Failed to generate JWT token for GitHub auth user: {str(e)}"
                    )
                    return self.create_error_result(
                        error_type=AuthErrorType.INTERNAL_ERROR,
                        message="Failed to generate authentication token",
                        status_code=500,
                    )

        except httpx.HTTPStatusError as e:
            logger.warning(f"HTTP error during GitHub OAuth: {str(e)}")
            return self.create_error_result(
                error_type=AuthErrorType.NETWORK_ERROR,
                message="GitHub authentication service returned an error",
                status_code=502,
            )
        except Exception as e:
            logger.error(f"Unexpected error during GitHub token authentication: {str(e)}")
            return self.create_error_result(
                error_type=AuthErrorType.INTERNAL_ERROR,
                message="GitHub authentication failed",
                status_code=500,
            )

    async def register_user(self, email: str, password: str, display_name: Optional[str] = None) -> AuthResult:
        """
        GitHub OAuth does not support direct registration with email/password.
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
            message="GitHub authentication does not support direct registration. Please use the GitHub sign-in button.",
            status_code=405,
        )

    async def verify_token(self, token: str) -> AuthResult:
        """
        Verify a GitHub OAuth authorization code by delegating to authenticate_with_token.

        Args:
            token: GitHub OAuth authorization code to verify

        Returns:
            AuthResult with verification status and user data or error
        """
        return await self.authenticate_with_token(token)

    async def send_password_reset(self, email: str) -> AuthResult:
        """
        GitHub OAuth users do not have passwords stored locally. Password resets
        are handled by GitHub directly through their account settings.

        Args:
            email: User's email address (unused)

        Returns:
            AuthResult with 405 Method Not Allowed error
        """
        return self.create_error_result(
            error_type=AuthErrorType.INVALID_CREDENTIALS,
            message="GitHub OAuth users manage passwords through GitHub. Please use GitHub's password reset flow.",
            status_code=405,
        )

    async def health_check(self) -> bool:
        """
        Check if GitHub OAuth provider is healthy.

        Returns:
            True if client_id and client_secret are configured, False otherwise
        """
        try:
            if not self.client_id or not self.client_secret:
                logger.error("GitHub OAuth health check failed: missing credentials")
                return False

            if not HTTPX_AVAILABLE:
                logger.error("GitHub OAuth health check failed: httpx library not installed")
                return False

            logger.debug("GitHub authentication health check passed")
            return True

        except Exception as e:
            logger.error(f"GitHub authentication health check failed: {str(e)}")
            return False
