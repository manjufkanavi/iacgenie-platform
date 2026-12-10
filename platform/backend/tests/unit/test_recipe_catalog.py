# SPDX-License-Identifier: MPL-2.0
"""F3.2 recipe catalog - catalog integrity, validation, rendering and the read API.

Everything here runs OFFLINE and WITHOUT a database: the catalog is a directory of
``meta.json`` plus OpenTofu templates, the validator is pure Python, and the router
tests stand up a MINIMAL FastAPI app with the auth dependency overridden (the same
strategy as ``tests/unit/test_cost_api.py``).

The interesting assertions are the ones that protect the doctrine rather than the
mechanics:

* every shipped (recipe, variant) pair must RENDER - a manifest pointing at a
  missing template would otherwise surface only when an agent picks that recipe;
* rendered artifacts must contain no unresolved ``@@`` tokens and balanced braces,
  because a half-substituted template shipped to `tofu apply` is the failure mode
  this feature exists to prevent;
* parameter faults must come back as a LIST naming the offending fields, so a form
  can highlight them all in one pass.

When the ``tofu`` binary happens to be installed, one extra test feeds the rendered
output through ``tofu fmt`` for a genuine parser verdict; it SKIPS (rather than
fails) where OpenTofu is absent, keeping the suite runnable anywhere.

Run with::

    cd platform/backend && .venv/bin/python -m pytest tests/unit/test_recipe_catalog.py -q
"""

import asyncio
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # platform/backend

import routers.architect as architect_router  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services.architect import (  # noqa: E402
    CATALOG_DIR,
    CatalogError,
    ParamValidationError,
    apply_defaults,
    get_recipe,
    list_variants,
    load_catalog,
    render_variant,
    seed_database,
    seed_database_async,
    unsupported_keywords,
    validate_params,
)

EXPECTED_SLUGS = {"containerized-web-app", "saas-backend", "data-lake"}
EXPECTED_INTENTS = {
    "containerized-web-app": "web_app",
    "saas-backend": "api_backend",
    "data-lake": "analytics",
}
TOKEN_RE = re.compile(r"@@[A-Za-z_][A-Za-z0-9_]*@@")

#: Minimal REQUIRED parameters per recipe - everything else must arrive as a
#: schema default, which is exactly what the agent sends for a lazy proposal.
REQUIRED_ONLY_PARAMS = {
    "containerized-web-app": {"app_name": "demo"},
    "saas-backend": {"app_name": "demo"},
    "data-lake": {"org_name": "acme-analytics"},
}

TEST_USER = {"uid": "uid-architect-tester", "email": "architect@example.com", "role": "admin"}


# ---------------------------------------------------------------------------
# Helpers / doubles
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def catalog() -> List[Dict[str, Any]]:
    return load_catalog()


@pytest.fixture(scope="module")
def client() -> TestClient:
    """Minimal app carrying ONLY the architect router, with auth neutralised."""
    app = FastAPI()
    app.include_router(architect_router.router)
    app.dependency_overrides[verify_access_token] = lambda: dict(TEST_USER)
    return TestClient(app)


class RecordingAdapter:
    """Records the SQL a seeder emits; stands in for the Postgres adapter."""

    def __init__(self) -> None:
        self.calls: List[Dict[str, Any]] = []

    async def execute_command(self, sql: str, params: Dict[str, Any] = None):
        self.calls.append({"sql": " ".join(sql.split()), "params": params or {}})
        return [("ok",)]


def all_pairs(catalog: List[Dict[str, Any]]) -> List[tuple]:
    return [(recipe["slug"], variant["key"]) for recipe in catalog for variant in recipe["variants"]]


# ---------------------------------------------------------------------------
# 1. Catalog shape
# ---------------------------------------------------------------------------


def test_catalog_has_exactly_three_recipes(catalog):
    assert len(catalog) == 3


def test_catalog_slugs_are_the_curated_three(catalog):
    assert {recipe["slug"] for recipe in catalog} == EXPECTED_SLUGS


