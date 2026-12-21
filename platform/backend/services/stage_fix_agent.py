# SPDX-License-Identifier: MPL-2.0
"""Stage-fix drafting agent (kanban card T7, t_4126b4f2).

One job: turn a FAILED stage's context (tool + stage + trimmed stderr + the
CURRENT server-read file content) into HUNKS-ONLY unified diffs bound later by
the router to the exact content version (``base_sha``). It never gates, applies
or approves - the frontend (T8) binds acceptance to ``base_sha`` and the human
reviews every hunk.

WHY THIS IS A SEPARATE AGENT
----------------------------
Template is :mod:`agents.security_fix_agent` beat for beat: same house rules
(temperature 0.1, thinking off, ONE corrective retry), the same endpoint/model/
key resolution helpers imported from :mod:`agents.remediation_agent` (single
source of truth - no second LLM-call style), plus the Docker host-gateway dance
(:mod:`utils.gateway_host`) so a user-typed loopback Base URL dials correctly
from inside the backend container.

Residency preflight: :mod:`agents.security_fix_agent` does NOT run the
``services.model_residency`` preflight for its coder calls, so this sibling
skips it too - match the house, don't diverge (card T7 plan, "LLM call
conventions").

THE OUTPUT CONTRACT IS CHECKED, NOT ASKED FOR
---------------------------------------------
The model must answer STRICT JSON ``{"hunks": [{"file": ..., "hunk_text": ...}]}``
and :func:`parse_hunks` - a pure, network-free parser - refuses anything that
is not exactly that: cross-file hunks, prose, missing ``@@`` headers and
unparsable answers all fail. A valid EMPTY list is honest success ("the model
proposed no change"); partial hunks are NEVER returned - the router turns a
parser refusal into a structured 502 and stores the reason in ``draft_error``.
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any, Callable, Dict, List, Mapping, Optional

from agents.remediation_agent import (
    LOCAL_NO_KEY,
    MAX_TOKENS,
    TEMPERATURE,
    resolve_api_key,
    resolve_endpoint,
    resolve_model,
    strip_code_fence,
)
from utils.gateway_host import effective_base_url, gateway_host_override

logger = logging.getLogger(__name__)

#: The per-row audit discriminator (created_by_agent) for this agent's rows.
STAGE_FIX_AGENT = "stage-fix-agent"

#: The proposal kind this agent drafts, as recorded in context_manifest_json.
PROPOSAL_KIND_STAGE_FIX = "stage_fix"

#: Hard cap on AI fix attempts per failed stage (T8 renders the hand-back state
#: from the router's STAGE_FIX_ATTEMPT_CAP_EXCEEDED refusal past this count).
MAX_FIX_ATTEMPTS = 3

#: Ceiling on the file content embedded in the prompt (mirrors the sibling
#: agent's MAX_CONTENT_BYTES - the payload rides the model call, not a column).
MAX_CONTENT_BYTES = 1_048_576

#: Ceiling on the trimmed stderr block quoted back to the model.
MAX_ERROR_LOG_CHARS = 8000

#: Sampling knobs inherited from the house rules: low temperature because a fix
#: is an engineering artefact, not a brainstorm; generous token budget because a
#: diff truncated mid-expression is useless.
DEFAULT_TIMEOUT = 180.0

#: Error-ish log lines are the signal worth keeping when trimming a stage log.
_ERROR_LINE_RE = re.compile(
    r"(error|fail|fatal|panic|invalid|unexpected|exception|denied|refused|"
    r"traceback|not found|no such file|unsupported|malformed)",
    re.IGNORECASE,
)

#: Exit-code spellings seen across tofu/CM tails ("Error: exit status 1",
#: "exit code 2", "exited with code 3", "EXIT CODE: 4").
_EXIT_CODE_RE = re.compile(
    r"exit(?:ed)?(?:\s+with)?\s*(?:status|code)?\s*[:=]?\s*(\d{1,3})", re.IGNORECASE
)

#: Line hints: "<file>:<line>", "at line <n>" or a bare "line <n>".
_LINE_HINT_RES = (
    re.compile(r"line\s+(\d+)", re.IGNORECASE),
    re.compile(r":(\d+)(?::\d+)?\b"),
)


class StageFixDraftError(RuntimeError):
    """Drafting failed - and the reason is structured enough to act upon.

    ``reason`` is a short machine-readable tag (``transport``,
    ``bad_response``, ``invalid_output``); ``detail`` is the human sentence.
    The router maps ``transport`` to 503 STAGE_FIX_MODEL_UNAVAILABLE and every
    other reason to 502 STAGE_FIX_MODEL_OUTPUT_INVALID, storing ``str(exc)``
    in the proposal row's ``draft_error``.
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = str(reason or "draft_failed")
        self.detail = str(detail or "")
        super().__init__(f"{self.reason}: {self.detail}" if self.detail else self.reason)


