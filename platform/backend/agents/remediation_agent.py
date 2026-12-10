# SPDX-License-Identifier: MPL-2.0
"""Remediation drafting agent (EVOLUTION-PLAN F7.3, design step 3).

One job: turn an assembled RAG context into a PROPOSED unified diff plus the
reasoning a reviewer needs. It does not gate, apply, approve or rollback - those
are F7.4-F7.9 - and it never claims to have done any of them.

THE PERSONA IS A GUARDRAIL, NOT A MOOD
--------------------------------------
"a guarded junior SRE, propose the MINIMAL change" is doing real work: the
failure mode of an unqualified coding model on infrastructure code is ambition
(it refactors, renames, "cleans up"), and every unnecessary line is another
destroy opportunity hiding in a diff. Minimality is the property that keeps the
blast radius reviewable by a tired human at 22:00.

ANTI-HALLUCINATION IS ENFORCED, NOT REQUESTED
---------------------------------------------
The model is ASKED to patch only files it was shown, and then the answer is
CHECKED: every ``diff_files[].path`` must correspond to a file present in the
rendered context. An invented path is a validation failure, not a warning - a
patch against a file nobody showed you cannot be reviewed, tested or rolled
back, so shipping it would launder a fabrication into an artefact. One
corrective retry (quoting the exact violation) is offered; a second failure
raises :class:`RemediationDraftError`. The caller stores that failure in
``draft_error`` and leaves the proposal ``drafted``: a failed draft is a visible
gap, never a plausible-looking empty proposal.

HOUSE RULES OBSERVED
--------------------
* ``chat_template_kwargs={"enable_thinking": False}`` on every request - the same
  non-negotiable the coder call in :mod:`celery_worker` and the clarify agent use,
  because a thinking preamble eats the token budget and returns a truncated diff.
* Low temperature (0.1): a proposal is an engineering artefact, not a brainstorm.
* Transport is injectable (``client_factory``) so unit tests never open a socket.
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from llm.model_config import DEFAULT_PROVIDER, resolve_fallback_base_url
from services.remediation.context_assembler import render_context_for_prompt

logger = logging.getLogger(__name__)

#: Path appended to base_url to form the chat completions endpoint.
CHAT_COMPLETIONS_PATH = "/chat/completions"

#: Spellings that already denote a completions endpoint (vendors differ).
COMPLETION_SUFFIXES = ("/chat/completions", "/completions")

#: Bearer token used when no key is configured. Local OpenAI-compatible servers
#: (LM Studio, llama.cpp, vLLM) do not check it; sending SOMETHING avoids the
#: 401-from-the-proxy-instead-of-the-model confusion.
LOCAL_NO_KEY = "local-no-key"

#: Sampling knobs. Temperature is low because determinism aids review; the token
#: budget is generous because a multi-file diff truncated mid-expression is
#: useless (learned the hard way in the coder call).
TEMPERATURE = 0.1
MAX_TOKENS = 8192
DEFAULT_TIMEOUT = 180.0

#: Env vars consulted when the constructor is given nothing (order matters).
ENDPOINT_ENVS = ("LLM_ENDPOINT",)
MODEL_ENVS = ("MODEL_NAME", "REMEDIATION_LLM_MODEL")
API_KEY_ENVS = ("LLM_API_KEY",)
BASE_URL_ENVS = ("LLM_BASE_URL", "CUSTOM_API_BASE", "OPENAI_API_BASE", "OLLAMA_API_BASE")

#: Keys every valid proposal must carry. ``unified_diff``/``diff_files`` are
#: governed separately: at least ONE of them must be non-empty.
REQUIRED_KEYS = ("title", "summary", "reasoning", "expected_outcome")
DIFF_KEYS = ("unified_diff", "diff_files")

#: One wrapping ```json fence is tolerated (models ignore instructions about
#: fences constantly); TWO stacked wrappers indicate a confused model, and
#: stripping only the outer one leaves invalid JSON that fails validation loudly.
_CODE_FENCE = re.compile(r"^```[a-zA-Z0-9_-]*\s*\n(?P<body>.*?)\n?```$", re.DOTALL)

#: Persona + schema. Spelled out in full: a schema the model infers is a schema
#: it occasionally reinvents, and every deviation costs a retry round.
SYSTEM_PROMPT = (
    "You are IaCGenie's remediation drafting agent, a guarded junior SRE. "
    "Propose the MINIMAL change that converges live infrastructure to the desired "
    "state. Emit a unified diff against the repository files shown. Never introduce "
    "destroys implicitly; if a destroy is unavoidable say so explicitly in "
    "reasoning. Answer with STRICT JSON only, no markdown fences, matching this "
    "schema:\n"
    "{\n"
    '  "title": "short imperative summary, <= 80 chars",\n'
    '  "summary": "one paragraph: what drifts and what this patch does",\n'
    '  "reasoning": "why THIS is the minimal converging change; name any destroy explicitly",\n'
    '  "expected_outcome": "observable result after apply, e.g. \'SG ingress converges to code; no destroys\'",\n'
    '  "unified_diff": "standard unified diff text against the shown files (may be empty if diff_files is used)",\n'
    '  "diff_files": [\n'
    "    {\n"
    '      "path": "exact repository-relative path from the REPO HEAD section",\n'
    '      "before": "original file content",\n'
    '      "after": "modified file content",\n'
    '      "added": 0,\n'
    '      "removed": 0\n'
    "    }\n"
    "  ],\n"
    '  "blast_radius": {\n'
    '    "resources_added": 0,\n'
    '    "resources_changed": 0,\n'
    '    "resources_destroyed": 0,\n'
    '    "environments": [],\n'
    '    "estimated_cost_delta_usd": null,\n'
    '    "notes": []\n'
    "  }\n"
    "}\n"
    "Rules: diff_files[].path MUST be a path listed in the REPO HEAD section - "
    "inventing a file is a hard failure. Omit blast_radius (use null) only when "
    "you genuinely cannot assess impact; never guess a cost figure."
)

#: Appended to the rendered context: closes the loop on the availability markers
#: so "no evidence" cannot be smoothed over into confident narration.
UNAVAILABLE_REMINDER = (
    "\n\nReminder: any section marked [UNAVAILABLE: ...] carries NO evidence. "
    "Do not speculate about its contents, do not assume defaults for it, and do "
    "not cite it as justification. If the missing evidence is essential to a safe "
    "proposal, say so in reasoning instead of inventing it."
)


class RemediationDraftError(RuntimeError):
    """Drafting failed - and the reason is structured enough to act upon.

    Carried back to the caller (``celery_worker.remediation_draft``) which stores
    ``str(exc)`` in ``remediation_proposals.draft_error``. ``reason`` is a short
    machine-readable tag (``invalid_proposal``, ``transport``, ``bad_response``);
    ``detail`` is the human sentence, including the exact validation violations.
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = str(reason or "draft_failed")
        self.detail = str(detail or "")
        super().__init__(f"{self.reason}: {self.detail}" if self.detail else self.reason)


