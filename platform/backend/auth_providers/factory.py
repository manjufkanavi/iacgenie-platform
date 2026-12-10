# SPDX-License-Identifier: MPL-2.0
"""
Authentication Provider Factory

Factory pattern for creating authentication provider instances.
Enables easy switching between Local, SAML, OAuth, Google, GitHub, and other auth providers.

Usage:
    from auth_providers.factory import create_auth_provider

    # Create local provider (default)
    provider = create_auth_provider()

    # Or specify provider explicitly
    provider = create_auth_provider('local')
    provider = create_auth_provider('saml')
    provider = create_auth_provider('keycloak')  # Enterprise SSO
"""

import os
import logging
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from auth_providers.base import AuthProvider

logger = logging.getLogger(__name__)


class AuthProviderFactory:
    """Factory for creating authentication provider instances"""
    
    def __init__(self) -> None:
        self._providers: dict[str, 'AuthProvider'] = {}
    
    @staticmethod
    def create_provider(provider_name: Optional[str] = None) -> 'AuthProvider':
        """
        Create an authentication provider instance.
        
        Args:
            provider_name: Name of the provider ('local', 'saml', etc.)
                          If None, reads from AUTH_PROVIDER environment variable
                          Defaults to 'local' if not specified
            
        Returns:
            AuthProvider instance
            
        Raises:
            ImportError: If requested provider is not available
            ValueError: If provider name is unknown
        """
        if provider_name is None:
            # Read from environment variable
            provider_name = os.getenv('AUTH_PROVIDER', 'local').lower()
        
        logger.info(f"Creating auth provider: {provider_name}")
        
        if provider_name == 'local':
            return AuthProviderFactory._create_local_provider()
        elif provider_name == 'saml':
            return AuthProviderFactory._create_saml_provider()
        elif provider_name == 'oauth':
            return AuthProviderFactory._create_oauth_provider()
        elif provider_name == 'google':
            return AuthProviderFactory._create_google_provider()
        elif provider_name == 'github':
            return AuthProviderFactory._create_github_provider()
        elif provider_name == 'keycloak':
            return AuthProviderFactory._create_keycloak_provider()
        else:
            raise ValueError(f"Unknown authentication provider: {provider_name}. "
                           f"Available providers: local, saml, oauth, google, github")
    
    @staticmethod
    def _create_local_provider() -> 'AuthProvider':
        """Create LocalAuthProvider instance"""
        try:
            from .local import LocalAuthProvider
            provider = LocalAuthProvider()
            logger.info("Local authentication provider created successfully")
            return provider
        except ImportError as e:
            logger.error(f"Failed to import LocalAuthProvider: {str(e)}")
            raise ImportError(
                "Local authentication provider not available. "
                "Check backend/auth_providers/local.py"
            ) from e
    
    @staticmethod
    def _create_saml_provider() -> 'AuthProvider':
        """Create SamlAuthProvider instance"""
        try:
            from .saml import SamlAuthProvider
            provider = SamlAuthProvider()
            
            if not hasattr(provider, 'saml_client') or not provider.saml_client:
                logger.warning(
                    "SAML provider created but client not initialized. "
                    "Check SAML configuration in environment variables."
                )
            
            return provider
        except ImportError as e:
            logger.error(f"Failed to import SamlAuthProvider: {str(e)}")
            raise ImportError(
                "SAML authentication provider not available. "
                "Install onelogin-python-saml: pip install onelogin-python-saml"
            ) from e

    @staticmethod
    def _create_oauth_provider() -> 'AuthProvider':
        """Create OAuthAuthProvider instance"""
        try:
            from .oauth import OAuthAuthProvider
            return OAuthAuthProvider()
        except ImportError as e:
            logger.error(f"Failed to import OAuthAuthProvider: {str(e)}")
            raise ImportError(
                "OAuth authentication provider not available. "
                "Check backend/auth_providers/oauth.py"
            ) from e

    @staticmethod
    def _create_google_provider() -> 'AuthProvider':
        """Create GoogleAuthProvider instance"""
        try:
            from .google import GoogleAuthProvider
            provider = GoogleAuthProvider()
            if not provider.client_id or not provider.client_secret:
                logger.warning(
                    "Google auth provider created but credentials not configured. "
                    "Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET environment variables."
                )
            return provider
        except ImportError as e:
            logger.error(f"Failed to import GoogleAuthProvider: {str(e)}")
            raise ImportError(
                "Google authentication provider not available. "
                "Install google-auth-oauthlib: pip install google-auth-oauthlib"
            ) from e

    @staticmethod
    def _create_github_provider() -> 'AuthProvider':
        """Create GitHubAuthProvider instance"""
        try:
            from .github import GitHubAuthProvider
            provider = GitHubAuthProvider()
            if not provider.client_id or not provider.client_secret:
                logger.warning(
                    "GitHub auth provider created but credentials not configured. "
                    "Set GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET environment variables."
                )
            return provider
        except ImportError as e:
            logger.error(f"Failed to import GitHubAuthProvider: {str(e)}")
            raise ImportError(
                "GitHub authentication provider not available. "
                "Install requests-oauthlib: pip install requests-oauthlib"
            ) from e

    @staticmethod
    def _create_keycloak_provider() -> 'AuthProvider':
        """Create KeycloakAuthProvider instance"""
        try:
            from .keycloak import KeycloakAuthProvider
            provider = KeycloakAuthProvider()
            if not provider._ready:
                logger.warning(
                    "Keycloak provider created but not configured. "
                    "Set KEYCLOAK_URL and KEYCLOAK_REALM environment variables."
                )
            return provider
        except ImportError as e:
            logger.error(f"Failed to import KeycloakAuthProvider: {str(e)}")
            raise ImportError(
                "Keycloak authentication provider not available. "
                "Install python-jose[cryptography] and httpx: "
                "pip install python-jose[cryptography] httpx"
            ) from e

    @staticmethod
    def get_available_providers() -> list[str]:
        """Get list of available authentication providers"""
        providers = ['local']

        try:
            from .saml import SamlAuthProvider, PYSAML2_AVAILABLE  # type: ignore[attr-defined]
            if PYSAML2_AVAILABLE:
                providers.append('saml')
        except ImportError:
            pass

        try:
            from .oauth import OAuthAuthProvider
            providers.append('oauth')
        except ImportError:
            pass

        try:
            from .google import GoogleAuthProvider
            providers.append('google')
        except ImportError:
            pass

        try:
            from .github import GitHubAuthProvider
            providers.append('github')
        except ImportError:
            pass

        try:
            from .keycloak import KeycloakAuthProvider  # type: ignore[unused-ignore,import-not-top-level]
            providers.append('keycloak')
        except ImportError:
            pass

        return providers


