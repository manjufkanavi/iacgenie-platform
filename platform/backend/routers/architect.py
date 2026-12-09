"""Architect recipe-catalog API (EVOLUTION-PLAN F3.2 - READ HALF).

Three verbs, all read-only. The agent flow that CREATES sessions and options
lands in F3.3; this module deliberately stops at "show me the menu and show me
what it would render", because a preview that cannot persist anything is the
safest possible surface to hand to a UI early.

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
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from middleware.auth_middleware import verify_access_token
from services.architect import (
    CatalogError,
    ParamValidationError,
    catalog_summary,
    get_recipe,
    load_catalog,
    render_variant,
)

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
