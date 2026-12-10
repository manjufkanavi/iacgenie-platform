# SPDX-License-Identifier: MPL-2.0
"""
Keycloak OAuth2/OIDC Authentication Provider

Implements AuthProvider interface for Keycloak-based OAuth2 Authorization Code
Flow with PKCE and JWT validation via JWKS.

Environment variables:
    KEYCLOAK_URL:        Keycloak server base URL (e.g. https://keycloak.example.com)
    KEYCLOAK_REALM:      Keycloak realm name (e.g. iacgenie)
    KEYCLOAK_CLIENT_ID:  Keycloak client ID
    KEYCLOAK_CLIENT_SECRET: Keycloak client secret
    KEYCLOAK_JWKS_URI:   Optional custom JWKS URI (auto-discovered if not set)
"""

import base64
import hashlib
import json
import os
import time
import uuid
from typing import Any, Dict, List, Optional
from datetime import datetime, timedelta

import httpx
from jose import jwt, jws, jwk, utils as jose_utils
from jose.exceptions import JWTError as JoseError, ExpiredSignatureError, JWTClaimsError

from .base import AuthProvider, AuthResult, AuthErrorType
from db.db_provider import db_provider
from utils.jwt_utils import generate_token, JWTError
from config.logging import get_logger

logger = get_logger("auth.keycloak")

# Configuration
KEYCLOAK_URL = os.getenv('KEYCLOAK_URL', '')
KEYCLOAK_REALM = os.getenv('KEYCLOAK_REALM', '')
KEYCLOAK_CLIENT_ID = os.getenv('KEYCLOAK_CLIENT_ID', '')
KEYCLOAK_CLIENT_SECRET = os.getenv('KEYCLOAK_CLIENT_SECRET', '')
KEYCLOAK_JWKS_URI = os.getenv('KEYCLOAK_JWKS_URI', '')

# JWKS cache TTL (5 minutes)
JWKS_CACHE_TTL = 300

# Frontend base URL for redirect URIs
VITE_FRONTEND_URL = os.getenv('VITE_API_BASE_URL', 'http://localhost:5173')


