# Recipe gallery (P5.6)

The F3.2 recipes catalog was an agent-private warehouse: curated rows seeded from
the file catalog and read by the Architect agent alone. P5.6 turns the same table
into a **browsable gallery** - community submission behind a moderation desk,
ratings, version lineage, org-scoped audiences and a one-click jump from a card
into a running architect session.

```
  submit                     moderate                       use
  ──────►  recipes (pending) ──► approved ──┬──► GET /api/recipes  (cards)
             │        │                     ├──► drawer ▸ lineage · rating
             │        └── rejected          └──► POST …/instantiate ▸ ArchitectAgent.propose
             │                                        │
             └── new version (child row) ◄───────────┘   project + prompt
   recipe_tags ···· many-to-many tags        recipe_ratings ···· one vote per user per recipe
```

Code: `platform/backend/repositories/recipe_gallery.py` (DAO - every visibility
rule lives HERE), `platform/backend/routers/recipe_gallery.py` (HTTP),
`platform/backend/services/recipe_marketplace.py` (EE publish seam),
migration `048_recipe_gallery`, UI `platform/frontend/pages/RecipeGalleryPage.tsx`.

---

## 1. Schema delta (migration 048)

Added to `recipes`, all nullable or defaulted so the 015 seeder and every
existing reader keep working untouched:

| Column | Meaning |
|--------|---------|
| `org_id` (nullable FK → organizations.id) | Whose recipe. NULL = platform-curated, tenant-less forever. |
| `visibility` (`private` \| `org` \| `public`, default `private`) | The AUDIENCE. Conservative default: a new row is invisible until its author widens it *and* moderation clears it. |
| `moderation_status` (`pending` \| `approved` \| `rejected`) + `moderated_at` / `moderated_by` | The submission funnel; the verdict and its author are stamped on the row. |
| `submitted_by` | Contributing user. NULL marks curated seeds, which the backfill promotes to `public` + `approved` - shipping through repo review *is* their moderation. |
| `category` | Coarse shelf label for browse facets. |
| `version` + `parent_recipe_id` (self-FK) | Lineage. A new version INSERTS a child row; nothing is overwritten. |
| `rating_avg` / `rating_count` | Denormalised aggregates served straight off the card. |

Companions: `recipe_tags (recipe_id, tag)` - normalised tagging, composite PK so
duplicates are impossible - and `recipe_ratings`, where `UNIQUE (recipe_id,
user_id)` is what makes a second ballot an UPSERT instead of a duplicate.

## 2. The one rule every query encodes

A row is SERVED when it is **approved and active**, and one audience arm holds:

| Arm | Who sees it |
|-----|-------------|
| `visibility = 'public'` | Everybody |
| `visibility = 'org'` and `org_id` = caller's org | Members of that org only (a tenant-less caller matches nothing - fail closed) |
| `visibility = 'private'` and `submitted_by` = caller | The author's own bench |

On top of that, an **author always sees their own rows in any moderation state** -
the "My Recipes" desk has to show pending and rejected submissions honestly -
while every stranger obeys the rule above. Detail reads go through
`get_visible_recipe`, so an invisible recipe answers **404**, not 403-with-a-hint:
absence and secrecy look identical.

## 3. API

| Method · path | Floor | Effect |
|---------------|-------|--------|
| `GET /api/recipes` | authenticated | Paginated browse. Filters: `q`, `category`, `tag`, `visibility`, `mine`, `all_versions`; `sort` ∈ recent\|rated\|title. |
| `GET /api/recipes/categories` | authenticated | Distinct category labels - the browse facet. |
| `GET /api/recipes/pending` | `recipe:moderate` (admin) | The moderation queue, oldest first. Readers never see it. |
| `POST /api/recipes` | `recipe:submit` (member) | Community submission - lands **pending**, never on the shelf directly. |
| `GET /api/recipes/{id}` | authenticated | Detail + tags + aggregates + the caller's own vote. |
| `POST /api/recipes/{id}/moderate` | `recipe:moderate` | `approve` \| `reject`. Audited (`recipe.approve` / `recipe.reject`). |
| `POST /api/recipes/{id}/versions` | author only | Successor version; re-enters moderation. |
| `GET /api/recipes/{id}/versions` | authenticated | Lineage: ancestors, current, successors. |
| `POST` / `DELETE /api/recipes/{id}/rate` | authenticated | Cast (1-5) or withdraw one's vote. |
| `POST /api/recipes/{id}/instantiate` | authenticated | Turn the recipe into an architect session. |

