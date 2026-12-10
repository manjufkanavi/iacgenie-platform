# SPDX-License-Identifier: MPL-2.0
"""Architect API (EVOLUTION-PLAN F3.2 read half, EXTENDED by F3.3).

The F3.2 verbs below are read-only: "show me the menu and show me what it would
render". A preview that cannot persist anything is the safest possible surface to
hand to a UI early, and it stayed exactly as shipped. F3.3 adds the WRITE half -
sessions, options and selection - in the dedicated section further down, so the
two generations of endpoints never entangle.

==============================================================
``GET  /api/architect/recipes``
        The whole curated catalog: intents, parameter contracts, variant menus
        and the template files behind each variant.
``GET  /api/architect/recipes/{slug}``
        One recipe, or a 404 that says so plainly.
``POST /api/architect/recipes/{slug}/render-preview``
        Validate parameters and return the rendered OpenTofu files - in memory,
        with nothing written to disk and no row inserted.
==============================================================

HOUSE STYLE NOTES
-----------------
The auth dependency is the very same :func:`~middleware.auth_middleware.
verify_access_token` used by :mod:`routers.cloud_credentials`, so overriding it in
tests (``app.dependency_overrides``) neutralises Keycloak for the whole suite.
Request/response models live in this module, as in every sibling router.

PARAMETER FAULTS ANSWER 422 WITH A FLAT ``errors`` ARRAY
--------------------------------------------------------
Form widgets need every complaint at once, so validation failures return
``{"errors": [...]}`` at the TOP LEVEL of the response body rather than buried in
FastAPI's usual ``detail`` envelope. That shape is produced with an explicit
:class:`~fastapi.responses.JSONResponse` instead of ``HTTPException``, which would
wrap the list one level deeper and force every client to unwrap it twice.

PREVIEW IS PREVIEW
------------------
``render_variant`` is pure: it reads templates from the repository checkout and
returns strings. Nothing is written, no database is consulted, and the response
says so (``preview_only: true``). Materialising artifacts is F3.6's job, and
keeping that responsibility out of this endpoint is what guarantees a previewed
proposal and an applied proposal come from the same code path.

=====================================================================
F3.3 - THE AGENT HALF (WRITE PATH)
=====================================================================
``POST /api/architect/sessions``
        Run the Architect agent over a prompt and return the whole proposal:
        classified intent, ranked options with rendered-file COUNTS, structural
        validation verdicts and best-effort cost figures. Executed SYNCHRONOUSLY
        inside the request: the heuristic path is microseconds, and the optional
        LLM path carries its own timeouts - queueing this behind a worker would
        buy latency, not reliability.
``GET  /api/architect/sessions/{session_id}``
        One proposal with its options. An unknown id answers 404, plainly.
``GET  /api/architect/sessions/{session_id}/options``
        The options alone - the comparison grid's data source.
``POST /api/architect/sessions/{session_id}/select``
        Choose an option; the response carries the rendered files and normalized
        parameters that feed the Generator (F3.4+). Marks the session ``selected``.

HONEST PERSISTENCE FLAGS
------------------------
Without a configured database the agent still proposes - into a process-local
store - and every response says ``persisted: false``. Claiming durability that
did not happen is how a demo turns into a lost-work incident.
"""

from __future__ import annotations

import logging

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator

from middleware.auth_middleware import verify_access_token
from services.architect import (
    CatalogError,
    ParamValidationError,
    catalog_summary,
    get_recipe,
    load_catalog,
    render_variant,
)
from services.architect.agent import ArchitectAgent, get_agent

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/architect", tags=["architect"])


# ---------------------------------------------------------------------------
# Request models (house style: defined next to the endpoints that use them)
# ---------------------------------------------------------------------------


class RenderPreviewRequest(BaseModel):
    """Parameters for one variant of one recipe."""

    variant_key: str = Field(
        ...,
        min_length=1,
        description="Variant within the recipe, e.g. 'ecs-fargate'.",
    )
    params: Dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Recipe parameters. Required fields must be present; optional fields "
            "fall back to the schema defaults declared in the recipe manifest."
        ),
    )


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------


def _recipe_view(recipe: Dict[str, Any]) -> Dict[str, Any]:
    """Strip a manifest down to the fields a client is allowed to see.

    Internal bookkeeping never leaks: the manifest is a repository artefact, and
    echoing arbitrary extra keys would couple the API contract to file layout.
    """
    return {
        "slug": recipe["slug"],
        "intent_class": recipe["intent_class"],
        "title": recipe["title"],
        "description": recipe.get("description", ""),
        "param_schema": recipe["param_schema"],
        "variants": [
            {
                "key": variant["key"],
                "title": variant["title"],
                "badges": list(variant.get("badges") or []),
                "notes": variant.get("notes", ""),
            }
            for variant in recipe["variants"]
        ],
        "template_files": list(recipe["template_files"]),
    }