# ---------------------------------------------------------------------------
# Endpoint resolution (explicit args win, then env, then the house fallback)
# ---------------------------------------------------------------------------


def _first_env(names: Sequence[str]) -> str:
    for name in names:
        value = os.getenv(name, "")
        if value and value.strip():
            return value.strip()
    return ""


def resolve_endpoint(explicit: Optional[str] = None) -> str:
    """Chat-completions URL: explicit, then ``LLM_ENDPOINT``, then base+fence.

    A URL that already ends in a completions path is respected as-is (operators
    paste the full URL out of their proxy's docs); anything else is treated as an
    OpenAI ROOT and extended, because doubling the suffix yields a 404 that reads
    like a model problem rather than a configuration one.
    """
    endpoint = (explicit or "").strip() or _first_env(ENDPOINT_ENVS)
    if endpoint:
        cleaned = endpoint.rstrip("/")
        if cleaned.endswith(COMPLETION_SUFFIXES):
            return cleaned
        return cleaned + CHAT_COMPLETIONS_PATH
    base = _first_env(BASE_URL_ENVS) or resolve_fallback_base_url(DEFAULT_PROVIDER)
    if not base:
        raise ValueError(
            "No endpoint or base_url configured for remediation agent — "
            "set REMEDIATION_ENDPOINT, REMEDIATION_BASE_URL, or CUSTOM_API_BASE env var"
        )
    return f"{base.rstrip('/')}{CHAT_COMPLETIONS_PATH}"


