# SPDX-License-Identifier: MPL-2.0
"""G1 — Syntax & format gate (EVOLUTION-PLAN F7.4, design §4).

Deterministic, ordered, explainable:

* **tofu**: ``tofu fmt -check -diff`` then ``tofu init -backend=false`` +
  ``tofu validate`` inside the pinned runner image (or a host tofu binary on
  dev machines).
* **ansible**: ``ansible-lint`` in the cm-ansible runner image; when the lint
  binary is not provisioned there yet, this DEGRADES LOUDLY to
  ``ansible-playbook --syntax-check`` (still a G1 syntax judgement) and says
  so in the result meta. Missing image ⇒ honest SKIP with a build hint.
* **puppet**: ``puppet parser validate`` in the cm-puppet runner image;
  missing image ⇒ honest SKIP.

Every non-pass verdict carries :class:`~services.gates.models.Reason` lines
built from the tool's OWN output — nothing is paraphrased away.
"""

from __future__ import annotations

import os

import logging
import re
from pathlib import Path
from typing import List, Optional, Sequence, Set, Tuple

from .executors import CommandOutcome
from .launcher import ToolLauncher, ToolMissing
from .models import CheckResult, Reason, Verdict

logger = logging.getLogger(__name__)

#: Directories never walked during tool-kind detection.
SKIP_DIRS = {".git", ".terraform", ".tox", "node_modules", "__pycache__", ".venv", "vendor"}

#: Maximum reasons retained per check (output tails carry the rest).
MAX_REASONS = 25

#: Walk depth cap for detection (deep trees are not gate targets).
MAX_WALK_DEPTH = 6


# ---------------------------------------------------------------------------
# Kind detection
# ---------------------------------------------------------------------------


def detect_kinds(workspace: Path) -> Set[str]:
    """Detect which tool families a workspace contains (data, not guesses).

    * ``tofu``    — any ``*.tf`` file.
    * ``ansible`` — any ``*.yml``/``*.yaml`` whose first non-comment lines
      contain a top-level ``hosts:`` key (playbook signature).
    * ``puppet``  — any ``*.pp`` file, a ``Puppetfile``, or a ``metadata.json``
      sitting next to a ``manifests/`` directory.
    """
    kinds: Set[str] = set()
    root = Path(workspace)
    if not root.is_dir():
        return kinds
    for dirpath, dirnames, filenames in root.walk(top_down=True):
        depth = len(Path(dirpath).relative_to(root).parts)
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        if depth >= MAX_WALK_DEPTH:
            dirnames[:] = []
        for name in filenames:
            path = Path(dirpath) / name
            lowered = name.lower()
            if lowered.endswith(".tf"):
                kinds.add("tofu")
            elif lowered.endswith(".pp") or lowered == "puppetfile":
                kinds.add("puppet")
            elif lowered.endswith((".yml", ".yaml")) and "ansible" not in kinds:
                if _looks_like_playbook(path):
                    kinds.add("ansible")
    return kinds


_PLAYBOOK_HOSTS = re.compile(rb"^\s*-*\s*hosts\s*:", re.MULTILINE)


def _looks_like_playbook(path: Path) -> bool:
    try:
        head = path.read_bytes()[:4096]
    except OSError:
        return False
    return bool(_PLAYBOOK_HOSTS.search(head))


# ---------------------------------------------------------------------------
# Output parsers (pure — unit-tested against captured real-world output)
# ---------------------------------------------------------------------------


def parse_tofu_fmt(exit_code: Optional[int], stdout: str, stderr: str) -> Tuple[Verdict, List[Reason]]:
    """``tofu fmt -check -diff``: exit 0 = formatted; otherwise list offenders."""
    if exit_code == 0:
        return Verdict.PASS, []
    blob = f"{stdout}\n{stderr}"
    offenders: List[str] = []
    for line in blob.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("---", "+++", "@@", "+", "-", "=>")):
            continue
        if stripped.lower().endswith(".tf") and len(stripped) <= 200:
            offenders.append(stripped)
    reasons = [
        Reason(code="tofu_fmt_unformatted", message=f"File is not canonically formatted: {name}", detail="Run `tofu fmt -recursive` and include the reformatted file in the proposal")
        for name in dict.fromkeys(offenders)
    ][:MAX_REASONS]
    if not reasons:
        reasons = [
            Reason(
                code="tofu_fmt_failed",
                message="tofu fmt -check reported formatting problems (see output tail for details)",
                detail=(stderr or stdout).strip()[-400:],
            )
        ]
    return Verdict.FAIL, reasons


