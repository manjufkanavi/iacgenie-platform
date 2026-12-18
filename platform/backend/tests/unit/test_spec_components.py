# SPDX-License-Identifier: MPL-2.0
"""Card P0.1 - composite spec schema (components[] decomposition) unit tests.

Covers the pure module services/spec_components.py plus the CLARIFY-side
contract edits it rides with (prompt guards + _validate_response).
Everything is in-process: no DB, no LLM, no broker.
"""

import json
import logging

import pytest

from agents.clarify_agent import CLARIFY_SYSTEM_PROMPT, ClarifyAgent
from services.spec_components import (
    CM_TOOLS,
    COMPONENT_TOOLS,
    coder_spec_text,
    has_cm_component,
    legacy_projection,
    normalize_spec,
)

RESOURCES = [
    {"type": "aws_vpc", "name": "main", "count": 1, "settings": {"cidr": "10.0.0.0/16"}}
]
LEGACY_SPEC = {
    "provider": "aws",
    "resources": RESOURCES,
    "tags": {"ManagedBy": "agentic-loop"},
}
COMPOSITE_SPEC = {
    "provider": "aws",
    "resources": RESOURCES,
    "tags": {"ManagedBy": "agentic-loop"},
    "architecture_pattern": "vpc-plus-instance",
    "outputs": [{"name": "instance_ip"}],
    "components": [
        {"id": "infra", "tool": "opentofu", "resources": RESOURCES},
        {
            "id": "webcfg",
            "tool": "ansible",
            "intent": "install & enable nginx serving /var/www/index.html",
            "targets": {"from_component": "infra", "selector": "aws_instance.web"},
        },
    ],
}


# ============================================================================
# normalize_spec - legacy flat wrapping
# ============================================================================


class TestLegacyNormalization:
    def test_legacy_flat_spec_wraps_into_infra_component(self):
        result = normalize_spec(LEGACY_SPEC)
        assert result["components"] == [
            {"id": "infra", "tool": "opentofu", "resources": RESOURCES}
        ]
        # zero-behavior-change guarantee: top-level projection untouched
        assert result["provider"] == "aws"
        assert result["resources"] == RESOURCES
        assert result["tags"] == {"ManagedBy": "agentic-loop"}

    def test_other_top_level_keys_preserved_verbatim(self):
        spec = dict(LEGACY_SPEC, architecture_pattern="ha", outputs=[{"name": "x"}])
        result = normalize_spec(spec)
        assert result["architecture_pattern"] == "ha"
        assert result["outputs"] == [{"name": "x"}]

    def test_idempotent(self):
        once = normalize_spec(LEGACY_SPEC)
        twice = normalize_spec(once)
        assert once == twice

    def test_input_not_mutated(self):
        original = dict(LEGACY_SPEC)
        normalize_spec(original)
        assert original == LEGACY_SPEC
        assert "components" not in original


# ============================================================================
# normalize_spec - composite canonicalization
# ============================================================================


class TestCompositeCanonicalization:
    def test_ids_defaulted_and_uniquified(self):
        spec = {
            "provider": "aws",
            "components": [
                {"tool": "opentofu", "resources": RESOURCES},
                {"tool": "ansible", "intent": "x"},
                {"id": "dup", "tool": "chef", "intent": "y"},
                {"id": "dup", "tool": "puppet", "intent": "z"},
            ],
        }
        result = normalize_spec(spec)
        ids = [c["id"] for c in result["components"]]
        assert len(ids) == len(set(ids))
        assert all(isinstance(i, str) and i for i in ids)

    def test_unknown_tool_dropped_with_warning(self, caplog):
        spec = {
            "provider": "aws",
            "components": [
                {"id": "infra", "tool": "opentofu", "resources": RESOURCES},
                {"id": "weird", "tool": "saltstack", "intent": "x"},
            ],
        }
        with caplog.at_level(logging.WARNING):
            result = normalize_spec(spec)
        assert [c["id"] for c in result["components"]] == ["infra"]
        assert "unsupported tool" in caplog.text

    def test_non_dict_component_dropped_without_crash(self):
        spec = {"provider": "aws", "components": ["junk", None, 42]}
        result = normalize_spec(spec)
        assert result["components"] == []

    def test_cm_component_keeps_intent_and_targets(self):
        result = normalize_spec(COMPOSITE_SPEC)
        cm = [c for c in result["components"] if c["tool"] in CM_TOOLS]
        assert len(cm) == 1
        assert cm[0]["intent"] == COMPOSITE_SPEC["components"][1]["intent"]
        assert cm[0]["targets"] == {"from_component": "infra", "selector": "aws_instance.web"}

    def test_projection_rebuilt_from_opentofu_component(self):
        spec = dict(COMPOSITE_SPEC)
        spec["resources"] = [{"type": "STALE", "name": "old"}]
        result = normalize_spec(spec)
        assert result["resources"] == RESOURCES  # from the opentofu component
        assert result["provider"] == "aws"

    def test_idempotent_on_composite(self):
        once = normalize_spec(COMPOSITE_SPEC)
        twice = normalize_spec(once)
        assert once == twice


