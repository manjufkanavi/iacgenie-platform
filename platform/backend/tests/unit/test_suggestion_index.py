# SPDX-License-Identifier: MPL-2.0
"""T5 instant-suggestion index — service-level units + router-level integration-ish tests.

Strategy cloned from ``tests/unit/test_prompt_suggestions_api.py``: minimal FastAPI app with
only :mod:`routers.prompt_suggestions`, auth neutralised via ``dependency_overrides``.
No DB, no network, no litellm — the instant path is pure Python over the committed catalog
artifact (or synthetic/tmp fixtures).

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_suggestion_index.py -q
"""

import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # platform/backend

import routers.prompt_suggestions as prompt_suggestions  # noqa: E402
import services.suggestion_index as suggestion_index  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402

TEST_USER = {"uid": "uid-instant-tester", "email": "instant@example.com", "role": "admin"}
VALID_CATEGORIES = {"network", "compute", "storage", "database", "security", "observability", "config-mgmt", "mixed"}


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


def make_entry(
    id: str,
    provider: str = "aws",
    kind: str = "service",
    name: str = "widget",
    aliases: Optional[List[str]] = None,
    category: str = "compute",
    one_liner: str = "Provision a widget",
    iac: Optional[Dict[str, list]] = None,
    popularity: float = 0.5,
) -> Dict[str, Any]:
    """Synthetic catalog entry with the full T4 schema (iac defaults to empty artifact lists)."""
    return {
        "id": id,
        "provider": provider,
        "kind": kind,
        "name": name,
        "aliases": aliases or [],
        "category": category,
        "one_liner": one_liner,
        "iac": iac or {"terraform": [], "ansible": [], "chef": [], "puppet": []},
        "pairs_with": [],
        "popularity": popularity,
    }


def real_entries() -> List[Dict[str, Any]]:
    entries = suggestion_index.load_catalog()
    assert entries is not None, "committed catalog artifact must load in tests"
    return entries


@pytest.fixture(autouse=True)
def _clean_cache():
    suggestion_index.reset_catalog_cache()
    yield
    suggestion_index.reset_catalog_cache()


def _build_app(with_auth_override: bool = True) -> FastAPI:
    app = FastAPI()
    app.include_router(prompt_suggestions.router)
    if with_auth_override:
        app.dependency_overrides[verify_access_token] = lambda: dict(TEST_USER)
    return app


# ---------------------------------------------------------------------------
# Service-level (unit)
# ---------------------------------------------------------------------------


def test_provider_filter_excludes_other_provider_keeps_shared():
    entries = [
        make_entry("aws-widget", provider="aws", name="aws widget box"),
        make_entry("gcp-widget", provider="gcp", name="gcp widget box"),
        make_entry("shared-widget", provider="shared", name="shared widget box"),
    ]
    # all three sit at the same substring tier with equal popularity => deterministic id-asc order
    ranked = suggestion_index.rank_instant_suggestions("widget", entries, "gcp", "none")
    assert [i["label"] for i in ranked] == ["gcp widget box", "shared widget box"]


def test_real_catalog_ec2_gcp_no_aws_flagship():
    # aws-ec2's name/label is exactly "EC2"; under provider="gcp" it must be filtered out even
    # though it would win the exact-match tier (3.0). Shared/gcp entries still match lexically.
    ranked = suggestion_index.rank_instant_suggestions("ec2", real_entries(), "gcp", "none")
    assert ranked, "gcp/shared entries must still match 'ec2' lexically somewhere"
    assert all(i["label"] != "EC2" for i in ranked)


def test_alias_driven_match():
    entries = [make_entry("apigw-entry", name="Gateway Service", aliases=["apigw"], one_liner="Manage the API gateway")]
    ranked = suggestion_index.rank_instant_suggestions("apigw", entries, "aws", "none")
    assert len(ranked) == 1
    assert ranked[0]["label"] == "Gateway Service"
    # real catalog: alias "restic" on cm-backup
    ranked_real = suggestion_index.rank_instant_suggestions("restic", real_entries(), "aws", "none")
    assert any(i["label"] == "backups" for i in ranked_real)


