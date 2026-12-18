# SPDX-License-Identifier: MPL-2.0
"""Card P1.1 — tool-specific coder prompt packs: golden pin, dispatcher,
CM-pack smoke checks, namespace/sanitize helpers and the user-prompt builder.

Pure unit tests: no network, no DB, no filesystem beyond tmp_path.
"""

import json
from pathlib import Path
import sys
from typing import Any, Dict
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # platform/backend

from services.coder_prompt_packs import (
    ANSIBLE_SYSTEM_PROMPT,
    CHEF_SYSTEM_PROMPT,
    LANGUAGE_BY_EXT,
    OPENTOFU_SYSTEM_PROMPT,
    PUPPET_SYSTEM_PROMPT,
    SYSTEM_PROMPTS_BY_TOOL,
    build_component_user_prompt,
    component_namespace,
    get_system_prompt,
    is_hcl_filename,
    sanitize_relative_filename,
)


# ============================================================================
# Golden pin — OPENTOFU_SYSTEM_PROMPT must stay VERBATIM (never reword).
# The block below is a frozen copy of the historical inline literal from
# celery_worker._direct_run_agent_task (pre-P1.1 HEAD 1078299).
# ============================================================================

GOLDEN_OPENTOFU_SYSTEM_PROMPT = (
    "You are an expert Infrastructure as Code (IaC) engineer. "
    "Generate fully functional code based on the provided specification. "
    "IMPORTANT: You MUST format your response exactly like this for every "
    "file you generate:\n\n"
    "FILE: <filename>\n<file contents>\n\n"
    "If you do not prefix each file with 'FILE: <filename>\\n', the system "
    "will fail to parse your output. "
    "ABSOLUTE RULE: output ONLY the FILE: blocks and their exact contents. "
    "NO commentary, NO explanations, NO usage instructions, NO markdown "
    "headings or bullet lists outside the file contents — any trailing "
    "prose after the last file breaks 'tofu fmt' and the whole pipeline.\n\n"
    "OPENTOFU CORRECTNESS RULES (violations fail 'tofu validate'):\n"
    "1. NEVER put inline `ingress { ... }` or `egress { ... }` blocks inside "
    "`aws_security_group` resources. Mutual inline references between two "
    "security groups create a dependency CYCLE that tofu rejects. Instead, "
    "declare each rule as a SEPARATE `aws_vpc_security_group_ingress_rule` / "
    "`aws_vpc_security_group_egress_rule` resource referencing the group by id. "
    "Define every security group ONCE — never re-declare the same group in two files.\n"
    "2. Every resource/data/variable/output/local name must be GLOBALLY UNIQUE "
    "across all files — never define the same block twice under different files.\n"
    "3. Do NOT emit a `backend \"...\" { }` block or a second `terraform { }` "
    "block with backend config — the platform injects state-backend wiring itself.\n"
    "4. Reference other resources only via their full address "
    "(e.g. `aws_vpc.main.id`); avoid forward references that form cycles.\n"
    "5. EVERY `variable` block MUST declare a sensible `default` value — "
    "the pipeline runs `tofu plan -input=false`, so a required variable "
    "without a default fails the plan stage ('No value for required "
    "variable'). Use realistic defaults (e.g. domain = \"shop.example.com\", "
    "environment = \"production\"); keep truly secret values as variables "
    "with `sensitive = true` and a placeholder default.\n"
    "6. CloudFront Origin Access Control (`aws_cloudfront_origin_access_control`) "
    "supports ONLY origin_type in [\"s3\", \"mediastore\", \"mediapackagev2\", "
    "\"lambda\"] — NEVER \"custom\", and never use OAC with an ALB origin "
    "(ALB origins use plain `origin_config` with a custom header instead).\n"
    "7. Never invent WAF arguments: `aws_wafv2_web_acl` rule statements have "
    "NO `evaluate_firewall_rule` argument; use only documented arguments for "
    "the AWS provider version you target.\n"
    "8. `default_tags { ... }` belongs INSIDE the `provider \"aws\" { ... }` "
    "block — NEVER inside `terraform { ... }` (OpenTofu rejects it there with "
    "'Unsupported block type').\n"
    "9. Only use arguments that exist in the AWS provider schema. Known "
    "hallucinations to AVOID: `aws_sqs_queue` has NO "
    "`receive_message_wait_time_seconds` argument; do not invent other "
    "arguments — if unsure, omit them."
)


