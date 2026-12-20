# SPDX-License-Identifier: MPL-2.0
"""

Workflow Router

API endpoints for workflow engine operations.

Integrates with Keycloak authentication and existing backend infrastructure.

"""

import asyncio
import json
import logging

import uuid

from typing import Optional, Dict, Any

from fastapi import APIRouter, HTTPException, Depends, Request, WebSocket
from pydantic import BaseModel, Field

from app_factory import limiter

router: APIRouter = APIRouter(prefix="/api/workflow", tags=["Workflow"])

from modules.workflow_engine.session_manager import session_manager

from modules.workflow_engine.orchestrator import WorkflowOrchestrator
from modules.workflow_engine.checkpoint_saver import (
    resolve_checkpoint_postgres_url,
)
from llm.model_config import normalize_db_model_config


from modules.workflow_engine.state_machine import SessionState

from modules.workflow_engine.exceptions import (
    SessionNotFoundError,
    InvalidStateTransitionError,
)

from middleware.auth_middleware import verify_access_token, get_user_id

from middleware.error_handling import create_success_response, error_handler
from services.session_meta import write_session_owner_meta


async def _verify_ws_token(websocket: Any) -> Dict[str, Any]:
    """Extract and verify Keycloak token from WebSocket query param or header."""
    from utils.jwt_utils import verify_token as verify_local_token, TokenExpiredError

    # Try query param first (matches frontend hook token param)
    token = websocket.query_params.get("token")
    if not token:
        # Try Authorization header
        header_val = websocket.headers.get("authorization")
        if header_val and header_val.startswith("Bearer "):
            token = header_val.split(" ", 1)[1]
    if not token:
        raise HTTPException(
            status_code=401,
            detail={"error": "AUTHENTICATION_REQUIRED", "message": "Token required"},
        )
    try:
        payload = verify_local_token(token)
        user_id = payload.get("sub")
        email = payload.get("email")
        role = payload.get("role", "user")
        if not user_id or not email:
            raise ValueError("Token missing required claims")
        return {"uid": user_id, "email": email, "role": role}
    except TokenExpiredError:
        raise HTTPException(
            status_code=401,
            detail={"error": "TOKEN_EXPIRED", "message": "Token has expired"},
        )
    except Exception:
        raise HTTPException(
            status_code=401,
            detail={"error": "INVALID_TOKEN", "message": "Token verification failed"},
        )


logger = logging.getLogger(__name__)

# Create router

router = APIRouter(prefix="/api/workflow", tags=["Workflow"])
# ============================================================================

# Request Models

# ============================================================================


class StartSessionRequest(BaseModel):
    """Request to start a new workflow session."""

    prompt: str = Field(..., description="User's natural language request")
    model: Optional[str] = Field(
        None, description="AI model name (e.g., 'Qwen3.6-27B-UD-MLX-4bit')"
    )
    provider: Optional[str] = Field(
        None, description="Cloud provider (aws, gcp, azure)"
    )
    build_id: Optional[str] = Field(None, description="Unique build identifier")
    project_id: Optional[str] = Field(None, description="Project ID")
    model_config_id: Optional[str] = Field(None, description="Model config ID from DB")
    git_repo_url: Optional[str] = Field(None, description="Target repository URL")
    git_branch: Optional[str] = Field(None, description="Branch to use")
    ci_provider: Optional[str] = Field(None, description="CI provider (e.g., 'github')")
    ci_inputs: Optional[Dict[str, Any]] = Field(None, description="CI workflow inputs")
    metadata: Optional[Dict[str, Any]] = Field(None, description="Additional metadata")


class TransitionRequest(BaseModel):
    """Request for state transition."""

    to_state: str = Field(..., description="Target state")
    reason: Optional[str] = Field("", description="Reason for transition")
    metadata: Optional[Dict[str, Any]] = Field(None, description="Transition metadata")


class CompleteSessionRequest(BaseModel):
    """Request to complete a session."""

    git_commit_sha: Optional[str] = Field(None, description="Commit SHA")
    ci_run_id: Optional[str] = Field(None, description="CI run ID")


class FailSessionRequest(BaseModel):
    """Request to fail a session."""

    error_message: str = Field(..., description="Error message")


class HumanReviewRequest(BaseModel):
    """Request to escalate to human review."""

    reason: str = Field(..., description="Reason for escalation")


class ResumeRequest(BaseModel):
    """Request to resume a workflow from checkpoint."""

    thread_id: Optional[str] = Field(
        None, description="Override thread_id for checkpoint lookup"
    )


# ============================================================================

# Response Models

# ============================================================================


class SessionResponse(BaseModel):
    """Response model for session."""

    id: str = Field(..., description="Session UUID")
    build_id: str = Field(..., description="Build UUID")
    user_id: str = Field(..., description="User UUID")
    prompt: str = Field(..., description="User prompt")
    status: str = Field(..., description="Current session status")
    current_iteration: int = Field(..., description="Current iteration count")
    max_iterations: int = Field(..., description="Maximum iterations")
    error_message: Optional[str] = Field(None, description="Error message if any")
    git_repo_url: Optional[str] = Field(None, description="Repository URL")
    git_branch: Optional[str] = Field(None, description="Branch name")
    git_commit_sha: Optional[str] = Field(None, description="Commit SHA")
    ci_provider: Optional[str] = Field(None, description="CI provider")
    ci_run_id: Optional[str] = Field(None, description="CI run ID")
    deployment_status: Optional[str] = Field(None, description="Deployment status")
    created_at: float = Field(..., description="Creation timestamp")
    updated_at: float = Field(..., description="Last update timestamp")


class TransitionResponse(BaseModel):
    """Response for state transition."""

    session_id: str = Field(..., description="Session UUID")
    from_state: str = Field(..., description="Previous state")
    to_state: str = Field(..., description="New state")
    reason: str = Field(..., description="Transition reason")


# ============================================================================

# API Endpoints

# ============================================================================


