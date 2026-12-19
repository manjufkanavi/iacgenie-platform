# SPDX-License-Identifier: MPL-2.0
"""Card T6 — anti-hallucination post-filter on LLM prompt suggestions.

Two layers (per plan):

  * PURE unit tests: build :class:`services.prompt_suggestions._GuardrailIndex`
    directly from a small SYNTHETIC catalog fixture — no I/O, no monkeypatch,
    deterministic, independent of churn in the 300-entry artifact. Covers the
    drop/keep rules table: distinctive cross-provider tokens DROP; own-provider,
    shared, ambiguous, generic-stopword, cm/pattern-vocab and unknown names KEEP.
  * INTEGRATION tests: monkeypatch ``litellm.acompletion`` (canned response) and
    ``services.prompt_suggestions.load_catalog`` (synthetic / None / raising) and
    drive ``generate_prompt_suggestions(...)`` end-to-end — including the
    mandatory planted-hallucination RED/GREEN proof (test 23) and fail-open
    behaviour (test 22a/22b).

One optional smoke test runs against the REAL catalog artifact through the
reused ``load_catalog`` loader to prove artifact integration.

Run with::

    cd platform/backend && python -m pytest tests/unit/test_suggestion_guardrail.py -q
"""

import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # platform/backend

import services.prompt_suggestions as ps  # noqa: E402


# ---------------------------------------------------------------------------
# Synthetic catalog fixture — tiny, controlled, deterministic
# ---------------------------------------------------------------------------

SYNTHETIC_ENTRIES = [
    # --- aws services (distinctive tokens) ---
    {"id": "syn-ec2", "provider": "aws", "kind": "service", "name": "EC2",
     "aliases": ["ec2 instance", "elastic compute cloud", "virtual machine", "vm"]},
    {"id": "syn-alb", "provider": "aws", "kind": "service", "name": "ALB",
     "aliases": ["application load balancer", "alb"]},
    {"id": "syn-eks", "provider": "aws", "kind": "service", "name": "EKS",
     "aliases": ["amazon eks", "eks"]},
    {"id": "syn-fargate", "provider": "aws", "kind": "service", "name": "Fargate", "aliases": []},
    {"id": "syn-lambda", "provider": "aws", "kind": "service", "name": "Lambda", "aliases": []},
    {"id": "syn-s3", "provider": "aws", "kind": "service", "name": "S3",
     "aliases": ["simple storage service"]},
    # ambiguous aliases shared across providers (must NEVER trigger a drop)
    {"id": "syn-vpc-aws", "provider": "aws", "kind": "service", "name": "AWS VPC", "aliases": ["vpc"]},
    {"id": "syn-iam-aws", "provider": "aws", "kind": "service", "name": "AWS IAM", "aliases": ["iam"]},
    {"id": "syn-elb", "provider": "aws", "kind": "service", "name": "ELB",
     "aliases": ["elb", "load balancer"]},
    # --- gcp services ---
    {"id": "syn-gke", "provider": "gcp", "kind": "service", "name": "GKE",
     "aliases": ["google kubernetes engine", "gke"]},
    {"id": "syn-cloudrun", "provider": "gcp", "kind": "service", "name": "Cloud Run", "aliases": []},
    {"id": "syn-ce", "provider": "gcp", "kind": "service", "name": "Compute Engine", "aliases": []},
    {"id": "syn-gcs", "provider": "gcp", "kind": "service", "name": "Cloud Storage", "aliases": []},
    {"id": "syn-bigquery", "provider": "gcp", "kind": "service", "name": "BigQuery", "aliases": []},
    {"id": "syn-cloudsql", "provider": "gcp", "kind": "service", "name": "Cloud SQL", "aliases": []},
    {"id": "syn-vpc-gcp", "provider": "gcp", "kind": "service", "name": "GCP VPC", "aliases": ["vpc"]},
    {"id": "syn-iam-gcp", "provider": "gcp", "kind": "service", "name": "GCP IAM", "aliases": ["iam"]},
    {"id": "syn-clb", "provider": "gcp", "kind": "service", "name": "Cloud LB",
     "aliases": ["cloud load balancing", "load balancer"]},
    # --- azure services ---
    {"id": "syn-aks", "provider": "azure", "kind": "service", "name": "AKS", "aliases": []},
    {"id": "syn-blob", "provider": "azure", "kind": "service", "name": "Blob Storage", "aliases": []},
    {"id": "syn-azuresql", "provider": "azure", "kind": "service", "name": "Azure SQL", "aliases": []},
    {"id": "syn-frontdoor", "provider": "azure", "kind": "service", "name": "Front Door", "aliases": []},
    {"id": "syn-keyvault", "provider": "azure", "kind": "service", "name": "Key Vault", "aliases": []},
    # --- never indexed: cm-module + pattern kinds, shared provider ---
    {"id": "syn-nginx-cm", "provider": "aws", "kind": "cm-module", "name": "nginx",
     "aliases": ["nginx server"], "iac": {}},
    {"id": "syn-combo", "provider": "shared", "kind": "pattern", "name": "web server cron",
     "aliases": ["cron"]},
]

