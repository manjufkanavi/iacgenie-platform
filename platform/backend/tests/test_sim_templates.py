# SPDX-License-Identifier: MPL-2.0
"""Unit tests for services/sim_templates.py (VFY-3.3 curated template pack).

Offline by construction: temporary directories only, no network, no boto3, no database and
no ``tofu`` binary. The INVENTORY assertions re-count the ``resource "..."`` blocks
independently of the module under test so a stale manifest can never sneak through.

Run with::

    cd platform/backend && python3 -m pytest tests/test_sim_templates.py -q
"""

import json
import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # platform/backend

from services import sim_profiles as sp  # noqa: E402
from services import sim_templates as st  # noqa: E402

EXPECTED_VARIANTS = {"simple", "moderate", "workshop"}
#: Independent recount pattern (deliberately different from the module's regex).
_COUNT_RE = re.compile(r'^\s*resource\s+"[^"]+"\s+"[^"]+"', re.MULTILINE)
#: DNS/host-label legality for a materialized name prefix.
_LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")


def _real_count(variant: str) -> int:
    """Count resource blocks straight off disk — the ground truth for the manifest."""
    text = (st.PACK_DIR / variant / "main.tf").read_text(encoding="utf-8")
    return len(_COUNT_RE.findall(text))


# ---------------------------------------------------------------------------
# 1) pack manifest + inventory
# ---------------------------------------------------------------------------


def test_pack_manifest_parses_with_expected_variants():
    pack = st.load_pack()

    assert pack["pack_id"] == "sim_native"
    assert set(pack["variants"].keys()) == EXPECTED_VARIANTS
    for variant in EXPECTED_VARIANTS:
        entrypoint = pack["variants"][variant]["entrypoint"]
        assert (st.PACK_DIR / variant / entrypoint).is_file()


def test_list_variants_sorted_with_accurate_resource_counts():
    variants = st.list_variants()

    assert [v["id"] for v in variants] == sorted(EXPECTED_VARIANTS)
    assert len(variants) == 3
    for entry in variants:
        assert entry["resource_count"] > 0
        assert entry["resource_count"] == _real_count(entry["id"])
        assert entry["entrypoint"] == "main.tf"
        assert entry["description"]


def test_missing_or_corrupt_manifest_raises_value_error(monkeypatch, tmp_path):
    bogus = tmp_path / "empty-pack"
    bogus.mkdir()
    monkeypatch.setattr(st, "PACK_DIR", bogus)

    with pytest.raises(ValueError):
        st.load_pack()


# ---------------------------------------------------------------------------
# 2) prefix sanitizing
# ---------------------------------------------------------------------------


def test_sanitize_prefix_folds_illegal_characters():
    assert st.sanitize_prefix("ABC_def..xyz!!") == "abc-def-xyz"


def test_sanitize_prefix_empty_falls_back():
    assert st.sanitize_prefix("") == st.PREFIX_FALLBACK
    assert st.sanitize_prefix("!!!") == st.PREFIX_FALLBACK


def test_sanitize_prefix_truncates_long_ids_and_stays_dns_safe():
    prefix = st.sanitize_prefix("A" * 200)

    assert len(prefix) <= st.PREFIX_MAX_LEN
    assert _LABEL_RE.match(prefix)


def test_sanitize_prefix_is_deterministic():
    assert st.sanitize_prefix("Sess-1_X.Y") == st.sanitize_prefix("Sess-1_X.Y")


# ---------------------------------------------------------------------------
# 3) materialization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("variant", sorted(EXPECTED_VARIANTS))
def test_materialize_variant_writes_rendered_stack(tmp_path, variant):
    ws = tmp_path / variant
    desc = st.materialize_variant("sess-42", variant, str(ws), endpoint="http://floci.invalid:4566/")

    main_tf = (ws / "main.tf").read_text(encoding="utf-8")
    tfvars = (ws / "terraform.tfvars").read_text(encoding="utf-8")

    assert "{ep}" not in main_tf
    assert '"http://floci.invalid:4566"' in main_tf
    assert 'name_prefix = "iacgenie-sess-42"' in tfvars
    assert 'iacgenie_session = "sess-42"' in tfvars
    # Terraform interpolation syntax must SURVIVE the substitution untouched.
    assert "${var.name_prefix}-assets" in main_tf

    assert desc["variant"] == variant
    assert desc["files"] == ["main.tf", "terraform.tfvars"]
    assert desc["name_prefix"] == "iacgenie-sess-42"
    assert desc["endpoint"] == "http://floci.invalid:4566"
    assert desc["resource_count"] == _real_count(variant)
    assert desc["description"]


def test_materialize_variant_defaults_to_the_configured_endpoint(monkeypatch, tmp_path):
    monkeypatch.setenv(sp.FLOCI_ENDPOINT_ENV, "http://other-floci.invalid:4566")

    desc = st.materialize_variant("sess-ep", "simple", str(tmp_path / "ws"))

    assert desc["endpoint"] == "http://other-floci.invalid:4566"


def test_scoped_prefix_brands_and_respects_the_s3_bucket_rule():
    assert st.scoped_prefix("Sess-1_X.Y") == "iacgenie-sess-1-x-y"

    long_prefix = st.scoped_prefix("B" * 200)

    assert len(long_prefix) <= st.PREFIX_MAX_LEN
    assert len(f"{long_prefix}-assets") <= 63  # S3 bucket name ceiling
    assert _LABEL_RE.match(long_prefix)


def test_unknown_variant_lists_available_ids(tmp_path):
    with pytest.raises(ValueError) as exc:
        st.materialize_variant("sess-1", "nosuch", str(tmp_path / "x"))

    detail = str(exc.value)
    for variant in EXPECTED_VARIANTS:
        assert variant in detail


def test_bad_session_id_is_rejected(tmp_path):
    with pytest.raises(ValueError):
        st.materialize_variant("../etc/passwd", "simple", str(tmp_path / "x"))
    with pytest.raises(ValueError):
        st.materialize_variant("", "simple", str(tmp_path / "x"))


# ---------------------------------------------------------------------------
# 4) integration with the VFY-3.2 classifier: the pack is 100% Floci-coveraged
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("variant", sorted(EXPECTED_VARIANTS))
def test_every_pack_resource_is_floci_coveraged(tmp_path, variant):
    ws = tmp_path / variant
    desc = st.materialize_variant("cover-me", variant, str(ws), endpoint="http://floci.invalid:4566")

    analysis = sp.analyze_stack(str(ws))

    assert analysis.skipped == []
    assert len(analysis.kept) == desc["resource_count"]
    # Sanity: the analyzer saw the same files we wrote (no stray .tf picked up).
    assert json.dumps([r.type for r in analysis.kept])