def resolve_model(explicit: Optional[str] = None) -> str:
    """Model name: explicit, then env, then a neutral placeholder.

    The placeholder is not a lie about which model serves the request - local
    proxies route on their own configuration - but it must be NON-EMPTY because
    OpenAI-shaped servers reject a missing ``model`` field outright.
    """
    return (explicit or "").strip() or _first_env(MODEL_ENVS) or "local-model"


def resolve_api_key(explicit: Optional[str] = None) -> str:
    return (explicit or "").strip() or _first_env(API_KEY_ENVS) or LOCAL_NO_KEY


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def strip_code_fence(text: str) -> str:
    """Unwrap ONE ```` ```json ```` fence; leave everything else untouched."""
    stripped = (text or "").strip()
    match = _CODE_FENCE.match(stripped)
    return match.group("body").strip() if match else stripped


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


def _line_counts(before: str, after: str) -> Dict[str, int]:
    """Symmetric-difference line tally, mirroring the frontend's RepairFileDiff.

    Multiset subtraction rather than a positional diff: the UI shows additions and
    removals as independent quantities, and reproducing that arithmetic here means
    the badge on the proposal card agrees with the numbers the agent reported.
    """
    from collections import Counter

    before_lines = before.splitlines() if before else []
    after_lines = after.splitlines() if after else []
    before_counts = Counter(before_lines)
    after_counts = Counter(after_lines)
    shared = sum((before_counts & after_counts).values())
    return {
        "added": max(0, sum(after_counts.values()) - shared),
        "removed": max(0, sum(before_counts.values()) - shared),
    }


def _known_paths(context: Mapping[str, Any]) -> List[str]:
    """Every repository path the agent was actually shown."""
    repo = context.get("repo_head") if isinstance(context, Mapping) else None
    files = repo.get("files") if isinstance(repo, Mapping) else None
    if not isinstance(files, Mapping):
        return []
    return [str(path) for path in files if str(path).strip()]


def _path_was_shown(path: str, known: Sequence[str]) -> bool:
    """Did the context contain this file? Exact, suffix, or unambiguous basename.

    Basename tolerance exists because models habitually shorten ``infra/network/main.tf``
    to ``main.tf``; it stays CONSERVATIVE (a basename shared by two shown files is
    not evidence of anything), so genuine invention still fails validation.
    """
    candidate = str(path or "").strip().lstrip("./")
    if not candidate:
        return False
    if candidate in known:
        return True
    normalised_known = [entry.lstrip("./") for entry in known]
    if any(entry == candidate or entry.endswith("/" + candidate) for entry in normalised_known):
        return True
    basename = candidate.rsplit("/", 1)[-1]
    matches = {entry.rsplit("/", 1)[-1] for entry in normalised_known}
    return len(matches) == 1 and basename in matches


def _normalize_diff_files(raw: Any) -> List[Dict[str, Any]]:
    """Coerce ``diff_files`` into the RepairFileDiff shape, filling in counts."""
    files: List[Dict[str, Any]] = []
    if not isinstance(raw, (list, tuple)):
        return files
    for entry in raw:
        if not isinstance(entry, Mapping):
            continue
        path = str(entry.get("path") or "").strip()
        if not path:
            continue
        before = str(entry.get("before") or "")
        after = str(entry.get("after") or "")
        counts = _line_counts(before, after)
        try:
            added = int(entry.get("added")) if entry.get("added") is not None else counts["added"]
        except (TypeError, ValueError):
            added = counts["added"]
        try:
            removed = int(entry.get("removed")) if entry.get("removed") is not None else counts["removed"]
        except (TypeError, ValueError):
            removed = counts["removed"]
        files.append({"path": path, "before": before, "after": after, "added": added, "removed": removed})
    return files


