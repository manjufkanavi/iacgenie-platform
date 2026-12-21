# SPDX-License-Identifier: MPL-2.0
"""

Input validation middleware and Pydantic models

"""

from pydantic import BaseModel, Field, EmailStr

from typing import List, Literal, Optional, Dict, Any

from datetime import datetime

import re

# Base Models


class BaseRequest(BaseModel):
    """Base request model with common fields"""

    pass


class BaseResponse(BaseModel):
    """Base response model with common fields"""

    success: bool = True
    message: Optional[str] = None
    timestamp: datetime = Field(default_factory=datetime.utcnow)


# Project Models


#: Configuration-management tools a project may elect (EVOLUTION-PLAN F1.3).
#: Spelled out here because this module is the REQUEST CONTRACT: a value outside
#: this literal is a 422 at deserialization, before any handler runs. The
#: authoritative list lives in services/cm_runner.SUPPORTED_CM_TYPES and is
#: enforced again in routers/crud._resolve_project_cm_tool (which also answers
#: the structured UNSUPPORTED_CM_TOOL code).
CmToolValue = Literal["none", "ansible", "chef", "puppet"]


#: Deployment targets a project may elect (ST-3 / migration 051). The values are
#: the frontend EnvironmentModeSelector card ids; a value outside this literal is
#: a 422 at deserialization, before any handler runs. The DB CHECK constraint
#: (projects_deploymentmodeallowed) enforces the same vocabulary at the boundary.
DeploymentModeValue = Literal["aws", "localstack", "offline"]


#: Cloud providers a project may elect (migration 060, T4). Mirrors the DB CHECK
#: constraint projects_cloud_provider_allowed and the frontend CloudProvider enum;
#: routers/projects.validate_workspace_combination re-checks the vocabulary and
#: answers the structured UNSUPPORTED_CLOUD_PROVIDER 422 for dict bodies that
#: slip past pydantic.
CLOUD_PROVIDERS = ("aws", "gcp", "azure")

#: Typed literal twin of CLOUD_PROVIDERS for the request models below.
CloudProviderValue = Literal["aws", "gcp", "azure"]

#: CM deployment-sandbox strategies a project may elect (migration 057). Values mirror
#: the DB CHECK constraint projects_cm_sim_profile_allowed. Deliberately NOT pinned
#: here as a Literal: routers/projects.validate_cm_settings re-checks the vocabulary
#: and answers a structured {error: VALIDATION_ERROR, code: UNSUPPORTED_CM_SIM_PROFILE}
#: 422 (house shape, cf. routers/pipeline.py); a bare pydantic Literal would surface
#: FastAPI's generic detail-list 422 instead. services/cm_sim_profiles.py (when it
#: lands) must keep the same vocabulary.
CM_SIM_PROFILES = ("container-native", "tfstate-mirror", "plan-only")

#: Drift-alert channels a project may route to (migration 057, cm_drift_channels).
CM_DRIFT_CHANNELS = ("in-app", "email", "webhook", "slack", "teams")

#: Cadence ceiling for cm_drift_interval_minutes: 10080 minutes = 7 days. A longer
#: interval is functionally "off" but still burns a scheduler slot; refuse it loudly.
CM_DRIFT_INTERVAL_MAX_MINUTES = 10080


class ProjectCreate(BaseRequest):
    name: str = Field(..., min_length=1, max_length=100, description="Project name")
    description: Optional[str] = Field(
        None, max_length=500, description="Project description"
    )
    tags: Optional[List[str]] = Field(
        default=[], max_length=10, description="Project tags"
    )
    cm_tool: Optional[CmToolValue] = Field(
        None,
        description=(
            "Configuration manager for this project's servers; 'none' opts out "
            "(the default)."
        ),
    )
    deployment_mode: Optional[DeploymentModeValue] = Field(
        None,
        description=(
            "Where this project's IaC is applied; 'aws' when omitted (the default)."
        ),
    )
    cloud_provider: Optional[CloudProviderValue] = Field(
        None,
        description=(
            "Which cloud this project targets; 'aws' when omitted (the default). "
            "Any cloud x CM-tool combination is supported."
        ),
    )
    cm_sim_enabled: bool = Field(
        False,
        description=(
            "Run configuration-manager converges in a sandbox before real deploys "
            "(migration 057)."
        ),
    )
    cm_sim_profile: Optional[str] = Field(
        None,
        description=(
            "Sandbox strategy for this project; one of CM_SIM_PROFILES "
            "(validated structurally in the router). Omitting the field lets "
            "the DB default ('container-native') apply."
        ),
    )
    cm_drift_enabled: bool = Field(
        False,
        description="Keep checking this project for configuration drift on a schedule.",
    )
    cm_drift_interval_minutes: Optional[int] = Field(
        None,
        description=(
            "Drift-check cadence in minutes; must be an integer in "
            "[1, CM_DRIFT_INTERVAL_MAX_MINUTES] when set (validated "
            "structurally in the router). Omitting the field lets the DB "
            "default (1440 = daily) apply."
        ),
    )
    cm_drift_channels: Optional[List[str]] = Field(
        None,
        description=(
            "Where drift alerts route; every entry must be one of "
            "CM_DRIFT_CHANNELS (validated structurally in the router). "
            "Omitting the field lets the DB default (['in-app']) apply."
        ),
    )

    def validate_tags(cls, v):
        if v is not None:
            for tag in v:
                if not re.match(r"^[a-zA-Z0-9_-]+$", tag):
                    raise ValueError(
                        "Tags must contain only letters, numbers, underscores, and hyphens"
                    )
        return v