# ---------------------------------------------------------------------------
# Pure helpers (no DB, no network - unit-testable in isolation)
# ---------------------------------------------------------------------------


def trim_error_log(error_log: str, limit: int = MAX_ERROR_LOG_CHARS) -> str:
    """Keep only error-looking lines, bounded to ``limit`` characters (tail)."""
    lines = [line.rstrip() for line in str(error_log or "").splitlines()]
    kept = [line for line in lines if _ERROR_LINE_RE.search(line)]
    text = "\n".join(kept).strip()
    if len(text) > limit:
        text = text[-limit:]
    return text


def extract_exit_code(error_log: str) -> Optional[int]:
    """Parse an exit code out of the stage log when one is spelled (else None)."""
    match = _EXIT_CODE_RE.search(str(error_log or ""))
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:  # pragma: no cover - regex pins 1-3 digits
        return None


def extract_line_hint(error_log: str) -> Optional[str]:
    """First line number the log yields ("<file>:12" / "line 12"), else None."""
    text = str(error_log or "")
    for pattern in _LINE_HINT_RES:
        match = pattern.search(text)
        if match:
            return match.group(1)
    return None


def stage_command(tool: str, stage: str) -> str:
    """Human-readable command for the prompt: ``tofu <stage>`` or the CM argv.

    For CM the elected tool is unknown at draft time, so the FIRST registry
    entry knowing the stage names the program honestly rather than guessing.
    """
    tool_norm = str(tool or "").strip().lower()
    stage_norm = str(stage or "").strip()
    if tool_norm == "tofu":
        return f"tofu {stage_norm}".strip()
    if tool_norm == "cm":
        try:
            from services.cm_stages import CM_STAGE_ARGV

            for stages in CM_STAGE_ARGV.values():
                spec = stages.get(stage_norm)
                if isinstance(spec, Mapping) and spec.get("argv"):
                    return " ".join(str(part) for part in spec["argv"])
        except Exception:  # noqa: BLE001 - a prompt hint must never sink the draft
            logger.debug("stage_command: CM argv lookup failed", exc_info=True)
    return f"{tool_norm} {stage_norm}".strip()


SYSTEM_PROMPT_STAGE_FIX = (
    "You are IaCGenie's stage-fix drafting agent, a guarded junior SRE. A stage "
    "run just failed; your job is to propose the MINIMAL edit to ONE file that "
    "makes the next run pass. Answer with STRICT JSON only, no markdown fences, "
    "matching this schema:\n"
    "{\n"
    '  "hunks": [\n'
    "    {\n"
    '      "file": "the exact offending file path shown in CURRENT FILE CONTENTS",\n'
    '      "hunk_text": "one or more unified-diff hunks, each beginning with a @@ header"\n'
    "    }\n"
    "  ]\n"
    "}\n"
    "Rules: hunks[].file MUST equal the offending file path exactly - patching "
    "any other file is a hard failure. Every hunk_text MUST begin with a @@ "
    "hunk header and contain real +/- context lines against the shown content. "
    "Propose the SMALLEST change that fixes the reported error; never rewrite "
    "or reformat untouched regions. If the error cannot be fixed by editing "
    "this file, return an EMPTY hunks list ([]); an honest no-change answer is "
    "better than a wrong edit. Never emit prose, explanations or partial hunks."
)