def test_every_recipe_carries_three_variants(catalog):
    for recipe in catalog:
        assert len(recipe["variants"]) == 3, recipe["slug"]
        keys = [variant["key"] for variant in recipe["variants"]]
        assert len(set(keys)) == 3, f"duplicate variant keys in {recipe['slug']}"


def test_expected_variant_keys_shipped(catalog):
    expected = {
        "containerized-web-app": {"ecs-fargate", "ec2-asg", "lambda-apigw"},
        "saas-backend": {"rds-postgres", "aurora-serverless-v2", "dynamodb"},
        "data-lake": {"s3-glue-athena", "emr-serverless", "redshift-serverless"},
    }
    for recipe in catalog:
        assert {variant["key"] for variant in recipe["variants"]} == expected[recipe["slug"]]


def test_intent_classes_match_the_doctrine(catalog):
    for recipe in catalog:
        assert recipe["intent_class"] == EXPECTED_INTENTS[recipe["slug"]]


def test_every_param_schema_is_an_object_with_properties(catalog):
    for recipe in catalog:
        schema = recipe["param_schema"]
        assert schema["type"] == "object", recipe["slug"]
        assert schema.get("properties"), recipe["slug"]
        assert "required" in schema, recipe["slug"]


def test_variants_carry_badges_and_notes(catalog):
    for recipe in catalog:
        for variant in recipe["variants"]:
            assert isinstance(variant["badges"], list) and variant["badges"]
            assert isinstance(variant["notes"], str) and variant["notes"].strip()
            assert variant["title"].strip()


def test_get_recipe_and_list_variants_helpers(catalog):
    recipe = get_recipe("saas-backend")
    assert recipe is not None and recipe["slug"] == "saas-backend"
    assert get_recipe("does-not-exist") is None
    assert len(list_variants("saas-backend")) == 3
    assert list_variants("does-not-exist") == []


# ---------------------------------------------------------------------------
# 2. Manifest files and template existence
# ---------------------------------------------------------------------------


def test_meta_json_files_parse_on_disk():
    manifests = sorted(CATALOG_DIR.glob("*/meta.json"))
    assert len(manifests) == 3
    for path in manifests:
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload["slug"] == path.parent.name


def test_listed_template_files_exist_on_disk(catalog):
    backend_root = CATALOG_DIR.parents[2]
    for recipe in catalog:
        assert recipe["template_files"], recipe["slug"]
        for relative in recipe["template_files"]:
            candidate = backend_root / relative
            assert candidate.is_file(), f"missing template {candidate}"
            assert candidate.stat().st_size > 0


def test_loader_rejects_a_malformed_manifest(tmp_path, monkeypatch):
    """A broken shipped recipe must fail LOUDLY, not halfway through a proposal."""
    import services.architect.catalog as catalog_module

    seeds = tmp_path / "seeds"
    (seeds / "broken").mkdir(parents=True)
    (seeds / "broken" / "meta.json").write_text(
        json.dumps({"slug": "broken", "intent_class": "web_app"}), encoding="utf-8"
    )
    monkeypatch.setattr(catalog_module, "CATALOG_DIR", seeds)
    with pytest.raises(CatalogError):
        catalog_module.load_catalog()


def test_unsupported_schema_keyword_is_reported():
    schema = {
        "type": "object",
        "properties": {"app_name": {"type": "string", "pattern": "^[a-z]+$"}},
    }
    assert unsupported_keywords(schema) == ["pattern"]
    assert unsupported_keywords({"type": "object", "properties": {"a": {"type": "string"}}}) == []


# ---------------------------------------------------------------------------
# 3. Parameter validation
# ---------------------------------------------------------------------------


def test_validate_params_accepts_valid_input():
    schema = {
        "type": "object",
        "required": ["app_name"],
        "properties": {
            "app_name": {"type": "string"},
            "region": {"type": "string", "default": "us-east-1", "enum": ["us-east-1", "eu-west-1"]},
            "port": {"type": "integer", "default": 8080, "minimum": 1, "maximum": 65535},
            "flag": {"type": "boolean", "default": True},
        },
    }
    assert validate_params(schema, {"app_name": "demo", "port": 443, "flag": False}) == []