class ProjectUpdate(BaseRequest):
    name: Optional[str] = Field(
        None, min_length=1, max_length=100, description="Project name"
    )
    description: Optional[str] = Field(
        None, max_length=500, description="Project description"
    )
    tags: Optional[List[str]] = Field(None, max_length=10, description="Project tags")
    cm_tool: Optional[CmToolValue] = Field(
        None,
        description=(
            "Switch the configuration manager for this project; omitting the "
            "field leaves the current choice untouched."
        ),
    )
    deployment_mode: Optional[DeploymentModeValue] = Field(
        None,
        description=(
            "Switch the deployment target for this project; omitting the field "
            "leaves the current choice untouched."
        ),
    )
    cloud_provider: Optional[CloudProviderValue] = Field(
        None,
        description=(
            "Switch the cloud provider for this project; omitting the field "
            "leaves the current choice untouched."
        ),
    )
    cm_sim_enabled: Optional[bool] = Field(
        None,
        description=(
            "Toggle the CM deployment sandbox; omitting the field leaves the "
            "current choice untouched."
        ),
    )
    cm_sim_profile: Optional[str] = Field(
        None,
        description=(
            "Switch the sandbox strategy; one of CM_SIM_PROFILES (validated "
            "structurally in the router). Omitting the field leaves the current "
            "choice untouched."
        ),
    )
    cm_drift_enabled: Optional[bool] = Field(
        None,
        description=(
            "Toggle scheduled drift checks; omitting the field leaves the "
            "current choice untouched."
        ),
    )
    cm_drift_interval_minutes: Optional[int] = Field(
        None,
        description=(
            "Drift-check cadence in minutes; must be an integer in "
            "[1, CM_DRIFT_INTERVAL_MAX_MINUTES] when set (validated "
            "structurally in the router). Omitting the field leaves the current "
            "cadence untouched."
        ),
    )
    cm_drift_channels: Optional[List[str]] = Field(
        None,
        description=(
            "Replace the drift-alert channel set; every entry must be one of "
            "CM_DRIFT_CHANNELS (validated structurally in the router). Omitting "
            "the field leaves the current channels untouched."
        ),
    )

    def validate_tags(cls, v):
        if v is not None:
            for tag in v:
                if not re.match(r"^[a-zA-Z0-9_-]+$", tag):
                    raise ValueError(
                        "Tags must contain only letters, numbers, underscores, and hyphens"
                    )
        return v

    status: Optional[str] = Field(
        None, pattern="^(active|inactive|archived)$", description="Project status"
    )


# API Key Models


class APIKeyCreate(BaseRequest):
    name: str = Field(..., min_length=1, max_length=100, description="API key name")
    permissions: List[str] = Field(..., min_length=1, description="API key permissions")
    expires_at: Optional[datetime] = Field(None, description="Expiration date")
    description: Optional[str] = Field(
        None, max_length=500, description="API key description"
    )

    def validate_permissions(cls, v):
        valid_permissions = ["read", "write", "delete", "admin", "billing", "deploy"]
        if v is not None:
            for permission in v:
                if permission not in valid_permissions:
                    raise ValueError(
                        f"Invalid permission: {permission}. Valid permissions: {valid_permissions}"
                    )
        return v


