# SPDX-License-Identifier: MPL-2.0
"""F3.3 Architect agent - intent, shortlist, constrained render, options, router.

EVERYTHING HERE RUNS OFFLINE. No database, no network, no ``tofu`` binary, no
model: the LLM seam is injected (a fake that raises, a fake that answers, a
network-free :class:`~services.architect.intent.HeuristicLlm`), the DB seam is a
tiny recording adapter, and the OpenTofu binary is mocked ABSENT so the honest
"structural checks only" verdict is what gets asserted.

The assertions protect the doctrine rather than the mechanics:

* the agent SELECTS from the catalog - every option's files come from
  ``render_variant``, never from the model;
* a proposal ALWAYS completes: one poisoned (recipe, variant) pair degrades to a
  single ``invalid`` card instead of aborting the whole proposal;
* ambiguity is admitted, not papered over - a gibberish prompt classifies as
  ``unknown`` with 0.0 confidence and draws options from MULTIPLE recipes;
* ordering is deterministic, so "best match" means the same thing tomorrow;
* persistence is reported honestly (``persisted`` flag, ``artifacts_available``).

Run with::

    cd platform/backend && .venv/bin/python -m pytest tests/unit/test_architect_agent.py -q
"""

import asyncio
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # platform/backend

import routers.architect as architect_router  # noqa: E402
import services.architect.agent as agent_module  # noqa: E402
import services.architect.catalog as catalog_module  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services.architect.agent import (  # noqa: E402
    BEST_MATCH_BADGE,
    GENERAL_FIT_BADGE,
    MAX_OPTIONS,
    ArchitectAgent,
    ProposalStore,
    build_params,
    crude_spec,
    get_agent,
    price_options,
    rank_candidates,
    shortlist_recipes,
    validate_with_tofu,
    _default_validate,
)
from services.architect.catalog import ParamValidationError  # noqa: E402
from services.architect.intent import (  # noqa: E402
    INTENT_CLASSES,
    KEYWORD_RULES,
    HeuristicLlm,
    aclassify_intent,
    classify_intent,
    classify_intent_heuristic,
    parse_intent_reply,
)

TEST_USER = {"uid": "uid-architect-agent", "email": "agent@example.com", "role": "admin"}

WEB_APP_PROMPT = "deploy a containerized web app with docker"


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class ExplodingLlm:
    """A model that is simply not reachable. The flow must survive it."""

    async def acomplete(self, messages: List[Dict[str, str]], **_: Any) -> str:
        raise ConnectionError("connection refused to 127.0.0.1:8000")

    def complete(self, messages: List[Dict[str, str]], **_: Any) -> str:
        raise ConnectionError("connection refused to 127.0.0.1:8000")


class ChattyLlm:
    """Answers in prose instead of JSON - the classic small-model failure."""

    def complete(self, messages: List[Dict[str, str]], **_: Any) -> str:
        return "Sure! I think this sounds like a nice little web project :-)"


class JsonLlm:
    """Well-behaved: strict JSON, in-vocabulary intent."""

    def __init__(self, intent: str = "analytics", confidence: float = 0.9) -> None:
        self._reply = f'{{"intent": "{intent}", "confidence": {confidence}}}'
        self.seen: List[List[Dict[str, str]]] = []

    def complete(self, messages: List[Dict[str, str]], **_: Any) -> str:
        self.seen.append(list(messages))
        return self._reply


class AsyncJsonLlm(JsonLlm):
    """Same contract, delivered asynchronously (what the agent actually meets)."""

    async def acomplete(self, messages: List[Dict[str, str]], **_: Any) -> str:
        return self.complete(messages)