def test_ranking_exact_beats_prefix_beats_substring():
    entries = [
        make_entry("zz-substring", name="the cloud thing", popularity=0.5),
        make_entry("aa-exact", name="cloud", popularity=0.5),
        make_entry("mm-prefix", name="cloudflare workers", popularity=0.5),
    ]
    ranked_labels = [i["label"] for i in suggestion_index.rank_instant_suggestions("cloud", entries, "aws", "none")]
    assert ranked_labels == ["cloud", "cloudflare workers", "the cloud thing"]


def test_tiebreaks_deterministic():
    # Equal score (exact name match, 3.0) across all four; distinguishable via template text.
    entries = [
        make_entry("b-b", name="datastore", popularity=0.7, one_liner="Mid tier"),
        make_entry("a-a", name="datastore", popularity=0.9, one_liner="High a"),
        make_entry("c-c", name="datastore", popularity=0.9, one_liner="High c"),
        make_entry("d-d", name="datastore", popularity=0.3, one_liner="Low"),
    ]
    run1 = suggestion_index.rank_instant_suggestions("datastore", entries, "aws", "none")
    run2 = suggestion_index.rank_instant_suggestions("datastore", entries, "aws", "none")
    assert run1 == run2
    # popularity desc first (0.9 pair ahead of 0.7 ahead of 0.3); then id asc within equal popularity
    assert [i["template"] for i in run1] == ["High a.", "High c.", "Mid tier.", "Low."]


def test_cm_tool_boost_ordering():
    entries = [
        make_entry("a-service", kind="service", name="nginx stack provisioning", popularity=0.5),
        make_entry(
            "z-module",
            kind="cm-module",
            name="nginx stack module",
            one_liner="Manage nginx stack hosts",
            iac={"terraform": [], "ansible": ["nginx role"], "chef": [], "puppet": []},
            popularity=0.5,
        ),
    ]
    # both prefix-tier (2.0), equal popularity: boost lifts the cm-module to 2.4 => first
    boosted = suggestion_index.rank_instant_suggestions("nginx stack", entries, "aws", "ansible")
    assert boosted[0]["template"].startswith("Configure nginx stack module with ansible using nginx role")
    # cm_tool='none': no boost, tie stays 2.0 => id asc puts the service first; no Configure template
    unboosted = suggestion_index.rank_instant_suggestions("nginx stack", entries, "aws", "none")
    assert unboosted[0]["label"] == "nginx stack provisioning"
    assert all(not i["template"].startswith("Configure ") for i in unboosted)
    # real catalog: cm-nginx present and top-ranked for cm_tool='ansible'
    ranked = suggestion_index.rank_instant_suggestions("nginx", real_entries(), "aws", "ansible")
    assert any(i["label"] == "nginx" and i["template"].startswith("Configure nginx with ansible") for i in ranked)
    assert ranked[0]["label"] == "nginx"


def test_label_capped_at_six_words():
    entries = [make_entry("long-name", name="one two three four five six seven eight")]
    ranked = suggestion_index.rank_instant_suggestions("one", entries, "aws", "none")
    assert ranked[0]["label"] == "one two three four five six"


def test_missing_catalog_graceful(tmp_path):
    missing = tmp_path / "nope.json"
    assert suggestion_index.load_catalog(missing) is None
    items, reason = suggestion_index.suggest_instant("ec2", catalog_path=missing)
    assert items == []
    assert reason == "no_catalog"


