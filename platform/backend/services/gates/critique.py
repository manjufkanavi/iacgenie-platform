# SPDX-License-Identifier: MPL-2.0
"""Dual-model critique pass (EVOLUTION-PLAN F7.7, design step 4).

The fourth step of the Guarded Remediation Loop: AFTER the drafting agent has
proposed a change, the SAME local endpoint answers AGAIN under a different
persona - an adversarial senior SRE whose only job is to ask "what could go
wrong?". Cheap insurance, logged: the verdict lands in ``gate_results`` with
``gate='critique'`` (migration 027 already pins that vocabulary) so the F7.8
approval flow and the GateChecklist UI see it beside G1-G4.

WHY A SECOND PASS ON THE SAME MODEL STILL EARNS ITS KEEP
--------------------------------------------------------
The drafter is incentivised to converge (minimal change, justify the patch);
the critic is incentivised to distrust (assume the patch is wrong until the
diff proves otherwise). Different prompts surface different failure modes of
the same weights - the critic hunts implicit destroys, blast-radius lies and
widened CIDRs/IAM policies that the author's narrative glossed over. It is
NOT a second opinion in the statistical sense and this module never pretends
otherwise: the report meta says plainly that the judgement came from the same
endpoint under a critic persona.

HONESTY RULES (same oath as the deterministic gates)
----------------------------------------------------
* FAIL-CLOSED: a transport fault, an unparsable answer or a schema-violating
  answer that survives the single corrective retry yields an ERROR report -
  inconclusive, never a fabricated "looks fine".
* ANTI-HALLUCINATION IS CHECKED: any ``affected_paths`` the critic cites must
  correspond to files actually shown in the proposal (conservative matcher
  reused from the drafting agent). An invented path invalidates the answer.
* BEST-EFFORT ATTACHMENT: persisting the verdict onto the proposal goes
  through :mod:`services.gates.result_store` and degrades to a disclosed
  descriptor; it never changes the critique verdict.
* TRANSPORT DISCIPLINE COPIED FROM THE DRAFTER: ``enable_thinking=False``,
  low temperature, injectable ``client_factory`` so unit tests never open a
  socket. Endpoint/model/key resolution is IMPORTED from
  :mod:`agents.remediation_agent` on purpose - "same local endpoint" is the
  design's wording, and duplicated resolvers drift apart.
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from agents.remediation_agent import (
    LOCAL_NO_KEY,
    _completion_text,
    _loads_lenient,
    _path_was_shown,
    resolve_api_key,
    resolve_endpoint,
    resolve_model,
    strip_code_fence,
)

from .gate_runner import GateInputError
from .models import CheckResult, GateReport, Reason, Verdict, utc_now_iso, worst

logger = logging.getLogger(__name__)

#: Sampling knobs for the critic. Temperature stays low (a logged judgement
#: should reproduce), token budget smaller than the drafter's because a
#: critique is analysis, not a multi-file patch.
CRITIQUE_TEMPERATURE = 0.2
CRITIQUE_MAX_TOKENS = 4096
DEFAULT_TIMEOUT = 120.0
TIMEOUT_ENV = "CRITIQUE_TIMEOUT_S"

#: Per-file and whole-prompt truncation caps. A proposal diff is usually far
#: smaller; the caps exist so one pathological file cannot blow the context of
#: the very endpoint that just wrote it. Truncation is DISCLOSED in meta.
FILE_CHAR_CAP = 20_000
PROMPT_CHAR_CAP = 60_000

#: Closed vocabularies the critic must answer within. Mirrored by the reason
#: codes below; widening one side without the other rots the aggregation.
RISK_LEVELS = ("low", "medium", "high", "critical")
RECOMMENDATIONS = ("safe_to_apply", "apply_with_caution", "revise_first", "do_not_apply", "cannot_assess")
LIKELIHOODS = ("low", "medium", "high")

#: Honest folding of the two signals into the house verdict ladder. The WORST
#: of (declared risk, recommendation) wins - a "safe_to_apply" stamped on a
#: critical risk is judged by its scarier half, not its calmer one.
_RISK_VERDICT: Dict[str, Verdict] = {
    "low": Verdict.PASS,
    "medium": Verdict.WARN,
    "high": Verdict.FAIL,
    "critical": Verdict.FAIL,
}
_REC_VERDICT: Dict[str, Verdict] = {
    "safe_to_apply": Verdict.PASS,
    "apply_with_caution": Verdict.WARN,
    "revise_first": Verdict.FAIL,
    "do_not_apply": Verdict.FAIL,
    "cannot_assess": Verdict.ERROR,
}

#: Persona + schema, spelled out in full (a schema the model infers is a schema
#: it occasionally reinvents). Deliberately ADVERSARIAL in tone: the drafter's
#: persona pushes toward convergence, this one pushes toward suspicion.
CRITIQUE_SYSTEM_PROMPT = (
    "You are IaCGenie's adversarial infrastructure reviewer - a battle-scarred senior "
    "SRE whose ONLY job is to find what could go WRONG with a proposed remediation "
    "before a human approves it. You did not write the proposal; you assume it is "
    "wrong until the diff proves otherwise. Hunt for: implicit destroys or "
    "resource replacements hiding in 'small' edits, blast-radius declarations that "
    "understate the diff, CIDR or IAM widenings dressed up as fixes, state-loss "
    "opportunities (renames, counts,-for_each reordering), ordering/depends_on "
    "traps, cost surprises, and anything the author's reasoning glosses over. If "
    "the evidence shown is insufficient to judge safely, recommend cannot_assess "
    "rather than guessing. Never invent file paths or quote content that was not "
    "shown. Answer with STRICT JSON only, no markdown fences, matching this schema:\n"
    "{\n"
    '  "risk_level": "low|medium|high|critical",\n'
    '  "recommendation": "safe_to_apply|apply_with_caution|revise_first|do_not_apply|cannot_assess",\n'
    '  "summary": "one paragraph: the largest thing that could go wrong",\n'
    '  "could_go_wrong": [\n'
    "    {\n"
    '      "scenario": "concrete failure mode, not a platitude",\n'
    '      "likelihood": "low|medium|high",\n'
    '      "impact": "what breaks, who notices, how badly",\n'
    '      "mitigation": "what would contain or prevent it",\n'
    '      "affected_paths": ["optional repo-relative paths SHOWN in the proposal"]\n'
    "    }\n"
    "  ],\n"
    '  "hidden_destroys": ["statements if the diff destroys/replaces resources without saying so, else empty"],\n'
    '  "missing_information": ["evidence a careful reviewer would want but was not shown, else empty"]\n'
    "}\n"
    "Rules: could_go_wrong MUST NOT be empty unless you chose cannot_assess. "
    "every affected_paths entry MUST be a path shown in the proposal - inventing "
    "one is a hard failure. Be specific: 'might cause issues' is worthless; name "
    "the resource, the mechanism and the consequence."
)

#: Closes the loop on missing evidence, adapted from the drafter's reminder.
CRITIQUE_EVIDENCE_REMINDER = (
    "\n\nReminder: sections marked '(not supplied)' or '[TRUNCATED]' carry reduced "
    "evidence. Do not speculate about their full contents; if what is missing is "
    "essential to a safe judgement, prefer cannot_assess and list it under "
    "missing_information."
)

#: Pattern for ``+++ b/path`` lines of a unified diff - the paths the diff
#: itself touches, harvested so the anti-hallucination check knows them even
#: when diff_files was not used. Header extraction is plain line parsing
#: (no regex) because this file's toolchain mangles certain spellings.


def _diff_header_paths(diff_text: str) -> List[str]:
    """Paths advertised by the ``+++`` headers of a unified diff."""
    paths: List[str] = []
    for line in (diff_text or "").splitlines():
        if not line.startswith("+++"):
            continue
        path = line[3:].strip()
        if path[:2].lower() == "b/":
            path = path[2:].strip()
        if path and path != "/dev/null":
            paths.append(path)
    return paths


class CritiqueInputError(GateInputError):
    """The proposal handed to the critic has nothing in it to judge."""


# ---------------------------------------------------------------------------
# Payload shaping (DB row -> engine input, inline request -> engine input)
# ---------------------------------------------------------------------------


def _cell_json(value: Any) -> Any:
    """Decode a JSON TEXT cell that drivers may hand back as str or object."""
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, (bytes, bytearray)):
        try:
            value = value.decode("utf-8", "replace")
        except Exception:  # noqa: BLE001 - undecodable cell is an empty cell
            return None
    if isinstance(value, str) and value.strip():
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return None
    return None


def _as_str(value: Any) -> str:
    return "" if value is None else str(value)


def proposal_payload_from_columns(row: Mapping[str, Any]) -> Dict[str, Any]:
    """Map a fetched proposal row (whatever its driver shape) onto engine input.

    Column NAMES are addressed individually (the loaders upstream guarantee a
    named mapping); JSON cells tolerate str/object duality. Unknown/missing
    columns degrade to empties - a critique of a partly-visible proposal is
    still honest as long as the invisibility is visible to the critic.
    """
    diff_files_raw = _cell_json(row.get("diff_files_json"))
    diff_files = (
        [entry for entry in diff_files_raw if isinstance(entry, Mapping)]
        if isinstance(diff_files_raw, list)
        else []
    )
    blast_raw = _cell_json(row.get("blast_radius_json"))
    manifest_raw = _cell_json(row.get("context_manifest_json"))
    return {
        "proposal_id": _as_str(row.get("id")),
        "project_id": _as_str(row.get("project_id")),
        "status": _as_str(row.get("status")),
        "title": _as_str(row.get("title")).strip(),
        "summary": _as_str(row.get("summary")).strip(),
        "reasoning": _as_str(row.get("reasoning")).strip(),
        "expected_outcome": _as_str(row.get("expected_outcome")).strip(),
        "unified_diff": _as_str(row.get("diff_unified")),
        "diff_files": [
            {
                "path": _as_str(entry.get("path")).strip(),
                "before": _as_str(entry.get("before")),
                "after": _as_str(entry.get("after")),
            }
            for entry in diff_files
            if _as_str(entry.get("path")).strip()
        ],
        "blast_radius": dict(blast_raw) if isinstance(blast_raw, Mapping) else None,
        "context_manifest": dict(manifest_raw) if isinstance(manifest_raw, Mapping) else None,
    }


def normalize_inline_proposal(source: Mapping[str, Any]) -> Dict[str, Any]:
    """Coerce a caller-supplied inline proposal into the engine payload shape."""
    diff_files_raw = source.get("diff_files")
    diff_files = (
        [entry for entry in diff_files_raw if isinstance(entry, Mapping)]
        if isinstance(diff_files_raw, (list, tuple))
        else []
    )
    blast = source.get("blast_radius")
    manifest = source.get("context_manifest")
    return {
        "proposal_id": _as_str(source.get("proposal_id") or source.get("id")),
        "project_id": _as_str(source.get("project_id")),
        "status": _as_str(source.get("status")) or "drafted",
        "title": _as_str(source.get("title")).strip(),
        "summary": _as_str(source.get("summary")).strip(),
        "reasoning": _as_str(source.get("reasoning")).strip(),
        "expected_outcome": _as_str(source.get("expected_outcome")).strip(),
        "unified_diff": _as_str(source.get("unified_diff") or source.get("diff_unified")),
        "diff_files": [
            {
                "path": _as_str(entry.get("path")).strip(),
                "before": _as_str(entry.get("before")),
                "after": _as_str(entry.get("after")),
            }
            for entry in diff_files
            if _as_str(entry.get("path")).strip()
        ],
        "blast_radius": dict(blast) if isinstance(blast, Mapping) else None,
        "context_manifest": dict(manifest) if isinstance(manifest, Mapping) else None,
    }


def proposal_has_draft_content(payload: Mapping[str, Any]) -> bool:
    """Does this payload contain ANY drafted substance worth a critique?

    A row straight out of the router (all NULL columns) must be refused rather
    than criticised: judging an empty proposal would manufacture a verdict
    about nothing.
    """
    if not isinstance(payload, Mapping):
        return False
    textual = any(
        _as_str(payload.get(key)).strip()
        for key in ("title", "summary", "reasoning", "expected_outcome", "unified_diff")
    )
    files = payload.get("diff_files")
    has_files = isinstance(files, (list, tuple)) and any(
        isinstance(entry, Mapping) and _as_str(entry.get("path")).strip() for entry in files
    )
    return bool(textual or has_files)


def shown_paths(payload: Mapping[str, Any]) -> List[str]:
    """Every repository path the critic is actually shown (anti-hallucination set)."""
    paths: List[str] = []
    for entry in payload.get("diff_files") or []:
        if isinstance(entry, Mapping):
            path = _as_str(entry.get("path")).strip()
            if path:
                paths.append(path)
    diff = _as_str(payload.get("unified_diff"))
    if diff:
        paths.extend(_diff_header_paths(diff))
    seen: List[str] = []
    for path in paths:
        if path not in seen:
            seen.append(path)
    return seen


# ---------------------------------------------------------------------------
# Prompt rendering (with disclosed truncation)
# ---------------------------------------------------------------------------


def _cap(text: str, limit: int) -> Tuple[str, bool]:
    """Clip to ``limit`` chars; the boolean tells the caller it must disclose."""
    if len(text) <= limit:
        return text, False
    return text[:limit] + "\n[TRUNCATED]", True


def render_critique_prompt(payload: Mapping[str, Any]) -> Tuple[str, Dict[str, Any]]:
    """Build the user-message body + truncation/meta flags for one critique."""
    truncated_any = False
    chunks: List[str] = ["PROPOSAL UNDER REVIEW"]

    for label, key in (
        ("Title", "title"),
        ("Summary", "summary"),
        ("Author's reasoning", "reasoning"),
        ("Expected outcome", "expected_outcome"),
    ):
        text, clipped = _cap(_as_str(payload.get(key)).strip() or "(not supplied)", FILE_CHAR_CAP)
        truncated_any |= clipped
        chunks.append(f"\n{label}:\n{text}")

    blast = payload.get("blast_radius")
    chunks.append(
        "\nDeclared blast radius (by the author, UNVERIFIED):\n"
        + (json.dumps(blast, indent=2, default=str) if isinstance(blast, Mapping) else "(author declared none)")
    )

    chunks.append("\nChanged files:")
    files = [entry for entry in payload.get("diff_files") or [] if isinstance(entry, Mapping)]
    if files:
        for entry in files:
            path = _as_str(entry.get("path")).strip() or "(unnamed)"
            before, clip_a = _cap(_as_str(entry.get("before")), FILE_CHAR_CAP)
            after, clip_b = _cap(_as_str(entry.get("after")), FILE_CHAR_CAP)
            truncated_any |= clip_a or clip_b
            chunks.append(f"\n--- {path} (BEFORE)\n{before}\n+++ {path} (AFTER)\n{after}")
    else:
        diff, clipped = _cap(_as_str(payload.get("unified_diff")).strip(), PROMPT_CHAR_CAP)
        truncated_any |= clipped
        chunks.append(diff or "(no diff supplied - judge the narrative only and weigh cannot_assess)")

    manifest = payload.get("context_manifest")
    if isinstance(manifest, Mapping) and manifest:
        unavailable = sorted(
            str(key)
            for key, value in manifest.items()
            if isinstance(value, Mapping) and value.get("available") is False
        )
        if unavailable:
            chunks.append("\nContext sections NOT available to the author: " + ", ".join(unavailable))

    joined = "\n".join(chunks) + CRITIQUE_EVIDENCE_REMINDER
    if len(joined) > PROMPT_CHAR_CAP:
        joined = joined[:PROMPT_CHAR_CAP] + "\n[TRUNCATED]"
        truncated_any = True
    return joined, {"truncated": truncated_any, "files_shown": len(files)}


# ---------------------------------------------------------------------------
# Validation (checked, not requested - same doctrine as the drafter)
# ---------------------------------------------------------------------------


def validate_critique(payload: Any, known: Sequence[str]) -> List[str]:
    """Enumerate every reason this critique cannot be trusted (empty == usable)."""
    violations: List[str] = []
    if not isinstance(payload, Mapping):
        return [f"response is not a JSON object (got {type(payload).__name__})"]

    risk = str(payload.get("risk_level") or "").strip().lower()
    if risk not in RISK_LEVELS:
        violations.append(f"'risk_level' must be one of {list(RISK_LEVELS)} (got {risk!r})")
    recommendation = str(payload.get("recommendation") or "").strip().lower()
    if recommendation not in RECOMMENDATIONS:
        violations.append(f"'recommendation' must be one of {list(RECOMMENDATIONS)} (got {recommendation!r})")
    if not _as_str(payload.get("summary")).strip():
        violations.append("missing or empty 'summary'")

    findings_raw = payload.get("could_go_wrong")
    findings = findings_raw if isinstance(findings_raw, (list, tuple)) else []
    if not isinstance(findings_raw, (list, tuple)):
        violations.append("'could_go_wrong' must be an array of finding objects")
    for position, entry in enumerate(findings):
        if not isinstance(entry, Mapping):
            violations.append(f"could_go_wrong[{position}] is not an object")
            continue
        for key in ("scenario", "impact", "mitigation"):
            if not _as_str(entry.get(key)).strip():
                violations.append(f"could_go_wrong[{position}] has no '{key}'")
        likelihood = str(entry.get("likelihood") or "").strip().lower()
        if likelihood not in LIKELIHOODS:
            violations.append(f"could_go_wrong[{position}].likelihood must be one of {list(LIKELIHOODS)}")
        affected = entry.get("affected_paths")
        if affected is not None:
            if not isinstance(affected, (list, tuple)):
                violations.append(f"could_go_wrong[{position}].affected_paths must be an array")
            else:
                for path in affected:
                    candidate = _as_str(path).strip()
                    if known and not _path_was_shown(candidate, list(known)):
                        violations.append(
                            f"could_go_wrong[{position}].affected_paths entry '{candidate}' was not among "
                            f"the files shown in the proposal (allowed: {', '.join(sorted(set(known)))})"
                        )

    if recommendation == "cannot_assess" and not findings:
        # cannot_assess with zero explanation hides behind its own verdict.
        missing = payload.get("missing_information")
        if not isinstance(missing, (list, tuple)) or not any(_as_str(item).strip() for item in missing):
            violations.append("cannot_assess requires either findings or a non-empty 'missing_information'")
    if recommendation != "cannot_assess" and not findings:
        violations.append("'could_go_wrong' must not be empty unless the recommendation is cannot_assess")
    return violations


def _accept_critique(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """Normalise a validated critique into the shape stored in report meta."""
    findings: List[Dict[str, Any]] = []
    for entry in payload.get("could_go_wrong") or []:
        if not isinstance(entry, Mapping):
            continue
        findings.append(
            {
                "scenario": _as_str(entry.get("scenario")).strip(),
                "likelihood": str(entry.get("likelihood") or "").strip().lower(),
                "impact": _as_str(entry.get("impact")).strip(),
                "mitigation": _as_str(entry.get("mitigation")).strip(),
                "affected_paths": [
                    _as_str(path).strip()
                    for path in (entry.get("affected_paths") or [])
                    if _as_str(path).strip()
                ]
                if isinstance(entry.get("affected_paths"), (list, tuple))
                else [],
            }
        )
    string_list = lambda key: [  # noqa: E731 - tiny projection, readability wins
        _as_str(item).strip()
        for item in (payload.get(key) or [])
        if isinstance(item, (str, int, float)) and _as_str(item).strip()
    ] if isinstance(payload.get(key), (list, tuple)) else []
    return {
        "risk_level": str(payload.get("risk_level") or "").strip().lower(),
        "recommendation": str(payload.get("recommendation") or "").strip().lower(),
        "summary": _as_str(payload.get("summary")).strip(),
        "could_go_wrong": findings,
        "hidden_destroys": string_list("hidden_destroys"),
        "missing_information": string_list("missing_information"),
    }


# ---------------------------------------------------------------------------
# Report assembly
# ---------------------------------------------------------------------------


def _finding_reasons(critique: Mapping[str, Any]) -> List[Reason]:
    """Explainable reasons for the checklist UI: one line per finding + globals."""
    reasons: List[Reason] = [
        Reason(
            code="critique.overall",
            message=critique.get("summary") or "The critic saw nothing specific to report.",
            detail=f"risk_level={critique.get('risk_level')}; recommendation={critique.get('recommendation')}",
        )
    ]
    for position, finding in enumerate(critique.get("could_go_wrong") or [], start=1):
        reasons.append(
            Reason(
                code=f"critique.scenario_{position}",
                message=f"{finding.get('scenario', '')} Impact: {finding.get('impact', '')}".strip(),
                detail=(
                    f"likelihood={finding.get('likelihood', '?')}; "
                    f"mitigation: {finding.get('mitigation', '')}"
                ).strip(),
            )
        )
    for statement in critique.get("hidden_destroys") or []:
        reasons.append(Reason(code="critique.hidden_destroy", message=statement))
    for gap in critique.get("missing_information") or []:
        reasons.append(Reason(code="critique.missing_information", message=gap))
    return reasons


def _error_report(
    detail: str,
    *,
    code: str,
    model: str,
    started_at: str,
    started_monotonic: float,
    meta_extra: Optional[Mapping[str, Any]] = None,
) -> GateReport:
    """Fail-closed ERROR report: inconclusive is reported, never smoothed away."""
    meta = {
        "model": model,
        "same_endpoint_as_drafter": True,
        "attempts_note": "critique inconclusive - verdict ERROR, never PASS",
    }
    if meta_extra:
        meta.update(meta_extra)
    return GateReport(
        gate="critique",
        verdict=Verdict.ERROR,
        checks=[
            CheckResult(
                gate="critique",
                check="dual_model_review",
                tool=model,
                verdict=Verdict.ERROR,
                reasons=[Reason(code=code, message=detail)],
                duration_ms=int((time.monotonic() - started_monotonic) * 1000),
                output_tail=detail[-2000:],
                meta=dict(meta),
            )
        ],
        started_at=started_at,
        finished_at=utc_now_iso(),
        meta=dict(meta),
    )


# ---------------------------------------------------------------------------
# The critic
# ---------------------------------------------------------------------------


class CritiqueReviewer:
    """Runs ONE adversarial critique of a drafted proposal.

    Stateless like the drafting agent; endpoint/model/key resolution is shared
    with it (same local endpoint, different persona). ``client_factory`` is the
    test seam - nothing here opens a socket unless asked to.
    """

    def __init__(
        self,
        *,
        endpoint: Optional[str] = None,
        model: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout: Optional[float] = None,
        client_factory: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.endpoint = resolve_endpoint(endpoint)
        self.model = resolve_model(model)
        self.api_key = resolve_api_key(api_key)
        if timeout is None:
            raw = (os.getenv(TIMEOUT_ENV, "") or "").strip()
            try:
                timeout = float(raw) if raw else DEFAULT_TIMEOUT
            except ValueError:
                timeout = DEFAULT_TIMEOUT
        self.timeout = float(timeout)
        self.client_factory = client_factory

    def _factory(self) -> Callable[[Dict[str, str]], Any]:
        if self.client_factory is not None:
            return self.client_factory

        def _default(headers: Dict[str, str]) -> Any:
            import httpx  # lazy: importing this module must not need networking

            return httpx.AsyncClient(headers=headers)

        return _default

    async def _complete(self, messages: List[Dict[str, str]]) -> str:
        """One chat-completions round trip; raises on any transport fault."""
        headers = {"Authorization": f"Bearer {self.api_key or LOCAL_NO_KEY}"}
        body = {
            "model": self.model,
            "messages": messages,
            "temperature": CRITIQUE_TEMPERATURE,
            "max_tokens": CRITIQUE_MAX_TOKENS,
            # House rule inherited from the drafter: server-side thinking eats
            # the budget and truncates the answer. Templates unaware of the key
            # simply ignore it.
            "chat_template_kwargs": {"enable_thinking": False},
        }
        client = self._factory()(headers)
        async with client as active:
            response = await active.post(self.endpoint, json=body, timeout=self.timeout)
            raise_for_status = getattr(response, "raise_for_status", None)
            if callable(raise_for_status):
                raise_for_status()
            payload = response.json() if hasattr(response, "json") else response
        return _completion_text(payload)


async def run_critique(
    proposal: Mapping[str, Any],
    *,
    endpoint: Optional[str] = None,
    model: Optional[str] = None,
    api_key: Optional[str] = None,
    timeout: Optional[float] = None,
    client_factory: Optional[Callable[..., Any]] = None,
) -> GateReport:
    """Critique ONE drafted proposal; ALWAYS returns a GateReport, never raises
    for model-side faults (they become disclosed ERROR verdicts).

    Raises :class:`CritiqueInputError` only when the payload itself is
    unusable (not a mapping / nothing drafted) - a programming or wiring error,
    not a model outcome.
    """
    if not isinstance(proposal, Mapping):
        raise CritiqueInputError(f"proposal must be a mapping (got {type(proposal).__name__})")
    if not proposal_has_draft_content(proposal):
        raise CritiqueInputError(
            "proposal carries no drafted content (no title/summary/reasoning/diff) - "
            "there is nothing to critique; draft it first (F7.3)"
        )

    reviewer = CritiqueReviewer(
        endpoint=endpoint, model=model, api_key=api_key, timeout=timeout, client_factory=client_factory
    )
    started_at = utc_now_iso()
    started_mono = time.monotonic()
    rendered, render_meta = render_critique_prompt(proposal)
    known = shown_paths(proposal)
    messages: List[Dict[str, str]] = [
        {"role": "system", "content": CRITIQUE_SYSTEM_PROMPT},
        {"role": "user", "content": rendered},
    ]

    last_detail = "the critic returned nothing parsable"
    last_code = "critique.bad_response"
    for attempt in (1, 2):
        try:
            text = await reviewer._complete(messages)
        except Exception as exc:  # noqa: BLE001 - every transport fault is one story
            last_detail = f"LLM call failed ({type(exc).__name__}: {exc})"
            last_code = "critique.transport_error"
            logger.warning("critique attempt %s failed: %s", attempt, last_detail)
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
            return _error_report(
                last_detail,
                code=last_code,
                model=reviewer.model,
                started_at=started_at,
                started_monotonic=started_mono,
                meta_extra={"attempts": attempt, **render_meta},
            )

        parsed = _loads_lenient(strip_code_fence(text))
        if parsed is None:
            last_detail = "response was not parsable JSON"
            last_code = "critique.bad_response"
            logger.warning("critique attempt %s returned unparsable output", attempt)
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
            return _error_report(
                last_detail,
                code=last_code,
                model=reviewer.model,
                started_at=started_at,
                started_monotonic=started_mono,
                meta_extra={"attempts": attempt, **render_meta},
            )

        violations = validate_critique(parsed, known)
        if not violations:
            critique = _accept_critique(parsed)
            verdict = worst(
                _RISK_VERDICT[critique["risk_level"]],
                _REC_VERDICT[critique["recommendation"]],
            )
            meta = {
                "model": reviewer.model,
                "endpoint": reviewer.endpoint,
                "same_endpoint_as_drafter": True,
                "nature": "probabilistic second opinion from the SAME local endpoint "
                "under a critic persona - advisory depth, not a deterministic proof",
                "attempts": attempt,
                "proposal_id": _as_str(proposal.get("proposal_id")) or None,
                "shown_paths": known,
                **render_meta,
                "critique": critique,
            }
            check = CheckResult(
                gate="critique",
                check="dual_model_review",
                tool=reviewer.model,
                verdict=verdict,
                reasons=_finding_reasons(critique),
                duration_ms=int((time.monotonic() - started_mono) * 1000),
                output_tail=json.dumps(critique, default=str)[-2000:],
                meta={key: value for key, value in meta.items() if key != "critique"},
            )
            return GateReport(
                gate="critique",
                verdict=verdict,
                checks=[check],
                started_at=started_at,
                finished_at=utc_now_iso(),
                meta=meta,
            )

        last_detail = "; ".join(violations)
        last_code = "critique.schema_violation"
        logger.warning("critique attempt %s rejected: %s", attempt, last_detail)
        if attempt == 1:
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "Your previous answer violated the contract:\n"
                        + "\n".join(f"- {violation}" for violation in violations)
                        + "\nReply again with STRICT JSON only, correcting every violation. "
                        "cite ONLY paths shown in the proposal."
                    ),
                }
            )
            continue

    # Exhausted the single corrective retry on schema violations.
    return _error_report(
        last_detail,
        code=last_code,
        model=reviewer.model,
        started_at=started_at,
        started_monotonic=started_mono,
        meta_extra={"attempts": 2, **render_meta},
    )


async def run_critique_with_attachment(
    proposal: Mapping[str, Any],
    *,
    proposal_id: Optional[str] = None,
    adapter: Any = None,
    **engine_kwargs: Any,
) -> Dict[str, Any]:
    """Critique and (best effort) ATTACH the report to ``proposal_id`` (F7.7).

    Mirrors :func:`services.gates.sandbox_g4.run_g4_with_attachment`: returns
    ``{"report": <serialised GateReport>, "attachment": <descriptor>}``;
    attachment failure never changes the verdict and is disclosed instead.
    ``adapter`` is an OPTIONAL explicit DB seam (Celery passes the adapter it
    already loaded the proposal with; tests inject a recorder); without it the
    attachment falls back to the lazy ``result_store`` edge.
    """
    from . import result_store  # lazy: the DB seam stays out of the engine

    report = await run_critique(proposal, **engine_kwargs)
    attachment = await result_store.attach_gate_report(report, proposal_id=proposal_id, adapter=adapter)
    return {"report": report.to_dict(), "attachment": attachment}


# ---------------------------------------------------------------------------
# Loading a persisted proposal for critique (lazy DB edge, result_store pattern)
# ---------------------------------------------------------------------------

_LOAD_COLUMNS = (
    "id",
    "project_id",
    "status",
    "title",
    "summary",
    "reasoning",
    "expected_outcome",
    "diff_unified",
    "diff_files_json",
    "blast_radius_json",
    "context_manifest_json",
)

_LOAD_SQL = "SELECT " + ", ".join(_LOAD_COLUMNS) + " FROM remediation_proposals WHERE id = %(proposal_id)s"


def _named_row(row: Any) -> Optional[Dict[str, Any]]:
    """Name one driver row however it arrived (dict / sqlite Row / SA Row)."""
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


def _positional_row(row: Any) -> Optional[Dict[str, Any]]:
    """Zip a positional row onto :data:`_LOAD_COLUMNS`, proving its identity."""
    if not isinstance(row, (list, tuple)):
        return None
    return {column: (row[position] if position < len(row) else None) for position, column in enumerate(_LOAD_COLUMNS)}


async def load_proposal_payload(proposal_id: str, *, adapter: Any = None) -> Optional[Dict[str, Any]]:
    """Fetch a persisted proposal and shape it for the critic, or ``None``.

    ``None`` means "no such row" (the router answers 404); a row that arrives
    UNNAMED falls back to the explicit column list and is only trusted when it
    identifies itself as the requested id - writing a critique against the
    wrong proposal would be worse than none.
    """
    from . import result_store  # lazy: DB edge, same pattern as attach_gate_report

    ident = str(proposal_id or "").strip()
    if not ident:
        return None
    db = adapter if adapter is not None else result_store._current_adapter()
    if db is None:
        return None
    try:
        result = await result_store._run_sql(db, _LOAD_SQL, {"proposal_id": ident})
    except Exception as exc:  # noqa: BLE001 - a missing table is absence, not a crash
        logger.warning("critique loader: proposal %s unreadable: %s", ident, exc)
        return None
    rows = result if isinstance(result, (list, tuple)) else []
    if not rows:
        return None
    row = _named_row(rows[0])
    if row is not None:
        return proposal_payload_from_columns(row)
    mapped = _positional_row(rows[0])
    if mapped is not None and str(mapped.get("id") or "") == ident:
        return proposal_payload_from_columns(mapped)
    logger.warning("critique loader: unnamed row for %s could not be trusted; treating as absent", ident)
    return None