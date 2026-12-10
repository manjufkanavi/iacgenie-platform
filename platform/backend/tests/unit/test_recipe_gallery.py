# SPDX-License-Identifier: MPL-2.0
"""P5.6 recipe gallery - scoping, moderation, lineage, ratings, instantiate.

Offline and database-light: the DAO runs against a THROWAWAY SQLite file
(the queries stick to the PG/SQLite common subset), the router is stood up as
a MINIMAL FastAPI app with three seams neutralised - authentication
(``verify_token`` override), the repository (bound to the test engine) and
the architect agent (a recording stub for the instantiate flow). The F8.4
ability layer resolves roles through a hollow org repository, so the TOKEN
role decides floors exactly like a deployment without overrides.

The assertions that matter are the CONTRACT ones:

* a private recipe is invisible to everybody but its author - cross-user AND
  cross-org - and detail reads answer 404, not 403-with-a-hint;
* org recipes appear only inside the owning org (ambient org context, the
  same ``request.state.org_id`` F8.2 installs);
* only PENDING rows are decidable; approve/reject stamp the moderator;
* a new version SUPERSEDES its parent only once APPROVED (the shelf never
  blanks while re-review is in flight) and lineage stays readable;
* one rating per user per recipe, aggregates recomputed, withdrawal refunds;
* instantiate rides the EXISTING architect-session path and refuses recipes
  whose lineage root has no shipped templates.

Run with::

    cd platform/backend && .venv/bin/python -m pytest tests/unit/test_recipe_gallery.py -q
"""

import sys
import uuid
from pathlib import Path
from typing import Any, Dict, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import repositories.org_repository as org_repo_module
from middleware.auth_middleware import verify_token
from repositories.recipe_gallery import RecipeGalleryRepository
from routers import recipe_gallery as gallery_module
from routers.architect import get_architect_agent
from services import permissions as perms

ORG_A = "11111111-1111-1111-1111-111111111111"
ORG_B = "22222222-2222-2222-2222-222222222222"

ALICE = {"uid": "uid-alice", "email": "alice@example.com", "role": "member"}
BOB = {"uid": "uid-bob", "email": "bob@example.com", "role": "member"}
CAROL_OTHER_ORG = {"uid": "uid-carol", "email": "carol@example.com", "role": "member"}
MOD = {"uid": "uid-mod", "email": "mod@example.com", "role": "admin"}
VIEWER = {"uid": "uid-viewer", "email": "viewer@example.com", "role": "viewer"}

#: A slug that EXISTS in the shipped file catalog (services/architect/seeds),
#: so instantiate's renderability check passes honestly.
RENDERABLE_SLUG = "containerized-web-app"

_SCHEMA_SQL = """
CREATE TABLE recipes (
    id VARCHAR NOT NULL PRIMARY KEY,
    slug VARCHAR NOT NULL UNIQUE,
    intent_class VARCHAR NOT NULL,
    title VARCHAR NOT NULL,
    description TEXT,
    param_schema_json JSON NOT NULL,
    template_dir VARCHAR NOT NULL,
    variants_json JSON NOT NULL,
    versions INTEGER NOT NULL DEFAULT 1,
    is_active BOOLEAN NOT NULL DEFAULT 1,
    created_at TIMESTAMP,
    org_id VARCHAR,
    visibility VARCHAR NOT NULL DEFAULT 'private',
    moderation_status VARCHAR NOT NULL DEFAULT 'pending',
    moderated_at TIMESTAMP,
    moderated_by VARCHAR,
    submitted_by VARCHAR,
    category VARCHAR,
    version INTEGER NOT NULL DEFAULT 1,
    parent_recipe_id VARCHAR,
    rating_avg FLOAT NOT NULL DEFAULT 0,
    rating_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE recipe_tags (
    recipe_id VARCHAR NOT NULL,
    tag VARCHAR NOT NULL,
    PRIMARY KEY (recipe_id, tag)
);
CREATE TABLE recipe_ratings (
    id VARCHAR NOT NULL PRIMARY KEY,
    recipe_id VARCHAR NOT NULL,
    user_id VARCHAR NOT NULL,
    value INTEGER NOT NULL,
    created_at TIMESTAMP,
    updated_at TIMESTAMP,
    UNIQUE (recipe_id, user_id)
);
CREATE TABLE audit_logs (
    id VARCHAR NOT NULL PRIMARY KEY,
    user_id VARCHAR,
    org_id VARCHAR,
    action VARCHAR,
    resource_type VARCHAR,
    resource_id VARCHAR,
    details TEXT,
    ip_address VARCHAR,
    user_agent VARCHAR,
    created_at TIMESTAMP
);
"""


