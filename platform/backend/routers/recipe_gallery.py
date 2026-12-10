# SPDX-License-Identifier: MPL-2.0
"""Recipe gallery API (P5.6) - browse, submit, moderate, rate, instantiate.

Evolves the F3.2 recipes catalog (migration 015, widened by 048) from an
agent-internal warehouse into a browsable gallery:

==============================================================
``GET    /api/recipes``
        Paginated browse: free-text ``q``, ``category``, ``tag``,
        ``visibility`` and ``mine`` filters; ``sort`` in
        recent|rated|title. Org-scoped rows appear ONLY for members of the
        calling org; private rows only for their authors (the repository
        encodes the rule - this router just forwards the caller's identity).
``GET    /api/recipes/categories``
        Distinct category labels - the browse facet source.
``GET    /api/recipes/pending``
        The moderation QUEUE (admin floor via ``recipe:moderate``).
``POST   /api/recipes``
        Community SUBMISSION - lands ``pending``, never on the shelf directly
        (member floor via ``recipe:submit``).
``GET    /api/recipes/{recipe_id}``
        Detail incl. tags, rating aggregates and the caller's own vote. An
        invisible recipe answers 404 - absence and secrecy look identical.
``POST   /api/recipes/{recipe_id}/moderate``
        approve|reject a pending submission (admin floor). Audited; an
        approved PUBLIC recipe additionally announces itself to the
        marketplace seam (``services.recipe_marketplace`` - EE candidate,
        inert without a registered sink).
``POST   /api/recipes/{recipe_id}/versions``
        Publish a SUCCESSOR version (author only). The child re-enters
        moderation; the parent stays on the shelf until the child is
        approved - no gap, no overwrite, lineage intact.
``GET    /api/recipes/{recipe_id}/versions``
        Full lineage: ancestors, current, successors.
``POST   /api/recipes/{recipe_id}/rate``  /  ``DELETE .../rate``
        One 1-5 vote per user per recipe (UNIQUE-enforced), aggregates
        recomputed on write; DELETE withdraws.
``POST   /api/recipes/{recipe_id}/instantiate``
        One-click USE: runs the EXISTING architect-session path
        (:class:`~services.architect.agent.ArchitectAgent.propose`) over a
        prompt synthesized from the recipe, so the proposal, options and
        persistence are byte-identical to typing the prompt yourself. Only
        recipes whose lineage root exists in the FILE catalog can
        instantiate - constrained generation means a DB row without shipped
        templates is a description, not a blueprint (422
        ``RECIPE_NOT_RENDERABLE``).
==============================================================

ROUTE ORDER MATTERS: the static segments (``/categories``, ``/pending``) are
declared BEFORE ``/{recipe_id}`` so FastAPI does not swallow them as ids.

ERROR CODING (house style)
--------------------------
Failures answer ``{"error": <LABEL>, "message": ..., "code": <CODE>}`` with:
``RECIPE_NOT_FOUND`` (404), ``SLUG_TAKEN`` (409),
``MODERATION_STATE_CONFLICT`` (409 - only pending rows are decidable),
``VERSION_AUTHOR_ONLY`` (403), ``RATE_NOT_FOUND`` (404),
``RECIPE_NOT_RENDERABLE`` (422), ``INVALID_VISIBILITY`` (422).
"""

from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from middleware.auth_middleware import verify_token
from middleware.org_context import current_org_id
from repositories.recipe_gallery import (
    VALID_SORTS,
    InvalidVisibilityError,
    RecipeGalleryRepository,
    SlugTakenError,
    get_recipe_gallery_repository,
)
from routers.abilities import require_ability
from routers.architect import get_architect_agent
from services.architect import CatalogError, get_recipe as get_catalog_recipe
from services.audit import log_admin_action
from services.permissions import user_identifier
from services.recipe_marketplace import notify_approved

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/recipes", tags=["recipes"])