class FakeArchitectAdapter:
    """Enough SQL for ``architect_sessions`` + ``architect_options``.

    Pattern-matches the statements :mod:`services.architect.agent` emits and keeps
    rows in dictionaries, which proves the persistence code path (statement shape,
    upsert semantics, read-back column order) without Postgres.
    """

    SESSION_COLUMNS = ("id", "project_id", "prompt", "status", "created_by", "created_at")
    OPTION_COLUMNS = (
        "id", "session_id", "recipe_slug", "variant_key", "title", "badges_json",
        "est_monthly_usd", "est_annual_usd", "cost_breakdown_json", "levers_json",
        "confidence", "rendered_artifact_path", "selected_at", "created_at",
    )

    def __init__(self) -> None:
        self.statements: List[str] = []
        self.sessions: Dict[str, Dict[str, Any]] = {}
        self.options: Dict[str, Dict[str, Any]] = {}

    # -- adapter surface --------------------------------------------------
    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params)

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params)

    # -- behaviour --------------------------------------------------------
    def _handle(self, sql: str, params: Optional[Dict[str, Any]]) -> Any:
        statement = " ".join(str(sql).split())
        self.statements.append(statement)
        params = dict(params or {})

        if statement.startswith("INSERT INTO architect_sessions"):
            self.sessions[params["id"]] = dict(params)
            return []
        if statement.startswith("INSERT INTO architect_options"):
            self.options[params["id"]] = dict(params)
            return []
        if statement.startswith("UPDATE architect_options SET selected_at"):
            row = self.options.get(params["option_id"])
            if row is not None:
                row["selected_at"] = params["selected_at"]
            return []
        if statement.startswith("UPDATE architect_sessions SET status"):
            row = self.sessions.get(params["id"])
            if row is not None:
                row["status"] = params["status"]
            return []
        if statement.startswith("SELECT id, project_id, prompt, status"):
            row = self.sessions.get(params["id"])
            if row is None:
                return []
            return [tuple(row.get(column) for column in self.SESSION_COLUMNS)]
        if statement.startswith("SELECT id, session_id, recipe_slug"):
            rows = [
                row
                for row in self.options.values()
                if row.get("session_id") == params["session_id"]
            ]
            return [tuple(row.get(column) for column in self.OPTION_COLUMNS) for row in rows]
        if "price_" in statement:
            # The pricing service shares the adapter; "no rows" simply means the
            # installation has no price snapshot, which it must treat as UNKNOWN.
            return []
        raise AssertionError(f"unexpected SQL: {statement}")


def fresh_agent(adapter: Any = None, **kwargs: Any) -> ArchitectAgent:
    """Agent with its OWN store, so tests never inherit another's sessions."""
    return ArchitectAgent(llm=None, adapter=adapter, store=ProposalStore(), **kwargs)


def propose(agent: ArchitectAgent, prompt: str = WEB_APP_PROMPT) -> Dict[str, Any]:
    return asyncio.run(agent.propose("proj-agent-test", prompt))


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _build_client(adapter: Any = None) -> TestClient:
    app = FastAPI()
    app.include_router(architect_router.router)
    app.dependency_overrides[verify_access_token] = lambda: dict(TEST_USER)
    app.dependency_overrides[architect_router.get_architect_adapter] = lambda: adapter
    return TestClient(app)


@pytest.fixture()
def client() -> TestClient:
    """In-memory client: proves the honest no-database behaviour."""
    return _build_client(adapter=None)


@pytest.fixture()
def db_client() -> tuple:
    """Database-backed client plus the recording double."""
    adapter = FakeArchitectAdapter()
    return _build_client(adapter=adapter), adapter


# ---------------------------------------------------------------------------
# 1. Heuristic intent classification
# ---------------------------------------------------------------------------


def test_intent_classes_include_the_abstention_bucket():
    assert INTENT_CLASSES == ("web_app", "api_backend", "analytics", "unknown")
    assert set(KEYWORD_RULES) <= set(INTENT_CLASSES)


def test_containerized_web_app_prompt_is_web_app():
    intent, confidence = classify_intent_heuristic(WEB_APP_PROMPT)
    assert intent == "web_app"
    assert 0.0 < confidence <= 1.0


def test_rest_api_saas_prompt_is_api_backend():
    intent, confidence = classify_intent_heuristic("REST API backend for SaaS")
    assert intent == "api_backend"
    assert confidence > 0.0


def test_data_lake_athena_prompt_is_analytics():
    intent, confidence = classify_intent_heuristic("data lake with athena analytics")
    assert intent == "analytics"
    assert confidence > 0.0


def test_gibberish_is_unknown_with_zero_confidence():
    intent, confidence = classify_intent_heuristic("qwerty zxcvb lorem ipsum dolor")
    assert intent == "unknown"
    assert confidence == 0.0


