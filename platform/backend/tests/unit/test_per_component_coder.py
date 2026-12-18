# SPDX-License-Identifier: MPL-2.0
"""Card P1.1 — per-component coder invocations + tool-specific prompt packs.

Covers (plan §Test plan):
  1. Legacy characterization / golden — flat string AND flat dict specs take
     the historical single-invocation path with byte-identical prompts and
     flat, unnamespaced writes.
  2. Per-component dispatch — composite specs run one invocation per
     component; files land namespaced (tofu/, cm/<id>/) with language labels.
  3. Extension guards — the HCL salvage/dedup passes are .tf-only; other
     files pass through byte-for-byte.
  4. Failure propagation — RuntimeError naming the failing component + tool.
  5. Namespace safety — traversal component ids sanitized; unsafe model
     filenames skipped.
  6. Join points — _workspace_has_tofu_code / _looks_like_workspace accept
     tofu/ layouts; _build_repair_prompt uses coder_spec_text.

Style copied from tests/unit/test_diagram_coder_wiring.py (scripted HTTP
client + _make_direct_executor). Offline discipline: no network, DB or broker.
"""

import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # platform/backend

SID = "sess-p11"
PROMPT = "Provision a VPC with Terraform"

HCL_BODY = 'FILE: main.tf\nresource "null_resource" "a" {}\n'
YAML_BODY = (
    "FILE: site.yml\n"
    "- hosts: web\n"
    "  tasks:\n"
    "    - name: install nginx\n"
    "      ansible.builtin.package:\n"
        "        name: nginx\n"
)


class _ScriptedCompletion:
    def __init__(self, content: str) -> None:
        self._content = content

    def raise_for_status(self) -> None:
        return None

    def json(self) -> Dict[str, Any]:
        return {
            "choices": [
                {"finish_reason": "stop", "message": {"content": self._content}}
            ]
        }


class _ScriptedHttpClient:
    """Captures every POST; answers from a scripted queue of bodies/errors."""

    calls: List[Dict[str, Any]] = []
    queue: List[Any] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.client_kwargs = kwargs

    async def __aenter__(self) -> "_ScriptedHttpClient":
        return self

    async def __aexit__(self, *exc_info: Any) -> bool:
        return False

    async def post(
        self,
        url: str,
        json: Any = None,
        headers: Any = None,
        timeout: Any = None,
    ):
        type(self).calls.append({"url": url, "payload": json})
        item = type(self).queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return _ScriptedCompletion(item)


def _run(tmp_path, monkeypatch, context: Dict[str, Any], responses: List[Any]):
    import httpx

    import celery_worker

    _ScriptedHttpClient.calls.clear()
    _ScriptedHttpClient.queue = list(responses)
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(httpx, "AsyncClient", _ScriptedHttpClient)

    async def _inject_tools(self: Any, agent_type: Any) -> Dict[str, Any]:
        return {"llm_tool": {"endpoint": "http://fake.test/v1"}}

    base_context: Dict[str, Any] = {"prompt": PROMPT, "model_config": {}}
    base_context.update(context)
    with patch("modules.agent_executor.main.AgentExecutor", MagicMock()), patch(
        "modules.agent_executor.tool_injector.ToolInjector.inject_tools",
        _inject_tools,
    ):
        executor = celery_worker._make_direct_executor()
        return asyncio.run(
            executor.run_agent_task(
                agent_type="coder", session_id=SID, build_id=SID, context=base_context
            )
        )


def _system_message(call: Dict[str, Any]) -> str:
    return call["payload"]["messages"][0]["content"]


def _user_message(call: Dict[str, Any]) -> str:
    return call["payload"]["messages"][1]["content"]


COMPOSITE_SPEC = {
    "provider": "aws",
    "components": [
        {
            "id": "infra",
            "tool": "opentofu",
            "resources": [{"type": "aws_vpc", "name": "main"}],
        },
        {
            "id": "webcfg",
            "tool": "ansible",
            "intent": "install & enable nginx",
            "targets": {"from_component": "infra"},
        },
    ],
}


# ============================================================================
# 1. Legacy characterization / golden
# ============================================================================


