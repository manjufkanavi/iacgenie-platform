# SPDX-License-Identifier: MPL-2.0
"""Card T7 — catalog digest in the SYSTEM prefix + prefix-bucket response cache.

Two layers (per plan):

  * Cache mechanics: bucket function, TTL expiry via the monkeypatched
    ``_CACHE_CLOCK`` seam, LRU bound eviction, and end-to-end hit/miss behaviour
    through ``generate_prompt_suggestions`` with a counting ``litellm.acompletion``
    fake (seam cloned from test_suggestion_guardrail.py).
  * Prompt layout: SYSTEM message byte-stable for same combo across different
    user prompts (and carrying the digest service names), differing across
    provider combos; each combo's digest carries its own catalog names.

Isolation: the autouse fixture resets every module-level cache BEFORE and AFTER
each test (teardown reset guarantees no forward pollution into
test_suggestion_guardrail.py, which shares prompt "test"+gcp across 22a/22b)
and monkeypatches ``services.prompt_suggestions.load_catalog`` to a small
SYNTHETIC_ENTRIES fixture so nothing here reads the real artifact.

Q-rules locked by these tests: Q2 (fail-open results never cached — test 9),
Q4 (empty-after-filter ([], None) IS cached — test 8).

Run with::

    cd platform/backend && python -m pytest tests/unit/test_suggestion_cache.py -q
"""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # platform/backend

import services.prompt_suggestions as ps  # noqa: E402


# ---------------------------------------------------------------------------
# Synthetic catalog fixture — deterministic, distinctive popularities so the
# digest order is assertable (popularity desc, id asc tiebreak).
# ---------------------------------------------------------------------------

SYNTHETIC_ENTRIES = [
    # aws services
    {"id": "t7-ec2", "provider": "aws", "kind": "service", "name": "EC2",
     "aliases": [], "popularity": 0.98},
    {"id": "t7-s3", "provider": "aws", "kind": "service", "name": "S3",
     "aliases": [], "popularity": 0.95},
    {"id": "t7-lambda", "provider": "aws", "kind": "service", "name": "Lambda",
     "aliases": [], "popularity": 0.90},
    # gcp services ("Cloud Run" is a distinctive single-provider gcp token ->
    # the T6 filter drops it under provider="aws")
    {"id": "t7-ce", "provider": "gcp", "kind": "service", "name": "Compute Engine",
     "aliases": [], "popularity": 0.90},
    {"id": "t7-gke", "provider": "gcp", "kind": "service", "name": "GKE",
     "aliases": [], "popularity": 0.85},
    {"id": "t7-cloudrun", "provider": "gcp", "kind": "service", "name": "Cloud Run",
     "aliases": [], "popularity": 0.80},
    # aws pattern (cannot be cm_tool-filtered; only provider-matched)
    {"id": "t7-combo-ec2-nginx", "provider": "aws", "kind": "pattern",
     "name": "EC2 + nginx", "aliases": [], "popularity": 0.70},
]

MODEL_CONFIG = {
    "provider": "openai",
    "model_name": "gpt-4",
    "api_key": None,
    "base_url": None,
}


def _item(label: str, template: str, category: str = "compute") -> dict:
    return {"label": label, "template": template, "category": category}


@pytest.fixture(autouse=True)
def _isolate_t7_caches(monkeypatch):
    """Reset ALL module caches before AND after each test; synthetic catalog."""
    ps.reset_prefix_cache()
    ps.reset_digest_cache()
    ps.reset_guardrail_index_cache()
    ps.reset_catalog_cache()
    monkeypatch.setattr(
        "services.prompt_suggestions.load_catalog",
        lambda *a, **k: [dict(e) for e in SYNTHETIC_ENTRIES],
    )
    yield
    ps.reset_prefix_cache()
    ps.reset_digest_cache()
    ps.reset_guardrail_index_cache()


# ---------------------------------------------------------------------------
# Doubles — counting litellm seam (cloned from test_suggestion_guardrail.py)
# ---------------------------------------------------------------------------


def _counting_llm(items):
    state = {"calls": 0}

    async def fake_acompletion(**kwargs):
        state["calls"] += 1
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(items)))]
        )

    return fake_acompletion, state


AWS_ITEMS = [
    _item("EC2 web tier", "Deploy an EC2 instance running nginx behind an ALB", "compute"),
    _item("S3 static site", "Create an S3 bucket serving a static site via CloudFront", "storage"),
]


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