class APIKeyUpdate(BaseRequest):
    name: Optional[str] = Field(
        None, min_length=1, max_length=100, description="API key name"
    )
    permissions: Optional[List[str]] = Field(
        None, min_length=1, description="API key permissions"
    )
    expires_at: Optional[datetime] = Field(None, description="Expiration date")
    description: Optional[str] = Field(
        None, max_length=500, description="API key description"
    )
    is_active: Optional[bool] = Field(None, description="API key active status")

    def validate_permissions(cls, v):
        valid_permissions = ["read", "write", "delete", "admin", "billing", "deploy"]
        if v is not None:
            for permission in v:
                if permission not in valid_permissions:
                    raise ValueError(
                        f"Invalid permission: {permission}. Valid permissions: {valid_permissions}"
                    )
        return v


# Generation Models


class GenerationCreate(BaseRequest):
    prompt: str = Field(
        ..., min_length=1, max_length=10000, description="Generation prompt"
    )
    model: str = Field(..., min_length=1, max_length=100, description="Model to use")
    provider: str = Field(
        ...,
        pattern="^(openai|anthropic|google|mistral|aws|azure|gcp)$",
        description="Provider",
    )
    max_tokens: Optional[int] = Field(
        None, ge=1, le=100000, description="Maximum tokens"
    )
    temperature: Optional[float] = Field(
        None, ge=0.0, le=2.0, description="Temperature"
    )
    metadata: Optional[Dict[str, Any]] = Field(
        default={}, description="Additional metadata"
    )


class GenerationUpdate(BaseRequest):
    status: Optional[str] = Field(
        None,
        pattern="^(pending|processing|completed|failed|cancelled)$",
        description="Generation status",
    )
    progress: Optional[int] = Field(
        None, ge=0, le=100, description="Progress percentage"
    )
    logs: Optional[List[Dict[str, Any]]] = Field(None, description="Generation logs")
    outputs: Optional[Dict[str, Any]] = Field(None, description="Generation outputs")
    error: Optional[str] = Field(None, description="Error message")


# Deployment Models


class DeploymentCreate(BaseRequest):
    generation_id: str = Field(..., min_length=1, description="Generation ID to deploy")
    provider: str = Field(
        ...,
        pattern="^(aws|azure|gcp|terraform|kubernetes)$",
        description="Deployment provider",
    )
    region: Optional[str] = Field(
        None, min_length=1, max_length=50, description="Deployment region"
    )
    credentials_id: Optional[str] = Field(
        None, min_length=1, description="Cloud credentials ID"
    )
    environment: Optional[str] = Field(
        "production",
        pattern="^(development|staging|production)$",
        description="Deployment environment",
    )
    metadata: Optional[Dict[str, Any]] = Field(
        default={}, description="Additional metadata"
    )


class DeploymentUpdate(BaseRequest):
    status: Optional[str] = Field(
        None,
        pattern="^(pending|deploying|success|failed|destroyed)$",
        description="Deployment status",
    )
    logs: Optional[List[Dict[str, Any]]] = Field(None, description="Deployment logs")
    outputs: Optional[Dict[str, Any]] = Field(None, description="Deployment outputs")
    error: Optional[str] = Field(None, description="Error message")


# Billing Models


class BillingRecordCreate(BaseRequest):
    amount: float = Field(..., ge=0.0, description="Billing amount")
    currency: str = Field("USD", pattern="^(USD|EUR|GBP|JPY)$", description="Currency")
    description: str = Field(
        ..., min_length=1, max_length=500, description="Billing description"
    )
    billing_period: Optional[str] = Field(
        None,
        pattern="^(monthly|quarterly|yearly|one_time)$",
        description="Billing period",
    )
    metadata: Optional[Dict[str, Any]] = Field(
        default={}, description="Additional metadata"
    )


class BillingRecordUpdate(BaseRequest):
    amount: Optional[float] = Field(None, ge=0.0, description="Billing amount")
    currency: Optional[str] = Field(
        None, pattern="^(USD|EUR|GBP|JPY)$", description="Currency"
    )
    description: Optional[str] = Field(
        None, min_length=1, max_length=500, description="Billing description"
    )
    status: Optional[str] = Field(
        None, pattern="^(pending|paid|failed|cancelled)$", description="Payment status"
    )
    metadata: Optional[Dict[str, Any]] = Field(None, description="Additional metadata")


# Team Member Models


class TeamMemberCreate(BaseRequest):
    email: EmailStr = Field(..., description="Team member email")
    name: str = Field(..., min_length=1, max_length=100, description="Team member name")
    role: str = Field(
        ..., pattern="^(owner|admin|editor|viewer)$", description="Team member role"
    )
    permissions: Optional[List[str]] = Field(
        default=[], description="Specific permissions"
    )

    def validate_permissions(cls, v):
        valid_permissions = ["read", "write", "delete", "admin", "billing", "deploy"]
        if v is not None:
            for permission in v:
                if permission not in valid_permissions:
                    raise ValueError(
                        f"Invalid permission: {permission}. Valid permissions: {valid_permissions}"
                    )
        return v