class HollowOrgRepository:
    """Tenancy layer answering NOTHING - token roles decide every floor."""

    def list_user_overrides(self, user_id: str):
        return []

    def get_membership(self, org_id: str, user_id: str):
        return None


class RecordingAgent:
    """Stand-in for ArchitectAgent: records propose() calls, returns a canned
    session payload shaped like the real one."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def propose(
        self, project_id: str, prompt: str, created_by: Optional[str] = None
    ) -> Dict[str, Any]:
        self.calls.append(
            {"project_id": project_id, "prompt": prompt, "created_by": created_by}
        )
        return {
            "session_id": str(uuid.uuid4()),
            "status": "proposed",
            "intent": "web_app",
            "options": [],
            "persisted": False,
        }


class CapturingSink:
    """EE-marketplace stand-in: records every published recipe."""

    def __init__(self, explode: bool = False) -> None:
        self.published: list[dict[str, Any]] = []
        self.explode = explode

    def publish(self, recipe: Dict[str, Any]) -> None:
        if self.explode:
            raise RuntimeError("storefront down")
        self.published.append(recipe)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def engine(tmp_path):
    url = f"sqlite:///{tmp_path / 'gallery.sqlite3'}"
    eng = create_engine(url, echo=False)
    with eng.begin() as conn:
        for statement in _SCHEMA_SQL.strip().split(";"):
            if statement.strip():
                conn.execute(text(statement))
    yield eng
    eng.dispose()


@pytest.fixture()
def repo(engine) -> RecipeGalleryRepository:
    return RecipeGalleryRepository(engine=engine)


@pytest.fixture()
def caller():
    """Mutable caller context: user + ambient org (F8.2 ``request.state.org_id``)."""
    return {"user": dict(ALICE), "org": ORG_A}


@pytest.fixture()
def agent() -> RecordingAgent:
    return RecordingAgent()


def make_client(caller: Dict[str, Any], repo: RecipeGalleryRepository, agent) -> TestClient:
    app = FastAPI()
    app.include_router(gallery_module.router)

    @app.middleware("http")
    async def _install_org_context(request, call_next):
        # Mirrors middleware/org_context.py: STATE_ATTRIBUTE == "org_id".
        request.state.org_id = caller.get("org")
        return await call_next(request)

    app.dependency_overrides[verify_token] = lambda: dict(caller["user"])
    app.dependency_overrides[gallery_module.get_recipe_gallery_repository_dep] = lambda: repo
    app.dependency_overrides[get_architect_agent] = lambda: agent
    return TestClient(app)


@pytest.fixture()
def wired(monkeypatch, caller, repo, agent):
    """Neutralise the ability layer's DB probes, then hand back a client."""
    monkeypatch.setattr(org_repo_module, "get_org_repository", lambda: HollowOrgRepository())
    perms.reset_lookups()
    client = make_client(caller, repo, agent)
    yield client
    perms.reset_lookups()


# ---------------------------------------------------------------------------
# Seeding helpers
# ---------------------------------------------------------------------------


def seed_curated(repo: RecipeGalleryRepository, *, slug: str, title: str, **extra: Any) -> Dict[str, Any]:
    """Platform-curated recipe: no author, public + approved (048 backfill state)."""
    row = repo.create_submission(
        title=title,
        slug=slug,
        description=extra.get("description", "curated seed"),
        intent_class=extra.get("intent_class", RENDERABLE_SLUG and "web_app"),
        category=extra.get("category"),
        tags=extra.get("tags", ()),
        visibility="public",
        submitted_by=None,
    )
    repo.moderate(row["id"], "approve", "system")
    return repo.get_raw_recipe(row["id"])  # type: ignore[return-value]