def _recipe_not_found(slug: str) -> HTTPException:
    return HTTPException(status_code=404, detail="recipe not found")


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/recipes")
async def list_recipes(
    user: Dict[str, Any] = Depends(verify_access_token),
) -> Dict[str, Any]:
    """Every curated recipe, with its parameter contract and variant menu.

    The catalog is read straight from the repository checkout on every call -
    there is no cache to invalidate and no database row that could drift away from
    the templates actually shipped. ``summary`` repeats the aggregate counts so a
    dashboard can render a header without counting client-side.
    """
    recipes = [_recipe_view(item) for item in load_catalog()]
    return {"recipes": recipes, "summary": catalog_summary(), "count": len(recipes)}


@router.get("/recipes/{slug}")
async def retrieve_recipe(
    slug: str,
    user: Dict[str, Any] = Depends(verify_access_token),
) -> Dict[str, Any]:
    """One recipe by slug.

    Raises:
        HTTPException: 404 with ``{"detail": "recipe not found"}`` when the catalog
            holds no such slug. A miss is answered honestly rather than with an
            empty shell the client would have to interpret.
    """
    recipe = get_recipe(slug)
    if recipe is None:
        raise _recipe_not_found(slug)
    return _recipe_view(recipe)


@router.post("/recipes/{slug}/render-preview")
async def preview_render(
    slug: str,
    body: RenderPreviewRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
) -> Any:
    """Render one variant's OpenTofu files for the supplied parameters.

    Returns:
        ``{"slug", "variant_key", "files", "params_normalized", "variant",
        "preview_only": true}`` where ``files`` maps repository-relative paths to
        rendered content.

    Raises:
        HTTPException: 404 for an unknown recipe or variant.
        JSONResponse: 422 with a flat ``{"errors": [...]}`` body whenever the
            parameters violate the recipe's schema (or a template asks for a
            parameter nobody declared).
    """
    try:
        rendered = render_variant(slug, body.variant_key, body.params)
    except ParamValidationError as exc:
        logger.info(
            "render-preview rejected for '%s/%s': %s",
            slug,
            body.variant_key,
            "; ".join(exc.errors[:3]),
        )
        return JSONResponse(
            status_code=422,
            content={"errors": exc.errors, "count": len(exc.errors)},
        )
    except CatalogError as exc:
        message = str(exc)
        lowered = message.lower()
        if "unknown recipe" in lowered or "unknown variant" in lowered:
            # Absent recipe/variant is a ROUTING miss, not a catalog defect.
            raise HTTPException(status_code=404, detail="recipe not found") from exc
        logger.warning("render-preview catalog fault for '%s': %s", slug, message)
        raise HTTPException(
            status_code=500,
            detail={
                "error": "CATALOG_UNAVAILABLE",
                "message": "the recipe catalog could not be read",
                "code": "ARCHITECT_CATALOG_FAULT",
            },
        ) from exc

    return {
        "slug": rendered["slug"],
        "variant_key": rendered["variant_key"],
        "files": rendered["files"],
        "params_normalized": rendered["params_normalized"],
        "variant": rendered["variant"],
        # Explicit honesty flag: this endpoint persists nothing whatsoever.
        "preview_only": True,
    }


# ---------------------------------------------------------------------------
# F3.3 - agent plumbing (adapter + agent factories, both injectable)
# ---------------------------------------------------------------------------


def _current_adapter() -> Optional[Any]:
    """Live DB adapter, or ``None`` when this process has no database.

    Mirrors ``routers.cost._current_adapter``: resolution is defensive because a
    missing driver, an uninitialised pool and a unit test all legitimately land on
    ``None`` - which here means "keep the proposal, keep it in memory, and say so".
    """
    try:
        from db.db_provider import db_provider  # imported lazily on purpose
    except Exception:  # noqa: BLE001 - any import fault degrades to in-memory
        logger.debug("db_provider unavailable - architect sessions stay in memory")
        return None

    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        return None
    if not any(hasattr(adapter, verb) for verb in ("execute_query", "execute_command")):
        return None
    return adapter


async def get_architect_adapter() -> Optional[Any]:
    """Injectable DB seam (override in tests to avoid touching a socket)."""
    return _current_adapter()


async def get_architect_agent(
    adapter: Optional[Any] = Depends(get_architect_adapter),
) -> ArchitectAgent:
    """Injectable agent seam.

    Building the agent per request is intentional: it holds no caches worth
    sharing, and threading the live adapter through a dependency keeps the
    persistence decision visible in the endpoint signature rather than hidden in
    module state.
    """
    return get_agent(adapter=adapter)