def test_empty_prompt_is_unknown_with_zero_confidence():
    assert classify_intent_heuristic("") == ("unknown", 0.0)
    assert classify_intent_heuristic("   ") == ("unknown", 0.0)


def test_heuristic_is_deterministic_and_bounded():
    prompts = [
        WEB_APP_PROMPT,
        "WordPress website with nginx",
        "GraphQL endpoint with JWT auth",
        "ETL pipeline into a Redshift warehouse for BI reporting",
        "nothing recognizable here",
    ]
    for prompt in prompts:
        first = classify_intent_heuristic(prompt)
        second = classify_intent_heuristic(prompt)
        assert first == second, prompt
        assert first[0] in INTENT_CLASSES
        assert 0.0 <= first[1] <= 1.0


def test_keywords_are_lowercase_english_phrases():
    for intent, keywords in KEYWORD_RULES.items():
        assert keywords, intent
        for keyword in keywords:
            assert keyword == keyword.lower()
            assert keyword.isascii(), keyword
            assert keyword.strip() == keyword


# ---------------------------------------------------------------------------
# 2. classify_intent - the LLM seam and its fallbacks
# ---------------------------------------------------------------------------


def test_exploding_llm_falls_back_to_heuristic_without_raising():
    intent, confidence, source = classify_intent(ExplodingLlm(), "REST API backend for SaaS")
    assert source == "heuristic"
    assert intent == "api_backend"
    assert confidence == classify_intent_heuristic("REST API backend for SaaS")[1]


def test_chatty_llm_answer_falls_back_to_heuristic():
    intent, _, source = classify_intent(ChattyLlm(), WEB_APP_PROMPT)
    assert source == "heuristic"
    assert intent == "web_app"


def test_in_vocabular_llm_answer_is_used_and_labelled():
    llm = JsonLlm(intent="analytics")
    intent, confidence, source = classify_intent(llm, "something vaguely about tables")
    assert (intent, confidence, source) == ("analytics", 0.9, "llm")
    # Few-shot conditioning must actually reach the model.
    assert llm.seen and llm.seen[0][0]["role"] == "system"


def test_missing_llm_means_pure_heuristics():
    intent, _, source = classify_intent(None, WEB_APP_PROMPT)
    assert source == "heuristic"
    assert intent == "web_app"


def test_heuristic_llm_double_reports_itself_as_heuristic():
    intent, _, source = classify_intent(HeuristicLlm(), "data lake with athena analytics")
    assert source == "heuristic"
    assert intent == "analytics"


def test_async_llm_client_is_awaited_correctly():
    intent, confidence, source = asyncio.run(aclassify_intent(AsyncJsonLlm("api_backend"), "x y z"))
    assert (intent, confidence, source) == ("api_backend", 0.9, "llm")


def test_async_classification_never_raises_on_a_broken_client():
    intent, _, source = asyncio.run(aclassify_intent(ExplodingLlm(), WEB_APP_PROMPT))
    assert source == "heuristic"
    assert intent == "web_app"


def test_parser_rejects_an_invented_intent():
    with pytest.raises(ValueError):
        parse_intent_reply('{"intent": "blockchain_frontier", "confidence": 1.0}')
    with pytest.raises(ValueError):
        parse_intent_reply("no json anywhere")
    assert parse_intent_reply('noise {"intent": "web_app", "confidence": 3} noise')[0] == "web_app"


class StringShapedLlm:
    """Insists on a flattened prompt instead of a message list."""

    def complete(self, prompt: Any) -> str:
        if isinstance(prompt, list):
            raise TypeError("expects a string prompt")
        return '{"intent": "analytics", "confidence": 0.7}'


class CallableLlm:
    """No methods at all - just callable."""

    def __call__(self, messages: List[Dict[str, str]]) -> str:
        return '{"intent": "web_app", "confidence": 0.8}'


class KeywordOnlyLlm:
    """Only accepts ``messages=...`` as a keyword."""

    def complete(self, messages: Optional[List[Dict[str, str]]] = None) -> str:
        return '{"intent": "api_backend", "confidence": 0.6}'