def validate_proposal(payload: Any, known: Sequence[str]) -> List[str]:
    """Enumerate every reason this answer cannot be trusted (empty == usable).

    Collecting ALL violations before reporting matters: a corrective retry that
    quotes one problem at a time burns a round trip per mistake, and the model
    tends to make several at once.
    """
    violations: List[str] = []
    if not isinstance(payload, Mapping):
        return [f"response is not a JSON object (got {type(payload).__name__})"]

    for key in REQUIRED_KEYS:
        if not str(payload.get(key) or "").strip():
            violations.append(f"missing or empty required key '{key}'")

    unified = str(payload.get("unified_diff") or "")
    raw_files = payload.get("diff_files")
    file_list = raw_files if isinstance(raw_files, (list, tuple)) else []
    if not unified.strip() and not file_list:
        violations.append("neither 'unified_diff' nor a non-empty 'diff_files' array was provided")

    if raw_files is not None and not isinstance(raw_files, (list, tuple)):
        violations.append("'diff_files' must be an array of {path,before,after,added,removed} objects")
    for position, entry in enumerate(file_list):
        if not isinstance(entry, Mapping):
            violations.append(f"diff_files[{position}] is not an object")
            continue
        path = str(entry.get("path") or "").strip()
        if not path:
            violations.append(f"diff_files[{position}] has no 'path'")
            continue
        if known and not _path_was_shown(path, known):
            violations.append(
                f"diff_files[{position}].path '{path}' was not among the files shown in the "
                f"context (allowed: {', '.join(sorted(known))})"
            )

    blast = payload.get("blast_radius")
    if blast is not None and not isinstance(blast, Mapping):
        violations.append("'blast_radius' must be an object or null")

    return violations


# ---------------------------------------------------------------------------
# The agent
# ---------------------------------------------------------------------------


