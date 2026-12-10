# SPDX-License-Identifier: MPL-2.0
"""Pure unit tests for services/sim_profiles.py (VFY-3.2).

Offline by construction: temporary directories only, no database, no network and no
``tofu`` binary. Fixtures are COPIED into ``tmp_path`` before anything is transformed —
the checked-in fixtures under ``tests/fixtures/sim`` must stay pristine.

Run with::

    cd platform/backend && python3 -m pytest tests/test_sim_profiles.py -q
"""

import json
import re
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # platform/backend

from services import sim_profiles as sp  # noqa: E402

TESTS_DIR = Path(__file__).resolve().parent
FIXTURE_A = TESTS_DIR / "fixtures" / "sim" / "fixture_a"
FIXTURE_B = TESTS_DIR / "fixtures" / "sim" / "fixture_b"

EP = "http://floci.invalid:4566"
SUPPORTED_TYPES = {"aws_s3_bucket", "aws_dynamodb_table", "aws_sqs_queue"}


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _run(coro):
    """Drive a coroutine to completion without pulling in pytest-asyncio."""
    import asyncio

    return asyncio.new_event_loop().run_until_complete(coro)


def _seed(tmp_path: Path, fixture: Path, name: str) -> Path:
    """Copy a checked-in fixture into ``tmp_path/<name>`` and return the copy."""
    dest = tmp_path / name
    shutil.copytree(fixture, dest)
    return dest


def _copied_ws(tmp_path: Path, name: str) -> Path:
    """Scratch workspace with the fixture's main.tf (no sibling clutter)."""
    ws = tmp_path / name
    ws.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(FIXTURE_A / "main.tf", ws / "main.tf")
    return ws


def _active_lines(text: str):
    """Non-comment, non-blank lines of a rendered .tf file."""
    return [
        ln
        for ln in text.splitlines()
        if ln.strip() and not ln.lstrip().startswith("#")
    ]


# ---------------------------------------------------------------------------
# 1) analysis of the supported-service fixture
# ---------------------------------------------------------------------------


def test_fixture_a_analysis(tmp_path):
    ws = _seed(tmp_path, FIXTURE_A, "fa-analysis")
    analysis = sp.analyze_stack(str(ws))

    assert {(r.type, r.name) for r in analysis.kept} == {
        ("aws_s3_bucket", "assets"),
        ("aws_dynamodb_table", "locks"),
        ("aws_sqs_queue", "events"),
    }
    assert SUPPORTED_TYPES == {r.type for r in analysis.kept}
    assert analysis.skipped == []
    assert analysis.regions_seen == ["us-east-1"]
    assert analysis.provider_blocks == 1
    assert analysis.supported_present is True
    assert analysis.unsupported_present is False
    # Ordered by (file, type, name) — deterministic reporting.
    assert [r.type for r in analysis.kept] == sorted(r.type for r in analysis.kept)
    assert all(r.file == "main.tf" for r in analysis.kept)


def test_analyze_reads_one_level_of_subdirs_but_not_dot_terraform(tmp_path):
    """Root *.tf plus ONE level of sub-directory; vendored provider trees are ignored."""
    ws = tmp_path / "nested"
    (ws / "modules").mkdir(parents=True)
    (ws / "modules" / "net").mkdir(parents=True)
    (ws / ".terraform" / "modules").mkdir(parents=True)
    (ws / "main.tf").write_text(
        'resource "aws_s3_bucket" "root" {\n  bucket = "x"\n}\n', encoding="utf-8"
    )
    (ws / "modules" / "queue.tf").write_text(
        'resource "aws_sqs_queue" "one_level" {\n  name = "x"\n}\n', encoding="utf-8"
    )
    (ws / "modules" / "net" / "main.tf").write_text(
        'resource "aws_s3_bucket" "too_deep" {\n  bucket = "x"\n}\n', encoding="utf-8"
    )
    (ws / ".terraform" / "modules" / "main.tf").write_text(
        'resource "aws_s3_bucket" "vendor" {\n  bucket = "x"\n}\n', encoding="utf-8"
    )
    analysis = sp.analyze_stack(str(ws))
    assert [(r.type, r.name, r.file) for r in analysis.kept] == [
        ("aws_s3_bucket", "root", "main.tf"),
        ("aws_sqs_queue", "one_level", "modules/queue.tf"),
    ]