def submit(client: TestClient, **overrides: Any) -> Dict[str, Any]:
    body = {"title": "Three-tier blog stack", "description": "ALB + ECS + RDS"}
    body.update(overrides)
    response = client.post("/api/recipes", json=body)
    assert response.status_code == 201, response.text
    return response.json()["recipe"]


# ---------------------------------------------------------------------------
# 1. Scoping - private/org visibility is enforced server-side
# ---------------------------------------------------------------------------


def test_private_recipe_invisible_cross_user(wired, caller, repo):
    caller["user"] = dict(ALICE)
    recipe = submit(wired, title="Alice secret bench", visibility="private")

    caller["user"] = dict(BOB)  # same org, different human
    listing = wired.get("/api/recipes").json()
    assert recipe["id"] not in [item["id"] for item in listing["items"]]
    assert wired.get(f"/api/recipes/{recipe['id']}").status_code == 404

    caller["user"] = dict(MOD)  # an admin is not a ghost: private stays private
    listing = wired.get("/api/recipes").json()
    assert recipe["id"] not in [item["id"] for item in listing["items"]]

    caller["user"] = dict(ALICE)  # the author sees her own bench
    detail = wired.get(f"/api/recipes/{recipe['id']}")
    assert detail.status_code == 200
    assert detail.json()["visibility"] == "private"


def test_private_recipe_invisible_cross_org(wired, caller, repo):
    caller["user"] = dict(ALICE)
    caller["org"] = ORG_A
    recipe = submit(wired, title="Org A internal runbook", visibility="org")
    caller["user"] = dict(MOD)
    wired.post(f"/api/recipes/{recipe['id']}/moderate", json={"decision": "approve"})

    caller["user"] = dict(CAROL_OTHER_ORG)
    caller["org"] = ORG_B  # different tenant entirely
    listing = wired.get("/api/recipes").json()
    assert recipe["id"] not in [item["id"] for item in listing["items"]]
    assert wired.get(f"/api/recipes/{recipe['id']}").status_code == 404

    caller["org"] = ORG_A  # back in the owning org: visible
    listing = wired.get("/api/recipes").json()
    assert recipe["id"] in [item["id"] for item in listing["items"]]


def test_no_org_context_sees_only_public_and_own(wired, caller, repo):
    caller["user"] = dict(ALICE)
    caller["org"] = ORG_A
    org_recipe = submit(wired, title="Org scoped", visibility="org")
    own_private = submit(wired, title="My private", visibility="private")
    caller["user"] = dict(MOD)
    wired.post(f"/api/recipes/{org_recipe['id']}/moderate", json={"decision": "approve"})

    caller["user"] = dict(BOB)
    caller["org"] = None  # tenant-less stranger
    ids = [item["id"] for item in wired.get("/api/recipes").json()["items"]]
    assert org_recipe["id"] not in ids  # fail-closed: no tenant, no org rows
    assert own_private["id"] not in ids  # ... and nobody else's private

    caller["user"] = dict(ALICE)  # the author keeps her bench everywhere
    ids = [item["id"] for item in wired.get("/api/recipes").json()["items"]]
    assert own_private["id"] in ids


def test_pending_submission_absent_from_gallery_but_queued(wired, caller, repo):
    caller["user"] = dict(ALICE)
    recipe = submit(wired, title="Awaiting review")
    assert recipe["moderation_status"] == "pending"

    caller["user"] = dict(BOB)  # a stranger: the shelf stays clean
    listing = wired.get("/api/recipes").json()
    assert recipe["id"] not in [item["id"] for item in listing["items"]]

    wired.get("/api/recipes/pending")  # member: denied
    caller["user"] = dict(MOD)
    queued = wired.get("/api/recipes/pending").json()
    assert recipe["id"] in [item["id"] for item in queued["items"]]