def test_opentofu_prompt_is_verbatim_golden() -> None:
    assert OPENTOFU_SYSTEM_PROMPT == GOLDEN_OPENTOFU_SYSTEM_PROMPT


def test_dispatcher_maps_all_four_tools() -> None:
    assert set(SYSTEM_PROMPTS_BY_TOOL) == {"opentofu", "ansible", "chef", "puppet"}
    assert get_system_prompt("opentofu") is OPENTOFU_SYSTEM_PROMPT
    assert get_system_prompt("ansible") is ANSIBLE_SYSTEM_PROMPT
    assert get_system_prompt("chef") is CHEF_SYSTEM_PROMPT
    assert get_system_prompt("puppet") is PUPPET_SYSTEM_PROMPT


def test_dispatcher_raises_on_unknown_tool() -> None:
    with pytest.raises(ValueError):
        get_system_prompt("terraform")
    with pytest.raises(ValueError):
        get_system_prompt(None)



# ============================================================================
# CM pack smoke checks
# ============================================================================

_SECRETS_RULE_FRAGMENTS = (
    "NEVER embed literal credentials",
    "secret_ref",
    "CM_SECRET",
)


@pytest.mark.parametrize(
    "pack", [ANSIBLE_SYSTEM_PROMPT, CHEF_SYSTEM_PROMPT, PUPPET_SYSTEM_PROMPT]
)
def test_every_cm_pack_carries_file_contract_and_secrets_rule(pack: str) -> None:
    # Shared FILE:-block framing (same contract as the OpenTofu pack).
    assert "FILE: <filename>" in pack
    assert "NO commentary" in pack
    assert "ABSOLUTE RULE: output ONLY the FILE: blocks" in pack
    # Mandatory secrets-forbidden rule.
    for fragment in _SECRETS_RULE_FRAGMENTS:
        assert fragment in pack


def test_ansible_pack_smoke() -> None:
    p = ANSIBLE_SYSTEM_PROMPT
    assert "FQCN" in p
    assert "ansible.builtin." in p
    assert "become: true" in p
    assert "template" in p
    assert "notify" in p and "handler" in p
    # shell:/command: forbidden for package installs.
    assert "NEVER use `shell:` or `command:` for package installs" in p
    assert "site.yml" in p
    assert "hardcode IPs" in p


def test_chef_pack_smoke() -> None:
    p = CHEF_SYSTEM_PROMPT
    assert "cookbook" in p.lower()
    assert "cookbooks/<name>/metadata.rb" in p
    assert "recipes/default.rb" in p
    assert "why-run" in p
    assert "not_if" in p and "unless" in p


def test_puppet_pack_smoke() -> None:
    p = PUPPET_SYSTEM_PROMPT
    assert "manifests/site.pp" in p
    assert "modules/<name>/manifests/init.pp" in p
    assert "noop" in p
    assert "ensure" in p
    assert "refreshonly" in p


# ============================================================================
# Pure helpers
# ============================================================================


def test_is_hcl_filename() -> None:
    assert is_hcl_filename("main.tf")
    assert is_hcl_filename("TOFU.MAIN.TF")
    assert is_hcl_filename("roles/web/tasks/main.yml") is False
    assert is_hcl_filename("recipe.rb") is False
    assert is_hcl_filename("") is False
    assert is_hcl_filename(None) is False


def test_language_by_ext() -> None:
    assert LANGUAGE_BY_EXT[".tf"] == "hcl"
    assert LANGUAGE_BY_EXT[".yml"] == "yaml"
    assert LANGUAGE_BY_EXT[".rb"] == "ruby"
    assert LANGUAGE_BY_EXT[".pp"] == "puppet"


class TestSanitizeRelativeFilename:
    def test_plain_names_pass_through(self) -> None:
        assert sanitize_relative_filename("main.tf") == "main.tf"
        assert sanitize_relative_filename("roles/web/tasks/main.yml") == "roles/web/tasks/main.yml"

    def test_strips_leading_dotslash_and_backticks(self) -> None:
        assert sanitize_relative_filename("./a/b.tf") == "a/b.tf"
        assert sanitize_relative_filename("`main.tf`") == "main.tf"

    def test_rejects_traversal_and_absolute(self) -> None:
        assert sanitize_relative_filename("../x.tf") is None
        assert sanitize_relative_filename("a/../b.tf") is None
        assert sanitize_relative_filename("/etc/passwd") is None
        assert sanitize_relative_filename("..") is None
        assert sanitize_relative_filename(".") is None

    def test_rejects_junk(self) -> None:
        assert sanitize_relative_filename("") is None
        assert sanitize_relative_filename(None) is None
        assert sanitize_relative_filename(42) is None


