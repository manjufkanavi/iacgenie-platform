# SPDX-License-Identifier: MPL-2.0
"""F6.7 static-analysis lint tests — PURE, deterministic, no I/O whatsoever.

The lint runs at the WORST moment in the wizard (after infrastructure has been
imported into project state), so its whole value is that it is boring: same
input in, byte-identical output out. These tests therefore assert on exact
strings rather than "contains", because a lint that shifts whitespace by one
character is a lint that produces spurious diffs in a customer's repository.

Doubling strategy: NONE. :mod:`services.import_lint` touches no adapter, no
filesystem, no clock and no network, which is precisely why it earns its own
unit-test file.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_import_lint.py -q
"""

import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services import import_lint as lint  # noqa: E402


PLAIN_IMPORT = '''resource "aws_s3_bucket" "site" {
  bucket = "iac-site"
}

import {
  to = aws_s3_bucket.site
  id = "iac-site"
}
'''

LABELLED_IMPORT = '''import "aws_s3_bucket" "site" {
  provider = aws.west
}
'''

FOR_EACH_IMPORT = '''import {
  for_each = toset(["a", "b"])
  to       = aws_iam_role.web
  id       = "web"
  provider = aws
}
'''

POLICY_RESOURCE = '''resource "aws_iam_role_policy" "pol" {
  name   = "pol"
  policy = "{\\"Version\\": \\"2012-10-17\\", \\"Statement\\": []}"
}
'''


# ---------------------------------------------------------------------------
# find_top_level_blocks
# ---------------------------------------------------------------------------


def test_find_blocks_reports_headers_labels_and_offsets():
    blocks = lint.find_top_level_blocks(POLICY_RESOURCE, "resource")
    assert len(blocks) == 1
    block = blocks[0]
    assert block["keyword"] == "resource"
    assert block["labels"] == ["aws_iam_role_policy", "pol"]
    assert block["header"] == 'resource "aws_iam_role_policy" "pol"'
    # offsets slice the ORIGINAL text back out intact
    assert POLICY_RESOURCE[block["start"] : block["end"]] == POLICY_RESOURCE.rstrip("\n")
    assert "bucket" not in POLICY_RESOURCE[block["body_start"] : block["body_end"]]


def test_find_blocks_handles_labelled_and_bare_forms():
    labelled = lint.find_top_level_blocks(LABELLED_IMPORT, "import")
    assert [b["labels"] for b in labelled] == [["aws_s3_bucket", "site"]]
    bare = lint.find_top_level_blocks(FOR_EACH_IMPORT, "import")
    assert len(bare) == 1 and bare[0]["labels"] == []


def test_nested_blocks_are_never_top_level():
    source = '''module "edge" {
  source = "./edge"

  resource "aws_s3_bucket" "inner" {
    bucket = "nope"
  }
}
'''
    assert lint.find_top_level_blocks(source, "resource") == []
    assert [b["header"] for b in lint.find_top_level_blocks(source, "module")] == ['module "edge"']


def test_word_boundary_prevents_prefix_collisions():
    """``resources {`` is not a ``resource`` block, and ``imported = 1`` is not one."""
    source = '''resources {
  x = 1
}

imported = 1

resource "aws_s3_bucket" "ok" {
  bucket = "yes"
}
'''
    assert [b["header"] for b in lint.find_top_level_blocks(source, "resource")] == [
        'resource "aws_s3_bucket" "ok"'
    ]


# ---------------------------------------------------------------------------
# Scanner opacity: strings, comments, heredocs
# ---------------------------------------------------------------------------


def test_braces_inside_strings_do_not_disturb_nesting():
    source = POLICY_RESOURCE + "\nimport {\n  to = aws_iam_role_policy.pol\n}\n"
    cleaned, removed, addresses = lint.strip_import_blocks(source)
    assert removed == 1
    assert addresses == ["aws_iam_role_policy.pol"]
    # the policy string survived byte-for-byte (escapes and all)
    assert '\\"Version\\": \\"2012-10-17\\"' in cleaned
    assert "policy =" in cleaned
    assert lint.check_guards(cleaned) == [
        {"address": "aws_iam_role_policy.pol", "prevent_destroy": False, "ignore_changes": False}
    ]


def test_braces_inside_comments_do_not_disturb_nesting():
    source = '''/* resource "ghost" "x" { */
# } resource "phantom" "y" {
resource "aws_s3_bucket" "real" {
  bucket = "real"  # trailing } brace
}
'''
    assert [b["header"] for b in lint.find_top_level_blocks(source, "resource")] == [
        'resource "aws_s3_bucket" "real"'
    ]
    guarded, injected = lint.inject_guards(source)
    assert injected == 1
    assert "ghost" in guarded and "phantom" in guarded  # comments untouched


