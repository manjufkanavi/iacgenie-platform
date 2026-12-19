# SPDX-License-Identifier: MPL-2.0
"""POST /api/prompt-suggestions — LLM-backed autocomplete for the GeneratorUI landing.

Endpoint contract (§4.1):
  Request: {"prompt": str (1–500 chars), "project_id": Optional[str], "model_config_id": Optional[str]}
  Response 200: {"suggestions": [...], "degraded": null|"no_model_config"|"model_error"|"timeout"|"malformed_json"}
  Errors: 401 unauthenticated · 422 prompt missing/empty/>500 chars (Pydantic)

Design decisions (§4.1):
  - 200 + degraded reason instead of 503 for no-model/model-error/timeout/malformed: frontend's local-catalog
    fallback is a legitimate product state, not a server fault; a 503 would invite retry/backoff logic and
    pollute error monitoring for a configuration state.
  - project_id/model_config_id optional extensions of mission's minimal {prompt} body — model_configs rows are
    per-user AND per-project (postgres_adapter.py:1171–1174), no user-global default exists. GeneratorUI always
    has currentProjectId on the landing screen (:1153 guard), so happy path always sends it.
  - Category enum is closed Literal — invalid model output dropped item-wise, never surfaced.

Auth: CurrentUser Annotated pattern (llm_health.py:232) → 401 automatic without token.
Model config resolution: verbatim copy of workflow.py:304–335 pattern with lazy db_provider import.
"""

from typing import Annotated, Any, Literal, Optional

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from llm.model_config import normalize_db_model_config
from middleware.auth_middleware import verify_access_token
from services.prompt_suggestions import generate_prompt_suggestions

router = APIRouter(tags=["prompt-suggestions"])

# ============================================================================
# Pydantic Models (inline, matching routers/workflow.py:97-style BaseModel + Field)
# ============================================================================


class PromptSuggestionRequest(BaseModel):
    """Request body for POST /api/prompt-suggestions."""

    prompt: str = Field(..., min_length=1, max_length=500, description="User's partial infrastructure prompt")
    project_id: Optional[str] = Field(None, description="Project ID (scopes model-config lookup)")
    model_config_id: Optional[str] = Field(None, description="Pin a specific model config row")


class PromptSuggestion(BaseModel):
    """Single suggestion item."""

    label: str
    template: str
    category: Literal["network", "compute", "storage", "database", "security", "observability", "config-mgmt", "mixed"]


class PromptSuggestionResponse(BaseModel):
    """Response body for POST /api/prompt-suggestions."""

    suggestions: list[PromptSuggestion]
    degraded: Optional[str] = Field(None, description="null | 'no_model_config' | 'model_error' | 'timeout' | 'malformed_json'")


# ============================================================================
# Auth Dependency
# ============================================================================

CurrentUser = Annotated[dict[str, Any], Depends(verify_access_token)]

# ============================================================================
# Endpoint
# ============================================================================


@router.post("/api/prompt-suggestions", response_model=PromptSuggestionResponse)
async def create_prompt_suggestions(body: PromptSuggestionRequest, user: CurrentUser) -> PromptSuggestionResponse:
    """Generate LLM-backed infrastructure prompt suggestions.

    Flow (§2 BACKEND handler flow):
      1. Strip prompt; if empty after strip → 200 {"suggestions": [], "degraded": None} (lenient; frontend fires at ≥2 chars)
      2. Resolve model config — verbatim copy of workflow.py:304–335 pattern:
         - model_config_id + project_id → get_model_config(uid=user_id, project_id=..., config_id=...) → normalize_db_model_config
         - else project_id → list_model_configs(uid=user_id, project_id=...) → first row → normalize
         - wrap each in try/except → warning log (workflow.py:319–322 style)
      3. No config resolved (or normalize yields no base_url/model_name) → 200 {"suggestions": [], "degraded": "no_model_config"}
      4. Else suggestions, reason = await generate_prompt_suggestions(prompt, model_config) → 200 {"suggestions": suggestions, "degraded": reason}
    """
    from middleware.auth_middleware import get_user_id

    user_id = get_user_id(user)
    prompt = body.prompt.strip()

    # Step 1: Empty after strip → 200 empty (lenient; frontend only fires at ≥2 chars)
    if not prompt:
        return PromptSuggestionResponse(suggestions=[], degraded=None)

    # Step 2: Resolve model config (verbatim copy of workflow.py:304–335)
    model_config = None

    if body.model_config_id:
        try:
            from app_factory import db_provider  # lazy: keeps tests able to patch app_factory.db_provider

            cfg = await db_provider.get_model_config(
                uid=user_id,
                project_id=body.project_id or "",
                config_id=body.model_config_id,
            )
            if cfg:
                # Shared normaliser — lifts the nested base_url that get_model_config() hides under metadata.config
                model_config = normalize_db_model_config(cfg)
        except Exception as e:
            import logging

            logging.getLogger(__name__).warning(f"Failed to load model_config {body.model_config_id}: {e}")

    # Fall back: try to find first valid config for the project
    if not model_config and body.project_id:
        try:
            from app_factory import db_provider

            configs = await db_provider.list_model_configs(
                uid=user_id, project_id=body.project_id or ""
            )
            if configs:
                model_config = normalize_db_model_config(configs[0])
        except Exception as e:
            import logging

            logging.getLogger(__name__).warning(f"Failed to list model configs: {e}")

    # Step 3: No config resolved → 200 degraded
    if not model_config:
        return PromptSuggestionResponse(suggestions=[], degraded="no_model_config")

    # Step 4: Call service (top-level import above enables test patching of router-namespace name)
    suggestions, degraded_reason = await generate_prompt_suggestions(prompt, model_config)

    return PromptSuggestionResponse(suggestions=suggestions, degraded=degraded_reason)