class TestLegacyCharacterization:
    def test_string_spec_single_call_flat_bytes(self, tmp_path, monkeypatch) -> None:
        from services.coder_prompt_packs import OPENTOFU_SYSTEM_PROMPT

        outcome = _run(
            tmp_path,
            monkeypatch,
            {"refined_spec": "VPC + subnet"},
            [HCL_BODY],
        )
        assert len(_ScriptedHttpClient.calls) == 1
        call = _ScriptedHttpClient.calls[0]
        assert _system_message(call) == OPENTOFU_SYSTEM_PROMPT
        assert _user_message(call) == (
            f"Original Request: {PROMPT}\n\nRefined Specification:\nVPC + subnet"
        )
        ws = tmp_path / SID
        assert (ws / "main.tf").is_file()
        assert not (ws / "tofu").exists()
        names = [f["name"] for f in outcome["result"]["files"]]
        assert names == ["main.tf"]

    def test_flat_dict_spec_user_prompt_is_json_dumps_identity(
        self, tmp_path, monkeypatch
    ) -> None:
        spec = {"provider": "aws", "resources": [{"type": "aws_vpc", "name": "main"}]}
        _run(tmp_path, monkeypatch, {"refined_spec": spec}, [HCL_BODY])
        call = _ScriptedHttpClient.calls[0]
        expected_user = (
            f"Original Request: {PROMPT}\n\n"
            f"Refined Specification:\n{json.dumps(spec, indent=2)}"
        )
        assert _user_message(call) == expected_user

    def test_legacy_diagram_section_appended(self, tmp_path, monkeypatch) -> None:
        from services.diagram_context import render_coder_diagram_section

        _run(
            tmp_path,
            monkeypatch,
            {"refined_spec": "VPC", "approved_diagram": "DIAG-BLOCK-MARKER"},
            [HCL_BODY],
        )
        call = _ScriptedHttpClient.calls[0]
        assert _user_message(call) == (
            f"Original Request: {PROMPT}\n\nRefined Specification:\nVPC"
            + render_coder_diagram_section("DIAG-BLOCK-MARKER")
        )

    def test_single_opentofu_component_spec_stays_legacy(
        self, tmp_path, monkeypatch
    ) -> None:
        spec = {
            "components": [
                {
                    "id": "infra",
                    "tool": "opentofu",
                    "resources": [{"type": "aws_vpc", "name": "main"}],
                }
            ]
        }
        outcome = _run(tmp_path, monkeypatch, {"refined_spec": spec}, [HCL_BODY])
        assert len(_ScriptedHttpClient.calls) == 1
        names = [f["name"] for f in outcome["result"]["files"]]
        assert names == ["main.tf"]  # flat, unnamespaced

    def test_repair_context_forces_legacy_path(self, tmp_path, monkeypatch) -> None:
        from services.coder_prompt_packs import OPENTOFU_SYSTEM_PROMPT

        outcome = _run(
            tmp_path,
            monkeypatch,
            {"refined_spec": COMPOSITE_SPEC, "repair": True},
            [HCL_BODY],
        )
        assert len(_ScriptedHttpClient.calls) == 1
        assert _system_message(_ScriptedHttpClient.calls[0]) == OPENTOFU_SYSTEM_PROMPT
        user = _user_message(_ScriptedHttpClient.calls[0])
        assert "components" not in user
        assert "webcfg" not in user
        names = [f["name"] for f in outcome["result"]["files"]]
        assert names == ["main.tf"]


# ============================================================================
# 2. Per-component dispatch
# ============================================================================