class TeamMemberUpdate(BaseRequest):
    name: Optional[str] = Field(
        None, min_length=1, max_length=100, description="Team member name"
    )
    role: Optional[str] = Field(
        None, pattern="^(owner|admin|editor|viewer)$", description="Team member role"
    )
    permissions: Optional[List[str]] = Field(None, description="Specific permissions")
    status: Optional[str] = Field(
        None, pattern="^(pending|active|inactive)$", description="Member status"
    )

    def validate_permissions(cls, v):
        valid_permissions = ["read", "write", "delete", "admin", "billing", "deploy"]
        if v is not None:
            for permission in v:
                if permission not in valid_permissions:
                    raise ValueError(
                        f"Invalid permission: {permission}. Valid permissions: {valid_permissions}"
                    )
        return v


# Integration Models


class IntegrationCreate(BaseRequest):
    type: str = Field(
        ...,
        pattern="^(slack|discord|email|webhook|github|gitlab)$",
        description="Integration type",
    )
    name: str = Field(..., min_length=1, max_length=100, description="Integration name")
    config: Dict[str, Any] = Field(..., description="Integration configuration")
    events: Optional[List[str]] = Field(
        default=[], description="Events to trigger integration"
    )

    def validate_events(cls, v):
        valid_events = [
            "generation.completed",
            "generation.failed",
            "deployment.completed",
            "deployment.failed",
            "project.created",
            "project.updated",
            "project.deleted",
            "user.created",
            "user.updated",
            "billing.charged",
            "billing.failed",
        ]
        if v is not None:
            for event in v:
                if event not in valid_events:
                    raise ValueError(
                        f"Invalid event: {event}. Valid events: {valid_events}"
                    )
        return v


class IntegrationUpdate(BaseRequest):
    name: Optional[str] = Field(
        None, min_length=1, max_length=100, description="Integration name"
    )
    config: Optional[Dict[str, Any]] = Field(
        None, description="Integration configuration"
    )
    events: Optional[List[str]] = Field(
        None, description="Events to trigger integration"
    )
    is_active: Optional[bool] = Field(None, description="Integration active status")

    def validate_events(cls, v):
        valid_events = [
            "generation.completed",
            "generation.failed",
            "deployment.completed",
            "deployment.failed",
            "project.created",
            "project.updated",
            "project.deleted",
            "user.created",
            "user.updated",
            "billing.charged",
            "billing.failed",
        ]
        if v is not None:
            for event in v:
                if event not in valid_events:
                    raise ValueError(
                        f"Invalid event: {event}. Valid events: {valid_events}"
                    )
        return v


# Cloud Credentials Models


class CloudCredentialsCreate(BaseRequest):
    provider: str = Field(
        ...,
        pattern="^(aws|azure|gcp|digitalocean|linode)$",
        description="Cloud provider",
    )
    name: str = Field(..., min_length=1, max_length=100, description="Credentials name")
    region: Optional[str] = Field(
        None, min_length=1, max_length=50, description="Default region"
    )
    access_key: Optional[str] = Field(None, min_length=10, description="Access key")
    secret_key: Optional[str] = Field(None, min_length=10, description="Secret key")
    metadata: Optional[Dict[str, Any]] = Field(
        default={}, description="Additional metadata"
    )


class CloudCredentialsUpdate(BaseRequest):
    name: Optional[str] = Field(
        None, min_length=1, max_length=100, description="Credentials name"
    )
    region: Optional[str] = Field(
        None, min_length=1, max_length=50, description="Default region"
    )
    access_key: Optional[str] = Field(None, min_length=10, description="Access key")
    secret_key: Optional[str] = Field(None, min_length=10, description="Secret key")
    is_active: Optional[bool] = Field(None, description="Credentials active status")
    metadata: Optional[Dict[str, Any]] = Field(None, description="Additional metadata")


# Git Repository Models


class GitRepositoryCreate(BaseRequest):
    name: str = Field(..., min_length=1, max_length=100, description="Repository name")
    url: str = Field(..., pattern="^https?://.*", description="Repository URL")
    branch: str = Field(
        "main", min_length=1, max_length=100, description="Default branch"
    )
    provider: str = Field(
        ..., pattern="^(github|gitlab|bitbucket|azure)$", description="Git provider"
    )
    token: Optional[str] = Field(None, min_length=10, description="Access token")
    ssh_key: Optional[str] = Field(None, description="SSH key")
    metadata: Optional[Dict[str, Any]] = Field(
        default={}, description="Additional metadata"
    )