def render_stage_fix_prompt(request: Mapping[str, Any]) -> str:
    """Render the user turn: stage context + trimmed stderr + current content."""
    tool = str(request.get("tool") or "?")
    stage = str(request.get("stage") or "?")
    command = str(request.get("command") or stage_command(tool, stage))
    file_path = str(request.get("file_path") or "?")
    error_log = str(request.get("error_log") or "")
    content = str(request.get("content") or "")

    lines: List[str] = ["== STAGE FIX REQUEST =="]
    lines.append(f"tool: {tool}")
    lines.append(f"stage: {stage}")
    lines.append(f"command: {command}")
    exit_code = extract_exit_code(error_log)
    if exit_code is not None:
        lines.append(f"exit code: {exit_code}")
    line_hint = extract_line_hint(error_log)
    if line_hint is not None:
        lines.append(f"offending file: {file_path} (error points near line {line_hint})")
    else:
        lines.append(f"offending file: {file_path}")

    trimmed = trim_error_log(error_log)
    lines.append("")
    lines.append("== TRIMMED STDERR (error lines only) ==")
    lines.append(trimmed if trimmed else "[no error lines could be extracted]")

    bounded = content
    if len(bounded.encode("utf-8")) > MAX_CONTENT_BYTES:
        bounded = bounded[:MAX_CONTENT_BYTES].decode("utf-8", errors="ignore")
    lines.append("")
    lines.append("== CURRENT FILE CONTENTS ==")
    lines.append(f"--- {file_path} ---")
    lines.append(bounded)
    return "\n".join(lines)


def parse_hunks(raw: str, expected_path: str) -> tuple:
    """Pure parser: raw model output -> ``(hunks, error)``. Never raises.

    Contract (card T7): every hunk's ``file`` must equal ``expected_path``
    (cross-file edits refused - this card is single-file); every ``hunk_text``
    must be non-empty and begin with a ``@@`` hunk header; a valid EMPTY list
    is honest success ``([], None)``; anything else - prose, unparsable JSON,
    wrong file, partial hunks - returns ``([], error_string)``. Callers must
    NEVER ship partial hunks.
    """
    text = strip_code_fence(str(raw or ""))
    if not text.strip():
        return [], "response was empty"
    try:
        payload = json.loads(text)
    except ValueError:
        return [], "response was not parsable JSON"
    if not isinstance(payload, dict):
        return [], "response JSON was not an object with a 'hunks' list"
    raw_hunks = payload.get("hunks")
    if not isinstance(raw_hunks, list):
        return [], "payload is missing a 'hunks' list"

    expected = str(expected_path or "").strip()
    hunks: List[Dict[str, str]] = []
    for index, entry in enumerate(raw_hunks):
        if not isinstance(entry, Mapping):
            return [], f"hunks[{index}] is not an object"
        file_value = str(entry.get("file") or "")
        if file_value != expected:
            return [], (
                f"hunks[{index}].file '{file_value}' does not match the offending "
                f"file '{expected}' - cross-file edits are refused"
            )
        hunk_text = entry.get("hunk_text")
        if not isinstance(hunk_text, str) or not hunk_text.strip():
            return [], f"hunks[{index}].hunk_text is missing or empty"
        first_line = next(
            (line for line in hunk_text.splitlines() if line.strip()), ""
        )
        if not first_line.lstrip().startswith("@@"):
            return [], f"hunks[{index}].hunk_text does not begin with a @@ header"
        hunks.append({"file": file_value, "hunk_text": hunk_text})
    return hunks, None


# ---------------------------------------------------------------------------
# Transport (mirrors agents.remediation_agent.RemediationDraftingAgent)
# ---------------------------------------------------------------------------


def _default_factory(headers: Dict[str, str]) -> Any:
    import httpx  # lazy: importing this module must not drag in networking

    return httpx.AsyncClient(headers=headers)


def _completion_text(payload: Any) -> str:
    """Pull ``choices[0].message.content`` out of an OpenAI-shaped completion."""
    if isinstance(payload, Mapping):
        choices = payload.get("choices")
        if isinstance(choices, (list, tuple)) and choices:
            first = choices[0]
            if isinstance(first, Mapping):
                message = first.get("message") or {}
                if isinstance(message, Mapping):
                    return str(message.get("content") or "")
                return str(first.get("text") or "")
        return str(payload.get("text") or "")
    choices = getattr(payload, "choices", None)
    if choices:
        message = getattr(choices[0], "message", None)
        content = getattr(message, "content", None) if message is not None else None
        return str(content if content is not None else "")
    return ""


