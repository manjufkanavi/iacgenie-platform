# SPDX-License-Identifier: MPL-2.0
"""DAO for the P5.6 recipe gallery: visibility, moderation, ratings, lineage.

Sits on the F3.2 ``recipes`` table (migration 015) widened by migration 048,
plus the ``recipe_tags`` / ``recipe_ratings`` companions. Styled after
:mod:`repositories.org_repository`: plain SQLAlchemy ``text()`` SQL over an
injectable engine, rows as dicts, no ORM.

THE ONE RULE EVERY QUERY ENCODES - VISIBILITY
---------------------------------------------
A recipe row is SERVED to a caller only when ALL of these hold:

* ``moderation_status = 'approved'`` and ``is_active`` - nothing user-authored
  reaches a shelf without a moderator, and nothing deactivated leaks either;
* AND one of the audience arms:
    - ``visibility = 'public'``            - anybody;
    - ``visibility = 'org'`` AND the row's ``org_id`` equals the CALLER'S org
      (``NULL`` org never equals anything - a tenant-less caller sees no org
      rows, which is the fail-closed reading of "no tenant, zero rows");
    - ``visibility = 'private'`` AND the caller is the AUTHOR
      (``submitted_by``) - private means the author's own bench, not their org.

The AUTHOR additionally sees their OWN rows in ANY moderation state - the
"my recipes" desk has to show pending and rejected submissions honestly -
while every STRANGER still obeys the approved+audience rule above.

Detail reads go through :meth:`RecipeGalleryRepository.get_visible_recipe`, so
an invisible recipe answers 404 - indistinguishable from absent - instead of
confirming that somebody else's private recipe exists somewhere.

VERSION LINEAGE
---------------
A new version INSERTS a child row (``parent_recipe_id`` -> predecessor,
``version`` = parent + 1, slug suffixed ``-v<N>`` because ``slug`` stays
UNIQUE for the seeder's sake). "Current head" is DERIVED, never stored:

    head := NOT EXISTS (an APPROVED child pointing at this row)

so a pending or rejected child never blanks the shelf while re-review is in
flight, and approving a child retires its parent automatically. Lineage stays
complete: every intermediate version remains readable forever.

RATINGS
-------
One vote per user per recipe, enforced by ``UNIQUE (recipe_id, user_id)`` and
written through ``ON CONFLICT ... DO UPDATE`` (supported by PostgreSQL and
SQLite 3.24+ alike). The denormalised ``rating_avg`` / ``rating_count`` on the
recipe row are RECOMPUTED from the votes table after every write, so they can
lag in presentation but never contradict the ballots.

SQL PORTABILITY NOTE
--------------------
Queries stick to the PostgreSQL/SQLite common subset (no ILIKE, no jsonb
operators, no RETURNING): ``LOWER(...) LIKE`` for search, ``EXISTS`` for tag
filtering, conditional ``UPDATE`` + rowcount for state transitions. The suite
exercises this DAO against throwaway SQLite; production runs PostgreSQL 15.
"""

from __future__ import annotations

import json
import logging
import math
import re
import unicodedata
import uuid
from datetime import datetime, timezone
from typing import Any, Iterable, Optional, Sequence

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

logger = logging.getLogger(__name__)

#: Closed vocabularies mirrored by migration 048's CHECK constraints.
VALID_VISIBILITIES = ("private", "org", "public")
MODERATION_PENDING = "pending"
MODERATION_APPROVED = "approved"
MODERATION_REJECTED = "rejected"
MODERATION_DECISIONS = ("approve", "reject")

#: Whitelisted gallery sorts (mapped to fixed ORDER BY fragments below).
VALID_SORTS = ("recent", "rated", "title")

#: Guards against absurd page sizes on a public listing endpoint.
MAX_PAGE_SIZE = 100

#: Lineage walks are bounded so a pathological chain cannot melt a request.
_MAX_LINEAGE_STEPS = 100

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_TAG_MAX_LEN = 40
_TAGS_PER_RECIPE = 20


class RecipeGalleryError(Exception):
    """Base class for gallery-domain refusals (mapped to coded HTTP errors)."""