# ---------------------------------------------------------------------------
# 2. Moderation state transitions
# ---------------------------------------------------------------------------


def test_submit_then_approve_puts_it_on_the_shelf(wired, caller, repo):
    caller["user"] = dict(ALICE)
    recipe = submit(wired, title="Shared starter kit", visibility="public", tags=["starter"])

    caller["user"] = dict(MOD)
    response = wired.post(f"/api/recipes/{recipe['id']}/moderate", json={"decision": "approve"})
    assert response.status_code == 200
    moderated = response.json()["recipe"]
    assert moderated["moderation_status"] == "approved"
    assert moderated["moderated_by"] == MOD["uid"]
    assert moderated["moderated_at"] is not None

    caller["user"] = dict(BOB)
    listing = wired.get("/api/recipes").json()
    assert recipe["id"] in [item["id"] for item in listing["items"]]


def test_reject_hides_forever_without_a_second_verdict(wired, caller, repo):
    caller["user"] = dict(ALICE)
    recipe = submit(wired, title="Spam candidate")

    caller["user"] = dict(MOD)
    rejected = wired.post(
        f"/api/recipes/{recipe['id']}/moderate", json={"decision": "reject", "note": "dup"}
    )
    assert rejected.status_code == 200
    assert rejected.json()["recipe"]["moderation_status"] == "rejected"

    again = wired.post(f"/api/recipes/{recipe['id']}/moderate", json={"decision": "approve"})
    assert again.status_code == 409
    assert again.json()["detail"]["code"] == "MODERATION_STATE_CONFLICT"


def test_moderation_floor_is_admin(wired, caller, repo):
    caller["user"] = dict(ALICE)
    recipe = submit(wired, title="Needs an adult")

    caller["user"] = dict(VIEWER)
    assert wired.get("/api/recipes/pending").status_code == 403
    denied = wired.post(f"/api/recipes/{recipe['id']}/moderate", json={"decision": "approve"})
    assert denied.status_code == 403
    assert denied.json()["detail"]["code"] == "INSUFFICIENT_PERMISSIONS"

    caller["user"] = dict(MOD)
    assert wired.get("/api/recipes/pending").status_code == 200


def test_duplicate_slug_is_a_coded_409(wired, caller, repo):
    caller["user"] = dict(ALICE)
    submit(wired, title="Unique Thing", slug="unique-thing")
    clash = wired.post("/api/recipes", json={"title": "Imposter", "slug": "unique-thing"})
    assert clash.status_code == 409
    assert clash.json()["detail"]["code"] == "SLUG_TAKEN"


def test_approval_notifies_marketplace_sink_only_when_public(wired, caller, repo, monkeypatch):
    from services import recipe_marketplace

    sink = CapturingSink()
    monkeypatch.setattr(recipe_marketplace, "_registered_sink", sink)

    caller["user"] = dict(ALICE)
    public_one = submit(
        wired,
        title="Public listing",
        visibility="public",
        template_dir="templates/containerized-web-app",
        param_schema={"region": "us-east-1"},
    )
    private_one = submit(wired, title="Quiet bench", visibility="private")

    caller["user"] = dict(MOD)
    wired.post(f"/api/recipes/{public_one['id']}/moderate", json={"decision": "approve"})
    wired.post(f"/api/recipes/{private_one['id']}/moderate", json={"decision": "approve"})
    assert [row["id"] for row in sink.published] == [public_one["id"]]
    # The sink receives the RENDERABLE recipe (template pointer + schema), not
    # the browsing projection - an EE storefront cannot rebuild a listing from
    # a card summary.
    announced = sink.published[0]
    assert announced["template_dir"] == "templates/containerized-web-app"
    assert announced["param_schema"] == {"region": "us-east-1"}


def test_storefront_outage_never_rolls_back_a_verdict(wired, caller, repo, monkeypatch):
    from services import recipe_marketplace

    monkeypatch.setattr(recipe_marketplace, "_registered_sink", CapturingSink(explode=True))
    caller["user"] = dict(ALICE)
    recipe = submit(wired, title="Flaky shop", visibility="public")
    caller["user"] = dict(MOD)
    response = wired.post(f"/api/recipes/{recipe['id']}/moderate", json={"decision": "approve"})
    assert response.status_code == 200
    assert response.json()["recipe"]["moderation_status"] == "approved"


