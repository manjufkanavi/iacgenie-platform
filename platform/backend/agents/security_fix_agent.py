# SPDX-License-Identifier: MPL-2.0
"""Security-fix drafting agent (kanban t_8b931129, card P2a).

One job: turn scanner findings + the current file contents into a PROPOSED
minimal code fix, under a hard NO-SUPPRESSION guarantee (decision D5): the
proposal must change CODE - never silence a finding via ``.trivyignore``,
``.checkov.yaml``, policy/conftest/rego/sentinel files or inline skip markers
(``trivy:ignore``, ``checkov:skip``, ``#noqa``-style).

WHY THIS IS A SEPARATE AGENT
----------------------------
It SUBCLASSES :class:`agents.remediation_agent.RemediationDraftingAgent` and
overrides ONLY ``draft()``: the transport seam, endpoint resolution, house rules
(temperature 0.1, thinking off) and the one-corrective-retry budget are inherited
verbatim. Everything shared (RemediationDraftError, validate_proposal,
strip_code_fence, _loads_lenient, _accepted, _normalize_diff_files) is IMPORTED
from that module rather than duplicated or edited - single source of truth.

THE GUARANTEE IS CHECKED, NOT ASKED FOR
---------------------------------------
Like the anti-hallucination rule in the parent, the no-suppression rule is
ENFORCED post-generation by :func:`validate_no_suppression`: every touched path
and every ADDED line is scanned, and a proposal that suppresses instead of
fixing fails validation. One corrective retry quoting EVERY violation is offered;
a second failure raises ``RemediationDraftError("suppression_violation", ...)``.
The worker stores that reason in ``draft_error`` and leaves the proposal
``drafted``: a refused draft is a visible gap, never a laundered workaround.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from typing import Any, Dict, List, Mapping

from agents.remediation_agent import (
    LOCAL_NO_KEY,
    RemediationDraftError,
    RemediationDraftingAgent,
    _accepted,
    _loads_lenient,
    _normalize_diff_files,
    resolve_api_key,
    resolve_endpoint,
    resolve_model,
    strip_code_fence,
    validate_proposal,
)

logger = logging.getLogger(__name__)

#: The proposal kind this agent drafts, as recorded in context_manifest_json.
PROPOSAL_KIND_SECURITY_FIXES = "security_fixes"

#: The per-row audit discriminator (created_by_agent) for this agent's rows.
SECURITY_FIX_AGENT = "security-fix-agent"

#: Intake size guard: the findings + file contents ride inside the existing
#: ``context_manifest_json`` column (no migration), so the payload is bounded.
MAX_CONTENT_BYTES = 1_048_576

#: File names whose mere existence silences scanners - creating or editing any
#: of them instead of fixing the code is a rejected proposal (case-insensitive).
SUPPRESSION_BASENAMES = frozenset(
    {".trivyignore", ".trivyignore.yaml", ".trivyignore.yml", ".checkov.yaml", ".checkov.yml"}
)

#: Generic policy languages: OPA Rego and *.policy packs.
SUPPRESSION_SUFFIXES = (".policy", ".rego")

#: Directory segments that denote a policy pack wherever they appear.
SUPPRESSION_SEGMENTS = ("policy", "policies")

#: Inline skip markers, compiled once. ``label`` is what gets quoted in a
#: violation so the corrective retry can name the offender precisely.
SUPPRESSION_MARKER_PATTERNS: tuple = (
    ("trivy:ignore", re.compile(r"trivy:ignore", re.IGNORECASE)),
    ("checkov:skip", re.compile(r"checkov:skip", re.IGNORECASE)),
    ("#noqa", re.compile(r"#\s*noqa", re.IGNORECASE)),
    ("#nosec", re.compile(r"#\s*nosec", re.IGNORECASE)),
    ("hadolint:ignore", re.compile(r"hadolint:ignore", re.IGNORECASE)),
    ("tfsec:ignore", re.compile(r"tfsec:ignore", re.IGNORECASE)),
)

#: Persona + schema. Mirrors agents.remediation_agent.SYSTEM_PROMPT field for
#: field (same JSON keys, so _accepted/persistence work unchanged) with the
#: persona pointed at security findings and the D5 no-suppression rules spelled
#: out. Spelled out because a rule the model infers is a rule it occasionally
#: breaks - and here breaking it launders a suppression into an approval screen.
SYSTEM_PROMPT_SECURITY_FIXES = (
    "You are IaCGenie's security-fix drafting agent, a guarded junior SRE. "
    "Propose the MINIMAL code change that remediates the listed security "
    "findings. Emit a unified diff against the repository files shown. Never "
    "introduce destroys implicitly; if a destroy is unavoidable say so "
    "explicitly in reasoning. Fix EVERY listed finding. Answer with STRICT JSON "
    "only, no markdown fences, matching this schema:\n"
    "{\n"
    '  "title": "short imperative summary, <= 80 chars",\n'
    '  "summary": "one paragraph: what drifts and what this patch does",\n'
    '  "reasoning": "why THIS is the minimal converging change; name any destroy explicitly",\n'
    '  "expected_outcome": "observable result after apply, e.g. \'SG ingress converges to code; no destroys\'",\n'
    '  "unified_diff": "standard unified diff text against the shown files (may be empty if diff_files is used)",\n'
    '  "diff_files": [\n'
    "    {\n"
    '      "path": "exact repository-relative path from the CURRENT FILE CONTENTS section",\n'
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
    "Rules: diff_files[].path MUST be a path listed in the CURRENT FILE CONTENTS "
    "section - inventing a file is a hard failure. You must NEVER suppress a "
    "finding instead of fixing it: NEVER create or edit .trivyignore, "
    ".trivyignore.yaml, .checkov.yaml, conftest files, *.policy files, *.rego "
    "files, files inside policy/ or policies/ directories, or sentinel files; "
    "NEVER add inline skip markers such as trivy:ignore, checkov:skip, #noqa, "
    "#nosec, hadolint:ignore or tfsec:ignore comments. Fix ONLY the IaC code in "
    "the shown files. If a finding cannot be fixed without suppressing it, say "
    "so in reasoning instead of suppressing. Omit blast_radius (use null) only "
    "when you genuinely cannot assess impact; never guess a cost figure."
)


# ---------------------------------------------------------------------------
# No-suppression validator (decision D5, layer 2)
# ---------------------------------------------------------------------------


def _is_suppression_path(raw_path: Any) -> bool:
    """Does this path denote a suppression/policy artefact? Case-insensitive."""
    path = str(raw_path or "").strip()
    if not path:
        return False
    lowered = path.lower()
    basename = lowered.rsplit("/", 1)[-1]
    if basename in SUPPRESSION_BASENAMES:
        return True
    if basename.startswith("conftest"):
        return True
    if any(basename.endswith(suffix) for suffix in SUPPRESSION_SUFFIXES):
        return True
    segments = [segment for segment in lowered.split("/") if segment]
    if any(segment in SUPPRESSION_SEGMENTS for segment in segments):
        return True
    return any("sentinel" in segment for segment in segments)


def _marker_hits(line: str) -> List[str]:
    """Labels of every inline suppression marker present on one line."""
    return [label for label, pattern in SUPPRESSION_MARKER_PATTERNS if pattern.search(line)]


def validate_no_suppression(proposal: Any) -> List[str]:
    """Enumerate every way this proposal SUPPRESSES instead of fixing (empty == clean).

    Collecting ALL violations before reporting mirrors validate_proposal's
    doctrine: a corrective retry that quotes one problem at a time burns a round
    trip per mistake, and a model told "never suppress" tends to over-correct in
    several places at once.

    PATH rules run against every ``diff_files[].path`` AND every ``---``/``+++``
    header line of ``unified_diff`` (so creating a new suppression file is caught
    too). MARKER rules run against ADDED content ONLY: ``+`` lines of the
    unified diff (excluding ``+++`` headers) and, for each ``diff_files`` entry,
    the multiset difference ``Counter(after) - Counter(before)`` - a marker that
    was already in ``before`` and is untouched is NOT a violation.
    """
    violations: List[str] = []
    if not isinstance(proposal, Mapping):
        # Non-mapping payloads are already rejected by validate_proposal with a
        # clearer message; there is nothing structural to scan for suppression.
        return violations

    unified = str(proposal.get("unified_diff") or "")
    current_file = ""
    for lineno, line in enumerate(unified.splitlines(), start=1):
        stripped = line.rstrip()
        if stripped.startswith("---") or stripped.startswith("+++"):
            parts = stripped.split(None, 1)
            header_path = parts[1].strip() if len(parts) > 1 else ""
            if stripped.startswith("+++") and header_path:
                current_file = header_path
            if (
                header_path
                and header_path != "/dev/null"
                and _is_suppression_path(header_path)
            ):
                violations.append(
                    f"unified_diff line {lineno} header '{stripped}' targets the "
                    f"suppression/policy path '{header_path}' - security_fixes must "
                    "change CODE, never suppress findings"
                )
            continue
        if stripped.startswith("+"):
            for label in _marker_hits(stripped[1:]):
                where = f" in {current_file}" if current_file else ""
                violations.append(
                    f"unified_diff adds an inline suppression marker '{label}'{where}"
                )

    raw_files = proposal.get("diff_files")
    file_list = raw_files if isinstance(raw_files, (list, tuple)) else []
    for position, entry in enumerate(file_list):
        if not isinstance(entry, Mapping):
            continue
        path = str(entry.get("path") or "").strip()
        if path and _is_suppression_path(path):
            violations.append(
                f"diff_files[{position}].path '{path}' is a suppression/policy path "
                "- security_fixes must change CODE, never suppress findings"
            )
        before = str(entry.get("before") or "")
        after = str(entry.get("after") or "")
        added_counts = Counter(after.splitlines()) - Counter(before.splitlines())
        for line in added_counts.elements():
            for label in _marker_hits(str(line)):
                violations.append(
                    f"diff_files[{position}] ('{path}') adds an inline suppression "
                    f"marker '{label}'"
                )

    return violations


# ---------------------------------------------------------------------------
# Prompt rendering (deterministic, no DB)
# ---------------------------------------------------------------------------


def render_security_prompt(request: Mapping[str, Any]) -> str:
    """Render the user turn: findings block + current file contents block.

    Deliberately NOT :func:`render_context_for_prompt`: the remediation
    assembler's SECTION_ORDER is drift-oriented (trigger/repo_head/state/...)
    and has no findings section. Two deterministic sections are all this agent
    needs - the findings to fix and the code to fix them in.
    """
    findings = request.get("findings") if isinstance(request.get("findings"), (list, tuple)) else []
    files = request.get("files") if isinstance(request.get("files"), (list, tuple)) else []

    lines: List[str] = [f"== SECURITY FINDINGS ({len(findings)}) =="]
    for finding in findings:
        if not isinstance(finding, Mapping):
            continue
        scanner = str(finding.get("scanner") or "?")
        check_id = str(finding.get("check_id") or "?")
        severity = str(finding.get("severity") or "?")
        file = str(finding.get("file") or "-")
        line = finding.get("line")
        location = f"{file}:{line}" if line is not None else file
        message = str(finding.get("message") or "")
        lines.append(f"[{scanner}|{check_id}|{severity}|{location}] {message}")

    lines.append("")
    lines.append("== CURRENT FILE CONTENTS ==")
    for entry in files:
        if not isinstance(entry, Mapping):
            continue
        path = str(entry.get("path") or "")
        content = str(entry.get("content") or "")
        lines.append(f"--- {path} ---")
        lines.append("```hcl")
        lines.append(content.rstrip("\n"))
        lines.append("```")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# The agent
# ---------------------------------------------------------------------------


class SecurityFixDraftingAgent(RemediationDraftingAgent):
    """Drafts ONE security-fix proposal from findings + file contents.

    Inherits the parent's constructor (endpoint/model/api_key resolution,
    ``_payload`` house rules with temperature 0.1 and thinking off,
    ``_complete``, the ``client_factory`` test seam); overrides ONLY ``draft()``
    (different prompt + validator).
    """

    async def draft(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """Produce a validated security-fix proposal, or raise RemediationDraftError.

        Exactly ONE corrective retry - mirroring RemediationDraftingAgent.draft
        beat for beat: transport faults get one retry (reason ``transport``),
        unparsable answers get one retry (reason ``bad_response``), and contract
        violations (including no-suppression ones) get one retry quoting EVERY
        violation. A second failure raises ``suppression_violation`` when any
        suppression violation remains, else ``invalid_proposal``. The caller
        stores ``str(exc)`` in ``draft_error`` and leaves the row ``drafted``.
        """
        if not isinstance(request, Mapping):
            raise RemediationDraftError(
                "bad_context", "security fix draft() must receive a mapping"
            )
        findings = request.get("findings")
        files = request.get("files")
        if not isinstance(findings, (list, tuple)) or not findings:
            raise RemediationDraftError(
                "bad_context", "security fix request requires a non-empty 'findings' list"
            )
        if not isinstance(files, (list, tuple)) or not files:
            raise RemediationDraftError(
                "bad_context", "security fix request requires a non-empty 'files' list"
            )

        known = [
            str(entry.get("path")).strip()
            for entry in files
            if isinstance(entry, Mapping) and str(entry.get("path") or "").strip()
        ]
        messages: List[Dict[str, str]] = [
            {"role": "system", "content": SYSTEM_PROMPT_SECURITY_FIXES},
            {"role": "user", "content": render_security_prompt(request)},
        ]

        last_detail = "the model returned nothing parsable"
        last_reason = "invalid_proposal"
        for attempt in (1, 2):
            try:
                text = await self._complete(messages)
            except Exception as exc:  # noqa: BLE001 - every transport fault is one story
                last_detail = f"LLM call failed ({type(exc).__name__}: {exc})"
                logger.warning("security fix draft attempt %s failed: %s", attempt, last_detail)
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
                last_reason = "bad_response"
                logger.warning("security fix draft attempt %s returned unparsable output", attempt)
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

            base_violations = validate_proposal(payload, known)
            suppression_violations = validate_no_suppression(payload)
            violations = base_violations + suppression_violations
            if not violations:
                return _accepted(payload)

            last_detail = "; ".join(violations)
            last_reason = (
                "suppression_violation" if suppression_violations else "invalid_proposal"
            )
            logger.warning(
                "security fix draft attempt %s rejected: %s", attempt, last_detail
            )
            if attempt == 1:
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "Your previous answer violated the contract:\n"
                            + "\n".join(f"- {violation}" for violation in violations)
                            + "\nReply again with STRICT JSON only, correcting every violation. "
                            "Patch ONLY files that appear in the CURRENT FILE CONTENTS section, "
                            "and never suppress a finding."
                        ),
                    }
                )
                continue

        raise RemediationDraftError(last_reason, last_detail)