async def _complete(
    messages: List[Dict[str, str]],
    *,
    endpoint: str,
    model: str,
    api_key: str,
    timeout: float = DEFAULT_TIMEOUT,
    client_factory: Optional[Callable[..., Any]] = None,
) -> str:
    """One chat-completions round trip; raises on any transport fault.

    The endpoint passes through :func:`effective_base_url` (loopback -> Docker's
    host-gateway alias) and the Host-header shim folds UNDER the caller headers,
    exactly like routers/llm_health.py and celery_worker's coder call.
    """
    headers = {"Authorization": f"Bearer {api_key or LOCAL_NO_KEY}"}
    effective_url = effective_base_url(endpoint)
    shim = gateway_host_override(effective_url, headers)
    merged_headers = {**shim, **headers}
    body = {
        "model": model,
        "messages": messages,
        "temperature": TEMPERATURE,
        "max_tokens": MAX_TOKENS,
        # Non-negotiable house rule: server-side thinking eats the token budget
        # and truncates the diff. Templates that do not know the key ignore it.
        "chat_template_kwargs": {"enable_thinking": False},
    }
    factory = client_factory or _default_factory
    client = factory(merged_headers)
    async with client as active:
        response = await active.post(effective_url, json=body, timeout=timeout)
        raise_for_status = getattr(response, "raise_for_status", None)
        if callable(raise_for_status):
            raise_for_status()
        payload = response.json() if hasattr(response, "json") else response
    return _completion_text(payload)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def generate_stage_fix(
    request: Mapping[str, Any],
    *,
    timeout: float = DEFAULT_TIMEOUT,
    client_factory: Optional[Callable[..., Any]] = None,
) -> List[Dict[str, str]]:
    """Produce validated hunks-only diffs, or raise :class:`StageFixDraftError`.

    Exactly ONE corrective retry - mirroring the sibling security-fix agent
    beat for beat: transport faults get one retry, unparsable or contract-
    violating answers get one retry quoting the parser refusal. A second
    failure raises; the caller stores ``str(exc)`` in ``draft_error`` and
    leaves the proposal ``drafted``. There is deliberately NO best-effort
    fallback: partial hunks are worse than an honest failure.
    """
    if not isinstance(request, Mapping):
        raise StageFixDraftError("bad_context", "generate_stage_fix() needs a mapping")
    file_path = str(request.get("file_path") or "").strip()
    if not file_path:
        raise StageFixDraftError("bad_context", "stage fix request requires 'file_path'")
    if not isinstance(request.get("content"), str):
        raise StageFixDraftError("bad_context", "stage fix request requires string 'content'")

    messages: List[Dict[str, str]] = [
        {"role": "system", "content": SYSTEM_PROMPT_STAGE_FIX},
        {"role": "user", "content": render_stage_fix_prompt(request)},
    ]
    endpoint = resolve_endpoint()
    model = resolve_model()
    api_key = resolve_api_key()

    last_detail = "the model returned nothing parsable"
    last_reason = "invalid_output"
    for attempt in (1, 2):
        try:
            text = await _complete(
                messages,
                endpoint=endpoint,
                model=model,
                api_key=api_key,
                timeout=timeout,
                client_factory=client_factory,
            )
        except Exception as exc:  # noqa: BLE001 - every transport fault is one story
            last_detail = f"LLM call failed ({type(exc).__name__}: {exc})"
            last_reason = "transport"
            logger.warning("stage fix draft attempt %s failed: %s", attempt, last_detail)
            if attempt == 1:
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Your previous attempt could not be retrieved "
                            f"({last_detail}). Reply again with STRICT JSON only, "
                            "following the schema exactly."
                        ),
                    }
                )
                continue
            raise StageFixDraftError("transport", last_detail) from exc

        hunks, parse_error = parse_hunks(text, file_path)
        if parse_error is None:
            return hunks

        last_detail = parse_error
        last_reason = "invalid_output"
        logger.warning("stage fix draft attempt %s rejected: %s", attempt, last_detail)
        if attempt == 1:
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "Your previous answer violated the contract:\n"
                        f"- {parse_error}\n"
                        "Reply again with STRICT JSON only, correcting the violation. "
                        "Patch ONLY the offending file shown in CURRENT FILE CONTENTS."
                    ),
                }
            )
            continue

    raise StageFixDraftError(last_reason, last_detail)