class TestCompositeDispatch:
    def test_two_components_two_calls_namespaced(
        self, tmp_path, monkeypatch
    ) -> None:
        from services.coder_prompt_packs import (
            ANSIBLE_SYSTEM_PROMPT,
            OPENTOFU_SYSTEM_PROMPT,
        )

        outcome = _run(
            tmp_path,
            monkeypatch,
            {"refined_spec": COMPOSITE_SPEC},
            [HCL_BODY, YAML_BODY],
        )
        calls = _ScriptedHttpClient.calls
        assert len(calls) == 2
        assert _system_message(calls[0]) == OPENTOFU_SYSTEM_PROMPT
        assert _system_message(calls[1]) == ANSIBLE_SYSTEM_PROMPT
        # Component intent/targets ride in the CM invocation's user prompt.
        user1 = _user_message(calls[1])
        assert '"id": "webcfg"' in user1
        assert "install & enable nginx" in user1
        assert "Component Specification:" in user1
        # Files land namespaced on disk.
        ws = tmp_path / SID
        assert (ws / "tofu" / "main.tf").is_file()
        assert (ws / "cm" / "webcfg" / "site.yml").is_file()
        assert not (ws / "main.tf").exists()
        # Result names + language labels.
        files = outcome["result"]["files"]
        by_name = {f["name"]: f for f in files}
        assert set(by_name) == {"tofu/main.tf", "cm/webcfg/site.yml"}
        assert by_name["tofu/main.tf"]["language"] == "hcl"
        assert by_name["cm/webcfg/site.yml"]["language"] == "yaml"

    def test_single_cm_component_one_ansible_invocation(
        self, tmp_path, monkeypatch
    ) -> None:
        from services.coder_prompt_packs import ANSIBLE_SYSTEM_PROMPT

        spec = {
            "components": [
                {"id": "webcfg", "tool": "ansible", "intent": "install nginx"}
            ]
        }
        outcome = _run(tmp_path, monkeypatch, {"refined_spec": spec}, [YAML_BODY])
        assert len(_ScriptedHttpClient.calls) == 1
        assert _system_message(_ScriptedHttpClient.calls[0]) == ANSIBLE_SYSTEM_PROMPT
        names = [f["name"] for f in outcome["result"]["files"]]
        assert names == ["cm/webcfg/site.yml"]
        assert (tmp_path / SID / "cm" / "webcfg" / "site.yml").is_file()


# ============================================================================
# 3. Failure propagation
# ============================================================================


def test_second_component_failure_raises_runtime_error_naming_component(
    tmp_path, monkeypatch
) -> None:
    boom = RuntimeError("stream died mid-playbook")
    with pytest.raises(RuntimeError) as excinfo:
        _run(
            tmp_path,
            monkeypatch,
            {"refined_spec": COMPOSITE_SPEC},
            [HCL_BODY, boom],
        )
    message = str(excinfo.value)
    assert "webcfg" in message
    assert "ansible" in message


# ============================================================================
# 4. Namespace safety
# ============================================================================


def test_unsafe_model_filename_skipped_no_traversal(tmp_path, monkeypatch) -> None:
    body = (
        "FILE: ../../escape.tf\nevil = true\n\n"
        "FILE: site.yml\n- hosts: web\n"
    )
    spec = {"components": [{"id": "webcfg", "tool": "ansible", "intent": "cfg"}]}
    outcome = _run(tmp_path, monkeypatch, {"refined_spec": spec}, [body])
    names = [f["name"] for f in outcome["result"]["files"]]
    assert names == ["cm/webcfg/site.yml"]
    assert not (tmp_path.parent / "escape.tf").exists()
    assert not (tmp_path / "escape.tf").exists()


def test_traversal_component_id_sanitized(tmp_path, monkeypatch) -> None:
    spec = {"components": [{"id": "../evil", "tool": "chef", "intent": "cfg"}]}
    outcome = _run(tmp_path, monkeypatch, {"refined_spec": spec}, [YAML_BODY])
    names = [f["name"] for f in outcome["result"]["files"]]
    assert names == ["cm/_evil/site.yml"]
    ws = tmp_path / SID
    assert (ws / "cm" / "_evil" / "site.yml").is_file()


# ============================================================================
# 5. Extension guards (direct function-level)
# ============================================================================