Errors are coded envelopes (`{"error", "message", "code"}`):
`RECIPE_NOT_FOUND` 404 · `SLUG_TAKEN` 409 · `MODERATION_STATE_CONFLICT` 409 ·
`VERSION_AUTHOR_ONLY` 403 · `RATE_NOT_FOUND` 404 · `RECIPE_NOT_RENDERABLE` 422 ·
`INVALID_VISIBILITY` 422.

## 4. Lifecycle semantics worth stating twice

**Moderation is single-shot.** The transition guard lives in SQL
(`WHERE moderation_status = 'pending'`), so a concurrent double-verdict loses on
rowcount instead of racing to overwrite. A second decision is a 409, never a
silent amendment.

**Head hood is derived, never stored.** `head := NOT EXISTS (an APPROVED child
pointing at this row)`. A pending or rejected successor therefore never blanks
the shelf while re-review is in flight, and approving a child retires its parent
automatically. Every intermediate version stays readable forever.

**Votes are recounted, not incremented.** `rating_avg` / `rating_count` are
recomputed from `recipe_ratings` after every write, so the aggregates can lag in
presentation but never contradict the ballots.

## 5. Instantiation rides the existing path

`POST …/instantiate` synthesises a prompt from the recipe and calls
`ArchitectAgent.propose(project_id, prompt, created_by)` - the SAME method the
Architect page uses - so proposals, options, pricing and persistence are
byte-identical to typing the prompt by hand.

Constrained generation draws from the **file** catalog: a DB row whose lineage
root has no shipped templates is a description, not a blueprint, and answers
422 `RECIPE_NOT_RENDERABLE` rather than pretending to instantiate.

## 6. Marketplace publishing is ENTERPRISE

Core stops at the moderated row. External publishing (paid listings, partner
stores, cross-install distribution) is a candidate resident of `ee/`
(§3 backlog in `ee/README.md`). What core provides is only the **seam**:
`RecipePublishSink` (protocol) + `set_publish_sink()` / `clear_publish_sink()`
registration + `notify_approved()`, called exactly once when an approved recipe
is `public`. With no sink registered - every Community installation - that call
is a logged no-op: no phone-home, no failure because an enterprise capability is
absent, no pretend publish. Entitlement checks belong to the EE registrant
inside its own sink; core stays ignorant of licences.

## 7. UI

`#/recipes` (`view: recipe-gallery`, sidebar "Recipe Gallery"): server-filtered
card grid with search/category/sort and paging, a detail drawer (tags, lineage,
rating widget, moderator approve/reject, **Instantiate** CTA), a submit modal and
a **My Recipes** tab showing pending/rejected work honestly. The Moderation tab
renders only when the F8.4 abilities answer allows it. Loading, error and empty
are three distinct pictures - a failed query never masquerades as "empty".

## 8. Verifying

```bash
cd platform/backend && .venv/bin/python -m pytest tests/unit/test_recipe_gallery.py -q
cd platform/frontend && npx vitest run tests/RecipeGalleryPage.test.tsx
```

The backend suite is offline and database-light: the DAO runs against a
throwaway SQLite file (queries stick to the PostgreSQL/SQLite common subset) and
the architect agent is a recording stub. Coverage is the contract: cross-user and
cross-org invisibility, moderation state transitions, version lineage, rating
uniqueness and the instantiate flow.
