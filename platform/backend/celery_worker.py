# SPDX-License-Identifier: MPL-2.0
from celery import Celery
from celery.exceptions import Retry
from celery.schedules import crontab

import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import math
import time
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Mapping, Optional, Set, Tuple

from dotenv import load_dotenv

# Load environment variables

load_dotenv()

from llm.error_classification import classify_llm_error
from llm.model_config import normalize_db_model_config, resolve_fallback_base_url
from services.model_residency import check_model_residency
from services.coder_prompt_packs import (
    LANGUAGE_BY_EXT,
    OPENTOFU_SYSTEM_PROMPT,
    build_component_user_prompt,
    component_namespace,
    get_system_prompt,
    is_hcl_filename,
    sanitize_relative_filename,
)

# Container-loopback translation + Host-header shim for host-run inference
# servers (Splash/Ollama/vLLM). See utils/gateway_host.py for the full story.
from utils.gateway_host import effective_base_url, gateway_host_override

logger = logging.getLogger(__name__)

# Celery configuration

redis_url = os.getenv("REDIS_URL", "redis://localhost:6379/0")

celery_app = Celery("iacgenie", broker=redis_url, backend=redis_url)


# F2.1: remote OpenTofu state. Tasks AND the drift beat construct their own
# TofuRunner inside THIS process (see _get_drift_runner and the orchestrator),
# and this worker never boots the FastAPI app - so the state-backend hook has to
# be registered here too, or async stages would quietly stay on local state
# while API-driven stages moved to MinIO. Idempotent and non-fatal: a failure
# only means stages keep the pre-F2.1 behaviour.
try:
    from services.state_backend import install_runner_hook

    install_runner_hook()
except Exception:  # noqa: BLE001 - state wiring must never block a worker boot
    logger.warning("F2.1 state backend hook was not installed in the worker", exc_info=True)


# Effective minimum output budget for the inline CODER call. Configured
# values below this are raised (never lowered) so a stale model-config row
# cannot silently truncate multi-file generations. A full production
# e-commerce stack (VPC/subnets/NAT/ECS/ALB/RDS/Redis/S3/CloudFront/WAF/IAM/
# Secrets/SNS/Lambda/alarms/autoscaling across ~20 files) overruns 16k tokens
# and gets cut mid-block (finish_reason=length -> malformed HCL), so the floor
# is generous; the serving model has a large context window to absorb it.
CODER_MAX_TOKENS_FLOOR = 32768
_CODER_DEFAULT_MAX_TOKENS = 4000


# Same never-lower rule applied to the coder HTTP deadline. A stale
# model-config row carried timeout=120 live and aborted perfectly healthy
# multi-file generations with httpx.ReadTimeout, so the configured value is
# treated as a lower-bound candidate only: floored at CODER_TIMEOUT_FLOOR and
# clamped to CODER_TIMEOUT_CEILING.
CODER_TIMEOUT_FLOOR = 600.0
CODER_TIMEOUT_CEILING = 900.0
_CODER_DEFAULT_TIMEOUT = 300.0


def _remove_nested_default_tags(block_text: str) -> str:
    """Strip ``default_tags { ... }`` sub-blocks from a ``terraform {}`` body.

    ``default_tags`` is only valid inside ``provider "aws"``; the model keeps
    emitting it inside ``terraform { }`` and OpenTofu rejects the whole config
    ('Unsupported block type'). Removing it here salvages the stack (tags are
    cosmetic for the simulated apply); provider-level default_tags elsewhere
    are untouched.
    """
    import re as _re

    out = block_text
    for _ in range(5):
        m = _re.search(r"(?m)^(\s*)default_tags\s*\{", out)
        if not m:
            break
        i = out.find("{", m.start())
        depth = 0
        j = i
        n = len(out)
        while j < n:
            ch = out[j]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        # Extend to the end of the line containing the closing brace.
        eol = out.find("\n", j)
        end = n if eol == -1 else eol + 1
        out = out[: m.start()] + out[end:]
    return out