class TestExtensionGuards:
    def test_complete_unbalanced_hcl_tf_only(self) -> None:
        import celery_worker

        tf = {"name": "main.tf", "content": 'resource "a" "b" {\n'}
        yml = {"name": "site.yml", "content": "- hosts: web\n  tasks: [\n"}
        out = celery_worker._complete_unbalanced_hcl([yml, tf])
        by_name = {f["name"]: f for f in out}
        # .yml byte-identical passthrough (unbalanced brackets stay).
        assert by_name["site.yml"]["content"] == "- hosts: web\n  tasks: [\n"
        # .tf still salvaged.
        assert by_name["main.tf"]["content"].rstrip().endswith("}")

    def test_strip_llm_backend_block_non_tf_untouched(self) -> None:
        import celery_worker

        finfo = {"name": "notes.yml", "content": 'backend "s3" { bucket = "x" }\n'}
        assert celery_worker._strip_llm_backend_block(finfo) is finfo
        tf = {"name": "backend.tf", 'content': 'terraform {\n  backend "local" {}\n}\n'}
        out = celery_worker._strip_llm_backend_block(tf)
        assert "backend" not in out["content"]

    def test_consolidate_hcl_files_mixed_stream(self) -> None:
        import celery_worker

        dup_a = 'locals {\n  common_tags = {\n    env = "prod"\n  }\n}\n\nresource "null_resource" "a" {}\n'
        dup_b = 'locals {\n  common_tags = {\n    env = "prod"\n  }\n}\n\nresource "null_resource" "b" {}\n'
        yml = (
            "- hosts: web\n"
            "  tasks:\n"
            "    - name: duplicate block\n      x: 1\n"
            "- hosts: db\n"
            "  tasks:\n"
            "    - name: duplicate block\n      x: 1\n"
        )
        files = [
            {"name": "a.tf", "content": dup_a},
            {"name": "site.yml", "content": yml},
            {"name": "b.tf", "content": dup_b},
        ]
        out = celery_worker._consolidate_hcl_files(files)
        names = [f["name"] for f in out]
        # Order preserved: consolidated .tf stream spliced at first .tf slot,
        # non-HCL file stays in place.
        assert names == ["a.tf", "site.yml", "b.tf"]
        by_name = {f["name"]: f for f in out}
        # .tf dedup unchanged: only ONE locals block survives across both files.
        joined = by_name["a.tf"]["content"] + by_name["b.tf"]["content"]
        assert joined.count("locals {") == 1
        assert 'resource "null_resource" "a"' in by_name["a.tf"]["content"]
        assert 'resource "null_resource" "b"' in by_name["b.tf"]["content"]
        # .yml byte-identical (no trailing-newline normalization, no scanning).
        assert by_name["site.yml"]["content"] == yml

    def test_consolidate_hcl_all_tf_matches_pre_guard_semantics(self) -> None:
        import celery_worker

        files = [
            {"name": "a.tf", "content": 'locals {\n  x = 1\n}\n'},
            {"name": "b.tf", "content": 'locals {\n  x = 1\n}\n'},
        ]
        out = celery_worker._consolidate_hcl_files(files)
        assert [f["name"] for f in out] == ["a.tf"]


# ============================================================================
# 6. Join points
# ============================================================================


class TestWorkspaceHasTofuCode:
    def test_root_only_true(self, tmp_path) -> None:
        import celery_worker

        (tmp_path / "main.tf").write_text("")
        assert celery_worker._workspace_has_tofu_code(str(tmp_path)) is True

    def test_tofu_dir_only_true(self, tmp_path) -> None:
        import celery_worker

        (tmp_path / "tofu").mkdir()
        (tmp_path / "tofu" / "main.tf").write_text("")
        assert celery_worker._workspace_has_tofu_code(str(tmp_path)) is True

    def test_cm_only_false(self, tmp_path) -> None:
        import celery_worker

        (tmp_path / "cm" / "webcfg").mkdir(parents=True)
        (tmp_path / "cm" / "webcfg" / "site.yml").write_text("")
        assert celery_worker._workspace_has_tofu_code(str(tmp_path)) is False

    def test_empty_and_missing_false(self, tmp_path) -> None:
        import celery_worker

        empty = tmp_path / "empty"
        empty.mkdir()
        assert celery_worker._workspace_has_tofu_code(str(empty)) is False
        assert celery_worker._workspace_has_tofu_code(str(tmp_path / "nope")) is False


class TestLooksLikeWorkspace:
    def test_root_only_true(self, tmp_path) -> None:
        from services.drift.scheduler import _looks_like_workspace

        (tmp_path / "main.tf").write_text("")
        assert _looks_like_workspace(tmp_path) is True

    def test_tofu_dir_true(self, tmp_path) -> None:
        from services.drift.scheduler import _looks_like_workspace

        (tmp_path / "tofu").mkdir()
        (tmp_path / "tofu" / "main.tf").write_text("")
        assert _looks_like_workspace(tmp_path) is True

    def test_cm_only_false(self, tmp_path) -> None:
        from services.drift.scheduler import _looks_like_workspace

        (tmp_path / "cm" / "webcfg").mkdir(parents=True)
        (tmp_path / "cm" / "webcfg" / "site.yml").write_text("")
        assert _looks_like_workspace(tmp_path) is False