# ---------------------------------------------------------------------------
# 3. Version lineage
# ---------------------------------------------------------------------------


def test_new_version_supersedes_only_after_approval(wired, caller, repo):
    caller["user"] = dict(ALICE)
    original = submit(wired, title="Blog stack", slug="blog-stack", visibility="public", tags=["web"])
    wired.post(f"/api/recipes/{original['id']}/moderate", json={"decision": "approve"})
    caller["user"] = dict(MOD)
    wired.post(f"/api/recipes/{original['id']}/moderate", json={"decision": "approve"})

    caller["user"] = dict(ALICE)
    child = wired.post(
        f"/api/recipes/{original['id']}/versions", json={"description": "Graviton defaults"}
    )
    assert child.status_code == 201
    child_row = child.json()["recipe"]
    assert child_row["version"] == 2
    assert child_row["parent_recipe_id"] == original["id"]
    assert child_row["slug"] == "blog-stack-v2"
    assert child_row["moderation_status"] == "pending"

    # Pending child: the SHELF keeps serving the parent (no blank window).
    caller["user"] = dict(BOB)
    ids = [item["id"] for item in wired.get("/api/recipes").json()["items"]]
    assert original["id"] in ids and child_row["id"] not in ids

    # Approve the child: the parent is retired, lineage intact.
    caller["user"] = dict(MOD)
    wired.post(f"/api/recipes/{child_row['id']}/moderate", json={"decision": "approve"})
    caller["user"] = dict(BOB)
    ids = [item["id"] for item in wired.get("/api/recipes").json()["items"]]
    assert child_row["id"] in ids and original["id"] not in ids

    lineage = wired.get(f"/api/recipes/{child_row['id']}/versions").json()
    relations = {entry["id"]: entry["relation"] for entry in lineage["versions"]}
    assert relations == {original["id"]: "ancestor", child_row["id"]: "current"}


def test_rejected_child_leaves_parent_on_the_shelf(wired, caller, repo):
    caller["user"] = dict(ALICE)
    original = submit(wired, title="Stable thing", slug="stable-thing", visibility="public")
    caller["user"] = dict(MOD)
    wired.post(f"/api/recipes/{original['id']}/moderate", json={"decision": "approve"})

    caller["user"] = dict(ALICE)
    bad_child = wired.post(f"/api/recipes/{original['id']}/versions", json={"title": "Malicious tweak"})
    child_id = bad_child.json()["recipe"]["id"]
    caller["user"] = dict(MOD)
    wired.post(f"/api/recipes/{child_id}/moderate", json={"decision": "reject"})

    caller["user"] = dict(BOB)
    ids = [item["id"] for item in wired.get("/api/recipes").json()["items"]]
    assert original["id"] in ids and child_id not in ids


def test_only_author_may_version(wired, caller, repo):
    caller["user"] = dict(ALICE)
    recipe = submit(wired, title="Mine alone")
    caller["user"] = dict(BOB)
    response = wired.post(f"/api/recipes/{recipe['id']}/versions", json={"title": "Not mine"})
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "VERSION_AUTHOR_ONLY"


# ---------------------------------------------------------------------------
# 4. Ratings - uniqueness + aggregates
# ---------------------------------------------------------------------------


def _approved_public(wired, caller, repo, title="Rated thing", slug="rated-thing"):
    caller["user"] = dict(ALICE)
    recipe = submit(wired, title=title, slug=slug, visibility="public")
    caller["user"] = dict(MOD)
    wired.post(f"/api/recipes/{recipe['id']}/moderate", json={"decision": "approve"})
    return recipe