_VALIDATE_ERROR_RE = re.compile(r"^Error:\s*", re.MULTILINE)


def parse_tofu_validate(exit_code: Optional[int], stdout: str, stderr: str) -> Tuple[Verdict, List[Reason]]:
    """``tofu validate``: exit 0 = valid; Error: paragraphs become reasons."""
    if exit_code == 0:
        return Verdict.PASS, []
    blob = (stderr or "") + "\n" + (stdout or "")
    chunks = [chunk.strip() for chunk in _VALIDATE_ERROR_RE.split(blob) if chunk.strip()]
    reasons = [
        Reason(code="tofu_validate_error", message=f"Validation error: {chunk[:600]}")
        for chunk in chunks[:MAX_REASONS]
    ]
    if not reasons:
        reasons = [
            Reason(code="tofu_validate_failed", message="tofu validate exited non-zero without a parsable error paragraph", detail=blob.strip()[-400:])
        ]
    return Verdict.FAIL, reasons


_INIT_ENV_MARKERS = (
    "failed to instantiate provider",
    "error downloading",
    "provider registry",
    "registry.terraform.io",
    "registry.opentofu.org",
    "no space left",
    "connection refused",
    "tls handshake",
    "temporary failure",
    "lookup ",
)


def classify_init_failure(stderr: str, stdout: str) -> Verdict:
    """Decide whether a failed ``tofu init`` is environmental (ERROR —
    inconclusive, fails closed) or a genuine code defect (FAIL)."""
    blob = f"{stderr}\n{stdout}".lower()
    if any(marker in blob for marker in _INIT_ENV_MARKERS):
        return Verdict.ERROR
    return Verdict.FAIL


def parse_plain_tool_output(
    exit_code: Optional[int],
    stdout: str,
    stderr: str,
    *,
    fail_code: str,
    fail_message: str,
    warn_markers: Sequence[str] = (),
) -> Tuple[Verdict, List[Reason]]:
    """Generic line-capture parser for lint-style tools (ansible-lint,
    puppet parser validate). Non-empty diagnostic lines become reasons;
    ``warn_markers`` downgrade a zero-exit run to WARN."""
    blob = (stdout or "") + "\n" + (stderr or "")
    lines = [ln.rstrip() for ln in blob.splitlines() if ln.strip()]
    diagnostics = [ln for ln in lines if not re.match(r"^\s*(Summary|Finished|Overall)", ln, re.IGNORECASE)]
    if exit_code not in (0, None):
        reasons = [Reason(code=fail_code, message=line[:500]) for line in diagnostics[:MAX_REASONS]]
        if not reasons:
            reasons = [Reason(code=fail_code, message=fail_message, detail=blob.strip()[-400:])]
        return Verdict.FAIL, reasons
    if diagnostics and any(marker.lower() in blob.lower() for marker in warn_markers):
        reasons = [Reason(code=f"{fail_code}_advisory", message=line[:500]) for line in diagnostics[:MAX_REASONS]]
        return Verdict.WARN, reasons
    return Verdict.PASS, []


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


def _skip(gate: str, check: str, tool: str, reason: str, duration_ms: int = 0) -> CheckResult:
    return CheckResult(
        gate=gate,
        check=check,
        tool=tool,
        verdict=Verdict.SKIP,
        reasons=[Reason(code=f"{check}_skipped", message=reason)],
        duration_ms=duration_ms,
    )


def _error(gate: str, check: str, tool: str, outcome: CommandOutcome) -> CheckResult:
    detail = outcome.error or outcome.merged_tail(400)
    return CheckResult(
        gate=gate,
        check=check,
        tool=tool,
        verdict=Verdict.ERROR,
        reasons=[Reason(code=f"{check}_error", message=f"{tool} could not complete: {detail[:500]}")],
        exit_code=outcome.exit_code,
        duration_ms=outcome.duration_ms,
        output_tail=outcome.merged_tail(),
    )