class TestBuildRepairPrompt:
    def _prompt(self, tmp_path, spec) -> str:
        from modules.workflow_engine.orchestrator import _build_repair_prompt

        state = {"metadata": {"refined_spec": spec}}
        req = {"stage": "plan", "stderr_tail": "boom", "diagnostics": []}
        return _build_repair_prompt(state, req, str(tmp_path))

    def test_flat_dict_spec_golden_json_dumps(self, tmp_path) -> None:
        spec = {"provider": "aws", "resources": [{"type": "aws_vpc", "name": "main"}]}
        prompt = self._prompt(tmp_path, spec)
        assert json.dumps(spec, indent=2) in prompt

    def test_string_spec_passthrough(self, tmp_path) -> None:
        prompt = self._prompt(tmp_path, "VPC + subnet")
        assert "VPC + subnet" in prompt

    def test_composite_spec_excludes_components(self, tmp_path) -> None:
        prompt = self._prompt(tmp_path, COMPOSITE_SPEC)
        assert "components" not in prompt
        assert "webcfg" not in prompt
        assert "ansible" not in prompt
        # Legacy projection survived: the opentofu resources still project.
        assert "aws_vpc" in prompt


# ============================================================================
# 7. Card P3.1 — named-outputs prompt gating on composite dispatch
# ============================================================================


SELECTOR_SPEC = {
    "provider": "aws",
    "components": [
        {"id": "infra", "tool": "opentofu",
         "resources": [{"type": "aws_instance", "name": "web"}]},
        {"id": "webcfg", "tool": "ansible", "intent": "install & enable nginx",
         "targets": {"from_component": "infra", "selector": "aws_instance.web"}},
    ],
}


class TestNamedOutputsGating:
    def test_selector_present_opentofu_pack_carries_rule(
        self, tmp_path, monkeypatch
    ) -> None:
        from services.coder_prompt_packs import (
            ANSIBLE_SYSTEM_PROMPT,
            NAMED_OUTPUTS_CONVENTION_RULE,
            OPENTOFU_SYSTEM_PROMPT,
        )

        _run(tmp_path, monkeypatch, {"refined_spec": SELECTOR_SPEC},
             [HCL_BODY, YAML_BODY])
        calls = _ScriptedHttpClient.calls
        assert len(calls) == 2
        # OpenTofu invocation carries the additive rule...
        assert _system_message(calls[0]) == (
            OPENTOFU_SYSTEM_PROMPT + "\n\n" + NAMED_OUTPUTS_CONVENTION_RULE
        )
        # ...CM invocations stay byte-identical to their base packs.
        assert _system_message(calls[1]) == ANSIBLE_SYSTEM_PROMPT

    def test_no_selector_all_packs_byte_identical(self, tmp_path, monkeypatch) -> None:
        from services.coder_prompt_packs import (
            ANSIBLE_SYSTEM_PROMPT,
            OPENTOFU_SYSTEM_PROMPT,
        )

        # COMPOSITE_SPEC's webcfg component declares targets WITHOUT selector.
        _run(tmp_path, monkeypatch, {"refined_spec": COMPOSITE_SPEC},
             [HCL_BODY, YAML_BODY])
        calls = _ScriptedHttpClient.calls
        assert len(calls) == 2
        assert _system_message(calls[0]) == OPENTOFU_SYSTEM_PROMPT
        assert _system_message(calls[1]) == ANSIBLE_SYSTEM_PROMPT

    def test_blank_selector_does_not_trigger_rule(self, tmp_path, monkeypatch) -> None:
        from services.coder_prompt_packs import OPENTOFU_SYSTEM_PROMPT

        spec = {
            "components": [
                {"id": "infra", "tool": "opentofu",
                 "resources": [{"type": "aws_instance", "name": "web"}]},
                {"id": "webcfg", "tool": "ansible", "intent": "cfg",
                 "targets": {"selector": "   "}},
            ]
        }
        _run(tmp_path, monkeypatch, {"refined_spec": spec}, [HCL_BODY, YAML_BODY])
        calls = _ScriptedHttpClient.calls
        assert _system_message(calls[0]) == OPENTOFU_SYSTEM_PROMPT