async def test_cache_hit_skips_second_llm_call(monkeypatch):
    """1: 'alpha' then 'alpha2' (both bucket 'alph'), same combo -> one call."""
    fake, state = _counting_llm(AWS_ITEMS)
    monkeypatch.setattr("litellm.acompletion", fake)

    first, degraded1 = await ps.generate_prompt_suggestions(
        "alpha", MODEL_CONFIG, provider="aws"
    )
    second, degraded2 = await ps.generate_prompt_suggestions(
        "alpha2", MODEL_CONFIG, provider="aws"
    )
    assert state["calls"] == 1
    assert second == first
    assert degraded1 is None and degraded2 is None


async def test_distinct_buckets_separate_calls(monkeypatch):
    """2: 'alpha' vs 'beta' -> distinct buckets -> two real calls."""
    fake, state = _counting_llm(AWS_ITEMS)
    monkeypatch.setattr("litellm.acompletion", fake)

    await ps.generate_prompt_suggestions("alpha", MODEL_CONFIG, provider="aws")
    await ps.generate_prompt_suggestions("beta", MODEL_CONFIG, provider="aws")
    assert state["calls"] == 2


async def test_ttl_expiry_via_monkeypatched_clock(monkeypatch):
    """3: t=0 miss->store; t=+700 expired -> second litellm call. Direct get() checks."""
    now = [0.0]
    monkeypatch.setattr(ps, "_CACHE_CLOCK", lambda: now[0])
    fake, state = _counting_llm(AWS_ITEMS)
    monkeypatch.setattr("litellm.acompletion", fake)

    await ps.generate_prompt_suggestions("alpha", MODEL_CONFIG, provider="aws")
    assert state["calls"] == 1
    key = ("alph", "aws", "none")
    assert ps._PREFIX_CACHE.get(key) is not None  # inside TTL

    now[0] = 700.0  # past the 600s TTL
    assert ps._PREFIX_CACHE.get(key) is None      # lazy expiry on get

    suggestions, degraded = await ps.generate_prompt_suggestions(
        "alpha", MODEL_CONFIG, provider="aws"
    )
    assert state["calls"] == 2
    assert suggestions == AWS_ITEMS and degraded is None


def test_lru_bound_evicts_least_recent():
    """4: 201 puts (clock frozen) -> len == 200, oldest gone, newest present."""
    for i in range(201):
        ps._PREFIX_CACHE.put((f"k{i}", "aws", "none"), [_item(f"item{i}", f"template {i}")])
    assert len(ps._PREFIX_CACHE) == 200
    assert ps._PREFIX_CACHE.get(("k0", "aws", "none")) is None
    assert ps._PREFIX_CACHE.get(("k200", "aws", "none")) is not None


async def test_system_prompt_stable_same_combo_different_prompts(monkeypatch):
    """5: same combo, different user prompts -> identical SYSTEM message; digest names
    present; the user prompt text absent from the system message."""
    captured = []

    async def capturing_llm(**kwargs):
        captured.append(kwargs["messages"])
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(AWS_ITEMS)))]
        )

    monkeypatch.setattr("litellm.acompletion", capturing_llm)

    await ps.generate_prompt_suggestions("zeta stack", MODEL_CONFIG, provider="aws")
    await ps.generate_prompt_suggestions("omega tier", MODEL_CONFIG, provider="aws")
    assert len(captured) == 2

    sys_a = captured[0][0]["content"]
    sys_b = captured[1][0]["content"]
    assert sys_a == sys_b
    assert "CATALOG DIGEST" in sys_a
    for name in ("EC2", "S3", "Lambda"):
        assert name in sys_a
    for user_prompt in ("zeta stack", "omega tier"):
        assert user_prompt not in sys_a