def _complete_unbalanced_hcl(files: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Salvage files whose HCL ended mid-block (model stopped early).

    A generated file can end with an unclosed ``resource``/``locals`` block
    when the model stops before finishing (NOT a token-cap truncation — the
    coder budget check stays silent in that case). ``tofu fmt`` then rejects
    the whole stack with 'Unclosed configuration block' and every repair round
    burns LLM calls on it. This pass counts brace depth per file (skipping
    strings, # and // comments, /* */ spans and heredocs) and appends exactly
    the missing closing braces. Files already balanced are returned untouched.
    """
    completed: List[Dict[str, Any]] = []
    for finfo in files:
        # P1.1 extension guard: only HCL gets brace salvage; non-.tf files
        # (ansible/chef/puppet output riding the same FILE: stream) pass
        # through byte-identical.
        if not is_hcl_filename(finfo.get("name")):
            completed.append(finfo)
            continue
        content = finfo.get("content") or ""
        depth = 0
        i = 0
        n = len(content)
        while i < n:
            ch = content[i]
            two = content[i : i + 2]
            if two == "//" or ch == "#":
                j = content.find("\n", i)
                i = n if j == -1 else j
                continue
            if two == "/*":
                j = content.find("*/", i + 2)
                i = n if j == -1 else j + 2
                continue
            if ch == '"':
                i += 1
                while i < n:
                    c2 = content[i]
                    if c2 == "\\":
                        i += 2
                        continue
                    if c2 == '"':
                        i += 1
                        break
                    i += 1
                continue
            if two == "<<":
                # Heredoc: skip to the terminator line (conservative).
                nl = content.find("\n", i)
                if nl == -1:
                    break
                marker = content[i + 2 : nl].strip().lstrip("-")
                j = content.find("\n" + marker, nl)
                i = n if j == -1 else j + len(marker) + 1
                continue
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
            i += 1
        if depth > 0:
            content = content.rstrip() + "\n" + ("}" * depth) + "\n"
            completed.append({**finfo, "content": content})
        else:
            completed.append(finfo)
    return completed


def _strip_llm_backend_block(finfo: Dict[str, Any]) -> Dict[str, Any]:
    """Remove any LLM-authored ``backend`` block from a generated file.

    The platform injects the canonical state backend itself
    (services/state_backend.py -> iacgenie_backend.gen.tf). A backend block the
    model emits in its own output collides with it and OpenTofu fails init with
    "Duplicate backend configuration". This strips backend blocks while
    preserving sibling terraform settings (required_version, required_providers).
    Brace matching is depth-aware so nested blocks inside the backend body are
    handled.
    """
    import re as _re

    # P1.1 extension guard: backend blocks only exist in HCL — everything else
    # passes through byte-identical.
    if not is_hcl_filename(finfo.get("name")):
        return finfo

    content = finfo.get("content") or ""
    if 'backend "' not in content:
        return finfo

    def _match_block(text: str, start: int):
        """Return (block_start, block_end_exclusive) for the brace block at/after start."""
        open_idx = text.find("{", start)
        if open_idx == -1:
            return None
        depth = 0
        i = open_idx
        n = len(text)
        while i < n:
            ch = text[i]
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return (start, i + 1)
            i += 1
        return None

    out = content
    for _ in range(10):
        m = _re.search(r'backend\s+"', out)
        if not m:
            break
        matched = _match_block(out, m.start())
        if not matched:
            break
        b_start, b_end = matched
        prefix = out[:b_start]
        tf_open = prefix.rfind("terraform {")
        if tf_open != -1 and prefix[tf_open:].count("{") == 1:
            tf_close = out.find("}", b_end)
            inner = out[b_end:tf_close] if tf_close != -1 else ""
            residue = _re.sub(r"#.*", "", inner).strip()
            if not residue:
                out = out[:tf_open] + out[tf_close + 1:]
                continue
        out = out[:b_start] + out[b_end:]

    out = _re.sub(r"terraform\s*\{\s*\}", "", out)
    out = _re.sub(r"\n{3,}", "\n\n", out).strip()
    out = out + "\n" if out else ""
    return {**finfo, "content": out}


def _consolidate_hcl_stream(files: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Deduplicate top-level HCL blocks across the generated file set.

    LLM multi-file output frequently re-declares the same block in two files —
    most often ``locals { common_tags = ... }`` split between locals.tf and
    main.tf — which OpenTofu rejects with "Duplicate local value definition" /
    "Duplicate ... block". This pass walks every file, extracts top-level
    blocks with depth-aware brace scanning, and keeps the FIRST occurrence of
    each dedup identity:

      * ``locals``            -> first block wins wholesale (nested bodies are
                                 kept intact; merging line-by-line would shred
                                 multi-line maps)
      * ``terraform``         -> first block wins wholesale
      * ``variable/output/resource/data/provider/module "name"`` -> first wins

    Files that end up empty are dropped. A duplicate RESOURCE name is treated
    as a real authoring bug and surfaced (only the first is kept, matching
    OpenTofu's own first-wins-on-duplicate-name behaviour for identical names).
    """
    import re as _re

    # Top-level block headers. resource/data/provider/module carry TWO quoted
    # labels (type + name); variable/output carry one; locals/terraform NONE.
    # The label run must be OPTIONAL (*), not required (+): making it required
    # silently excluded every unlabelled block (locals, terraform) from the
    # dedup pass — duplicate `terraform { required_providers }` blocks then
    # survived into the sandbox and init failed on "Duplicate required
    # providers configuration".
    _BLOCK_RE = _re.compile(
        r"(?m)^(locals|variable|output|terraform|provider|resource|data|module)"
        r'((?:\s*"[^"]*")*)\s*\{'
    )

    def _scan_blocks(text: str):
        pos = 0
        while pos < len(text):
            m = _BLOCK_RE.search(text, pos)
            if not m:
                break
            kind = m.group(1)
            # Full label run (e.g. `"aws_iam_role" "ecs_execution"`) is the
            # dedup identity suffix — keeps type+name distinct for resources.
            label = (m.group(2) or "").strip()
            i = text.find("{", m.start())
            depth = 0
            j = i
            n = len(text)
            while j < n:
                ch = text[j]
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        break
                j += 1
            yield (kind, label, m.start(), j + 1)
            pos = j + 1

    seen: set = set()
    file_bodies: Dict[str, List[str]] = {}
    file_order: List[str] = []

    for finfo in files:
        name = finfo.get("name") or "generated.tf"
        if name not in file_bodies:
            file_bodies[name] = []
            file_order.append(name)
        text = finfo.get("content") or ""
        consumed_until = 0
        for kind, label, start, end in _scan_blocks(text):
            prefix = text[consumed_until:start]
            if prefix.strip():
                file_bodies[name].append(prefix)
            consumed_until = end
            ident = (kind, label)
            if ident in seen:
                # Exception: aliased provider configs are LEGITIMATE siblings
                # (e.g. `provider "aws" { alias = "west" }`), not duplicates —
                # keep them instead of dropping a valid configuration.
                if kind == "provider" and "alias" in text[start:end]:
                    file_bodies[name].append("\n\n")
                    file_bodies[name].append(text[start:end])
                    continue
                # drop duplicate top-level block (first wins)
                continue
            seen.add(ident)
            # Separate from any preceding chunk with a blank line so HCL never
            # sees two top-level blocks jammed together ("Missing newline after
            # block definition" from tofu fmt).
            if file_bodies[name]:
                file_bodies[name].append("\n\n")
            chunk = text[start:end]
            if kind == "terraform":
                # Salvage: default_tags inside terraform {} is invalid HCL —
                # strip it rather than failing init on 'Unsupported block type'.
                chunk = _remove_nested_default_tags(chunk)
            file_bodies[name].append(chunk)
        # Trailing free text after the last block.
        tail = text[consumed_until:]
        if tail.strip():
            if file_bodies[name]:
                file_bodies[name].append("\n\n")
            file_bodies[name].append(tail)

    result: List[Dict[str, Any]] = []
    for name in file_order:
        final = "".join(file_bodies[name]).strip()
        if final:
            result.append({"name": name, "content": final + "\n"})
    return result


def _consolidate_hcl_files(files: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """P1.1 guarded entry point: only ``*.tf`` files go through dedup.

    Non-HCL files (ansible/chef/puppet output riding the same FILE: stream)
    are emitted BYTE-IDENTICAL — no trailing-newline normalization, no block
    scanning. Output preserves the original relative order: each ``.tf`` slot consumes
    the next file of the consolidated HCL stream, so non-HCL files stay
    literally in their original positions. Empty-file drop semantics unchanged for
    ``.tf`` inputs.
    """
    hcl_files = [f for f in files if is_hcl_filename(f.get("name"))]
    consolidated = _consolidate_hcl_stream(hcl_files)
    passthrough = [f for f in files if not is_hcl_filename(f.get("name"))]
    if not passthrough:
        return consolidated
    result: List[Dict[str, Any]] = []
    pending = iter(consolidated)
    for finfo in files:
        if is_hcl_filename(finfo.get("name")):
            # Each ``.tf`` slot consumes the next file of the consolidated HCL
            # stream (same relative order), so non-HCL files literally stay in
            # their original positions.
            nxt = next(pending, None)
            if nxt is not None:
                result.append(nxt)
            continue
        result.append(finfo)
    # Defensive: consolidation never emits MORE files than it consumed, but
    # append any leftovers so nothing is silently dropped.
    result.extend(pending)
    return result


def _coder_max_tokens(model_config: Optional[Dict[str, Any]]) -> int:
    """Effective coder max_tokens = max(configured-or-default, floor)."""
    cfg = model_config or {}
    try:
        configured = int(cfg.get("max_tokens") or _CODER_DEFAULT_MAX_TOKENS)
    except (TypeError, ValueError):
        configured = _CODER_DEFAULT_MAX_TOKENS
    return max(configured, CODER_MAX_TOKENS_FLOOR)


def _coder_timeout(model_config: Optional[Dict[str, Any]]) -> float:
    """Effective coder HTTP timeout = min(max(configured-or-default, floor), ceiling).

    Mirrors :func:`_coder_max_tokens`: a small/stale configured value is
    raised (never honoured), an oversized one is clamped to the ceiling.
    """
    cfg = model_config or {}
    try:
        configured = float(cfg.get("timeout") or _CODER_DEFAULT_TIMEOUT)
    except (TypeError, ValueError):
        configured = _CODER_DEFAULT_TIMEOUT
    return min(max(configured, CODER_TIMEOUT_FLOOR), CODER_TIMEOUT_CEILING)


def _coder_finish_reason(completion: Dict[str, Any]) -> str:
    """Read ``choices[0].finish_reason`` from an OpenAI-shaped completion."""
    try:
        choices = completion.get("choices") or []
        if not choices:
            return ""
        return str(choices[0].get("finish_reason", "") or "")
    except (AttributeError, IndexError, TypeError):
        return ""


def _make_direct_executor():
    """AgentExecutor stand-in for dev stacks without a queue consumer.

    submit_task() only publishes to Redis; with no resident consumer the
    orchestrator's CODER task would return instantly with no files. This
    runs the coder LLM call inline (OpenAI-style POST -> llm_tool endpoint)
    and reuses the platform's own FILE:-block parser.
    """
    from modules.agent_executor.main import AgentExecutor

    ex = AgentExecutor()

    async def _direct_run_agent_task(
        agent_type, session_id, build_id, iteration=1, context=None
    ):
        import os as _os

        import httpx
        from modules.agent_executor.models import AgentType as _AT
        from modules.agent_executor.process_pool import _parse_generated_code
        from modules.agent_executor.tool_injector import ToolInjector

        context = context or {}
        at = agent_type if isinstance(agent_type, _AT) else _AT(agent_type)
        # GEN-BUG follow-up (two-part workspace fix):
        # 1) ToolInjector.inject_tools() MUTATES the process-global
        #    os.environ["WORKSPACE_ROOT"] to a freshly-randomised dir, so any
        #    create_session_workspace() call AFTER injection nests under that
        #    orphan dir instead of /workspace/sandboxes/<sid>. Capture the
        #    canonical base NOW, before injection poisons it.
        # 2) Bind the coder workspace to the REAL session id so generated
        #    files land where TofuRunner/the tofu stages look for them
        #    (otherwise: "Error: No configuration files" + repair loop).
        import os as _os_pre

        workspace_base = _os_pre.environ.get("WORKSPACE_ROOT", "/workspace/sandboxes")
        prev_workspace_root = _os_pre.environ.get("WORKSPACE_ROOT")
        tools = await ToolInjector().inject_tools(at)
        # inject_tools mutates the process-global WORKSPACE_ROOT to a random
        # dir; restore the canonical value so a LATER task in this same worker
        # process (TofuRunner lazy env read, create_session_workspace) is not
        # poisoned by this one.
        if prev_workspace_root is not None:
            _os_pre.environ["WORKSPACE_ROOT"] = prev_workspace_root
        else:
            _os_pre.environ.pop("WORKSPACE_ROOT", None)
        fs_root = _os_pre.path.join(workspace_base, str(session_id))
        # Clear stale files from PRIOR generations before this run writes its
        # consolidated set — otherwise leftovers (e.g. an alb.tf from attempt
        # N) coexist with new files and tofu init fails on "Duplicate
        # resource". TWO exceptions:
        #   * REPAIR rounds must NOT clear: the repair coder fixes only the
        #     diagnosed files and writes them incrementally; wiping the rest
        #     would destroy the codebase being repaired.
        #   * The tofu provider/module cache (.terraform + lockfile) is always
        #     preserved: init is not re-run after repair, so deleting the
        #     providers makes 'tofu validate' fail with "Missing required
        #     provider".
        _is_repair = bool(context.get("repair"))
        if _os_pre.path.isdir(fs_root) and not _is_repair:
            import shutil as _shutil

            # Preserve the tofu provider cache + lockfile across attempts so
            # repair rounds don't re-download providers; but DROP the recorded
            # local backend state (.terraform/terraform.tfstate*): a previous
            # run's S3 backend recorded there collides with the CURRENT
            # configuration on the next init ("Backend configuration changed"
            # — fatal even with -reconfigure when the wiring changes, e.g. a
            # simulated workspace honestly stays on local state). Remote state
            # lives in MinIO/floci; the local file is only a bootstrap artifact.
            # Platform-owned metadata files are NOT generated code — keep them
            # across clears (.iacgenie-tofu.json carries the session's owner
            # identity used by /api/tofu/* authorization; dropping it 403s
            # plan/apply for everyone).
            _PRESERVE_FILES = {".terraform.lock.hcl", ".iacgenie-tofu.json", ".iacgenie-state.json"}
            for _entry in _os_pre.listdir(fs_root):
                if _entry in _PRESERVE_FILES:
                    continue
                _p = _os_pre.path.join(fs_root, _entry)
                try:
                    if _entry == ".terraform" and _os_pre.path.isdir(_p):
                        # Keep providers/ inside, drop recorded backend state.
                        for _sub in _os_pre.listdir(_p):
                            if _sub == "providers":
                                continue
                            _sp = _os_pre.path.join(_p, _sub)
                            if _os_pre.path.isdir(_sp) and not _os_pre.path.islink(_sp):
                                _shutil.rmtree(_sp, ignore_errors=True)
                            else:
                                _os_pre.remove(_sp)
                        continue
                    if _os_pre.path.isdir(_p) and not _os_pre.path.islink(_p):
                        _shutil.rmtree(_p, ignore_errors=True)
                    else:
                        _os_pre.remove(_p)
                except OSError:
                    pass
        _os_pre.makedirs(fs_root, exist_ok=True)
        llm = tools.get("llm_tool") or {}
        # GEN-BUG fix: honour the task-carried model_config instead of the
        # static (container-unreachable) LLM_PROXY_URL endpoint.
        endpoint, model_name, api_key = _resolve_coder_llm_target(
            context.get("model_config"), llm
        )

        # Residency preflight — verify model is already served before firing completions
        # Skip in test environments or when base_url is missing (will fail loudly later)
        mcfg_for_residency = context.get("model_config") or {}
        base_url = mcfg_for_residency.get("base_url")
        if base_url:
            try:
                residency_cfg = {
                    "base_url": base_url,
                    "model_name": model_name,
                    "api_key": api_key,
                    "timeout": 10.0,
                }
                residency = await check_model_residency(residency_cfg)
                if not residency["ok"]:
                    raise RuntimeError(
                        f"Residency preflight failed for CODER: {residency['message']}"
                    )
                if residency.get("warning"):
                    logger.warning(f"CODER residency warning: {residency['warning']}")
            except Exception as e:
                # Log but don't block — the actual completion call will fail loudly if needed
                logger.warning(f"Residency preflight skipped for CODER: {e}")

        # P1.2 (one-line carve-out): honour an explicit system-prompt override
        # (CM component repairs carry the tool-correct pack); default preserved.
        system_prompt = context.get("system_prompt") or OPENTOFU_SYSTEM_PROMPT

        # P1.1: the POST -> parse -> truncation/empty-check body is now a local
        # helper so BOTH the legacy single-invocation path and the composite
        # per-component loop share it (legacy payload bytes unchanged).
        async def _invoke_stream(sys_prompt: str, usr_prompt: str):
            """One OpenAI-style completion; returns (code, truncated)."""
            mcfg = context.get("model_config") or {}
            payload = {
                "model": model_name or context.get("model") or "default",
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": usr_prompt},
                ],
                # Multi-file generations (providers + variables + outputs) blow past
                # the legacy 4k ceiling: locals.tf/variables.tf were observed cut
                # mid-write live. Floor the coder budget at CODER_MAX_TOKENS_FLOOR
                # while still honouring a larger configured value.
                "max_tokens": _coder_max_tokens(mcfg),
                "temperature": float(mcfg.get("temperature", 0.2) or 0.2),
                # Deterministic completion: switch the model's SERVER-SIDE thinking
                # phase off so the whole max_tokens budget lands in the visible
                # answer. Live (2026-12-09): the Qwen4 reasoning preamble consumed
                # the budget, finish_reason came back 'length', locals.tf was cut
                # mid-expression (at 'quarantine ='), 'tofu fmt' rejected the file
                # and the pipeline burned avoidable repair rounds. Chat templates
                # ignore unsupported keys, so non-thinking models are unaffected.
                "chat_template_kwargs": {"enable_thinking": False},
            }
            # Coder deadline floors at CODER_TIMEOUT_FLOOR (see _coder_timeout).
            timeout = _coder_timeout(mcfg)
            # Same container-loopback trap as _resolve_coder_llm_target: httpx
            # derives Host from the URL it dials, and a loopback-binding host
            # daemon answers an unfamiliar Host with 403 (or refuses outright).
            # Shim laid UNDER our own headers so nothing we say is overwritten.
            headers = {
                **gateway_host_override(endpoint, None),
                "Authorization": f"Bearer {api_key or 'local-no-key'}",
            }
            try:
                async with httpx.AsyncClient(headers=headers) as client:
                    resp = await client.post(endpoint, json=payload, timeout=timeout)
                    resp.raise_for_status()
                    data = resp.json()
            except Exception as exc:
                # Surface a precise error instead of letting CODING stall silently.
                raise RuntimeError(
                    f"CODING LLM call failed (endpoint={endpoint}, "
                    f"model={payload['model']}): {type(exc).__name__}: {exc}"
                ) from exc
            if data.get("choices"):
                code = (data["choices"][0] or {}).get("message", {}).get("content", "") or ""
            else:
                code = data.get("text", "")
            # Truncation detector: a non-empty body stopped by the token cap yields
            # syntactically half-written HCL (unterminated blocks). Warn loudly so
            # the operator can raise the budget instead of debugging tofu errors.
            truncated = bool(code.strip()) and _coder_finish_reason(data) == "length"
            if truncated:
                logger.warning(
                    "coder output truncated (finish_reason=length) for session %s",
                    session_id,
                )
            if not code.strip():
                finish = ""
                try:
                    finish = data["choices"][0].get("finish_reason", "")
                except Exception:
                    pass
                raise RuntimeError(
                    "CODING LLM returned EMPTY content "
                    f"(finish_reason={finish!r}) — possible thinking-budget "
                    "starvation; raise max_tokens or reduce reasoning overhead"
                )
            return code, truncated

        # --- P1.1 dispatch gate -------------------------------------------------
        # Composite specs (more than one component, or a single NON-opentofu
        # component) run ONE coder invocation PER component with a tool-specific
        # prompt pack. Flat legacy specs normalize to components=[{infra,
        # opentofu}] -> composite_mode False -> the historical single-invocation
        # path below runs byte-identically. Repair rounds are tofu-specific and
        # always take the legacy path (coder_spec_text projects CM out).
        from services.spec_components import CM_TOOLS, normalize_spec

        _norm = normalize_spec(context.get("refined_spec"))
        _comps = _norm.get("components") if isinstance(_norm, dict) else None
        composite_mode = (
            not _is_repair
            and isinstance(_comps, list)
            and len(_comps) > 0
            and (len(_comps) > 1 or _comps[0].get("tool") != "opentofu")
        )

        if composite_mode:
            files: List[Dict[str, Any]] = []
            truncated = False
            _ns_seen: Dict[str, int] = {}
            # P3.1: when any CM component declares a targets.selector, the
            # OpenTofu invocation additionally carries the named-outputs
            # convention (tfstate → cm_inventory contract gate fires before
            # plan). CM packs ignore the flag; legacy paths never pass it.
            _require_named_outputs = any(
                isinstance(_c, dict)
                and _c.get("tool") in CM_TOOLS
                and isinstance(_c.get("targets"), dict)
                and str(_c["targets"].get("selector") or "").strip()
                for _c in (_comps or [])
            )
            for _comp in _comps:
                _comp_id = _comp.get("id")
                _tool = _comp.get("tool")
                try:
                    _sys_pack = get_system_prompt(
                        _tool,
                        require_named_outputs=(
                            _tool == "opentofu" and _require_named_outputs
                        ),
                    )
                    _usr = build_component_user_prompt(
                        context.get("prompt", ""),
                        _comp,
                        context.get("approved_diagram"),
                    )
                    code, _trunc = await _invoke_stream(_sys_pack, _usr)
                    truncated = truncated or _trunc
                    _cfiles = _parse_generated_code(code)
                    if not _cfiles:
                        raise ValueError("LLM output contained no parsable FILE: blocks")
                    # Salvage/dedup passes are extension-guarded (P1.1 §4):
                    # .tf files processed, everything else byte-passthrough.
                    _cfiles = _complete_unbalanced_hcl(_cfiles)
                    _cfiles = [_strip_llm_backend_block(f) for f in _cfiles]
                    _cfiles = [f for f in _cfiles if f["content"].strip()]
                    _cfiles = _consolidate_hcl_files(_cfiles)
                    if not _cfiles:
                        raise ValueError(
                            "All generated files were empty after consolidation"
                        )
                    _ns = component_namespace(_comp, _ns_seen)
                    _ns_files: List[Dict[str, Any]] = []
                    for _finfo in _cfiles:
                        _clean = sanitize_relative_filename(_finfo.get("name"))
                        if _clean is None:
                            logger.warning(
                                "coder component %s: skipping unsafe filename %r",
                                _comp_id,
                                _finfo.get("name"),
                            )
                            continue
                        _out = dict(_finfo)
                        _out["name"] = f"{_ns}/{_clean}"
                        _ext = os.path.splitext(_clean)[1].lower()
                        if _ext in LANGUAGE_BY_EXT:
                            _out["language"] = LANGUAGE_BY_EXT[_ext]
                        _ns_files.append(_out)
                    if not _ns_files:
                        raise ValueError(
                            "no writable files after filename sanitization"
                        )
                    for _finfo in _ns_files:
                        fp = _os.path.join(fs_root, _finfo["name"])
                        d = _os.path.dirname(fp)
                        if d:
                            _os.makedirs(d, exist_ok=True)
                        with open(fp, "w") as fh:
                            fh.write(_finfo["content"])
                    logger.info(
                        "coder component %s [%s]: %d files",
                        _comp_id,
                        _tool,
                        len(_ns_files),
                    )
                    files.extend(_ns_files)
                except Exception as exc:
                    # Fail loud naming the component — the orchestrator's retry
                    # loop surfaces the component id in the stage error. Stop at
                    # the FIRST failure (no partial-success semantics).
                    raise RuntimeError(
                        f"CODING failed for component '{_comp_id}' (tool={_tool}): {exc}"
                    ) from exc
        else:
            # Legacy path — byte-identical prompts, post-passes and flat writes.
            from services.spec_components import coder_spec_text as _coder_spec_text

            _raw_spec = context.get("refined_spec")
            user_prompt = (
                f"Original Request: {context.get('prompt', '')}\n\n"
                f"Refined Specification:\n{_coder_spec_text(_raw_spec) if _raw_spec else ''}"
            )
            # T5: append the approved-diagram section (lazy import).
            from services.diagram_context import render_coder_diagram_section

            user_prompt += render_coder_diagram_section(context.get("approved_diagram"))
            code, truncated = await _invoke_stream(system_prompt, user_prompt)
            files = _parse_generated_code(code)
            if not files:
                raise ValueError("LLM output contained no parsable FILE: blocks")
            # Salvage mid-block endings BEFORE any brace-matching pass runs: the
            # model sometimes stops with an unclosed resource block (not a token
            # cap), which makes 'tofu fmt' reject the entire stack.
            files = _complete_unbalanced_hcl(files)
            # The PLATFORM owns state-backend wiring: services/state_backend.py
            # injects iacgenie_backend.gen.tf with the canonical S3/MinIO backend.
            # A backend block the LLM emits in its own file (backend.tf, or a
            # `terraform { backend "s3" {...} }` inside main.tf) collides with it
            # and OpenTofu fails init with "Duplicate backend configuration".
            # Strip any LLM-authored backend block before writing; keep everything
            # else (required_version / required_providers still pass through).
            files = [_strip_llm_backend_block(f) for f in files]
            files = [f for f in files if f["content"].strip()]
            # REPAIR rounds write only the files the model was asked to fix. If we
            # consolidated JUST that batch, duplicates against the untouched
            # sandbox files would survive (e.g. a repaired monolithic main.tf over
            # modular compute.tf/iam.tf -> dozens of "Duplicate resource" errors).
            # Merge the batch WITH the existing .tf set (new content first so it
            # wins first-wins dedup) and consolidate across both.
            if _is_repair:
                try:
                    existing: List[Dict[str, Any]] = []
                    for _p in list(_os_pre.scandir(fs_root)):
                        if (
                            _p.is_file()
                            and _p.name.endswith(".tf")
                            and _p.name != "iacgenie_backend.gen.tf"
                        ):
                            try:
                                with open(_p.path, encoding="utf-8", errors="replace") as _fh:
                                    existing.append({"name": _p.name, "content": _fh.read()})
                            except OSError:
                                continue
                    _new_names = {f["name"] for f in files}
                    files = list(files) + [e for e in existing if e["name"] not in _new_names]
                except OSError:
                    pass
            # Consolidate: dedupe top-level blocks (locals/variable/output/terraform
            # and any repeated resource/data/provider) across the file set so LLM
            # fragmentation cannot produce "Duplicate local value definition" etc.
            files = _consolidate_hcl_files(files)
            if not files:
                raise ValueError("All generated files were empty after consolidation")
            # On repair, remove the pre-merge .tf files first: consolidation may
            # have dropped whole files (pure duplicates), and stale copies left on
            # disk would re-introduce the duplicates we just removed.
            if _is_repair:
                try:
                    _keep = {f["name"] for f in files} | {"iacgenie_backend.gen.tf"}
                    for _p in _os_pre.scandir(fs_root):
                        if (
                            _p.is_file()
                            and _p.name.endswith(".tf")
                            and _p.name not in _keep
                        ):
                            try:
                                _os_pre.remove(_p.path)
                            except OSError:
                                pass
                except OSError:
                    pass
            for finfo in files:
                fp = _os.path.join(fs_root, finfo["name"])
                d = _os.path.dirname(fp)
                if d:
                    _os.makedirs(d, exist_ok=True)
                with open(fp, "w") as fh:
                    fh.write(finfo["content"])
        logger.info("Direct coder execution produced %d files", len(files))
        result: Dict[str, Any] = {"files": files}
        if truncated:
            # Additive flag only; downstream readers use .get() so nothing
            # breaks. Full DB-metadata plumbing lives in the orchestrator's
            # finalize path and is deliberately left untouched here.
            result["truncated"] = True
        return {
            "task_id": f"direct-{session_id}",
            "status": "completed",
            "result": result,
        }

    ex.run_agent_task = _direct_run_agent_task
    return ex


def _workspace_has_tofu_code(ws_path: str) -> bool:
    """True if the session workspace holds OpenTofu code at root OR tofu/.

    Composite sessions namespace their infra files under ``tofu/`` (card
    P1.1), so the skip-coding resume probe must not stay root-only.
    """
    try:
        if any(f.endswith(".tf") for f in os.listdir(ws_path)):
            return True
        tofu_dir = os.path.join(ws_path, "tofu")
        if os.path.isdir(tofu_dir) and any(
            f.endswith(".tf") for f in os.listdir(tofu_dir)
        ):
            return True
    except OSError:
        return False
    return False


async def detect_approved_plan_resume(job_id: str) -> bool:
    """True when the latest plan is human-approved AND validated code still
    sits in the sandbox — the post-plan-gate resume condition.

    Cross-process correctness (approve→spec-loop fix): the API process that
    ran the plan stage may have cached the plan descriptor, but the worker
    process has an EMPTY in-process cache. Fall back to the DB lookup (the
    same pattern the orchestrator's applying node uses) before concluding
    "no approved plan".
    """
    from services import plan_pipeline
    from human_loop.approval_service import ApprovalService

    entry = plan_pipeline.get_cached_plan(job_id)
    sha = entry.get("sha256") if isinstance(entry, dict) else None
    if not sha:
        sha = await plan_pipeline.latest_plan_sha_from_db(job_id)
    if not sha:
        return False
    gate_ok, _ = await ApprovalService().check_apply_gate(job_id, sha)
    if not gate_ok:
        return False
    ws_root = os.environ.get("WORKSPACE_ROOT", "/workspace/sandboxes")
    ws = os.path.join(ws_root, str(job_id))
    if os.path.isdir(ws) and _workspace_has_tofu_code(ws):
        return True
    return False


# Celery settings

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_track_started=True,
    task_time_limit=int(os.getenv("CELERY_TASK_TIME_LIMIT", "1800")),  # 30 min default
    task_soft_time_limit=int(os.getenv("CELERY_TASK_SOFT_TIME_LIMIT", "1500")),
    task_routes={
        "celery_worker.execute_pipeline_phase": {"queue": "pipeline_phases"},
        "celery_worker.generate_code_as_celery_task": {"queue": "generations"},
        # F1.2: configuration-management runs execute pinned runner IMAGES via
        # docker; they get their OWN queue so a 30-minute converge can never
        # starve a code generation or a pipeline phase (and vice versa).
        "celery_worker.cm_converge": {"queue": "cm"},
        "celery_worker.cm_verify": {"queue": "cm"},
        # T3: diagram generation rides the EXISTING generations queue (both
        # consumers subscribe to exactly generations,pipeline_phases,cm,drift;
        # a new queue nobody passes to -Q is a silent black hole). Short-lived,
        # user-facing generation work; enqueued at CLARIFY time when this
        # session's coding has not started yet.
        "celery_worker.generate_diagram_task": {"queue": "generations"},
    },
    # Per-task retry config
    task_annotations={
        "celery_worker.generate_code_as_celery_task": {
            "rate_limit": "10/m",
        },
    },
)

# Readable timeout for the asyncio pipeline
GENERATION_TIMEOUT_SECONDS = int(os.getenv("GENERATION_TIMEOUT_SECONDS", "120"))


def _is_transient_error(error_msg: str) -> bool:
    """Classify errors as transient (retryable) or permanent.

    Uses the shared classifier from llm.error_classification for consistent
    retry decisions across the codebase. Falls back to substring matching for
    non-litellm errors that don't have structured exception objects.
    """
    # Create a synthetic exception for classification
    synthetic_exc = Exception(error_msg)
    return classify_llm_error(synthetic_exc) == "retryable"


def _resolve_coder_llm_target(
    model_config: Optional[Dict[str, Any]],
    llm_tool: Optional[Dict[str, Any]],
) -> Tuple[str, str, str]:
    """Resolve (endpoint, model_name, api_key) for the inline CODER call.

    GEN-BUG fix: prefer the task-carried model_config (base_url / model_name /
    api_key). The old code posted to the static LLM_PROXY_URL tool endpoint
    (default http://localhost:8080/llm) which is unreachable from containers —
    root cause of "All connection attempts failed" + frozen CODING state.
    """
    mcfg = model_config or {}
    base_url = (mcfg.get("base_url") or "").strip().rstrip("/")
    # GEN-BUG (container-loopback): operators type the URL they use ON THEIR
    # HOST (http://127.0.0.1:8000/v1). Inside the backend container that
    # address is the CONTAINER, so the coder POST died with "connection
    # refused" / a bare 403 against a perfectly healthy host-run daemon.
    # Translate to Docker's host-gateway alias BEFORE building the endpoint;
    # the coder POST (_make_direct_executor) folds in the matching Host.
    base_url = effective_base_url(base_url)
    model_name = mcfg.get("model_name") or mcfg.get("model") or ""
    api_key = mcfg.get("api_key") or ""
    if base_url:
        if base_url.endswith("/chat/completions"):
            endpoint = base_url
        elif base_url.endswith("/v1"):
            endpoint = base_url + "/chat/completions"
        else:
            endpoint = base_url + "/v1/chat/completions"
        return endpoint, model_name or "default", api_key
    # Fallback: static LLM_PROXY_URL-derived tool endpoint (usually unset in
    # container dev stacks — hence the historical failure).
    endpoint = ((llm_tool or {}).get("endpoint") or "").strip()
    if (
        endpoint
        and not endpoint.endswith("/chat/completions")
        and endpoint.endswith("/v1")
    ):
        endpoint = endpoint + "/chat/completions"
    if not endpoint:
        raise RuntimeError(
            "CODING LLM target unresolved: no model_config.base_url and no "
            "llm_tool.endpoint (LLM_PROXY_URL unset/unreachable)"
        )
    return endpoint, model_name or "default", api_key


def _sync_session_terminal_state(
    job_id: str, status: str, error: Optional[str] = None
) -> None:
    """Best-effort persist of terminal state to the session_states table.

    GEN-BUG desync fix: the API process serves session status from its
    in-memory SessionManager; without this write the session row stayed
    CODING forever after the job failed. Never raises.
    """
    try:
        from db.adapters.persistence_adapter import persistence_adapter
        from modules.workflow_engine.state_machine import SessionState

        upper = (status or "").upper()
        if upper in ("COMPLETED", "COMPLETE"):
            mapped = SessionState.COMPLETED.value
        elif upper in ("FAILED", "FAIL"):
            mapped = SessionState.FAILED.value
        elif upper in SessionState.__members__:
            mapped = SessionState[upper].value
        else:
            mapped = SessionState.FAILED.value
        persistence_adapter.update_session_status(
            session_id=job_id, status=mapped, error_message=error
        )
    except Exception as e:  # pragma: no cover - best effort
        logger.warning("Failed to sync session state for %s: %s", job_id, e)


# Import tasks

celery_app.autodiscover_tasks()


# ── Helpers used inside generate_code_as_celery_task ──────────────


def _make_log_entry(stage: str, status: str, message: str) -> Dict[str, Any]:
    """Create a standardized log entry."""
    return {
        "stage": stage,
        "status": status,
        "message": message,
        "timestamp": datetime.now().isoformat(),
    }


# ── Core Celery task ──────────────────────────────────────────────


def _coerce_metadata_map(raw_metadata: Any) -> Dict[str, Any]:
    """Coerce a generation-job ``metadata`` column into a plain dict.

    Depending on driver/column history the value arrives as a dict (jsonb), a
    JSON string, or occasionally junk. Anything unusable collapses to ``{}``
    so a malformed row can never blow up a resume.
    """
    if isinstance(raw_metadata, dict):
        return raw_metadata
    if isinstance(raw_metadata, (bytes, bytearray)):
        try:
            raw_metadata = bytes(raw_metadata).decode("utf-8", "replace")
        except Exception:
            return {}
    if isinstance(raw_metadata, str):
        text = raw_metadata.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def normalize_skip_clarify(
    job_record: Optional[Dict[str, Any]],
) -> Tuple[bool, Optional[Any]]:
    """Decide whether a resumed run may bypass the CLARIFY gate.

    Two INDEPENDENT triggers set ``skip_clarify=True``:

    * ``refined_spec`` present - a clarified spec already exists (historic
      behaviour, kept verbatim);
    * ``metadata["human_review_decision"] == "approved"`` - a human answered the
      clarification-question gate (QA VFY-1.7e, finishing QA FINDING A). Such
      sessions pause BEFORE any refined_spec is ever written, so without this
      trigger the replayed graph routed START -> clarify and re-asked the same
      questions indefinitely.

    Returns ``(skip_clarify, refined_spec)`` where ``refined_spec`` is decoded
    from JSON when it is stored as a string. Pure function - trivially testable.
    """
    skip_clarify = False
    refined_spec: Optional[Any] = None
    if not job_record:
        return skip_clarify, refined_spec

    refined_spec = job_record.get("refined_spec")
    if refined_spec:
        # Parse json string if needed
        if isinstance(refined_spec, str):
            try:
                refined_spec = json.loads(refined_spec)
            except Exception:
                pass
        skip_clarify = True

    metadata = _coerce_metadata_map(job_record.get("metadata"))
    if metadata.get("human_review_decision") == "approved":
        skip_clarify = True
        logger.info(
            "Skipping CLARIFY for session %s: human_review_decision=approved "
            "(human_review_decided_at=%s)",
            job_record.get("id") or job_record.get("job_id") or "<unknown>",
            metadata.get("human_review_decided_at"),
        )

    return skip_clarify, refined_spec


@celery_app.task(
    bind=True,
    name="celery_worker.generate_code_as_celery_task",
    max_retries=3,
    default_retry_delay=60,
    retry_backoff=True,
    retry_backoff_max=600,
)
def generate_code_as_celery_task(
    self: Any,
    job_id: str,
    prompt: str,
    model: str,
    provider: str,
    project_id: Optional[str] = None,
    user_id: str = "default-user-id",
    base_job_id: Optional[str] = None,
    model_config_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Synchronous Celery task that mirrors the old generate_code_task.

    Creates a per-task AgentExecutor and EventBroadcastService so that
    no global state leaks between workers.
    """
    from utils.metrics import GENERATION_COUNT, GENERATION_DURATION, ACTIVE_GENERATIONS
    from utils.tracing import get_tracer

    ACTIVE_GENERATIONS.inc()
    start_time = time.time()
    generation_status = "completed"

    tracer = get_tracer(__name__)
    span = tracer.start_span("generate_code_as_celery_task")

    # Per-task imports
    from modules.workflow_engine.config import WorkflowConfig
    from modules.workflow_engine.redis_client import RedisClient
    from modules.workflow_engine.event_broadcast import (
        EventType,
        EventBroadcastService,
        WorkflowEvent,
    )
    from modules.workflow_engine.orchestrator import WorkflowOrchestrator
    from db.db_provider import db_provider as db_provider_singleton
    from modules.agent_executor.main import AgentExecutor

    redis_client = RedisClient(config=WorkflowConfig.from_env())
    redis_client.connect()

    broadcast = EventBroadcastService(
        redis_client=redis_client
    )  # per-task, not shared global

    def _push_to_dlq(job_id: str, error: str) -> None:
        """Push a permanently failed job to the dead letter queue."""
        try:
            from modules.workflow_engine.redis_client import QueueType

            dlq_message = {
                "job_id": job_id,
                "prompt": prompt,
                "model": model,
                "provider": provider,
                "project_id": project_id,
                "error": error,
                "retry_count": self.request.retries,
                "failed_at": datetime.now().isoformat(),
            }
            redis_client.enqueue(QueueType.DEAD_LETTER.value, dlq_message)
            logger.info(
                f"Job {job_id} pushed to DLQ after {self.request.retries} retries"
            )
        except Exception as dlq_err:
            logger.warning(f"Failed to push job {job_id} to DLQ: {dlq_err}")

    def _publish(entry: Dict[str, Any]) -> None:
        try:
            broadcast.broadcast(
                WorkflowEvent(
                    event_type=EventType.LOG_ENTRY, session_id=job_id, data=entry
                )
            )
        except Exception as e:
            logger.warning(f"Failed to publish log event: {e}")

    def _publish_status(status: str) -> None:
        pass  # Rely on Phase Transitions already in the pipeline

    # ── async pipeline (run in a new event loop) ────────────────────

    async def _run_pipeline() -> Dict[str, Any]:
        nonlocal generation_status
        nonlocal prompt
        import time as _time

        generated_files: List[Any] = []
        last_heartbeat = _time.time()
        HEARTBEAT_INTERVAL = 60  # seconds

        try:
            if not getattr(db_provider_singleton, "_is_initialized", False):
                await db_provider_singleton.initialize()
            from db.adapters.persistence_adapter import (
                persistence_adapter as pg_adapter,
            )

            if not pg_adapter.is_initialized:
                await pg_adapter.initialize()
            # Update job status to running
            _publish(
                _make_log_entry(
                    "generate", "running", f"Starting code generation with {model}..."
                )
            )
            _publish_status("running")

            # Send webhook notification for generation started
            if project_id:
                try:
                    from services.webhook_service import (
                        get_webhook_service,
                        WebhookEventType,
                    )

                    webhook_service = await get_webhook_service(
                        db_provider_singleton.adapter
                    )
                    await webhook_service.send_webhook(
                        WebhookEventType.GENERATION_STARTED.value,
                        {
                            "job_id": job_id,
                            "prompt": prompt,  # type: ignore[used-before-def]  # noqa: F823
                            "model": model,
                            "provider": provider,
                            "project_id": project_id,
                        },
                        user_id,
                        project_id,
                    )
                except Exception as e:
                    logger.warning(
                        f"Failed to send generation started webhook: {str(e)}"
                    )

            model_config: Optional[Dict[str, Any]] = None
            if model_config_id:
                try:
                    model_config = await db_provider_singleton.adapter.get_model_config(
                        user_id, project_id, model_config_id
                    )
                except Exception as e:
                    logger.warning(
                        f"Failed to get model config by ID {model_config_id}: {str(e)}"
                    )

            if not model_config and project_id:
                try:
                    configs = await db_provider_singleton.adapter.list_model_configs(
                        user_id, project_id
                    )
                    for cfg in configs:
                        if (
                            cfg.get("provider") == provider
                            and cfg.get("model_name") == model
                        ):
                            model_config = cfg
                            break
                except Exception as e:
                    logger.warning(
                        f"Failed to get model config from database: {str(e)}"
                    )

            # Still nothing matched: empty-string provider/model (the client
            # omitted them at /api/workflow/start) can NEVER satisfy the strict
            # equality above, yet the project almost always owns a usable
            # model_configs row.  Adopt its first available config - same rule
            # the /start handler applies - instead of synthesising one below.
            # Deliberate second lookup: the scan above may have been skipped or
            # swallowed an error, so this one guards itself independently.
            if not model_config and project_id:
                try:
                    configs = await db_provider_singleton.adapter.list_model_configs(
                        user_id, project_id
                    )
                    for cfg in configs or []:
                        if isinstance(cfg, dict) and cfg:
                            model_config = cfg
                            logger.info(
                                "Adopted project model config %s (%s/%s) as "
                                "fallback for job %s",
                                cfg.get("id"),
                                cfg.get("provider"),
                                cfg.get("model") or cfg.get("model_name"),
                                job_id,
                            )
                            break
                except Exception as e:
                    logger.warning(
                        f"Failed to adopt a fallback model config: {str(e)}"
                    )

            # Normalise the DB-loaded config with the SAME helper the /start
            # handler uses.  The worker used to look at the top-level
            # base_url only, so the nested metadata.config.base_url was lost
            # and litellm fell back to 127.0.0.1:1234 (QA VFY-1.7 FINDING B).
            raw_model_config_id = model_config.get("id") if model_config else None
            if model_config:
                model_config = normalize_db_model_config(model_config)

            if not model_config:
                # Use request provider as default, detect from model name as fallback
                llm_provider = provider.lower() if provider else "custom"
                clean_model_name = model
                if "(" in model and ")" in model:
                    extracted = model.split("(")[1].split(")")[0].strip()
                    if extracted:
                        llm_provider = extracted.lower()
                        clean_model_name = model.split("(")[0].strip()
                elif "mlx" in clean_model_name.lower() or "mlx" in model.lower():
                    if llm_provider == "custom":
                        llm_provider = "lmstudio"
                elif "mistral" in model.lower():
                    if llm_provider == "custom":
                        llm_provider = "mistral"
                elif "ollama" in model.lower():
                    if llm_provider == "custom":
                        llm_provider = "ollama"

                # Determine base_url — fail loudly if no env override
                base_url = os.getenv(f"{llm_provider.upper()}_API_BASE", "")
                if not base_url:
                    raise RuntimeError(
                        f"No model config for project and no {llm_provider.upper()}_API_BASE env var — "
                        f"configure the model endpoint in AI Models → Base URL/Model"
                    )

                model_config = {
                    "provider": llm_provider,
                    "model_name": clean_model_name,
                    "api_key": os.getenv(f"{llm_provider.upper()}_API_KEY", "dummy")
                    or "dummy",
                    "base_url": base_url,
                    "max_tokens": 8192,
                    "temperature": 0.1,
                    "timeout": 120,
                    "retry_attempts": 3,
                    "retry_delay": 1.0,
                }

            # Handle iterative prompting
            if base_job_id:
                try:
                    base_job = await db_provider_singleton.get_generation_job(
                        base_job_id
                    )
                    if (
                        base_job
                        and base_job.get("status") == "completed"
                        and base_job.get("code")
                    ):
                        base_files = base_job.get("code")
                        if not base_files:
                            raise ValueError("No code found in previous generation")
                        file_context = "\n".join(
                            [
                                f"--- {f.get('name')} ---\n{f.get('content')}"
                                for f in base_files
                                if isinstance(f, dict)
                            ]
                        )
                        original_prompt = prompt  # noqa: F823  # type: ignore[used-before-def]
                        update_prompt = (
                            f"Update the following existing infrastructure code "
                            f"based on this request: {original_prompt}\n\n"
                            f"Existing Code:\n{file_context}"
                        )
                        prompt = update_prompt
                        _publish(
                            _make_log_entry(
                                "generate",
                                "success",
                                "Loaded previous generation for iterative update",
                            )
                        )
                except Exception as e:
                    logger.warning(
                        f"Failed to fetch base job {base_job_id} for iteration: {e}"
                    )

            # ── Generation pipeline (single path: WorkflowOrchestrator) ──
            generated_files: List[Any] = []

            # Finalizer delegates post-workflow cleanup to the Celery worker.
            # This prevents the orchestrator from doing its own finalization
            # (DB update + MinIO upload + event broadcast) which would race
            # with the Celery worker's own tracking (model_config_id update).
            async def _celery_finalizer(
                session_id: str, final_state: Dict[str, Any]
            ) -> None:
                # Built-in finalization: upload to MinIO, update DB with status,
                # broadcast session_complete event
                await orchestrator._finalize(session_id, final_state)  # type: ignore[attr-defined]
                # Celery-specific cleanup: update model_config_id
                if project_id:
                    try:
                        mc_id = raw_model_config_id
                        await db_provider_singleton.update_generation_job(
                            session_id, {"model_config_id": mc_id}
                        )
                    except Exception as e:
                        logger.warning(
                            f"Failed to update generation job metadata: {str(e)}"
                        )

            # Persistent checkpointer: the graph paused in the API process must
            # be resumable here (QA VFY-1.7 FINDING A).
            from modules.workflow_engine.checkpoint_saver import (
                resolve_checkpoint_postgres_url,
            )

            orchestrator = WorkflowOrchestrator(
                postgres_url=resolve_checkpoint_postgres_url(),
                agent_executor=_make_direct_executor(),
                event_broadcast=broadcast,
                finalizer=_celery_finalizer,
            )

            # Periodic heartbeat to DB so frontend can detect stalled jobs
            async def _heartbeat_loop() -> None:
                nonlocal last_heartbeat
                try:
                    while True:
                        now = _time.time()
                        if now - last_heartbeat >= HEARTBEAT_INTERVAL:
                            # Atomic merge (kanban t_4a784ef9): the heartbeat
                            # used to REPLACE the whole metadata blob every
                            # few seconds, erasing diagram/approve stamps.
                            await db_provider_singleton.merge_generation_job_metadata(
                                job_id,
                                {
                                    "last_heartbeat": datetime.now(
                                        timezone.utc
                                    ).isoformat(),
                                    "status": "running",
                                },
                            )
                            last_heartbeat = now
                        await asyncio.sleep(5)
                except asyncio.CancelledError:
                    pass

            # Fetch the actual job to preserve refined_spec and skip clarify if
            # already done - OR if a human already approved the clarify gate
            # (QA VFY-1.7e: approved sessions must resume into CODING, never
            # re-enter CLARIFY). Both triggers live in normalize_skip_clarify().
            job_record = await db_provider_singleton.get_generation_job(job_id)
            skip_clarify, refined_spec = normalize_skip_clarify(job_record)

            # Post-plan-gate resume: if the previous run persisted a plan AND
            # that plan is human-approved AND validated code still sits in the
            # sandbox, SKIP coding (a fresh generation would mint a new plan
            # sha and the apply gate would reject it forever). Routing goes
            # START -> planning so the SAME code re-plans to the SAME sha.
            skip_coding = False
            try:
                if await detect_approved_plan_resume(job_id):
                    skip_coding = True
                    logger.info(
                        "Post-plan-gate resume for %s: approved plan present "
                        "with validated code — skipping CODING, routing "
                        "straight to PLANNING",
                        job_id,
                    )
            except Exception as _skip_err:  # noqa: BLE001 - conservative default
                logger.debug("skip_coding detection failed: %s", _skip_err)

            hb_task = asyncio.create_task(_heartbeat_loop())
            try:
                result = await orchestrator.run(
                    session_id=job_id,
                    prompt=prompt,
                    build_id=job_id,
                    user_id=user_id,
                    metadata={
                        "model": model,
                        "provider": provider,
                        "project_id": project_id,
                        "model_config": model_config,
                        "skip_clarify": skip_clarify,
                        "refined_spec": refined_spec,
                        "skip_coding": skip_coding,
                    },
                )
            finally:
                hb_task.cancel()

            # Extract file metadata from orchestrator result
            # (orchestrator's finalizer already handled MinIO upload, DB status,
            #  and SESSION_COMPLETE broadcast via the finalizer callback)
            workflow_state = result.get("state", {})

            # Check if orchestrator failed internally and returned FAILED state
            from modules.workflow_engine.state_machine import SessionState

            if workflow_state.get("status") in (
                "fail",
                "failed",
                SessionState.FAILED.value,
            ):
                error_msg = (
                    workflow_state.get("error_message")
                    or workflow_state.get("error")
                    or "Workflow execution failed internally"
                )
                raise Exception(error_msg)

            if workflow_state.get("status") == SessionState.HUMAN_REVIEW.value:
                logger.info(
                    "Pipeline paused for human review (clarification questions)"
                )
                _publish(
                    _make_log_entry(
                        "generate", "running", "Waiting for human clarification..."
                    )
                )
            else:
                generated_files = workflow_state.get("generated_files", [])
                logger.info(
                    f"Code generation via WorkflowOrchestrator: "
                    f"{len(generated_files)} files"
                )
                _publish(
                    _make_log_entry(
                        "generate", "success", "Code generation completed successfully"
                    )
                )

        except Exception as e:
            error_str = str(e)
            _publish(
                _make_log_entry(
                    "generate", "error", f"Code generation failed: {error_str}"
                )
            )

            # Retry transient errors via Celery's retry mechanism
            if _is_transient_error(error_str):
                if self.request.retries < self.max_retries:
                    delay = self.request.retries * 60
                    logger.info(
                        "Transient error detected (%s), retrying in %ds "
                        "(attempt %d/%d)",
                        error_str[:100],
                        delay,
                        self.request.retries + 1,
                        self.max_retries,
                    )
                    # Update DB so frontend shows retrying state (metadata via
                    # atomic merge — kanban t_4a784ef9, never wholesale).
                    await db_provider_singleton.update_generation_job(
                        job_id, {"status": "running"}
                    )
                    await db_provider_singleton.merge_generation_job_metadata(
                        job_id,
                        {
                            "last_heartbeat": datetime.now(timezone.utc).isoformat(),
                            "retry_count": self.request.retries,
                            "retry_delay": delay,
                        },
                    )
                    # NOTE: this used to be ``raise self.RetriableError(...)``
                    # but a Celery Task exposes no such attribute, so every
                    # transient CODING failure died with
                    # "AttributeError: ... has no attribute RetriableError"
                    # instead of retrying. Use the framework primitive that
                    # the rest of this module already relies on.
                    raise self.retry(exc=e, countdown=delay)
                else:
                    logger.warning(
                        "Transient error but max retries exhausted (%d), "
                        "marking as permanent failure",
                        self.max_retries,
                    )

            # Permanent failure or max retries exhausted — finalise the job
            generation_status = "failed"
            logger.error(f"Code generation failed: {error_str}")
            logger.info(
                f"Attempting to persist FAILED state for job {job_id}, "
                f"initialized={getattr(db_provider_singleton, '_is_initialized', False)}"
            )
            await db_provider_singleton.update_generation_job(
                job_id, {"status": "failed"}
            )
            _sync_session_terminal_state(job_id, "failed", error_str)

            try:
                broadcast.broadcast(
                    WorkflowEvent(
                        event_type=EventType.SESSION_FAILED,
                        session_id=job_id,
                        data={"error": error_str, "job_id": job_id},
                    )
                )
            except Exception as ws_err:
                logger.warning(f"Failed to broadcast generation failure: {str(ws_err)}")

            _push_to_dlq(job_id, error_str)

            if project_id:
                try:
                    from services.webhook_service import (
                        get_webhook_service,
                        WebhookEventType,
                    )

                    webhook_service = await get_webhook_service(
                        db_provider_singleton.adapter
                    )
                    await webhook_service.send_webhook(
                        WebhookEventType.GENERATION_FAILED.value,
                        {
                            "job_id": job_id,
                            "prompt": prompt,
                            "model": model,
                            "provider": provider,
                            "project_id": project_id,
                            "error": error_str,
                            "status": "failed",
                        },
                        user_id,
                        project_id,
                    )
                except Exception as webhook_error:
                    logger.warning(
                        f"Failed to send generation failed webhook: {str(webhook_error)}"
                    )

        return {"generation_status": generation_status, "files": generated_files}

    # ── Run async pipeline in a new event loop ──────────────────────
    global _worker_loop
    if "_worker_loop" not in globals() or _worker_loop is None:
        _worker_loop = asyncio.new_event_loop()
        asyncio.set_event_loop(_worker_loop)

    try:
        result = _worker_loop.run_until_complete(_run_pipeline())
        generation_status = result.get("generation_status", "completed")
    except asyncio.TimeoutError:
        generation_status = "failed"
        _worker_loop.run_until_complete(
            db_provider_singleton.update_generation_job(job_id, {"status": "failed"})
        )
        _sync_session_terminal_state(job_id, "failed", f"Generation timed out after {GENERATION_TIMEOUT_SECONDS}s")
        broadcast.broadcast(
            WorkflowEvent(
                event_type=EventType.SESSION_FAILED,
                session_id=job_id,
                data={
                    "error": f"Generation timed out after {GENERATION_TIMEOUT_SECONDS}s"
                },
            )
        )
        _push_to_dlq(
            job_id, f"Generation timed out after {GENERATION_TIMEOUT_SECONDS}s"
        )
        raise
    except Exception as _escaped:
        # A scheduled retry is CONTROL FLOW, not a crash: Celery is about to
        # run this very task again, so stamping the job/session terminally
        # failed (and burning a DLQ message) here would contradict the pending
        # retry. Let the Retry exception travel untouched.
        if isinstance(_escaped, Retry):
            logger.info(
                "Job %s scheduled for retry - skipping terminal-failure bookkeeping",
                job_id,
            )
            raise
        # Ensure DB is updated on failure even if event loop crashes
        try:
            _worker_loop.run_until_complete(
                db_provider_singleton.update_generation_job(
                    job_id, {"status": "failed"}
                )
            )
        except Exception:
            pass
        _sync_session_terminal_state(job_id, "failed", "Celery worker process error during execution")
        try:
            broadcast.broadcast(
                WorkflowEvent(
                    event_type=EventType.SESSION_FAILED,
                    session_id=job_id,
                    data={"error": "Celery worker process error during execution"},
                )
            )
        except Exception:
            pass
        _push_to_dlq(job_id, "Celery worker process error during execution")
        raise

    duration = time.time() - start_time
    GENERATION_COUNT.labels(provider=provider, status=generation_status).inc()
    GENERATION_DURATION.labels(provider=provider).observe(duration)
    ACTIVE_GENERATIONS.dec()

    span.set_attribute("status", generation_status)
    span.end()

    return {
        "status": generation_status,
        "job_id": job_id,
        "provider": provider,
    }


# ── Existing tasks ────────────────────────────────────────────────


@celery_app.task(bind=True, name="celery_worker.execute_pipeline_phase", max_retries=3)
def execute_pipeline_phase(self: Any, session_id: str, phase: str) -> Dict[str, Any]:
    """Execute a single pipeline phase as a background Celery task."""
    try:
        from models.domain.pipeline_models import PipelinePhase

        # Validate phase
        if phase not in [p.value for p in PipelinePhase]:
            raise ValueError(f"Invalid phase: {phase}")
        self.update_state(
            state="PROGRESS",
            meta={
                "current": 0,
                "total": 100,
                "status": f"Starting phase: {phase}",
            },
        )
        # Import and execute the pipeline engine for this phase
        from pipeline.pipeline_engine import AgenticPipeline
        from repositories.state_repository import StateRepository

        repo = StateRepository()
        pipeline = AgenticPipeline(state_repository=repo)
        # Load state and execute the current phase
        state = repo.load_state(session_id)
        if not state:
            raise ValueError(f"Pipeline state not found for session: {session_id}")
        # Execute just this phase
        raw_result = pipeline._execute_current_phase()
        if hasattr(raw_result, "__await__"):
            from asgiref.sync import async_to_sync

            async def _await_result() -> Any:
                return await raw_result

            result: Any = async_to_sync(_await_result)()
        else:
            result = raw_result
        self.update_state(
            state="SUCCESS" if result.get("success") else "FAILURE",
            meta={
                "current": 100,
                "total": 100,
                "status": f"Phase {phase} {'completed' if result.get('success') else 'failed'}",
                "result": result,
            },
        )
        return {"session_id": session_id, "phase": phase, "result": result}
    except Exception as exc:
        # (The former ``except self.RetriableError`` clause was removed: a
        # Celery Task has no RetriableError attribute, so merely EVALUATING
        # that handler raised AttributeError and swallowed the real failure.
        # Its body was identical to this generic branch anyway.)
        raise self.retry(
            exc=exc, countdown=self.retry_backoff * (self.request.retries + 1)
        )


@celery_app.task(bind=True)
def generate_infrastructure_code(
    self: Any, prompt: str, model: str, provider: str, job_id: str
) -> Dict[str, Any]:
    """
    Background task to generate infrastructure code using AI.
    Uses ai_service directly to avoid circular imports from main.py.
    """
    try:
        self.update_state(
            state="PROGRESS",
            meta={"current": 0, "total": 100, "status": "Starting code generation..."},
        )
        # Use ai_service directly — no circular import from main.py
        from services.ai_service import ai_service
        from asgiref.sync import async_to_sync

        generated_files = async_to_sync(ai_service.generate_infrastructure)(
            prompt=prompt,
            provider=provider,
            model_name=model,
        )
        valid_files: List[Any] = []
        # Handle different return formats
        if isinstance(generated_files, dict):
            files = generated_files.get("files", [])
        elif isinstance(generated_files, list):
            files = generated_files
        else:
            files = []

        for f in files:
            if hasattr(f, "content") and f.content.strip():
                valid_files.append(f)
            elif isinstance(f, dict) and f.get("content", "").strip():
                valid_files.append(f)

        if not valid_files:
            raise Exception("No valid files generated")

        self.update_state(
            state="SUCCESS",
            meta={
                "current": 100,
                "total": 100,
                "status": f"Successfully generated {len(valid_files)} files",
                "files": valid_files,
            },
        )
        return {
            "status": "success",
            "files": valid_files,
            "job_id": job_id,
        }
    except Exception as e:
        self.update_state(
            state="FAILURE",
            meta={"current": 0, "total": 100, "status": f"Generation failed: {str(e)}"},
        )
        raise


@celery_app.task(bind=True)
def deploy_infrastructure(self: Any, job_id: str, project_name: str) -> Dict[str, Any]:
    """
    Background task to deploy infrastructure using Terraform
    """
    try:
        self.update_state(
            state="PROGRESS",
            meta={"current": 0, "total": 100, "status": "Starting deployment..."},
        )

        import os
        import subprocess
        from asgiref.sync import async_to_sync

        working_dir = os.path.join(
            os.path.dirname(os.path.abspath(__file__)),
            "workspace",
            "sandboxes",
            job_id,
        )
        os.makedirs(working_dir, exist_ok=True)

        async def _run_deploy_async() -> None:
            from app_factory import db_provider
            # container_provisioner not found - skip import

            if not getattr(db_provider, "_is_initialized", False):
                await db_provider.initialize()

            job = await db_provider.get_generation_job(job_id)
            if not job or not job.get("code"):
                raise ValueError("No generated code found for this job")

            files = job["code"]
            for f in files:
                path = (
                    f.get("path") or f.get("name")
                    if isinstance(f, dict)
                    else getattr(f, "path", getattr(f, "name", ""))
                )
                content = (
                    f.get("content")
                    if isinstance(f, dict)
                    else getattr(f, "content", "")
                )
                if path and content:
                    file_path = os.path.join(working_dir, os.path.basename(path))
                    with open(file_path, "w") as f_out:
                        f_out.write(content)

            provisioner = None
            sandbox = await provisioner.provision_container(
                session_id=job_id, resources={"memory": "1g", "cpu": 1.0}
            )
            return sandbox.id

        sandbox_id = async_to_sync(_run_deploy_async)()

        env = os.environ.copy()
        env.update(
            {
                "AWS_ACCESS_KEY_ID": "test",
                "AWS_SECRET_ACCESS_KEY": "test",
                "AWS_DEFAULT_REGION": "us-east-1",
                "AWS_REGION": "us-east-1",
                "AWS_ENDPOINT_URL": "http://localhost:4566",
                "AWS_ENDPOINT_URL_S3": "http://s3.localhost.localstack.cloud:4566",
            }
        )

        self.update_state(
            state="PROGRESS",
            meta={"current": 25, "total": 100, "status": "Initializing Terraform..."},
        )
        init_result = subprocess.run(
            ["terraform", "init"],
            cwd=working_dir,
            capture_output=True,
            text=True,
            env=env,
        )
        if init_result.returncode != 0:
            raise Exception(f"Terraform init failed: {init_result.stderr}")

        self.update_state(
            state="PROGRESS",
            meta={
                "current": 50,
                "total": 100,
                "status": "Planning Terraform changes...",
            },
        )
        plan_result = subprocess.run(
            ["terraform", "plan", "-out=tfplan"],
            cwd=working_dir,
            capture_output=True,
            text=True,
            env=env,
        )
        if plan_result.returncode != 0:
            raise Exception(f"Terraform plan failed: {plan_result.stderr}")

        self.update_state(
            state="PROGRESS",
            meta={
                "current": 75,
                "total": 100,
                "status": "Applying Terraform changes...",
            },
        )
        apply_result = subprocess.run(
            ["terraform", "apply", "-auto-approve", "tfplan"],
            cwd=working_dir,
            capture_output=True,
            text=True,
            env=env,
        )
        if apply_result.returncode != 0:
            raise Exception(f"Terraform apply failed: {apply_result.stderr}")

        async def _stop_sandbox_async() -> None:
            # container_provisioner not found - skip import

            provisioner = None
            await provisioner.stop_container(sandbox_id)

        async_to_sync(_stop_sandbox_async)()

        self.update_state(
            state="SUCCESS",
            meta={
                "current": 100,
                "total": 100,
                "status": "Deployment completed successfully!",
            },
        )
        return {
            "status": "success",
            "message": "Deployment completed successfully",
            "job_id": job_id,
        }
    except Exception as e:
        self.update_state(
            state="FAILURE",
            meta={"current": 0, "total": 100, "status": f"Deployment failed: {str(e)}"},
        )
        # Attempt cleanup if sandbox was created
        if "sandbox_id" in locals():
            try:
                from asgiref.sync import async_to_sync

                async def _cleanup() -> None:
                    # sandbox_manager not available - skip cleanup
                    pass

                async_to_sync(_cleanup)()
            except Exception:
                pass
        raise


@celery_app.task(name="celery_worker.push_to_github")
def push_to_github(
    self: Any, job_id: str, repo_url: str, github_token: str, description: str
) -> Dict[str, Any]:
    """Clone repo, copy generated files, commit, and push."""
    try:
        import os
        import subprocess
        import tempfile

        self.update_state(
            state="PROGRESS",
            meta={"current": 0, "total": 100, "status": "Cloning repository..."},
        )

        # Get generated code from DB
        from app_factory import db_provider
        from asgiref.sync import async_to_sync

        if not getattr(db_provider, "_is_initialized", False):
            async_to_sync(db_provider.initialize)()

        job = async_to_sync(db_provider.get_generation_job)(job_id)
        if not job or not job.get("code"):
            raise ValueError("No generated code found for this job")

        with tempfile.TemporaryDirectory() as tmpdir:
            repo_dir = os.path.join(tmpdir, "repo")
            subprocess.run(
                ["git", "clone", f"{github_token}@{repo_url}", repo_dir],
                check=True,
                capture_output=True,
                text=True,
            )

            # Copy generated files into repo
            files = job["code"]
            for f in files:
                if isinstance(f, dict):
                    filepath = f.get("name") or f.get("path", "")
                else:
                    filepath = getattr(f, "name", getattr(f, "path", ""))
                if not filepath:
                    continue
                dest = os.path.join(repo_dir, filepath)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                # Read content from MinIO/artifact store
                try:
                    content_bytes = None
                    if isinstance(f, dict) and f.get("content"):
                        content_val = f.get("content")
                        content_bytes = (
                            content_val.encode("utf-8")
                            if isinstance(content_val, str)
                            else content_val
                        )

                    if not content_bytes:
                        from modules.artifact_store.artifact_persister import (
                            artifact_persister as persister,
                        )
                        from config.storage_config import storage_config

                        storage_path = f"sessions/{job_id}/iter_1/{filepath}"
                        content_bytes = async_to_sync(
                            persister.minio_client.download_artifact
                        )(
                            bucket_name=storage_config.MINIO_ARTIFACTS_BUCKET,
                            object_name=storage_path,
                        )

                    if content_bytes:
                        with open(dest, "wb") as fh:
                            fh.write(content_bytes)
                    else:
                        raise ValueError("No content found")
                except Exception as e:
                    logger.warning(
                        "Could not retrieve file %s from artifact store: %s",
                        filepath,
                        e,
                    )

            self.update_state(
                state="PROGRESS",
                meta={
                    "current": 60,
                    "total": 100,
                    "status": "Committing and pushing...",
                },
            )
            subprocess.run(
                ["git", "-C", repo_dir, "add", "."], check=True, capture_output=True
            )
            subprocess.run(
                [
                    "git",
                    "-C",
                    repo_dir,
                    "commit",
                    "-m",
                    description or "Auto-generated by Iacgenie",
                ],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                ["git", "-C", repo_dir, "push"], check=True, capture_output=True
            )

        self.update_state(
            state="SUCCESS",
            meta={
                "current": 100,
                "total": 100,
                "status": "Pushed to GitHub successfully!",
            },
        )
        return {"status": "success", "message": "Pushed to GitHub", "job_id": job_id}
    except Exception as e:
        self.update_state(
            state="FAILURE",
            meta={
                "current": 0,
                "total": 100,
                "status": f"GitHub push failed: {str(e)}",
            },
        )
        raise


@celery_app.task(
    bind=True,
    name="celery_worker.generate_diagram_task",
    max_retries=2,
    default_retry_delay=15,
    retry_backoff=True,
    retry_backoff_max=120,
)
def generate_diagram_task(
    self: Any, session_id: str, refined_spec: Any = None
) -> Dict[str, Any]:
    """T3: ask the diagrammer sidecar for an AWS architecture diagram.

    Stores the mxGraphModel XML in MinIO (``diagrams/<sid>/design.drawio``),
    stamps the generation-job metadata (atomic SQL-side merge), and broadcasts a
    ``diagram_ready`` WS event. HARD REQUIREMENT: a dead sidecar must NEVER
    fail or stall the session — degrade to ``diagram_status="error"`` and
    return normally. Content-level failures (missing/malformed diagram XML)
    additionally get one inline re-request of the sidecar before degrading
    (see step 4).
    """
    import httpx
    from datetime import datetime, timezone

    # ── 1. Best-effort broadcaster (narration failures are swallowed) ──
    broadcast = None
    try:
        from modules.workflow_engine.config import WorkflowConfig
        from modules.workflow_engine.redis_client import RedisClient
        from modules.workflow_engine.event_broadcast import EventBroadcastService

        redis_client = RedisClient(config=WorkflowConfig.from_env())
        redis_client.connect()
        broadcast = EventBroadcastService(redis_client=redis_client)
    except Exception as e:
        logger.warning(
            "generate_diagram_task: broadcast unavailable for session %s: %s",
            session_id,
            e,
        )

    def _notify(status: str, **extra: Any) -> None:
        if broadcast is None:
            return
        try:
            broadcast.broadcast_diagram_ready(session_id, status=status, **extra)
        except Exception as e:
            logger.warning(
                "generate_diagram_task: diagram_ready broadcast failed for "
                "session %s: %s",
                session_id,
                e,
            )

    def _stamp_error(message: str) -> Dict[str, Any]:
        """Stamp diagram_status=error + broadcast; return the task result.

        Also pops stale artifact keys so a FAILED regeneration cannot leave
        approve snapshotting a diagram key that no longer has backing data.
        """
        _stamp(
            {"diagram_status": "error", "diagram_error": message[:500]},
            pops=("diagram_artifact_key", "diagram_svg_key"),
        )
        _notify("error", error=message[:500])
        return {
            "status": "error",
            "session_id": session_id,
            "error": message[:500],
        }

    # ── 2. DB handle (lazy init, same pattern as push_to_github) ──
    from app_factory import db_provider
    from asgiref.sync import async_to_sync

    if not getattr(db_provider, "_is_initialized", False):
        try:
            async_to_sync(db_provider.initialize)()
        except Exception as e:
            logger.warning(
                "generate_diagram_task: db_provider.initialize failed: %s", e
            )

    # Worker-process DB calls go through async_to_sync, which spins a NEW
    # event loop per call; SQLAlchemy's pool then hands the NEXT call a
    # connection bound to the PREVIOUS (closed) loop -> RuntimeError
    # "Future attached to a different loop" on roughly every OTHER call
    # (probed empirically: FAIL/OK/FAIL/OK; the drift scheduler logs the
    # same failure). Retrying walks past the poisoned checkout. The
    # root-cause fix (engine/pool config for sync-task processes) is a
    # separate infra concern — do not widen scope here.
    def _db_retry(what: str, fn: Any, *args: Any) -> tuple[bool, Any]:
        """Run an ``async_to_sync`` DB call; return ``(ok, result_or_None)``."""
        for attempt in (1, 2, 3):
            try:
                return True, async_to_sync(fn)(*args)
            except Exception as exc:
                logger.warning(
                    "generate_diagram_task: %s failed for %s (attempt %d/3): %s",
                    what,
                    session_id,
                    attempt,
                    exc,
                )
                time.sleep(0.25 * attempt)
        return False, None

    job_record: Optional[Dict[str, Any]] = None
    _read_ok, job_record = _db_retry(
        "get_generation_job", db_provider.get_generation_job, session_id
    )
    if not _read_ok:
        # Unreadable row: spec resolution below falls back to the payload
        # only. Stamping stays SAFE regardless — the merge helper works
        # SQL-side against whatever the row holds (kanban t_4a784ef9), so
        # an unreadable read can never clobber pre-existing keys.
        job_record = None

    def _stamp(updates: Dict[str, Any], pops: tuple = ()) -> None:
        """Atomically merge diagram stamps into the job metadata.

        The merge happens SQL-side inside ONE UPDATE statement
        (PostgreSQLAdapter.merge_generation_job_metadata), so concurrent
        writers (coding-task finalize, approve route) can neither erase
        these keys nor have theirs erased by this writer's read-modify-write
        race window — it is gone. Bookkeeping never kills the task
        (approve-route precedent). ``pops`` removes stale keys after the
        merge (e.g. artifact keys on the error path).
        """
        try:
            _write_ok, _ = _db_retry(
                "merge_generation_job_metadata",
                db_provider.merge_generation_job_metadata,
                session_id,
                updates,
                tuple(pops),
            )
            if not _write_ok:
                logger.warning(
                    "generate_diagram_task: metadata stamp gave up for %s",
                    session_id,
                )
        except Exception as e:
            logger.warning(
                "generate_diagram_task: metadata stamp failed for %s: %s",
                session_id,
                e,
            )

    # ── 3. Spec resolution: payload first, job row fallback (D3) ──
    spec = refined_spec
    if not spec and job_record:
        raw_spec = job_record.get("refined_spec")
        if isinstance(raw_spec, str):
            try:
                raw_spec = json.loads(raw_spec)
            except Exception:
                pass
        if raw_spec:
            spec = raw_spec
        elif not spec:
            meta = _coerce_metadata_map(job_record.get("metadata"))
            spec = meta.get("refined_spec")
    if not spec:
        return _stamp_error("no refined_spec available")

    # ── 4. Generate via the sidecar ──
    # TRANSPORT failures ride the Celery retry ladder (unchanged). CONTENT
    # failures — no display_diagram tool call, or XML that still fails
    # structural validation after the repair pass — get ONE inline
    # re-request before degrading: the local diagrammer drifts on ~1/3 of
    # runs (bare mxCell fragments, unclosed/mismatched tags; T7 E2E finding,
    # kanban card t_23bc199b). request_diagram mints a fresh chat id per
    # call, so the retry is a genuinely independent sample.
    from services.aws4_styles import upgrade_aws4_xml
    from services.diagram_render import (
        audit_edge_overlaps,
        count_diagram_connections,
        normalize_drawio_document,
    )
    from services.diagram_sidecar import build_diagram_prompt, request_diagram

    timeout = float(os.getenv("DIAGRAM_TIMEOUT_SECONDS", "300"))
    try:
        content_attempts = max(1, int(os.getenv("DIAGRAM_CONTENT_ATTEMPTS", "2")))
    except ValueError:
        content_attempts = 2
    prompt = build_diagram_prompt(spec)
    document: Optional[str] = None
    content_error: Optional[str] = None
    # Best under-connected sample across attempts: (sufficient,
    # -edge_violations, edges, document). Sufficiency dominates raw edge
    # count -- a sufficient 8-component/4-edge doc must beat a poor
    # 24-component/10-edge one -- and among equally-sufficient samples the
    # one violating the hard rule least often wins (fewer overlapping
    # arrows beats more arrows).
    best: Optional[tuple[bool, int, int, str]] = None
    for attempt in range(1, content_attempts + 1):
        xml: Optional[str] = None
        try:
            xml = request_diagram(prompt, timeout_seconds=timeout)
        except (httpx.ConnectError, httpx.TimeoutException, httpx.TransportError) as exc:
            retries = self.request.retries
            if retries < self.max_retries:
                logger.warning(
                    "generate_diagram_task: sidecar unreachable for %s (retry %d): %s",
                    session_id,
                    retries,
                    exc,
                )
                raise self.retry(exc=exc)
            # Retries exhausted — degrade gracefully, never raise.
            return _stamp_error(f"diagrammer unreachable: {exc}")
        except Exception as exc:
            return _stamp_error(str(exc))

        if not xml:
            content_error = "diagrammer returned no diagram"
            logger.warning(
                "generate_diagram_task: sidecar produced no diagram for %s "
                "(content attempt %d/%d)",
                session_id,
                attempt,
                content_attempts,
            )
            continue
        try:
            # Bare ``shape=mxgraph.aws4.<service>`` styles from the LLM are
            # unregistered shape names -> draw.io falls back to plain rects
            # (no AWS logos). Rewrite them into the canonical
            # ``resourceIcon;resIcon=`` wrapper form before normalizing.
            xml = upgrade_aws4_xml(xml)
            document = normalize_drawio_document(xml)
            # Hard-rule bookkeeping: count edge-overlap violations for the
            # retry-best comparison. Guarded so audit trouble never kills
            # the task (same philosophy as _stamp best-effort helpers).
            try:
                attempt_violations = len(audit_edge_overlaps(document))
            except Exception:
                attempt_violations = 0
        except Exception as exc:
            content_error = str(exc)
            # The raw rejected output lands in the task log for prompt
            # tuning — previously only the parse error survived (card ask
            # #4). Bounded so a pathological stream cannot flood logs.
            logger.warning(
                "generate_diagram_task: rejected diagram xml for %s "
                "(content attempt %d/%d): %s\n--- raw sidecar xml ---\n%s"
                "\n--- end raw xml ---",
                session_id,
                attempt,
                content_attempts,
                exc,
                xml[:4000],
            )
            continue

        # Under-connection post-check (Bug A backstop): a structurally
        # valid document can still omit most interactions (measured: 6
        # edges for a 24-component stack). Heuristic: diagrams with >=8
        # components need edges*2 >= components; smaller diagrams are
        # exempt to avoid noise on legitimately sparse stacks.
        components, edges = count_diagram_connections(document)
        sufficient = not (components >= 8 and edges * 2 < components)
        if best is None or (
            sufficient,
            -attempt_violations,
            edges,
        ) > (best[0], best[1], best[2]):
            best = (sufficient, -attempt_violations, edges, document)
        if sufficient:
            content_error = None
            break
        # Never fail the task on content: keep sampling while budget
        # remains, then accept the best document anyway (the T3 hard
        # requirement -- worst case equals today's structural-retry cap).
        content_error = None
        logger.warning(
            "generate_diagram_task: under-connected diagram for %s "
            "(%d edges / %d components, content attempt %d/%d)",
            session_id,
            edges,
            components,
            attempt,
            content_attempts,
        )

    if document is None:
        return _stamp_error(content_error or "diagram generation failed")
    if best is not None:
        # All samples were under-connected: store the best one, not the last.
        document = best[3]

    # ── Final edge-overlap audit on the SELECTED document (hard rule:
    # arrows never overlap icons or labels). Logged, never fatal -- a
    # pathological dense diagram keeps its best-effort routes. ──
    try:
        edge_violations = len(audit_edge_overlaps(document))
    except Exception:
        edge_violations = -1
    if edge_violations > 0:
        logger.warning(
            "generate_diagram_task: diagram edge-overlap audit: %d violations for %s",
            edge_violations,
            session_id,
        )

    # ── 5. Store in MinIO (direct minio_client singleton — the persister
    # forces its own sessions/... path scheme and artifact_type whitelist).
    # Structural validation already happened in step 4 (content retry). ──
    try:
        from modules.artifact_store.minio_client import minio_client
        from config.storage_config import storage_config

        artifact_key = async_to_sync(minio_client.upload_artifact)(
            bucket_name=storage_config.MINIO_ARTIFACTS_BUCKET,
            object_name=f"diagrams/{session_id}/design.drawio",
            data=document.encode("utf-8"),
            content_type="application/xml",
        )
    except Exception as exc:
        return _stamp_error(f"artifact upload failed: {exc}")

    # Best-effort SVG preview: drawio-only is an acceptable outcome, so this
    # block has its OWN try/except and can never fail the task.
    svg_key: Optional[str] = None
    try:
        from services.diagram_render import render_svg

        svg_bytes = render_svg(document)
        svg_key = async_to_sync(minio_client.upload_artifact)(
            bucket_name=storage_config.MINIO_ARTIFACTS_BUCKET,
            object_name=f"diagrams/{session_id}/design.svg",
            data=svg_bytes,
            content_type="image/svg+xml",
        )
    except Exception as exc:
        logger.warning(
            "generate_diagram_task: svg render/upload failed for %s "
            "(drawio-only): %s",
            session_id,
            exc,
        )

    # ── 6. Stamp ready + broadcast ──
    now_iso = datetime.now(timezone.utc).isoformat()
    ready_updates: Dict[str, Any] = {
        "diagram_artifact_key": artifact_key,
        "diagram_status": "ready",
        "diagram_generated_at": now_iso,
    }
    # Stale-svg guard — a failed render must not leave the previous design's
    # svg key pointing at overwritten drawio.
    ready_pops = ["diagram_error"]
    if svg_key:
        ready_updates["diagram_svg_key"] = svg_key
    else:
        ready_pops.append("diagram_svg_key")
    _stamp(ready_updates, pops=tuple(ready_pops))
    extra = {"svg_key": svg_key} if svg_key else {}
    _notify("ready", artifact_key=artifact_key, **extra)
    try:
        result_components, result_edges = count_diagram_connections(document)
    except ValueError:
        result_components, result_edges = 0, 0
    return {
        "status": "success",
        "session_id": session_id,
        "artifact_key": artifact_key,
        "svg_key": svg_key,
        "edges": result_edges,
        "components": result_components,
        # Additive observability: edge-overlap audit count on the stored
        # document (-1 when the audit itself failed).
        "edge_violations": edge_violations,
    }


# ══ Background-task plumbing ════════════════════════════════════════════════

def _get_optional_adapter() -> Any:
    """Reach for the database adapter, or return ``None`` and say so.

    Workers boot in environments that legitimately have no database (fresh
    clones, air-gapped dry runs, unit tests), and a beat task that dies on
    connectivity is worse than one that degrades: prices stay at their previous
    snapshot, drift scans announce themselves as disabled. Initialising lazily
    here also keeps ``import celery_worker`` free of any connection attempt.
    """
    try:
        from app_factory import db_provider

        if not getattr(db_provider, "_is_initialized", False):
            asyncio.run(db_provider.initialize())
        return getattr(db_provider, "adapter", None)
    except Exception as exc:  # pragma: no cover - environment dependent
        logger.warning("background task continuing WITHOUT persistence: %s", exc)
        return None


# ── Offline-first price sync (EVOLUTION-PLAN F3.1a) ─────────────────────────

#: Offers refreshed by the daily beat: the three services the generator emits by
#: default, in the platform's home region. Kept deliberately SHORT - each bulk
#: offer is hundreds of megabytes, and a beat that times out is worse than a beat
#: that covers less. Widening this list is a data change, not a code change.
PRICE_SYNC_SERVICE_REGIONS: List[Tuple[str, str]] = [
    ("AmazonEC2", "us-east-1"),
    ("AmazonS3", "us-east-1"),
    ("AWSLambda", "us-east-1"),
]


@celery_app.task(name="celery_worker.price_sync_daily")
def price_sync_daily() -> Dict[str, Any]:
    """Refresh the versioned AWS price snapshots backing every cost estimate.

    Runs on the daily beat and writes ONE immutable snapshot per service+region;
    older snapshots stay put so past estimates remain reproducible.

    Failure policy: LOG AND SWALLOW, PER SERVICE. A DNS blip, a rate limit or an
    AWS outage must never propagate into the beat scheduler - the previous
    snapshot stays authoritative and the resolver keeps failing closed on
    anything it cannot price. The per-service result map shows exactly which
    slices went stale.
    """
    # Lazy imports: importing celery_worker must never require a database.
    from services.pricing.sync import PricingSyncError, fetch_and_ingest

    # Degrades to "parse + fingerprint, persist nothing" when no database is
    # reachable, which does not stop the remaining services from being attempted.
    adapter = _get_optional_adapter()

    results: Dict[str, Any] = {}
    for service_code, region in PRICE_SYNC_SERVICE_REGIONS:
        key = f"{service_code}:{region}"
        try:
            # fetch_and_ingest is sync-callable by design (see
            # services.pricing.sync.allow_sync_or_async): no event-loop wrangling
            # needed inside a Celery worker.
            summary = fetch_and_ingest(adapter, service_code, region)
            results[key] = {
                "status": "ok",
                "items": summary.get("items"),
                "checksum": summary.get("checksum"),
                "effective_date": summary.get("effective_date"),
            }
            logger.info(
                "price sync ok for %s: %s term(s) as of %s",
                key,
                summary.get("items"),
                summary.get("effective_date"),
            )
        except PricingSyncError as exc:
            # Expected operational failure (network / unexpected shape): the
            # previous snapshot simply remains the source of truth.
            logger.warning("price sync FAILED for %s: %s", key, exc)
            results[key] = {"status": "error", "error": str(exc)}
        except Exception as exc:  # pragma: no cover - belt and braces
            logger.exception("price sync crashed for %s", key)
            results[key] = {"status": "error", "error": repr(exc)}

    return results


# ═══════════════════════════════════════════════════════════════════════
# F1.2 — Configuration Management tasks (dedicated queue: 'cm')
# ═══════════════════════════════════════════════════════════════════════
#
# Both tasks are THIN wrappers over services.cm_runner.execute_cm_run (the
# price-sync precedent: celery_worker.py routes, services/ executes). Their only
# added responsibility is STREAMING: every progress line is published on the
# Redis job channel keyed by the RUN id, which routers/ws_pipeline.py already
# relays to browsers connected at /ws/{run_id} — so CM progress needs no
# WebSocket changes whatsoever.


def _run_cm_with_events(task_label: str, run_id: str) -> Dict[str, Any]:
    """Execute one CM run and narrate it over the workflow event bus.

    Per-task Redis client + broadcaster (generation-task precedent: nothing is
    shared between tasks, so a poisoned connection cannot bleed into the next
    run). Narration is BEST EFFORT — a Redis outage degrades the live view, it
    must never fail a run that is happily converging.
    """
    from services.cm_runner import execute_cm_run

    on_event: Optional[Callable[[str, Dict[str, Any]], None]] = None
    redis_client: Any = None
    try:
        from modules.workflow_engine.config import WorkflowConfig
        from modules.workflow_engine.event_broadcast import (
            EventType,
            EventBroadcastService,
            WorkflowEvent,
        )
        from modules.workflow_engine.redis_client import RedisClient

        redis_client = RedisClient(config=WorkflowConfig.from_env())
        redis_client.connect()
        broadcast = EventBroadcastService(redis_client=redis_client)

        def emit(event_type: Any, data: Dict[str, Any]) -> None:
            try:
                broadcast.broadcast(
                    WorkflowEvent(event_type=event_type, session_id=run_id, data=data)
                )
            except Exception as exc:  # noqa: BLE001 - narration is never fatal
                logger.debug("cm event %s dropped for %s: %s", event_type, run_id, exc)

        emit(EventType.STAGE_STARTED, {"stage": task_label, "run_id": run_id})

        def bridge(kind: str, payload: Dict[str, Any]) -> None:
            """Translate services.cm_runner events onto the workflow bus."""
            if kind == "log":
                emit(
                    EventType.LOG_ENTRY,
                    {
                        "channel": payload.get("channel", "stdout"),
                        "line": payload.get("line", ""),
                        "stage": task_label,
                    },
                )
                return
            stage_done = {
                "stage": task_label,
                "exit_code": payload.get("exit_code"),
                "run_id": run_id,
            }
            emit(EventType.STAGE_FINISHED, stage_done)
            if kind == "complete":
                emit(
                    EventType.SESSION_COMPLETE,
                    {"run_id": run_id, "exit_code": payload.get("exit_code")},
                )
            elif kind == "failed":
                emit(
                    EventType.SESSION_FAILED,
                    {
                        "run_id": run_id,
                        "exit_code": payload.get("exit_code"),
                        "error": payload.get("error"),
                    },
                )

        on_event = bridge
    except Exception as exc:  # noqa: BLE001 - run WITHOUT live narration
        logger.warning(
            "cm task %s running without event streaming (redis unavailable): %s",
            task_label,
            exc,
        )
        redis_client = None

    try:
        # Sync task, async executor: asyncio.run bridges them (price-sync style),
        # and execute_cm_run itself pushes the blocking container work onto a
        # thread so this worker's loop stays responsive.
        summary = asyncio.run(execute_cm_run(run_id, on_event=on_event))
        logger.info(
            "cm task %s finished for run %s: %s",
            task_label,
            run_id,
            summary.get("status"),
        )
        return summary
    except Exception as exc:  # noqa: BLE001 - a crashed task is a REPORTED task
        logger.exception("cm task %s crashed for run %s", task_label, run_id)
        if on_event is not None:
            try:
                on_event("failed", {"run_id": run_id, "error": str(exc)[:512]})
            except Exception:  # noqa: BLE001
                logger.debug("cm crash event dropped for %s", run_id)
        return {"run_id": run_id, "status": "failed", "error": repr(exc)}
    finally:
        if redis_client is not None:
            try:
                redis_client.disconnect()
            except Exception:  # noqa: BLE001 - teardown is best effort
                logger.debug("cm redis disconnect failed for %s", run_id)


@celery_app.task(bind=True, name="celery_worker.cm_converge", max_retries=0)
def cm_converge(self: Any, run_id: str) -> Dict[str, Any]:
    """Apply configuration management to a project binding.

    NO AUTO-RETRY BY DESIGN: converge mutates remote state; a blind retry after a
    partial apply is unsafe (a half-configured fleet is worse than a failed one).
    Operators re-fire from the API once the cause is understood.
    """
    del self  # bound but deliberately unused - retries are OFF for this task
    return _run_cm_with_events("cm_converge", run_id)


@celery_app.task(
    bind=True,
    name="celery_worker.cm_verify",
    max_retries=2,
    retry_backoff=True,
    retry_backoff_max=120,
)
def cm_verify(self: Any, run_id: str) -> Dict[str, Any]:
    """Idempotent compliance/idempotence check for a project binding.

    Side-effect-free (check-mode), so TRANSIENT docker/redis faults ARE safely
    retried — unlike cm_converge. A retry re-enters the same run row, which is
    precisely what an idempotent verifier wants.
    """
    del self  # bound; retry policy lives in the decorator, not by hand
    return _run_cm_with_events("cm_verify", run_id)


@celery_app.task(
    bind=True,
    name="celery_worker.gate_run",
    max_retries=2,
    retry_backoff=True,
    retry_backoff_max=120,
)
def gate_run(
    self: Any,
    workspace_path: str,
    severity: Optional[str] = None,
    category: Optional[str] = None,
    bundle: Optional[str] = None,
    kinds: Optional[list] = None,
    include_g3: bool = False,
    destroy_confirmed: bool = False,
) -> Dict[str, Any]:
    """Run the deterministic G1/G2 gates over a materialised workspace (F7.4), plus opt-in G3 (F7.5).

    Side-effect-free (read-only judgement of files + runner containers), so
    transient docker/broker faults ARE safely retried — same doctrine as
    cm_verify. The F7.3 proposal flow calls this to populate a proposal's
    gate checklist; the API can equally call the engine in-process.
    ``include_g3`` adds the semantic plan check (a real ``tofu plan``, so it is
    opted into rather than assumed); ``destroy_confirmed`` records that an
    administrator typed the destroy acknowledgement — it discloses, it does not
    authorise the apply.
    """
    del self  # bound; retry policy lives in the decorator, not by hand
    from services.gates import run_gates, serialise_reports  # lazy: keeps worker imports lean

    reports = run_gates(
        workspace_path,
        kinds=kinds,
        severity=severity,
        category=category,
        bundle=bundle,
        include_g3=include_g3,
        destroy_confirmed=destroy_confirmed,
    )
    return serialise_reports(reports)


@celery_app.task(
    bind=True,
    name="celery_worker.sandbox_apply_smoke",
    max_retries=0,
)
def sandbox_apply_smoke(
    self: Any,
    workspace_path: str,
    diff: Optional[str] = None,
    proposal_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Run the G4 sandbox gate over a materialised workspace (F7.6).

    Applies the candidate in an ephemeral Floci sandbox (sim_profiles honesty
    guard + sim_lifecycle verification/teardown), smoke-tests every created
    resource with real emulator probes, destroys the sandbox automatically and
    proves emptiness — then optionally ATTACHES the verdict to a remediation
    proposal (``gate_results``; attachment failure is disclosed, never fatal).

    Unlike :func:`gate_run` this task sets ``max_retries=0`` ON PURPOSE: an
    apply is a MUTATING act against the emulator namespace, and blind retries
    would multiply side effects while obscuring which run produced the verdict.
    Every invocation gets a fresh uniquely-named sandbox, so a RE-REQUEST by
    the caller is always safe — but the worker never re-requests on its own.
    The async engine runs on a private event loop (``asyncio.run``); the Celery
    prefork worker hosts no loop of its own, so this is conflict-free.
    """
    del self  # bound; retry policy lives in the decorator, not by hand
    import asyncio  # lazy: only this task needs the loop wrangler

    from services.gates import run_g4_with_attachment  # lazy: keeps worker imports lean

    return asyncio.run(run_g4_with_attachment(workspace_path, diff=diff, proposal_id=proposal_id))


# ══ Continuous drift detection (EVOLUTION-PLAN F2.4, Layer A) ═══════════════

#: Period of the sweeping beat. Deliberately FINER than the fastest legal cadence
#: (one hour): the sweep only ASKS which workspaces are due, it does not decide
#: cadence, so a project narrowing its interval is respected within minutes
#: without editing a schedule or redeploying a worker.
DRIFT_SWEEP_MINUTES = "*/5"

#: Self-imposed lease on one sweep. A sweep that outlives its lease is obsolete -
#: the next tick recomputes what is due anyway - so letting it expire stops a slow
#: broker from stacking duplicates of the same work.
DRIFT_SWEEP_LEASE_SECONDS = 600


#: Registered beat entries. Declared as data (mirroring PRICE_SYNC_SERVICE_REGIONS)
#: so the schedule is inspectable by tests and printable in a startup log rather
#: than buried inside imperative ``add_periodic_task`` calls.
DRIFT_BEAT_SCHEDULE: Dict[str, Dict[str, Any]] = {
    "drift-scan-all": {
        "task": "celery_worker.drift_scan_all",
        "schedule": crontab(minute=DRIFT_SWEEP_MINUTES),
        "options": {"expires": DRIFT_SWEEP_LEASE_SECONDS},
    },
}

#: Registered beat entries for the F2.3 state-version retention sweep. Declared
#: as DATA (same habit as DRIFT_BEAT_SCHEDULE) so the cadence is inspectable by
#: tests and printable at startup instead of hiding in imperative calls.
#:
#: Cadence: nightly, at 02:17 UTC. Off the hour ON PURPOSE - the top of every
#: hour is when the rest of the fleet fires, and a prune that deletes thousands
#: of ledger rows should not compete with them for the same database. The lease
#: stops a slow sweep from stacking duplicates when the broker is unhappy.
STATE_RETENTION_HOUR = 2
STATE_RETENTION_MINUTE = 17
STATE_RETENTION_LEASE_SECONDS = 3600

STATE_BEAT_SCHEDULE: Dict[str, Dict[str, Any]] = {
    "state-retention-cleanup": {
        "task": "celery_worker.state_retention_cleanup",
        "schedule": crontab(hour=STATE_RETENTION_HOUR, minute=STATE_RETENTION_MINUTE),
        "options": {"expires": STATE_RETENTION_LEASE_SECONDS},
    },
}

#: Registered beat entries for the F2.7 configuration-management drift sweep
#: (Layer B). Declared as DATA (same habit as DRIFT_BEAT_SCHEDULE) so the cadence
#: is inspectable by tests and printable at startup.
#:
#: TEN minutes, coarser than Layer A's five: a CM verify boots a runner container
#: and talks to real nodes, so the sweep only needs to notice lateness soon
#: enough that a narrowing ``drift_interval_hours`` is honoured within minutes.
CM_DRIFT_SWEEP_MINUTES = "*/10"

#: Self-imposed lease on one CM sweep (same reasoning as DRIFT_SWEEP_LEASE_SECONDS).
CM_DRIFT_SWEEP_LEASE_SECONDS = 600

#: Master switch. Defaults ON: enabling drift detection is the product's premise,
#: and an operator who wants it off says so explicitly. Accepted falsy spellings
#: are the ones the rest of this repo's env parsing honours.
CM_DRIFT_ENABLED_ENV = "CM_DRIFT_ENABLED"

#: Fleet-wide default cadence, overridden per binding by
#: ``cm_bindings.config.drift_interval_hours``. Matches Layer A's 24h.
CM_DRIFT_INTERVAL_ENV = "CM_DRIFT_INTERVAL_HOURS"
CM_DRIFT_DEFAULT_INTERVAL_HOURS = 24.0

#: Deterministic per-binding spread (minutes), mirroring Layer A's jitter so a
#: fleet provisioned together does not become due together forever.
CM_DRIFT_JITTER_MINUTES = 30

CM_DRIFT_BEAT_SCHEDULE: Dict[str, Dict[str, Any]] = {
    "cm-drift-sweep": {
        "task": "celery_worker.cm_drift_sweep_all",
        "schedule": crontab(minute=CM_DRIFT_SWEEP_MINUTES),
        "options": {"expires": CM_DRIFT_SWEEP_LEASE_SECONDS},
    },
}

# MERGED, not reassigned: parallel workstreams register their own beats, and a
# plain second assignment would silently unregister the drift sweeps.
celery_app.conf.beat_schedule = {
    **DRIFT_BEAT_SCHEDULE,
    **STATE_BEAT_SCHEDULE,
    **CM_DRIFT_BEAT_SCHEDULE,
}


#: Dedicated queue for drift probing. Kept separate from the generative queues
#: so a slow provider call cannot starve pipeline work, and so `inspect queued`
#: answers "is drift backing up?" on its own. Mirrors the repo habit of one
#: named queue per concern (``generations`` / ``pipeline_phases`` / ``cm``).
DRIFT_TASK_QUEUE = "drift"

# MERGED onto the task_routes already declared in celery_app.conf.update() above,
# for the same reason beat_schedule is merged: a plain assignment would silently
# unregister the pipeline, generation and CM routes.
#
# Routing BOTH drift tasks HERE rather than passing ``queue=`` at the dispatch
# sites is deliberate. ``drift_scan_all`` is published by BEAT, not by our code,
# so a call-site keyword argument could never cover it; declaring it once makes
# ``task_routes`` the single source of truth for the sweep AND for the per-
# workspace fan-out it spawns. Consumers opt in with ``-Q ...,drift`` (compose
# worker, k8s worker-deployment) - an unrouted drift task accumulates in
# ``default`` forever, which is precisely the defect this closes.
celery_app.conf.task_routes = {
    **(celery_app.conf.task_routes or {}),
    "celery_worker.drift_scan_all": {"queue": DRIFT_TASK_QUEUE},
    "celery_worker.drift_scan_workspace": {"queue": DRIFT_TASK_QUEUE},
    # F2.7 Layer B rides the CM QUEUE, not the drift one: a CM probe boots a
    # runner image and SSHes to managed nodes, which is exactly the workload the
    # ``cm`` lane was carved out for. Sending it to ``drift`` would contend with
    # provider API calls for slots and blur "is CM backing up?" into "is tofu
    # backing up?".
    "celery_worker.cm_drift_sweep_all": {"queue": "cm"},
    "celery_worker.cm_drift_probe_binding": {"queue": "cm"},
    # B-1/B-2 (kanban t_a741618b): the whole remediation loop rides the DRIFT
    # queue. ``drift`` is the only subscribed queue with a tofu-execution
    # semantic (apply is the mutating sibling of the refresh-only drift probes),
    # and every deployment that runs the drift lane ALREADY subscribes to it -
    # no compose/Ansible prerequisite. Unrouted, these tasks would strand on the
    # default "celery" queue that NOBODY subscribes to: a silent black hole that
    # is exactly why drafting may appear never to run in standard deployments.
    "celery_worker.remediation_apply": {"queue": DRIFT_TASK_QUEUE},
    "celery_worker.remediation_draft": {"queue": DRIFT_TASK_QUEUE},
    "celery_worker.remediation_critique": {"queue": DRIFT_TASK_QUEUE},
}


@celery_app.task(name="celery_worker.state_retention_cleanup")
def state_retention_cleanup() -> Dict[str, Any]:
    """Prune state snapshots past their retention horizon (F2.3, nightly).

    Delegates the whole policy to
    :meth:`services.state_versions.StateVersionsService.run_retention_cleanup`
    (30 days daily + twelve monthly anchors) and reports its tally. Contained BY
    DEFINITION: a missing table, an unreachable bucket or a dead database comes
    back as a summary with ``errors`` counted, never as a propagated exception -
    one bad night of pruning must not show up as a red beat, and the next tick
    simply reconsiders everything that is still overdue.

    Queuing note: this task is deliberately left UNROUTED, so it rides the
    default queue. Named queues (``generations``, ``pipeline_phases``, ``cm``,
    ``drift``) exist for the latency-sensitive concerns; inventing a
    ``maintenance`` queue here would strand the task on workers that never
    subscribe to it. Caveat carried forward from F2.4: deployments that launch
    the worker with an explicit ``-Q`` list will not drain ``default``, so
    widening that list is a prerequisite for this task, not something added
    here.
    """
    try:
        from services.state_versions import state_versions_service

        result = asyncio.run(state_versions_service.run_retention_cleanup())
        logger.info("state retention cleanup: %s", result)
        return result
    except Exception as exc:  # noqa: BLE001 - housekeeping never reddens the beat
        logger.warning("state retention cleanup failed: %s", exc)
        return {"deleted": 0, "archived": 0, "errors": 1, "error": str(exc)}


def _get_drift_runner() -> Any:
    """Fresh :class:`~services.tofu_runner.TofuRunner` for one drift probe.

    Constructed per scan rather than shared: the runner binds a concurrency
    semaphore and per-session locks to a single event loop, and every Celery task
    here drives its own loop via :func:`asyncio.run`. Sharing one instance across
    loops would hand locks to a loop that has already finished.
    """
    from services.tofu_runner import TofuRunner

    return TofuRunner()


async def _persist_drift_events(**kwargs: Any) -> int:
    """Normalizer hook handed to :func:`scan_one_workspace` (EVOLUTION-PLAN F2.5).

    Thin by intention: the worker OWNS the event loop and the adapter, the
    SERVICE owns the parsing and the SQL. Keeping this a named function rather
    than a lambda is what lets a test swap the whole normalization step out, and
    the LOCAL import keeps ``celery_worker`` import-light exactly like the
    scheduler import above it (a broker-less lint run must not pay for the drift
    parser it never calls).
    """
    from services.drift.events import record_events_for_scan

    return await record_events_for_scan(**kwargs)


@celery_app.task(name="celery_worker.drift_scan_workspace")
def drift_scan_workspace(workspace_info: Dict[str, Any]) -> Dict[str, Any]:
    """Probe ONE sandbox for drift and record the verdict.

    Enqueued by :func:`drift_scan_all` with a staggered countdown. The whole body
    is contained: a missing binary, a timeout or a dead database surfaces as a
    ``failed`` summary, never as a propagated exception, because one unhealthy
    sandbox must not show up as a red beat.
    """
    from services.drift.scheduler import scan_one_workspace

    payload = workspace_info if isinstance(workspace_info, dict) else {}
    workspace_id = str(payload.get("workspace_id") or "")
    if not workspace_id:
        logger.warning("drift scan skipped: payload carries no workspace_id")
        return {"status": "skipped", "error": "missing workspace_id"}

    # Caller-owned sink for the plan text (F2.5): the probe harvests whatever the
    # runner exposed and the normalizer consumes it immediately. Deliberately NOT
    # returned in the task result - a plan is megabytes and the broker is not a
    # log store.
    plan_capture: List[str] = []

    try:
        summary = asyncio.run(
            scan_one_workspace(
                workspace_id=workspace_id,
                project_id=payload.get("project_id"),
                runner=_get_drift_runner(),
                db=_get_optional_adapter(),
                now=datetime.now(timezone.utc),
                plan_capture=plan_capture,
                normalizer=_persist_drift_events,
            )
        )
    except Exception as exc:  # pragma: no cover - belt and braces
        logger.warning("drift scan crashed for %s: %s", workspace_id, exc)
        return {"workspace_id": workspace_id, "status": "failed", "error": str(exc)}

    logger.info(
        "drift scan %s -> %s (exit=%s persisted=%s scan=%s)",
        workspace_id,
        summary.get("classification"),
        summary.get("exit_code"),
        summary.get("persisted"),
        summary.get("scan_id"),
    )
    return summary


@celery_app.task(name="celery_worker.drift_scan_all")
def drift_scan_all() -> Dict[str, Any]:
    """Periodic sweep: identify due workspaces, enqueue individual scans.

    Two-phase on purpose. This task decides WHO is due and WHEN each may start;
    the probing itself happens in ``drift_scan_workspace`` so a slow provider call
    occupies one task slot instead of the beat dispatcher, and so retries and
    observability attach to a sandbox rather than to the fleet.

    Scans are SPREAD across the shortest cadence in the batch: a fleet born
    together becomes due together, and a hundred simultaneous refresh-only plans
    meet rate limits, retry storms and a burst of alarming-but-artificial drift.

    Failure policy: LOG AND SWALLOW. An unreachable broker or a confused database
    empties this sweep and leaves the next tick to try again - the previous scan
    history stays authoritative either way.
    """
    from services.drift.scheduler import (
        calculate_stagger_delay,
        enumerate_due_workspaces,
        stagger_window_seconds,
    )

    try:
        adapter = _get_optional_adapter()
        due = enumerate_due_workspaces(adapter, now=datetime.now(timezone.utc))
    except Exception as exc:  # noqa: BLE001 - a sweep is disposable, the beat is not
        logger.warning("drift sweep aborted, nothing enqueued: %s", exc)
        return {}

    results: Dict[str, Any] = {}
    window_seconds = stagger_window_seconds(
        [float(entry.get("interval_hours") or 0.0) for entry in due]
    )

    for index, entry in enumerate(due):
        workspace_id = str(entry.get("workspace_id") or "")
        if not workspace_id:
            continue
        try:
            delay = calculate_stagger_delay(
                entry.get("next_scan_after"),
                index=index,
                count=len(due),
                window_seconds=window_seconds,
            )
            drift_scan_workspace.apply_async(args=(entry,), countdown=delay)
        except Exception as exc:  # noqa: BLE001 - queue the rest regardless
            logger.warning("could not queue drift scan for %s: %s", workspace_id, exc)
            results[workspace_id] = {"enqueued": False, "error": str(exc)}
            continue
        results[workspace_id] = {"enqueued": True, "delay": delay}

    if results:
        logger.info(
            "drift sweep queued %s scan(s) across a %.0fs window",
            len(results),
            window_seconds,
        )

    # Layer B (kanban t_e3af9830): CM drift verify runs ride ALONGSIDE the
    # Layer A sweep on the same beat. Guarded by the master kill switch
    # (IACGENIE_DRIFT_LAYER_B) and wrapped so a broken Layer B lane can NEVER
    # colour the Layer A results above (doctrine 2): the summary is logged,
    # the returned shape - a CONTRACT asserted by tests - stays untouched.
    # Per-project eligibility (projects.cm_drift_enabled, migration 057) and
    # the pre-migration degradation live inside schedule_layer_b_scans.
    try:
        from services.drift.scheduler import (
            _complete,
            layer_b_master_enabled,
            schedule_layer_b_scans,
        )

        if layer_b_master_enabled():
            layer_b_summary = _complete(schedule_layer_b_scans(adapter))
            logger.info(
                "layer B drift sweep: scanned=%s enqueued=%s skipped=%s",
                layer_b_summary.get("scanned"),
                layer_b_summary.get("enqueued"),
                layer_b_summary.get("skipped"),
            )
    except Exception as exc:  # noqa: BLE001 - Layer A already reported; Layer B is a guest
        logger.warning("layer B drift sweep failed (Layer A unaffected): %s", exc)

    return results


# ══ Configuration-management drift (EVOLUTION-PLAN F2.7, Layer B) ═══════════

#: Enabled bindings, minimal projection. ``enabled`` is filtered in SQL rather
#: than here: a disabled binding is not a cadence question, it is a prohibition,
#: and pulling every row into the worker to re-refuse them wastes the sweep.
CM_DRIFT_BINDINGS_SQL = (
    "SELECT id, project_id, cm_type, config FROM cm_bindings WHERE enabled = TRUE"
)

#: Last Layer-B observation per binding. ``workspace_id`` is the BINDING id for
#: Layer-B rows (see services/drift/cm_events.py), which is why this query names
#: that column rather than a CM-specific one.
CM_DRIFT_LAST_PROBE_SQL = (
    "SELECT MAX(finished_at) AS last_finished FROM drift_scans "
    "WHERE layer = 'b' AND workspace_id = %(binding_id)s"
)

#: The queued probe itself. Column list checked against migration 017 (plus the
#: 020 ``mechanism`` addition, which is NULLable and therefore omitted):
#: ``kind``/``status`` are CHECK-constrained vocabularies and both values used
#: here ('verify', 'queued') are members. ``created_by`` says WHO asked so an
#: operator reading run history can tell a machine-initiated probe from their own.
CM_DRIFT_INSERT_RUN_SQL = (
    "INSERT INTO cm_runs (id, project_id, binding_id, kind, status, created_by, "
    "created_at) VALUES (%(id)s, %(project_id)s, %(binding_id)s, 'verify', "
    "'queued', 'cm-drift', CURRENT_TIMESTAMP)"
)


def _cm_drift_truthy(raw: Any) -> bool:
    """Env-var booleans, spelled the way this repo spells them everywhere else."""
    text = str(raw if raw is not None else "").strip().lower()
    if not text:
        return True
    return text not in {"0", "false", "no", "off"}


def _cm_drift_positive_float(value: Any, fallback: float) -> float:
    """Cadence coercion refusing zeros, negatives and noise (NaN/inf included)."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(number) or number <= 0.0:
        return fallback
    return number


def cm_drift_enabled() -> bool:
    """Master switch for the whole Layer-B lane (default ON)."""
    return _cm_drift_truthy(os.environ.get(CM_DRIFT_ENABLED_ENV))


def cm_drift_default_interval_hours() -> float:
    """Fleet-wide default cadence, or 24h when the env says something odd."""
    return _cm_drift_positive_float(
        os.environ.get(CM_DRIFT_INTERVAL_ENV), CM_DRIFT_DEFAULT_INTERVAL_HOURS
    )


def cm_drift_interval_hours(binding: Mapping[str, Any]) -> float:
    """THIS binding's cadence: ``config.drift_interval_hours`` or the default.

    A per-project/per-binding override is the difference between a sweep that
    respects an operator's tuning and one that ignores it. Junk in the config
    cell falls back to the default rather than disabling the binding: a
    mistyped number should not silently switch monitoring off.
    """
    config = binding.get("config") if isinstance(binding, Mapping) else None
    if isinstance(config, (bytes, bytearray)):
        config = config.decode("utf-8", "replace")
    if isinstance(config, str):
        try:
            config = json.loads(config)
        except (TypeError, ValueError):
            config = None
    if not isinstance(config, Mapping):
        return cm_drift_default_interval_hours()
    return _cm_drift_positive_float(
        config.get("drift_interval_hours"), cm_drift_default_interval_hours()
    )


def cm_drift_is_due(
    binding: Mapping[str, Any],
    last_finished: Any,
    now: datetime,
) -> Tuple[bool, str]:
    """Is this binding due for a CM probe, and when does it next come due?

    Derived from the LEDGER, never from a stored deadline (Layer A's third
    doctrine): lose the schedule, restart the worker, widen the interval and the
    answer stays correct, because ``drift_scans`` is the only memory. A binding
    that has never been probed is due immediately, with no deadline to quote.

    Jitter is HASH-DERIVED per binding id, so a fleet provisioned together does
    not become due together forever, and the offset survives restarts.
    """
    from services.drift.scheduler import _as_utc, _deterministic_jitter_minutes

    binding_id = str((binding or {}).get("id") or "").strip()
    interval = cm_drift_interval_hours(binding)
    finished = _as_utc(last_finished)
    if finished is None:
        return True, ""
    jitter = _deterministic_jitter_minutes(binding_id, CM_DRIFT_JITTER_MINUTES)
    next_due = finished + timedelta(hours=interval, minutes=jitter)
    moment = _as_utc(now) or datetime.now(timezone.utc)
    return moment >= next_due, next_due.isoformat()


def _cm_drift_rows(result: Any) -> List[Any]:
    """Driver-result -> rows, delegating to the schedulers' tolerant reader."""
    from services.drift.scheduler import _rows

    return _rows(result)


def _cm_drift_read(adapter: Any, sql: str, params: Optional[Dict[str, Any]] = None) -> List[Any]:
    """Synchronous read through whichever verb the adapter exposes."""
    from services.drift.scheduler import _select

    return _select(adapter, sql, params or {})


async def _insert_cm_drift_run(
    adapter: Any,
    binding: Mapping[str, Any],
    run_id: str,
) -> Dict[str, Any]:
    """Persist the queued verify run for one binding (audit row BEFORE dispatch)."""
    from services.drift.scheduler import _execute_write

    await _execute_write(
        adapter,
        CM_DRIFT_INSERT_RUN_SQL,
        {
            "id": run_id,
            "project_id": str(binding.get("project_id") or "").strip() or None,
            "binding_id": str(binding.get("id") or "").strip(),
        },
    )
    return {
        "id": run_id,
        "project_id": binding.get("project_id"),
        "binding_id": binding.get("id"),
        "kind": "verify",
        "status": "queued",
    }


def _enqueue_cm_probe(adapter: Any, binding: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """Create ONE queued verify run for ``binding`` and hand it to ``cm_verify``.

    The run row is written FIRST so a broker hiccup leaves auditable evidence of
    the attempt instead of a mystery, and so the next sweep reconsiders the
    binding (no Layer-B ledger row exists yet, therefore it is still due).

    Returns the run descriptor, or ``None`` when the row could not be written -
    callers count the shortfall rather than raising, because one stubborn
    binding must not empty a sweep.
    """
    from services.cm_runner import new_run_id
    from services.drift.scheduler import _complete

    binding_id = str((binding or {}).get("id") or "").strip()
    if not binding_id:
        logger.debug("cm drift probe skipped: binding carries no id")
        return None

    try:
        run = _complete(_insert_cm_drift_run(adapter, binding, new_run_id()))
    except Exception as exc:  # noqa: BLE001 - a dead store degrades, never explodes
        logger.warning("cm drift run for %s could not be recorded: %s", binding_id, exc)
        return None

    try:
        cm_verify.delay(run["id"])
    except Exception as exc:  # noqa: BLE001 - the row stands; the next tick retries
        logger.warning("cm drift verify for %s could not be queued: %s", binding_id, exc)
        return None
    return run


@celery_app.task(name="celery_worker.cm_drift_probe_binding")
def cm_drift_probe_binding(binding_id: str) -> Dict[str, Any]:
    """Probe ONE binding on demand, IGNORING its cadence (F2.7).

    The API/on-demand path: an operator who pressed the button wants an answer
    now, not when the sweep next notices. A ghost binding (deleted row, wrong
    shard) answers ``{'status': 'skipped'}`` rather than raising - a retry storm
    over a row that no longer exists helps nobody.
    """
    wanted = str(binding_id or "").strip()
    if not wanted:
        return {"status": "skipped", "reason": "binding_id_required"}

    try:
        adapter = _get_optional_adapter()
        rows = _cm_drift_read(
            adapter,
            "SELECT id, project_id, cm_type, config FROM cm_bindings "
            "WHERE id = %(binding_id)s AND enabled = TRUE",
            {"binding_id": wanted},
        )
    except Exception as exc:  # noqa: BLE001 - the beat survives its own surprises
        logger.warning("cm drift probe for %s aborted: %s", wanted, exc)
        return {"status": "skipped", "reason": "lookup_failed", "binding_id": wanted}

    if not rows:
        logger.info("cm drift probe for %s skipped: no enabled binding", wanted)
        return {"status": "skipped", "reason": "binding_not_found", "binding_id": wanted}

    from services.drift.scheduler import _row_mapper

    binding = _row_mapper(("id", "project_id", "cm_type", "config"))(rows[0])
    run = _enqueue_cm_probe(adapter, binding)
    if run is None:
        return {"status": "skipped", "reason": "enqueue_failed", "binding_id": wanted}
    logger.info("cm drift probe queued for %s (run %s)", wanted, run.get("id"))
    return {"status": "queued", "binding_id": wanted, "run_id": run.get("id")}


@celery_app.task(name="celery_worker.cm_drift_sweep_all")
def cm_drift_sweep_all() -> Dict[str, Any]:
    """Periodic sweep: which ENABLED bindings are due for a CM verify?

    Mirror of :func:`drift_scan_all` with the subject changed from sandboxes to
    configuration-management bindings. Two-phase for the same reason: this task
    decides WHO is due, ``cm_drift_probe_binding`` does the work, so a slow
    runner container occupies one task slot instead of the beat dispatcher.

    Failure policy: LOG AND SWALLOW. An unreachable broker or database empties
    this sweep and leaves the next tick to try again - the ledger stays
    authoritative either way, and cadence is derived from it rather than stored.
    """
    if not cm_drift_enabled():
        logger.debug("cm drift sweep skipped: %s is off", CM_DRIFT_ENABLED_ENV)
        return {"skipped": "disabled"}

    try:
        adapter = _get_optional_adapter()
        rows = _cm_drift_read(adapter, CM_DRIFT_BINDINGS_SQL)
    except Exception as exc:  # noqa: BLE001 - a sweep is disposable, the beat is not
        logger.warning("cm drift sweep aborted, nothing enqueued: %s", exc)
        return {"bindings": 0, "due": 0, "enqueued": 0, "error": str(exc)}

    from services.drift.scheduler import _row_mapper

    read_row = _row_mapper(("id", "project_id", "cm_type", "config"))
    # Named-column read: a driver may hand back a tuple for ``SELECT MAX(...)``,
    # and indexing it by eye is how a timestamp turns into a list.
    read_history = _row_mapper(("last_finished",))
    moment = datetime.now(timezone.utc)
    results: Dict[str, Any] = {}
    due_count = 0

    for row in _cm_drift_rows(rows):
        binding = read_row(row)
        binding_id = str(binding.get("id") or "").strip()
        if not binding_id:
            continue
        try:
            history = _cm_drift_read(
                adapter, CM_DRIFT_LAST_PROBE_SQL, {"binding_id": binding_id}
            )
            last_finished = (
                read_history(history[0])["last_finished"] if history else None
            )
            is_due, next_due = cm_drift_is_due(binding, last_finished, moment)
        except Exception as exc:  # noqa: BLE001 - queue the rest regardless
            logger.warning("cm drift cadence for %s could not be read: %s", binding_id, exc)
            results[binding_id] = {"enqueued": False, "error": str(exc)}
            continue

        if not is_due:
            results[binding_id] = {"enqueued": False, "next_due": next_due}
            continue

        due_count += 1
        run = _enqueue_cm_probe(adapter, binding)
        results[binding_id] = (
            {"enqueued": True, "run_id": run.get("id")} if run else {"enqueued": False}
        )

    enqueued = sum(1 for entry in results.values() if entry.get("enqueued"))
    logger.info(
        "cm drift sweep inspected %s binding(s), %s due, %s queued",
        len(results),
        due_count,
        enqueued,
    )
    return {
        "bindings": len(results),
        "due": due_count,
        "enqueued": enqueued,
        "results": results,
    }


# ══ Layer-B shadow infrastructure (EVOLUTION-PLAN F2.9) ════════════════════

#: Minute of every hour the shadow sweep fires. Off the top of the hour ON
#: PURPOSE (Layer A ticks every fifth minute, the CM sweep every tenth) so a
#: paginated Config walk never competes with the launches it would otherwise
#: coincide with, and hourly rather than Layer A's cadence because an inventory
#: baseline ages slowly: nothing about a console-created bucket gets more shadowy
#: by the minute.
SHADOW_INFRA_SWEEP_MINUTE = 15

#: Self-imposed lease on one sweep (same reasoning as DRIFT_SWEEP_LEASE_SECONDS,
#: doubled: a multi-region inventory pull is slower than a refresh-only plan).
SHADOW_INFRA_SWEEP_LEASE_SECONDS = 1800

#: Countdown before a CRASHED shadow scan is retried. The service degrades
#: internally, so reaching this path means something genuinely unexpected.
SHADOW_INFRA_RETRY_SECONDS = 120

#: Schedule rows, minimal projection. ``layers_enabled`` is decoded in PYTHON
#: rather than with a JSON operator: the column is JSON on PostgreSQL and TEXT on
#: the sqlite deployments used in development, and one portable read serves both.
SHADOW_INFRA_SCHEDULES_SQL = (
    "SELECT project_id, layers_enabled, enabled FROM monitoring_schedules"
)

#: Registered beat entries for the F2.9 Layer-B shadow sweep. Declared as DATA
#: (same habit as DRIFT_BEAT_SCHEDULE / CM_DRIFT_BEAT_SCHEDULE) so the cadence is
#: inspectable by tests and printable at startup.
SHADOW_INFRA_BEAT_SCHEDULE: Dict[str, Dict[str, Any]] = {
    "shadow-infra-hourly": {
        "task": "celery_worker.shadow_infra_sweep_all",
        "schedule": crontab(minute=SHADOW_INFRA_SWEEP_MINUTE),
        "options": {"expires": SHADOW_INFRA_SWEEP_LEASE_SECONDS},
    },
}

# MERGED, not reassigned - twice over: parallel workstreams register their own
# beats/routes, and a plain assignment would silently unregister them.
celery_app.conf.beat_schedule = {
    **(celery_app.conf.beat_schedule or {}),
    **SHADOW_INFRA_BEAT_SCHEDULE,
}

# Merged onto the drift routes for the same reason. BOTH tasks ride the ``drift``
# lane: a shadow scan spends its wall clock waiting on cloud APIs exactly like a
# refresh-only plan does, so sharing the lane isolates neither and saves a
# consumer pool. Routing at DISPATCH time would be wrong for the same reason
# ``drift_scan_all`` is routed here - the sweep is published BY BEAT.
celery_app.conf.task_routes = {
    **(celery_app.conf.task_routes or {}),
    "celery_worker.shadow_infra_detect": {"queue": DRIFT_TASK_QUEUE},
    "celery_worker.shadow_infra_sweep_all": {"queue": DRIFT_TASK_QUEUE},
}


def _shadow_infra_layer_b_projects(adapter: Any) -> Set[str]:
    """Projects whose monitoring schedule turned Layer B ON (default: nobody).

    ``monitoring_schedules.layers_enabled.layer_b`` defaults FALSE (migration
    021), so an installation that never opted in contributes nothing and this
    sweep enqueues nothing - the feature stays genuinely optional rather than
    becoming ambient load on every deployment.

    A schedule that is DISABLED suppresses its project outright, mirroring
    :func:`services.drift.scheduler._load_schedules`: falling back to defaults
    for a project that switched monitoring off would resurrect the work the
    operator cancelled.
    """
    from services.drift.scheduler import _as_mapping, _row_mapper, _select

    if adapter is None:
        return set()

    read_row = _row_mapper(("project_id", "layers_enabled", "enabled"))
    participating: Set[str] = set()
    for row in _select(adapter, SHADOW_INFRA_SCHEDULES_SQL):
        record = read_row(row)
        project_id = str(record.get("project_id") or "").strip()
        if not project_id or not record.get("enabled"):
            continue
        if _as_mapping(record.get("layers_enabled")).get("layer_b"):
            participating.add(project_id)
    return participating


def _shadow_infra_targets(adapter: Any) -> List[Dict[str, str]]:
    """Sandboxes belonging to a Layer-B-enabled project.

    Pairing comes from the SAME discovery Layer A uses (immediate child sandbox
    directories, names vetted by the scheduler's grammar), so the two lanes can
    never disagree about what a workspace is. Sandboxes with no attributed
    project are skipped: shadow detection correlates against ``state_addresses``,
    which is keyed per sandbox, and scanning one nobody owns would file findings
    under a workspace no operator recognises.
    """
    from services.drift.scheduler import _discover_workspaces, _workspace_root

    participating = _shadow_infra_layer_b_projects(adapter)
    if not participating:
        return []

    targets: List[Dict[str, str]] = []
    for workspace_id, project_id in _discover_workspaces(_workspace_root()):
        if project_id and project_id in participating:
            targets.append({"workspace_id": workspace_id, "project_id": project_id})
    targets.sort(key=lambda entry: entry["workspace_id"])
    return targets


@celery_app.task(bind=True, name="celery_worker.shadow_infra_detect", max_retries=2)
def shadow_infra_detect(self, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Discover AND reconcile shadow infrastructure for one sandbox (F2.9).

    Payload: ``{workspace_id, project_id?, regions?, resource_types?,
    snapshot_id?}``. Flow is ``discover_shadow_resources()`` then
    ``reconcile_shadow_findings()`` per region, emitting ``drift_events`` rows
    with ``source = 'aws_config'`` for every resource AWS reports that
    ``state_addresses`` does not know.

    Two-phase inside ONE task on purpose: the two halves share an in-process
    discovery buffer, and splitting them across messages would mean shipping a
    full inventory through the broker.

    The RESULT is summarised, never enumerated: discovered resources are already
    durably represented as drift events, and stuffing hundreds of them into a
    Celery result would bloat the backend for data nobody reads back.

    Failure policy: CONTAINED. Missing credentials, a throttled paginator and an
    unmigrated table all come back as a summary with ``status``/``error`` filled
    in. Only an exception that escapes the service (a bug, not a condition)
    reaches ``self.retry``.
    """
    payload = payload if isinstance(payload, dict) else {}
    workspace_id = str(payload.get("workspace_id") or "").strip()
    if not workspace_id:
        logger.warning("shadow infra scan skipped: payload carries no workspace_id")
        return {"status": "skipped", "error": "missing workspace_id"}

    from services.shadow_infra_detector import (
        DEFAULT_REGION,
        discover_shadow_resources,
        reconcile_shadow_findings,
    )

    regions = [
        str(region).strip()
        for region in (payload.get("regions") or ())
        if str(region or "").strip()
    ] or [DEFAULT_REGION]
    resource_types = [
        str(kind).strip()
        for kind in (payload.get("resource_types") or ())
        if str(kind or "").strip()
    ] or None
    project_id = str(payload.get("project_id") or "").strip() or None
    # The API mints one so its 202 can quote it; only the FIRST region adopts it,
    # because two snapshots sharing an id would collide in the audit table.
    supplied_snapshot_id = str(payload.get("snapshot_id") or "").strip() or None

    async def _run() -> Dict[str, Any]:
        summaries: List[Dict[str, Any]] = []
        shadow_total = 0
        written_total = 0
        for position, region in enumerate(regions):
            result = await discover_shadow_resources(
                workspace_id=workspace_id,
                project_id=project_id,
                region=region,
                resource_types=resource_types,
                snapshot_id=supplied_snapshot_id if position == 0 else None,
            )
            entry: Dict[str, Any] = {
                "snapshot_id": result.get("snapshot_id"),
                "region": result.get("region") or region,
                "status": result.get("status"),
                "error": result.get("error"),
                "total_found": int(result.get("total_found") or 0),
                "matched": int(result.get("matched") or 0),
                "shadow_count": int(result.get("shadow_count") or 0),
            }
            shadow_total += entry["shadow_count"]
            if entry["shadow_count"] > 0:
                reconciliation = await reconcile_shadow_findings(
                    snapshot_id=str(result.get("snapshot_id") or ""),
                    workspace_id=workspace_id,
                    persist_events=True,
                )
                entry["events_written"] = int(reconciliation.get("events_written") or 0)
                entry["skipped_duplicates"] = int(reconciliation.get("skipped_duplicates") or 0)
                written_total += entry["events_written"]
            summaries.append(entry)

        return {
            "workspace_id": workspace_id,
            "project_id": project_id,
            "scans": len(summaries),
            "shadow_count": shadow_total,
            "events_written": written_total,
            "snapshots": summaries,
            "status": "completed" if summaries else "skipped",
        }

    try:
        return asyncio.run(_run())
    except Exception as exc:  # noqa: BLE001 - the beat survives its own surprises
        if self.request.retries < self.max_retries:
            logger.warning(
                "shadow infra scan for %s crashed (%s); retrying in %ss",
                workspace_id,
                exc,
                SHADOW_INFRA_RETRY_SECONDS,
            )
            raise self.retry(exc=exc, countdown=SHADOW_INFRA_RETRY_SECONDS) from exc
        logger.error("shadow infra scan for %s failed permanently: %s", workspace_id, exc)
        return {"workspace_id": workspace_id, "status": "failed", "error": str(exc)}


@celery_app.task(name="celery_worker.shadow_infra_sweep_all")
def shadow_infra_sweep_all() -> Dict[str, Any]:
    """Hourly sweep: enqueue a shadow scan for every Layer-B-enabled sandbox.

    Mirror of :func:`drift_scan_all` with the SUBJECT changed from "sandboxes
    that are due" to "sandboxes whose project opted into Layer B". Two-phase for
    the same reason: this task decides WHO, ``shadow_infra_detect`` does the
    work, so a slow multi-region pull occupies one task slot instead of the beat
    dispatcher.

    Failure policy: LOG AND SWALLOW. An unreachable broker or database empties
    this sweep and leaves the next tick to try again - the snapshot history stays
    authoritative either way.
    """
    try:
        adapter = _get_optional_adapter()
        targets = _shadow_infra_targets(adapter)
    except Exception as exc:  # noqa: BLE001 - a sweep is disposable, the beat is not
        logger.warning("shadow infra sweep aborted, nothing enqueued: %s", exc)
        return {"targets": 0, "enqueued": 0, "error": str(exc)}

    if not targets:
        logger.debug("shadow infra sweep: no Layer-B-enabled sandbox found")
        return {"targets": 0, "enqueued": 0}

    results: Dict[str, Any] = {}
    enqueued = 0
    for target in targets:
        workspace_id = str(target.get("workspace_id") or "")
        try:
            shadow_infra_detect.delay(dict(target))
        except Exception as exc:  # noqa: BLE001 - queue the rest regardless
            logger.warning("could not queue shadow scan for %s: %s", workspace_id, exc)
            results[workspace_id] = {"enqueued": False, "error": str(exc)}
            continue
        enqueued += 1
        results[workspace_id] = {"enqueued": True}

    logger.info("shadow infra sweep queued %s scan(s)", enqueued)
    return {"targets": len(targets), "enqueued": enqueued, "results": results}


# ── Guarded remediation drafting (EVOLUTION-PLAN F7.3) ───────────────────────

_REMEDICATION_FIND_SQL = "SELECT * FROM remediation_proposals WHERE id = %(proposal_id)s"

_REMEDICATION_FIND_SQL = "SELECT * FROM remediation_proposals WHERE id = %(proposal_id)s"

#: Same row, named columns. Reached only when a driver hands back a POSITIONAL
#: tuple for ``SELECT *`` - a shape that carries no column names, and therefore
#: cannot be mapped honestly. Re-asking with an explicit list is cheaper than
#: guessing an order and writing the wrong value into ``title``.
_REMEDICATION_FIND_NAMED_SQL = (
    "SELECT id, project_id, drift_event_id, status, title, summary, reasoning, "
    "expected_outcome, diff_unified, diff_files_json, blast_radius_json, "
    "context_manifest_json, draft_error, created_by_agent, created_at, updated_at, "
    "approved_by, approved_at, window_ok FROM remediation_proposals "
    "WHERE id = %(proposal_id)s"
)

_REMEDIATION_FIND_SQL = "SELECT * FROM remediation_proposals WHERE id = %(proposal_id)s"

#: Same row, named columns. Reached only when a driver hands back a POSITIONAL
#: tuple for ``SELECT *`` - a shape that carries no column names, and therefore
#: cannot be mapped honestly. Re-asking with an explicit list is cheaper than
#: guessing an order and writing the wrong value into ``title``.
_REMEDICATION_FIND_NAMED_SQL = (
    "SELECT id, project_id, drift_event_id, status, title, summary, reasoning, "
    "expected_outcome, diff_unified, diff_files_json, blast_radius_json, "
    "context_manifest_json, draft_error, created_by_agent, created_at, updated_at, "
    "approved_by, approved_at, window_ok FROM remediation_proposals "
    "WHERE id = %(proposal_id)s"
)

_REMEDIATION_FIND_NAMED_SQL = (
    "SELECT id, project_id, drift_event_id, status, title, summary, reasoning, "
    "expected_outcome, diff_unified, diff_files_json, blast_radius_json, "
    "context_manifest_json, draft_error, created_by_agent, created_at, updated_at, "
    "approved_by, approved_at, window_ok FROM remediation_proposals "
    "WHERE id = %(proposal_id)s"
)

_REMEDIATION_FILL_SQL = (
    "UPDATE remediation_proposals SET title = %(title)s, summary = %(summary)s, "
    "reasoning = %(reasoning)s, expected_outcome = %(expected_outcome)s, "
    "diff_unified = %(diff_unified)s, diff_files_json = %(diff_files_json)s, "
    "blast_radius_json = %(blast_radius_json)s, context_manifest_json = "
    "%(context_manifest_json)s, draft_error = NULL, updated_at = %(updated_at)s "
    "WHERE id = %(proposal_id)s"
)

_REMEDIATION_FAIL_SQL = (
    "UPDATE remediation_proposals SET draft_error = %(draft_error)s, "
    "updated_at = %(updated_at)s WHERE id = %(proposal_id)s"
)


def _remediation_rows(result: Any) -> List[Any]:
    """Normalize a driver result into rows (same tolerance as the routers)."""
    if result is None:
        return []
    if isinstance(result, (list, tuple)):
        return list(result)
    fetch_all = getattr(result, "fetchall", None)
    if callable(fetch_all):
        try:
            return list(fetch_all())
        except TypeError:
            return []
    return [result]


async def _remediation_execute(adapter: Any, sql: str, params: Dict[str, Any]) -> Any:
    """Run one statement through whichever verb the adapter exposes."""
    runner = getattr(adapter, "execute_command", None) or getattr(adapter, "execute_query", None)
    if runner is None:
        raise RuntimeError("adapter exposes neither execute_query nor execute_command")
    result = runner(sql, params)
    if hasattr(result, "__await__"):
        result = await result
    return result


def _remediation_named(row: Any) -> Optional[Dict[str, Any]]:
    """Present one ``SELECT *`` row as a mapping, whatever shape the driver used.

    Naming beats positions here: the statement selects every column, so the tuple
    order belongs to the DATABASE, not to us. A row we cannot name is reported as
    absent rather than guessed at.
    """
    if isinstance(row, dict):
        return dict(row)
    keys = getattr(row, "keys", None)
    if callable(keys):
        try:
            return {str(key): row[key] for key in keys()}
        except Exception:  # noqa: BLE001 - fall through to the mapping probe
            pass
    mapping = getattr(row, "_mapping", None)
    if isinstance(mapping, dict) or callable(getattr(mapping, "get", None)):
        return dict(mapping)
    return None


async def _remediation_load(adapter: Any, proposal_id: str) -> Optional[Dict[str, Any]]:
    """Fetch the proposal row the router just created, or ``None``.

    ``SELECT *`` first (it survives added columns), then - and ONLY for a driver
    that returns a positional tuple, which carries no names to map - the explicit
    column list. A row that still cannot be named is reported missing rather than
    guessed at: writing values into the wrong columns is worse than skipping.
    """
    params = {"proposal_id": proposal_id}
    result = await _remediation_execute(adapter, _REMEDIATION_FIND_SQL, params)
    rows = _remediation_rows(result)
    row = _remediation_named(rows[0]) if rows else None
    if row is not None:
        return row
    if not rows:
        return None
    logger.info("proposal %s arrived unnamed; re-reading with explicit columns", proposal_id)
    fallback = await _remediation_execute(adapter, _REMEDIATION_FIND_NAMED_SQL, params)
    fallback_rows = _remediation_rows(fallback)
    mapped = _remediation_positional(fallback_rows[0]) if fallback_rows else None
    if mapped is not None and str(mapped.get("id") or "") != proposal_id:
        # Positions are only trustworthy if the row identifies itself as the one we
        # asked for. A mismatch means our assumed column order is wrong, and acting
        # on it would write this proposal's draft onto somebody else's row.
        logger.warning("positional row for %s identified as %r; discarded", proposal_id, mapped.get("id"))
        return None
    return mapped


def _remediation_positional(row: Any) -> Optional[Dict[str, Any]]:
    """Zip a positional row onto the column order pinned by migration 023."""
    if not isinstance(row, (list, tuple)):
        return None
    columns = (
        "id",
        "project_id",
        "drift_event_id",
        "status",
        "title",
        "summary",
        "reasoning",
        "expected_outcome",
        "diff_unified",
        "diff_files_json",
        "blast_radius_json",
        "context_manifest_json",
        "draft_error",
        "created_by_agent",
        "created_at",
        "updated_at",
        "approved_by",
        "approved_at",
        "window_ok",
    )
    return {column: (row[pos] if pos < len(row) else None) for pos, column in enumerate(columns)}


async def _remediation_record_failure(adapter: Any, proposal_id: str, detail: str) -> None:
    """Stamp ``draft_error`` on the row; failing to do so is logged, not raised."""
    try:
        await _remediation_execute(
            adapter,
            _REMEDIATION_FAIL_SQL,
            {
                "proposal_id": proposal_id,
                # Truncated: a model can emit a very long refusal, and the column
                # is diagnostic text, not an archive.
                "draft_error": str(detail)[:4000],
                "updated_at": datetime.now(timezone.utc),
            },
        )
    except Exception as exc:  # noqa: BLE001 - the beat must not notice this
        logger.warning("could not record draft failure for %s: %s", proposal_id, exc)


def _remediation_manifest(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Parse ``context_manifest_json`` tolerantly (str / dict / None -> dict|None)."""
    raw = row.get("context_manifest_json")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = bytes(raw).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - undecodable bytes are simply absent
            return None
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def _remediation_is_security_fix(row: Dict[str, Any]) -> bool:
    """Is this proposal row a ``security_fixes`` intake? Manifest kind first,
    then the ``created_by_agent`` discriminator as a fallback signal."""
    manifest = _remediation_manifest(row)
    if isinstance(manifest, dict) and manifest.get("kind") == "security_fixes":
        return True
    # Literal spelling of agents.security_fix_agent.SECURITY_FIX_AGENT: kept
    # inline so the drift path never imports the security module (and a broken
    # security module can never take drift drafting down with it).
    return str(row.get("created_by_agent") or "") == "security-fix-agent"


async def _remediation_draft_security_fixes(
    adapter: Any, proposal_id: str, row: Dict[str, Any]
) -> Dict[str, Any]:
    """Draft a ``security_fixes`` proposal from its intake manifest.

    Same containment oath as :func:`_remediation_draft`: failures are WRITTEN to
    ``draft_error`` (so a ``suppression_violation`` reason lands there while
    ``status`` stays ``'drafted'`` and the row remains retryable), successes are
    filled via the SAME statement and param keys as the drift path, and the
    manifest column is overwritten with a compact lineage manifest. The intake
    manifest survives any failure, so re-running the task is safe. No critique
    pass is queued for this kind (the F7.7 critic persona is drift-oriented).
    """
    from agents.security_fix_agent import PROPOSAL_KIND_SECURITY_FIXES, SecurityFixDraftingAgent

    manifest = _remediation_manifest(row)
    findings = manifest.get("findings") if isinstance(manifest, dict) else None
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if not isinstance(findings, list) or not findings or not isinstance(files, list) or not files:
        detail = (
            "security_fixes intake manifest is missing or corrupt "
            "(expected non-empty 'findings' and 'files' lists)"
        )
        logger.warning("%s; proposal %s cannot be drafted", detail, proposal_id)
        await _remediation_record_failure(adapter, proposal_id, detail)
        return {"proposal_id": proposal_id, "status": "failed", "error": detail}

    request = {
        "project_id": row.get("project_id"),
        "source_session_id": manifest.get("source_session_id"),
        "findings": findings,
        "files": files,
    }
    try:
        proposal = await SecurityFixDraftingAgent().draft(request)
    except Exception as exc:  # noqa: BLE001 - RemediationDraftError and everything else
        logger.warning("security-fix draft rejected/failed for %s: %s", proposal_id, exc)
        await _remediation_record_failure(adapter, proposal_id, str(exc))
        return {"proposal_id": proposal_id, "status": "failed", "error": str(exc)}

    params = {
        "proposal_id": proposal_id,
        "title": proposal.get("title"),
        "summary": proposal.get("summary"),
        "reasoning": proposal.get("reasoning"),
        "expected_outcome": proposal.get("expected_outcome"),
        "diff_unified": proposal.get("unified_diff"),
        "diff_files_json": json.dumps(proposal.get("diff_files") or []),
        "blast_radius_json": (
            json.dumps(proposal["blast_radius"]) if proposal.get("blast_radius") else None
        ),
        "context_manifest_json": json.dumps(
            {
                "kind": PROPOSAL_KIND_SECURITY_FIXES,
                "findings_count": len(findings),
                "files_count": len(files),
                "source_session_id": manifest.get("source_session_id"),
            }
        ),
        "updated_at": datetime.now(timezone.utc),
    }
    await _remediation_execute(adapter, _REMEDIATION_FILL_SQL, params)
    logger.info(
        "security-fix draft ready for %s: %s file(s) patched",
        proposal_id,
        len(proposal.get("diff_files") or []),
    )
    return {
        "proposal_id": proposal_id,
        "status": "drafted",
        "files": len(proposal.get("diff_files") or []),
    }


async def _remediation_draft(adapter: Any, proposal_id: str, row: Dict[str, Any]) -> Dict[str, Any]:
    """Assemble context, draft, and persist - or record why drafting failed.

    Failures are WRITTEN, never swallowed: ``draft_error`` captures the cause while
    ``status`` stays ``'drafted'``, so the proposal remains retryable and visibly
    unfinished instead of disappearing or masquerading as complete.
    """
    from agents.remediation_agent import RemediationDraftError, RemediationDraftingAgent
    from services.remediation.context_assembler import assemble_context

    # P2a (kanban t_8b931129): security-fix rows carry their intake payload in
    # context_manifest_json and are discriminated by the manifest kind (fallback
    # signal: the created_by_agent discriminator the schema reserved for a
    # second agent). They bypass the drift-event/context-assembly path entirely.
    if _remediation_is_security_fix(row):
        return await _remediation_draft_security_fixes(adapter, proposal_id, row)

    drift_event_id = row.get("drift_event_id")
    drift_event: Dict[str, Any] = {
        "source": "remediation_proposals",
        "proposal_id": proposal_id,
        "project_id": row.get("project_id"),
        "drift_event_id": drift_event_id,
        "status": row.get("status"),
    }
    if drift_event_id:
        # B-2 (kanban t_a741618b): drift_events HAS existed since migration 034 -
        # load the real row so the drafter sees resource_address / action /
        # severity / attribute_diff instead of a soft reference. A vanished row
        # degrades to the labelled stub + warning: drafting must not fail just
        # because the event row went away.
        from services.remediation.drift_event_lookup import load_drift_event

        event = await load_drift_event(adapter, drift_event_id)
        if event is not None:
            drift_event = {
                **event,
                "proposal_id": proposal_id,
                "linked_from": "remediation_proposals",
            }
        else:
            logger.warning(
                "drift event %s for proposal %s not found; drafting without event content",
                drift_event_id,
                proposal_id,
            )
            drift_event["note"] = "drift event row not found; trigger content unavailable"

    context = await assemble_context(
        str(row.get("project_id") or ""),
        drift_event=drift_event,
        adapter=adapter,
        now=datetime.now(timezone.utc),
        # T16 (kanban t_d5116232): sandboxes are keyed by WORKSPACE id; never
        # invent one - stub/vanished-event paths yield None -> project-id fallback.
        workspace_id=drift_event.get("workspace_id"),
    )

    try:
        proposal = await RemediationDraftingAgent().draft(context)
    except Exception as exc:  # noqa: BLE001 - RemediationDraftError and everything else
        detail = str(exc)
        if isinstance(exc, RemediationDraftError):
            logger.warning("remediation draft rejected for %s: %s", proposal_id, exc.reason)
        else:
            logger.warning("remediation draft crashed for %s: %s", proposal_id, exc)
        await _remediation_record_failure(adapter, proposal_id, detail)
        return {"proposal_id": proposal_id, "status": "failed", "error": detail}

    params = {
        "proposal_id": proposal_id,
        "title": proposal.get("title"),
        "summary": proposal.get("summary"),
        "reasoning": proposal.get("reasoning"),
        "expected_outcome": proposal.get("expected_outcome"),
        "diff_unified": proposal.get("unified_diff"),
        "diff_files_json": json.dumps(proposal.get("diff_files") or []),
        "blast_radius_json": (
            json.dumps(proposal["blast_radius"]) if proposal.get("blast_radius") else None
        ),
        "context_manifest_json": json.dumps(context.get("manifest") or {}),
        "updated_at": datetime.now(timezone.utc),
    }
    await _remediation_execute(adapter, _REMEDIATION_FILL_SQL, params)

    manifest = context.get("manifest") or {}
    available = sum(
        1 for entry in manifest.values() if isinstance(entry, dict) and entry.get("available")
    )
    logger.info(
        "remediation draft ready for %s: %s file(s), %s/%s context sections available",
        proposal_id,
        len(proposal.get("diff_files") or []),
        available,
        len(manifest),
    )
    # F7.7: the drafted proposal immediately earns its adversarial second
    # pass. Best effort BY DEFINITION - a broker hiccup here must not spoil a
    # successfully drafted proposal; the descriptor says whether the critique
    # was queued, and POST /api/gates/critique remains the manual retry path.
    critique_queued = _queue_remediation_critique(proposal_id)
    return {
        "proposal_id": proposal_id,
        "status": "drafted",
        "files": len(proposal.get("diff_files") or []),
        "context_sections_available": available,
        "context_sections_total": len(manifest),
        "critique_queued": critique_queued,
    }


@celery_app.task(name="celery_worker.remediation_draft")
def remediation_draft(proposal_id: str) -> Dict[str, Any]:
    """Draft ONE remediation proposal: assemble context, then call the model.

    Containment style borrowed wholesale from :func:`drift_scan_workspace`: this
    body never raises. A vanished row, an unreachable database, a dead model
    endpoint and a model that refuses the schema all come back as summaries,
    because one bad proposal must never redden the beat - and because the router
    already answered 201 with a row id, so a propagated exception would surface
    nowhere an operator can see it.

    Two ``asyncio.run`` boundaries (load, then draft) rather than one: the load is
    a precondition whose absence short-circuits everything after it, and keeping it
    separate leaves the drafting helper callable from a future retry path.
    """
    pid = str(proposal_id or "").strip()
    if not pid:
        logger.warning("remediation draft skipped: no proposal_id")
        return {"proposal_id": "", "status": "skipped", "error": "missing proposal_id"}

    # Lazy imports throughout: importing celery_worker must never require a
    # database, a broker or an LLM client.
    try:
        adapter = _get_optional_adapter()
        if adapter is None:
            return {"proposal_id": pid, "status": "skipped", "error": "no database adapter"}

        row = asyncio.run(_remediation_load(adapter, pid))
        if row is None:
            logger.info("remediation draft skipped: proposal %s not found", pid)
            return {"proposal_id": pid, "status": "skipped", "error": "proposal row not found"}

        return asyncio.run(_remediation_draft(adapter, pid, row))
    except Exception as exc:  # noqa: BLE001 - one bad proposal must not kill the beat
        logger.warning("remediation draft task crashed for %s: %s", pid, exc)
        return {"proposal_id": pid, "status": "failed", "error": str(exc)}


def _queue_remediation_critique(proposal_id: str) -> bool:
    """Best-effort enqueue of the F7.7 critique pass; True iff it was queued.

    Called from inside the worker right after a successful draft. A broker
    fault here is logged and REPORTED (the draft result carries
    ``critique_queued``), never raised: the proposal is already durably
    drafted and must not be spoiled by the insurance policy that follows it.
    """
    try:
        remediation_critique.delay(proposal_id)
        return True
    except Exception as exc:  # noqa: BLE001 - see docstring
        logger.warning("critique pass not queued for proposal %s: %s", proposal_id, exc)
        return False


@celery_app.task(name="celery_worker.remediation_critique")
def remediation_critique(proposal_id: str) -> Dict[str, Any]:
    """Dual-model critique (F7.7) of ONE drafted proposal, logged with it.

    Loads the persisted draft, runs the adversarial critic over it (SAME local
    endpoint as the drafter, critic persona) and ATTACHES the resulting
    ``gate='critique'`` verdict to ``gate_results`` (best effort; the
    attachment descriptor discloses what happened). Containment style copied
    from :func:`remediation_draft`: this body never raises - a missing row, an
    absent database, a dead model endpoint and a schema-refusing model all
    come back as summaries, because one bad critique must never redden the
    beat and the verdict itself is fail-closed (ERROR, never a fake PASS).
    """
    pid = str(proposal_id or "").strip()
    if not pid:
        logger.warning("remediation critique skipped: no proposal_id")
        return {"proposal_id": "", "status": "skipped", "error": "missing proposal_id"}

    # Lazy imports throughout: importing celery_worker must never require a
    # database, a broker or an LLM client.
    try:
        from services.gates import critique as critique_service

        adapter = _get_optional_adapter()
        if adapter is None:
            return {"proposal_id": pid, "status": "skipped", "error": "no database adapter"}

        row = asyncio.run(_remediation_load(adapter, pid))
        if row is None:
            logger.info("remediation critique skipped: proposal %s not found", pid)
            return {"proposal_id": pid, "status": "skipped", "error": "proposal row not found"}

        payload = critique_service.proposal_payload_from_columns(row)
        if not critique_service.proposal_has_draft_content(payload):
            # Nothing drafted to judge (row still wears its NULL columns):
            # skipping is honest; manufacturing a verdict about NOTHING is not.
            return {"proposal_id": pid, "status": "skipped", "error": "proposal has no drafted content yet"}

        result = asyncio.run(
            critique_service.run_critique_with_attachment(payload, proposal_id=pid, adapter=adapter)
        )
        report = result.get("report") or {}
        crit = ((report.get("meta") or {}).get("critique")) or {}
        logger.info(
            "remediation critique for %s: verdict=%s risk=%s recommendation=%s",
            pid,
            report.get("verdict"),
            crit.get("risk_level") or "?",
            crit.get("recommendation") or "?",
        )
        return {
            "proposal_id": pid,
            "status": "critiqued",
            "verdict": report.get("verdict"),
            "risk_level": crit.get("risk_level"),
            "recommendation": crit.get("recommendation"),
            "attachment": result.get("attachment"),
        }
    except Exception as exc:  # noqa: BLE001 - one bad critique must not kill the beat
        logger.warning("remediation critique task crashed for %s: %s", pid, exc)
        return {"proposal_id": pid, "status": "failed", "error": str(exc)}


@celery_app.task(name="celery_worker.remediation_apply")
def remediation_apply(proposal_id: str) -> Dict[str, Any]:
    """Execute ONE approved remediation proposal: capture -> diff-write -> apply.

    B-1 (kanban t_a741618b). Thin contained wrapper mirroring the
    ``remediation_draft`` doctrine verbatim: blank id -> skipped; no adapter ->
    skipped; everything else delegates to
    :func:`services.remediation.apply_executor.execute_proposal_apply` via
    ``asyncio.run``, and this body NEVER raises - a propagated exception would
    surface nowhere an operator can see it, because the approval already landed
    durably in the database. The executor owns the whole ten-step policy; the
    task owns only containment.
    """
    pid = str(proposal_id or "").strip()
    if not pid:
        logger.warning("remediation apply skipped: no proposal_id")
        return {"proposal_id": "", "status": "skipped", "error": "missing proposal_id"}

    # Lazy import inside the body: importing celery_worker must never require
    # the storage stack (rollback_artifacts, tofu_runner) at module load time.
    try:
        adapter = _get_optional_adapter()
        if adapter is None:
            return {"proposal_id": pid, "status": "skipped", "error": "no database adapter"}

        from services.remediation.apply_executor import execute_proposal_apply

        return asyncio.run(execute_proposal_apply(adapter, pid))
    except Exception as exc:  # noqa: BLE001 - one bad apply must not kill the worker
        logger.warning("remediation apply task crashed for %s: %s", pid, exc)
        return {"proposal_id": pid, "status": "failed", "error": str(exc)}


@celery_app.task(name="celery_worker.remediation_chain_apply")
def remediation_chain_apply(proposal_id: str, chain_id: str) -> Dict[str, Any]:
    """Execute ONE approved ordered cross-layer remediation chain (card P4.3).

    Thin contained wrapper mirroring ``remediation_apply`` verbatim: blank
    ids -> skipped; no adapter -> skipped; everything else delegates to
    :func:`services.remediation.chain_executor.execute_chain` via
    ``asyncio.run``, and this body NEVER raises - a propagated exception would
    surface nowhere an operator can see it, because the approval already
    landed durably in the database. The chain owns ordering + halt semantics;
    the task owns only containment.
    """
    pid = str(proposal_id or "").strip()
    cid = str(chain_id or "").strip()
    if not pid or not cid:
        logger.warning("remediation chain skipped: missing proposal_id or chain_id")
        return {
            "proposal_id": pid,
            "chain_id": cid,
            "status": "skipped",
            "error": "missing proposal_id or chain_id",
        }

    # Lazy import inside the body: importing celery_worker must never require
    # the chain/storage stack at module load time.
    try:
        adapter = _get_optional_adapter()
        if adapter is None:
            return {
                "proposal_id": pid,
                "chain_id": cid,
                "status": "skipped",
                "error": "no database adapter",
            }

        from services.remediation.chain_executor import execute_chain

        return asyncio.run(execute_chain(adapter, pid, chain_id=cid))
    except Exception as exc:  # noqa: BLE001 - one bad chain must not kill the worker
        logger.warning("remediation chain task crashed for %s: %s", pid, exc)
        return {"proposal_id": pid, "chain_id": cid, "status": "failed", "error": str(exc)}



# ── Celery signal handlers for crash recovery ───────────────────────

# ── Brownfield import discovery (EVOLUTION-PLAN F6.1) ───────────────────────

@celery_app.task(name="celery_worker.import_discover")
def import_discover(session_id: str) -> Dict[str, Any]:
    """F6.1 brownfield discovery: scan one import session's AWS account+region.

    Contained body (drift_scan_workspace posture): every failure persists
    status='failed' on the session and returns a summary — never propagates.
    A task that explodes leaves the operator watching a queue acknowledgement
    while the session rots in 'scanning'; a task that REPORTS leaves a row
    that explains itself.
    """
    import asyncio

    from services import import_discovery as svc

    adapter = _get_optional_adapter()
    if adapter is None:
        return {"session_id": session_id, "status": "failed", "error": "database unavailable"}
    try:
        result = asyncio.run(svc.run_discovery(adapter=adapter, session_id=session_id))
        return {"session_id": session_id, "status": result.get("status")}
    except Exception as exc:
        logger.warning("import discovery crashed for %s: %s", session_id, exc)
        return {"session_id": session_id, "status": "failed", "error": str(exc)}


@celery_app.task(name="celery_worker.import_generate")
def import_generate(session_id: str, max_iterations: Optional[int] = None) -> Dict[str, Any]:
    """F6.3 brownfield generation: run the generate-config-out loop for one session.

    Same contained-body posture as import_discover above: every failure
    persists status='failed' on the session (the service owns that ledger)
    and returns a summary — never propagates. The heavy lifting lives in
    :mod:`services.import_generate`; this thunk only supplies the worker's
    event loop and adapter.
    """
    import asyncio

    from services import import_generate as svc

    adapter = _get_optional_adapter()
    if adapter is None:
        return {"session_id": session_id, "status": "failed", "error": "database unavailable"}
    try:
        result = asyncio.run(
            svc.run_generate(adapter, session_id, max_iterations=max_iterations)
        )
        return {"session_id": session_id, "status": result.get("status")}
    except Exception as exc:
        logger.warning("import generation crashed for %s: %s", session_id, exc)
        return {"session_id": session_id, "status": "failed", "error": str(exc)}


@celery_app.task(name="celery_worker.repo_adopt_evaluate")
def repo_adopt_evaluate(evaluation_id: str) -> Dict[str, Any]:
    """F6.5 code-adoption evaluation: fetch+sandbox+report for one evaluation.

    Third of the contained-body trio alongside import_discover / import_generate
    above: every fault persists status='failed' plus a self-explaining errors
    ledger on the row (the service owns that ledger) and returns a SUMMARY - it
    never propagates into the broker's retry machinery, because blindly
    re-running a sandbox evaluation is expensive and rarely informative. The
    heavy lifting lives in :mod:`services.repo_adopt`; this thunk only supplies
    the worker's event loop and adapter.

    No adapter => nothing to mark: the row simply stays 'pending' and the
    router's dispatch-failure path (the reachable case) owns the apology. Claim
    to have marked a row we cannot reach and we become the lie this family
    exists to avoid.
    """
    import asyncio

    from services import repo_adopt as svc

    adapter = _get_optional_adapter()
    if adapter is None:
        return {"evaluation_id": evaluation_id, "status": "failed", "error": "database unavailable"}
    try:
        result = asyncio.run(svc.run_evaluation(adapter, evaluation_id))
        return {"evaluation_id": evaluation_id, "status": result.get("status")}
    except Exception as exc:
        logger.warning("repo adoption evaluation crashed for %s: %s", evaluation_id, exc)
        return {"evaluation_id": evaluation_id, "status": "failed", "error": str(exc)}


try:
    from celery.signals import worker_shutdown, task_failure

    @worker_shutdown.connect
    def handle_worker_shutdown(sender: Any, **kwargs: Any) -> None:
        """When worker shuts down, mark all in-flight running jobs as failed."""
        try:
            from db.db_provider import db_provider as _db
            from modules.workflow_engine.event_broadcast import (
                EventType,
                EventBroadcastService,
                WorkflowEvent,
            )
            from modules.workflow_engine.config import WorkflowConfig
            from modules.workflow_engine.redis_client import RedisClient

            async def _mark_stale_jobs() -> None:
                if not getattr(_db, "_is_initialized", False):
                    await _db.initialize()
                jobs = (
                    await _db.list_all_running_jobs()
                    if hasattr(_db, "list_all_running_jobs")
                    else []
                )
                for job in jobs:
                    job_id = (
                        job.get("id")
                        if isinstance(job, dict)
                        else getattr(job, "id", None)
                    )
                    if not job_id:
                        continue
                    await _db.update_generation_job(
                        job_id, {"status": "failed", "error": "worker_shutdown"}
                    )
                    try:
                        rc = RedisClient(config=WorkflowConfig.from_env())
                        rc.connect()
                        bc = EventBroadcastService(redis_client=rc)
                        bc.broadcast(
                            WorkflowEvent(
                                event_type=EventType.SESSION_FAILED,
                                session_id=job_id,
                                data={"error": "Celery worker shut down unexpectedly"},
                            )
                        )
                        rc.disconnect()
                    except Exception:
                        pass

            asyncio.run(_mark_stale_jobs())
            logger.info("Marked all in-flight generation jobs as failed on shutdown")
        except Exception:
            logger.exception("Error during worker shutdown cleanup")

    @task_failure.connect
    def handle_task_failure(
        sender: Any, exception: Any, task_id: str, *args: Any, **kwargs: Any
    ) -> None:
        """When a generation task fails at Celery level, broadcast session_failed."""
        try:
            from modules.workflow_engine.config import WorkflowConfig
            from modules.workflow_engine.redis_client import RedisClient
            from modules.workflow_engine.event_broadcast import (
                EventType,
                EventBroadcastService,
                WorkflowEvent,
            )

            # Only handle generate_code_as_celery_task
            if "generate_code" not in str(sender.name):
                return
            # Extract job_id from args - Celery passes positional args
            job_id = args[0] if args else None
            if not job_id:
                return
            rc = RedisClient(config=WorkflowConfig.from_env())
            rc.connect()
            bc = EventBroadcastService(redis_client=rc)
            bc.broadcast(
                WorkflowEvent(
                    event_type=EventType.SESSION_FAILED,
                    session_id=job_id,
                    data={"error": f"Celery task failed: {exception}"},
                )
            )
            rc.disconnect()
            logger.info(
                f"Broadcast SESSION_FAILED for task {task_id} (job_id={job_id})"
            )
        except Exception:
            logger.exception("Error in task_failure signal handler")
except ImportError:
    # Celery signals may not be available in all environments
    pass


if __name__ == "__main__":
    celery_app.start()