# ============================================================================
# tolerance: None / string / junk never raise
# ============================================================================


class TestTolerance:
    @pytest.mark.parametrize("value", [None, "", "plain string spec", 42, 3.5, True, ["a"]])
    def test_non_dict_returned_unchanged(self, value):
        assert normalize_spec(value) is value or normalize_spec(value) == value
        assert legacy_projection(value) == value
        assert has_cm_component(value) == []

    def test_string_specs_pass_through_all_helpers(self):
        assert normalize_spec("VPC + 2 subnets") == "VPC + 2 subnets"
        assert coder_spec_text("VPC + 2 subnets") == "VPC + 2 subnets"

    def test_junk_dict_returns_unchanged_no_raise(self):
        junk = {"foo": "bar"}
        result = normalize_spec(junk)
        assert result == junk
        assert "components" not in result

    def test_empty_dict_unchanged(self):
        assert normalize_spec({}) == {}


# ============================================================================
# legacy_projection / coder_spec_text
# ============================================================================


class TestProjectionAndCoderText:
    def test_legacy_projection_identity_for_legacy(self):
        assert legacy_projection(LEGACY_SPEC) == LEGACY_SPEC

    def test_coder_spec_text_identity_for_legacy_string(self):
        assert coder_spec_text("VPC + 2 subnets") == "VPC + 2 subnets"

    def test_composite_projection_excludes_cm_and_is_valid_json(self):
        projected = legacy_projection(normalize_spec(COMPOSITE_SPEC))
        assert "components" not in projected
        blob = coder_spec_text(COMPOSITE_SPEC)
        parsed = json.loads(blob)
        assert "components" not in parsed
        assert parsed["resources"] == RESOURCES
        assert "nginx" not in blob  # CM content never leaks into HCL prompt text

    def test_coder_spec_text_legacy_dict_is_json_of_projection(self):
        assert json.loads(coder_spec_text(LEGACY_SPEC)) == LEGACY_SPEC


# ============================================================================
# has_cm_component
# ============================================================================


class TestHasCmComponent:
    def test_legacy_flat_has_no_cm(self):
        assert has_cm_component(LEGACY_SPEC) == []

    def test_legacy_normalized_has_no_cm(self):
        assert has_cm_component(normalize_spec(LEGACY_SPEC)) == []

    def test_composite_lists_cm_components(self):
        cms = has_cm_component(COMPOSITE_SPEC)
        assert len(cms) == 1
        assert cms[0]["id"] == "webcfg"
        assert cms[0]["tool"] == "ansible"

    @pytest.mark.parametrize("value", [None, "string spec", {}, {"components": "junk"}])
    def test_tolerant_empty(self, value):
        assert has_cm_component(value) == []


def test_component_tools_constants():
    assert COMPONENT_TOOLS == ("opentofu", "ansible", "chef", "puppet")
    assert set(CM_TOOLS) <= set(COMPONENT_TOOLS)


# ============================================================================
# CLARIFY prompt guards
# ============================================================================


class TestClarifyPromptGuards:
    def test_checklist_contains_cm_bullet(self):
        assert "Configuration Management (provision vs configure)" in CLARIFY_SYSTEM_PROMPT

    def test_one_question_cm_rule_present(self):
        assert "exactly ONE disambiguating question about configuration management" in (
            CLARIFY_SYSTEM_PROMPT
        )
        assert "NEVER silently drop it" in CLARIFY_SYSTEM_PROMPT

    def test_response_format_documents_components(self):
        assert '"components"' in CLARIFY_SYSTEM_PROMPT
        assert '"tool": "ansible"' in CLARIFY_SYSTEM_PROMPT

    async def test_force_final_spec_mentions_components_contract(self):
        agent = ClarifyAgent()
        captured = {}

        async def fake_llm(messages, config):
            captured["messages"] = messages
            return '{"is_complete": true}'

        agent._llm_chat = fake_llm
        await agent._force_final_spec(
            [{"role": "user", "content": "deploy ec2 and set up nginx"}],
            {"max_tokens": 8192},
        )
        final_prompt = captured["messages"][-1]["content"]
        assert "components" in final_prompt
        assert "ansible" in final_prompt


# ============================================================================
# _validate_response composite validation
# ============================================================================


