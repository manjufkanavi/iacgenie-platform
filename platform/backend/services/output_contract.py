# SPDX-License-Identifier: MPL-2.0
"""tfstate-outputs → inventory contract validator (card P3.1).

Deterministic, LLM-free cross-artifact check that fires BEFORE apply: for
every configuration-management component that declares a ``targets.selector``,
resolve the selector against ``output "..."`` blocks in the generated ``.tf``
sources. Zero resolution = hard gate failure routed through the existing
P1.2 repair machinery (the orchestrator owns the ``contract:outputs`` stage
string; this module stays spec-shape-agnostic).

Why the tfstate→inventory bridge needs this: ``services.cm_inventory`` builds
the CM host list post-apply ONLY from this stack's OpenTofu ``output`` blocks
(conventions ``web_public_ips`` / ``instance_ids`` — see its module docstring,
kept READ-ONLY). A CM component targeting an infra resource whose addresses no
output exports used to surface only at CONFIGURE time as an empty inventory —
which ``cm_inventory`` itself warns "looks identical to a successful
converge". This module fails that defect LOUD, before plan.

Division of labor (pre-apply vs plan-time): an output expression that is
syntactically valid but semantically broken (unknown attribute, type errors)
is caught by ``tofu validate``/plan stages — NOT here. This check resolves
source-level addresses/names only.

Sync-pure module (mirrors :mod:`services.component_validator` style): no
FastAPI/SQLAlchemy/Celery, invoked by the orchestrator via ``asyncio.to_thread``.
NEVER invents addresses — a missing output fails loud instead (cm_inventory
rule #2 preserved). Never raises into the graph: any internal fault maps to
verdict ``error`` (inconclusive → human_review, never repaired).

Verdict vocabulary (component_validator parity):

* ``pass``  — every declared selector resolves against ≥1 output block.
* ``fail``  — ≥1 violation: a code defect (coder must add output blocks).
* ``skip``  — nothing to check (no component declares a selector), OR every
  unresolved selector targets a resource the sim transform pruned
  (environment constraint — never routed to repair, component_validator parity).
* ``error`` — I/O fault reading the workspace: INCONCLUSIVE, escalate.

Layout tolerance: scans root top-level ``*.tf`` AND ``tofu/**/*.tf`` (composite
sessions namespace infra under ``tofu/``; legacy layouts keep files at root —
precedent: ``celery_worker._workspace_has_tofu_code``). Duplicate output names
across files → first wins + warning (mirrors coder consolidation semantics).
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

#: Discovery cap for scanned .tf files (mirrors the repo's bounded-walk style).
MAX_TF_FILES = 40

#: Cap on violations/diagnostics retained per check (mirrors component_validator).
MAX_DIAGNOSTICS = 25

#: Directories never walked during discovery (component_validator._SKIP_DIRS
#: plus ``cm/`` — CM payloads are not OpenTofu sources).
_SKIP_DIRS = {".git", ".terraform", ".tox", "node_modules", "__pycache__",
              ".venv", "vendor", "cm"}

#: Resource-address reference inside an output body: provider-style type
#: (≥1 underscore, e.g. ``aws_instance``) followed by a resource name.
_REF_RE = re.compile(r"\b([a-z][a-z0-9]*(?:_[a-z0-9]+)+)\.([A-Za-z0-9_-]+)")

#: Trailing bracket suffix on a selector address (``web[0]`` / ``["prod"]``).
_BRACKET_SUFFIX_RE = re.compile(r"\[[^\]]*\]\s*$")

#: HCL heredoc opener marker (``<<EOT`` / ``<<-EOT``); tag parsed separately.
_HEREDOC_TAG_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

#: Markers written by services/sim_profiles.py::transform_stack when the floci
#: transform comments out resources it cannot emulate ("[iacgenie-sim] SKIPPED")
#: and blocks cascade-pruned for referencing them ("SIM PRUNED").
_SIM_SKIPPED_RE = re.compile(
    r"#\s*\[iacgenie-sim\]\s+SKIPPED \(not emulated by Floci\):\s*([A-Za-z0-9_.\-]+)"
)
_SIM_PRUNED_RE = re.compile(
    r"#\s*SIM PRUNED: referenced unavailable resource \(([^)\s]+)\)"
)


# ---------------------------------------------------------------------------
# String/comment/heredoc-aware scanners (compact re-implementation of the
# celery_worker._complete_unbalanced_hcl precedent — celery_worker is not
# importable from a light service without dragging Celery in).
# ---------------------------------------------------------------------------


def _skip_string(text: str, i: int) -> int:
    """Return index just past the closing quote of the string starting at ``i``."""
    n = len(text)
    j = i + 1
    while j < n:
        ch = text[j]
        if ch == "\\":
            j += 2
            continue
        if ch == '"':
            return j + 1
        j += 1
    return n


def _skip_to_eol(text: str, i: int) -> int:
    nl = text.find("\n", i)
    return len(text) if nl < 0 else nl + 1


def _skip_block_comment(text: str, i: int) -> int:
    end = text.find("*/", i + 2)
    return len(text) if end < 0 else end + 2


def _skip_heredoc(text: str, i: int) -> Optional[int]:
    """Skip a heredoc body starting at the ``<<`` at ``i``; None when not one.

    Handles ``<<TAG`` and ``<<-TAG``; the terminator is the first line whose
    stripped content equals TAG (``<<-`` allows indentation). Unterminated →
    consume to EOF (tolerant; fmt/validate stages own hard syntax failures).
    """
    if not text.startswith("<<", i):
        return None
    j = i + 2
    if j < len(text) and text[j] == "-":
        j += 1
    m = _HEREDOC_TAG_RE.match(text, j)
    if not m:
        return None
    tag = m.group(0)
    nl = text.find("\n", m.end())
    if nl < 0:
        return len(text)
    pos = nl + 1
    n = len(text)
    while pos <= n:
        eol = text.find("\n", pos)
        line = text[pos:eol] if eol >= 0 else text[pos:]
        if line.strip() == tag:
            return n if eol < 0 else eol + 1
        if eol < 0:
            return n
        pos = eol + 1
    return n


def parse_output_blocks(text: str) -> List[Tuple[str, str]]:
    """Extract ``(name, body)`` pairs for every top-level ``output "name" { … }``.

    Single-pass, string/comment/heredoc-aware state machine: fake headers
    inside strings, ``#``/``//``/``/* */`` comments or heredocs are skipped
    (never misparsed). Nested braces (map values, function calls) balance
    correctly. An unclosed block takes its body to EOF (tolerant — hard
    syntax failures belong to ``tofu fmt``/validate).
    """
    blocks: List[Tuple[str, str]] = []
    n = len(text)
    i = 0
    while i < n:
        ch = text[i]
        if ch == '"':
            i = _skip_string(text, i)
            continue
        if ch == "#":
            i = _skip_to_eol(text, i)
            continue
        if ch == "/" and text.startswith("//", i):
            i = _skip_to_eol(text, i)
            continue
        if ch == "/" and text.startswith("/*", i):
            i = _skip_block_comment(text, i)
            continue
        if ch == "<" and text.startswith("<<", i):
            j = _skip_heredoc(text, i)
            if j is not None:
                i = j
                continue
        if ch == "o":
            m = re.compile(r'output[ \t]+"([^"\\\n]+)"[ \t]*\{').match(text, i)
            if m:
                body_end, body = _scan_block_body(text, m.end() - 1)
                blocks.append((m.group(1), body))
                i = body_end
                continue
        i += 1
    return blocks


def _scan_block_body(text: str, open_idx: int) -> Tuple[int, str]:
    """Scan the block whose ``{`` sits at ``open_idx``.

    Returns ``(index just past the closing brace — or len(text) when the
    block is unclosed —, body text between the braces)``. Braces inside
    strings/comments/heredocs are ignored.
    """
    n = len(text)
    depth = 0
    i = open_idx
    body_start = open_idx + 1
    while i < n:
        ch = text[i]
        if ch == '"':
            i = _skip_string(text, i)
            continue
        if ch == "#":
            i = _skip_to_eol(text, i)
            continue
        if ch == "/" and text.startswith("//", i):
            i = _skip_to_eol(text, i)
            continue
        if ch == "/" and text.startswith("/*", i):
            i = _skip_block_comment(text, i)
            continue
        if ch == "<" and text.startswith("<<", i):
            j = _skip_heredoc(text, i)
            if j is not None:
                i = j
                continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return i + 1, text[body_start:i]
        i += 1
    return n, text[body_start:]


# ---------------------------------------------------------------------------
# Discovery + extraction
# ---------------------------------------------------------------------------


def discover_tf_files(workspace: Path) -> List[Path]:
    """Root top-level ``*.tf`` + ``tofu/**/*.tf``, deterministic order, capped.

    Skips ``_SKIP_DIRS`` and dot-directories while walking ``tofu/``. The cap
    (``MAX_TF_FILES``) bounds pathological workspaces; ordering is sorted so
    the result is reproducible.
    """
    root = Path(workspace)
    files: List[Path] = []
    try:
        if root.is_dir():
            for p in sorted(root.iterdir()):
                if p.is_file() and p.suffix == ".tf":
                    files.append(p)
    except OSError:
        pass
    tofu_dir = root / "tofu"
    if tofu_dir.is_dir():
        for dirpath, dirnames, filenames in os.walk(tofu_dir):
            dirnames[:] = sorted(
                d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")
            )
            for fn in sorted(filenames):
                if fn.endswith(".tf"):
                    files.append(Path(dirpath) / fn)
                    if len(files) >= MAX_TF_FILES:
                        break
            if len(files) >= MAX_TF_FILES:
                break
    return files[:MAX_TF_FILES]


def extract_resource_refs(body: str) -> List[Tuple[str, str]]:
    """Resource-address refs inside an expression body, ``data.``-prefixed skipped.

    Data sources are READS, not exports — counting them would let a data
    lookup satisfy a selector it never publishes (``state_addresses`` rule-3
    doctrine). ``aws_instance.web[*].public_ip`` yields ``("aws_instance",
    "web")`` — the captured name stops at the first non-name character, so
    prefix hazards (``webserver``) can never collide with ``web``.
    """
    refs: List[Tuple[str, str]] = []
    for m in _REF_RE.finditer(body):
        start = m.start()
        if body[max(0, start - 5):start] == "data.":
            continue
        refs.append((m.group(1), m.group(2)))
    return refs


# ---------------------------------------------------------------------------
# Selector normalization + resolution
# ---------------------------------------------------------------------------


def _normalize_selector(selector: Any) -> Tuple[Optional[str], Optional[str]]:
    """Normalize a CM ``targets.selector`` to ``(rtype, rname)``.

    * Trailing bracket suffix dropped (``aws_instance.web[0]`` → base address).
    * ≥2 segments → ``(seg[-2], seg[-1])`` — module hops (``module.web.``)
      are ignored; output bodies may reference the resource directly or
      module-wrapped, both contain the base ``rtype.rname`` substring.
    * 1 segment containing ``_`` → type-only ``(rtype, None)``.
    * 1 segment without ``_`` → name-only ``(None, name)`` (lenient; CLARIFY
      consistently emits ``type.name``).
    """
    s = str(selector or "").strip()
    prev = None
    while s != prev:
        prev = s
        s = _BRACKET_SUFFIX_RE.sub("", s).strip()
    segs = [x for x in s.split(".") if x]
    if len(segs) >= 2:
        return segs[-2], segs[-1]
    if len(segs) == 1:
        if "_" in segs[0]:
            return segs[0], None
        return None, segs[0]
    return None, None


@dataclass
class Resolution:
    """Outcome of resolving one selector against the discovered outputs."""

    matched: List[str] = field(default_factory=list)
    via: Optional[str] = None  # "expression" | "name-token" | None


def resolve_selector(selector: Any, outputs: Dict[str, str]) -> Resolution:
    """Resolve ``selector`` against ``{output_name: body_text}`` (ordered).

    R1 — expression reference (precise): an output body referencing the exact
    ``(rtype, rname)`` pair (or any ref of the type, for type-only selectors)
    satisfies the contract.

    R2 — name-token fallback (tolerant, guarded): fires ONLY when R1 matched
    nothing anywhere, catches opaque-but-conforming exports (``var.web_cidrs``
    behind an output named ``web_public_ips``). Guards: the selector must
    carry an ``rname``; outputs exporting a DIFFERENT resource type than
    ``rtype`` are suppressed (cross-type hazard); the ``rname`` must appear
    as a WHOLE token of the output name (equality, not substring —
    ``webserver`` ≠ ``web``). Type-only selectors never use R2 (name tokens
    without type info are too loose); name-only selectors match on name
    tokens alone (documented leniency).
    """
    rtype, rname = _normalize_selector(selector)
    if not rtype and not rname:
        return Resolution()

    # R1 — expression references.
    if rtype:
        matched: List[str] = []
        for name, body in outputs.items():
            for rt, rn in extract_resource_refs(body):
                if (rt == rtype and (rname is None or rn == rname)):
                    matched.append(name)
                    break
        if matched:
            return Resolution(matched=matched, via="expression")

    # R2 — name-token fallback.
    if rname:
        fallback: List[str] = []
        want = rname.lower()
        for name, body in outputs.items():
            if rtype:
                refs = extract_resource_refs(body)
                if any(rt != rtype for rt, _ in refs):
                    continue  # cross-type suppression
            tokens = {t.lower() for t in re.split(r"[^A-Za-z0-9]+", name) if t}
            if want in tokens:
                fallback.append(name)
        if fallback:
            return Resolution(matched=fallback, via="name-token")

    return Resolution()


def find_resource_file(
    rtype: Optional[str], rname: Optional[str], scanned: Sequence[Tuple[str, str]]
) -> Optional[str]:
    """Workspace-relative path of the file declaring ``resource "rtype" "rname"``.

    ``scanned`` is ``(rel_path, text)`` in scan order. Attribution fuel for
    diagnostics; ``None`` when nothing declares the resource (callers apply
    their fallback chain — never invented paths).
    """
    if not rtype or not rname:
        return None
    pat = re.compile(
        r'(?m)^[ \t]*resource[ \t]+"%s"[ \t]+"%s"' % (re.escape(rtype), re.escape(rname))
    )
    for rel, text in scanned:
        if pat.search(text):
            return rel
    return None


def collect_sim_pruned_addrs(scanned: Sequence[Tuple[str, str]]) -> set:
    """Resource addresses pruned by the floci sim transform, as a ``set[str]``.

    ``scanned`` is the ``(rel_path, text)`` list already built by
    :func:`check_output_contract`. Cheap substring prefilter first: files with
    neither marker never see the regexes (legacy workspaces pay zero regex
    cost). Collects both marker captures verbatim (``aws_instance.caddy`` or
    ``data.aws_ami.ubuntu`` forms — normalization happens in
    :func:`_pruned_match`).
    """
    addrs: set = set()
    for _rel, text in scanned:
        if "[iacgenie-sim]" not in text and "SIM PRUNED" not in text:
            continue
        for m in _SIM_SKIPPED_RE.finditer(text):
            addrs.add(m.group(1))
        for m in _SIM_PRUNED_RE.finditer(text):
            addrs.add(m.group(1))
    return addrs


def _pruned_match(rtype: Optional[str], rname: Optional[str],
                  pruned_addrs: Sequence[str]) -> bool:
    """Would selector ``(rtype, rname)`` match any sim-pruned address?

    Mirrors ``resolve_selector`` leniency: exact pair when both halves are
    given; type-only selectors match any pruned addr of that type; name-only
    selectors match any pruned addr with that name. Addresses are parsed like
    ``_normalize_selector`` does (leading ``data.`` stripped — data sources
    are reads of the same resource shape; ≥2 segments → last two win).
    """
    if not pruned_addrs:
        return False
    for addr in pruned_addrs:
        s = str(addr or "").strip()
        if s.startswith("data."):
            s = s[len("data."):]
        segs = [x for x in s.split(".") if x]
        if len(segs) >= 2:
            prt, pnm = segs[-2], segs[-1]
        elif len(segs) == 1:
            if "_" in segs[0]:
                prt, pnm = segs[0], None
            else:
                prt, pnm = None, segs[0]
        else:
            continue
        if rtype and rname:
            if prt == rtype and pnm == rname:
                return True
        elif rtype and prt == rtype:
            return True
        elif rname and pnm == rname:
            return True
    return False


# ---------------------------------------------------------------------------
# Result types + entry point
# ---------------------------------------------------------------------------


def _violation_message(
    component_id: str, tool: str, selector: str, available: Sequence[str]
) -> str:
    """Render the FIXED violation template (trigger-word audited).

    The fixed half contains NO substring of the orchestrator's
    ``_RETRYABLE_PATTERNS``/``_HUMAN_PATTERNS`` (pinned by tests) so a
    contract failure classifies as CLARIFICATION → LLM repair, never
    misroutes. Only the interpolated output names/selector are residual-risk
    (bounded by attempt budget + identical-hash escalation).
    """
    if available:
        found_clause = "Outputs found: %s." % ", ".join(available)
    else:
        found_clause = "The generated HCL declares no output blocks."
    return (
        f"output contract violation: configure component '{component_id}' "
        f"(tool={tool}) targets selector '{selector}', but the generated "
        f"OpenTofu code exports no matching output. {found_clause} Add an "
        f'output block publishing the targeted resource\'s addresses (e.g. '
        f'output "web_public_ips" {{ value = aws_instance.web[*].public_ip }}) '
        f"so the configuration-management inventory can resolve hosts after "
        f"apply. The platform never invents addresses; this check fails loud "
        f"instead."
    )


@dataclass
class ContractViolation:
    """One unresolved CM selector — a code defect routed to LLM repair."""

    component_id: str
    tool: str
    selector: str
    outputs_available: List[str] = field(default_factory=list)
    file: Optional[str] = None  # workspace-relative attribution (may be None)
    message: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "component_id": self.component_id,
            "tool": self.tool,
            "selector": self.selector,
            "outputs_available": list(self.outputs_available),
            "file": self.file,
            "message": self.message,
        }


@dataclass
class ContractCheckResult:
    """Structured outcome of the whole-workspace contract check."""

    verdict: str  # "pass" | "fail" | "skip" | "error"
    violations: List[ContractViolation] = field(default_factory=list)
    outputs_found: List[str] = field(default_factory=list)
    outputs_matched: Dict[str, List[str]] = field(default_factory=dict)
    files_scanned: int = 0
    duration_ms: int = 0
    warning: Optional[str] = None
    #: Violations caused by sim-pruned resources (environment constraint) —
    #: recorded for transparency but NEVER fed to the repair loop.
    sim_suppressed: List[ContractViolation] = field(default_factory=list)

    def summary_message(self) -> str:
        """Single-line-ish digest for stderr_tail / escalation reasons."""
        if self.violations:
            return "; ".join(v.message for v in self.violations)[:STDERR_BUDGET]
        return self.warning or ""

    def diagnostics(self) -> List[Dict[str, Any]]:
        """Repair-fuel diagnostics: one per violation, severity=error.

        A ``skip`` verdict NEVER broadcasts diagnostics: the orchestrator
        broadcasts unconditionally when non-empty, and a sim-pruned skip must
        not emit error-severity "violation" frames into a repair loop.
        """
        if self.verdict == "skip":
            return []
        out: List[Dict[str, Any]] = []
        for v in self.violations[:MAX_DIAGNOSTICS]:
            out.append({
                "severity": "error",
                "message": v.message,
                "file": v.file,
                "line": None,
                "column": None,
                "snippet": None,
            })
        return out

    def records(self) -> Dict[str, Any]:
        """Persistable record body (orchestrator stamps stage/attempt)."""
        return {
            "verdict": self.verdict,
            "ok": self.verdict in ("pass", "skip"),
            "violations": [v.to_dict() for v in self.violations],
            "sim_suppressed": [v.to_dict() for v in self.sim_suppressed],
            "outputs_found": list(self.outputs_found),
            "outputs_matched": {k: list(v) for k, v in self.outputs_matched.items()},
            "files_scanned": self.files_scanned,
            "duration_ms": self.duration_ms,
            "warning": self.warning,
        }


#: Trim budget for the summary digest (mirrors orchestrator's STDERR fallback).
STDERR_BUDGET = 4096


def check_output_contract(
    workspace: Path, components: List[Dict[str, Any]]
) -> ContractCheckResult:
    """Run the output-contract check for ``components`` = ``{"id","tool","selector"}``.

    The orchestrator pre-extracts targets (only CM components with a
    non-empty ``targets.selector`` reach here); blank selectors are still
    defensively skipped (a component without a declared contract is simply
    not checked — deliberate deferral, card P3.1 risk note). NEVER raises:
    any internal/I-O fault maps to verdict ``error`` (inconclusive →
    human_review, never repaired).
    """
    started = time.monotonic()

    def _elapsed_ms() -> int:
        return int((time.monotonic() - started) * 1000)

    targets = [
        c for c in (components or [])
        if isinstance(c, dict) and str(c.get("selector") or "").strip()
    ]
    if not targets:
        return ContractCheckResult(
            verdict="skip",
            warning="no component declares a targets.selector; contract not checked",
            duration_ms=_elapsed_ms(),
        )
    root = Path(workspace)
    try:
        if not root.is_dir():
            raise FileNotFoundError(f"workspace directory does not exist: {root}")
        files = discover_tf_files(root)
        scanned: List[Tuple[str, str]] = []
        outputs: Dict[str, Tuple[str, str]] = {}  # name -> (body, rel_path)
        warning: Optional[str] = None
        for fp in files:
            try:
                rel = str(fp.relative_to(root))
            except ValueError:
                rel = fp.name
            try:
                text = fp.read_text(encoding="utf-8", errors="replace")
            except OSError:
                warning = warning or f"unreadable .tf file skipped: {rel}"
                continue
            scanned.append((rel, text))
            for name, body in parse_output_blocks(text):
                if name in outputs:
                    warning = warning or (
                        f"duplicate output name '{name}' ignored (first wins)"
                    )
                    continue
                outputs[name] = (body, rel)

        bodies = {name: body for name, (body, _rel) in outputs.items()}
        pruned_addrs = collect_sim_pruned_addrs(scanned)
        violations: List[ContractViolation] = []
        sim_violations: List[ContractViolation] = []
        matched_map: Dict[str, List[str]] = {}
        for comp in targets:
            cid = str(comp.get("id") or "component")
            tool = str(comp.get("tool") or "")
            sel = str(comp.get("selector")).strip()
            res = resolve_selector(sel, bodies)
            if res.matched:
                matched_map[cid] = res.matched
                continue
            available = list(bodies.keys())
            rtype, rname = _normalize_selector(sel)
            diag_file = find_resource_file(rtype, rname, scanned)
            if diag_file is None and available:
                diag_file = outputs[available[0]][1]
            if diag_file is None and scanned:
                diag_file = scanned[0][0]
            violation = ContractViolation(
                component_id=cid,
                tool=tool,
                selector=sel,
                outputs_available=available,
                file=diag_file,
                message=_violation_message(cid, tool, sel, available),
            )
            # Sim-pruned selectors are an ENVIRONMENT constraint (the floci
            # transform commented out the targeted resource; no matching
            # output block can exist) — never routed to the repair loop
            # (component_validator doctrine parity).
            if _pruned_match(rtype, rname, pruned_addrs):
                sim_violations.append(violation)
            else:
                violations.append(violation)

        if violations and sim_violations:
            # Real defects stay fail; sim-caused ones are DROPPED from
            # ``violations`` (keeping them guarantees the unwinnable repair
            # loop — the next transform pass re-prunes whatever repair adds).
            suppressed_sels = ", ".join(v.selector for v in sim_violations)
            note = (
                f"{len(sim_violations)} sim-pruned violation(s) suppressed "
                f"(environment constraint, not repairable): {suppressed_sels}"
            )
            warning = f"{warning} | {note}" if warning else note
            return ContractCheckResult(
                verdict="fail",
                violations=violations[:MAX_DIAGNOSTICS],
                outputs_found=list(bodies.keys()),
                outputs_matched=matched_map,
                files_scanned=len(scanned),
                duration_ms=_elapsed_ms(),
                warning=warning,
                sim_suppressed=sim_violations[:MAX_DIAGNOSTICS],
            )
        if sim_violations:
            sels = ", ".join(v.selector for v in sim_violations)
            skip_warning = (
                "output contract not enforced: simulation target (Floci) pruned "
                f"the targeted resource(s) '{sels}' — they are not emulated, "
                "so no matching output block can exist. Environment constraint, "
                "not a code defect; switch the project Deployment Target or "
                "adjust the request to provision/validate these resources."
            )
            warning = f"{warning} | {skip_warning}" if warning else skip_warning
            return ContractCheckResult(
                verdict="skip",
                violations=[],
                outputs_found=list(bodies.keys()),
                outputs_matched=matched_map,
                files_scanned=len(scanned),
                duration_ms=_elapsed_ms(),
                warning=warning,
                sim_suppressed=sim_violations[:MAX_DIAGNOSTICS],
            )
        return ContractCheckResult(
            verdict="fail" if violations else "pass",
            violations=violations[:MAX_DIAGNOSTICS],
            outputs_found=list(bodies.keys()),
            outputs_matched=matched_map,
            files_scanned=len(scanned),
            duration_ms=_elapsed_ms(),
            warning=warning,
        )
    except Exception as e:  # noqa: BLE001 - never raises into the graph
        return ContractCheckResult(
            verdict="error",
            warning=f"output contract check inconclusive: {e}",
            duration_ms=_elapsed_ms(),
        )