def test_alternate_client_shapes_are_understood():
    assert classify_intent(StringShapedLlm(), "data lake with athena") == (
        "analytics", 0.7, "llm",
    )
    assert classify_intent(CallableLlm(), "anything") == ("web_app", 0.8, "llm")
    assert classify_intent(KeywordOnlyLlm(), "anything") == ("api_backend", 0.6, "llm")


# ---------------------------------------------------------------------------
# 3. propose - the whole flow, offline
# ---------------------------------------------------------------------------


def test_propose_returns_a_ranked_validated_menu():
    result = propose(fresh_agent())

    assert result["session_id"]
    assert result["status"] == "proposed"
    assert result["intent"] == "web_app"
    assert result["intent_source"] == "heuristic"
    assert result["persisted"] is False  # honest: no adapter, in-memory only
    assert 0 < len(result["options"]) <= MAX_OPTIONS

    assert any(option["recipe_slug"] == "containerized-web-app" for option in result["options"])
    for option in result["options"]:
        assert isinstance(option["badges"], list) and option["badges"]
        assert isinstance(option["validation"], dict)
        assert "checks" in option["validation"]
        assert option["files_count"] > 0
        assert option["confidence"] in ("low", "medium", "high")
        assert option["est_monthly_usd"] is None or isinstance(option["est_monthly_usd"], (int, float))
        assert option["params"]


def test_best_match_badge_lands_on_exactly_the_top_option():
    result = propose(fresh_agent())
    crowned = [option for option in result["options"] if BEST_MATCH_BADGE in option["badges"]]
    assert len(crowned) == 1
    assert crowned[0]["id"] == result["options"][0]["id"]
    assert result["options"][0]["rank"] == 1


def test_unknown_intent_draws_from_multiple_recipes():
    result = propose(fresh_agent(), "qwerty zxcvb please arrange the blue widgets")
    assert result["intent"] == "unknown"
    assert len({option["recipe_slug"] for option in result["options"]}) > 1
    for option in result["options"]:
        assert GENERAL_FIT_BADGE in option["badges"]


def test_options_are_capped():
    result = propose(fresh_agent(), "lorem ipsum dolor sit amet")
    assert len(result["options"]) <= MAX_OPTIONS


def test_blank_prompt_is_refused():
    with pytest.raises(ValueError):
        asyncio.run(fresh_agent().propose("proj", "   "))


def test_parameter_hints_are_scraped_from_the_prompt():
    recipe = catalog_module.get_recipe("containerized-web-app")
    hints = agent_module.extract_param_hints(
        recipe,
        'Ship "Acme Shop!" in ap-southeast-1 on t3.large with 4 instances on port 9090 for production',
    )
    assert hints["app_name"] == "acme-shop"
    assert hints["region"] == "ap-southeast-1"
    assert hints["instance_type"] == "t3.large"
    assert hints["desired_capacity"] == 4
    assert hints["container_port"] == 9090
    assert hints["environment"] == "prod"


def test_out_of_enum_hints_are_dropped_not_smuggled_into_hcl():
    recipe = catalog_module.get_recipe("containerized-web-app")
    hints = agent_module.extract_param_hints(recipe, "run it in eu-paris-9 please")
    assert "region" not in hints


def test_params_merge_hints_over_schema_defaults():
    recipe = catalog_module.get_recipe("data-lake")
    params = build_params(recipe, 'data lake for "Acme" in eu-west-1 with a large warehouse')
    assert params["org_name"] == "acme"
    assert params["region"] == "eu-west-1"
    assert params["warehouse_size"] == "Large"
    assert params["athena_workgroup"] == "primary"  # untouched default


def test_shortlist_and_ranking_helpers():
    recipes = catalog_module.load_catalog()
    assert {item["slug"] for item in shortlist_recipes("web_app")} == {"containerized-web-app"}
    assert len(shortlist_recipes("unknown")) == len(recipes)

    ranked = rank_candidates(WEB_APP_PROMPT, shortlist_recipes("web_app"), MAX_OPTIONS)
    assert len(ranked) == 3
    assert all(item["score"] >= 0.0 for item in ranked)