def _complete(spec):
    return {"is_complete": True, "refined_spec": spec}


class TestValidateResponseComponents:
    def setup_method(self):
        self.agent = ClarifyAgent()

    def test_accepts_spec_without_components(self):
        assert self.agent._validate_response(_complete(dict(LEGACY_SPEC))) is None

    def test_accepts_valid_composite(self):
        assert self.agent._validate_response(_complete(COMPOSITE_SPEC)) is None

    def test_rejects_components_that_are_not_a_list(self):
        err = self.agent._validate_response(_complete({"components": "nope"}))
        assert isinstance(err, str) and "components" in err

    def test_rejects_bad_tool_value(self):
        spec = {"components": [{"id": "a", "tool": "terraform-ish"}]}
        err = self.agent._validate_response(_complete(spec))
        assert isinstance(err, str) and "unsupported tool" in err

    def test_rejects_component_without_id(self):
        spec = {"components": [{"tool": "ansible", "intent": "x"}]}
        err = self.agent._validate_response(_complete(spec))
        assert isinstance(err, str) and "'id'" in err

    def test_rejects_cm_component_without_intent_or_targets(self):
        spec = {"components": [{"id": "a", "tool": "ansible"}]}
        err = self.agent._validate_response(_complete(spec))
        assert isinstance(err, str) and "intent" in err

    def test_opentofu_component_needs_no_intent(self):
        spec = {"components": [{"id": "a", "tool": "opentofu", "resources": RESOURCES}]}
        assert self.agent._validate_response(_complete(spec)) is None


# ============================================================================
# component_plan_text - card P0.2 pure renderer
# ============================================================================


from services.spec_components import _PLAN_TRUNCATION_MARKER, component_plan_text


class TestComponentPlanText:
    def test_composite_lists_both_components(self):
        text = component_plan_text(COMPOSITE_SPEC)
        assert "### Component plan (provisioning + configuration)" in text
        # infra component: resource type.name summary line
        assert "- infra [opentofu]: aws_vpc.main" in text
        # CM component: intent line + targets line
        assert "- webcfg [ansible]: install & enable nginx serving /var/www/index.html" in text
        assert "targets: from_component=infra selector=aws_instance.web" in text
        assert "spans 2 components" in text

    @pytest.mark.parametrize(
        "spec",
        [None, 42, "VPC + 2 subnets", ["a"], LEGACY_SPEC, {"foo": 1}],
    )
    def test_non_composite_returns_empty(self, spec):
        assert component_plan_text(spec) == ""

    def test_components_not_a_list_returns_empty(self):
        assert component_plan_text({"components": "webcfg"}) == ""

    def test_all_junk_components_returns_empty(self):
        assert component_plan_text({"components": [None, "x", 7]}) == ""

    def test_oversized_intent_clamped(self):
        spec = {
            "components": [
                {"id": "infra", "tool": "opentofu", "resources": RESOURCES},
                {"id": "big", "tool": "chef", "intent": "x" * 5_000, "targets": {}},
            ]
        }
        text = component_plan_text(spec, max_intent_chars=240)
        assert "..." in text
        for line in text.splitlines():
            if line.startswith("- big [chef]:"):
                assert len(line) <= 240 + len("- big [chef]: ") + 1

    def test_many_components_capped_with_more_marker(self):
        comps = [{"id": f"c{i}", "tool": "ansible", "intent": f"i{i}"} for i in range(20)]
        text = component_plan_text({"components": comps}, max_components=8)
        assert "(+12 more)" in text
        assert "- c7 [ansible]" in text
        assert "- c8 [ansible]" not in text

    def test_hard_char_cap_truncates(self):
        comps = [{"id": f"c{i}", "tool": "puppet", "intent": "y" * 200} for i in range(8)]
        text = component_plan_text({"components": comps}, max_chars=300)
        assert len(text) <= 300 + len(_PLAN_TRUNCATION_MARKER) + 1
        assert _PLAN_TRUNCATION_MARKER in text

    def test_deterministic_and_idempotent(self):
        once = component_plan_text(COMPOSITE_SPEC)
        twice = component_plan_text(COMPOSITE_SPEC)
        assert once == twice
        # Re-rendering from the same spec never mutates input or drifts.
        assert component_plan_text(COMPOSITE_SPEC) == once

    def test_resource_junk_entries_skipped(self):
        spec = {
            "components": [
                {"id": "infra", "tool": "opentofu",
                 "resources": ["junk", None, {"name": "no_type"},
                             {"type": "aws_vpc", "name": "main"}]}
            ]
        }
        text = component_plan_text(spec)
        assert "aws_vpc.main" in text