# ---------------------------------------------------------------------------
# 2) transformer output: provider_overrides.tf
# ---------------------------------------------------------------------------


def test_fixture_a_transform_emits_provider_overrides(tmp_path):
    ws = _seed(tmp_path, FIXTURE_A, "fa-transform")
    sp.transform_stack(str(ws), endpoint=EP)

    overrides = ws / sp.PROVIDER_OVERRIDES_FILENAME
    assert overrides.is_file()
    text = overrides.read_text(encoding="utf-8")

    # Every emulated service points at the endpoint.
    for key in ("dynamodb", "s3", "secretsmanager", "sns", "sqs", "ssm"):
        assert re.search(rf'^\s*{key}\s*=\s*"{re.escape(EP)}"', text, re.MULTILINE), key
    assert 'skip_credentials_validation = true' in text
    assert 'skip_requesting_account_id  = true' in text
    assert 'skip_metadata_api_check     = true' in text
    assert 's3_use_path_style           = true' in text
    assert 'access_key                  = "test"' in text
    assert 'secret_key                  = "test"' in text
    # The stack's own region survives into the generated provider block.
    assert 'region                      = "us-east-1"' in text
    assert text.startswith(f"# {sp.MARKER} Generated by VFY-3.2 transformer")

    # The original (unnamed) provider block is fully commented out.
    main_tf = (ws / "main.tf").read_text(encoding="utf-8")
    assert not [ln for ln in _active_lines(main_tf) if ln.startswith('provider "aws"')]
    assert f"# {sp.MARKER} provider block superseded by {sp.PROVIDER_OVERRIDES_FILENAME}" in (
        main_tf
    )
    # Supported resources are untouched.
    assert 'resource "aws_s3_bucket" "assets"' in main_tf
    assert 'resource "aws_dynamodb_table" "locks"' in main_tf
    assert 'resource "aws_sqs_queue" "events"' in main_tf


# ---------------------------------------------------------------------------
# 3) the honest skip report
# ---------------------------------------------------------------------------


def test_fixture_a_report(tmp_path):
    ws = _seed(tmp_path, FIXTURE_A, "fa-report")
    report = sp.transform_stack(str(ws), endpoint=EP)

    assert report["schema_version"] == 1
    assert report["generated_by"] == "vfy-3.2-transform"
    assert report["endpoint"] == EP
    assert report["resources_total"] == 3
    assert len(report["resources_kept"]) == 3
    assert report["resources_skipped"] == []
    assert report["provider_blocks_rewritten"] == 1
    assert report["warnings"] == []
    assert report["created_at_utc"].endswith("Z")

    on_disk = json.loads((ws / sp.SIM_REPORT_FILENAME).read_text(encoding="utf-8"))
    assert on_disk == report
    # Round-trip through the loader yields the same document.
    assert sp.load_sim_report(str(ws)) == report
    # Schema key order is contractual (UI renders it positionally).
    assert list(on_disk.keys()) == [
        "schema_version",
        "generated_by",
        "endpoint",
        "created_at_utc",
        "resources_total",
        "resources_kept",
        "resources_skipped",
        "provider_blocks_rewritten",
        "warnings",
    ]


def test_load_sim_report_tolerates_junk(tmp_path):
    assert sp.load_sim_report(str(tmp_path)) is None
    junk = tmp_path / "junk"
    junk.mkdir()
    (junk / sp.SIM_REPORT_FILENAME).write_text("{not json at all", encoding="utf-8")
    assert sp.load_sim_report(str(junk)) is None