class TestComponentNamespace:
    def test_opentofu_shares_tofu_namespace(self) -> None:
        assert component_namespace({"tool": "opentofu"}) == "tofu"

    def test_cm_components_get_cm_prefix(self) -> None:
        assert component_namespace({"tool": "ansible", "id": "webcfg"}) == "cm/webcfg"

    def test_unsafe_ids_sanitized_no_traversal(self) -> None:
        ns = component_namespace({"tool": "ansible", "id": "../evil"})
        assert ".." not in ns.split("/")[-1]
        assert ns == "cm/_evil"
        assert component_namespace({"tool": "chef", "id": "a/b"}) == "cm/a_b"
        assert component_namespace({"tool": "puppet", "id": "."}) == "cm/component"
        assert component_namespace({"tool": "puppet", "id": ".."}) == "cm/component"
        assert component_namespace({"tool": "puppet", "id": ""}) == "cm/component"

    def test_collision_counter_suffix(self) -> None:
        seen: Dict[str, int] = {}
        comp = {"tool": "ansible", "id": "webcfg"}
        assert component_namespace(comp, seen) == "cm/webcfg"
        assert component_namespace(comp, seen) == "cm/webcfg_2"
        assert component_namespace(comp, seen) == "cm/webcfg_3"


class TestBuildComponentUserPrompt:
    def test_contains_request_and_component_json(self) -> None:
        comp = {"id": "webcfg", "tool": "ansible", "intent": "install nginx"}
        prompt = build_component_user_prompt("Ship it", comp)
        assert prompt.startswith("Original Request: Ship it\n\n")
        assert "Component Specification:\n" in prompt
        assert json.dumps(comp, indent=2) in prompt

    def test_diagram_section_appended(self) -> None:
        from services.diagram_context import render_coder_diagram_section

        comp = {"id": "infra", "tool": "opentofu"}
        base = build_component_user_prompt("R", comp)
        with_diagram = build_component_user_prompt("R", comp, "DIAG-BLOCK")
        assert with_diagram == base + render_coder_diagram_section("DIAG-BLOCK")
        assert "DIAG-BLOCK" in with_diagram


# ============================================================================
# Card P3.1 — additive named-outputs flag (golden pin stays UNMODIFIED above)
# ============================================================================


def test_named_outputs_rule_constant_content() -> None:
    from services.coder_prompt_packs import NAMED_OUTPUTS_CONVENTION_RULE

    rule = NAMED_OUTPUTS_CONVENTION_RULE
    assert rule.startswith("NAMED OUTPUTS CONTRACT")
    assert "web_public_ips" in rule and "instance_ids" in rule
    assert "cm_inventory" in rule


def test_require_named_outputs_appends_rule_to_opentofu_only() -> None:
    from services.coder_prompt_packs import NAMED_OUTPUTS_CONVENTION_RULE

    rule = NAMED_OUTPUTS_CONVENTION_RULE
    packed = get_system_prompt("opentofu", require_named_outputs=True)
    assert packed == OPENTOFU_SYSTEM_PROMPT + "\n\n" + rule
    assert packed.count(rule) == 1  # appended exactly once
    # Default path returns the SAME object — identity golden pin stays green.
    assert get_system_prompt("opentofu") is OPENTOFU_SYSTEM_PROMPT
    assert get_system_prompt("opentofu", require_named_outputs=False) is OPENTOFU_SYSTEM_PROMPT


@pytest.mark.parametrize(
    "tool,base",
    [
        ("ansible", ANSIBLE_SYSTEM_PROMPT),
        ("chef", CHEF_SYSTEM_PROMPT),
        ("puppet", PUPPET_SYSTEM_PROMPT),
    ],
)
def test_cm_tools_ignore_named_outputs_flag(tool: str, base: str) -> None:
    assert get_system_prompt(tool, require_named_outputs=True) is base


def test_unknown_tool_still_raises_with_flag() -> None:
    with pytest.raises(ValueError):
        get_system_prompt("terraform", require_named_outputs=True)
    with pytest.raises(ValueError):
        get_system_prompt(None, require_named_outputs=True)