# ---------------------------------------------------------------------------
# Request models (F3.3)
# ---------------------------------------------------------------------------


class CreateSessionRequest(BaseModel):
    """A prompt to turn into architecture options."""

    project_id: str = Field(
        ...,
        min_length=1,
        description="Project the proposal belongs to.",
    )
    prompt: str = Field(
        ...,
        min_length=3,
        description=(
            "Free-text description of what to build. The agent classifies the "
            "intent and selects parameters from the curated catalog."
        ),
    )
    created_by: Optional[str] = Field(
        default=None,
        description="Principal recorded on the session row (audit trail).",
    )

    @field_validator("prompt")
    @classmethod
    def _reject_whitespace_only(cls, value: str) -> str:
        """Whitespace is not a specification.

        ``min_length=3`` happily admits ``"   "``, which would otherwise produce a
        confident proposal from nothing. Rejecting it here keeps the 422 in the
        same place as every other validation complaint.
        """
        if not str(value or "").strip():
            raise ValueError("prompt must not be blank")
        return value


class SelectOptionRequest(BaseModel):
    """Which option a reviewer chose."""

    option_id: str = Field(..., min_length=1, description="Option id from the proposal.")


# ---------------------------------------------------------------------------
# Endpoints (F3.3)
# ---------------------------------------------------------------------------


@router.post("/sessions")
async def create_session(
    body: CreateSessionRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    agent: ArchitectAgent = Depends(get_architect_agent),
) -> Dict[str, Any]:
    """Propose architecture options for a prompt.

    Runs the full flow inline - intent classification, shortlist, constrained
    render, structural validation, best-effort pricing, persistence - and returns
    the finished proposal so the caller needs exactly one round trip.

    Raises:
        HTTPException: 422 for a blank prompt reaching past the request model,
            500 (``CATALOG_UNAVAILABLE``) when the recipe catalog itself is
            unreadable - a defect that must be surfaced, not smoothed over.
    """
    try:
        return await agent.propose(
            body.project_id, body.prompt, created_by=body.created_by
        )
    except ValueError as exc:
        return JSONResponse(
            status_code=422,
            content={"errors": [str(exc)], "count": 1},
        )
    except CatalogError as exc:
        logger.error("architect proposal blocked by a catalog fault: %s", exc)
        raise HTTPException(
            status_code=500,
            detail={
                "error": "CATALOG_UNAVAILABLE",
                "message": "the recipe catalog could not be read",
                "code": "ARCHITECT_CATALOG_FAULT",
            },
        ) from exc


@router.get("/sessions/{session_id}")
async def retrieve_session(
    session_id: str,
    user: Dict[str, Any] = Depends(verify_access_token),
    agent: ArchitectAgent = Depends(get_architect_agent),
) -> Any:
    """One proposal session with its options.

    Raises:
        HTTPException: 404 when no such session exists (in memory or in the
            database). Answering with an empty shell would invite clients to
            render an empty proposal as though it were real.
    """
    payload = await agent.get_session(session_id)
    if payload is None:
        raise HTTPException(status_code=404, detail="session not found")
    return payload


@router.get("/sessions/{session_id}/options")
async def retrieve_session_options(
    session_id: str,
    user: Dict[str, Any] = Depends(verify_access_token),
    agent: ArchitectAgent = Depends(get_architect_agent),
) -> Dict[str, Any]:
    """Options only - the payload behind a comparison grid.

    Raises:
        HTTPException: 404 for an unknown session.
    """
    payload = await agent.get_session(session_id)
    if payload is None:
        raise HTTPException(status_code=404, detail="session not found")
    options: List[Dict[str, Any]] = list(payload.get("options") or [])
    return {
        "session_id": session_id,
        "status": payload.get("status"),
        "intent": payload.get("intent"),
        "options": options,
        "count": len(options),
    }


@router.post("/sessions/{session_id}/select")
async def select_session_option(
    session_id: str,
    body: SelectOptionRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    agent: ArchitectAgent = Depends(get_architect_agent),
) -> Any:
    """Select one option and receive the files + parameters to generate from.

    Side effect: the option gains ``selected_at`` and the session moves to
    ``selected``. Selection is idempotent in effect (choosing the same option
    twice just restamps it) and refuses to invent a choice for an id that was
    never proposed.

    Raises:
        HTTPException: 404 when either the session or the option is unknown.
    """
    try:
        return await agent.select_option(session_id, body.option_id)
    except KeyError as exc:
        message = str(exc).strip("'\"")
        raise HTTPException(status_code=404, detail=message or "not found") from exc