# ---------------------------------------------------------------------------
# 4) EKS-class stack degrades to plan-only, honestly
# ---------------------------------------------------------------------------


def test_fixture_b_degrades_to_plan_only(tmp_path):
    ws = _seed(tmp_path, FIXTURE_B, "fb-degrade")
    analysis = sp.analyze_stack(str(ws))

    assert analysis.kept == []
    assert {r.type for r in analysis.skipped} == {"aws_eks_cluster", "aws_iam_role"}
    assert analysis.regions_seen == ["eu-west-1"]
    assert analysis.unsupported_present is True
    assert analysis.supported_present is False

    profile = sp.decide_profile(sp.SimPolicy(), analysis)
    assert profile.id == "plan-only"

    report = sp.transform_stack(str(ws), endpoint=EP)
    skipped_types = {r["type"] for r in report["resources_skipped"]}
    assert skipped_types == {"aws_eks_cluster", "aws_iam_role"}
    assert all(r["reason"] == sp.SKIP_REASON for r in report["resources_skipped"])
    assert report["resources_kept"] == []
    assert report["resources_total"] == 2

    main_tf = (ws / "main.tf").read_text(encoding="utf-8")
    for res in ('resource "aws_eks_cluster" "demo"', 'resource "aws_iam_role" "cluster"'):
        assert not [ln for ln in _active_lines(main_tf) if ln.startswith(res)], res
        assert f'{sp.MARKER} SKIPPED (not emulated by Floci): ' in main_tf
    # Every line of a skipped extent is commented out (header through closing brace).
    for ln in main_tf.splitlines():
        if "aws_eks_cluster" in ln or "aws_iam_role" in ln:
            assert ln.startswith("# "), ln

    # Overrides are STILL emitted (plan-only forbids apply, not diagnosis), with the
    # stack's own region preserved.
    overrides = (ws / sp.PROVIDER_OVERRIDES_FILENAME).read_text(encoding="utf-8")
    assert 'region                      = "eu-west-1"' in overrides
    assert f'= "{EP}"' in overrides


# ---------------------------------------------------------------------------
# 5) explicit profile beats the automatic downgrade
# ---------------------------------------------------------------------------


def test_decide_profile_explicit_wins(tmp_path):
    ws = _seed(tmp_path, FIXTURE_B, "fb-explicit")
    analysis = sp.analyze_stack(str(ws))

    policy = sp.SimPolicy(sim_profile_id="floci-native")
    assert sp.decide_profile(policy, analysis).id == "floci-native"

    unknown = sp.SimPolicy(sim_profile_id="does-not-exist")
    assert sp.decide_profile(unknown, analysis).id == "plan-only"  # falls through

    mixed = sp.SimPolicy(sim_profile_id=None)
    ws_mixed = tmp_path / "mixed"
    ws_mixed.mkdir()
    shutil.copyfile(FIXTURE_A / "main.tf", ws_mixed / "main.tf")
    (ws_mixed / "extra.tf").write_text(
        'resource "aws_eks_cluster" "nope" {\n  name = "x"\n}\n', encoding="utf-8"
    )
    # Some resources ARE supported -> no automatic downgrade to plan-only.
    assert sp.decide_profile(mixed, sp.analyze_stack(str(ws_mixed))).id == "transform"
    assert sp.decide_profile(sp.SimPolicy(), None).id == "transform"
    assert sp.get_profile("nope") is None
    assert sp.get_profile(None) is None


# ---------------------------------------------------------------------------
# 6) apply guard matrix (constructed policies: no environment dependence)
# ---------------------------------------------------------------------------