def test_corrupt_catalog_graceful(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert suggestion_index.load_catalog(bad) is None
    ok_json_wrong_shape = tmp_path / "shape.json"
    ok_json_wrong_shape.write_text('{"hello": 42}', encoding="utf-8")
    assert suggestion_index.load_catalog(ok_json_wrong_shape) is None
    items, reason = suggestion_index.suggest_instant("ec2", catalog_path=bad)
    assert (items, reason) == ([], "no_catalog")


def test_template_shapes():
    service = make_entry(
        "svc", kind="service", name="Aurora",
        one_liner="Deploy a managed relational database", category="database",
    )
    module = make_entry(
        "cm-nginx-x", kind="cm-module", name="nginx",
        one_liner="Serve web traffic",
        iac={"terraform": [], "ansible": ["nginx role"], "chef": [], "puppet": []},
    )
    svc_item = suggestion_index.build_item(service, "none")
    assert svc_item["template"] == "Deploy a managed relational database."
    assert svc_item["category"] == "database"
    mod_ansible = suggestion_index.build_item(module, "ansible")
    assert mod_ansible["template"].startswith("Configure nginx with ansible")
    mod_none = suggestion_index.build_item(module, "none")
    assert mod_none["template"] == "Serve web traffic."
    # unknown category falls back to mixed; empty one_liner falls back to Explore {label}
    weird = make_entry("weird", category="bogus", one_liner="  ", name="Mystery Thing")
    weird_item = suggestion_index.build_item(weird, "none")
    assert weird_item["category"] == "mixed"
    assert weird_item["template"] == "Explore Mystery Thing."


def test_pattern_entry_matches_and_uses_one_liner_template():
    """Supervisor Q1 override: kind=='pattern' entries are scored and use the service-style template."""
    pattern = make_entry(
        "aws-combo-ec2-nginx",
        provider="aws",
        kind="pattern",
        name="EC2 + Nginx Web Tier",
        one_liner="Run nginx on EC2 behind an application load balancer",
        category="mixed",
        popularity=0.85,
    )
    ranked = suggestion_index.rank_instant_suggestions("nginx", [pattern], "aws", "none")
    assert len(ranked) == 1
    assert ranked[0]["label"] == "EC2 + Nginx Web Tier"
    assert ranked[0]["template"] == "Run nginx on EC2 behind an application load balancer."
    assert ranked[0]["category"] == "mixed"


# ---------------------------------------------------------------------------
# Router-level (integration-ish, no network/DB/litellm)
# ---------------------------------------------------------------------------


def test_instant_requires_auth():
    client = TestClient(_build_app(with_auth_override=False))
    resp = client.post("/api/prompt-suggestions/instant", json={"prompt": "ec2"})
    assert resp.status_code == 401


def test_instant_happy_path():
    client = TestClient(_build_app())
    resp = client.post("/api/prompt-suggestions/instant", json={"prompt": "ec2"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["degraded"] is None
    assert len(body["suggestions"]) > 0
    for item in body["suggestions"]:
        assert set(item.keys()) >= {"label", "template", "category"}
        assert item["category"] in VALID_CATEGORIES
        assert item["label"] and item["template"]


def test_instant_never_calls_litellm(monkeypatch):
    llm_calls = {"n": 0}

    async def counting_acompletion(*args, **kwargs):
        llm_calls["n"] += 1
        raise AssertionError("litellm must never be called on the instant path")

    monkeypatch.setattr("litellm.acompletion", counting_acompletion)

    gen_calls = {"n": 0}

    async def counting_generate(*args, **kwargs):
        gen_calls["n"] += 1
        return ([], None)

    monkeypatch.setattr(prompt_suggestions, "generate_prompt_suggestions", counting_generate)

    client = TestClient(_build_app())
    resp = client.post("/api/prompt-suggestions/instant", json={"prompt": "ec2"})
    assert resp.status_code == 200
    assert llm_calls["n"] == 0
    assert gen_calls["n"] == 0


def test_instant_degraded_no_catalog(monkeypatch, tmp_path):
    missing = tmp_path / "does-not-exist.json"
    monkeypatch.setattr(suggestion_index, "default_catalog_path", lambda: missing)
    client = TestClient(_build_app())
    resp = client.post("/api/prompt-suggestions/instant", json={"prompt": "ec2"})
    assert resp.status_code == 200
    assert resp.json() == {"suggestions": [], "degraded": "no_catalog"}


def test_instant_empty_prompt():
    client = TestClient(_build_app())
    resp = client.post("/api/prompt-suggestions/instant", json={"prompt": "   "})
    assert resp.status_code == 200
    body = resp.json()
    assert body["suggestions"] == []
    assert body["degraded"] is None
