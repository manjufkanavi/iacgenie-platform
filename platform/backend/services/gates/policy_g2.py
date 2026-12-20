# SPDX-License-Identifier: MPL-2.0
"""G2 — Policy gate: Conftest/OPA + Checkov/Trivy cross-check (F7.4).

Judgement sources, in order of authority:

1. **conftest/OPA** against the SEPARATE ``iacgenie-policies`` bundle
   (mounted read-only; the platform has no write path — see
   :mod:`services.gates.policies_repo`). The bundle is selected by drift
   severity/category: ``baseline`` for ordinary proposals, ``strict`` for
   security-severity drift (stricter bundles, F7 design §4-G2).
2. **Trivy config** (misconfiguration scanner baked into the runner base
   image) as an independent CROSS-CHECK — different rule base, same target.
3. **Checkov** as a SECOND cross-check — checkov 3.4.14 IS baked into
   iacgenie-runner-base:1.0.0 (verified by docs/SPIKE-P0-SCANNER-PROVISIONING.md,
   card t_0bdeeb10); the SKIP now only fires defensively when the binary is
   genuinely absent from the resolved image.

Conftest targets: all ``*.tf`` files are concatenated into ONE synthesised
document in a temp directory (``combined.tf``). Why not conftest
``--combine``: on the pinned conftest build it wraps documents as raw
``{path, contents}`` pairs instead of merging parsed HCL — text synthesis
gives the parser a single coherent document AND makes cross-file references
(companion SSE resources living in another file) resolvable.
"""

from __future__ import annotations

import os

import json
import logging
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .executors import CommandOutcome, Mount
from .launcher import ToolLauncher, ToolMissing
from .models import CheckResult, Reason, Verdict
from .policies_repo import policies_status, select_bundle
from .syntax_g1 import SKIP_DIRS, _is_missing_binary, _skip

logger = logging.getLogger(__name__)

#: Trivy severities that block (mapped to FAIL reasons).
TRIVY_FAIL_SEVERITIES = frozenset({"CRITICAL", "HIGH"})

#: Trivy severities that advise (mapped to WARN reasons).
TRIVY_WARN_SEVERITIES = frozenset({"MEDIUM"})

MAX_REASONS = 40


# ---------------------------------------------------------------------------
# Synthesised conftest target
# ---------------------------------------------------------------------------