def test_apply_guard_matrix():
    enabled_floci = sp.SimPolicy(sim_target="floci", sim_enabled=True)

    disabled = sp.SimPolicy(sim_target="floci", sim_enabled=False)
    reason = sp.apply_guard(disabled, sp.PROFILES["transform"])
    assert reason and sp.SIM_ENABLED_ENV in reason

    wrong_target = sp.SimPolicy(sim_target="none", sim_enabled=True)
    reason = sp.apply_guard(wrong_target, sp.PROFILES["transform"])
    assert reason and "sim_target" in reason and "none" in reason

    plan_only = sp.apply_guard(enabled_floci, sp.PROFILES["plan-only"])
    assert plan_only and "plan-only" in plan_only and "apply" in plan_only

    assert sp.apply_guard(enabled_floci, sp.PROFILES["transform"]) is None
    assert sp.apply_guard(enabled_floci, sp.PROFILES["floci-native"]) is None

    # Unknown / missing profiles are refused before anything else.
    bogus = sp.ProfileSpec("bogus", "x", True, False)
    assert sp.apply_guard(enabled_floci, None) == "unknown simulation profile ''"
    assert sp.apply_guard(enabled_floci, bogus) == "unknown simulation profile 'bogus'"
    # Enabled check outranks the target check.
    both_wrong = sp.apply_guard(sp.SimPolicy(sim_target="none", sim_enabled=False), None)
    assert both_wrong == "unknown simulation profile ''"
    order = sp.apply_guard(sp.SimPolicy(sim_target="none", sim_enabled=False), sp.PROFILES["transform"])
    assert sp.SIM_ENABLED_ENV in order


def test_registry_shape():
    assert set(sp.PROFILES) == {"floci-native", "transform", "plan-only"}
    assert sp.PROFILES["transform"].transform is True
    assert sp.PROFILES["transform"].allow_apply is True
    assert sp.PROFILES["plan-only"].allow_apply is False
    assert sp.PROFILES["floci-native"].template_pack == "s3-dynamodb-sqs"
    assert sp.DEFAULT_FLOCI_ENDPOINT == "http://iacgenie-floci:4566"
    assert sp.MARKER == "[iacgenie-sim]"


def test_env_readers(monkeypatch):
    monkeypatch.delenv(sp.SIM_ENABLED_ENV, raising=False)
    assert sp.sim_enabled() is False
    for truthy in ("1", "true", "TRUE", " yes ", "On"):
        monkeypatch.setenv(sp.SIM_ENABLED_ENV, truthy)
        assert sp.sim_enabled() is True
    for falsy in ("0", "false", "maybe", ""):
        monkeypatch.setenv(sp.SIM_ENABLED_ENV, falsy)
        assert sp.sim_enabled() is False

    monkeypatch.delenv(sp.FLOCI_ENDPOINT_ENV, raising=False)
    assert sp.default_endpoint() == sp.DEFAULT_FLOCI_ENDPOINT
    monkeypatch.setenv(sp.FLOCI_ENDPOINT_ENV, "  http://emu.internal:4566/  ")
    assert sp.default_endpoint() == "http://emu.internal:4566"


# ---------------------------------------------------------------------------
# 7) policy resolution is best effort and FAILS CLOSED
# ---------------------------------------------------------------------------


def _install_fake_db(monkeypatch, row):
    class FakeAdapter:
        async def get_generation_job(self, job_id):
            if isinstance(row, Exception):
                raise row
            return row

    stub = SimpleNamespace(db_provider=SimpleNamespace(adapter=FakeAdapter()))
    monkeypatch.setitem(sys.modules, "db.db_provider", stub)


def test_resolve_policy_fail_closed(monkeypatch):
    _install_fake_db(monkeypatch, RuntimeError("database unreachable"))
    monkeypatch.delenv(sp.SIM_ENABLED_ENV, raising=False)
    policy = _run(sp.resolve_policy("sess-vfy32"))
    assert policy.sim_target == "none"
    assert policy.sim_profile_id is None
    assert policy.sim_enabled is False
    assert policy.floci_endpoint == sp.DEFAULT_FLOCI_ENDPOINT

    # Missing row behaves identically.
    _install_fake_db(monkeypatch, None)
    assert _run(sp.resolve_policy("sess-vfy32")).sim_target == "none"


