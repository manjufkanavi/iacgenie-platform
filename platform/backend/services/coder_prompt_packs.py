# SPDX-License-Identifier: MPL-2.0
"""Tool-specific coder prompt packs (card P1.1).

Pure module: no I/O, no celery, no DB. One SYSTEM prompt per component tool
plus the pure helpers the direct coder executor uses to dispatch per-component
invocations (namespaces, filename sanitisation, extension guards).

``OPENTOFU_SYSTEM_PROMPT`` is a VERBATIM extraction of the inline literal that
used to live in ``celery_worker._direct_run_agent_task`` — golden-pinned by
``tests/unit/test_coder_prompt_packs.py`` so the legacy prompt bytes can never
drift silently. Do not reword it.
"""

import json
import os
import re
from typing import Any, Optional

# ---------------------------------------------------------------------------
# OpenTofu pack — VERBATIM extraction of the historical inline literal.
# ---------------------------------------------------------------------------
OPENTOFU_SYSTEM_PROMPT = (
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


# ---------------------------------------------------------------------------
# Configuration-management packs (ansible / chef / puppet)
# ---------------------------------------------------------------------------

# Shared FILE:-block contract framing — identical wording to the OpenTofu
# pack's contract section so the parser behaves the same for every tool.
_FILE_BLOCK_CONTRACT = (
    "IMPORTANT: You MUST format your response exactly like this for every "
    "file you generate:\n\n"
    "FILE: <filename>\n<file contents>\n\n"
    "If you do not prefix each file with 'FILE: <filename>\\n', the system "
    "will fail to parse your output. "
    "ABSOLUTE RULE: output ONLY the FILE: blocks and their exact contents. "
    "NO commentary, NO explanations, NO usage instructions, NO markdown "
    "headings or bullet lists outside the file contents — any trailing "
    "prose after the last file breaks the whole pipeline.\n\n"
    "Filenames are BARE relative paths inside the component root "
    "(subdirectories allowed, e.g. roles/web/tasks/main.yml); never use "
    "absolute paths or '..' segments.\n\n"
)

# Mandatory rule for EVERY configuration-management pack: the platform
# resolves OpenBao pointers at converge time (cm_runner -> CM_SECRET env);
# literal credentials in generated content are forbidden.
_SECRETS_POINTERS_RULE = (
    "SECRETS STAY POINTERS: NEVER embed literal credentials, passwords, "
    "tokens or keys anywhere in the generated files. Secrets are referenced "
    "ONLY via `secret_ref` placeholders — emit "
    "`{{ secret_ref:<openbao-kv-path> }}` tokens (or read the `CM_SECRET` "
    "environment variable the platform injects at run time); the platform "
    "resolves the OpenBao secret_ref pointers at converge time.\n\n"
)

_ANSIBLE_RULES = (
    "ANSIBLE CORRECTNESS RULES:\n"
    "1. Use FQCN module names ONLY (`ansible.builtin.*`, `community.*`) — "
    "never short module names.\n"
    "2. Use `become: true` for any privileged operation (package installs, "
    "service management, config writes under /etc).\n"
    "3. Manage config files idempotently with the `template`/`copy` modules "
    "and signal restarts/reloads via the `notify` handler pattern — never "
    "rewrite config with ad-hoc shell one-liners.\n"
    "4. NEVER use `shell:` or `command:` for package installs — use the "
    "`package` / `apt` / `yum` / `dnf` modules instead.\n"
    "5. Provide an entry playbook named `site.yml` whose `hosts:` target "
    "uses the platform-rendered inventory groups (the platform renders "
    "hosts from tfstate outputs via cm_inventory) — NEVER hardcode IPs.\n\n"
)

_CHEF_RULES = (
    "CHEF CORRECTNESS RULES:\n"
    "1. Emit proper cookbook layout: `cookbooks/<name>/metadata.rb` plus "
    "`cookbooks/<name>/recipes/default.rb` (extra recipes/files/templates "
    "allowed).\n"
    "2. Prefer built-in Chef resources (package, service, file, template, "
    "directory, ...) over `execute`/`bash`; when those are unavoidable, "
    "guard them with `not_if`/`unless` so they stay idempotent.\n"
    "3. Keep everything why-run friendly: no side effects outside the Chef "
    "resource model (no bare script bodies with unguarded mutations).\n\n"
)

_PUPPET_RULES = (
    "PUPPET CORRECTNESS RULES:\n"
    "1. Emit manifest/module layout: `manifests/site.pp` declaring roles/"
    "profiles plus `modules/<name>/manifests/init.pp` classes as needed.\n"
    "2. Use idempotent `ensure`-style declared resources (package, service, "
    "file, ...) — the catalog must converge repeatedly without drift.\n"
    "3. Be noop-friendly: never use unconditional `exec` without "
    "`refreshonly` (or another idempotence guard).\n\n"
)

ANSIBLE_SYSTEM_PROMPT = (
    "You are an expert Ansible engineer writing configuration management "
    "code for infrastructure the platform has already provisioned. "
    "Generate fully functional Ansible content based on the provided "
    "component specification.\n\n"
    + _FILE_BLOCK_CONTRACT
    + _ANSIBLE_RULES
    + _SECRETS_POINTERS_RULE
)

CHEF_SYSTEM_PROMPT = (
    "You are an expert Chef engineer writing configuration management code "
    "for infrastructure the platform has already provisioned. "
    "Generate fully functional Chef cookbooks based on the provided "
    "component specification.\n\n"
    + _FILE_BLOCK_CONTRACT
    + _CHEF_RULES
    + _SECRETS_POINTERS_RULE
)

PUPPET_SYSTEM_PROMPT = (
    "You are an expert Puppet engineer writing configuration management "
    "code for infrastructure the platform has already provisioned. "
    "Generate fully functional Puppet manifests and modules based on the "
    "provided component specification.\n\n"
    + _FILE_BLOCK_CONTRACT
    + _PUPPET_RULES
    + _SECRETS_POINTERS_RULE
)

# ---------------------------------------------------------------------------
# Card P3.1 — named-outputs convention (ADDITIVE, golden pin preserved).
# OPENTOFU_SYSTEM_PROMPT bytes are frozen (verbatim golden test); this rule
# is appended ONLY via get_system_prompt(..., require_named_outputs=True) on
# composite dispatches whose spec carries ≥1 CM component with a selector.
# ---------------------------------------------------------------------------

NAMED_OUTPUTS_CONVENTION_RULE = (
    "NAMED OUTPUTS CONTRACT (configuration management targets present):\n"
    "This stack includes configuration-management components that target the "
    "infrastructure below. After apply, the platform builds its CM host "
    "inventory ONLY from this stack's OpenTofu `output` blocks (tfstate "
    "outputs -> cm_inventory). You MUST therefore export every targeted "
    "resource's addresses through named outputs:\n"
    "- Name outputs after what they publish, plural nouns: `web_public_ips`, "
    "`instance_ids`, `db_endpoints`.\n"
    "- Reference the targeted resource directly in the value, e.g.\n"
    "  `output \"web_public_ips\" { value = aws_instance.web[*].public_ip }`.\n"
    "- A targeted resource with no matching output FAILS the pipeline's "
    "contract gate before plan; the platform never invents addresses."
)


#: Single dispatcher table consumed by the direct coder executor.
SYSTEM_PROMPTS_BY_TOOL = {
    "opentofu": OPENTOFU_SYSTEM_PROMPT,
    "ansible": ANSIBLE_SYSTEM_PROMPT,
    "chef": CHEF_SYSTEM_PROMPT,
    "puppet": PUPPET_SYSTEM_PROMPT,
}

#: Language label per file extension for composite-mode file objects
#: (additive: _finalize / repair writer default to "hcl" when absent).
LANGUAGE_BY_EXT = {
    ".tf": "hcl",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".rb": "ruby",
    ".pp": "puppet",
    ".j2": "yaml",
}


def get_system_prompt(tool: str, *, require_named_outputs: bool = False) -> str:
    """Return the coder system prompt pack for ``tool``.

    Card P3.1: ``require_named_outputs=True`` appends
    :data:`NAMED_OUTPUTS_CONVENTION_RULE` to the OpenTofu pack ONLY (CM packs
    ignore the flag). The default path returns the SAME pack object — the
    golden identity/verbatim pins stay green and legacy prompts are
    byte-identical.

    Raises ``ValueError`` on unknown tools — the dispatcher must fail loud;
    ``normalize_spec`` already drops unknown tools upstream.
    """
    try:
        pack = SYSTEM_PROMPTS_BY_TOOL[tool]
    except (KeyError, TypeError):
        raise ValueError(f"unknown coder prompt-pack tool: {tool!r}") from None
    if require_named_outputs and tool == "opentofu":
        return pack + "\n\n" + NAMED_OUTPUTS_CONVENTION_RULE
    return pack


def build_component_user_prompt(
    original_request: str, component: dict, approved_diagram: Optional[str] = None
) -> str:
    """Assemble the per-component user prompt (composite mode only).

    Legacy single-invocation assembly stays byte-identical in celery_worker;
    this renderer is used ONLY for the per-component loop. The diagram
    section is appended to EVERY component invocation (topology context
    helps CM too; ``render_coder_diagram_section(None)`` returns "" so
    callers without a diagram are unaffected).
    """
    prompt = (
        f"Original Request: {original_request}\n\n"
        f"Component Specification:\n{json.dumps(component, indent=2)}"
    )
    # Lazy import (repo style) so light processes never drag the renderer in.
    from services.diagram_context import render_coder_diagram_section

    prompt += render_coder_diagram_section(approved_diagram)
    return prompt


def is_hcl_filename(name: Any) -> bool:
    """Extension-guard predicate: True only for ``*.tf`` filenames.

    Precedent: ``process_pool._sanitize_hcl_content`` gates its rewrite the
    same way. HCL salvage/dedup passes must never touch other file types.
    """
    return str(name).lower().endswith(".tf")


def sanitize_relative_filename(name: Any) -> Optional[str]:
    """Make a model-emitted filename safe to join under a namespace root.

    Strips leading ``./`` and backticks; rejects absolute paths and any
    ``..`` segment (returns ``None`` -> caller skips the file with a
    warning). Mirrors the repair writer's traversal rules
    (orchestrator.py: relative-only, no ``..`` parts).
    """
    if not isinstance(name, str):
        return None
    cleaned = name.strip().replace("`", "").strip()
    if not cleaned:
        return None
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.strip()
    if not cleaned:
        return None
    if os.path.isabs(cleaned) or cleaned.startswith("/") or cleaned.startswith("\\"):
        return None
    parts = [seg for seg in cleaned.split("/") if seg not in ("", ".")]
    if not parts or any(seg == ".." for seg in parts):
        return None
    return "/".join(parts)


#: Non-alphanumeric characters replaced in component ids before use as a
#: directory name (mirrors ``_UNSAFE_CHARS_RE`` intent; keeps ``.``/``-``/
#: ``_`` so ordinary ids survive untouched).
_UNSAFE_ID_CHARS_RE = re.compile(r"[^A-Za-z0-9_.\-]")


def component_namespace(component: dict, seen: Optional[dict] = None) -> str:
    """Workspace/MinIO namespace root for ``component``.

    * opentofu  -> ``"tofu"`` (all infra components share the namespace).
    * CM tools  -> ``"cm/<safe_id>"`` where ``safe_id`` replaces every
      character outside ``[A-Za-z0-9_.-]`` with ``_``; the traversal-only
      ids ``"."`` / ``"..``" fall back to ``"component"``.

    ``seen`` is an optional per-run counter dict (id -> uses): a repeated
    safe_id gets a ``_<n>`` uniqueness suffix (``webcfg``, ``webcfg_2``, ...).
    Pure otherwise — pass a fresh dict per coder run.
    """
    if not isinstance(component, dict):
        component = {}
    if component.get("tool") == "opentofu":
        return "tofu"
    comp_id = component.get("id")
    if not isinstance(comp_id, str) or not comp_id.strip():
        comp_id = "component"
    safe_id = _UNSAFE_ID_CHARS_RE.sub("_", comp_id.strip())
    if safe_id in (".", "..") or safe_id.strip(".") == "":
        safe_id = "component"
    else:
        # Traversal remnants ("../evil" -> ".._evil" after unsafe-char
        # substitution) must never survive into a path segment: collapse any
        # run of 2+ dots to "_" (then fold the resulting double underscore)
        # so no emitted segment contains "..".
        safe_id = re.sub(r"_{2,}", "_", re.sub(r"\.{2,}", "_", safe_id))
    if seen is not None:
        count = seen.get(safe_id, 0) + 1
        seen[safe_id] = count
        if count > 1:
            safe_id = f"{safe_id}_{count}"
    return f"cm/{safe_id}"
