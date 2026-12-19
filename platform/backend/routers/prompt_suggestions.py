# SPDX-License-Identifier: MPL-2.0
"""POST /api/prompt-suggestions — LLM-backed autocomplete for the GeneratorUI landing.

Endpoint contract (§4.1):
  Request: {"prompt": str (1–500 chars), "project_id": Optional[str], "model_config_id": Optional[str], "provider": Optional[str] (aws|gcp|azure), "cm_tool": Optional[str] (none|ansible|chef|puppet), "output_type": Optional[str] (opentofu|docker|kubernetes)}
  Response 200: {"suggestions": [...], "degraded": null|"no_model_config"|"model_error"|"timeout"|"malformed_json"}
  Errors: 401 unauthenticated · 422 prompt missing/empty/>500 chars (Pydantic)
  Instant tier (card T5): POST /api/prompt-suggestions/instant — zero-LLM suggestions from the local catalog
    (platform/data/catalog/services.json). Response 200: {"suggestions": [...], "degraded": null|"no_catalog"}

Design decisions (§4.1):
  - 200 + degraded reason instead of 503 for no-model/model-error/timeout/malformed: frontend's local-catalog
    fallback is a legitimate product state, not a server fault; a 503 would invite retry/backoff logic and
    pollute error monitoring for a configuration state.
  - project_id/model_config_id optional extensions of mission's minimal {prompt} body — model_configs rows are
    per-user AND per-project (postgres_adapter.py:1171–1174), no user-global default exists. GeneratorUI always
    has currentProjectId on the landing screen (:1153 guard), so happy path always sends it.
  - Category enum is closed Literal — invalid model output dropped item-wise, never surfaced.
  - Preference resolution (card T1 / campaign doc §4.3): provider/cm_tool/output_type are optional UX hints.
    Precedence (first wins): cm_tool = client hint > project row (routers.pipeline._resolve_project_cm_tool) > 'none';
    provider = project row (projects.cloud) > client hint > 'aws'; output_type = client hint > 'opentofu' (no
    server-side source exists). Hints normalized via strip().lower(); values outside the allowed set are treated as
    ABSENT (lenient — never 422 on a typo). Project-row reads degrade to hint/default on ANY fault (including the
    HTTPException 422 from a corrupt cm election) and happen only after model-config resolution succeeds.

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
    provider: Optional[str] = Field(None, description="Cloud provider UX hint: aws|gcp|azure (project row projects.cloud wins when readable)")
    cm_tool: Optional[str] = Field(None, description="Configuration-management UX hint: none|ansible|chef|puppet (resolved from project row when absent)")
    output_type: Optional[str] = Field(None, description="Output type UX hint: opentofu|docker|kubernetes")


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
# Preference resolution (card T1 / campaign doc §4.3)
# ============================================================================

_VALID_PROVIDERS = ("aws", "gcp", "azure")                # mirrors projects.cloud CHECK (migration 013) + frontend CloudProvider
_VALID_CM_TOOLS = ("none", "ansible", "chef", "puppet")   # mirrors projects.cm_tool (migration 019) + cm_runner.SUPPORTED_CM_TYPES + 'none'
_VALID_OUTPUT_TYPES = ("opentofu", "docker", "kubernetes")  # mirrors frontend OutputType
DEFAULT_PROVIDER_CLOUD = "aws"
DEFAULT_CM_TOOL = "none"
DEFAULT_OUTPUT_TYPE = "opentofu"

_PROJECT_CLOUD_SQL = "SELECT cloud FROM projects WHERE id = %(project_id)s"


def _valid_hint(value: Optional[str], allowed: tuple[str, ...]) -> Optional[str]:
    """Strip+lowercase a client hint; None when absent or not in `allowed` (lenient: typos are ignored, never 422)."""
    if not isinstance(value, str):
        return None
    v = value.strip().lower()
    return v if v in allowed else None


async def _resolve_project_cloud(project_id: str) -> Optional[str]:
    """Read projects.cloud ('aws'|'gcp'|'azure'); None when unreadable or unknown.

    Mirrors routers.pipeline._resolve_project_cm_tool: shared _current_adapter()
    acquisition + cm_runner.row_to_dict row-shape mapping, degrading to None on ANY
    fault (no DB, pre-migration-013 column, unknown project, driver surprise).
    """
    import logging

    try:
        from routers.pipeline import _current_adapter  # lazy: keeps this router import-light
        from services.cm_runner import row_to_dict      # lazy: driver-shape mapper

        adapter = _current_adapter()
        if adapter is None:
            return None

        result = adapter.execute_query(_PROJECT_CLOUD_SQL, {"project_id": project_id})
        if hasattr(result, "__await__"):
            result = await result

        rows: list[Any] = []
        if result is None:
            pass
        elif isinstance(result, (list, tuple)):
            rows = list(result)
        else:
            fetch_all = getattr(result, "fetchall", None)
            if callable(fetch_all):
                try:
                    rows = list(fetch_all())
                except TypeError:
                    rows = []
            else:
                rows = [result]

        if not rows:
            return None
        value = row_to_dict(rows[0], ("cloud",)).get("cloud")
        value = str(value or "").strip().lower()
        return value if value in _VALID_PROVIDERS else None
    except Exception as e:  # noqa: BLE001 - a preference read must never break suggestions
        logging.getLogger(__name__).warning(f"projects.cloud resolution failed for {project_id}: {e}")
        return None


async def _resolve_preferences(
    provider_hint: Optional[str],
    cm_tool_hint: Optional[str],
    output_type_hint: Optional[str],
    project_id: Optional[str],
) -> dict[str, str]:
    """Resolve (provider, cm_tool, output_type) for the suggestion persona.

    Precedence (card T1): cm_tool = client hint > project row > 'none';
    provider = project row (projects.cloud) > client hint > 'aws';
    output_type = client hint > 'opentofu'. Project-row reads never raise.
    """
    import logging

    provider = _valid_hint(provider_hint, _VALID_PROVIDERS)
    cm_tool = _valid_hint(cm_tool_hint, _VALID_CM_TOOLS)
    output_type = _valid_hint(output_type_hint, _VALID_OUTPUT_TYPES) or DEFAULT_OUTPUT_TYPE

    # cm_tool: client hint wins; the project row fills in when the hint is absent.
    if cm_tool is None and project_id:
        try:
            from routers.pipeline import _resolve_project_cm_tool  # lazy: same style as app_factory.db_provider below

            resolved = await _resolve_project_cm_tool(project_id)
            if resolved in _VALID_CM_TOOLS:
                cm_tool = resolved
        except Exception as e:  # noqa: BLE001 - includes HTTPException 422 from a corrupt election: degrade, never surface
            logging.getLogger(__name__).warning(f"cm_tool resolution failed for {project_id}: {e}")

    # provider: the project row wins when readable; the client hint fills in otherwise.
    if project_id:
        cloud = await _resolve_project_cloud(project_id)
        if cloud:
            provider = cloud

    return {
        "provider": provider or DEFAULT_PROVIDER_CLOUD,
        "cm_tool": cm_tool or DEFAULT_CM_TOOL,
        "output_type": output_type,
    }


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
      4. Resolve user preferences (provider / cm_tool / output_type) — client hints vs project row per the
         precedence table in the module docstring; project-row reads never raise (degrade to hint/default)
      5. Else suggestions, reason = await generate_prompt_suggestions(prompt, model_config, provider=..., cm_tool=...,
         output_type=...) → 200 {"suggestions": suggestions, "degraded": reason}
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

    # Step 4: Resolve user preferences (cloud provider, CM tool, output type)
    prefs = await _resolve_preferences(
        provider_hint=body.provider,
        cm_tool_hint=body.cm_tool,
        output_type_hint=body.output_type,
        project_id=body.project_id,
    )

    # Step 5: Call service (top-level import above enables test patching of router-namespace name)
    suggestions, degraded_reason = await generate_prompt_suggestions(
        prompt,
        model_config,
        provider=prefs["provider"],
        cm_tool=prefs["cm_tool"],
        output_type=prefs["output_type"],
    )

    return PromptSuggestionResponse(suggestions=suggestions, degraded=degraded_reason)


@router.post("/api/prompt-suggestions/instant", response_model=PromptSuggestionResponse)
async def create_instant_prompt_suggestions(body: PromptSuggestionRequest, user: CurrentUser) -> PromptSuggestionResponse:
    """Zero-LLM tier-1 suggestions from the catalog. degraded='no_catalog' when the artifact is missing/corrupt."""
    prompt = body.prompt.strip()
    if not prompt:
        return PromptSuggestionResponse(suggestions=[], degraded=None)   # same lenient step as T1
    prefs = await _resolve_preferences(                                   # D4 — same semantics as T1
        provider_hint=body.provider, cm_tool_hint=body.cm_tool,
        output_type_hint=body.output_type, project_id=body.project_id,
    )
    from services.suggestion_index import suggest_instant                 # lazy: keeps router import-light, matches house style
    items, reason = suggest_instant(prompt, provider=prefs["provider"], cm_tool=prefs["cm_tool"])
    return PromptSuggestionResponse(suggestions=[PromptSuggestion(**i) for i in items], degraded=reason)