def test_resolve_policy_happy_path(monkeypatch):
    _install_fake_db(
        monkeypatch, {"sim_target": "floci", "sim_profile_id": "transform"}
    )
    monkeypatch.setenv(sp.SIM_ENABLED_ENV, "true")
    monkeypatch.setenv(sp.FLOCI_ENDPOINT_ENV, "http://emu:4566/")
    policy = _run(sp.resolve_policy("sess-vfy32"))
    assert policy.sim_target == "floci"
    assert policy.sim_profile_id == "transform"
    assert policy.sim_enabled is True
    assert policy.floci_endpoint == "http://emu:4566"


# ---------------------------------------------------------------------------
# 8) determinism
# ---------------------------------------------------------------------------


def test_transform_determinism(tmp_path):
    left = _copied_ws(tmp_path, "det-left")
    right = _copied_ws(tmp_path, "det-right")

    rep_left = sp.transform_stack(str(left), endpoint=EP)
    rep_right = sp.transform_stack(str(right), endpoint=EP)

    assert (left / sp.PROVIDER_OVERRIDES_FILENAME).read_bytes() == (
        right / sp.PROVIDER_OVERRIDES_FILENAME
    ).read_bytes()
    assert (left / "main.tf").read_bytes() == (right / "main.tf").read_bytes()
    rep_left.pop("created_at_utc")
    rep_right.pop("created_at_utc")
    assert rep_left == rep_right
    assert (left / sp.SIM_REPORT_FILENAME).read_text(encoding="utf-8").endswith("\n")

    # Re-running over an ALREADY transformed workspace converges byte-for-byte:
    # the generated overrides file and the annotated main.tf must not drift.
    overrides_once = (left / sp.PROVIDER_OVERRIDES_FILENAME).read_bytes()
    main_once = (left / "main.tf").read_bytes()
    sp.transform_stack(str(left), endpoint=EP)
    assert (left / sp.PROVIDER_OVERRIDES_FILENAME).read_bytes() == overrides_once
    assert (left / "main.tf").read_bytes() == main_once


def test_transform_is_idempotent_for_unsupported_stacks(tmp_path):
    ws = _seed(tmp_path, FIXTURE_B, "fb-idempotent")
    sp.transform_stack(str(ws), endpoint=EP)
    first_main = (ws / "main.tf").read_text(encoding="utf-8")
    first_over = (ws / sp.PROVIDER_OVERRIDES_FILENAME).read_text(encoding="utf-8")
    sp.transform_stack(str(ws), endpoint=EP)
    assert (ws / "main.tf").read_text(encoding="utf-8") == first_main
    # Region stays eu-west-1 even though the provider block is now commented out.
    assert (ws / sp.PROVIDER_OVERRIDES_FILENAME).read_text(encoding="utf-8") == first_over
    assert 'region                      = "eu-west-1"' in first_over


# ---------------------------------------------------------------------------
# 9) no real-cloud credential material in this module
# ---------------------------------------------------------------------------


def test_no_real_cloud_credentials():
    source = (TESTS_DIR.parent / "services" / "sim_profiles.py").read_text(encoding="utf-8")

    assert "AKIA" not in source
    assert re.search(r"AKIA[0-9A-Z]{16}", source) is None
    assert not re.search(r"(?i)(aws_secret_access_key|secret_access_key)\s*=", source)
    upper = source.upper()
    assert "AWS_SECRET_ACCESS_KEY" not in upper
    assert "AWS_ACCESS_KEY_ID" not in upper
    # The module reads exactly TWO environment variables, both simulation plumbing.
    env_reads = set(
        re.findall(r"os\.environ\.get\(\s*[\"\']([A-Z0-9_]+)[\"\']", source)
    )
    assert env_reads <= {sp.SIM_ENABLED_ENV, sp.FLOCI_ENDPOINT_ENV}
    # The only credential VALUES handed to the AWS provider are the Floci dummy pair.
    cred_values = set(
        re.findall(r'(?:access_key|secret_key)\s*=\s*"([^"]*)"', source)
    )
    assert cred_values <= {"test"}
    assert cred_values == {"test"}