def test_one_vote_per_user_with_recomputed_aggregates(wired, caller, repo):
    recipe = _approved_public(wired, caller, repo)

    caller["user"] = dict(ALICE)
    first = wired.post(f"/api/recipes/{recipe['id']}/rate", json={"value": 4})
    assert first.status_code == 200
    assert first.json()["rating_avg"] == 4.0 and first.json()["rating_count"] == 1

    # Second vote by the SAME user REPLACES, never stacks.
    second = wired.post(f"/api/recipes/{recipe['id']}/rate", json={"value": 2})
    assert second.json()["rating_avg"] == 2.0 and second.json()["rating_count"] == 1

    caller["user"] = dict(BOB)
    third = wired.post(f"/api/recipes/{recipe['id']}/rate", json={"value": 5})
    assert third.json()["rating_avg"] == 3.5 and third.json()["rating_count"] == 2

    detail = wired.get(f"/api/recipes/{recipe['id']}").json()
    assert detail["my_rating"] == 5
    assert detail["rating_avg"] == 3.5

    withdrawn = wired.delete(f"/api/recipes/{recipe['id']}/rate")
    assert withdrawn.status_code == 200
    assert withdrawn.json()["rating_count"] == 1
    assert wired.delete(f"/api/recipes/{recipe['id']}/rate").status_code == 404


def test_rating_range_and_target_validation(wired, caller, repo):
    recipe = _approved_public(wired, caller, repo)
    caller["user"] = dict(ALICE)
    assert wired.post(f"/api/recipes/{recipe['id']}/rate", json={"value": 0}).status_code == 422
    assert wired.post(f"/api/recipes/{recipe['id']}/rate", json={"value": 6}).status_code == 422

    # Invisible recipe: 404 - voting must not prove existence.
    caller["user"] = dict(ALICE)
    secret = submit(wired, title="Hidden ballot box", visibility="private")
    caller["user"] = dict(BOB)
    assert wired.post(f"/api/recipes/{secret['id']}/rate", json={"value": 5}).status_code == 404


# ---------------------------------------------------------------------------
# 5. Instantiate - the existing architect-session path
# ---------------------------------------------------------------------------