#: Depth bound for walking a version chain to its lineage ROOT (the slug the
#: file catalog knows); generous but finite against cyclic data.
_MAX_ANCESTOR_WALK = 100


# ---------------------------------------------------------------------------
# Dependency seams (tests override these, exactly like routers/orgs.py)
# ---------------------------------------------------------------------------


def get_recipe_gallery_repository_dep() -> RecipeGalleryRepository:
    return get_recipe_gallery_repository()


# ---------------------------------------------------------------------------
# Error helper (coded envelope, house style)
# ---------------------------------------------------------------------------


def _problem(http_status: int, label: str, message: str, code: str) -> HTTPException:
    return HTTPException(
        status_code=http_status,
        detail={"error": label, "message": message, "code": code},
    )


# ---------------------------------------------------------------------------
# Serializers - summaries for cards, details for the drawer
# ---------------------------------------------------------------------------

_SUMMARY_FIELDS = (
    "id",
    "slug",
    "title",
    "description",
    "intent_class",
    "category",
    "tags",
    "visibility",
    "moderation_status",
    "submitted_by",
    "version",
    "parent_recipe_id",
    "rating_avg",
    "rating_count",
    "is_active",
    "created_at",
)


def _summary(row: Dict[str, Any]) -> Dict[str, Any]:
    return {field: row.get(field) for field in _SUMMARY_FIELDS}


def _publish_payload(row: Dict[str, Any]) -> Dict[str, Any]:
    """What an EE marketplace sink needs: the RENDERABLE recipe, not the card.

    ``_summary`` is the browsing projection; a storefront has to be able to
    reproduce the architecture, so the payload also carries the template
    pointer and the owning org (for entitlement/partitioning decisions the EE
    registrant makes inside its own sink).
    """
    payload = _detail(row)
    payload["template_dir"] = row.get("template_dir")
    payload["org_id"] = row.get("org_id")
    return payload


def _detail(row: Dict[str, Any], *, my_rating: Optional[int] = None) -> Dict[str, Any]:
    view = _summary(row)
    view["param_schema"] = row.get("param_schema_json")
    view["variants"] = row.get("variants_json")
    view["moderated_at"] = row.get("moderated_at")
    view["moderated_by"] = row.get("moderated_by")
    view["my_rating"] = my_rating
    return view


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class SubmitRecipeRequest(BaseModel):
    """Community submission payload - everything optional but the title."""

    title: str = Field(..., min_length=3, max_length=200)
    description: str = Field(default="", max_length=4000)
    slug: Optional[str] = Field(
        default=None,
        pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$",
        description="Explicit slug; derived from the title when omitted.",
    )
    category: Optional[str] = Field(default=None, max_length=80)
    tags: List[str] = Field(default_factory=list, max_length=20)
    visibility: Literal["private", "org", "public"] = Field(
        default="private",
        description="Audience once approved; 'public' still needs moderation.",
    )
    intent_class: Optional[str] = Field(default=None, max_length=80)
    param_schema: Dict[str, Any] = Field(default_factory=dict)
    template_dir: str = Field(default="", max_length=500)
    variants: List[Dict[str, Any]] = Field(default_factory=list)


class ModerateRecipeRequest(BaseModel):
    """A moderator's verdict on a pending submission."""

    decision: Literal["approve", "reject"]
    note: Optional[str] = Field(default=None, max_length=2000)


class CreateVersionRequest(BaseModel):
    """Overrides for a successor version; unset fields inherit the parent."""

    title: Optional[str] = Field(default=None, min_length=3, max_length=200)
    description: Optional[str] = Field(default=None, max_length=4000)
    category: Optional[str] = Field(default=None, max_length=80)
    tags: Optional[List[str]] = Field(default=None, max_length=20)
    visibility: Optional[Literal["private", "org", "public"]] = None
    param_schema: Optional[Dict[str, Any]] = None
    template_dir: Optional[str] = Field(default=None, max_length=500)
    variants: Optional[List[Dict[str, Any]]] = None