@router.post("/start", response_model=dict, summary="Start Workflow Session")
@limiter.limit("10/minute")
async def start_session(
    request: Request,
    body: StartSessionRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
) -> Dict[str, Any]:
    """
    Start a new workflow session.
    **Authentication Required**: Keycloak token in Authorization header
    **Request Body**:
    ```json
    {
        "prompt": "Generate EC2 instance",
        "build_id": "build-123",
        "git_repo_url": "https://github.com/user/repo",
        "git_branch": "main",
        "ci_provider": "github",
        "ci_inputs": {}
    }
    ```
    **Response**:
    ```json
    {
        "success": true,
        "data": {
            "id": "session-uuid",
            "status": "CREATED",
            "user_id": "user-uuid"
        }
    }
    ```
    """
    try:
        # Get user ID from Keycloak token
        user_id = get_user_id(user)
        # Generate build ID if not provided
        build_id = body.build_id or str(uuid.uuid4())
        # ST-4: deployment mode → simulation intent. Resolved BEFORE anything is
        # persisted so a localstack start that cannot honour the guarantee fails
        # loudly instead of minting a session with a fictional safety promise.
        # Priority (ST-4 supervisor decision): project.deployment_mode (ST-3,
        # migration 051) ▸ request metadata.deploymentMode ▸ default 'aws'.
        from services import sim_policy  # lazy: keeps this router import-light

        project_id = body.project_id or (body.metadata or {}).get("project_id", "")
        project_mode = None
        if project_id:
            project_mode = await sim_policy.resolve_project_deployment_mode(
                project_id
            )
        try:
            sim_target = sim_policy.resolve_start_target(
                project_mode or (body.metadata or {}).get("deploymentMode")
            )
        except sim_policy.SimPolicyValidationError as e:
            raise HTTPException(status_code=422, detail=e.detail)

        # Create generation_jobs record (single source of truth for code results)
        try:
            from app_factory import db_provider

            job_data = {
                "prompt": body.prompt,
                "model": body.model or (body.metadata or {}).get("model", "default"),
                "provider": body.provider
                or (body.metadata or {}).get("provider", "aws"),
                "project_id": body.project_id
                or (body.metadata or {}).get("project_id", ""),
                "model_config_id": body.model_config_id,
            }
            await db_provider.create_generation_job(job_data, job_id=build_id)
            logger.info(f"Created generation_jobs record: {build_id}")
        except Exception as e:
            logger.warning(f"Failed to create generation_jobs record: {e}")

        # ST-4: record the resolved intent on the job row itself — the same write
        # the /sim-policy endpoint makes (shared core; 'none' always clears the
        # profile). Honesty rule: when the mode PROMISED simulation (floci) and
        # the intent cannot be recorded, the start is refused. 'none' is the
        # column default, so a failed write there is benign and stays a warning.
        try:
            from app_factory import db_provider as _db_provider

            await sim_policy.write_sim_policy(
                build_id, sim_target, None, provider=_db_provider
            )
        except Exception as e:  # noqa: BLE001 - mapped below, never swallowed
            if sim_target == "floci":
                raise HTTPException(
                    status_code=500,
                    detail={
                        "error": "SIM_POLICY_PERSIST_FAILED",
                        "message": (
                            "deploymentMode 'localstack' requires a recorded "
                            f"simulation intent, but it could not be persisted for "
                            f"session {build_id}: {e}"
                        ),
                        "code": "SIM_POLICY_PERSIST_FAILED",
                    },
                )
            logger.warning(
                "sim intent not recorded for session %s (%s) - proceeding with "
                "column default 'none'",
                build_id,
                e,
            )

        # Load model_config from DB for use in the orchestrator
        model_config: Optional[Dict[str, Any]] = None
        if body.model_config_id:
            try:
                from app_factory import db_provider

                cfg = await db_provider.get_model_config(
                    uid=user_id,
                    project_id=body.project_id or "",
                    config_id=body.model_config_id,
                )
                if cfg:
                    # Shared normaliser - lifts the nested base_url that
                    # get_model_config() hides under metadata.config (FINDING B).
                    model_config = normalize_db_model_config(cfg)
            except Exception as e:
                logger.warning(
                    f"Failed to load model_config {body.model_config_id}: {e}"
                )

        # Fall back: try to find first valid config for the project
        if not model_config:
            try:
                from app_factory import db_provider

                configs = await db_provider.list_model_configs(
                    uid=user_id, project_id=body.project_id or ""
                )
                if configs:
                    model_config = normalize_db_model_config(configs[0])
            except Exception as e:
                logger.warning(f"Failed to list model configs: {e}")
        # Create session in persistence layer
        session = await session_manager.create_session(
            session_id=build_id,
            build_id=build_id,
            user_id=user_id,
            prompt=body.prompt,
            git_repo_url=body.git_repo_url,
            git_branch=body.git_branch,
            ci_provider=body.ci_provider,
            ci_inputs=body.ci_inputs,
            metadata=body.metadata,
        )
        # GT-2: record session ownership so /api/tofu/* can authorize the
        # generated session against the AUTHENTICATED principal (never a
        # client-supplied field). Best-effort: never breaks the start.
        write_session_owner_meta(
            build_id,
            user_id=user.get("uid") or user_id,
            email=user.get("email"),
            project_id=body.project_id
            or (body.metadata or {}).get("project_id")
            or None,
        )
        # Launch LangGraph DAG workflow via orchestrator in the background
        # Create a fresh AgentExecutor instance with LLM Proxy for each session
        try:
            from modules.agent_executor.main import AgentExecutor

            agent_executor_instance = AgentExecutor()
        except Exception as e:
            logger.warning(f"Failed to create AgentExecutor: {e}")
            agent_executor_instance = None

        # Use the global broadcast service so events reach WebSocket via Redis
        from main import global_broadcast as _broadcast

        orchestrator = WorkflowOrchestrator(
            postgres_url=resolve_checkpoint_postgres_url(),
            agent_executor=agent_executor_instance,
            event_broadcast=_broadcast,
        )
        asyncio.create_task(
            orchestrator.run(
                session_id=build_id,
                prompt=body.prompt,
                build_id=build_id,
                user_id=user_id,
                git_repo_url=body.git_repo_url,
                git_branch=body.git_branch,
                ci_provider=body.ci_provider,
                ci_inputs=body.ci_inputs,
                model_config=model_config,
            )
        )
        return create_success_response(
            data=session.to_dict(), message="Session started and workflow launched"
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to start session: {str(e)}")
        error_response = error_handler.create_error_response(
            message="Failed to start session",
            error_code="SESSION_START_FAILED",
            status_code=500,
            details={"original_error": str(e)},
        )
        raise HTTPException(status_code=500, detail=error_response)


@router.get("/{session_id}", response_model=dict, summary="Get Session Status")
async def get_session_status(
    session_id: str, user: Dict[str, Any] = Depends(verify_access_token)
) -> Dict[str, Any]:
    """
    Get session status by ID.
    **Authentication Required**: Keycloak token in Authorization header
    """
    try:
        # Get user ID from Keycloak token
        user_id = get_user_id(user)
        # Get session
        session = await session_manager.get_session(session_id)
        # Verify user owns this session
        if session.user_id != user_id:
            raise HTTPException(
                status_code=403,
                detail=error_handler.create_error_response(
                    message="Access denied: session belongs to another user",
                    error_code="FORBIDDEN",
                    status_code=403,
                ),
            )
        return create_success_response(
            data=session.to_dict(), message="Session retrieved successfully"
        )
    except SessionNotFoundError:
        raise HTTPException(
            status_code=404,
            detail=error_handler.create_error_response(
                message="Session not found",
                error_code="SESSION_NOT_FOUND",
                status_code=404,
            ),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get session: {str(e)}")
        error_response = error_handler.create_error_response(
            message="Failed to get session",
            error_code="INTERNAL_ERROR",
            status_code=500,
        )
        raise HTTPException(status_code=500, detail=error_response)


@router.get("/{session_id}/status", response_model=dict, summary="Get Session State")
async def get_workflow_status(
    session_id: str, user: Dict[str, Any] = Depends(verify_access_token)
) -> Dict[str, Any]:
    """Get just the state of a session."""
    try:
        user_id = get_user_id(user)
        session = await session_manager.get_session(session_id)
        if session.user_id != user_id:
            raise HTTPException(status_code=403, detail="Access denied")
        payload: Dict[str, Any] = {
            "session_id": session_id,
            "state": session.status.value
            if hasattr(session.status, "value")
            else str(session.status),
        }
        # Gate-aware pause metadata (approve→spec-loop fix): best-effort so
        # re-attaching clients learn WHICH review gate holds the session.
        try:
            if str(payload["state"]).upper() in ("HUMAN_REVIEW", "PENDING_HUMAN"):
                from app_factory import db_provider
                from db.adapters.postgres_adapter import coerce_metadata_dict

                job = await db_provider.get_generation_job(session_id)
                gate_meta = (coerce_metadata_dict(job.get("metadata")) or {}) if job else {}
                if gate_meta.get("pending_human_gate"):
                    payload["pending_human_gate"] = gate_meta["pending_human_gate"]
                if gate_meta.get("escalation_reason"):
                    payload["escalation_reason"] = gate_meta["escalation_reason"]
        except Exception:  # noqa: BLE001 - status stays authoritative without it
            pass
        return payload
    except SessionNotFoundError:
        raise HTTPException(status_code=404, detail="Session not found")
    except Exception as e:
        logger.error(f"Failed to get session status: {str(e)}")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/{session_id}/logs", response_model=dict, summary="Get Session Logs")
async def get_workflow_logs(
    session_id: str, user: Dict[str, Any] = Depends(verify_access_token)
) -> Dict[str, Any]:
    """Get logs for a session."""
    try:
        user_id = get_user_id(user)
        session = await session_manager.get_session(session_id)
        if session.user_id != user_id:
            raise HTTPException(status_code=403, detail="Access denied")
        from app_factory import db_provider

        job = await db_provider.get_generation_job(session_id)
        logs: list[Any] = []
        if job and job.get("logs"):
            logs = job.get("logs", [])
        return {"session_id": session_id, "logs": logs}
    except SessionNotFoundError:
        raise HTTPException(status_code=404, detail="Session not found")
    except Exception as e:
        logger.error(f"Failed to get session logs: {str(e)}")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/{session_id}/code", response_model=dict, summary="Get Session Code")
async def get_workflow_code(
    session_id: str, user: Dict[str, Any] = Depends(verify_access_token)
) -> Dict[str, Any]:
    """Get generated code for a session."""
    try:
        user_id = get_user_id(user)
        session = await session_manager.get_session(session_id)
        if session.user_id != user_id:
            raise HTTPException(status_code=403, detail="Access denied")
        from app_factory import db_provider

        job = await db_provider.get_generation_job(session_id)
        code: list[Any] = []
        if job and job.get("code"):
            code = job.get("code", [])
        return {"session_id": session_id, "code": code}
    except SessionNotFoundError:
        raise HTTPException(status_code=404, detail="Session not found")
    except Exception as e:
        logger.error(f"Failed to get session code: {str(e)}")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post(
    "/{session_id}/transition", response_model=dict, summary="Transition Session State"
)
async def transition_session(
    session_id: str,
    request: Request,
    body: TransitionRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
) -> Dict[str, Any]:
    """
    Transition a session to a new state.
    **Authentication Required**: Keycloak token in Authorization header
    **Request Body**:
    ```json
    {
        "to_state": "CODING",
        "reason": "Starting code generation",
        "metadata": {}
    }
    ```
    """
    try:
        # Get user ID from Keycloak token
        user_id = get_user_id(user)
        # Get session
        session = await session_manager.get_session(session_id)
        # Verify user owns this session
        if session.user_id != user_id:
            raise HTTPException(
                status_code=403,
                detail=error_handler.create_error_response(
                    message="Access denied: session belongs to another user",
                    error_code="FORBIDDEN",
                    status_code=403,
                ),
            )
        # Parse target state
        try:
            to_state = SessionState(body.to_state)
        except ValueError:
            raise HTTPException(
                status_code=400,
                detail=error_handler.create_error_response(
                    message=f"Invalid state: {body.to_state}",
                    error_code="INVALID_STATE",
                    status_code=400,
                ),
            )
        # Perform transition
        session = await session_manager.transition_session(
            session_id=session_id,
            to_state=to_state,
            reason=body.reason or "",
            metadata=body.metadata,
        )
        return create_success_response(
            data=session.to_dict(), message="Session transitioned successfully"
        )
    except InvalidStateTransitionError as e:
        raise HTTPException(
            status_code=400,
            detail=error_handler.create_error_response(
                message=str(e), error_code="INVALID_TRANSITION", status_code=400
            ),
        )
    except SessionNotFoundError:
        raise HTTPException(
            status_code=404,
            detail=error_handler.create_error_response(
                message="Session not found",
                error_code="SESSION_NOT_FOUND",
                status_code=404,
            ),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to transition session: {str(e)}")
        error_response = error_handler.create_error_response(
            message="Failed to transition session",
            error_code="INTERNAL_ERROR",
            status_code=500,
        )
        raise HTTPException(status_code=500, detail=error_response)


@router.post("/{session_id}/complete", response_model=dict, summary="Complete Session")
async def complete_session(
    session_id: str,
    request: Request,
    body: CompleteSessionRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
) -> Dict[str, Any]:
    """
    Complete a session successfully.
    **Authentication Required**: Keycloak token in Authorization header
    """
    try:
        # Get user ID from Keycloak token
        user_id = get_user_id(user)
        # Get session
        session = await session_manager.get_session(session_id)
        # Verify user owns this session
        if session.user_id != user_id:
            raise HTTPException(
                status_code=403,
                detail=error_handler.create_error_response(
                    message="Access denied: session belongs to another user",
                    error_code="FORBIDDEN",
                    status_code=403,
                ),
            )
        # Update session with completion info
        session = await session_manager.transition_session(
            session_id=session_id,
            to_state=SessionState.COMPLETED,
            reason="Session completed successfully",
            metadata={
                "git_commit_sha": body.git_commit_sha,
                "ci_run_id": body.ci_run_id,
            },
        )
        return create_success_response(
            data=session.to_dict(), message="Session completed successfully"
        )
    except SessionNotFoundError:
        raise HTTPException(
            status_code=404,
            detail=error_handler.create_error_response(
                message="Session not found",
                error_code="SESSION_NOT_FOUND",
                status_code=404,
            ),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to complete session: {str(e)}")
        error_response = error_handler.create_error_response(
            message="Failed to complete session",
            error_code="INTERNAL_ERROR",
            status_code=500,
        )
        raise HTTPException(status_code=500, detail=error_response)


@router.post("/{session_id}/fail", response_model=dict, summary="Fail Session")
async def fail_session(
    session_id: str,
    request: Request,
    body: FailSessionRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
) -> Dict[str, Any]:
    """
    Mark a session as failed.
    **Authentication Required**: Keycloak token in Authorization header
    """
    try:
        # Get user ID from Keycloak token
        user_id = get_user_id(user)
        # Get session
        session = await session_manager.get_session(session_id)
        # Verify user owns this session
        if session.user_id != user_id:
            raise HTTPException(
                status_code=403,
                detail=error_handler.create_error_response(
                    message="Access denied: session belongs to another user",
                    error_code="FORBIDDEN",
                    status_code=403,
                ),
            )
        # Set error and transition to FAILED
        session = await session_manager.set_error(
            session_id=session_id, error_message=body.error_message
        )
        session = await session_manager.transition_session(
            session_id=session_id,
            to_state=SessionState.FAILED,
            reason=body.error_message,
        )
        return create_success_response(
            data=session.to_dict(), message="Session marked as failed"
        )
    except SessionNotFoundError:
        raise HTTPException(
            status_code=404,
            detail=error_handler.create_error_response(
                message="Session not found",
                error_code="SESSION_NOT_FOUND",
                status_code=404,
            ),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to fail session: {str(e)}")
        error_response = error_handler.create_error_response(
            message="Failed to fail session",
            error_code="INTERNAL_ERROR",
            status_code=500,
        )
        raise HTTPException(status_code=500, detail=error_response)


@router.post(
    "/{session_id}/human-review",
    response_model=dict,
    summary="Escalate to Human Review",
)
async def escalate_to_human_review(
    session_id: str,
    request: Request,
    body: HumanReviewRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
) -> Dict[str, Any]:
    """
    Escalate a session to human review.
    **Authentication Required**: Keycloak token in Authorization header
    """
    try:
        # Get user ID from Keycloak token
        user_id = get_user_id(user)
        # Get session
        session = await session_manager.get_session(session_id)
        # Verify user owns this session
        if session.user_id != user_id:
            raise HTTPException(
                status_code=403,
                detail=error_handler.create_error_response(
                    message="Access denied: session belongs to another user",
                    error_code="FORBIDDEN",
                    status_code=403,
                ),
            )
        # Transition to HUMAN_REVIEW
        session = await session_manager.transition_session(
            session_id=session_id,
            to_state=SessionState.HUMAN_REVIEW,
            reason=body.reason,
        )
        return create_success_response(
            data=session.to_dict(), message="Session escalated to human review"
        )
    except SessionNotFoundError:
        raise HTTPException(
            status_code=404,
            detail=error_handler.create_error_response(
                message="Session not found",
                error_code="SESSION_NOT_FOUND",
                status_code=404,
            ),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to escalate session: {str(e)}")
        error_response = error_handler.create_error_response(
            message="Failed to escalate session",
            error_code="INTERNAL_ERROR",
            status_code=500,
        )
        raise HTTPException(status_code=500, detail=error_response)


@router.post(
    "/{session_id}/resume",
    response_model=dict,
    summary="Resume Workflow from Checkpoint",
)
async def resume_session(
    session_id: str,
    request: Request,
    body: ResumeRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
) -> Dict[str, Any]:
    """
    Resume a LangGraph workflow session from its last checkpoint.
    **Authentication Required**: Keycloak token in Authorization header
    **Request Body**:
    ```json
    {
        "thread_id": "optional-override-thread-id"
    }
    ```
    """
    try:
        # Get user ID from Keycloak token
        user_id = get_user_id(user)
        # Get session
        session = await session_manager.get_session(session_id)
        # Verify user owns this session
        if session.user_id != user_id:
            raise HTTPException(
                status_code=403,
                detail=error_handler.create_error_response(
                    message="Access denied: session belongs to another user",
                    error_code="FORBIDDEN",
                    status_code=403,
                ),
            )
        # GT-2: healing write for orphan sessions created before ownership
        # meta existed (resume recreates the sandbox via graph nodes).
        # Non-clobbering: an existing meta file is left untouched.
        write_session_owner_meta(
            session_id,
            user_id=user.get("uid") or user_id,
            email=user.get("email"),
            overwrite=False,
        )
        # Resume via LangGraph orchestrator
        orchestrator = WorkflowOrchestrator(
            postgres_url=resolve_checkpoint_postgres_url(),
        )
        result = await orchestrator.resume(session_id, thread_id=body.thread_id)

        if "error" in result:
            return create_success_response(data=result, message=result["error"])

        return create_success_response(
            data=result, message="Workflow resumed successfully"
        )
    except SessionNotFoundError:
        raise HTTPException(
            status_code=404,
            detail=error_handler.create_error_response(
                message="Session not found",
                error_code="SESSION_NOT_FOUND",
                status_code=404,
            ),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to resume session: {str(e)}")
        error_response = error_handler.create_error_response(
            message="Failed to resume session",
            error_code="INTERNAL_ERROR",
            status_code=500,
        )
        raise HTTPException(status_code=500, detail=error_response)


@router.get("", response_model=dict, summary="List Sessions")
async def list_sessions(
    request: Request,
    status: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
    user: Dict[str, Any] = Depends(verify_access_token),
) -> Dict[str, Any]:
    """
    List sessions for the authenticated user.
    **Authentication Required**: Keycloak token in Authorization header
    **Query Parameters**:
    - status: Filter by session status
    - limit: Maximum number of sessions to return (default: 100)
    - offset: Offset for pagination (default: 0)
    """
    try:
        # Get user ID from Keycloak token
        user_id = get_user_id(user)
        # Parse status filter
        status_filter = None
        if status:
            try:
                status_filter = SessionState(status)
            except ValueError:
                raise HTTPException(
                    status_code=400,
                    detail=error_handler.create_error_response(
                        message=f"Invalid status: {status}",
                        error_code="INVALID_STATUS",
                        status_code=400,
                    ),
                )
        # List sessions
        sessions = await session_manager.list_sessions(
            user_id=user_id, status=status_filter, limit=limit, offset=offset
        )
        return create_success_response(
            data={
                "sessions": [s.to_dict() for s in sessions],
                "total": len(sessions),
                "limit": limit,
                "offset": offset,
            },
            message="Sessions retrieved successfully",
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to list sessions: {str(e)}")
        error_response = error_handler.create_error_response(
            message="Failed to list sessions",
            error_code="INTERNAL_ERROR",
            status_code=500,
        )
        raise HTTPException(status_code=500, detail=error_response)


# ============================================================================
# Health Check
# ============================================================================


@router.get("/health", response_model=dict, summary="Workflow Engine Health Check")
async def workflow_health_check() -> Dict[str, Any]:
    """
    Health check endpoint for the workflow engine service.
    **No Authentication Required**
    **Response**:
    ```json
    {
        "success": true,
        "data": {
            "status": "healthy",
            "service": "workflow-engine",
            "components": {
                "session_manager": "ok",
                "redis": "ok",
                "postgres": "ok"
            }
        }
    }
    ```
    """

    components: Dict[str, str] = {"session_manager": "ok"}

    # Check Redis via event broadcast service
    try:
        from main import global_broadcast

        broadcast = global_broadcast
        redis = getattr(broadcast, "_redis", None)
        if redis is not None and redis.is_connected():
            components["redis"] = "ok"
        else:
            components["redis"] = "degraded"
    except Exception:
        components["redis"] = "degraded"

    # Check Postgres via session manager
    try:
        await session_manager.get_session("nonexistent")
    except Exception:
        pass  # Session not found is expected; any other error means degraded
    components["postgres"] = "ok"

    overall = "healthy" if all(v == "ok" for v in components.values()) else "degraded"

    return create_success_response(
        data={
            "status": overall,
            "service": "workflow-engine",
            "components": components,
        },
        message="Workflow engine is operational",
    )


# ============================================================================
# WebSocket Endpoint
# ============================================================================


@router.websocket("/{session_id}/ws")
async def workflow_websocket(
    websocket: WebSocket,
    session_id: str,
) -> None:
    """
    WebSocket endpoint for real-time workflow event streaming.
    Subscribes to the Redis pub/sub channel for the session and forwards
    events to the connected client as JSON messages.

    **Authentication Required**: Keycloak token via query param `?token=<api_token>`
    **Message Format** (server -> client): JSON with type, session_id, data, timestamp
    """
    # Accept the connection first so we can cleanly send JSON error responses to the client
    await websocket.accept()

    # Verify token
    try:
        user = await _verify_ws_token(websocket)
    except HTTPException as exc:
        detail: Dict[str, str] = exc.detail if isinstance(exc.detail, dict) else {}
        await websocket.send_json(
            {
                "error": detail.get("error", "AUTH_FAILED"),
                "message": detail.get("message", ""),
            }
        )
        await websocket.close()
        return

    # Verify session exists and belongs to user
    try:
        session = await session_manager.get_session(session_id)
        if session.user_id != user.get("uid"):
            await websocket.send_json(
                {"error": "ACCESS_DENIED", "message": "Session belongs to another user"}
            )
            await websocket.close()
            return
    except SessionNotFoundError:
        await websocket.send_json(
            {"error": "SESSION_NOT_FOUND", "message": "Session not found"}
        )
        await websocket.close()
        return
    # Session alive check — let frontend know if session is actively running
    active_states = {
        "created",
        "pending",
        "running",
        "clarify",
        "coding",
        "validating",
        "planning",
        "applying",
        "testing",
        "git_push",
        "ci_trigger",
        "ci_monitor",
        "human_review",
    }

    status_raw = session.status
    if hasattr(status_raw, "value"):
        status_str = str(status_raw.value).lower()
    elif hasattr(status_raw, "name"):
        status_str = str(status_raw.name).lower()
    else:
        status_str = str(status_raw).lower()
        if status_str.startswith("sessionstate."):
            status_str = status_str.split(".", 1)[1]

    # Check DB for terminal states that in-memory session might have missed
    # (e.g. when Celery updated DB to 'failed' but FastAPI in-memory is stale)
    # Only override if DB reports a TERMINAL state; for active states like
    # 'pending'/'running', the in-memory session status is more accurate.
    terminal_states = {"completed", "failed"}
    error_message_override = getattr(session, "error_message", None)
    # T-fix: diagram snapshot for clients reattaching mid-review (see below).
    diagram_status: Optional[str] = None
    diagram_artifact_key: Optional[str] = None
    try:
        from app_factory import db_provider

        db_job = await db_provider.get_generation_job(session_id)
        if db_job:
            db_status = str(db_job.get("status", "")).lower()
            if db_status in terminal_states:
                status_str = db_status
            if db_job.get("error"):
                error_message_override = db_job.get("error")
            raw_metadata: Any = db_job.get("metadata")
            if isinstance(raw_metadata, (bytes, bytearray)):
                raw_metadata = bytes(raw_metadata).decode("utf-8", "replace")
            if isinstance(raw_metadata, str):
                try:
                    raw_metadata = json.loads(raw_metadata)
                except Exception:
                    raw_metadata = None
            if isinstance(raw_metadata, dict):
                ds = raw_metadata.get("diagram_status")
                if isinstance(ds, str):
                    diagram_status = ds
                dak = raw_metadata.get("diagram_artifact_key")
                if isinstance(dak, str):
                    diagram_artifact_key = dak
    except Exception as e:
        import logging

        logging.getLogger(__name__).warning(
            f"Failed to fetch DB status for websocket: {e}"
        )

    # Phase snapshot sent on EVERY connection (fix: review gate unreachable after
    # page reload). Previously only NON-active states received a session_info
    # frame, so a client reattaching to a session parked at human_review/clarify
    # never learned the current phase and its review UI stayed hidden. Old
    # clients only act on active:false frames, so active:true frames are inert
    # for them — backward compatible.
    await websocket.send_json(
        {
            "type": "session_info",
            "session_id": session_id,
            "data": {
                "active": status_str in active_states,
                "status": status_str,
                "message": error_message_override
                or (
                    "Session is actively running"
                    if status_str in active_states
                    else "Session is not actively running"
                ),
                **({"diagram_status": diagram_status} if diagram_status else {}),
                **(
                    {"diagram_artifact_key": diagram_artifact_key}
                    if diagram_artifact_key
                    else {}
                ),
            },
        }
    )

    from main import global_broadcast

    broadcast = global_broadcast

    async def _forward_to_client(channel: str, raw_payload: str) -> None:
        """Send incoming Redis message to WebSocket client.

        Session-scoped filtering (cross-session leak fix): this forwarder is
        subscribed to BOTH ``workflow:{session_id}`` and ``workflow:global``,
        and every broadcast fans out to both channels — without filtering,
        another session's frames tear down THIS client's UI (observed live:
        an unrelated cm_verify run's SESSION_FAILED surfaced as a phantom
        "Generation Failed / exit_5" in a healthy clarify session). Every
        WorkflowEvent carries ``session_id``; drop mismatched frames and
        forward own-session + session-less platform frames.
        """
        try:
            parsed = json.loads(raw_payload)
        except Exception:
            parsed = None
        if isinstance(parsed, dict):
            sid = parsed.get("session_id")
            if sid is not None and str(sid) != str(session_id):
                return
        try:
            await websocket.send_text(raw_payload)
        except Exception:
            pass

    broadcast.subscribe(f"workflow:{session_id}", _forward_to_client)
    broadcast.subscribe("workflow:global", _forward_to_client)

    try:
        from fastapi import WebSocketDisconnect
        from datetime import datetime

        while True:
            try:
                # Wait for any incoming client messages
                data = await asyncio.wait_for(websocket.receive_json(), timeout=30.0)
                command = data.get("command")
                if command == "ping":
                    await websocket.send_json(
                        {
                            "type": "pong",
                            "session_id": session_id,
                            "data": {},
                            "timestamp": datetime.now().isoformat(),
                        }
                    )
            except asyncio.TimeoutError:
                # Send a heartbeat/ping to the client to keep connection alive
                try:
                    await websocket.send_json(
                        {
                            "type": "heartbeat",
                            "session_id": session_id,
                            "data": {},
                            "timestamp": datetime.now().isoformat(),
                        }
                    )
                except Exception:
                    break
    except WebSocketDisconnect:
        logger.info("WebSocket disconnected normally for session %s", session_id)
    except Exception as e:
        logger.warning(
            "Error in WebSocket handler for session %s: %s", session_id, str(e)
        )
    finally:
        broadcast.unsubscribe(f"workflow:{session_id}", _forward_to_client)
        broadcast.unsubscribe("workflow:global", _forward_to_client)


# ============================================================================
# Human Review Response Endpoints
# ============================================================================


class HumanReviewResponse(BaseModel):
    """Response to a human review request."""

    action: str = Field(..., description="Action: approve, clarify, or escalate")
    comment: Optional[str] = Field(
        None, description="Optional comment from the reviewer"
    )


class DiagramReexportRequest(BaseModel):
    """Body for POST /{session_id}/diagram/re-export (T3)."""

    xml: str = Field(..., description="mxGraphModel XML to store as the session diagram")


async def _enforce_cm_tool_gate(session_id: str, job: Dict[str, Any]) -> None:
    """Fail-loud gate for mixed provision+configure specs (card P0.1 §3).

    When the refined spec carries a configuration-management component but the
    project elected ``cm_tool='none'``, the platform must NOT silently degrade
    a mixed deploy to provisioning-only. Raises HTTP 409 ``CM_TOOL_REQUIRED``
    BEFORE any state transition or Celery dispatch, so the session stays in
    human review. The CM-tool election itself is resolved by reusing
    ``routers.pipeline._resolve_project_cm_tool`` (it already raises 422
    ``UNSUPPORTED_CM_TOOL`` for invalid elections and degrades to 'none' when
    the election cannot be read).
    """
    from services.spec_components import has_cm_component

    spec = job.get("refined_spec")
    if isinstance(spec, str):
        try:
            spec = json.loads(spec)
        except (ValueError, TypeError):
            spec = None
    if spec is None:
        from db.adapters.postgres_adapter import coerce_metadata_dict

        metadata = coerce_metadata_dict(job.get("metadata")) or {}
        spec = metadata.get("refined_spec")
        if isinstance(spec, str):
            try:
                spec = json.loads(spec)
            except (ValueError, TypeError):
                spec = None

    cm_components = has_cm_component(spec)
    if not cm_components:
        return

    from routers.pipeline import CM_TOOL_NONE, _resolve_project_cm_tool

    cm_tool = await _resolve_project_cm_tool(job.get("project_id"))
    if cm_tool == CM_TOOL_NONE:
        described = ", ".join(
            f"{comp.get('tool')}: {comp.get('id')}" for comp in cm_components
        )
        message = (
            f"This request includes configuration-management components "
            f"({described}) but project '{job.get('project_id')}' has elected "
            f"cm_tool='none'. Choose ansible, chef, or puppet in project "
            "settings and approve again — or revise the request to remove "
            "the configure intent. The platform will not silently degrade a "
            "mixed deploy to provisioning-only."
        )
        raise HTTPException(
            status_code=409,
            detail=error_handler.create_error_response(
                message=message,
                error_code="CM_TOOL_REQUIRED",
                status_code=409,
                details={
                    "cm_components": cm_components,
                    "project_id": job.get("project_id"),
                },
            ),
        )

    mismatched = [c for c in cm_components if c.get("tool") != cm_tool]
    if mismatched:
        # Supervisor decision Q1: allow + log. Phase 2 derives the execution
        # tool from the spec; the project election is the fallback.
        logger.info(
            "Session %s: CM component tool(s) %s differ from project election "
            "cm_tool='%s' — proceeding (election acts as fallback).",
            session_id,
            sorted({str(c.get("tool")) for c in mismatched}),
            cm_tool,
        )


# States (generation_jobs.status OR in-memory SessionState) from which a
# re-approve is legal even after an earlier dispatch: BOTH spellings occur in
# generation_jobs.status ('pending_human' mid-clarify, 'HUMAN_REVIEW' after
# finalize). Everything else (running/coding/completed/failed) blocks.
_REAPPROVABLE_STATES = frozenset({"HUMAN_REVIEW", "PENDING_HUMAN"})


@router.post(
    "/{session_id}/human-review/approve",
    response_model=dict,
    summary="Approve Human Review",
)
async def approve_review(
    session_id: str,
    request: Request,
    body: HumanReviewResponse,
    user: Dict[str, Any] = Depends(verify_access_token),
) -> Dict[str, Any]:
    """Approve a session held in human review and resume the workflow."""
    try:
        user_id = get_user_id(user)
        session = await session_manager.get_session(session_id)
        if session.user_id != user_id:
            raise HTTPException(
                status_code=403,
                detail=error_handler.create_error_response(
                    message="Access denied",
                    error_code="FORBIDDEN",
                    status_code=403,
                ),
            )
        # Kick off celery task to resume execution
        from app_factory import db_provider

        job = await db_provider.get_generation_job(session_id)

        from db.adapters.postgres_adapter import coerce_metadata_dict

        current_meta = (coerce_metadata_dict(job.get("metadata")) or {}) if job else {}

        # ------------------------------------------------------------------
        # BUG 6 — idempotency guard. A second approve for an already-approved,
        # already-dispatched session must NOT queue a duplicate generate_code
        # task (double-click / retry storm). Re-approve stays allowed when the
        # session is BACK at a reviewable gate (post-run escalation) or when
        # the dispatch marker is missing (a previous .delay() failed
        # broker-side — the 503 below tells the reviewer to approve again,
        # safely).
        # DB-truth hardening (approve→spec-loop fix): the in-memory session
        # can be stale (session_manager reconciliation leaves old statuses),
        # which stalled sessions permanently on "Already approved". The DB
        # job row is authoritative WHEN PRESENT; both HUMAN_REVIEW spellings
        # seen in generation_jobs.status count as re-approvable. Without a job
        # row (or its status) we fall back to the in-memory state as before.
        # ------------------------------------------------------------------
        raw_status = getattr(session, "status", None)
        mem_state = str(getattr(raw_status, "value", raw_status) or "").upper()
        db_state = str((job or {}).get("status") or "").upper()
        effective_state = db_state or mem_state
        already_approved = current_meta.get("human_review_decision") == "approved"
        already_dispatched = bool(current_meta.get("resume_dispatched_at"))
        if (
            already_approved
            and already_dispatched
            and effective_state not in _REAPPROVABLE_STATES
        ):
            return create_success_response(
                data=session.to_dict(),
                message="Already approved — code generation already dispatched",
            )

        # Fail-loud CM gate (card P0.1 §3) MUST run before the session leaves
        # human review: on rejection the session stays parked at HUMAN_REVIEW
        # and no Celery task is dispatched.
        if job:
            await _enforce_cm_tool_gate(session_id, job)

        # BUG 6 — capture the pre-transition state for the phase-transition
        # broadcast below (the approve route was silent on the websocket).
        pre_status = getattr(session, "status", None)
        from_state = str(getattr(pre_status, "value", pre_status) or "") or "HUMAN_REVIEW"
        session = await session_manager.transition_session(
            session_id=session_id,
            to_state=SessionState.CODING,
            reason=f"Approved: {body.comment or 'no comment'}",
        )

        if job:
            # ------------------------------------------------------------------
            # Persist the human decision ON the generation job (QA VFY-1.7e,
            # completing QA FINDING A). Nothing recorded that the reviewer said
            # "GO", so the replayed Celery task restarted the graph at CLARIFY
            # and re-asked the very same clarification questions forever.
            # The worker turns metadata["human_review_decision"] == "approved"
            # into metadata["skip_clarify"]=True (celery_worker.normalize_skip_
            # clarify) which makes the graph builder route START straight to
            # "coding".
            # Lost-update guard (kanban t_4a784ef9): stamp via the ATOMIC
            # SQL-side merge helper. The old read-modify-write shipped a
            # whole-metadata snapshot that concurrent diagram/coding writers
            # could interleave with — approve stamps vanished that way.
            # ------------------------------------------------------------------
            from datetime import datetime, timezone

            from db.adapters.postgres_adapter import coerce_metadata_dict

            try:
                stamp_patch: Dict[str, Any] = {
                    "human_review_decision": "approved",
                    "human_review_decided_at": datetime.now(timezone.utc).isoformat(),
                    "human_review_action": body.action,
                }
                # T3: snapshot the generated diagram key on approval (the
                # artifact stays at its fixed object path; the stamp records
                # WHICH diagram the reviewer approved).
                current_meta = coerce_metadata_dict(job.get("metadata")) or {}
                diagram_key = current_meta.get("diagram_artifact_key")
                if diagram_key:
                    stamp_patch["approved_diagram_key"] = diagram_key
                await db_provider.merge_generation_job_metadata(
                    session_id, stamp_patch
                )
            except Exception as metadata_error:
                # Bookkeeping must NEVER abort the approve: the queued task has
                # to fire regardless (worst case the workflow simply behaves as
                # it did before this fix).
                logger.warning(
                    "Failed to persist human review decision for session %s: %s",
                    session_id,
                    str(metadata_error),
                )

            from celery_worker import generate_code_as_celery_task

            # BUG 6 — dispatch-failure safety: a broker outage must produce an
            # ACTIONABLE error and leave the session recoverable. The decision
            # stamp is already recorded; because resume_dispatched_at is only
            # written AFTER a successful .delay(), the idempotency guard above
            # lets the reviewer approve again (CODING->CODING is a legal retry
            # transition) and the task queues for real this time.
            try:
                generate_code_as_celery_task.delay(
                    job_id=session_id,
                    prompt=job.get("prompt", ""),
                    model=job.get("model", ""),
                    provider=job.get("provider", "aws"),
                    project_id=job.get("project_id"),
                    user_id=user_id,
                    base_job_id=None,
                    model_config_id=job.get("model_config_id"),
                )
            except Exception as dispatch_error:
                logger.error(
                    "Resume dispatch failed for session %s: %s",
                    session_id,
                    str(dispatch_error),
                )
                raise HTTPException(
                    status_code=503,
                    detail=error_handler.create_error_response(
                        message=(
                            "Approval recorded, but the code-generation task could "
                            "not be queued (task broker unreachable). Approve again "
                            "to retry — the platform will not double-dispatch."
                        ),
                        error_code="RESUME_DISPATCH_FAILED",
                        status_code=503,
                    ),
                )

            # Dispatch marker (best-effort): closes the idempotency window.
            try:
                from datetime import datetime, timezone

                await db_provider.merge_generation_job_metadata(
                    session_id,
                    {"resume_dispatched_at": datetime.now(timezone.utc).isoformat()},
                )
            except Exception as marker_error:
                logger.warning(
                    "Failed to persist resume-dispatch marker for session %s: %s",
                    session_id,
                    str(marker_error),
                )

            # BUG 6 — the approve transition itself broadcasts NOTHING over the
            # websocket, so clients sat parked on the review screen until the
            # worker's first phase event (minutes later, if ever). Emit the
            # transition frame HERE (best-effort, re-export-route precedent):
            # every listener advances to CODING immediately.
            try:
                from main import global_broadcast

                global_broadcast.broadcast_phase_transition(
                    session_id, from_state, "CODING"
                )
            except Exception as broadcast_error:
                logger.warning(
                    "Failed to broadcast approve transition for session %s: %s",
                    session_id,
                    str(broadcast_error),
                )

        return create_success_response(
            data=session.to_dict(),
            message="Session approved — resuming workflow",
        )
    except SessionNotFoundError:
        raise HTTPException(
            status_code=404,
            detail=error_handler.create_error_response(
                message="Session not found",
                error_code="SESSION_NOT_FOUND",
                status_code=404,
            ),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to approve session: {str(e)}")
        error_response = error_handler.create_error_response(
            message="Failed to approve session",
            error_code="INTERNAL_ERROR",
            status_code=500,
        )
        raise HTTPException(status_code=500, detail=error_response)


@router.post(
    "/{session_id}/human-review/clarify",
    response_model=dict,
    summary="Request Clarification",
)
async def clarify_review(
    session_id: str,
    request: Request,
    body: HumanReviewResponse,
    user: Dict[str, Any] = Depends(verify_access_token),
) -> Dict[str, Any]:
    """Reject a session in human review and send it back for clarification."""
    try:
        user_id = get_user_id(user)
        session = await session_manager.get_session(session_id)
        if session.user_id != user_id:
            raise HTTPException(
                status_code=403,
                detail=error_handler.create_error_response(
                    message="Access denied",
                    error_code="FORBIDDEN",
                    status_code=403,
                ),
            )
        session = await session_manager.transition_session(
            session_id=session_id,
            to_state=SessionState.CLARIFY,
            reason=f"Clarification requested: {body.comment or 'no comment'}",
            metadata={"review_feedback": body.comment},
        )

        # Kick off celery task to resume execution
        from app_factory import db_provider

        job = await db_provider.get_generation_job(session_id)
        if job:
            from celery_worker import generate_code_as_celery_task

            generate_code_as_celery_task.delay(
                job_id=session_id,
                prompt=job.get("prompt", ""),
                model=job.get("model", ""),
                provider=job.get("provider", "aws"),
                project_id=job.get("project_id"),
                user_id=user_id,
                base_job_id=None,
                model_config_id=job.get("model_config_id"),
            )

        return create_success_response(
            data=session.to_dict(),
            message="Session sent back for clarification",
        )
    except SessionNotFoundError:
        raise HTTPException(
            status_code=404,
            detail=error_handler.create_error_response(
                message="Session not found",
                error_code="SESSION_NOT_FOUND",
                status_code=404,
            ),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to clarify session: {str(e)}")
        error_response = error_handler.create_error_response(
            message="Failed to clarify session",
            error_code="INTERNAL_ERROR",
            status_code=500,
        )
        raise HTTPException(status_code=500, detail=error_response)


@router.patch(
    "/{session_id}/diagram/re-export",
    response_model=dict,
    summary="Re-export Diagram (PATCH)",
)
@router.post(
    "/{session_id}/diagram/re-export",
    response_model=dict,
    summary="Re-export Diagram",
)
async def reexport_diagram(
    session_id: str,
    body: DiagramReexportRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
) -> Dict[str, Any]:
    """Store hand-edited mxGraphModel XML as the session's diagram (T3).

    Registered for PATCH per the card spec, with POST kept as an alias.
    Hand-edited fragments are normalized to a full mxfile document before
    upload; a best-effort SVG preview rides along as design.svg.

    Mirrors approve_review conventions: ownership check, direct-await MinIO
    upload to the SAME fixed object path (overwrite), read-modify-write
    metadata stamp, and a second diagram_ready broadcast.
    """
    try:
        user_id = get_user_id(user)
        session = await session_manager.get_session(session_id)
        if session.user_id != user_id:
            raise HTTPException(
                status_code=403,
                detail=error_handler.create_error_response(
                    message="Access denied",
                    error_code="FORBIDDEN",
                    status_code=403,
                ),
            )

        from config.storage_config import storage_config

        xml_bytes = body.xml.encode("utf-8")
        if not body.xml.strip():
            error_response = error_handler.create_error_response(
                message="xml must not be empty",
                error_code="VALIDATION_ERROR",
                status_code=400,
            )
            raise HTTPException(status_code=400, detail=error_response)
        if len(xml_bytes) > storage_config.ARTIFACT_MAX_SIZE:
            error_response = error_handler.create_error_response(
                message="xml exceeds maximum artifact size",
                error_code="PAYLOAD_TOO_LARGE",
                status_code=400,
            )
            raise HTTPException(status_code=400, detail=error_response)

        from app_factory import db_provider
        from modules.artifact_store.minio_client import minio_client
        from services.aws4_styles import upgrade_aws4_xml
        from services.diagram_render import normalize_drawio_document, render_svg

        # A hand-edited fragment must become a full mxfile document; an
        # unparseable payload degrades to 400 (see except ValueError below).
        # Bare aws4 service shapes are rewritten to the canonical
        # resourceIcon;resIcon= wrapper so logos render (see aws4_styles).
        document = normalize_drawio_document(upgrade_aws4_xml(body.xml))

        object_name = f"diagrams/{session_id}/design.drawio"
        key = await minio_client.upload_artifact(
            bucket_name=storage_config.MINIO_ARTIFACTS_BUCKET,
            object_name=object_name,
            data=document.encode("utf-8"),
            content_type="application/xml",
        )

        # Best-effort SVG preview — never fails the re-export.
        svg_key: Optional[str] = None
        try:
            svg_key = await minio_client.upload_artifact(
                bucket_name=storage_config.MINIO_ARTIFACTS_BUCKET,
                object_name=f"diagrams/{session_id}/design.svg",
                data=render_svg(document),
                content_type="image/svg+xml",
            )
        except Exception as svg_error:
            logger.warning(
                "Failed to render/upload diagram svg for session %s: %s",
                session_id,
                str(svg_error),
            )

        # Atomic merge stamp (kanban t_4a784ef9): SQL-side jsonb merge —
        # this writer can neither erase nor be erased by concurrent writers,
        # so no read-modify-write snapshot is shipped any more.
        try:
            from datetime import datetime, timezone

            stamp_patch: Dict[str, Any] = {
                "diagram_artifact_key": key,
                "diagram_status": "ready",
                "diagram_generated_at": datetime.now(timezone.utc).isoformat(),
            }
            stamp_pops = ["diagram_error"]
            # Stale-svg guard — a failed render must not leave the previous
            # design's svg key pointing at overwritten drawio.
            if svg_key:
                stamp_patch["diagram_svg_key"] = svg_key
            else:
                stamp_pops.append("diagram_svg_key")
            await db_provider.merge_generation_job_metadata(
                session_id, stamp_patch, tuple(stamp_pops)
            )
        except Exception as metadata_error:
            # Bookkeeping must NEVER abort the re-export (approve-route precedent).
            logger.warning(
                "Failed to persist diagram re-export stamp for session %s: %s",
                session_id,
                str(metadata_error),
            )

        try:
            from main import global_broadcast

            global_broadcast.broadcast_diagram_ready(
                session_id,
                artifact_key=key,
                status="ready",
                **({"svg_key": svg_key} if svg_key else {}),
            )
        except Exception as broadcast_error:
            logger.warning(
                "Failed to broadcast diagram_ready for session %s: %s",
                session_id,
                str(broadcast_error),
            )

        return create_success_response(
            data={"artifact_key": key, "svg_key": svg_key},
            message="Diagram re-exported",
        )
    except SessionNotFoundError:
        raise HTTPException(
            status_code=404,
            detail=error_handler.create_error_response(
                message="Session not found",
                error_code="SESSION_NOT_FOUND",
                status_code=404,
            ),
        )
    except HTTPException:
        raise
    except ValueError as e:
        logger.error(f"Unparseable diagram XML in re-export: {str(e)}")
        error_response = error_handler.create_error_response(
            message="xml is not parseable drawio XML",
            error_code="VALIDATION_ERROR",
            status_code=400,
        )
        raise HTTPException(status_code=400, detail=error_response)
    except Exception as e:
        logger.error(f"Failed to re-export diagram: {str(e)}")
        error_response = error_handler.create_error_response(
            message="Failed to re-export diagram",
            error_code="INTERNAL_ERROR",
            status_code=500,
        )
        raise HTTPException(status_code=500, detail=error_response)



@router.get(
    "/{session_id}/diagram", response_model=dict, summary="Get Session Diagram"
)
async def get_diagram(
    session_id: str, user: Dict[str, Any] = Depends(verify_access_token)
) -> Dict[str, Any]:
    """Serve the session's architecture diagram (T4).

    Single source for the DesignReviewPanel: status + metadata + (when
    ready) the mxGraphModel XML. The MinIO object path is FIXED — no
    client-supplied key is ever accepted (path-traversal safety).
    Ownership check mirrors get_workflow_code; metadata coercion mirrors
    the re-export route (dict | JSON string | bytes).
    """
    try:
        user_id = get_user_id(user)
        session = await session_manager.get_session(session_id)
        if session.user_id != user_id:
            raise HTTPException(
                status_code=403,
                detail=error_handler.create_error_response(
                    message="Access denied",
                    error_code="FORBIDDEN",
                    status_code=403,
                ),
            )

        from app_factory import db_provider
        from config.storage_config import storage_config
        from modules.artifact_store.minio_client import minio_client

        job = await db_provider.get_generation_job(session_id)
        raw_metadata: Any = job.get("metadata") if job else None
        if isinstance(raw_metadata, (bytes, bytearray)):
            raw_metadata = bytes(raw_metadata).decode("utf-8", "replace")
        if isinstance(raw_metadata, str):
            try:
                raw_metadata = json.loads(raw_metadata)
            except Exception:
                raw_metadata = None
        if not isinstance(raw_metadata, dict):
            raw_metadata = {}

        status = raw_metadata.get("diagram_status") or "pending"
        artifact_key = raw_metadata.get("diagram_artifact_key")
        error = raw_metadata.get("diagram_error")
        xml: Optional[str] = None

        if status == "ready":
            # Fixed object path only — never a client-supplied key.
            try:
                payload = await minio_client.download_artifact(
                    bucket_name=storage_config.MINIO_ARTIFACTS_BUCKET,
                    object_name=f"diagrams/{session_id}/design.drawio",
                )
                xml = (
                    payload.decode("utf-8", "replace")
                    if isinstance(payload, (bytes, bytearray))
                    else str(payload)
                )
            except Exception as download_error:
                logger.warning(
                    "Failed to download diagram artifact for session %s: %s",
                    session_id,
                    str(download_error),
                )
                status = "error"
                error = "artifact missing"
                xml = None

        return create_success_response(
            data={
                "status": status,
                "artifact_key": artifact_key,
                "error": error,
                **({"xml": xml} if xml is not None else {}),
            }
        )
    except SessionNotFoundError:
        raise HTTPException(
            status_code=404,
            detail=error_handler.create_error_response(
                message="Session not found",
                error_code="SESSION_NOT_FOUND",
                status_code=404,
            ),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to get session diagram: {str(e)}")
        error_response = error_handler.create_error_response(
            message="Failed to get session diagram",
            error_code="INTERNAL_ERROR",
            status_code=500,
        )
        raise HTTPException(status_code=500, detail=error_response)


@router.post(
    "/{session_id}/human-review/escalate",
    response_model=dict,
    summary="Escalate Human Review",
)
async def escalate_review(
    session_id: str,
    request: Request,
    body: HumanReviewResponse,
    user: Dict[str, Any] = Depends(verify_access_token),
) -> Dict[str, Any]:
    """Escalate a session from human review to an error/escalation state."""
    try:
        user_id = get_user_id(user)
        session = await session_manager.get_session(session_id)
        if session.user_id != user_id:
            raise HTTPException(
                status_code=403,
                detail=error_handler.create_error_response(
                    message="Access denied",
                    error_code="FORBIDDEN",
                    status_code=403,
                ),
            )
        session = await session_manager.transition_session(
            session_id=session_id,
            to_state=SessionState.ESCALATE,
            reason=f"Escalated: {body.comment or 'no comment'}",
            metadata={"review_feedback": body.comment},
        )
        return create_success_response(
            data=session.to_dict(),
            message="Session escalated",
        )
    except SessionNotFoundError:
        raise HTTPException(
            status_code=404,
            detail=error_handler.create_error_response(
                message="Session not found",
                error_code="SESSION_NOT_FOUND",
                status_code=404,
            ),
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to escalate session: {str(e)}")
        error_response = error_handler.create_error_response(
            message="Failed to escalate session",
            error_code="INTERNAL_ERROR",
            status_code=500,
        )
        raise HTTPException(status_code=500, detail=error_response)