def test_instantiate_creates_architect_session_via_existing_path(wired, caller, repo, agent):
    recipe = _approved_public(
        wired, caller, repo, title="Containerized web app", slug=RENDERABLE_SLUG
    )
    caller["user"] = dict(BOB)
    response = wired.post(
        f"/api/recipes/{recipe['id']}/instantiate",
        json={"project_id": "proj-42", "notes": "us-east-1, graviton"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["session_id"] and payload["status"] == "proposed"
    assert payload["recipe_id"] == recipe["id"]
    assert payload["recipe_slug"] == RENDERABLE_SLUG

    assert len(agent.calls) == 1
    call = agent.calls[0]
    assert call["project_id"] == "proj-42"
    assert call["created_by"] == BOB["uid"]
    assert RENDERABLE_SLUG in call["prompt"]
    assert "us-east-1, graviton" in call["prompt"]


def test_instantiate_follows_lineage_to_renderable_root(wired, caller, repo, agent):
    recipe = _approved_public(wired, caller, repo, slug=RENDERABLE_SLUG)
    caller["user"] = dict(MOD)
    wired.post(f"/api/recipes/{recipe['id']}/moderate", json={"decision": "approve"})
    caller["user"] = dict(ALICE)
    child = wired.post(f"/api/recipes/{recipe['id']}/versions", json={"title": "Refreshed"})
    child_id = child.json()["recipe"]["id"]
    caller["user"] = dict(MOD)
    wired.post(f"/api/recipes/{child_id}/moderate", json={"decision": "approve"})

    caller["user"] = dict(BOB)
    response = wired.post(f"/api/recipes/{child_id}/instantiate", json={"project_id": "proj-7"})
    assert response.status_code == 200
    assert response.json()["recipe_slug"] == RENDERABLE_SLUG  # root, not "-v2"


def test_instantiate_refuses_unshipped_templates(wired, caller, repo, agent):
    recipe = _approved_public(wired, caller, repo, title="Imaginary topology", slug="imaginary-topo")
    caller["user"] = dict(BOB)
    response = wired.post(f"/api/recipes/{recipe['id']}/instantiate", json={"project_id": "p"})
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "RECIPE_NOT_RENDERABLE"
    assert agent.calls == []


def test_instantiate_respects_visibility(wired, caller, repo, agent):
    caller["user"] = dict(ALICE)
    secret = submit(wired, title="Secret sauce", slug=RENDERABLE_SLUG, visibility="private")
    caller["user"] = dict(BOB)
    assert (
        wired.post(f"/api/recipes/{secret['id']}/instantiate", json={"project_id": "p"}).status_code
        == 404
    )
    assert agent.calls == []


# ---------------------------------------------------------------------------
# 6. Browse mechanics - filters, facets, pagination
# ---------------------------------------------------------------------------


def test_filters_facets_and_pagination(wired, caller, repo):
    caller["user"] = dict(ALICE)
    for index in range(5):
        recipe = submit(
            wired,
            title=f"Weather service {index}",
            slug=f"weather-{index}",
            category="compute",
            tags=["kubernetes"],
            visibility="public",
        )
        caller["user"] = dict(MOD)
        wired.post(f"/api/recipes/{recipe['id']}/moderate", json={"decision": "approve"})
        caller["user"] = dict(ALICE)
    dlh = submit(wired, title="Data lake house", slug="dlh", category="analytics", visibility="public")
    caller["user"] = dict(MOD)
    wired.post(f"/api/recipes/{dlh['id']}/moderate", json={"decision": "approve"})

    listing = wired.get("/api/recipes", params={"q": "weather"}).json()
    assert listing["total"] == 5

    tagged = wired.get("/api/recipes", params={"tag": "kubernetes"}).json()
    assert tagged["total"] == 5

    categorized = wired.get("/api/recipes", params={"category": "analytics"}).json()
    assert categorized["total"] == 1

    caller["user"] = dict(ALICE)  # back to the author for the personal lenses
    mine = wired.get("/api/recipes", params={"mine": "true"}).json()
    assert mine["total"] == 6

    paged = wired.get("/api/recipes", params={"limit": 2, "offset": 4, "sort": "title"}).json()
    assert paged["total"] == 6 and len(paged["items"]) == 2

    categories = wired.get("/api/recipes/categories").json()
    assert categories["categories"] == ["analytics", "compute"]


def test_sort_by_rating_orders_votes_first(wired, caller, repo):
    low = _approved_public(wired, caller, repo, title="Low rated", slug="low-rated")
    caller["user"] = dict(ALICE)
    wired.post(f"/api/recipes/{low['id']}/rate", json={"value": 2})
    high = submit(wired, title="High rated", slug="high-rated", visibility="public")
    caller["user"] = dict(MOD)
    wired.post(f"/api/recipes/{high['id']}/moderate", json={"decision": "approve"})
    caller["user"] = dict(ALICE)
    wired.post(f"/api/recipes/{high['id']}/rate", json={"value": 5})

    ordered = wired.get("/api/recipes", params={"sort": "rated"}).json()
    titles = [item["title"] for item in ordered["items"]]
    assert titles.index("High rated") < titles.index("Low rated")


# ---------------------------------------------------------------------------
# 7. Migration shape (cheap structural pin, style of the chain tests)
# ---------------------------------------------------------------------------


def test_migration_048_shape():
    source = (BACKEND_ROOT / "migrations" / "versions" / "048_recipe_gallery.py").read_text()
    assert 'revision = "048"' in source
    assert 'down_revision = "047"' in source
    for fragment in (
        "ADD COLUMN IF NOT EXISTS org_id UUID",
        "visibility VARCHAR NOT NULL DEFAULT 'private'",
        "moderation_status VARCHAR NOT NULL DEFAULT 'pending'",
        "parent_recipe_id",
        "CREATE TABLE IF NOT EXISTS recipe_tags",
        "CREATE TABLE IF NOT EXISTS recipe_ratings",
        "UNIQUE (recipe_id, user_id)",
        "WHERE submitted_by IS NULL",
    ):
        assert fragment in source, fragment