class GitRepositoryUpdate(BaseRequest):
    name: Optional[str] = Field(
        None, min_length=1, max_length=100, description="Repository name"
    )
    url: Optional[str] = Field(
        None, pattern="^https?://.*", description="Repository URL"
    )
    branch: Optional[str] = Field(
        None, min_length=1, max_length=100, description="Default branch"
    )
    token: Optional[str] = Field(None, min_length=10, description="Access token")
    ssh_key: Optional[str] = Field(None, description="SSH key")
    metadata: Optional[Dict[str, Any]] = Field(None, description="Additional metadata")


# Webhook Models


class WebhookCreate(BaseRequest):
    name: str = Field(..., min_length=1, max_length=100, description="Webhook name")
    url: str = Field(..., pattern="^https?://.*", description="Webhook URL")
    events: List[str] = Field(
        ..., min_length=1, description="Events to trigger webhook"
    )
    secret: Optional[str] = Field(None, min_length=10, description="Webhook secret")
    headers: Optional[Dict[str, str]] = Field(
        default={}, description="Additional headers"
    )
    retry_count: Optional[int] = Field(3, ge=0, le=10, description="Retry count")
    timeout: Optional[int] = Field(30, ge=1, le=300, description="Timeout in seconds")


class WebhookUpdate(BaseRequest):
    name: Optional[str] = Field(
        None, min_length=1, max_length=100, description="Webhook name"
    )
    url: Optional[str] = Field(None, pattern="^https?://.*", description="Webhook URL")
    events: Optional[List[str]] = Field(
        None, min_length=1, description="Events to trigger webhook"
    )
    secret: Optional[str] = Field(None, min_length=10, description="Webhook secret")
    headers: Optional[Dict[str, str]] = Field(None, description="Additional headers")
    retry_count: Optional[int] = Field(None, ge=0, le=10, description="Retry count")
    timeout: Optional[int] = Field(None, ge=1, le=300, description="Timeout in seconds")
    is_active: Optional[bool] = Field(None, description="Webhook active status")


# Audit Log Models


class AuditLogCreate(BaseRequest):
    action: str = Field(
        ..., min_length=1, max_length=100, description="Action performed"
    )
    resource: str = Field(
        ..., min_length=1, max_length=200, description="Resource affected"
    )
    details: Optional[str] = Field(None, max_length=1000, description="Action details")
    ip_address: Optional[str] = Field(
        None, pattern=r"^(\d{1,3}\.){3}\d{1,3}$", description="IP address"
    )
    user_agent: Optional[str] = Field(None, max_length=500, description="User agent")
    metadata: Optional[Dict[str, Any]] = Field(
        default={}, description="Additional metadata"
    )


# API Key Validation Models


class APIKeyValidation(BaseRequest):
    provider: str = Field(
        ...,
        pattern="^(openai|anthropic|google|mistral|aws|azure|gcp)$",
        description="Provider",
    )
    api_key: str = Field(..., min_length=10, description="API key to validate")


# Code Generation Models


class CodeGenerationRequest(BaseRequest):
    prompt: str = Field(
        ..., min_length=1, max_length=10000, description="Generation prompt"
    )
    model: str = Field(..., min_length=1, max_length=100, description="Model to use")
    provider: str = Field(
        ...,
        pattern="^(openai|anthropic|google|mistral|aws|azure|gcp)$",
        description="Provider",
    )
    project_id: str = Field(..., min_length=1, description="Project ID")
    max_tokens: Optional[int] = Field(
        None, ge=1, le=100000, description="Maximum tokens"
    )
    temperature: Optional[float] = Field(
        None, ge=0.0, le=2.0, description="Temperature"
    )
    metadata: Optional[Dict[str, Any]] = Field(
        default={}, description="Additional metadata"
    )


# Admin Models


class UserCreate(BaseRequest):
    email: EmailStr = Field(..., description="User email")
    name: str = Field(..., min_length=1, max_length=100, description="User name")
    role: str = Field(..., pattern="^(admin|user|viewer)$", description="User role")
    is_active: Optional[bool] = Field(True, description="User active status")


class UserUpdate(BaseRequest):
    name: Optional[str] = Field(
        None, min_length=1, max_length=100, description="User name"
    )
    role: Optional[str] = Field(
        None, pattern="^(admin|user|viewer)$", description="User role"
    )
    is_active: Optional[bool] = Field(None, description="User active status")