MODEL_CONFIG = {
    "provider": "openai",
    "model_name": "gpt-4",
    "api_key": None,
    "base_url": None,
}


def _item(label: str, template: str, category: str = "compute") -> dict:
    return {"label": label, "template": template, "category": category}


@pytest.fixture(scope="module")
def guardrail():
    """Pure index built once from the synthetic catalog (no I/O)."""
    return ps._GuardrailIndex.build(SYNTHETIC_ENTRIES)


@pytest.fixture(autouse=True)
def _reset_cache():
    """Cache hygiene: every test starts and ends with an empty guardrail cache."""
    ps.reset_guardrail_index_cache()
    yield
    ps.reset_guardrail_index_cache()


# ---------------------------------------------------------------------------
# Known-good per provider (KEEP) — plan tests 1-11
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "provider,item",
    [
        ("aws", _item("EC2 web", "Deploy an EC2 instance with nginx installed via cloud-init")),
        ("aws", _item("EKS storage", "Create an EKS cluster with EBS-backed storage")),
        ("aws", _item("S3 events", "Provision an S3 bucket with Lambda notifications")),
        ("gcp", _item("GKE sql", "Create a GKE cluster with a Cloud SQL PostgreSQL backend")),
        ("gcp", _item("Cloud Run", "Deploy a containerized app to Cloud Run with Cloud Monitoring")),
        ("gcp", _item("CE gcs", "Provision a Compute Engine instance with Cloud Storage backups")),
        ("azure", _item("AKS monitor", "Create an AKS cluster with Azure Monitor alerts")),
        ("azure", _item("Blob entra", "Provision Blob Storage with Entra ID authentication")),
        ("azure", _item("FrontDoor kv", "Host workloads behind Front Door with Key Vault secrets")),
        # alias variants reduce to the SAME aws tokens -> never self-dropped under aws
        ("aws", _item("EKS alias", "Deploy an Amazon EKS cluster")),
        ("gcp", _item("GKE full name", "Use Google Kubernetes Engine nodes")),
    ],
)
def test_valid_suggestions_kept(guardrail, provider, item):
    assert guardrail.filter([item], provider) == [item]


# ---------------------------------------------------------------------------
# Cross-provider hallucinations (DROP) — plan tests 12-17
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "provider,item",
    [
        ("gcp", _item("EC2 web", "Deploy an EC2 instance behind an ALB")),
        ("gcp", _item("EKS fargate", "Create an EKS cluster with Fargate")),
        ("aws", _item("GKE run", "Provision a GKE cluster with Cloud Run")),
        ("aws", _item("BigQuery", "Load data into BigQuery from Compute Engine")),
        ("gcp", _item("Blob sql", "Create a Blob Storage account with Azure SQL")),
        ("azure", _item("EC2 lambda", "Launch an EC2 instance with Lambda")),
    ],
)
def test_cross_provider_hallucinations_dropped(guardrail, provider, item):
    assert guardrail.filter([item], provider) == []


# ---------------------------------------------------------------------------
# Ambiguity / generic / CM-vocab suppression + unknown names (KEEP) — plan 18-21
# ---------------------------------------------------------------------------


