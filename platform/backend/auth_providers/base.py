# SPDX-License-Identifier: MPL-2.0
"""
Abstract Authentication Provider Base Class

Defines the contract that all authentication providers must implement.
"""

from abc import ABC, abstractmethod
from typing import Dict, Any, Optional
from dataclasses import dataclass
from enum import Enum


class AuthErrorType(Enum):
    """Authentication error types"""
    INVALID_CREDENTIALS = "INVALID_CREDENTIALS"
    ACCOUNT_DISABLED = "ACCOUNT_DISABLED"
    EMAIL_NOT_VERIFIED = "EMAIL_NOT_VERIFIED"
    RATE_LIMITED = "RATE_LIMITED"
    NETWORK_ERROR = "NETWORK_ERROR"
    INVALID_TOKEN = "INVALID_TOKEN"
    TOKEN_EXPIRED = "TOKEN_EXPIRED"
    USER_NOT_FOUND = "USER_NOT_FOUND"
    EMAIL_EXISTS = "EMAIL_EXISTS"
    WEAK_PASSWORD = "WEAK_PASSWORD"
    INVALID_EMAIL = "INVALID_EMAIL"
    INVALID_OTP = "INVALID_OTP"
    INTERNAL_ERROR = "INTERNAL_ERROR"


@dataclass
class AuthError:
    """Authentication error details"""
    type: AuthErrorType
    message: str
    status_code: int
    details: Optional[Dict[str, Any]] = None


@dataclass
class AuthResult:
    """Authentication result"""
    success: bool
    user: Optional[Dict[str, Any]] = None
    token: Optional[str] = None
    expires_in: Optional[int] = None
    refresh_token: Optional[str] = None
    otp_token: Optional[str] = None  # OTP verification token for email verification flow
    error: Optional[AuthError] = None


class AuthProvider(ABC):
    """Abstract base class for all authentication providers"""
    
    @abstractmethod
    async def authenticate_with_credentials(self, email: str, password: str) -> AuthResult:
        """
        Authenticate user with email and password
        
        Args:
            email: User's email address
            password: User's password
            
        Returns:
            AuthResult with success status and user data or error
        """
        pass
    
    @abstractmethod
    async def authenticate_with_token(self, token: str) -> AuthResult:
        """
        Authenticate user with an existing token
        
        Args:
            token: Authentication token (e.g., JWT or OAuth2 token)
            
        Returns:
            AuthResult with success status and user data or error
        """
        pass
    
    @abstractmethod
    async def register_user(self, email: str, password: str, display_name: Optional[str] = None) -> AuthResult:
        """
        Register a new user
        
        Args:
            email: User's email address
            password: User's password
            display_name: Optional display name
            
        Returns:
            AuthResult with success status and user data or error
        """
        pass
    
    @abstractmethod
    async def verify_token(self, token: str) -> AuthResult:
        """
        Verify an authentication token
        
        Args:
            token: Token to verify
            
        Returns:
            AuthResult with verification status and user data or error
        """
        pass
    
    @abstractmethod
    async def send_password_reset(self, email: str) -> AuthResult:
        """
        Send password reset email
        
        Args:
            email: User's email address
            
        Returns:
            AuthResult with success status or error
        """
        pass
    
    @abstractmethod
    async def health_check(self) -> bool:
        """
        Check if the authentication provider is healthy

        Returns:
            True if healthy, False otherwise
        """
        pass

    async def verify_email(self, token: str) -> AuthResult:
        """
        Verify email with verification token. Optional method for providers that support it.

        Args:
            token: Email verification token

        Returns:
            AuthResult with success status or error
        """
        return self.create_error_result(
            error_type=AuthErrorType.INTERNAL_ERROR,
            message="Email verification not supported by this provider",
            status_code=501,
        )

    async def invite_user(
        self,
        email: str,
        role: Optional[str] = None,
        sender_email: Optional[str] = None
    ) -> AuthResult:
        """
        Invite a new user to the system. Optional method for providers that support it.

        Args:
            email: User's email address
            role: Optional user role
            sender_email: Email of the sender

        Returns:
            AuthResult with success status or error
        """
        return self.create_error_result(
            error_type=AuthErrorType.INTERNAL_ERROR,
            message="User invitation not supported by this provider",
            status_code=501,
        )
    
    def create_error_result(self, error_type: AuthErrorType, message: str, 
                          status_code: int, details: Optional[Dict[str, Any]] = None) -> AuthResult:
        """Helper method to create error results"""
        return AuthResult(
            success=False,
            error=AuthError(
                type=error_type,
                message=message,
                status_code=status_code,
                details=details
            )
        )
    
    def create_success_result(self, user: Dict[str, Any], token: Optional[str] = None,
                            expires_in: Optional[int] = None, 
                            refresh_token: Optional[str] = None,
                            otp_token: Optional[str] = None) -> AuthResult:
        """Helper method to create success results"""
        return AuthResult(
            success=True,
            user=user,
            token=token,
            expires_in=expires_in,
            refresh_token=refresh_token,
            otp_token=otp_token
        )