class KeycloakAuthProvider(AuthProvider):
    """Keycloak OAuth2/OIDC Authentication Provider"""

    def __init__(self) -> None:
        self.provider_name = "keycloak"
        self.db = db_provider

        # Build Keycloak endpoints
        if KEYCLOAK_URL and KEYCLOAK_REALM:
            base = f"{KEYCLOAK_URL}/realms/{KEYCLOAK_REALM}"
            self.auth_url = f"{base}/protocol/openid-connect/auth"
            self.token_url = f"{base}/protocol/openid-connect/token"
            self.userinfo_url = f"{base}/protocol/openid-connect/userinfo"
            self.jwks_uri = KEYCLOAK_JWKS_URI or f"{base}/protocol/openid-connect/certs"
            self.logout_url = f"{base}/protocol/openid-connect/logout"
            self._ready = True
        else:
            logger.warning(
                "Keycloak not configured — "
                "set KEYCLOAK_URL and KEYCLOAK_REALM environment variables"
            )
            self._ready = False
            self.auth_url = ""
            self.token_url = ""
            self.userinfo_url = ""
            self.jwks_uri = ""
            self.logout_url = ""

        # JWKS cache
        self._jwks_cache: Optional[Dict[str, Any]] = None
        self._jwks_cache_time: float = 0.0

    # ------------------------------------------------------------------
    # JWKS helpers
    # ------------------------------------------------------------------

    async def _fetch_jwks(self) -> Dict[str, Any]:
        """Fetch and cache JWKS keys from Keycloak"""
        if (self._jwks_cache is not None
                and (time.time() - self._jwks_cache_time) < JWKS_CACHE_TTL):
            return self._jwks_cache  # type: ignore[no-any-return]

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(self.jwks_uri)
                resp.raise_for_status()
                jwks_data: Dict[str, Any] = resp.json()
                self._jwks_cache = jwks_data
                self._jwks_cache_time = time.time()
                return jwks_data
        except Exception as e:
            logger.error(f"Failed to fetch JWKS: {e}")
            raise

    def _get_public_key(self, jwks_data: Dict[str, Any], kid: Optional[str]) -> Any:
        """Extract the RSA public key dict matching the given kid from JWKS.

        Returns the raw JWK dict — ``jwt.decode()`` in python-jose
        accepts JWK dicts directly, which avoids PEM-conversion issues
        across library versions.
        """
        keys: List[Dict[str, Any]] = jwks_data.get("keys", [])
        if not kid:
            # Fall back to first key
            if keys:
                return keys[0]
            raise JoseError("No keys available in JWKS")

        for key_data in keys:
            if key_data.get("kid") == kid:
                return key_data
        raise JoseError(f"No matching key found for kid: {kid}")

    @staticmethod
    def _verify_at_hash(id_token: str, access_token: str, hash_alg: str = "SHA-256") -> bool:
        """
        Verify the at_hash claim in an ID token per OIDC spec.

        The at_hash binds the ID token to the access token, preventing
        token substitution attacks.

        Args:
            id_token: The ID token string (contains the at_hash claim)
            access_token: The access token string from the same token response
            hash_alg: Hash algorithm (SHA-256 or SHA-512)

        Returns:
            True if at_hash matches, False otherwise
        """
        alg_map = {"SHA-256": hashlib.sha256, "SHA-512": hashlib.sha512}
        hash_func = alg_map.get(hash_alg)
        if not hash_func:
            raise ValueError(f"Unsupported hash algorithm: {hash_alg}")

        # Decode ID token to get at_hash claim
        id_parts = id_token.split(".")
        if len(id_parts) != 3:
            return False
        id_payload = json.loads(base64.urlsafe_b64decode(id_parts[1] + "=="))
        stored_at_hash = id_payload.get("at_hash")
        if not stored_at_hash:
            return True  # No at_hash present — not an error

        # Compute expected at_hash per OIDC spec:
        # 1. Hash the access token
        # 2. Take the left-most half of the digest (in bytes)
        # 3. Base64url-encode it
        access_token_hash = hash_func(access_token.encode("utf-8")).digest()
        half_len = len(access_token_hash) // 2
        truncated = access_token_hash[:half_len]
        expected_at_hash = base64.urlsafe_b64encode(truncated).rstrip(b"=").decode("utf-8")

        return stored_at_hash == expected_at_hash

    async def _verify_keycloak_jwt(
        self,
        token: str,
        access_token: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Verify a Keycloak access token / ID token using JWKS.

        If an access_token is provided, also verifies the at_hash OIDC claim
        per spec (OIDC Core 1.0 Section 3.1.3.6).

        Returns the decoded payload with standard OIDC claims.
        """
        # Peek at the header to find the key ID and algorithm
        unverified_header = jwt.get_unverified_header(token)
        kid = unverified_header.get("kid")
        algorithm = unverified_header.get("alg", "RS256")

        # Ensure JWKS is loaded
        if not self._jwks_cache or not self._jwks_cache.get("keys"):
            await self._fetch_jwks()

        if not self._jwks_cache:
            raise JoseError("JWKS not available")

        # Keycloak access tokens use 'account' as audience, while ID tokens
        # use the client_id. python-jose only accepts a single audience string,
        # so we skip audience verification and rely on issuer + signature.

        # Verify and decode (skip at_hash here — we verify it manually below)
        payload = jwt.decode(
            token,
            key=self._jwks_cache,
            algorithms=[algorithm],
            audience=None,
            issuer=f"{KEYCLOAK_URL}/realms/{KEYCLOAK_REALM}",
            options={  # type: ignore[arg-type]
                "verify_exp": True,
                "verify_aud": False,
                "verify_iss": True,
                "verify_at_hash": False,  # Verified manually below
            },
        )

        # Manual at_hash verification if access_token is available
        if access_token and "at_hash" in payload:
            if not self._verify_at_hash(token, access_token):
                raise JoseError("at_hash claim does not match access token")

        return payload

    # ------------------------------------------------------------------
    # OAuth2 token exchange
    # ------------------------------------------------------------------

    async def _exchange_code_for_tokens(
        self,
        code: str,
        code_verifier: str,
        redirect_uri: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Exchange authorization code for access_token + id_token + refresh_token"""
        params = {
            "grant_type": "authorization_code",
            "client_id": KEYCLOAK_CLIENT_ID,
            "client_secret": KEYCLOAK_CLIENT_SECRET,
            "redirect_uri": redirect_uri or f"{VITE_FRONTEND_URL}/auth/callback",
            "code": code,
            "code_verifier": code_verifier,
        }

        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(self.token_url, data=params)
            resp.raise_for_status()
            return resp.json()  # type: ignore[no-any-return]

    # ------------------------------------------------------------------
    # User sync
    # ------------------------------------------------------------------

    async def _sync_user_from_keycloak(self, keycloak_email: str) -> Dict[str, Any]:
        """
        Look up or create a user in PostgreSQL based on Keycloak info.
        Returns a user dict compatible with AuthResult.user.
        """
        user = await self.db.get_user_by_email(keycloak_email)

        if user:
            # Update last login
            await self.db.update_user(
                user["id"],
                {"last_login_at": datetime.utcnow()},
            )
            logger.info(f"Keycloak user found in DB: {user['id']}")
        else:
            # Create new user
            user_id = str(uuid.uuid4())
            name = keycloak_email.split("@")[0]
            user_data: Dict[str, Any] = {
                "id": user_id,
                "email": keycloak_email,
                "name": name,
                "role": "user",
                "is_active": True,
                "metadata": {
                    "provider": "keycloak",
                    "created_at": datetime.utcnow().isoformat(),
                },
            }
            created_id = await self.db.create_user(user_data)
            if not created_id:
                raise RuntimeError(f"Failed to create user in DB for {keycloak_email}")
            user = await self.db.get_user(created_id)  # type: ignore[assignment]
            logger.info(f"Keycloak user created in DB: {user_id}")

        if not user:
            raise RuntimeError(f"User record not found after creation: {created_id}")

        return {
            "uid": user["id"],
            "email": user["email"],
            "displayName": user.get("name", ""),
            "role": user.get("role", "user"),
            "emailVerified": True,  # Keycloak-verified
        }

    # ------------------------------------------------------------------
    # AuthProvider interface implementation
    # ------------------------------------------------------------------

    async def authenticate_with_credentials(self, email: str, password: str) -> AuthResult:
        """Not supported — Keycloak requires OAuth2 Authorization Code Flow"""
        return self.create_error_result(
            error_type=AuthErrorType.INVALID_CREDENTIALS,
            message="Keycloak authentication requires OAuth2 flow. "
                    "Use the /login redirect endpoint.",
            status_code=400,
        )

    async def authenticate_with_token(self, token: str) -> AuthResult:
        """
        Validate a Keycloak access token using JWKS, then sync user to PostgreSQL.
        Returns a local JWT for the application.
        """
        if not self._ready:
            return self.create_error_result(
                error_type=AuthErrorType.INTERNAL_ERROR,
                message="Keycloak provider not configured",
                status_code=500,
            )

        try:
            # 1. Verify the Keycloak JWT via JWKS
            claims = await self._verify_keycloak_jwt(token)
            email = claims.get("email") or claims.get("email_verified", {}).get("email", "")

            if not email:
                # Try preferred_username or sub as fallback
                email = claims.get("preferred_username") or claims.get("sub", "")
                if not email:
                    return self.create_error_result(
                        error_type=AuthErrorType.INVALID_TOKEN,
                        message="Token missing user identity",
                        status_code=401,
                    )

            # 2. Sync user to PostgreSQL
            user_info = await self._sync_user_from_keycloak(email)

            # 3. Generate a local JWT
            try:
                local_token = generate_token(
                    user_id=user_info["uid"],
                    email=user_info["email"],
                    role=user_info.get("role", "user"),
                )
            except JWTError as e:
                logger.error(f"Failed to generate local token: {e}")
                return self.create_error_result(
                    error_type=AuthErrorType.INTERNAL_ERROR,
                    message="Failed to generate authentication token",
                    status_code=500,
                )

            return self.create_success_result(
                user=user_info,
                token=local_token,
                expires_in=3600,
            )

        except ExpiredSignatureError:
            return self.create_error_result(
                error_type=AuthErrorType.TOKEN_EXPIRED,
                message="Keycloak token has expired",
                status_code=401,
            )
        except JWTClaimsError as e:
            return self.create_error_result(
                error_type=AuthErrorType.INVALID_TOKEN,
                message=f"Invalid Keycloak token: {e}",
                status_code=401,
            )
        except JoseError as e:
            return self.create_error_result(
                error_type=AuthErrorType.INVALID_TOKEN,
                message=f"Token signature verification failed: {e}",
                status_code=401,
            )
        except Exception as e:
            logger.error(f"Keycloak token authentication failed: {e}")
            return self.create_error_result(
                error_type=AuthErrorType.INTERNAL_ERROR,
                message="Token verification failed",
                status_code=500,
            )

    async def authenticate_with_code(
        self,
        code: str,
        code_verifier: str,
        redirect_uri: Optional[str] = None,
    ) -> AuthResult:
        """
        Complete the OAuth2 authorization code flow:
        1. Exchange authorization code for Keycloak tokens
        2. Verify the ID token via JWKS
        3. Sync user to PostgreSQL
        4. Generate a local JWT
        5. Store the Keycloak refresh_token for later logout

        Args:
            code: Authorization code from Keycloak callback
            code_verifier: PKCE code verifier (from cookie)
            redirect_uri: Redirect URI used in authorization request

        Returns:
            AuthResult with local token and Keycloak refresh_token
        """
        if not self._ready:
            return self.create_error_result(
                error_type=AuthErrorType.INTERNAL_ERROR,
                message="Keycloak provider not configured",
                status_code=500,
            )

        try:
            # 1. Exchange code for Keycloak tokens
            token_response = await self._exchange_code_for_tokens(code, code_verifier, redirect_uri)
            id_token = token_response.get("id_token")
            refresh_token = token_response.get("refresh_token")
            access_token = token_response.get("access_token")

            if not id_token:
                return self.create_error_result(
                    error_type=AuthErrorType.INVALID_TOKEN,
                    message="No ID token received from Keycloak",
                    status_code=401,
                )

            # 2. Verify the Keycloak ID token (with at_hash check)
            claims = await self._verify_keycloak_jwt(id_token, access_token=access_token)
            email = claims.get("email") or claims.get("email_verified", {}).get("email", "")

            if not email:
                email = claims.get("preferred_username") or claims.get("sub", "")
                if not email:
                    return self.create_error_result(
                        error_type=AuthErrorType.INVALID_TOKEN,
                        message="Token missing user identity",
                        status_code=401,
                    )

            # 3. Sync user to PostgreSQL
            user_info = await self._sync_user_from_keycloak(email)

            # 4. Generate a local JWT
            try:
                local_token = generate_token(
                    user_id=user_info["uid"],
                    email=user_info["email"],
                    role=user_info.get("role", "user"),
                )
            except JWTError as e:
                logger.error(f"Failed to generate local token: {e}")
                return self.create_error_result(
                    error_type=AuthErrorType.INTERNAL_ERROR,
                    message="Failed to generate authentication token",
                    status_code=500,
                )

            # 5. Store Keycloak refresh token for logout
            if refresh_token:
                try:
                    await self.db.set_keycloak_refresh_token(user_info["uid"], refresh_token)
                    logger.info(f"Stored Keycloak refresh token for user {user_info['uid']}")
                except Exception as e:
                    logger.warning(f"Failed to store Keycloak refresh token (non-critical): {e}")

            return self.create_success_result(
                user=user_info,
                token=local_token,
                refresh_token=refresh_token,
                expires_in=3600,
            )

        except Exception as e:
            logger.error(f"Keycloak code authentication failed: {e}")
            return self.create_error_result(
                error_type=AuthErrorType.INTERNAL_ERROR,
                message="Code exchange failed",
                status_code=500,
            )

    async def terminate_keycloak_session(self, user_id: str) -> bool:
        """
        Terminate the Keycloak session for a user by sending the
        Keycloak refresh token to Keycloak's logout endpoint.

        Returns True if the session was terminated (or Keycloak was unavailable).
        """
        from auth_providers.keycloak import (
            KEYCLOAK_CLIENT_ID,
            KEYCLOAK_CLIENT_SECRET,
            KEYCLOAK_URL,
            KEYCLOAK_REALM,
        )

        kc_token = await self.db.get_keycloak_refresh_token(user_id)
        if not kc_token:
            logger.info(f"No Keycloak refresh token found for user {user_id}, skipping IdP logout")
            return True

        try:
            base = KEYCLOAK_URL.rstrip("/")
            async with httpx.AsyncClient(timeout=10.0) as client:
                await client.post(
                    f"{base}/realms/{KEYCLOAK_REALM}/protocol/openid-connect/logout",
                    data={
                        "client_id": KEYCLOAK_CLIENT_ID,
                        "client_secret": KEYCLOAK_CLIENT_SECRET,
                        "refresh_token": kc_token,
                    },
                )
            # Clear stored token after successful logout
            await self.db.revoke_keycloak_refresh_token(user_id)
            logger.info(f"Keycloak session terminated for user {user_id}")
            return True
        except Exception as e:
            logger.warning(f"Keycloak session termination failed (non-critical): {e}")
            return False

    async def register_user(self, email: str, password: str, display_name: Optional[str] = None) -> AuthResult:
        """Not supported — user registration happens in Keycloak"""
        return self.create_error_result(
            error_type=AuthErrorType.INTERNAL_ERROR,
            message="User registration not supported via Keycloak provider. "
                    "Register users through Keycloak admin console.",
            status_code=400,
        )

    async def verify_token(self, token: str) -> AuthResult:
        """Alias for authenticate_with_token"""
        return await self.authenticate_with_token(token)

    async def send_password_reset(self, email: str) -> AuthResult:
        """Not supported — password management is handled by Keycloak"""
        return self.create_error_result(
            error_type=AuthErrorType.INTERNAL_ERROR,
            message="Password reset not supported via Keycloak provider. "
                    "Use Keycloak's password reset flow.",
            status_code=400,
        )

    async def health_check(self) -> bool:
        """Test connection to Keycloak by fetching JWKS endpoint"""
        if not self._ready:
            return False
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(self.jwks_uri)
                resp.raise_for_status()
                data = resp.json()
                keys = data.get("keys", [])
                return len(keys) > 0
        except Exception as e:
            logger.error(f"Keycloak health check failed: {e}")
            return False

    # ------------------------------------------------------------------
    # Convenience methods (not part of AuthProvider interface)
    # ------------------------------------------------------------------

    def get_authorization_url(
        self,
        state: Optional[str] = None,
        redirect_uri: Optional[str] = None,
        extra_scopes: Optional[str] = None,
    ) -> tuple[str, str]:
        """
        Generate the Keycloak authorization URL and PKCE code_verifier.

        Returns:
            Tuple of (authorization_url, code_verifier)
        """
        import secrets
        from urllib.parse import urlencode

        # PKCE: generate code_verifier and code_challenge
        code_verifier = secrets.token_urlsafe(96)
        code_challenge = hashlib.sha256(code_verifier.encode()).digest()
        code_challenge = (
            jose_utils.base64_encode(code_challenge)
            .replace("=", "")
            .replace("+", "-")
            .replace("/", "_")
        )

        params = {
            "response_type": "code",
            "client_id": KEYCLOAK_CLIENT_ID,
            "redirect_uri": redirect_uri or f"{VITE_FRONTEND_URL}/auth/callback",
            "scope": f"openid profile email{(' ' + extra_scopes) if extra_scopes else ''}",
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "state": state or secrets.token_urlsafe(32),
        }

        auth_url = f"{self.auth_url}?{urlencode(params)}"
        return auth_url, code_verifier