def synthesise_tf_targets(workspace: Path, targets_dir: Path) -> Optional[Path]:
    """Concatenate every ``*.tf`` under ``workspace`` into ``targets_dir``.

    Returns the combined file path, or ``None`` when the workspace holds no
    Terraform/OpenTofu code (caller then SKIPs the conftest check). Hidden
    dirs and ``.terraform`` provider caches are never ingested.
    """
    root = Path(workspace)
    tf_files: List[Tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(str(root)):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for name in sorted(filenames):
            if name.endswith(".tf"):
                tf_files.append((str((Path(dirpath) / name).relative_to(root)), Path(dirpath) / name))
    if not tf_files:
        return None
    targets_dir = Path(targets_dir)
    targets_dir.mkdir(parents=True, exist_ok=True)
    combined = targets_dir / "combined.tf"
    chunks: List[str] = []
    for rel, path in sorted(tf_files):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            chunks.append(f'// UNREADABLE FILE {rel}: {exc}\n')
            continue
        chunks.append(f'// ---- BEGIN {rel} ----\n{text.rstrip()}\n// ---- END {rel} ----\n')
    combined.write_text("\n".join(chunks), encoding="utf-8")
    return combined


# ---------------------------------------------------------------------------
# Parsers (pure — fed captured real output in unit tests)
# ---------------------------------------------------------------------------


def _entries(raw: Any) -> List[Reason]:
    """Normalise conftest failure/warning entries (dict-with-msg or bare str)."""
    reasons: List[Reason] = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                msg = str(item.get("msg") or item.get("message") or "").strip()
                query = str((item.get("metadata") or {}).get("query") or "policy")
                if msg:
                    reasons.append(Reason(code=query, message=msg))
            elif isinstance(item, str) and item.strip():
                reasons.append(Reason(code="policy", message=item.strip()))
    elif isinstance(raw, str) and raw.strip():
        reasons.append(Reason(code="policy", message=raw.strip()))
    return reasons


def parse_conftest_json(stdout: str, stderr: str, exit_code: Optional[int]) -> Tuple[Verdict, List[Reason], Dict[str, Any]]:
    """Parse ``conftest test -o json`` output into verdict + reasons.

    Conftest exits non-zero when policies fail BUT still prints the JSON;
    only unparsable output with a non-zero exit is an ERROR (inconclusive).
    """
    try:
        documents = json.loads(stdout)
    except (json.JSONDecodeError, TypeError):
        return (
            Verdict.ERROR,
            [Reason(code="conftest_unparsable", message="conftest produced no parsable JSON output", detail=(stderr or stdout).strip()[-400:])],
            {},
        )
    if not isinstance(documents, list):
        documents = [documents]
    fails: List[Reason] = []
    warns: List[Reason] = []
    exceptions: List[Reason] = []
    namespaces: List[str] = []
    for doc in documents:
        if not isinstance(doc, dict):
            continue
        namespace = str(doc.get("namespace") or "")
        if namespace:
            namespaces.append(namespace)
        fails.extend(_entries(doc.get("failures")))
        warns.extend(_entries(doc.get("warnings")))
        exceptions.extend(_entries(doc.get("exceptions")))
    meta = {"namespaces": namespaces, "documents": len(documents)}
    if exceptions:
        return Verdict.ERROR, exceptions[:MAX_REASONS], meta
    if fails:
        # Advisories ride along with denials — reviewers see the full picture.
        return Verdict.FAIL, (fails + warns)[:MAX_REASONS], meta
    if warns:
        return Verdict.WARN, warns[:MAX_REASONS], meta
    return Verdict.PASS, [], meta


def parse_trivy_json(stdout: str, stderr: str, exit_code: Optional[int]) -> Tuple[Verdict, List[Reason], Dict[str, Any]]:
    """Map ``trivy config --format json`` misconfigurations onto verdicts.

    CRITICAL/HIGH ⇒ FAIL reasons; MEDIUM ⇒ WARN; LOW/INFO are counted but not
    surfaced (noise discipline — the tail retains everything).
    """
    try:
        report = json.loads(stdout)
    except (json.JSONDecodeError, TypeError):
        return (
            Verdict.ERROR,
            [Reason(code="trivy_unparsable", message="trivy produced no parsable JSON output", detail=(stderr or stdout).strip()[-400:])],
            {},
        )
    fails: List[Reason] = []
    warns: List[Reason] = []
    counts = {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0, "UNKNOWN": 0}
    for result in report.get("Results") or []:
        if not isinstance(result, dict):
            continue
        for finding in result.get("Misconfigurations") or []:
            if not isinstance(finding, dict):
                continue
            severity = str(finding.get("Severity") or "UNKNOWN").upper()
            counts[severity] = counts.get(severity, 0) + 1
            if severity not in TRIVY_FAIL_SEVERITIES | TRIVY_WARN_SEVERITIES:
                continue
            detail_bits = [str(finding.get("Resolution") or "").strip(), str(finding.get("PrimaryURL") or "").strip()]
            detail = " — ".join(bit for bit in detail_bits if bit) or None
            message = f"{finding.get('ID', '?')} {finding.get('Title', '').strip()}".strip()
            body = str(finding.get("Message") or "").strip()
            if body:
                message = f"{message}: {body[:300]}"
            reason = Reason(code=f"trivy_{severity.lower()}", message=message[:600], detail=detail)
            (fails if severity in TRIVY_FAIL_SEVERITIES else warns).append(reason)
    meta = {"severity_counts": counts, "trivy_version": (report.get("Trivy") or {}).get("Version")}
    if fails:
        return Verdict.FAIL, (fails + warns)[:MAX_REASONS], meta
    if warns:
        return Verdict.WARN, warns[:MAX_REASONS], meta
    return Verdict.PASS, [], meta


def parse_checkov_json(stdout: str, stderr: str, exit_code: Optional[int]) -> Tuple[Verdict, List[Reason], Dict[str, Any]]:
    """Map checkov's JSON summary onto verdicts (failed_checks ⇒ FAIL)."""
    try:
        report = json.loads(stdout)
    except (json.JSONDecodeError, TypeError):
        return (
            Verdict.ERROR,
            [Reason(code="checkov_unparsable", message="checkov produced no parsable JSON output", detail=(stderr or stdout).strip()[-400:])],
            {},
        )
    results = report.get("results") or {}
    failed = results.get("failed_checks") or []
    fails: List[Reason] = []
    for check in failed:
        if not isinstance(check, dict):
            continue
        fails.append(
            Reason(
                code=str(check.get("check_id") or "checkov"),
                message=f"{check.get('check_name', 'Failed check')}: {str(check.get('check_result', {}).get('result_encoding', '') or '')[:200]}".strip(),
                detail=str(check.get("guideline") or check.get("filePath") or "") or None,
            )
        )
    meta = {
        "failed_passed_summary": {
            "failed_checks": len(failed),
            "passed_checks": results.get("passed_checks_count"),
            "failed_samples": results.get("failed_checks_count"),
        }
    }
    if fails:
        return Verdict.FAIL, fails[:MAX_REASONS], meta
    return Verdict.PASS, [], meta


# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------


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


#: Where the policies bundle is mounted inside gate containers (launcher.py);
#: argv templates refer to it via the ``{POLICIES}`` token, never this literal.
POLICY_MOUNT_ROOT = "/policies"


def check_conftest(
    launcher: ToolLauncher,
    *,
    image: str,
    timeout_s: float,
    bundle: Optional[str] = None,
    severity: Optional[str] = None,
    category: Optional[str] = None,
) -> CheckResult:
    """Evaluate the workspace against the selected policies-repo bundle."""
    status = policies_status()
    chosen = select_bundle(severity=severity, category=category, explicit=bundle)
    bundle_dir = status.bundles.get(chosen)
    if bundle_dir is None:  # pragma: no cover - validate_policies_directory guards this
        return _skip("g2", "conftest", "conftest", f"bundle '{chosen}' is not present in the policies repo")

    with tempfile.TemporaryDirectory(prefix="iacgenie-gates-") as tmp:
        targets_dir = Path(tmp)
        combined = synthesise_tf_targets(launcher.workspace, targets_dir)
        if combined is None:
            return _skip("g2", "conftest", "conftest", "no Terraform/OpenTofu files in the workspace — nothing for the policy bundle to judge")
        argv = [
            "conftest", "test", "{TARGETS}/combined.tf",
            # Bundle layout in the policies repo: <root>/policy/<bundle>/.
            "--policy", "{POLICIES}/policy/" + chosen,
            "--namespace", "iacgenie.*",
            "--output", "json",
        ]
        try:
            outcome = launcher.launch(
                tool="conftest",
                image=image,
                argv=argv,
                timeout_s=timeout_s,
                targets_dir=targets_dir,
            )
        except ToolMissing as exc:
            return _skip("g2", "conftest", "conftest", exc.reason)
    if outcome.error and outcome.exit_code is None:
        return _error("g2", "conftest", "conftest", outcome)
    verdict, reasons, meta = parse_conftest_json(outcome.stdout, outcome.stderr, outcome.exit_code)
    meta.update({"bundle": chosen, "bundle_version": status.version, "bundle_git_head": status.git_head, "policies_path": status.path})
    return CheckResult(
        gate="g2",
        check="conftest",
        tool="conftest",
        verdict=verdict,
        reasons=reasons,
        exit_code=outcome.exit_code,
        duration_ms=outcome.duration_ms,
        output_tail=outcome.merged_tail(),
        meta=meta,
    )


def check_trivy(launcher: ToolLauncher, *, image: str, timeout_s: float) -> CheckResult:
    """Independent misconfiguration cross-check over the whole workspace."""
    argv = [
        "trivy", "config",
        "--format", "json",
        "--quiet",
        "--severity", "HIGH,CRITICAL,MEDIUM",
        "{WS}",
    ]
    try:
        outcome = launcher.launch(tool="trivy", image=image, argv=argv, timeout_s=timeout_s)
    except ToolMissing as exc:
        return _skip("g2", "trivy_config", "trivy", exc.reason)
    if outcome.error and outcome.exit_code is None:
        return _error("g2", "trivy_config", "trivy", outcome)
    if _is_missing_binary(outcome):
        return _skip("g2", "trivy_config", "trivy", "trivy binary not available in the runner image")
    verdict, reasons, meta = parse_trivy_json(outcome.stdout, outcome.stderr, outcome.exit_code)
    return CheckResult(
        gate="g2",
        check="trivy_config",
        tool="trivy",
        verdict=verdict,
        reasons=reasons,
        exit_code=outcome.exit_code,
        duration_ms=outcome.duration_ms,
        output_tail=outcome.merged_tail(),
        meta=meta,
    )


def check_checkov(launcher: ToolLauncher, *, image: str, timeout_s: float) -> CheckResult:
    """Second cross-check via checkov — SKIPs loudly until provisioned."""
    argv = ["checkov", "--directory", "{WS}", "--output", "json", "--quiet", "--compact"]
    try:
        outcome = launcher.launch(tool="checkov", image=image, argv=argv, timeout_s=timeout_s)
    except ToolMissing as exc:
        return _skip("g2", "checkov", "checkov", exc.reason)
    if outcome.error and outcome.exit_code is None:
        return _error("g2", "checkov", "checkov", outcome)
    if _is_missing_binary(outcome):
        # Defensive only: checkov IS provisioned in iacgenie-runner-base:1.0.0
        # (docs/SPIKE-P0-SCANNER-PROVISIONING.md). This branch fires solely
        # when the binary is genuinely absent from the resolved image.
        return _skip(
            "g2",
            "checkov",
            "checkov",
            "checkov binary not found in the resolved runner image — cross-check inactive; "
            "rebuild runner images with scripts/build-runner-images.sh "
            "(CHECKOV_VERSION pin in infra/runner-images/versions.env); trivy+conftest still judge",
        )
    verdict, reasons, meta = parse_checkov_json(outcome.stdout, outcome.stderr, outcome.exit_code)
    return CheckResult(
        gate="g2",
        check="checkov",
        tool="checkov",
        verdict=verdict,
        reasons=reasons,
        exit_code=outcome.exit_code,
        duration_ms=outcome.duration_ms,
        output_tail=outcome.merged_tail(),
        meta=meta,
    )