class SlugTakenError(RecipeGalleryError):
    """The requested/generated slug collides with an existing recipe."""


class InvalidVisibilityError(RecipeGalleryError):
    """Visibility outside the closed private/org/public vocabulary."""


def utcnow_naive() -> datetime:
    """Naive UTC stamp - SQLite stores datetimes without offsets uniformly."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def slugify(title: str) -> str:
    """Derive a URL-safe slug from a free-text title (ASCII-folded)."""
    folded = unicodedata.normalize("NFKD", str(title or ""))
    ascii_text = folded.encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", ascii_text).strip("-").lower()
    return slug[:128] or "recipe"


def sanitize_tags(tags: Iterable[Any]) -> list[str]:
    """Trim, drop empties, dedupe (case-insensitively) and cap a tag list."""
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in tags or ():
        tag = str(raw or "").strip().lower()[:_TAG_MAX_LEN]
        if not tag or tag in seen:
            continue
        seen.add(tag)
        cleaned.append(tag)
        if len(cleaned) >= _TAGS_PER_RECIPE:
            break
    return cleaned


def _get_engine() -> Any:
    """Create engine from database settings (mirrors org_repository)."""
    from config.database import get_database_settings

    settings = get_database_settings()
    if settings.provider == "postgres":
        url = settings.postgres_async_url.replace(
            "postgresql+asyncpg://", "postgresql://"
        )
    else:
        url = f"sqlite:///{settings.SQLITE_PATH}"
    return create_engine_safe(url)


def create_engine_safe(url: str) -> Any:
    from sqlalchemy import create_engine

    return create_engine(url, echo=False)


_JSON_COLUMNS = ("param_schema_json", "variants_json")


def _decode_json(value: Any) -> Any:
    """JSON columns arrive parsed (psycopg2) or as text (SQLite) - cope."""
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return value
    return value


def _serialize_json(value: Any) -> str:
    return json.dumps(value if value is not None else {}, sort_keys=False)


def _escape_like(term: str) -> str:
    escaped = str(term or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


#: Audience arms - see module docstring. Bound params: org_id, user_id.
_VISIBLE_AUDIENCE_SQL = """(
    rec.visibility = 'public'
    OR (rec.visibility = 'org' AND rec.org_id = :org_id)
    OR (rec.visibility = 'private' AND rec.submitted_by = :user_id)
)"""

#: Full visibility predicate: strangers get approved+active rows inside their
#: audience; an AUTHOR additionally sees their OWN rows in ANY moderation
#: state (the "my recipes" desk must show pending/rejected honestly).
_SEES_SQL = f"""(
    (rec.moderation_status = '{MODERATION_APPROVED}' AND rec.is_active
     AND {_VISIBLE_AUDIENCE_SQL})
    OR rec.submitted_by = :user_id
)"""

#: Derived "current head" predicate (see module docstring VERSION LINEAGE).
_IS_HEAD_SQL = """NOT EXISTS (
    SELECT 1 FROM recipes child
    WHERE child.parent_recipe_id = rec.id
      AND child.moderation_status = 'approved'
)"""

_ORDER_BY_SQL = {
    "recent": "ORDER BY rec.created_at DESC, rec.id DESC",
    "rated": "ORDER BY rec.rating_avg DESC, rec.rating_count DESC, rec.id DESC",
    "title": "ORDER BY LOWER(rec.title) ASC, rec.id ASC",
}


class RecipeGalleryRepository:
    """DAO for the recipe gallery tables (recipes / recipe_tags / recipe_ratings)."""

    def __init__(self, engine: Any | None = None) -> None:
        self._engine = engine if engine is not None else _get_engine()

    @property
    def engine(self) -> Any:
        return self._engine

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _query(self, sql: str, params: dict[str, Any] | None = None) -> "list[dict[str, Any]]":
        try:
            with self._engine.connect() as connection:
                result = connection.execute(text(sql), params or {})
                return [dict(row) for row in result.mappings()]
        except Exception:
            logger.exception("Recipe gallery query failed")
            raise

    def _execute(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> tuple["list[dict[str, Any]]", int]:
        try:
            with self._engine.begin() as connection:
                result = connection.execute(text(sql), params or {})
                rows = (
                    [dict(row) for row in result.mappings()]
                    if result.returns_rows
                    else []
                )
                return rows, result.rowcount
        except Exception:
            logger.exception("Recipe gallery mutation failed")
            raise

    @staticmethod
    def _hydrate(row: dict[str, Any] | None) -> "dict[str, Any] | None":
        if row is None:
            return None
        hydrated = dict(row)
        for column in _JSON_COLUMNS:
            if column in hydrated:
                hydrated[column] = _decode_json(hydrated.get(column))
        if hydrated.get("rating_avg") is not None:
            hydrated["rating_avg"] = float(hydrated["rating_avg"])
        return hydrated

    def _attach_tags(self, rows: "Sequence[dict[str, Any]]") -> "list[dict[str, Any]]":
        """Batch-load tags for a page of rows (one query, grouped in Python)."""
        items = [dict(row) for row in rows]
        if not items:
            return items
        ids = [str(row["id"]) for row in items]
        placeholders = ", ".join(f":tid_{index}" for index in range(len(ids)))
        params = {f"tid_{index}": recipe_id for index, recipe_id in enumerate(ids)}
        tag_rows = self._query(
            f"SELECT recipe_id, tag FROM recipe_tags WHERE recipe_id IN ({placeholders})",
            params,
        )
        grouped: dict[str, list[str]] = {}
        for tag_row in tag_rows:
            grouped.setdefault(str(tag_row["recipe_id"]), []).append(str(tag_row["tag"]))
        for item in items:
            item["tags"] = grouped.get(str(item["id"]), [])
        return items

    def _finalize(self, row: dict[str, Any]) -> dict[str, Any]:
        """Hydrated row + its tags - the shape every write path returns."""
        return self._attach_tags([row])[0]

    @staticmethod
    def _hydrate_many(rows: "Sequence[dict[str, Any]]") -> "list[dict[str, Any]]":
        """Hydrate a result set, dropping anything unmappable (paranoia, not policy)."""
        hydrated = [candidate for candidate in (RecipeGalleryRepository._hydrate(row) for row in rows) if candidate is not None]
        return hydrated

    def _set_tags(self, connection: Any, recipe_id: str, tags: Sequence[str]) -> None:
        for tag in sanitize_tags(tags):
            connection.execute(
                text(
                    "INSERT INTO recipe_tags (recipe_id, tag) VALUES (:recipe_id, :tag)"
                ),
                {"recipe_id": recipe_id, "tag": tag},
            )

    # ------------------------------------------------------------------
    # Writes - submission / moderation / versioning
    # ------------------------------------------------------------------

    def create_submission(
        self,
        *,
        title: str,
        slug: Optional[str] = None,
        description: str = "",
        intent_class: str = "community",
        param_schema: Any = None,
        template_dir: str = "",
        variants: Any = None,
        category: Optional[str] = None,
        tags: Sequence[Any] = (),
        visibility: str = "private",
        org_id: Optional[str] = None,
        submitted_by: Optional[str] = None,
    ) -> dict[str, Any]:
        """Insert a community submission - ALWAYS ``pending`` moderation.

        Raises:
            InvalidVisibilityError: visibility outside the closed vocabulary.
            SlugTakenError: the slug (given or derived) already exists.
        """
        if visibility not in VALID_VISIBILITIES:
            raise InvalidVisibilityError(
                f"visibility must be one of {VALID_VISIBILITIES}, got {visibility!r}"
            )
        chosen_slug = str(slug).strip().lower() if slug else slugify(title)
        if not _SLUG_RE.match(chosen_slug):
            raise SlugTakenError(f"slug {chosen_slug!r} is not a valid recipe slug")

        recipe_id = str(uuid.uuid4())
        stamp = utcnow_naive()
        insert_sql = """
            INSERT INTO recipes (
                id, slug, intent_class, title, description, param_schema_json,
                template_dir, variants_json, versions, is_active, created_at,
                org_id, visibility, moderation_status, submitted_by, category,
                version, rating_avg, rating_count
            ) VALUES (
                :id, :slug, :intent_class, :title, :description, :param_schema_json,
                :template_dir, :variants_json, 1, TRUE, :created_at,
                :org_id, :visibility, :moderation_status, :submitted_by, :category,
                1, 0, 0
            )
        """.strip()
        params = {
            "id": recipe_id,
            "slug": chosen_slug,
            "intent_class": str(intent_class or "community"),
            "title": str(title),
            "description": str(description or ""),
            "param_schema_json": _serialize_json(param_schema),
            "template_dir": str(template_dir or ""),
            "variants_json": _serialize_json(variants if variants is not None else []),
            "created_at": stamp,
            "org_id": str(org_id) if org_id else None,
            "visibility": visibility,
            "moderation_status": MODERATION_PENDING,
            "submitted_by": str(submitted_by) if submitted_by else None,
            "category": str(category).strip() if category else None,
        }
        try:
            with self._engine.begin() as connection:
                connection.execute(text(insert_sql), params)
                self._set_tags(connection, recipe_id, tags)
        except IntegrityError as exc:
            # UNIQUE(slug) is the only contention point on this INSERT; report
            # it as the coded 409 the API promises rather than a raw 500.
            if "slug" in str(exc.orig).lower() or "UNIQUE" in str(exc.orig).upper():
                raise SlugTakenError(f"a recipe with slug {chosen_slug!r} already exists") from exc
            raise
        created = self.get_raw_recipe(recipe_id)
        assert created is not None  # freshly inserted in the transaction above
        return self._finalize(created)

    def moderate(
        self, recipe_id: str, decision: str, moderator_id: str
    ) -> Optional[dict[str, Any]]:
        """Approve/reject a PENDING submission; ``None`` when not decidable.

        The transition guard lives in SQL (``WHERE moderation_status =
        'pending'``): a concurrent double-decision loses on rowcount instead of
        racing to overwrite a verdict. ``None`` therefore means "nothing was
        pending" - the caller distinguishes 404 (no row) from 409 (wrong state).
        """
        status = "approved" if decision == "approve" else "rejected"
        stamp = utcnow_naive()
        _, rowcount = self._execute(
            """
            UPDATE recipes
               SET moderation_status = :status,
                   moderated_at = :moderated_at,
                   moderated_by = :moderator_id
             WHERE id = :id AND moderation_status = 'pending'
            """.strip(),
            {
                "id": recipe_id,
                "status": status,
                "moderated_at": stamp,
                "moderator_id": str(moderator_id),
            },
        )
        if rowcount == 0:
            return None
        row = self.get_raw_recipe(recipe_id)
        return self._finalize(row) if row else None

    def create_version(
        self,
        parent_id: str,
        *,
        title: Optional[str] = None,
        description: Optional[str] = None,
        category: Optional[str] = None,
        tags: Optional[Sequence[Any]] = None,
        visibility: Optional[str] = None,
        param_schema: Optional[Any] = None,
        template_dir: Optional[str] = None,
        variants: Optional[Any] = None,
        submitted_by: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Insert a successor row; the parent keeps its history (lineage).

        The child RESETS to ``pending`` - edited content earns re-review - and
        inherits everything else from the parent unless overridden. Because
        headhood is derived from APPROVED children, the parent stays on the
        shelf until this version is approved.

        Returns ``None`` when the parent does not exist.
        """
        parent = self.get_raw_recipe(parent_id)
        if parent is None:
            return None
        if visibility is not None and visibility not in VALID_VISIBILITIES:
            raise InvalidVisibilityError(
                f"visibility must be one of {VALID_VISIBILITIES}, got {visibility!r}"
            )

        next_version = int(parent.get("version") or 1) + 1
        child_id = str(uuid.uuid4())
        stamp = utcnow_naive()
        base_slug = re.sub(r"-v\d+$", "", str(parent["slug"]))
        child_slug = f"{base_slug}-v{next_version}"

        insert_sql = """
            INSERT INTO recipes (
                id, slug, intent_class, title, description, param_schema_json,
                template_dir, variants_json, versions, is_active, created_at,
                org_id, visibility, moderation_status, moderated_at, moderated_by,
                submitted_by, category, version, parent_recipe_id,
                rating_avg, rating_count
            ) VALUES (
                :id, :slug, :intent_class, :title, :description, :param_schema_json,
                :template_dir, :variants_json, 1, TRUE, :created_at,
                :org_id, :visibility, :moderation_status, NULL, NULL,
                :submitted_by, :category, :version, :parent_recipe_id,
                0, 0
            )
        """.strip()
        params = {
            "id": child_id,
            "slug": child_slug,
            "intent_class": parent.get("intent_class"),
            "title": str(title) if title is not None else parent.get("title"),
            "description": (
                str(description) if description is not None else parent.get("description")
            ),
            "param_schema_json": _serialize_json(
                param_schema if param_schema is not None else parent.get("param_schema_json")
            ),
            "template_dir": (
                str(template_dir) if template_dir is not None else parent.get("template_dir")
            ),
            "variants_json": _serialize_json(
                variants if variants is not None else parent.get("variants_json")
            ),
            "created_at": stamp,
            "org_id": parent.get("org_id"),
            "visibility": visibility or parent.get("visibility") or "private",
            "moderation_status": MODERATION_PENDING,
            "submitted_by": (
                str(submitted_by) if submitted_by else parent.get("submitted_by")
            ),
            "category": (
                str(category) if category is not None else parent.get("category")
            ),
            "version": next_version,
            "parent_recipe_id": parent_id,
        }
        try:
            with self._engine.begin() as connection:
                connection.execute(text(insert_sql), params)
                if tags is not None:
                    self._set_tags(connection, child_id, tags)
                else:
                    # Copy the parent's tag set when the caller did not supply one.
                    parent_tags = self._query(
                        "SELECT tag FROM recipe_tags WHERE recipe_id = :recipe_id",
                        {"recipe_id": parent_id},
                    )
                    self._set_tags(
                        connection, child_id, [row["tag"] for row in parent_tags]
                    )
        except IntegrityError as exc:
            raise SlugTakenError(
                f"derived slug {child_slug!r} already exists"
            ) from exc

        child = self.get_raw_recipe(child_id)
        return self._finalize(child) if child else None

    # ------------------------------------------------------------------
    # Writes - ratings
    # ------------------------------------------------------------------

    def upsert_rating(self, recipe_id: str, user_id: str, value: int) -> Optional[dict[str, Any]]:
        """Record/replace one user's vote; recomputes the recipe aggregates.

        Returns ``None`` when the recipe does not exist (callers answer 404 -
        a rating must never conjure receipts for an absent recipe).
        """
        exists = self._query("SELECT id FROM recipes WHERE id = :id", {"id": recipe_id})
        if not exists:
            return None
        rating_id = str(uuid.uuid4())
        stamp = utcnow_naive()
        self._execute(
            """
            INSERT INTO recipe_ratings (id, recipe_id, user_id, value, created_at, updated_at)
            VALUES (:id, :recipe_id, :user_id, :value, :created_at, :updated_at)
            ON CONFLICT (recipe_id, user_id) DO UPDATE
               SET value = excluded.value, updated_at = excluded.updated_at
            """.strip(),
            {
                "id": rating_id,
                "recipe_id": recipe_id,
                "user_id": str(user_id),
                "value": int(value),
                "created_at": stamp,
                "updated_at": stamp,
            },
        )
        aggregates = self._recompute_aggregates(recipe_id)
        return {
            "recipe_id": recipe_id,
            "user_id": str(user_id),
            "value": int(value),
            **aggregates,
        }

    def remove_rating(self, recipe_id: str, user_id: str) -> bool:
        """Withdraw a vote; ``False`` when there was nothing to withdraw."""
        _, rowcount = self._execute(
            "DELETE FROM recipe_ratings WHERE recipe_id = :recipe_id AND user_id = :user_id",
            {"recipe_id": recipe_id, "user_id": str(user_id)},
        )
        if rowcount == 0:
            return False
        self._recompute_aggregates(recipe_id)
        return True

    def _recompute_aggregates(self, recipe_id: str) -> dict[str, Any]:
        rows = self._query(
            """
            SELECT COALESCE(AVG(value), 0) AS avg_value, COUNT(*) AS vote_count
              FROM recipe_ratings WHERE recipe_id = :recipe_id
            """.strip(),
            {"recipe_id": recipe_id},
        )
        avg_value = float(rows[0]["avg_value"]) if rows else 0.0
        vote_count = int(rows[0]["vote_count"]) if rows else 0
        rating_avg = round(avg_value, 2) if math.isfinite(avg_value) else 0.0
        self._execute(
            "UPDATE recipes SET rating_avg = :rating_avg, rating_count = :rating_count "
            "WHERE id = :id",
            {"rating_avg": rating_avg, "rating_count": vote_count, "id": recipe_id},
        )
        return {"rating_avg": rating_avg, "rating_count": vote_count}

    def get_my_rating(self, recipe_id: str, user_id: str) -> Optional[int]:
        rows = self._query(
            "SELECT value FROM recipe_ratings WHERE recipe_id = :recipe_id AND user_id = :user_id",
            {"recipe_id": recipe_id, "user_id": str(user_id)},
        )
        return int(rows[0]["value"]) if rows else None

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------

    def get_raw_recipe(self, recipe_id: str) -> Optional[dict[str, Any]]:
        """Undecorated row fetch (no visibility judgement) - internal use."""
        rows = self._query("SELECT * FROM recipes WHERE id = :id", {"id": recipe_id})
        return self._hydrate(rows[0]) if rows else None

    def get_visible_recipe(
        self, recipe_id: str, *, user_id: str, org_id: Optional[str]
    ) -> Optional[dict[str, Any]]:
        """The row iff the caller may SEE it; tags attached. Else ``None``."""
        sql = f"""
            SELECT rec.* FROM recipes rec
             WHERE rec.id = :recipe_id
               AND {_SEES_SQL}
        """
        rows = self._query(
            sql, {"recipe_id": recipe_id, "org_id": org_id, "user_id": str(user_id)}
        )
        if not rows:
            return None
        hydrated = self._hydrate(rows[0])
        return self._attach_tags([hydrated])[0] if hydrated is not None else None

    def list_gallery(
        self,
        *,
        user_id: str,
        org_id: Optional[str],
        q: Optional[str] = None,
        category: Optional[str] = None,
        tag: Optional[str] = None,
        visibility: Optional[str] = None,
        mine: bool = False,
        all_versions: bool = False,
        sort: str = "recent",
        limit: int = 24,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Paginated, filterable gallery page obeying the visibility rule."""
        if sort not in VALID_SORTS:
            sort = "recent"
        limit = max(1, min(int(limit), MAX_PAGE_SIZE))
        offset = max(0, int(offset))

        where: list[str] = [_SEES_SQL]
        params: dict[str, Any] = {
            "org_id": org_id,
            "user_id": str(user_id),
        }
        if not all_versions:
            where.append(_IS_HEAD_SQL)
        if q:
            where.append(
                "(LOWER(rec.title) LIKE :q ESCAPE '\\' "
                "OR LOWER(COALESCE(rec.description, '')) LIKE :q ESCAPE '\\')"
            )
            params["q"] = _escape_like(q)
        if category:
            where.append("rec.category = :category")
            params["category"] = str(category)
        if tag:
            where.append(
                "EXISTS (SELECT 1 FROM recipe_tags ft "
                "WHERE ft.recipe_id = rec.id AND ft.tag = :tag)"
            )
            params["tag"] = str(tag).strip().lower()
        if visibility:
            if visibility not in VALID_VISIBILITIES:
                raise InvalidVisibilityError(
                    f"visibility must be one of {VALID_VISIBILITIES}, got {visibility!r}"
                )
            where.append("rec.visibility = :visibility")
            params["visibility"] = visibility
        if mine:
            where.append("rec.submitted_by = :user_id")

        where_sql = " AND ".join(where)
        counted = self._query(
            f"SELECT COUNT(*) AS total FROM recipes rec WHERE {where_sql}", params
        )
        total = int(counted[0]["total"]) if counted else 0
        rows = self._query(
            f"""
            SELECT rec.* FROM recipes rec
             WHERE {where_sql}
             {_ORDER_BY_SQL[sort]}
             LIMIT :limit OFFSET :offset
            """.strip(),
            {**params, "limit": limit, "offset": offset},
        )
        items = self._attach_tags(self._hydrate_many(rows))
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def list_pending(
        self, *, limit: int = 50, offset: int = 0
    ) -> dict[str, Any]:
        """Moderation queue - pending rows only, oldest first (FCFS desk)."""
        limit = max(1, min(int(limit), MAX_PAGE_SIZE))
        offset = max(0, int(offset))
        counted = self._query(
            "SELECT COUNT(*) AS total FROM recipes WHERE moderation_status = :status",
            {"status": MODERATION_PENDING},
        )
        total = int(counted[0]["total"]) if counted else 0
        rows = self._query(
            """
            SELECT * FROM recipes WHERE moderation_status = :status
             ORDER BY created_at ASC, id ASC
             LIMIT :limit OFFSET :offset
            """.strip(),
            {"status": MODERATION_PENDING, "limit": limit, "offset": offset},
        )
        items = self._attach_tags(self._hydrate_many(rows))
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def list_lineage(self, recipe_id: str) -> Optional[list[dict[str, Any]]]:
        """Full ancestry + descendants of a recipe, oldest version first.

        Each entry is tagged ``relation``: ``ancestor`` / ``current`` /
        ``successor``. Bounded walks (parents capped, successors breadth-first
        capped) keep a runaway chain from melting the endpoint.
        """
        root = self.get_raw_recipe(recipe_id)
        if root is None:
            return None

        chain: list[dict[str, Any]] = [{"row": root, "relation": "current"}]
        cursor = root
        for _ in range(_MAX_LINEAGE_STEPS):
            parent_id = cursor.get("parent_recipe_id")
            if not parent_id:
                break
            parent_rows = self._query("SELECT * FROM recipes WHERE id = :id", {"id": parent_id})
            if not parent_rows:
                break
            parent = self._hydrate(parent_rows[0])
            assert parent is not None
            chain.insert(0, {"row": parent, "relation": "ancestor"})
            cursor = parent

        frontier = [recipe_id]
        visited = {recipe_id}
        successors: list[dict[str, Any]] = []
        for _ in range(_MAX_LINEAGE_STEPS):
            nxt: list[str] = []
            for parent_candidate in frontier:
                rows = self._query(
                    "SELECT * FROM recipes WHERE parent_recipe_id = :parent_id "
                    "ORDER BY version ASC, created_at ASC",
                    {"parent_id": parent_candidate},
                )
                for row in rows:
                    child = self._hydrate(row)
                    assert child is not None
                    if str(child["id"]) in visited:
                        continue
                    visited.add(str(child["id"]))
                    successors.append({"row": child, "relation": "successor"})
                    nxt.append(str(child["id"]))
            if not nxt:
                break
            frontier = nxt

        entries = chain + successors
        tagged = self._attach_tags([entry["row"] for entry in entries])
        return [
            {**row, "relation": entry["relation"]}
            for row, entry in zip(tagged, entries)
        ]

    def list_categories(self) -> "list[str]":
        """Distinct non-null categories, alphabetical - browse facet source."""
        rows = self._query(
            "SELECT DISTINCT category FROM recipes "
            "WHERE category IS NOT NULL ORDER BY category ASC"
        )
        return [str(row["category"]) for row in rows]


_repository_singleton: Optional[RecipeGalleryRepository] = None


def get_recipe_gallery_repository() -> RecipeGalleryRepository:
    """Process-wide singleton (mirror of ``get_org_repository``)."""
    global _repository_singleton
    if _repository_singleton is None:
        _repository_singleton = RecipeGalleryRepository()
    return _repository_singleton