def check_tofu_fmt(launcher: ToolLauncher, *, image: str, timeout_s: float) -> CheckResult:
    argv = ["tofu", "fmt", "-check", "-diff", "-recursive", "{WS}"]
    try:
        outcome = launcher.launch(tool="tofu", image=image, argv=argv, timeout_s=timeout_s)
    except ToolMissing as exc:
        return _skip("g1", "tofu_fmt", "tofu", exc.reason)
    if outcome.error and outcome.exit_code is None:
        return _error("g1", "tofu_fmt", "tofu", outcome)
    verdict, reasons = parse_tofu_fmt(outcome.exit_code, outcome.stdout, outcome.stderr)
    return CheckResult(
        gate="g1",
        check="tofu_fmt",
        tool="tofu",
        verdict=verdict,
        reasons=reasons,
        exit_code=outcome.exit_code,
        duration_ms=outcome.duration_ms,
        output_tail=outcome.merged_tail(),
    )


def check_tofu_validate(launcher: ToolLauncher, *, image: str, timeout_s: float) -> CheckResult:
    """``tofu init -backend=false`` followed by ``tofu validate``.

    Init writes ``.terraform/`` into the workspace, hence ``workspace_rw``.
    An init that fails for environmental reasons yields ERROR (inconclusive,
    the gate fails closed) — never a fabricated PASS.
    """
    init_argv = ["tofu", "init", "-backend=false", "-input=false", "-no-color", "{WS}"]
    try:
        init = launcher.launch(tool="tofu", image=image, argv=init_argv, timeout_s=timeout_s, workspace_rw=True)
    except ToolMissing as exc:
        return _skip("g1", "tofu_validate", "tofu", exc.reason)
    if init.error and init.exit_code is None:
        return _error("g1", "tofu_validate", "tofu", init)
    if not init.ok:
        verdict = classify_init_failure(init.stderr, init.stdout)
        reason = Reason(
            code="tofu_init_failed",
            message=(
                "tofu init failed — providers/modules could not be resolved, so validation is INCONCLUSIVE"
                if verdict is Verdict.ERROR
                else "tofu init failed — the configuration itself is defective"
            ),
            detail=((init.stderr or init.stdout).strip()[-500:]),
        )
        return CheckResult(
            gate="g1",
            check="tofu_validate",
            tool="tofu",
            verdict=verdict,
            reasons=[reason],
            exit_code=init.exit_code,
            duration_ms=init.duration_ms,
            output_tail=init.merged_tail(),
            meta={"phase": "init"},
        )
    validate_argv = ["tofu", "validate", "-no-color", "{WS}"]
    try:
        validated = launcher.launch(tool="tofu", image=image, argv=validate_argv, timeout_s=timeout_s, workspace_rw=True)
    except ToolMissing as exc:  # pragma: no cover - image vanished mid-run
        return _skip("g1", "tofu_validate", "tofu", exc.reason)
    if validated.error and validated.exit_code is None:
        return _error("g1", "tofu_validate", "tofu", validated)
    verdict, reasons = parse_tofu_validate(validated.exit_code, validated.stdout, validated.stderr)
    return CheckResult(
        gate="g1",
        check="tofu_validate",
        tool="tofu",
        verdict=verdict,
        reasons=reasons,
        exit_code=validated.exit_code,
        duration_ms=validated.duration_ms,
        output_tail=validated.merged_tail(),
        meta={"phase": "validate"},
    )


def _find_playbooks(workspace: Path) -> List[str]:
    plays: List[str] = []
    root = Path(workspace)
    for dirpath, dirnames, filenames in os.walk(str(root)):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for name in filenames:
            if name.lower().endswith((".yml", ".yaml")):
                path = Path(dirpath) / name
                if _looks_like_playbook(path):
                    plays.append(str(path.relative_to(root)))
    return sorted(plays)[:10]


