# SPDX-License-Identifier: MPL-2.0
"""Unit tests for the Unified Service Catalog builder (campaign card T4).

Loads ``scripts/build_service_catalog.py`` standalone (neither ``scripts/`` nor
the data tree is a package) via the repo's ``_load_module`` precedent and
builds the catalog ONCE from the real corpus (module-scoped fixture). The
tests never write to the repo artifact - any writes go to ``tmp_path``.

Run with:
    cd platform/backend && .venv/bin/python -m pytest tests/unit/test_build_service_catalog.py -q
"""
from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BACKEND_ROOT))


def _load_module(alias: str, path: Path):
    """Import a standalone module by path (``scripts/`` is not a package)."""
    spec = importlib.util.spec_from_file_location(alias, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


builder = _load_module("build_service_catalog",
                       BACKEND_ROOT / "scripts" / "build_service_catalog.py")

ENTRY_KEYS = {"id", "provider", "kind", "name", "aliases", "category",
              "one_liner", "iac", "pairs_with", "popularity"}
IAC_KEYS = {"terraform", "ansible", "chef", "puppet"}
ID_RE = re.compile(r"^(aws|gcp|azure|shared|cm)-[a-z0-9][a-z0-9-]*$")


@pytest.fixture(scope="module")
def catalog():
    """Build the catalog once from the real corpus."""
    doc, stats = builder.build_catalog()
    return doc, stats


def _alias_index(catalog):
    doc, _stats = catalog
    entries = [e for e in doc["entries"] if e["kind"] in ("service", "cm-module")]
    return builder.build_alias_index(entries)


# --------------------------------------------------------------------------
# 1. Top-level schema
# --------------------------------------------------------------------------
def test_top_level_schema(catalog):
    doc, _stats = catalog
    assert set(doc.keys()) == {"schema_version", "generated_by", "entries"}
    assert doc["schema_version"] == 1
    assert doc["generated_by"] == "build_service_catalog.py"
    assert isinstance(doc["entries"], list) and doc["entries"]


# --------------------------------------------------------------------------
# 2. Entry shape
# --------------------------------------------------------------------------
def test_entry_shape(catalog):
    doc, _stats = catalog
    for entry in doc["entries"]:
        assert set(entry.keys()) == ENTRY_KEYS, entry["id"]
        assert isinstance(entry["id"], str)
        assert isinstance(entry["provider"], str)
        assert isinstance(entry["kind"], str)
        assert isinstance(entry["name"], str) and entry["name"]
        assert isinstance(entry["aliases"], list)
        assert isinstance(entry["category"], str)
        assert isinstance(entry["one_liner"], str) and entry["one_liner"]
        assert isinstance(entry["pairs_with"], list)
        assert isinstance(entry["popularity"], (int, float))
        assert set(entry["iac"].keys()) == IAC_KEYS
        for values in entry["iac"].values():
            assert isinstance(values, list)
            assert all(isinstance(v, str) for v in values)


# --------------------------------------------------------------------------
# 3. Category enum + parity with the API enum
# --------------------------------------------------------------------------
def test_categories_in_enum(catalog):
    doc, _stats = catalog
    assert builder.CATEGORIES == ("network", "compute", "storage", "database",
                                  "security", "observability", "config-mgmt",
                                  "mixed")
    from services.prompt_suggestions import SUGGESTION_CATEGORIES
    assert builder.CATEGORIES == tuple(SUGGESTION_CATEGORIES)
    for entry in doc["entries"]:
        assert entry["category"] in builder.CATEGORIES


# --------------------------------------------------------------------------
# 4. Ids unique, provider-prefixed, kinds valid
# --------------------------------------------------------------------------
def test_ids_unique_and_provider_prefixed(catalog):
    doc, _stats = catalog
    ids = [entry["id"] for entry in doc["entries"]]
    assert len(ids) == len(set(ids))
    for entry in doc["entries"]:
        assert ID_RE.match(entry["id"]), entry["id"]
        prefix = entry["id"].split("-", 1)[0]
        assert builder.PREFIX_TO_PROVIDER[prefix] == entry["provider"]
        assert entry["provider"] in builder.PROVIDERS
        assert entry["kind"] in builder.KINDS
    # Sorted by id (byte-determinism contract).
    assert ids == sorted(ids)


# --------------------------------------------------------------------------
# 5. Popularity range
# --------------------------------------------------------------------------
def test_popularity_range(catalog):
    doc, _stats = catalog
    for entry in doc["entries"]:
        assert 0.0 <= entry["popularity"] <= 1.0, entry["id"]


# --------------------------------------------------------------------------
# 6. pairs_with references resolve
# --------------------------------------------------------------------------
def test_pairs_with_resolve(catalog):
    doc, _stats = catalog
    ids = {entry["id"] for entry in doc["entries"]}
    for entry in doc["entries"]:
        for target in entry["pairs_with"]:
            assert target in ids, f"{entry['id']} -> dangling {target}"


# --------------------------------------------------------------------------
# 7. Aliases hygiene
# --------------------------------------------------------------------------
def test_service_aliases(catalog):
    doc, _stats = catalog
    for entry in doc["entries"]:
        aliases = entry["aliases"]
        assert len(set(aliases)) == len(aliases), entry["id"]
        for alias in aliases:
            assert alias == alias.lower(), f"{entry['id']}: {alias!r}"
        if entry["kind"] in ("service", "cm-module"):
            assert aliases, entry["id"]
        else:  # patterns may have [] (all of ours do)
            assert isinstance(aliases, list)


# --------------------------------------------------------------------------
# 8. cm-modules carry per-tool vocabulary
# --------------------------------------------------------------------------
def test_cm_modules_tool_vocab(catalog):
    doc, _stats = catalog
    required = {"cm-nginx", "cm-cron", "cm-logrotate", "cm-ssl",
                "cm-monitoring", "cm-users", "cm-firewall", "cm-backup"}
    by_id = {entry["id"]: entry for entry in doc["entries"]}
    assert required <= set(by_id)
    for cm_id in required:
        entry = by_id[cm_id]
        assert entry["kind"] == "cm-module"
        assert entry["provider"] == "shared"
        for tool in ("ansible", "chef", "puppet"):
            assert entry["iac"][tool], f"{cm_id}: empty iac.{tool}"


# --------------------------------------------------------------------------
# 9. Coverage floors
# --------------------------------------------------------------------------
def test_coverage_floors(catalog):
    doc, _stats = catalog
    counts = {}
    for entry in doc["entries"]:
        counts[(entry["provider"], entry["kind"])] = \
            counts.get((entry["provider"], entry["kind"]), 0) + 1
    assert counts.get(("aws", "service"), 0) >= 80
    assert counts.get(("gcp", "service"), 0) >= 40
    assert counts.get(("azure", "service"), 0) >= 40
    assert counts.get(("shared", "cm-module"), 0) >= 8
    pattern_total = sum(n for (prov, kind), n in counts.items()
                        if kind == "pattern")
    assert pattern_total >= 20


# --------------------------------------------------------------------------
# 10. Byte determinism
# --------------------------------------------------------------------------
def test_determinism_bytes(catalog, tmp_path):
    doc_a, _stats_a = builder.build_catalog()
    doc_b, _stats_b = builder.build_catalog()
    assert json.dumps(doc_a, indent=2, ensure_ascii=False) == \
        json.dumps(doc_b, indent=2, ensure_ascii=False)
    path_a = tmp_path / "a.json"
    path_b = tmp_path / "b.json"
    builder.write_artifact(doc_a, path_a)
    builder.write_artifact(doc_b, path_b)
    assert path_a.read_bytes() == path_b.read_bytes()
    # Sanity: written bytes round-trip and end with a newline.
    text = path_a.read_text(encoding="utf-8")
    assert text.endswith("\n") and "\r" not in text
    assert json.loads(text) == doc_a


# --------------------------------------------------------------------------
# 11. Mining on synthetic architectures
# --------------------------------------------------------------------------
def test_mining_synthetic(catalog):
    _doc, _stats = catalog
    index = _alias_index(catalog)
    resolver = lambda raw: builder.resolve_service_id(raw, index)  # noqa: E731
    arch_a = {"primary_aws_services": ["AWS Lambda", "Amazon S3", "Amazon EC2",
                                       "Totally Fake Service 9000"],
              "pattern_category": "Serverless (Event-Driven)"}
    arch_b = {"primary_aws_services": ["AWS Lambda", "Amazon EC2"],
              "pattern_category": "Multi-Region Distributed"}
    arch_c = {"primary_aws_services": ["Amazon S3", "Amazon EC2"],
              "pattern_category": "Hybrid Enterprise"}
    entries_a, stats_a = builder.mine_combo_patterns([arch_a, arch_b, arch_c],
                                                     resolver)
    entries_b, stats_b = builder.mine_combo_patterns([arch_a, arch_b, arch_c],
                                                     resolver)
    assert entries_a == entries_b
    assert stats_a == stats_b
    assert stats_a["unmatched"] == 1
    assert stats_a["unmatched_names"] == {"Totally Fake Service 9000": 1}
    pair_ids = {tuple(entry["pairs_with"]) for entry in entries_a}
    assert ("aws-ec2", "aws-lambda") in pair_ids
    assert ("aws-lambda", "aws-s3") in pair_ids
    assert all("Totally Fake Service 9000" not in entry["name"]
               for entry in entries_a)
    # Dominant category for ec2+lambda tie -> lexicographically smallest wins.
    ec2_lambda = next(e for e in entries_a
                      if tuple(e["pairs_with"]) == ("aws-ec2", "aws-lambda"))
    assert "Multi-Region Distributed" in ec2_lambda["one_liner"] \
        or "Serverless (Event-Driven)" in ec2_lambda["one_liner"]


# --------------------------------------------------------------------------
# 12. Resolver known strings
# --------------------------------------------------------------------------
@pytest.mark.parametrize(("raw", "expected"), [
    ("AWS Lambda", "aws-lambda"),
    ("Amazon S3", "aws-s3"),
    ("Amazon EC2 Spot Instances", "aws-ec2"),
    ("AWS Lambda@Edge", "aws-lambda"),
    ("Amazon Aurora Global Database", "aws-aurora"),
    ("Apache Iceberg on Amazon S3", "aws-s3"),
    ("Amazon Managed Service for Apache Flink", "aws-flink"),
    ("AWS IAM Identity Center (SSO)", "aws-sso"),
    ("Not-A-Service 123", None),
])
def test_resolver_known_strings(catalog, raw, expected):
    index = _alias_index(catalog)
    assert builder.resolve_service_id(raw, index) == expected


# --------------------------------------------------------------------------
# 13. Pattern entries well-formed
# --------------------------------------------------------------------------
def test_pattern_entries_wellformed(catalog):
    doc, _stats = catalog
    ids = {entry["id"] for entry in doc["entries"]}
    patterns = [e for e in doc["entries"] if e["kind"] == "pattern"]
    assert patterns
    for entry in patterns:
        assert len(entry["pairs_with"]) >= 2, entry["id"]
        for target in entry["pairs_with"]:
            assert target in ids
        assert entry["name"] and entry["one_liner"]


# --------------------------------------------------------------------------
# 14. Curated combos spot-check
# --------------------------------------------------------------------------
def test_curated_combos_present(catalog):
    doc, _stats = catalog
    ids = {entry["id"] for entry in doc["entries"]}
    for combo_id in ("aws-combo-web-tier", "shared-combo-ec2-nginx",
                     "gcp-combo-gce-nginx-cloudlb", "azure-combo-vm-nginx",
                     "shared-combo-vm-baseline"):
        assert combo_id in ids, combo_id