def test_missing_required_field_is_named_in_the_errors():
    schema = {"type": "object", "required": ["app_name"], "properties": {"app_name": {"type": "string"}}}
    errors = validate_params(schema, {})
    assert errors and "app_name" in errors[0]


def test_wrong_type_is_rejected():
    schema = {"type": "object", "properties": {"container_port": {"type": "integer"}}}
    errors = validate_params(schema, {"container_port": "eighty"})
    assert errors and "container_port" in errors[0]
    # booleans are ints in Python - they must NOT sneak through as numbers
    assert validate_params({"type": "object", "properties": {"n": {"type": "integer"}}}, {"n": True})


def test_enum_violation_is_rejected():
    schema = {"type": "object", "properties": {"environment": {"type": "string", "enum": ["dev", "prod"]}}}
    errors = validate_params(schema, {"environment": "qa"})
    assert errors and "environment" in errors[0]
    assert "qa" in errors[0]


def test_minimum_and_maximum_violations_are_rejected():
    schema = {
        "type": "object",
        "properties": {
            "container_port": {"type": "integer", "minimum": 1, "maximum": 65535},
            "allocated_storage": {"type": "integer", "minimum": 20},
        },
    }
    assert validate_params(schema, {"container_port": 0})
    assert validate_params(schema, {"container_port": 70000})
    assert validate_params(schema, {"allocated_storage": 5})
    assert validate_params(schema, {"container_port": 8080, "allocated_storage": 20}) == []


def test_apply_defaults_fills_region_and_environment():
    recipe = get_recipe("containerized-web-app")
    normalized = apply_defaults(recipe["param_schema"], {"app_name": "demo"})
    assert normalized["region"] == "us-east-1"
    assert normalized["environment"] == "staging"
    assert normalized["container_port"] == 8080
    assert normalized["desired_capacity"] == 2
    assert normalized["enable_https"] is True


def test_apply_defaults_does_not_mutate_the_caller_dict():
    schema = {"type": "object", "properties": {"region": {"type": "string", "default": "us-east-1"}}}
    incoming = {"app_name": "demo"}
    normalized = apply_defaults(schema, incoming)
    assert incoming == {"app_name": "demo"}
    assert normalized["region"] == "us-east-1"


def test_apply_defaults_never_invents_a_required_value():
    schema = {"type": "object", "required": ["app_name"], "properties": {"app_name": {"type": "string"}}}
    assert apply_defaults(schema, {}) == {}


# ---------------------------------------------------------------------------
# 4. Rendering
# ---------------------------------------------------------------------------


def test_ecs_fargate_renders_three_clean_files():
    rendered = render_variant("containerized-web-app", "ecs-fargate", {"app_name": "demo"})
    assert len(rendered["files"]) == 3
    joined = "\n".join(rendered["files"].values())
    for relative, content in rendered["files"].items():
        assert content.strip(), relative
        assert TOKEN_RE.search(content) is None, f"unresolved token in {relative}"
    assert 'provider "aws"' in joined
    assert 'required_version = ">= 1.6"' in joined
    assert 'version = "~> 5.0"' in joined


def test_rendered_brat_values_follow_the_schema_defaults():
    rendered = render_variant("containerized-web-app", "ecs-fargate", {"app_name": "demo"})
    variables = [
        content for relative, content in rendered["files"].items() if relative.endswith(".variables.tf.tpl")
    ][0]
    assert 'default     = "@@app_name@@"'.replace("@@app_name@@", "demo") in variables
    assert "default     = 8080" in variables
    assert "default     = true" in variables
    assert rendered["params_normalized"]["environment"] == "staging"