def test_ambiguous_aliases_never_drop(guardrail):
    # vpc / iam / load balancer map to >1 provider -> excluded from drop vocabulary
    item = _item("Ambiguous", "Create a VPC with IAM roles and a load balancer")
    assert guardrail.filter([item], "gcp") == [item]
    assert guardrail.filter([item], "aws") == [item]


def test_generic_terms_and_cm_vocab_never_drop(guardrail):
    item = _item("Generic infra", "Set up DNS and CDN for a web server with cron jobs and log rotation")
    assert guardrail.filter([item], "aws") == [item]


def test_cm_module_vocabulary_not_indexed(guardrail):
    item = _item("Ansible nginx", "Configure nginx with an Ansible role on EC2")
    assert guardrail.filter([item], "aws") == [item]


def test_unknown_name_conservative_keep(guardrail):
    # Q2: wholly invented names are NOT dropped — guarantee is "no OTHER PROVIDER'S
    # REAL service", not "no fabrication whatsoever".
    item = _item("HyperScaler", "Deploy a HyperScaler 9000 cluster")
    assert guardrail.filter([item], "aws") == [item]


def test_generic_stopword_alias_does_not_trigger_drop(guardrail):
    # 'virtual machine'/'vm' are aws-EC2 aliases in the fixture but are curated
    # GENERIC_STOPWORDS -> suppressed, never a cross-provider hit.
    item = _item("VM workloads", "Run a virtual machine fleet with a vm-based autoscaler")
    assert guardrail.filter([item], "gcp") == [item]


def test_build_excludes_ambiguous_generic_and_non_service_tokens():
    idx = ps._GuardrailIndex.build(SYNTHETIC_ENTRIES)
    pattern_blob = "|".join(rx.pattern for rx in idx._drop_regex.values())
    for forbidden in ("vpc", "iam", "load balancer", "nginx", "cron", "virtual machine"):
        assert f"(?<![a-z0-9]){forbidden}(?![a-z0-9])" not in pattern_blob.replace("\\ ", " ")


# ---------------------------------------------------------------------------
# Integration: end-to-end through generate_prompt_suggestions
# ---------------------------------------------------------------------------


def _canned_llm(items):
    async def fake_acompletion(**kwargs):
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(items)))]
        )

    return fake_acompletion


async def test_fail_open_when_loader_returns_none(monkeypatch, caplog):
    """22a: catalog missing/corrupt -> parsed items pass through unchanged + warning."""
    monkeypatch.setattr("services.prompt_suggestions.load_catalog", lambda *a, **k: None)
    monkeypatch.setattr(
        "litellm.acompletion", _canned_llm([_item("EC2 web", "Deploy an EC2 instance behind an ALB")])
    )
    with caplog.at_level(logging.WARNING, logger="services.prompt_suggestions"):
        suggestions, degraded = await ps.generate_prompt_suggestions(
            "test", MODEL_CONFIG, provider="gcp"
        )
    assert degraded is None
    assert suggestions == [_item("EC2 web", "Deploy an EC2 instance behind an ALB")]
    assert any("fail-open" in r.message for r in caplog.records)


async def test_fail_open_when_loader_raises(monkeypatch, caplog):
    """22b: loader raising -> fail-open, never propagates."""

    def boom(*a, **k):
        raise RuntimeError("catalog exploded")

    monkeypatch.setattr("services.prompt_suggestions.load_catalog", boom)
    monkeypatch.setattr(
        "litellm.acompletion", _canned_llm([_item("EC2 web", "Deploy an EC2 instance behind an ALB")])
    )
    with caplog.at_level(logging.WARNING, logger="services.prompt_suggestions"):
        suggestions, degraded = await ps.generate_prompt_suggestions(
            "test", MODEL_CONFIG, provider="gcp"
        )
    assert degraded is None
    assert suggestions == [_item("EC2 web", "Deploy an EC2 instance behind an ALB")]