async def test_system_prompt_differs_across_provider_combos(monkeypatch):
    """6: aws vs gcp system messages differ; each carries its own digest names."""
    captured = []

    async def capturing_llm(**kwargs):
        captured.append(kwargs["messages"])
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(AWS_ITEMS)))]
        )

    monkeypatch.setattr("litellm.acompletion", capturing_llm)

    await ps.generate_prompt_suggestions("alpha", MODEL_CONFIG, provider="aws")
    await ps.generate_prompt_suggestions("alpha", MODEL_CONFIG, provider="gcp")
    assert len(captured) == 2

    aws_sys = captured[0][0]["content"]
    gcp_sys = captured[1][0]["content"]
    assert aws_sys != gcp_sys
    # Assert on the DIGEST SEGMENT only — generic persona rules (e.g. the shared
    # "Deploy an EC2 instance ..." example in RULE 2) legitimately mention other
    # providers' names in every combo's system message.
    aws_digest = aws_sys.split("CATALOG DIGEST")[1]
    gcp_digest = gcp_sys.split("CATALOG DIGEST")[1]
    for name in ("EC2", "S3", "Lambda"):
        assert name in aws_digest
        assert name not in gcp_digest
    for name in ("Compute Engine", "GKE", "Cloud Run"):
        assert name in gcp_digest
        assert name not in aws_digest


async def test_cached_value_is_post_filter(monkeypatch):
    """7: planted gcp hallucination ('Cloud Run') in an aws response -> dropped by T6;
    the CACHED value is the filtered list; second same-bucket call stays at 1 call."""
    items = [
        AWS_ITEMS[0],
        _item("Cloud Run service", "Deploy a containerized app to Cloud Run with autoscaling"),
    ]
    fake, state = _counting_llm(items)
    monkeypatch.setattr("litellm.acompletion", fake)

    first, degraded1 = await ps.generate_prompt_suggestions(
        "alpha", MODEL_CONFIG, provider="aws"
    )
    assert degraded1 is None
    assert first == [AWS_ITEMS[0]]  # 'Cloud Run' dropped by T6

    second, degraded2 = await ps.generate_prompt_suggestions(
        "alpha again", MODEL_CONFIG, provider="aws"
    )
    assert state["calls"] == 1  # served from cache
    assert second == [AWS_ITEMS[0]] and degraded2 is None


async def test_empty_after_filter_is_cached_as_success(monkeypatch):
    """8 (locks Q4): all items dropped -> ([], None) IS cached; second call: count 1, []."""
    items = [_item("Cloud Run service", "Deploy a containerized app to Cloud Run")]
    fake, state = _counting_llm(items)
    monkeypatch.setattr("litellm.acompletion", fake)

    first, degraded1 = await ps.generate_prompt_suggestions(
        "alpha", MODEL_CONFIG, provider="aws"
    )
    assert (first, degraded1) == ([], None)

    second, degraded2 = await ps.generate_prompt_suggestions(
        "alpha2", MODEL_CONFIG, provider="aws"
    )
    assert state["calls"] == 1  # empty-after-filter served from cache
    assert (second, degraded2) == ([], None)


async def test_fail_open_results_never_cached(monkeypatch):
    """9 (locks Q2): guardrail index None (catalog unavailable) -> unfiltered items
    served but NOT cached; second call re-invokes litellm (count == 2)."""
    monkeypatch.setattr("services.prompt_suggestions.load_catalog", lambda *a, **k: None)
    # Cross-provider item that T6 WOULD drop if the index were available
    items = [_item("Cloud Run service", "Deploy a containerized app to Cloud Run")]
    fake, state = _counting_llm(items)
    monkeypatch.setattr("litellm.acompletion", fake)

    first, degraded1 = await ps.generate_prompt_suggestions(
        "alpha", MODEL_CONFIG, provider="aws"
    )
    assert degraded1 is None
    assert first == items  # fail-open: unfiltered pass-through

    second, degraded2 = await ps.generate_prompt_suggestions(
        "alpha2", MODEL_CONFIG, provider="aws"
    )
    assert state["calls"] == 2  # NOT cached -> fresh call
    assert degraded2 is None


async def test_failed_llm_results_never_cached(monkeypatch):
    """10: acompletion raises ConnectionError -> model_error, not cached; then a valid
    response succeeds; both were real calls."""
    calls = {"n": 0}

    async def flaky_acompletion(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("connection refused")
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(AWS_ITEMS)))]
        )

    monkeypatch.setattr("litellm.acompletion", flaky_acompletion)

    failed, degraded = await ps.generate_prompt_suggestions(
        "alpha", MODEL_CONFIG, provider="aws"
    )
    assert failed == [] and degraded == "model_error"

    suggestions, degraded2 = await ps.generate_prompt_suggestions(
        "alpha", MODEL_CONFIG, provider="aws"
    )
    assert suggestions == AWS_ITEMS and degraded2 is None
    assert calls["n"] == 2  # failure was NOT cached