def test_invalid_params_raise_param_validation_error_naming_fields():
    with pytest.raises(ParamValidationError) as excinfo:
        render_variant("containerized-web-app", "ecs-fargate", {})
    assert any("app_name" in message for message in excinfo.value.errors)

    with pytest.raises(ParamValidationError) as excinfo:
        render_variant("containerized-web-app", "ecs-fargate", {"app_name": "demo", "environment": "qa"})
    assert any("environment" in message for message in excinfo.value.errors)

    with pytest.raises(ParamValidationError) as excinfo:
        render_variant("containerized-web-app", "ecs-fargate", {"app_name": "demo", "container_port": 0})
    assert any("container_port" in message for message in excinfo.value.errors)


def test_unknown_recipe_and_variant_raise_catalog_error():
    with pytest.raises(CatalogError):
        render_variant("nope", "ecs-fargate", {"app_name": "demo"})
    with pytest.raises(CatalogError):
        render_variant("saas-backend", "not-a-variant", {"app_name": "demo"})


def test_all_nine_pairs_render_with_defaults_only(catalog):
    pairs = all_pairs(catalog)
    assert len(pairs) == 9
    for slug, variant_key in pairs:
        rendered = render_variant(slug, variant_key, dict(REQUIRED_ONLY_PARAMS[slug]))
        assert rendered["files"], f"{slug}/{variant_key} rendered no files"
        assert len(rendered["files"]) == 3
        for relative, content in rendered["files"].items():
            assert content.strip(), f"{slug}/{variant_key}:{relative} is empty"
            assert TOKEN_RE.search(content) is None, f"{slug}/{variant_key}:{relative} has leftover tokens"


def test_rendered_hcl_has_balanced_braces(catalog):
    for slug, variant_key in all_pairs(catalog):
        rendered = render_variant(slug, variant_key, dict(REQUIRED_ONLY_PARAMS[slug]))
        for relative, content in rendered["files"].items():
            assert content.count("{") == content.count("}"), f"{slug}/{variant_key}:{relative} unbalanced braces"


def test_optional_resources_are_gated_by_count_ternaries():
    """Conditional resources stay LINEAR: a `count` ternary, never branching HCL."""
    rendered = render_variant("saas-backend", "rds-postgres", {"app_name": "demo", "enable_cache": True})
    joined = "\n".join(rendered["files"].values())
    assert "count" in joined and "? 1 : 0" in joined
    disabled = render_variant("saas-backend", "rds-postgres", {"app_name": "demo", "enable_cache": False})
    assert "\n".join(disabled["files"].values()) != joined


def test_renderer_escapes_quotes_inside_string_parameters():
    hostile = render_variant(
        "containerized-web-app", "ecs-fargate", {"app_name": 'ev"il\\name'}
    )
    joined = "\n".join(hostile["files"].values())
    assert '"evil\\name"' in joined or 'ev\\"il' in joined
    assert TOKEN_RE.search(joined) is None


def test_tofu_parses_every_rendered_artifact_when_installed(catalog):
    """Parser verdict from the real thing - skipped where OpenTofu is absent."""
    executable = shutil.which("tofu") or shutil.which("terraform")
    if executable is None:
        pytest.skip("OpenTofu/Terraform binary not available in this environment")

    with tempfile.TemporaryDirectory() as tmp:
        for slug, variant_key in all_pairs(catalog):
            rendered = render_variant(slug, variant_key, dict(REQUIRED_ONLY_PARAMS[slug]))
            target = Path(tmp) / slug / variant_key
            target.mkdir(parents=True, exist_ok=True)
            for relative, content in rendered["files"].items():
                (target / Path(relative).name.replace(".tpl", ".tf")).write_text(content, encoding="utf-8")
            completed = subprocess.run(
                [executable, "fmt", str(target)], capture_output=True, text=True, check=False
            )
            diagnostics = (completed.stderr or "") + (completed.stdout or "")
            assert "Error" not in diagnostics, f"{slug}/{variant_key}: {diagnostics[:400]}"


# ---------------------------------------------------------------------------
# 5. Seeding
# ---------------------------------------------------------------------------