async def test_planted_hallucination_never_reaches_user(monkeypatch):
    """23 — MANDATORY RED/GREEN proof.

    With the T6 filter present (GREEN): the planted AWS hallucination under
    provider='gcp' is silently dropped -> ([], None). With the filter removed
    (RED, e.g. supervisor stashes the T6 change): the EC2 item survives and the
    ``suggestions == []`` assertion fails.
    """
    monkeypatch.setattr("services.prompt_suggestions.load_catalog", lambda *a, **k: list(SYNTHETIC_ENTRIES))
    planted = _item("EC2 web", "Deploy an EC2 instance behind an ALB")
    monkeypatch.setattr("litellm.acompletion", _canned_llm([planted]))

    suggestions, degraded = await ps.generate_prompt_suggestions(
        "deploy something", MODEL_CONFIG, provider="gcp"
    )

    assert suggestions == []       # hallucination dropped before reaching the user
    assert degraded is None        # silent: degraded enum unchanged (Q4)


async def test_filter_runs_before_cap(monkeypatch):
    """Q5: dropped hallucinations don't consume [:5] slots — valid survivors fill up."""
    monkeypatch.setattr("services.prompt_suggestions.load_catalog", lambda *a, **k: list(SYNTHETIC_ENTRIES))
    items = [
        _item("H1", "Deploy an EC2 instance behind an ALB"),   # drop (aws)
        _item("V1", "Create a GKE cluster"),                    # keep
        _item("H2", "Provision Blob Storage"),                  # drop (azure)
        _item("V2", "Deploy Cloud Run services"),               # keep
        _item("V3", "Create a BigQuery dataset"),               # keep
        _item("V4", "Provision a Cloud Storage bucket"),        # keep
        _item("V5", "Create a Cloud SQL instance"),             # keep
    ]
    monkeypatch.setattr("litellm.acompletion", _canned_llm(items))

    suggestions, degraded = await ps.generate_prompt_suggestions(
        "data stack", MODEL_CONFIG, provider="gcp"
    )
    assert degraded is None
    assert len(suggestions) == 5  # 2 drops did NOT consume slots
    assert all("ec2" not in s["template"].lower() for s in suggestions)


async def test_empty_after_filter_is_silent_success(monkeypatch):
    """Q4: everything dropped -> ([], None), NOT a degraded reason."""
    monkeypatch.setattr("services.prompt_suggestions.load_catalog", lambda *a, **k: list(SYNTHETIC_ENTRIES))
    monkeypatch.setattr("litellm.acompletion", _canned_llm([_item("EC2 web", "Deploy an EC2 instance")]))

    suggestions, degraded = await ps.generate_prompt_suggestions(
        "whatever", MODEL_CONFIG, provider="gcp"
    )
    assert suggestions == []
    assert degraded is None


@pytest.mark.parametrize("provider", ["oracle", None])
async def test_unknown_provider_lenient_noop(monkeypatch, provider):
    """25: provider outside {aws,gcp,azure} -> filter is a no-op."""
    monkeypatch.setattr("services.prompt_suggestions.load_catalog", lambda *a, **k: list(SYNTHETIC_ENTRIES))
    planted = _item("EC2 web", "Deploy an EC2 instance behind an ALB")
    monkeypatch.setattr("litellm.acompletion", _canned_llm([planted]))

    suggestions, degraded = await ps.generate_prompt_suggestions(
        "anything", MODEL_CONFIG, provider=provider
    )
    assert degraded is None
    assert suggestions == [planted]


# ---------------------------------------------------------------------------
# Cache hygiene + real-catalog smoke
# ---------------------------------------------------------------------------


def test_guardrail_index_cached_once_and_reset_clears():
    first = ps._get_guardrail_index()
    assert first is not None
    assert ps._get_guardrail_index() is first  # built ONCE per catalog load
    ps.reset_guardrail_index_cache()
    second = ps._get_guardrail_index()
    assert second is not None
    assert second is not first  # rebuilt after reset


def test_real_catalog_smoke():
    """Optional smoke: real 300-entry artifact — aws pair kept under aws, dropped under gcp."""
    entries = ps.load_catalog()
    assert entries is not None and len(entries) == 300
    idx = ps._get_guardrail_index()
    assert idx is not None
    aws_item = _item("EKS", "Deploy an EKS cluster with node groups")
    assert idx.filter([aws_item], "aws") == [aws_item]
    assert idx.filter([aws_item], "gcp") == []