def test_crude_spec_only_claims_what_the_variant_parameters():
    assert crude_spec("containerized-web-app", "ec2-asg", {"instance_type": "t3.medium"}) == {
        "service": "AmazonEC2",
        "region": "us-east-1",
        "instance_type": "t3.medium",
    }
    assert crude_spec("saas-backend", "rds-postgres", {"db_instance_class": "db.t4g.small"})[
        "service"
    ] == "AmazonRDS"
    # A serverless variant with no billable dimension stays honestly unclaimed.
    assert crude_spec("containerized-web-app", "lambda-apigw", {}) is None


def test_price_options_survives_a_missing_pricing_service(monkeypatch):
    def exploded():
        raise ImportError("services.pricing.service is not installed")

    monkeypatch.setattr(agent_module, "_import_estimator", exploded)
    options: List[Dict[str, Any]] = [
        {
            "recipe_slug": "containerized-web-app",
            "variant_key": "ec2-asg",
            "params": {"instance_type": "t3.medium", "region": "us-east-1"},
        }
    ]
    asyncio.run(price_options(options))
    assert options[0]["est_monthly_usd"] is None
    assert options[0]["confidence"] == "low"
    assert options[0]["note"] == agent_module.PRICING_UNAVAILABLE_NOTE


def test_price_options_uses_the_resolver_when_present(monkeypatch):
    async def fake_estimator(specs, adapter=None, **_: Any) -> Dict[str, Any]:
        return {
            "breakdown": [
                {"spec": spec, "quote": {"price_status": "known", "monthly_usd": "12.3456"}}
                for spec in specs
            ]
        }

    monkeypatch.setattr(agent_module, "_import_estimator", lambda: fake_estimator)
    options: List[Dict[str, Any]] = [
        {
            "recipe_slug": "containerized-web-app",
            "variant_key": "ec2-asg",
            "params": {"instance_type": "t3.medium"},
        }
    ]
    asyncio.run(price_options(options))
    assert options[0]["est_monthly_usd"] == 12.35
    assert options[0]["est_annual_usd"] == 148.2
    assert options[0]["confidence"] == "medium"
    # The line item survives, so a comparison grid can explain the number.
    assert options[0]["cost_breakdown"]["spec"]["service"] == "AmazonEC2"
    assert "_spec" not in options[0]


# ---------------------------------------------------------------------------
# 4. select_option
# ---------------------------------------------------------------------------


def test_select_option_marks_session_and_option():
    agent = fresh_agent()
    result = propose(agent)
    option_id = result["options"][0]["id"]

    selected = asyncio.run(agent.select_option(result["session_id"], option_id))
    assert selected["status"] == "selected"
    assert selected["selected_at"]
    assert selected["files"] and selected["params"]

    session = asyncio.run(agent.get_session(result["session_id"]))
    assert session["status"] == "selected"
    stored = next(option for option in session["options"] if option["id"] == option_id)
    assert stored["selected_at"] is not None


def test_selecting_a_bogus_option_raises_key_error():
    agent = fresh_agent()
    result = propose(agent)
    with pytest.raises(KeyError):
        asyncio.run(agent.select_option(result["session_id"], "not-an-option"))


def test_selecting_in_an_unknown_session_raises_key_error():
    with pytest.raises(KeyError):
        asyncio.run(fresh_agent().select_option("no-such-session", "no-such-option"))


# ---------------------------------------------------------------------------
# 5. A poisoned variant must not sink the proposal
# ---------------------------------------------------------------------------