def test_seed_database_without_adapter_reports_the_no_op():
    assert seed_database(None)["reason"] == "no-adapter"
    assert seed_database(None)["seeded"] == 0


def test_seed_database_upserts_every_recipe_once():
    adapter = RecordingAdapter()
    summary = asyncio.run(seed_database_async(adapter))
    assert summary["seeded"] == 3
    assert set(summary["slugs"]) == EXPECTED_SLUGS
    assert summary["failures"] == []
    assert len(adapter.calls) == 3
    for call in adapter.calls:
        assert "INSERT INTO recipes" in call["sql"]
        assert "ON CONFLICT (slug) DO UPDATE" in call["sql"]
        assert call["params"]["slug"] in EXPECTED_SLUGS
        json.loads(call["params"]["param_schema_json"])  # must be serialisable JSON
        json.loads(call["params"]["variants_json"])


def test_seed_database_sync_entry_point_matches_the_async_one():
    adapter = RecordingAdapter()
    summary = seed_database(adapter)
    assert summary["seeded"] == 3
    assert len(adapter.calls) == 3


def test_seed_database_reports_an_unusable_adapter():
    class Bare:
        pass

    summary = seed_database(Bare())
    assert summary["seeded"] == 0
    assert summary["reason"] == "unsupported-adapter"


# ---------------------------------------------------------------------------
# 6. Read API
# ---------------------------------------------------------------------------


def test_list_recipes_returns_the_whole_catalog(client):
    response = client.get("/api/architect/recipes")
    assert response.status_code == 200
    payload = response.json()
    assert len(payload["recipes"]) == 3
    assert payload["count"] == 3
    for recipe in payload["recipes"]:
        assert set(recipe) >= {
            "slug",
            "intent_class",
            "title",
            "description",
            "param_schema",
            "variants",
            "template_files",
        }
        assert len(recipe["variants"]) == 3


def test_single_recipe_lookup(client):
    response = client.get("/api/architect/recipes/saas-backend")
    assert response.status_code == 200
    assert response.json()["slug"] == "saas-backend"


def test_unknown_recipe_is_a_plain_404(client):
    response = client.get("/api/architect/recipes/not-a-recipe")
    assert response.status_code == 404
    assert response.json() == {"detail": "recipe not found"}


def test_render_preview_returns_files(client):
    response = client.post(
        "/api/architect/recipes/containerized-web-app/render-preview",
        json={"variant_key": "ecs-fargate", "params": {"app_name": "demo"}},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["preview_only"] is True
    assert len(payload["files"]) == 3
    assert payload["params_normalized"]["region"] == "us-east-1"
    joined = "\n".join(payload["files"].values())
    assert 'provider "aws"' in joined
    for content in payload["files"].values():
        assert content.strip()
        assert TOKEN_RE.search(content) is None


def test_render_preview_rejects_bad_parameters_with_flat_errors(client):
    response = client.post(
        "/api/architect/recipes/saas-backend/render-preview",
        json={"variant_key": "dynamodb", "params": {"app_name": "demo", "table_billing": "barter"}},
    )
    assert response.status_code == 422
    payload = response.json()
    assert payload["errors"], payload
    assert any("table_billing" in message for message in payload["errors"])


def test_render_preview_requires_a_variant_key(client):
    response = client.post(
        "/api/architect/recipes/data-lake/render-preview",
        json={"params": {"org_name": "acme"}},
    )
    assert response.status_code == 422  # FastAPI body validation


def test_render_preview_unknown_variant_is_404(client):
    response = client.post(
        "/api/architect/recipes/data-lake/render-preview",
        json={"variant_key": "snowflake", "params": {"org_name": "acme"}},
    )
    assert response.status_code == 404
    assert response.json() == {"detail": "recipe not found"}


def test_router_is_mounted_by_the_application_factory():
    """Guard against the catalog drifting away from ``create_app``."""
    source = (Path(__file__).resolve().parents[2] / "app_factory.py").read_text(encoding="utf-8")
    assert "from routers.architect import router as architect_router" in source
    assert "app.include_router(architect_router)" in source