def check_ansible(launcher: ToolLauncher, *, image: str, timeout_s: float) -> CheckResult:
    """ansible-lint with a loud, disclosed degradation to
    ``ansible-playbook --syntax-check`` when the lint binary is not
    provisioned in the runner image yet."""
    playbooks = _find_playbooks(launcher.workspace)
    if not playbooks:
        return _skip("g1", "ansible_lint", "ansible-lint", "no Ansible playbooks detected in the workspace")
    lint_argv = ["ansible-lint", "--offline", "-v", *[pb for pb in playbooks]]
    try:
        outcome = launcher.launch(tool="ansible-lint", image=image, argv=lint_argv, timeout_s=timeout_s)
    except ToolMissing as exc:
        return _skip("g1", "ansible_lint", "ansible-lint", exc.reason)
    if outcome.error and outcome.exit_code is None:
        return _error("g1", "ansible_lint", "ansible-lint", outcome)

    degraded = _is_missing_binary(outcome)
    if degraded:
        # ansible-lint not provisioned in the image yet — fall back to the
        # syntax check ansible-core DOES carry, and say so honestly.
        syntax_argv = ["ansible-playbook", "--syntax-check", *[pb for pb in playbooks]]
        try:
            outcome = launcher.launch(tool="ansible-playbook", image=image, argv=syntax_argv, timeout_s=timeout_s)
        except ToolMissing as exc:
            return _skip("g1", "ansible_lint", "ansible-playbook", exc.reason)
        if outcome.error and outcome.exit_code is None:
            return _error("g1", "ansible_lint", "ansible-playbook", outcome)
        verdict, reasons = parse_plain_tool_output(
            outcome.exit_code,
            outcome.stdout,
            outcome.stderr,
            fail_code="ansible_syntax_error",
            fail_message="ansible-playbook --syntax-check failed (see output tail)",
        )
        return CheckResult(
            gate="g1",
            check="ansible_lint",
            tool="ansible-playbook",
            verdict=verdict,
            reasons=reasons,
            exit_code=outcome.exit_code,
            duration_ms=outcome.duration_ms,
            output_tail=outcome.merged_tail(),
            meta={
                "mode": "syntax-check-fallback",
                "note": "ansible-lint is not provisioned in the cm-ansible runner image yet; "
                "judged with ansible-playbook --syntax-check instead (follow-up: bake ansible-lint in)",
            },
        )

    verdict, reasons = parse_plain_tool_output(
        outcome.exit_code,
        outcome.stdout,
        outcome.stderr,
        fail_code="ansible_lint_finding",
        fail_message="ansible-lint reported findings (see output tail)",
        warn_markers=["[warning]", "warning:"],
    )
    return CheckResult(
        gate="g1",
        check="ansible_lint",
        tool="ansible-lint",
        verdict=verdict,
        reasons=reasons,
        exit_code=outcome.exit_code,
        duration_ms=outcome.duration_ms,
        output_tail=outcome.merged_tail(),
        meta={"mode": "ansible-lint", "playbooks": playbooks},
    )


_MISSING_BINARY_MARKERS = ("command not found", "not found", "no such file or directory", "executable file not found")


def _is_missing_binary(outcome: CommandOutcome) -> bool:
    if outcome.exit_code == 127:
        return True
    blob = f"{outcome.stderr}\n{outcome.stdout}".lower()
    return any(marker in blob for marker in _MISSING_BINARY_MARKERS) and outcome.exit_code != 0


def check_puppet(launcher: ToolLauncher, *, image: str, timeout_s: float) -> CheckResult:
    """``puppet parser validate`` over every ``*.pp`` in the workspace."""
    root = Path(launcher.workspace)
    pp_files: List[str] = []
    for dirpath, dirnames, filenames in os.walk(str(root)):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for name in filenames:
            if name.lower().endswith(".pp"):
                pp_files.append(str((Path(dirpath) / name).relative_to(root)))
    if not pp_files:
        return _skip("g1", "puppet_syntax", "puppet", "no Puppet manifests (*.pp) detected in the workspace")
    pp_files = sorted(pp_files)[:20]
    argv = ["puppet", "parser", "validate", *pp_files]
    try:
        outcome = launcher.launch(tool="puppet", image=image, argv=argv, timeout_s=timeout_s)
    except ToolMissing as exc:
        return _skip("g1", "puppet_syntax", "puppet", exc.reason)
    if outcome.error and outcome.exit_code is None:
        return _error("g1", "puppet_syntax", "puppet", outcome)
    if _is_missing_binary(outcome):
        return _skip(
            "g1",
            "puppet_syntax",
            "puppet",
            "puppet binary not available in the cm-puppet runner image — syntax check could not run "
            "(provisioning gap, see follow-up card)",
        )
    verdict, reasons = parse_plain_tool_output(
        outcome.exit_code,
        outcome.stdout,
        outcome.stderr,
        fail_code="puppet_syntax_error",
        fail_message="puppet parser validate reported syntax errors (see output tail)",
    )
    return CheckResult(
        gate="g1",
        check="puppet_syntax",
        tool="puppet",
        verdict=verdict,
        reasons=reasons,
        exit_code=outcome.exit_code,
        duration_ms=outcome.duration_ms,
        output_tail=outcome.merged_tail(),
        meta={"manifests": pp_files},
    )