def test_heredoc_contents_are_opaque():
    source = '''locals {
  script = <<-EOT
    #!/bin/bash
    if [ "${X}" ]; then echo "}"; fi
  EOT
}

resource "aws_lb_listener" "web" {
  port = 443
}
'''
    assert [b["header"] for b in lint.find_top_level_blocks(source, "resource")] == [
        'resource "aws_lb_listener" "web"'
    ]
    guarded, injected = lint.inject_guards(source)
    assert injected == 1
    assert 'echo "}"; fi' in guarded  # heredoc body preserved verbatim


# ---------------------------------------------------------------------------
# strip_import_blocks
# ---------------------------------------------------------------------------


def test_strip_plain_block_leaves_surroundings_byte_identical():
    cleaned, removed, addresses = lint.strip_import_blocks(PLAIN_IMPORT)
    assert (removed, addresses) == (1, ["aws_s3_bucket.site"])
    assert cleaned == PLAIN_IMPORT.split("\nimport {")[0].rstrip("\n") + "\n"


def test_strip_labelled_and_for_each_blocks_extract_addresses():
    _, removed_a, addr_a = lint.strip_import_blocks(LABELLED_IMPORT)
    _, removed_b, addr_b = lint.strip_import_blocks(FOR_EACH_IMPORT)
    assert (removed_a, addr_a) == (1, ["aws_s3_bucket.site"])
    assert (removed_b, addr_b) == (1, ["aws_iam_role.web"])


def test_strip_deletes_a_file_that_held_nothing_else():
    cleaned, removed, _ = lint.strip_import_blocks(FOR_EACH_IMPORT)
    assert removed == 1
    assert not cleaned.strip()


def test_strip_keeps_quoted_addresses_verbatim():
    source = 'import {\n  to = "aws_s3_bucket.weird\\\\"" \n  id = "x"\n}\n'
    _, removed, addresses = lint.strip_import_blocks(source)
    assert removed == 1
    assert len(addresses) == 1


def test_strip_collapses_the_blank_lines_it_leaves():
    source = 'a = 1\n\nimport {\n  to = aws_x.y\n}\n\nb = 2\n'
    cleaned, removed, _ = lint.strip_import_blocks(source)
    assert removed == 1
    assert cleaned == "a = 1\n\nb = 2\n"


def test_strip_is_idempotent():
    source = PLAIN_IMPORT + "\n" + FOR_EACH_IMPORT
    once, removed_once, _ = lint.strip_import_blocks(source)
    twice, removed_twice, _ = lint.strip_import_blocks(once)
    assert twice == once
    assert removed_twice == 0


def test_strip_touches_nothing_when_there_are_no_import_blocks():
    assert lint.strip_import_blocks(POLICY_RESOURCE) == (POLICY_RESOURCE, 0, [])


def test_strip_empty_input():
    assert lint.strip_import_blocks("") == ("", 0, [])


# ---------------------------------------------------------------------------
# inject_guards
# ---------------------------------------------------------------------------


EXPECTED_GUARD = '''  # IaCGenie F6.4 — adoption guards default ON; relax progressively after the baseline converges (F6.7).
  lifecycle {
    prevent_destroy = true
    ignore_changes  = all
  }
'''


def test_inject_adds_the_guard_block_above_the_closing_brace():
    guarded, injected = lint.inject_guards(PLAIN_IMPORT)
    assert injected == 1
    assert EXPECTED_GUARD in guarded
    assert guarded.index(EXPECTED_GUARD) < guarded.index("}\n")
    assert 'bucket = "iac-site"' in guarded


def test_inject_matches_the_body_indentation():
    source = '''resource "aws_s3_bucket" "deep" {
    bucket = "four-spaces"
}
'''
    guarded, injected = lint.inject_guards(source)
    assert injected == 1
    assert "    lifecycle {" in guarded
    assert "      prevent_destroy = true" in guarded


def test_inject_skips_a_resource_that_already_declares_lifecycle():
    source = '''resource "aws_iam_role" "web" {
  name = "web"
  lifecycle {
    create_before_destroy = true
  }
}
'''
    guarded, injected = lint.inject_guards(source)
    assert injected == 0
    assert guarded == source


def test_inject_handles_several_resources_and_is_idempotent():
    source = POLICY_RESOURCE + "\n" + PLAIN_IMPORT
    once, first = lint.inject_guards(source)
    twice, second = lint.inject_guards(once)
    assert first == 2
    assert second == 0
    assert twice == once


