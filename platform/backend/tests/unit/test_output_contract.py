# SPDX-License-Identifier: MPL-2.0
"""Card P3.1 — services.output_contract unit tests (sync-pure, offline).

Covers the plan §Test plan matrix: block scanner (strings/comments/heredocs/
unclosed blocks), discovery (root + tofu/, cm/ + .terraform excluded, cap),
the selector-resolution matrix (R1 expression / R2 name-token / suppressions),
check_output_contract verdicts, message hygiene against the orchestrator's
classifier patterns, and find_resource_file attribution/fallbacks.
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # platform/backend

import services.output_contract as oc
from services.output_contract import (
    MAX_TF_FILES,
    check_output_contract,
    discover_tf_files,
    extract_resource_refs,
    find_resource_file,
    parse_output_blocks,
    resolve_selector,
)

COMPS = [{"id": "webcfg", "tool": "ansible", "selector": "aws_instance.web"}]


# ---------------------------------------------------------------------------
# parse_output_blocks
# ---------------------------------------------------------------------------


def test_parse_simple_and_multiple():
    text = (
        'output "web_public_ips" {\n'
        "  value = aws_instance.web[*].public_ip\n"
        "}\n"
        'output "instance_ids" {\n'
        "  value = aws_instance.web[*].id\n"
        "}\n"
    )
    parsed = parse_output_blocks(text)
    assert [n for n, _ in parsed] == ["web_public_ips", "instance_ids"]
    assert "aws_instance.web[*].public_ip" in parsed[0][1]


def test_parse_nested_braces_in_map_value():
    text = (
        'output "tags_out" {\n'
        '  value = { a = { b = "c" } }\n'
        "}\n"
    )
    parsed = parse_output_blocks(text)
    assert len(parsed) == 1
    assert parsed[0][0] == "tags_out"
    assert '"b = "c""' not in parsed[0][1]
    assert 'b = "c"' in parsed[0][1]


def test_parse_braces_inside_quoted_strings():
    text = 'output "msg" {\n  value = "{ not a block }"\n}\n'
    parsed = parse_output_blocks(text)
    assert len(parsed) == 1 and parsed[0][0] == "msg"


def test_parse_fake_headers_in_comments_skipped():
    text = (
        '# output "fake1" { value = x }\n'
        '// output "fake2" { value = x }\n'
        '/* output "fake3" {\n     value = y\n} */\n'
        'output "real" { value = 1 }\n'
    )
    parsed = parse_output_blocks(text)
    assert [n for n, _ in parsed] == ["real"]


def test_parse_fake_header_inside_heredoc_skipped():
    text = (
        'locals {\n'
        '  script = <<EOT\n'
        'output "fake" {\n'
        '  value = nope\n'
        '}\n'
        'EOT\n'
        "}\n"
        'output "real" { value = 2 }\n'
    )
    parsed = parse_output_blocks(text)
    assert [n for n, _ in parsed] == ["real"]


def test_parse_indented_heredoc_terminator():
    text = (
        'locals {\n'
        '  script = <<-EOT\n'
        'output "fake" {\n'
        'EOT\n'
        '  }\n'
        "}\n"
        'output "after" { value = 3 }\n'
    )
    parsed = parse_output_blocks(text)
    assert [n for n, _ in parsed] == ["after"]


def test_parse_single_line_block():
    parsed = parse_output_blocks('output "ids" { value = aws_instance.web[*].id }\n')
    assert parsed == [("ids", " value = aws_instance.web[*].id ")]


def test_parse_unclosed_block_takes_body_to_eof():
    text = 'output "truncated" {\n  value = aws_instance.web.id\n'
    parsed = parse_output_blocks(text)
    assert len(parsed) == 1
    assert parsed[0][0] == "truncated"
    assert "aws_instance.web.id" in parsed[0][1]


# ---------------------------------------------------------------------------
# discover_tf_files
# ---------------------------------------------------------------------------


def test_discover_root_flat_layout(tmp_path):
    (tmp_path / "main.tf").write_text("resource \"null_resource\" \"a\" {}")
    (tmp_path / "vars.tf").write_text("variable \"x\" {}")
    files = discover_tf_files(tmp_path)
    assert sorted(f.name for f in files) == ["main.tf", "vars.tf"]


def test_discover_composite_tofu_nested(tmp_path):
    d = tmp_path / "tofu" / "modules"
    d.mkdir(parents=True)
    (tmp_path / "tofu" / "main.tf").write_text("")
    (d / "extra.tf").write_text("")
    (tmp_path / "not_top.tf").write_text("")  # root NON-top-level not walked... root is top-level only
    files = discover_tf_files(tmp_path)
    rels = sorted(str(f.relative_to(tmp_path)) for f in files)
    assert "tofu/main.tf" in rels
    assert "tofu/modules/extra.tf" in rels


def test_discover_excludes_cm_and_terraform(tmp_path):
    (tmp_path / "cm" / "webcfg").mkdir(parents=True)
    (tmp_path / "cm" / "webcfg" / "playbook.tf").write_text("")
    (tmp_path / ".terraform").mkdir()
    (tmp_path / ".terraform" / "hidden.tf").write_text("")
    (tmp_path / "tofu").mkdir()
    (tmp_path / "tofu" / "cm").mkdir()
    (tmp_path / "tofu" / "cm" / "x.tf").write_text("")
    (tmp_path / "tofu" / "ok.tf").write_text("")
    files = discover_tf_files(tmp_path)
    rels = [str(f.relative_to(tmp_path)) for f in files]
    assert rels == ["tofu/ok.tf"]


def test_discover_cap_enforced(tmp_path):
    d = tmp_path / "tofu"
    d.mkdir()
    for i in range(MAX_TF_FILES + 10):
        (d / f"f{i:03d}.tf").write_text("")
    files = discover_tf_files(tmp_path)
    assert len(files) == MAX_TF_FILES


def test_discover_missing_workspace_returns_empty(tmp_path):
    assert discover_tf_files(tmp_path / "nope") == []


# ---------------------------------------------------------------------------
# extract_resource_refs
# ---------------------------------------------------------------------------


def test_extract_refs_data_sources_skipped():
    body = "value = data.aws_ami.latest.id"
    assert extract_resource_refs(body) == []


def test_extract_refs_module_prefixed_address():
    body = "value = module.web.aws_instance.web[*].public_ip"
    assert ("aws_instance", "web") in extract_resource_refs(body)


def test_extract_refs_name_stops_at_boundary():
    body = "value = aws_instance.webserver.id"
    assert ("aws_instance", "webserver") in extract_resource_refs(body)
    assert ("aws_instance", "web") not in extract_resource_refs(body)


# ---------------------------------------------------------------------------
# Resolution matrix
# ---------------------------------------------------------------------------


def test_r1_exact_expression_match():
    outputs = {"web_public_ips": "value = aws_instance.web[*].public_ip"}
    res = resolve_selector("aws_instance.web", outputs)
    assert res.matched == ["web_public_ips"] and res.via == "expression"


def test_r1_indexed_and_member_access():
    outputs = {"a": "value = aws_instance.web[0].id",
               "b": "value = aws_instance.web.public_ip"}
    res = resolve_selector("aws_instance.web", outputs)
    assert sorted(res.matched) == ["a", "b"] and res.via == "expression"


def test_r1_bracket_suffix_selector_normalized():
    outputs = {"web_public_ips": "value = aws_instance.web[*].public_ip"}
    assert resolve_selector("aws_instance.web[0]", outputs).matched == ["web_public_ips"]
    assert resolve_selector('aws_instance.web["prod"]', outputs).matched == ["web_public_ips"]


def test_r1_module_prefixed_selector():
    outputs = {"web_public_ips": "value = aws_instance.web[*].public_ip"}
    res = resolve_selector("module.web.aws_instance.web", outputs)
    assert res.matched == ["web_public_ips"]


def test_r1_type_only_selector():
    outputs = {"anything": "value = aws_instance.web.id"}
    res = resolve_selector("aws_instance", outputs)
    assert res.matched == ["anything"] and res.via == "expression"


def test_no_match_prefix_hazard():
    outputs = {"webserver_ips": "value = aws_instance.webserver.id"}
    assert resolve_selector("aws_instance.web", outputs).matched == []


def test_no_match_cross_type_suppresses_r2():
    # name token 'web' coincides but the body exports a DIFFERENT type → R2 suppressed
    outputs = {"web_address": "value = aws_db_instance.web.address"}
    assert resolve_selector("aws_instance.web", outputs).matched == []


def test_no_match_opaque_body_nonmatching_name():
    outputs = {"instance_ids": "value = var.ids"}
    assert resolve_selector("aws_instance.web", outputs).matched == []


def test_data_refs_never_satisfy():
    outputs = {"ami": "value = data.aws_ami.latest.image_id"}
    assert resolve_selector("aws_ami.latest", outputs).matched == []


def test_r2_name_token_match():
    outputs = {"web_public_ips": "value = var.web_cidrs"}
    res = resolve_selector("aws_instance.web", outputs)
    assert res.matched == ["web_public_ips"] and res.via == "name-token"


def test_r2_token_equality_not_substring():
    outputs = {"webserver_ips": "value = var.x"}
    assert resolve_selector("aws_instance.web", outputs).matched == []


def test_r2_disabled_for_type_only():
    outputs = {"web_public_ips": "value = var.web_cidrs"}
    assert resolve_selector("aws_instance", outputs).matched == []


def test_name_only_selector_token_match():
    outputs = {"web_public_ips": "value = var.whatever"}
    res = resolve_selector("web", outputs)
    assert res.matched == ["web_public_ips"] and res.via == "name-token"


def test_r1_wins_over_r2_globally():
    outputs = {"direct": "value = aws_instance.web.id",
               "indirect": "value = var.web_cidrs"}
    res = resolve_selector("aws_instance.web", outputs)
    assert res.matched == ["direct"] and res.via == "expression"


def test_multiple_matches_all_recorded():
    outputs = {"one": "value = aws_instance.web.id",
               "two": "value = aws_instance.web.public_ip"}
    assert resolve_selector("aws_instance.web", outputs).matched == ["one", "two"]


def test_empty_selector_no_resolution():
    assert resolve_selector("", {"x": "value = 1"}).matched == []


# ---------------------------------------------------------------------------
# find_resource_file
# ---------------------------------------------------------------------------


def test_find_resource_file_declares_in_file():
    scanned = [("tofu/vars.tf", 'variable "x" {}'),
               ("tofu/main.tf", 'resource "aws_instance" "web" {\n  ami = "x"\n}')]
    assert find_resource_file("aws_instance", "web", scanned) == "tofu/main.tf"


def test_find_resource_file_missing_returns_none():
    scanned = [("tofu/main.tf", 'resource "aws_vpc" "main" {}')]
    assert find_resource_file("aws_instance", "web", scanned) is None


# ---------------------------------------------------------------------------
# check_output_contract
# ---------------------------------------------------------------------------


def _write_ws(tmp_path, files):
    for rel, content in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    return tmp_path


def test_check_pass_with_matching_output(tmp_path):
    ws = _write_ws(tmp_path, {
        "tofu/main.tf": 'resource "aws_instance" "web" { ami = "x" }',
        "tofu/outputs.tf": 'output "web_public_ips" {\n  value = aws_instance.web[*].public_ip\n}',
    })
    res = check_output_contract(ws, COMPS)
    assert res.verdict == "pass" and res.violations == []
    assert res.outputs_matched == {"webcfg": ["web_public_ips"]}
    rec = res.records()
    assert rec["ok"] is True and rec["files_scanned"] == 2


def test_check_fail_names_component_selector_and_available_outputs(tmp_path):
    ws = _write_ws(tmp_path, {
        "tofu/main.tf": 'resource "aws_instance" "web" { ami = "x" }',
        "tofu/other.tf": 'output "instance_ids" {\n  value = var.ids\n}',
    })
    res = check_output_contract(ws, COMPS)
    assert res.verdict == "fail"
    v = res.violations[0]
    assert "webcfg" in v.message
    assert "aws_instance.web" in v.message
    assert "instance_ids" in v.message  # available outputs are NAMED, never invented
    assert v.file == "tofu/main.tf"      # resource-declaration attribution
    assert "never invents addresses" in v.message
    # no fabricated output names beyond the available list
    assert "web_public_ips" not in v.message.split("Outputs found:")[1].split(". Add")[0]


def test_check_fail_zero_outputs_message(tmp_path):
    ws = _write_ws(tmp_path, {"tofu/main.tf": 'resource "aws_instance" "web" {}'})
    res = check_output_contract(ws, COMPS)
    assert res.verdict == "fail"
    assert "declares no output blocks" in res.violations[0].message
    assert res.violations[0].outputs_available == []
    assert res.violations[0].file == "tofu/main.tf"


def test_check_fail_zero_tf_files_fallback_file(tmp_path):
    ws = tmp_path / "empty"
    ws.mkdir()
    res = check_output_contract(ws, COMPS)
    assert res.verdict == "fail"
    assert "declares no output blocks" in res.violations[0].message
    assert res.violations[0].file is None


def test_check_error_on_missing_workspace(tmp_path):
    res = check_output_contract(tmp_path / "gone", COMPS)
    assert res.verdict == "error"
    assert res.warning and "inconclusive" in res.warning


def test_check_skip_on_empty_components(tmp_path):
    res = check_output_contract(tmp_path, [])
    assert res.verdict == "skip"
    res2 = check_output_contract(
        tmp_path, [{"id": "webcfg", "tool": "ansible", "selector": "  "}]
    )
    assert res2.verdict == "skip"


def test_check_duplicate_output_first_wins_warning(tmp_path):
    ws = _write_ws(tmp_path, {
        "tofu/a.tf": 'output "dup" { value = aws_instance.web.id }',
        "tofu/b.tf": 'output "dup" { value = "other" }',
    })
    res = check_output_contract(ws, COMPS)
    assert res.verdict == "pass"
    assert res.warning and "duplicate output name" in res.warning


# ---------------------------------------------------------------------------
# Message hygiene: fixed template ∩ classifier patterns == ∅
# ---------------------------------------------------------------------------


def test_violation_template_has_no_classifier_trigger_substrings():
    from modules.workflow_engine.orchestrator import (
        _HUMAN_PATTERNS,
        _RETRYABLE_PATTERNS,
    )

    msg = oc._violation_message("webcfg", "ansible", "aws_instance.web",
                                ["instance_ids"])
    low = msg.lower()
    collisions = [p for p in tuple(_RETRYABLE_PATTERNS) + tuple(_HUMAN_PATTERNS)
                  if p in low]
    assert collisions == []

    msg_empty = oc._violation_message("webcfg", "ansible", "aws_instance.web", [])
    low2 = msg_empty.lower()
    collisions2 = [p for p in tuple(_RETRYABLE_PATTERNS) + tuple(_HUMAN_PATTERNS)
                   if p in low2]
    assert collisions2 == []


@pytest.mark.parametrize("available", [["instance_ids"], []])
def test_diagnostic_shape(available):
    v = oc.ContractViolation(
        component_id="webcfg", tool="ansible", selector="aws_instance.web",
        outputs_available=list(available), file="tofu/main.tf",
        message=oc._violation_message("webcfg", "ansible", "aws_instance.web", available),
    )
    res = oc.ContractCheckResult(verdict="fail", violations=[v])
    diags = res.diagnostics()
    assert diags[0]["severity"] == "error"
    assert diags[0]["file"] == "tofu/main.tf"
    assert "webcfg" in diags[0]["message"]