class RemediationDraftingAgent:
    """Drafts ONE remediation proposal from an assembled context.

    Stateless by design: an instance is cheap, holds no session, and can be
    constructed inside a Celery task without worrying about what a previous task
    left behind. Injection points are ``endpoint``/``model``/``api_key`` (also
    readable from the environment) and ``client_factory`` for tests.
    """

    def __init__(
        self,
        *,
        endpoint: Optional[str] = None,
        model: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout: float = DEFAULT_TIMEOUT,
        client_factory: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.endpoint = resolve_endpoint(endpoint)
        self.model = resolve_model(model)
        self.api_key = resolve_api_key(api_key)
        self.timeout = float(timeout)
        #: Seam for tests (and for anyone routing through a bespoke transport).
        #: Defaults to httpx.AsyncClient, imported lazily so importing this module
        #: never drags in a networking dependency.
        self.client_factory = client_factory

    # -- transport -----------------------------------------------------
    def _factory(self) -> Callable[[Dict[str, str]], Any]:
        if self.client_factory is not None:
            return self.client_factory

        def _default(headers: Dict[str, str]) -> Any:
            import httpx  # lazy: see the constructor comment

            return httpx.AsyncClient(headers=headers)

        return _default

    def _payload(self, messages: List[Dict[str, str]]) -> Dict[str, Any]:
        return {
            "model": self.model,
            "messages": messages,
            "temperature": TEMPERATURE,
            "max_tokens": MAX_TOKENS,
            # Non-negotiable house rule (see the coder block in celery_worker.py):
            # server-side thinking consumes the budget and truncates the diff.
            # Templates that do not know the key simply ignore it.
            "chat_template_kwargs": {"enable_thinking": False},
        }

    async def _complete(self, messages: List[Dict[str, str]]) -> str:
        """One chat-completions round trip; raises on any transport fault."""
        headers = {"Authorization": f"Bearer {self.api_key or LOCAL_NO_KEY}"}
        body = self._payload(messages)
        client = self._factory()(headers)
        async with client as active:
            response = await active.post(self.endpoint, json=body, timeout=self.timeout)
            raise_for_status = getattr(response, "raise_for_status", None)
            if callable(raise_for_status):
                raise_for_status()
            payload = response.json() if hasattr(response, "json") else response
        return _completion_text(payload)

    # -- public API ----------------------------------------------------
    async def draft(self, context: Dict[str, Any]) -> Dict[str, Any]:
        """Produce a validated proposal, or raise :class:`RemediationDraftError`.

        Exactly ONE corrective retry is offered - for validation failures and for
        transport faults alike - because a second identical request to a model that
        just misunderstood is rarely informative, and an endless loop of them is a
        cost incident. There is deliberately no "best effort" fallback: a
        fabricated proposal is worse than an honest failure.
        """
        if not isinstance(context, Mapping):
            raise RemediationDraftError("bad_context", "assemble_context() must receive a mapping")

        known = _known_paths(context)
        rendered = render_context_for_prompt(dict(context))
        messages: List[Dict[str, str]] = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": rendered + UNAVAILABLE_REMINDER},
        ]

        last_detail = "the model returned nothing parsable"
        for attempt in (1, 2):
            try:
                text = await self._complete(messages)
            except Exception as exc:  # noqa: BLE001 - every transport fault is one story
                last_detail = f"LLM call failed ({type(exc).__name__}: {exc})"
                logger.warning("remediation draft attempt %s failed: %s", attempt, last_detail)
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
                raise RemediationDraftError("transport", last_detail) from exc

            payload = _loads_lenient(strip_code_fence(text))
            if payload is None:
                last_detail = "response was not parsable JSON"
                logger.warning("remediation draft attempt %s returned unparsable output", attempt)
                if attempt == 1:
                    messages.append(
                        {
                            "role": "user",
                            "content": (
                                "Your previous answer was not valid JSON. Reply with STRICT "
                                "JSON only - no prose, no markdown fences - matching the schema."
                            ),
                        }
                    )
                    continue
                raise RemediationDraftError("bad_response", last_detail)

            violations = validate_proposal(payload, known)
            if not violations:
                return _accepted(payload)

            last_detail = "; ".join(violations)
            logger.warning(
                "remediation draft attempt %s rejected: %s", attempt, last_detail
            )
            if attempt == 1:
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Your previous answer violated the contract:\n"
                            + "\n".join(f"- {violation}" for violation in violations)
                            + "\nReply again with STRICT JSON only, correcting every violation. "
                            "Patch ONLY files that appear in the REPO HEAD section."
                        ),
                    }
                )
                continue

        raise RemediationDraftError("invalid_proposal", last_detail)


def _loads_lenient(text: str) -> Optional[Dict[str, Any]]:
    """Parse the model's JSON, tolerating a stray trailing newline or prose tail.

    Extraction is limited to the outermost brace span: searching deeper for
    "balanced" JSON invites harvesting a fragment of a diff string as the answer.
    """
    candidate = (text or "").strip()
    if not candidate:
        return None
    try:
        parsed = json.loads(candidate)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        pass
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        parsed = json.loads(candidate[start : end + 1])
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _accepted(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """Shape a validated answer into the dict the worker persists."""
    blast = payload.get("blast_radius")
    return {
        "title": str(payload.get("title") or "").strip(),
        "summary": str(payload.get("summary") or "").strip(),
        "reasoning": str(payload.get("reasoning") or "").strip(),
        "expected_outcome": str(payload.get("expected_outcome") or "").strip(),
        "unified_diff": str(payload.get("unified_diff") or ""),
        "diff_files": _normalize_diff_files(payload.get("diff_files")),
        "blast_radius": dict(blast) if isinstance(blast, Mapping) else None,
    }
