# SPDX-License-Identifier: MPL-2.0
"""
Authentication Providers for Iacgenie AI

This module provides various authentication methods including:
- Local Authentication (email/password with PostgreSQL)
- SAML Single Sign-On
"""

import logging
logger = logging.getLogger(__name__)

from .base import AuthProvider, AuthResult, AuthError, AuthErrorType

# Import local authentication provider
try:
    from .local import local_auth_provider, LocalAuthProvider
    LOCAL_AUTH_AVAILABLE = True
except ImportError:
    logger.warning("LocalAuthProvider not available")
    local_auth_provider = None  # type: ignore
    LOCAL_AUTH_AVAILABLE = False

# Import email service for notification emails
try:
    from services.email_service import email_service, get_email_service
    EMAIL_SERVICE_AVAILABLE = True
except ImportError:
    logger.warning("Email service not available")
    email_service = None  # type: ignore
    EMAIL_SERVICE_AVAILABLE = False

__all__ = [
    'AuthProvider',
    'AuthResult', 
    'AuthError',
    'AuthErrorType',
    'local_auth_provider',
    'LocalAuthProvider',
    'EMAIL_SERVICE_AVAILABLE'
]