# ---------------------------------------------------------------------------
# 10) block-scanner edge cases
# ---------------------------------------------------------------------------


def test_scanner_edge_cases():
    snippet = (
        '# resource "aws_s3_bucket" "decoy" {\n'
        'resource "aws_s3_bucket" "real" {\n'
        '  bucket = "prefix{name}suffix"\n'
        "  versioning {\n"
        "    enabled = true\n"
        "  }\n"
        '  tags = { Env = "prod" }  # comment with an unmatched {\n'
        "}\n"
        "\n"
        'provider "aws"\n'
        "{\n"
        '  region = "eu-central-1"\n'
        "}\n"
    )
    blocks = sp._scan_hcl_blocks(snippet)
    kinds = [(b["kind"], b["type"], b["name"]) for b in blocks]
    assert kinds == [("resource", "aws_s3_bucket", "real"), ("provider", "aws", "")]

    res = blocks[0]
    assert res["start_line"] == 1
    assert res["end_line"] == 7  # nested block + string braces did not derail it
    assert res["lines"][0].startswith('resource "aws_s3_bucket" "real"')
    assert res["lines"][-1] == "}"

    prov = blocks[1]
    assert prov["start_line"] == 9  # opening brace on the FOLLOWING line
    assert prov["end_line"] == 12
    assert prov["subtype"] is None

    # Aliased providers keep their alias in `subtype` and are never rewritten.
    aliased = sp._scan_hcl_blocks('provider "aws" "west" {\n  region = "x"\n}\n')
    assert aliased[0]["subtype"] == "west"
    assert sp._needs_rewrite(aliased[0]) is False
    assert sp._needs_rewrite(blocks[1]) is True
    assert sp._needs_rewrite(res) is False


def test_scanner_handles_block_comments_and_escapes():
    snippet = (
        "/* resource \"aws_s3_bucket\" \"hidden\" {\n"
        "   still a comment }\n"
        "*/\n"
        'resource "aws_s3_bucket" "shown" {\n'
        '  key = "quote\\"inside"\n'
        "  policy = \"{\\\"Version\\\":\\\"2012-10-17\\\"}\"\n"
        "}\n"
    )
    blocks = sp._scan_hcl_blocks(snippet)
    assert [(b["kind"], b["name"], b["start_line"], b["end_line"]) for b in blocks] == [
        ("resource", "shown", 3, 6)
    ]


# ---------------------------------------------------------------------------
# 11) template packs
# ---------------------------------------------------------------------------


def test_materialize_template(tmp_path):
    ws = tmp_path / "templated"
    assert sp.materialize_template("s3-dynamodb-sqs", str(ws), endpoint=EP) is True

    main_tf = (ws / "main.tf").read_text(encoding="utf-8")
    for fragment in (
        'resource "aws_s3_bucket"',
        'resource "aws_dynamodb_table"',
        'resource "aws_sqs_queue"',
        'billing_mode = "PAY_PER_REQUEST"',
        'hash_key     = "id"',
        'default = "iacgenie-demo"',
        '${var.name_prefix}',
        f'= "{EP}"',
    ):
        assert fragment in main_tf, fragment
    assert "{ep}" not in main_tf

    # The starter pack analyses as fully supported and transforms without skips.
    analysis = sp.analyze_stack(str(ws))
    assert analysis.skipped == []
    assert len(analysis.kept) == 3
    report = sp.transform_stack(str(ws), endpoint=EP)
    assert report["resources_skipped"] == []

    assert sp.materialize_template("no-such-pack", str(tmp_path / "nope")) is False
    assert not (tmp_path / "nope" / "main.tf").exists()