def test_invalid_render_is_quarantined_to_one_option(monkeypatch):
    original = catalog_module.render_variant

    def poisoned(slug: str, variant_key: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if variant_key == "ecs-fargate":
            raise ParamValidationError(["synthetic: app_name is required"])
        return original(slug, variant_key, params)

    monkeypatch.setattr(catalog_module, "render_variant", poisoned)

    result = propose(fresh_agent())
    by_variant = {option["variant_key"]: option for option in result["options"]}

    assert result["status"] == "proposed"  # the proposal survived
    assert by_variant["ecs-fargate"]["status"] == "invalid"
    assert "synthetic: app_name is required" in by_variant["ecs-fargate"]["errors"]
    assert by_variant["ecs-fargate"]["files_count"] == 0
    for key in ("ec2-asg", "lambda-apigw"):
        assert by_variant[key]["status"] == "ready"
        assert by_variant[key]["files_count"] > 0


def test_agent_level_renderer_double_is_also_honoured(monkeypatch):
    """Both seams work: patching the agent alias or the catalog module."""

    def poisoned(slug: str, variant_key: str, params: Dict[str, Any]) -> Dict[str, Any]:
        raise ParamValidationError(["always fails"])

    monkeypatch.setattr(agent_module, "render_variant", poisoned)
    result = propose(fresh_agent())
    assert result["options"]
    assert all(option["status"] == "invalid" for option in result["options"])
    # Nobody is crowned when nothing rendered.
    assert all(BEST_MATCH_BADGE not in option["badges"] for option in result["options"])


# ---------------------------------------------------------------------------
# 6. Validation helpers
# ---------------------------------------------------------------------------


GOOD_FILES = {
    "main.tf": 'terraform {\n  required_providers {\n    aws = { source = "hashicorp/aws" }\n  }\n}\n',
    "provider.tf": 'provider "aws" {\n  region = "us-east-1"\n}\n',
}


def test_structural_validation_accepts_good_files():
    verdict = _default_validate(GOOD_FILES)
    assert verdict["valid"] is True
    assert verdict["problems"] == []
    assert verdict["checks"]


def test_structural_validation_flags_broken_files():
    broken = {
        "main.tf": 'variable "x" {\n',  # opened, never closed
        "leftover.tf": 'variable "y" { default = "@@app_name@@" }\n',
    }
    verdict = _default_validate(broken)
    assert verdict["valid"] is False
    assert any("unbalanced" in problem for problem in verdict["problems"])
    assert any("@@" in problem for problem in verdict["problems"])
    assert any("provider" in problem for problem in verdict["problems"])
    assert any("terraform" in problem for problem in verdict["problems"])


def test_structural_validation_rejects_an_empty_render():
    assert _default_validate({})["valid"] is False


def test_validate_with_tofu_skips_honestly_without_the_binary(monkeypatch):
    monkeypatch.setattr(agent_module.shutil, "which", lambda _: None)
    verdict = validate_with_tofu(GOOD_FILES)
    assert verdict["skipped"] is True
    assert verdict["valid"] is None
    assert verdict["checks"] == ["tofu binary not available \u2014 structural checks only"]


def test_validate_with_tofu_runs_both_steps_when_installed(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_module.shutil, "which", lambda _: "/usr/local/bin/tofu")
    invocations: List[List[str]] = []

    class Completed:
        returncode = 0
        stdout = "Success! The configuration is valid."
        stderr = ""

    def fake_run(argv, **kwargs):
        invocations.append(list(argv))
        return Completed()

    monkeypatch.setattr(agent_module.subprocess, "run", fake_run)
    verdict = validate_with_tofu(GOOD_FILES, workdir=tmp_path / "artifacts")

    assert verdict["valid"] is True
    assert verdict["skipped"] is False
    assert [argv[1] for argv in invocations] == ["init", "validate"]
    assert invocations[0][2] == "-backend=false"
    assert (tmp_path / "artifacts" / "main.tf").is_file()


def test_validate_with_tofu_reports_a_failing_validate(monkeypatch, tmp_path):
    monkeypatch.setattr(agent_module.shutil, "which", lambda _: "/usr/local/bin/tofu")

    class Failed:
        returncode = 1
        stdout = ""
        stderr = "Error: Unsupported argument"

    monkeypatch.setattr(
        agent_module.subprocess, "run", lambda argv, **kwargs: Failed()
    )
    verdict = validate_with_tofu(GOOD_FILES, workdir=tmp_path / "artifacts")
    assert verdict["valid"] is False
    assert verdict["skipped"] is False


# ---------------------------------------------------------------------------
# 7. Persistence
# ---------------------------------------------------------------------------


def test_proposal_is_persisted_through_the_adapter():
    adapter = FakeArchitectAdapter()
    result = propose(fresh_agent(adapter))

    assert result["persisted"] is True
    assert any("INSERT INTO architect_sessions" in sql for sql in adapter.statements)
    assert sum("INSERT INTO architect_options" in sql for sql in adapter.statements) == len(
        result["options"]
    )
    row = adapter.sessions[result["session_id"]]
    assert row["status"] == "proposed"
    assert row["project_id"] == "proj-agent-test"


def test_selection_is_persisted_through_the_adapter():
    adapter = FakeArchitectAdapter()
    agent = fresh_agent(adapter)
    result = propose(agent)
    option_id = result["options"][0]["id"]

    selected = asyncio.run(agent.select_option(result["session_id"], option_id))
    assert selected["persisted"] is True
    assert adapter.sessions[result["session_id"]]["status"] == "selected"
    assert adapter.options[option_id]["selected_at"] is not None


def test_read_back_from_the_database_admits_that_artifacts_are_absent():
    """Rows survive a restart; the rendered bytes (until F3.6) do not."""
    adapter = FakeArchitectAdapter()
    writer = fresh_agent(adapter)
    result = propose(writer)

    reader = ArchitectAgent(llm=None, adapter=adapter, store=ProposalStore())
    session = asyncio.run(reader.get_session(result["session_id"]))
    assert session is not None
    assert session["status"] == "proposed"
    assert len(session["options"]) == len(result["options"])
    assert session["options"][0]["files_count"] == 0
    assert session["options"][0]["artifacts_available"] is False


def test_reading_an_unknown_session_yields_none():
    assert asyncio.run(fresh_agent().get_session("ghost")) is None


# ---------------------------------------------------------------------------
# 8. Router surface
# ---------------------------------------------------------------------------


def test_existing_read_endpoints_still_work(client):
    assert client.get("/api/architect/recipes").status_code == 200
    assert client.get("/api/architect/recipes/saas-backend").status_code == 200
    assert client.get("/api/architect/recipes/nope").status_code == 404


def test_create_session_returns_a_full_proposal(client):
    response = client.post(
        "/api/architect/sessions",
        json={"project_id": "proj-router", "prompt": WEB_APP_PROMPT, "created_by": "uid-1"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "proposed"
    assert body["session_id"]
    assert body["created_by"] == "uid-1"
    assert body["options"]
    assert body["persisted"] is False


def test_two_character_prompt_is_rejected(client):
    response = client.post(
        "/api/architect/sessions", json={"project_id": "proj-router", "prompt": "ab"}
    )
    assert response.status_code == 422


def test_whitespace_prompt_is_rejected(client):
    response = client.post(
        "/api/architect/sessions",
        json={"project_id": "proj-router", "prompt": "     "},
    )
    assert response.status_code == 422


def test_missing_project_id_is_rejected(client):
    response = client.post("/api/architect/sessions", json={"prompt": WEB_APP_PROMPT})
    assert response.status_code == 422


def test_get_session_round_trip(client):
    created = client.post(
        "/api/architect/sessions", json={"project_id": "p", "prompt": WEB_APP_PROMPT}
    ).json()
    fetched = client.get(f"/api/architect/sessions/{created['session_id']}")
    assert fetched.status_code == 200
    body = fetched.json()
    assert body["session_id"] == created["session_id"]
    assert len(body["options"]) == len(created["options"])


def test_get_unknown_session_is_404(client):
    assert client.get("/api/architect/sessions/does-not-exist").status_code == 404


def test_options_endpoint_lists_options_only(client):
    created = client.post(
        "/api/architect/sessions", json={"project_id": "p", "prompt": WEB_APP_PROMPT}
    ).json()
    response = client.get(f"/api/architect/sessions/{created['session_id']}/options")
    assert response.status_code == 200
    body = response.json()
    assert body["count"] == len(body["options"]) == len(created["options"])
    assert "files" not in body["options"][0]


def test_options_of_unknown_session_is_404(client):
    assert client.get("/api/architect/sessions/ghost/options").status_code == 404


def test_select_endpoint_returns_files_and_params(client):
    created = client.post(
        "/api/architect/sessions", json={"project_id": "p", "prompt": WEB_APP_PROMPT}
    ).json()
    option_id = created["options"][0]["id"]
    response = client.post(
        f"/api/architect/sessions/{created['session_id']}/select",
        json={"option_id": option_id},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "selected"
    assert body["files"]
    assert body["params"]
    assert body["files_count"] == len(body["files"])

    session = client.get(f"/api/architect/sessions/{created['session_id']}").json()
    assert session["status"] == "selected"


def test_select_bogus_option_is_404(client):
    created = client.post(
        "/api/architect/sessions", json={"project_id": "p", "prompt": WEB_APP_PROMPT}
    ).json()
    response = client.post(
        f"/api/architect/sessions/{created['session_id']}/select",
        json={"option_id": "bogus"},
    )
    assert response.status_code == 404


def test_select_in_unknown_session_is_404(client):
    response = client.post(
        "/api/architect/sessions/ghost/select", json={"option_id": "whatever"}
    )
    assert response.status_code == 404


def test_router_persists_when_an_adapter_is_available(db_client):
    client, adapter = db_client
    response = client.post(
        "/api/architect/sessions", json={"project_id": "p-db", "prompt": WEB_APP_PROMPT}
    )
    assert response.status_code == 200
    assert response.json()["persisted"] is True
    assert adapter.sessions
    assert adapter.options


# ---------------------------------------------------------------------------
# 9. Determinism
# ---------------------------------------------------------------------------


def test_identical_prompts_produce_identical_option_ordering():
    first = propose(fresh_agent())
    second = propose(fresh_agent())

    def fingerprint(result: Dict[str, Any]) -> List[tuple]:
        return [
            (option["recipe_slug"], option["variant_key"], option["rank"])
            for option in result["options"]
        ]

    assert fingerprint(first) == fingerprint(second)
    assert [option["params"] for option in first["options"]] == [
        option["params"] for option in second["options"]
    ]


def test_unrelated_prompts_can_diverge():
    web = propose(fresh_agent(), WEB_APP_PROMPT)
    lake = propose(fresh_agent(), "data lake with athena analytics for BI reporting")
    assert {option["recipe_slug"] for option in web["options"]} == {"containerized-web-app"}
    assert {option["recipe_slug"] for option in lake["options"]} == {"data-lake"}


# ---------------------------------------------------------------------------
# 11. Hostile conditions
# ---------------------------------------------------------------------------


class BrokenAdapter:
    """A database that rejects everything. The proposal must still land."""

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        raise RuntimeError("connection refused")

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        raise RuntimeError("connection refused")


def test_a_dead_database_downgrades_persistence_but_not_the_proposal():
    agent = fresh_agent(BrokenAdapter())
    result = propose(agent)
    assert result["persisted"] is False
    assert result["options"]
    # Reading it back still works, because the process store remembers.
    assert asyncio.run(agent.get_session(result["session_id"])) is not None


def test_tls_is_left_at_its_secure_default_unless_asked_about():
    recipe = catalog_module.get_recipe("containerized-web-app")
    assert "enable_https" not in agent_module.extract_param_hints(recipe, "ship a web app")
    assert agent_module.extract_param_hints(recipe, "ship a web app with https")[
        "enable_https"
    ] is True
    assert agent_module.extract_param_hints(recipe, "ship it without tls")[
        "enable_https"
    ] is False


def test_derived_names_stay_dns_friendly():
    from services.architect.agent import derive_stack_name

    for prompt in (
        'deploy the "Inventory Tracker!!" for customers',
        "please dockerize things somehow",
        "aaaaaaaaaaaa bbbb",
    ):
        name = derive_stack_name(prompt)
        assert re.fullmatch(r"[a-z0-9](-*[a-z0-9])*", name), name
        assert len(name) <= 24


def test_session_records_the_caller_context():
    agent = fresh_agent()
    result = asyncio.run(
        agent.propose("proj-context", WEB_APP_PROMPT, created_by="uid-reviewer")
    )
    assert result["project_id"] == "proj-context"
    assert result["created_by"] == "uid-reviewer"


# ---------------------------------------------------------------------------
# 10. Factory
# ---------------------------------------------------------------------------


def test_get_agent_builds_a_working_offline_agent():
    agent = get_agent(adapter=None)
    assert isinstance(agent, ArchitectAgent)
    assert agent.max_options == MAX_OPTIONS
    result = asyncio.run(agent.propose("proj-factory", WEB_APP_PROMPT))
    assert result["options"]