# Global factory instance
auth_provider_factory = AuthProviderFactory()


def create_auth_provider(provider_name: Optional[str] = None) -> 'AuthProvider':
    """
    Convenience function to create an authentication provider.
    
    Args:
        provider_name: Name of the provider ('local', 'saml', etc.)
                      If None, reads from AUTH_PROVIDER environment variable
                      Defaults to 'local' if not specified
    
    Returns:
        AuthProvider instance
    
    Example:
        >>> # Create local provider
        >>> provider = create_auth_provider()
        
        >>> # Create SAML provider
        >>> provider = create_auth_provider('saml')
        
        >>> # Get list of available providers
        >>> providers = AuthProviderFactory.get_available_providers()
    """
    return auth_provider_factory.create_provider(provider_name)


def get_auth_provider() -> 'AuthProvider':
    """
    Get the currently configured authentication provider.
    
    Reads AUTH_PROVIDER environment variable and returns
    the corresponding provider instance.
    
    Returns:
        AuthProvider instance
        
    Example:
        >>> # If AUTH_PROVIDER=local
        >>> provider = get_auth_provider()
        
        >>> # If AUTH_PROVIDER=saml
        >>> provider = get_auth_provider()
    """
    return create_auth_provider()


def get_current_provider_name() -> str:
    """Get the name of the currently configured provider"""
    return os.getenv('AUTH_PROVIDER', 'local').lower()


def switch_provider(new_provider_name: str) -> 'AuthProvider':
    """
    Switch to a different authentication provider.

    Args:
        new_provider_name: Name of the new provider ('local', 'saml', 'oauth', 'google', 'github')

    Returns:
        New AuthProvider instance
    """
    logger.info(f"Switching auth provider to: {new_provider_name}")
    return create_auth_provider(new_provider_name)