def test_inject_emits_the_documenting_comment_once_per_block():
    source = 'resource "a" "one" {\n}\nresource "b" "two" {\n}\n'
    guarded, injected = lint.inject_guards(source)
    assert injected == 2
    assert guarded.count(lint.ADOPTION_GUARD_COMMENT) == 2


def test_inject_empty_input():
    assert lint.inject_guards("") == ("", 0)


# ---------------------------------------------------------------------------
# check_guards
# ---------------------------------------------------------------------------


def test_check_guards_flags_a_resource_with_no_guards():
    verdicts = lint.check_guards(PLAIN_IMPORT)
    assert verdicts == [
        {"address": "aws_s3_bucket.site", "prevent_destroy": False, "ignore_changes": False}
    ]


def test_check_guards_accepts_an_injected_resource():
    guarded, _ = lint.inject_guards(PLAIN_IMPORT)
    assert lint.check_guards(guarded) == [
        {"address": "aws_s3_bucket.site", "prevent_destroy": True, "ignore_changes": True}
    ]


def test_check_guards_detects_a_half_written_lifecycle():
    source = '''resource "aws_s3_bucket" "half" {
  lifecycle {
    prevent_destroy = false
    ignore_changes  = []
  }
}
'''
    verdicts = lint.check_guards(source)
    assert verdicts == [
        {"address": "aws_s3_bucket.half", "prevent_destroy": False, "ignore_changes": False}
    ]


def test_check_guards_accepts_a_list_valued_ignore_changes():
    source = '''resource "aws_instance" "web" {
  lifecycle {
    ignore_changes = [tags, ami]
  }
}
'''
    assert lint.check_guards(source) == [
        {"address": "aws_instance.web", "prevent_destroy": False, "ignore_changes": True}
    ]


def test_check_guards_reports_every_resource_in_order():
    source = POLICY_RESOURCE + "\n" + PLAIN_IMPORT
    guarded, _ = lint.inject_guards(source)
    addresses = [verdict["address"] for verdict in lint.check_guards(guarded)]
    assert addresses == ["aws_iam_role_policy.pol", "aws_s3_bucket.site"]
    assert all(v["prevent_destroy"] and v["ignore_changes"] for v in lint.check_guards(guarded))


def test_check_guards_empty_input():
    assert lint.check_guards("") == []


# ---------------------------------------------------------------------------
# Interop with the F6.3 renderer (the two halves must speak the same dialect)
# ---------------------------------------------------------------------------


def test_strips_what_render_import_blocks_emits():
    """The generator's OWN output must strip cleanly, addresses included."""
    from services import import_generate as gen

    items = [
        {"service": "ec2", "resource_type": "aws_instance", "cloud_id": "i-0abc", "name": "web"},
        {"service": "s3", "resource_type": "aws_s3_bucket", "cloud_id": 'my"bucket'},
        {"service": "iam", "resource_type": "aws_iam_role", "cloud_id": "role-web"},
    ]
    text = gen.render_import_blocks(items)
    cleaned, removed, addresses = lint.strip_import_blocks(text)

    assert removed == 3
    assert addresses == [
        "aws_instance.imp_i-0abc",
        "aws_iam_role.imp_role-web",
        "aws_s3_bucket.imp_my_bucket",
    ]
    assert "import {" not in cleaned
    # the generator's explanatory header survives (it is not an import block)
    assert "IaCGenie F6.3" in cleaned


def test_guards_on_generator_output_are_a_no_op_until_resources_appear():
    """Skeleton + import blocks hold no resources; generated config does."""
    from services import import_generate as gen

    skeleton = gen.render_providers_tf("us-east-1")
    assert lint.inject_guards(skeleton) == (skeleton, 0)
    assert lint.check_guards(skeleton) == []

    with_resources = skeleton + '\n' + 'resource "aws_s3_bucket" "b" {\n  bucket = "x"\n}\n'
    guarded, injected = lint.inject_guards(with_resources)
    assert injected == 1
    assert lint.check_guards(guarded)[0]["prevent_destroy"] is True


# ---------------------------------------------------------------------------
# Exported policy constants
# ---------------------------------------------------------------------------


def test_guards_policy_is_locked_on_and_documents_itself():
    assert lint.GUARDS_POLICY == {"prevent_destroy": True, "ignore_changes": "all"}
    assert "F6.4" in lint.ADOPTION_GUARD_COMMENT
    assert lint.ADOPTION_GUARD_COMMENT.startswith("#")