class RateRecipeRequest(BaseModel):
    """One 1-5 star vote."""

    value: int = Field(..., ge=1, le=5)


class InstantiateRecipeRequest(BaseModel):
    """Target project for the one-click architect session."""

    project_id: str = Field(..., min_length=1, max_length=255)
    notes: Optional[str] = Field(
        default=None,
        max_length=2000,
        description="Extra constraints appended to the synthesized prompt.",
    )


# ---------------------------------------------------------------------------
# Browse (reads stay role-readable; visibility is enforced in the DAO)
# ---------------------------------------------------------------------------


@router.get("")
async def list_recipes(
    request: Request,
    user: Dict[str, Any] = Depends(verify_token),
    repo: RecipeGalleryRepository = Depends(get_recipe_gallery_repository_dep),
    q: Optional[str] = Query(default=None, max_length=200),
    category: Optional[str] = Query(default=None, max_length=80),
    tag: Optional[str] = Query(default=None, max_length=40),
    visibility: Optional[Literal["private", "org", "public"]] = None,
    mine: bool = Query(default=False, description="Only recipes I authored."),
    all_versions: bool = Query(
        default=False, description="Include superseded versions in the lineage."
    ),
    sort: str = Query(default="recent"),
    limit: int = Query(default=24, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> Dict[str, Any]:
    """Browse the gallery with the caller's visibility honoured server-side."""
    try:
        result = repo.list_gallery(
            user_id=user_identifier(user),
            org_id=current_org_id(request),
            q=q,
            category=category,
            tag=tag,
            visibility=visibility,
            mine=mine,
            all_versions=all_versions,
            sort=sort if sort in VALID_SORTS else "recent",
            limit=limit,
            offset=offset,
        )
    except InvalidVisibilityError as exc:
        raise _problem(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "INVALID_VISIBILITY",
            str(exc),
            "INVALID_VISIBILITY",
        ) from exc
    return {
        "items": [_summary(item) for item in result["items"]],
        "total": result["total"],
        "limit": result["limit"],
        "offset": result["offset"],
        "count": len(result["items"]),
    }


@router.get("/categories")
async def list_categories(
    repo: RecipeGalleryRepository = Depends(get_recipe_gallery_repository_dep),
) -> Dict[str, Any]:
    """Distinct categories - the gallery's browse facet."""
    return {"categories": repo.list_categories()}


@router.get("/pending")
async def list_pending_submissions(
    repo: RecipeGalleryRepository = Depends(get_recipe_gallery_repository_dep),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    _: Dict[str, Any] = Depends(require_ability("recipe:moderate")),
) -> Dict[str, Any]:
    """The moderation queue - pending rows, oldest first (admin floor)."""
    result = repo.list_pending(limit=limit, offset=offset)
    return {
        "items": [_summary(item) for item in result["items"]],
        "total": result["total"],
        "limit": result["limit"],
        "offset": result["offset"],
        "count": len(result["items"]),
    }


@router.get("/{recipe_id}")
async def get_recipe_detail(
    recipe_id: str,
    request: Request,
    user: Dict[str, Any] = Depends(verify_token),
    repo: RecipeGalleryRepository = Depends(get_recipe_gallery_repository_dep),
) -> Dict[str, Any]:
    """One recipe the caller may SEE - detail fields + the caller's own vote.

    Invisible answers 404: secrecy and absence are deliberately identical.
    """
    row = repo.get_visible_recipe(
        recipe_id, user_id=user_identifier(user), org_id=current_org_id(request)
    )
    if row is None:
        raise _problem(
            status.HTTP_404_NOT_FOUND,
            "RECIPE_NOT_FOUND",
            f"no visible recipe {recipe_id}",
            "RECIPE_NOT_FOUND",
        )
    return _detail(row, my_rating=repo.get_my_rating(recipe_id, user_identifier(user)))


# ---------------------------------------------------------------------------
# Submission + moderation
# ---------------------------------------------------------------------------


@router.post("", status_code=status.HTTP_201_CREATED)
async def submit_recipe(
    body: SubmitRecipeRequest,
    request: Request,
    user: Dict[str, Any] = Depends(verify_token),
    repo: RecipeGalleryRepository = Depends(get_recipe_gallery_repository_dep),
    _: Dict[str, Any] = Depends(require_ability("recipe:submit")),
) -> Dict[str, Any]:
    """Contribute a recipe - it lands PENDING, never straight to the shelf."""
    try:
        row = repo.create_submission(
            title=body.title,
            slug=body.slug,
            description=body.description,
            intent_class=body.intent_class or "community",
            param_schema=body.param_schema,
            template_dir=body.template_dir,
            variants=body.variants,
            category=body.category,
            tags=body.tags,
            visibility=body.visibility,
            org_id=current_org_id(request),
            submitted_by=user_identifier(user),
        )
    except SlugTakenError as exc:
        raise _problem(
            status.HTTP_409_CONFLICT, "SLUG_TAKEN", str(exc), "SLUG_TAKEN"
        ) from exc
    except InvalidVisibilityError as exc:
        raise _problem(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "INVALID_VISIBILITY",
            str(exc),
            "INVALID_VISIBILITY",
        ) from exc
    return {"recipe": _detail(row), "message": "submission received - pending moderation"}


@router.post("/{recipe_id}/moderate")
async def moderate_recipe(
    recipe_id: str,
    body: ModerateRecipeRequest,
    request: Request,
    user: Dict[str, Any] = Depends(verify_token),
    repo: RecipeGalleryRepository = Depends(get_recipe_gallery_repository_dep),
    _: Dict[str, Any] = Depends(require_ability("recipe:moderate")),
) -> Dict[str, Any]:
    """Approve or reject a pending submission (admin floor, audited).

    Only PENDING rows are decidable - a second verdict is a 409, not a quiet
    overwrite. Approval of a PUBLIC recipe announces it to the marketplace
    seam; with no EE sink registered that is a logged no-op.
    """
    row = repo.get_raw_recipe(recipe_id)
    if row is None:
        raise _problem(
            status.HTTP_404_NOT_FOUND,
            "RECIPE_NOT_FOUND",
            f"no recipe {recipe_id}",
            "RECIPE_NOT_FOUND",
        )
    updated = repo.moderate(recipe_id, body.decision, user_identifier(user))
    if updated is None:
        current = repo.get_raw_recipe(recipe_id)
        raise _problem(
            status.HTTP_409_CONFLICT,
            "MODERATION_STATE_CONFLICT",
            "only pending submissions can be moderated "
            f"(current status: {(current or {}).get('moderation_status')})",
            "MODERATION_STATE_CONFLICT",
        )

    log_admin_action(
        actor=user,
        org_id=(updated.get("org_id") or row.get("org_id")),
        action=f"recipe.{body.decision}",
        resource_type="recipe",
        resource_id=recipe_id,
        details={"note": body.note} if body.note else None,
        ip=request.client.host if request.client else None,
        ua=request.headers.get("user-agent"),
        engine=repo.engine,
    )

    if body.decision == "approve" and updated.get("visibility") == "public":
        notify_approved(_publish_payload(updated))
    return {"recipe": _detail(updated)}


# ---------------------------------------------------------------------------
# Versions / lineage
# ---------------------------------------------------------------------------


@router.post("/{recipe_id}/versions", status_code=status.HTTP_201_CREATED)
async def create_recipe_version(
    recipe_id: str,
    body: CreateVersionRequest,
    user: Dict[str, Any] = Depends(verify_token),
    repo: RecipeGalleryRepository = Depends(get_recipe_gallery_repository_dep),
    _: Dict[str, Any] = Depends(require_ability("recipe:submit")),
) -> Dict[str, Any]:
    """Publish a successor version - author only, re-entering moderation.

    The parent REMAINS the gallery head until the child is approved (head is
    derived from approved children), so iterating never blanks the shelf.
    """
    row = repo.get_raw_recipe(recipe_id)
    if row is None:
        raise _problem(
            status.HTTP_404_NOT_FOUND,
            "RECIPE_NOT_FOUND",
            f"no recipe {recipe_id}",
            "RECIPE_NOT_FOUND",
        )
    caller = user_identifier(user)
    author = row.get("submitted_by")
    if not author or str(author) != caller:
        raise _problem(
            status.HTTP_403_FORBIDDEN,
            "VERSION_AUTHOR_ONLY",
            "only the recipe's author can publish a new version",
            "VERSION_AUTHOR_ONLY",
        )
    try:
        child = repo.create_version(
            recipe_id,
            title=body.title,
            description=body.description,
            category=body.category,
            tags=body.tags,
            visibility=body.visibility,
            param_schema=body.param_schema,
            template_dir=body.template_dir,
            variants=body.variants,
        )
    except InvalidVisibilityError as exc:
        raise _problem(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "INVALID_VISIBILITY",
            str(exc),
            "INVALID_VISIBILITY",
        ) from exc
    except SlugTakenError as exc:
        raise _problem(
            status.HTTP_409_CONFLICT, "SLUG_TAKEN", str(exc), "SLUG_TAKEN"
        ) from exc
    assert child is not None  # parent existence was checked above
    return {
        "recipe": _detail(child),
        "message": "new version created - pending moderation; "
        "the previous version stays live until it is approved",
    }


@router.get("/{recipe_id}/versions")
async def list_recipe_versions(
    recipe_id: str,
    request: Request,
    user: Dict[str, Any] = Depends(verify_token),
    repo: RecipeGalleryRepository = Depends(get_recipe_gallery_repository_dep),
) -> Dict[str, Any]:
    """Full lineage of a VISIBLE recipe: ancestors, current, successors."""
    row = repo.get_visible_recipe(
        recipe_id, user_id=user_identifier(user), org_id=current_org_id(request)
    )
    if row is None:
        raise _problem(
            status.HTTP_404_NOT_FOUND,
            "RECIPE_NOT_FOUND",
            f"no visible recipe {recipe_id}",
            "RECIPE_NOT_FOUND",
        )
    lineage = repo.list_lineage(recipe_id) or []
    return {
        "recipe_id": recipe_id,
        "versions": [
            {**_summary(entry), "relation": entry.get("relation")} for entry in lineage
        ],
        "count": len(lineage),
    }


# ---------------------------------------------------------------------------
# Ratings
# ---------------------------------------------------------------------------


@router.post("/{recipe_id}/rate")
async def rate_recipe(
    recipe_id: str,
    body: RateRecipeRequest,
    request: Request,
    user: Dict[str, Any] = Depends(verify_token),
    repo: RecipeGalleryRepository = Depends(get_recipe_gallery_repository_dep),
) -> Dict[str, Any]:
    """Vote 1-5 stars; one vote per user per recipe (later votes replace)."""
    row = repo.get_visible_recipe(
        recipe_id, user_id=user_identifier(user), org_id=current_org_id(request)
    )
    if row is None:
        raise _problem(
            status.HTTP_404_NOT_FOUND,
            "RECIPE_NOT_FOUND",
            f"no visible recipe {recipe_id}",
            "RECIPE_NOT_FOUND",
        )
    result = repo.upsert_rating(recipe_id, user_identifier(user), body.value)
    if result is None:  # raced with deletion between the two reads
        raise _problem(
            status.HTTP_404_NOT_FOUND,
            "RECIPE_NOT_FOUND",
            f"no recipe {recipe_id}",
            "RECIPE_NOT_FOUND",
        )
    return {
        "recipe_id": recipe_id,
        "your_rating": result["value"],
        "rating_avg": result["rating_avg"],
        "rating_count": result["rating_count"],
    }


@router.delete("/{recipe_id}/rate")
async def withdraw_rate(
    recipe_id: str,
    request: Request,
    user: Dict[str, Any] = Depends(verify_token),
    repo: RecipeGalleryRepository = Depends(get_recipe_gallery_repository_dep),
) -> Dict[str, Any]:
    """Withdraw my vote (404 when there was nothing to withdraw)."""
    removed = repo.remove_rating(recipe_id, user_identifier(user))
    if not removed:
        raise _problem(
            status.HTTP_404_NOT_FOUND,
            "RATE_NOT_FOUND",
            "no rating to withdraw",
            "RATE_NOT_FOUND",
        )
    row = repo.get_raw_recipe(recipe_id) or {}
    return {
        "recipe_id": recipe_id,
        "removed": True,
        "rating_avg": row.get("rating_avg"),
        "rating_count": row.get("rating_count"),
    }


# ---------------------------------------------------------------------------
# One-click instantiate
# ---------------------------------------------------------------------------


def _lineage_root_slug(repo: RecipeGalleryRepository, row: Dict[str, Any]) -> str:
    """Walk parents to the ORIGINAL slug - the one the file catalog knows."""
    slug = str(row.get("slug") or "")
    cursor = row
    for _ in range(_MAX_ANCESTOR_WALK):
        parent_id = cursor.get("parent_recipe_id")
        if not parent_id:
            break
        parent = repo.get_raw_recipe(str(parent_id))
        if parent is None:
            break
        cursor = parent
        slug = str(cursor.get("slug") or slug)
    # Strip any residual version suffix ("-v2") defensively.
    return re.sub(r"-v\d+$", "", slug)


@router.post("/{recipe_id}/instantiate")
async def instantiate_recipe(
    recipe_id: str,
    body: InstantiateRecipeRequest,
    request: Request,
    user: Dict[str, Any] = Depends(verify_token),
    repo: RecipeGalleryRepository = Depends(get_recipe_gallery_repository_dep),
    agent=Depends(get_architect_agent),
) -> Dict[str, Any]:
    """Turn a visible recipe into an architect SESSION - the existing path.

    The proposal is produced by :meth:`ArchitectAgent.propose` over a prompt
    synthesized from the recipe, so options, pricing and persistence behave
    exactly as if the prompt had been typed by hand. Refuses (422) when the
    recipe's lineage root has no shipped templates: constrained generation
    draws from the FILE catalog, and a DB row alone is not a blueprint.
    """
    row = repo.get_visible_recipe(
        recipe_id, user_id=user_identifier(user), org_id=current_org_id(request)
    )
    if row is None:
        raise _problem(
            status.HTTP_404_NOT_FOUND,
            "RECIPE_NOT_FOUND",
            f"no visible recipe {recipe_id}",
            "RECIPE_NOT_FOUND",
        )
    root_slug = _lineage_root_slug(repo, row)
    if get_catalog_recipe(root_slug) is None:
        raise _problem(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "RECIPE_NOT_RENDERABLE",
            f"recipe '{root_slug}' has no shipped templates in the file catalog; "
            "it cannot be instantiated yet",
            "RECIPE_NOT_RENDERABLE",
        )

    prompt_parts = [
        f"Instantiate the \"{row.get('title')}\" architecture recipe ({root_slug})."
    ]
    if body.notes and body.notes.strip():
        prompt_parts.append(body.notes.strip())
    try:
        payload = await agent.propose(
            body.project_id, " ".join(prompt_parts), created_by=user_identifier(user)
        )
    except CatalogError as exc:
        # Same coded refusal routers/architect.py gives a broken catalog:
        # surface the defect instead of smoothing it into an empty proposal.
        logger.error("recipe instantiate blocked by a catalog fault: %s", exc)
        raise _problem(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "CATALOG_UNAVAILABLE",
            "the recipe catalog could not be read",
            "ARCHITECT_CATALOG_FAULT",
        ) from exc
    if isinstance(payload, dict):
        payload["recipe_id"] = recipe_id
        payload["recipe_slug"] = root_slug
    return payload
