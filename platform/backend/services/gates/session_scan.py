# SPDX-License-Identifier: MPL-2.0
"""Session security scan service (P1a) — trivy + checkov over one workspace.

Standalone entry point for the tofu-pipeline security stage: runs the SAME
argv vectors as :mod:`services.gates.policy_g2` through the SAME
:class:`~services.gates.launcher.ToolLauncher` against the SAME pinned
``iacgenie-runner-base`` image (spike t_0bdeeb10 / decision D1: only the
gates image carries the scanners — never launch through the tofu sidecar),
reuses the policy_g2 parsers for verdicts/meta, and folds everything into a
JSON-clean :class:`SecurityOutcome` the API layer can serialise directly.

Fail-closed discipline mirrors the gates:
* spawn crash / timeout / unparsable tool output ⇒ ``fail`` (never ``pass``);
* a scanner genuinely absent from the resolved image ⇒ ``skip`` for THAT
  scanner, disclosed loudly, judged by whatever DID run;
* every scanner unavailable ⇒ ``skip``.

Scan caching (decision D6) is keyed by workspace CONTENT plus the scanner
version pins from ``infra/runner-images/versions.env``, guarded by a lock
(gate stages run via ``asyncio.to_thread`` / Celery, so plain dicts race).

SYNC-PURE PYTHON: no FastAPI/SQLAlchemy/subprocess imports here — the
implementation lives behind the launcher seam and stays unit-testable.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import policy_g2
from .gate_runner import GateInputError, _timeout, runner_images
from .launcher import ToolLauncher, ToolMissing
from .models import Reason
from .syntax_g1 import SKIP_DIRS, _is_missing_binary

logger = logging.getLogger(__name__)

#: Container-side mount root of the workspace (launcher.py token map).
CONTAINER_WORKSPACE_PREFIX = "/workspace/"

#: Severities that block the session outright.
FAIL_SEVERITIES = frozenset({"CRITICAL", "HIGH"})


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class Finding:
    """One normalised scanner finding (both scanners mapped onto one shape)."""

    scanner: str  # "trivy" | "checkov"
    check_id: str  # e.g. "AWS-0026", "CKV_AWS_26"
    severity: str  # upper-case: "CRITICAL"|"HIGH"|"MEDIUM"|"LOW"|"UNKNOWN"
    file: Optional[str]  # workspace-relative path
    line: Optional[int]  # None when the scanner reports file-level only
    message: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "scanner": self.scanner,
            "check_id": self.check_id,
            "severity": self.severity,
            "file": self.file,
            "line": self.line,
            "message": self.message,
        }


@dataclass
class SecurityOutcome:
    """Aggregated result of one session security scan."""

    stage: str = "security"
    verdict: str = "pass"  # exactly one of "pass" | "fail" | "skip"
    findings: List[Finding] = field(default_factory=list)
    severity_counts: Dict[str, int] = field(default_factory=dict)
    meta: Dict[str, Any] = field(default_factory=dict)
    warnings: List[str] = field(default_factory=list)
    reasons: List[Reason] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "stage": self.stage,
            "verdict": self.verdict,
            "findings": [finding.to_dict() for finding in self.findings],
            "severity_counts": dict(self.severity_counts),
            "meta": dict(self.meta),
            "warnings": list(self.warnings),
            "reasons": [reason.to_dict() for reason in self.reasons],
        }


# ---------------------------------------------------------------------------
# Cache (decision D6: workspace content + scanner version pins)
# ---------------------------------------------------------------------------

_SCAN_CACHE: Dict[Tuple[str, str, str], SecurityOutcome] = {}
_CACHE_LOCK = threading.Lock()


def clear_scan_cache() -> None:
    """Drop every cached scan (tests, and any future invalidation hook)."""
    with _CACHE_LOCK:
        _SCAN_CACHE.clear()


def _scanner_versions() -> Tuple[str, str]:
    """``(trivy_pin, checkov_pin)`` from ``infra/runner-images/versions.env``.

    Walks up from this file (max 6 levels) looking for the repo root; falls
    back to ``("unknown", "unknown")`` when the pins cannot be read — the
    cache then simply keys on a constant, which is safe (never a false hit
    across genuinely different pins).
    """
    here = Path(__file__).resolve()
    env_file: Optional[Path] = None
    for parent in [here, *here.parents[:6]]:
        candidate = parent / "infra" / "runner-images" / "versions.env"
        if candidate.is_file():
            env_file = candidate
            break
    pins: Dict[str, str] = {}
    if env_file is not None:
        try:
            for line in env_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.startswith("TRIVY_VERSION=") or line.startswith("CHECKOV_VERSION="):
                    key, _, value = line.partition("=")
                    pins[key.strip()] = value.strip().strip('"').strip("'")
        except OSError:  # pragma: no cover - unreadable env file degrades to unknown
            pins.clear()
    return pins.get("TRIVY_VERSION", "unknown"), pins.get("CHECKOV_VERSION", "unknown")


def _workspace_content_hash(root: Path) -> str:
    """sha256 over sorted ``(relpath, bytes)`` of every file under ``root``.

    Same traversal discipline as :func:`policy_g2.synthesise_tf_targets`:
    ``SKIP_DIRS`` and dot-directories are never ingested.
    """
    digest = hashlib.sha256()
    entries: List[Tuple[str, bytes]] = []
    # NOTE: os.walk, NOT Path.walk() — Path.walk() is Python >= 3.12 and the
    # production image pins python:3.11-slim (platform/backend/Dockerfile).
    # P5a E2E caught the AttributeError inside the real container; unit tests
    # on a newer host venv cannot see it. Keep this traversal 3.11-compatible.
    for dirpath, dirnames, filenames in os.walk(str(root)):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        for name in sorted(filenames):
            path = Path(dirpath) / name
            rel = str(path.relative_to(root))
            try:
                payload = path.read_bytes()
            except OSError:
                payload = b""
            entries.append((rel, payload))
    for rel, payload in sorted(entries):
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(payload)
        digest.update(b"\0")
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Scanner normalisation helpers
# ---------------------------------------------------------------------------


def _strip_workspace_prefix(path: Any) -> Optional[str]:
    """Workspace-relative path from a scanner-reported location (or None)."""
    text = str(path or "").strip()
    if not text:
        return None
    if text.startswith(CONTAINER_WORKSPACE_PREFIX):
        text = text[len(CONTAINER_WORKSPACE_PREFIX):]
    return text or None


def _int_or_none(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _normalise_trivy(report: Any) -> List[Finding]:
    """``trivy config --format json`` ⇒ :class:`Finding` list (raw report)."""
    findings: List[Finding] = []
    if not isinstance(report, dict):
        return findings
    for result in report.get("Results") or []:
        if not isinstance(result, dict):
            continue
        target = _strip_workspace_prefix(result.get("Target"))
        for misconfig in result.get("Misconfigurations") or []:
            if not isinstance(misconfig, dict):
                continue
            check_id = str(misconfig.get("ID") or "?")
            severity = str(misconfig.get("Severity") or "UNKNOWN").upper()
            message = f"{check_id} {str(misconfig.get('Title') or '').strip()}".strip()
            body = str(misconfig.get("Message") or "").strip()
            if body:
                message = f"{message}: {body[:200]}"
            findings.append(
                Finding(
                    scanner="trivy",
                    check_id=check_id,
                    severity=severity,
                    file=target,
                    line=_int_or_none(misconfig.get("StartLine")),
                    message=message,
                )
            )
    return findings


def _normalise_checkov(report: Any) -> List[Finding]:
    """checkov JSON summary ⇒ :class:`Finding` list over ``failed_checks``."""
    findings: List[Finding] = []
    if not isinstance(report, dict):
        return findings
    results = report.get("results") or {}
    if not isinstance(results, dict):
        return findings
    for entry in results.get("failed_checks") or []:
        if not isinstance(entry, dict):
            continue
        check_id = str(entry.get("check_id") or "checkov")
        # G2 treats ANY failed checkov check as FAIL (parse_checkov_json);
        # an absent severity therefore fails closed to HIGH, never to noise.
        severity = str(entry.get("severity") or "HIGH").upper()
        file = _strip_workspace_prefix(entry.get("filePath") or entry.get("file_path"))
        line = _int_or_none(entry.get("line_number"))
        if line is None:
            line_range = entry.get("file_line_range")
            if isinstance(line_range, list) and line_range:
                line = _int_or_none(line_range[0])
        name = str(entry.get("check_name") or "Failed check").strip() or "Failed check"
        encoding = str(((entry.get("check_result") or {}) if isinstance(entry.get("check_result"), dict) else {}).get("result_encoding") or "")[:200]
        message = f"{name}: {encoding}".strip() if encoding else name
        findings.append(
            Finding(
                scanner="checkov",
                check_id=check_id,
                severity=severity,
                file=file,
                line=line,
                message=message,
            )
        )
    return findings


def _merge_parser_reasons(findings: List[Finding], reasons: List[Reason], *, match_on: str) -> None:
    """Fold parser reasons back onto the findings they describe.

    ``match_on="prefix"``: trivy reason MESSAGES start with the finding's
    check id (``"AWS-0026 EBS volumes must be encrypted: ..."``).
    ``match_on="code"``: checkov reason CODES *are* the check ids.
    The reason detail (resolution hint / guideline) is appended, capped 600.
    """
    for reason in reasons:
        detail = (reason.detail or "").strip()
        for finding in findings:
            matched = reason.message.startswith(finding.check_id) if match_on == "prefix" else finding.check_id == reason.code
            if matched and detail and detail not in finding.message:
                finding.message = f"{finding.message} — {detail}"[:600]


# ---------------------------------------------------------------------------
# Per-scanner execution
# ---------------------------------------------------------------------------


@dataclass
class _ScannerResult:
    tool: str
    findings: List[Finding] = field(default_factory=list)
    reasons: List[Reason] = field(default_factory=list)
    skipped: bool = False
    errored: bool = False  # spawn crash OR unparsable output — fail CLOSED
    ran: bool = False
    version: Optional[str] = None


def _scan_tool(
    launcher: ToolLauncher,
    tool: str,
    *,
    image: str,
    argv: List[str],
    timeout_s: float,
    version_pin: str,
) -> _ScannerResult:
    """Run ONE scanner and normalise its output. Never raises for tool issues."""
    result = _ScannerResult(tool=tool)
    try:
        outcome = launcher.launch(tool=tool, image=image, argv=argv, timeout_s=timeout_s)
    except ToolMissing as exc:
        # Neither the pinned image nor a local binary can honour the call —
        # honest skip, loudly explained. The OTHER scanner still judges.
        result.skipped = True
        result.reasons.append(Reason(code=f"{tool}_missing", message=exc.reason))
        return result

    if outcome.error and outcome.exit_code is None:
        # Spawn crash / hard timeout: environmental failure, NOT a verdict.
        # Fail CLOSED — an unrun scan must never masquerade as clean.
        result.errored = True
        result.ran = True
        result.reasons.append(
            Reason(code=f"{tool}_error", message=f"{tool} could not complete: {(outcome.error or outcome.merged_tail(400))[:500]}")
        )
        return result

    if _is_missing_binary(outcome):
        # Defensive: the image resolved but the binary is genuinely absent.
        result.skipped = True
        result.reasons.append(
            Reason(
                code=f"{tool}_missing",
                message=(
                    f"{tool} binary not available in the resolved runner image — "
                    "rebuild runner images with scripts/build-runner-images.sh "
                    "(pins: infra/runner-images/versions.env)"
                ),
            )
        )
        return result

    result.ran = True
    try:
        report = json.loads(outcome.stdout)
    except (json.JSONDecodeError, TypeError):
        # Unparsable output FAILS CLOSED: ask the policy_g2 parser for its
        # canonical ``*_unparsable`` reason and surface it verbatim.
        result.errored = True
        _, parser_reasons, _ = policy_g2.parse_trivy_json(outcome.stdout, outcome.stderr, outcome.exit_code) if tool == "trivy" else policy_g2.parse_checkov_json(outcome.stdout, outcome.stderr, outcome.exit_code)
        result.reasons.extend(parser_reasons)
        return result

    result.findings = _normalise_trivy(report) if tool == "trivy" else _normalise_checkov(report)

    # Reuse the parsers for meta + reason merging — never reimplement them.
    verdict_p, reasons_p, meta_p = policy_g2.parse_trivy_json(outcome.stdout, outcome.stderr, outcome.exit_code) if tool == "trivy" else policy_g2.parse_checkov_json(outcome.stdout, outcome.stderr, outcome.exit_code)
    del verdict_p  # session verdict is folded separately (see run_session_security_scan)
    result.reasons.extend(reasons_p)
    _merge_parser_reasons(result.findings, reasons_p, match_on="prefix" if tool == "trivy" else "code")
    if tool == "trivy":
        result.version = meta_p.get("trivy_version") or version_pin
    return result


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def run_session_security_scan(
    workspace_path: str | Path,
    *,
    allow_local: Optional[bool] = None,
    trivy_timeout: Optional[float] = None,
    checkov_timeout: Optional[float] = None,
    use_cache: bool = True,
) -> SecurityOutcome:
    """Run trivy + checkov over ``workspace_path`` and fold the results.

    Parameters
    ----------
    workspace_path:
        Directory holding the session's generated code (validated exactly
        like :func:`gate_runner.run_gates`).
    allow_local:
        ``None`` ⇒ ``$IACGENIE_GATES_ALLOW_LOCAL`` (default True) — same
        rule as :func:`gate_runner.run_gates`.
    trivy_timeout / checkov_timeout:
        ``None`` ⇒ ``gate_runner._timeout("GATE_TIMEOUT_<TOOL>_S", 600)``.
    use_cache:
        Consult/populate the content+version keyed scan cache (D6).
    """
    workspace = Path(workspace_path).expanduser()
    if not workspace.exists():
        raise GateInputError(f"workspace path does not exist: {workspace}")
    if not workspace.is_dir():
        raise GateInputError(f"workspace path is not a directory: {workspace}")
    workspace = workspace.resolve()

    if allow_local is None:
        allow_local = os.getenv("IACGENIE_GATES_ALLOW_LOCAL", "1").strip().lower() not in {"0", "false", "no"}
    if trivy_timeout is None:
        trivy_timeout = _timeout("GATE_TIMEOUT_TRIVY_S", 600)
    if checkov_timeout is None:
        checkov_timeout = _timeout("GATE_TIMEOUT_CHECKOV_S", 600)

    trivy_pin, checkov_pin = _scanner_versions()
    cache_key = (_workspace_content_hash(workspace), trivy_pin, checkov_pin)

    if use_cache:
        with _CACHE_LOCK:
            cached = _SCAN_CACHE.get(cache_key)
    else:
        cached = None
    if cached is not None:
        fresh_meta = dict(cached.meta)
        fresh_meta["cache_hit"] = True
        return replace(
            cached,
            findings=list(cached.findings),
            warnings=list(cached.warnings),
            reasons=list(cached.reasons),
            meta=fresh_meta,
        )

    started = time.monotonic()
    launcher = ToolLauncher(workspace, allow_local=bool(allow_local))
    images = runner_images()
    image = images["base"]  # ONLY the gates base image carries scanners (spike D1)

    trivy = _scan_tool(
        launcher,
        "trivy",
        image=image,
        argv=["trivy", "config", "--format", "json", "--quiet", "--severity", "HIGH,CRITICAL,MEDIUM", "{WS}"],
        timeout_s=trivy_timeout,
        version_pin=trivy_pin,
    )
    checkov = _scan_tool(
        launcher,
        "checkov",
        image=image,
        argv=["checkov", "--directory", "{WS}", "--output", "json", "--quiet", "--compact"],
        timeout_s=checkov_timeout,
        version_pin=checkov_pin,
    )
    duration_s = round(time.monotonic() - started, 3)

    findings = trivy.findings + checkov.findings
    reasons: List[Reason] = list(trivy.reasons) + list(checkov.reasons)
    warnings: List[str] = []
    skipped = [tool for tool, res in (("trivy", trivy), ("checkov", checkov)) if res.skipped]
    errored = trivy.errored or checkov.errored
    ran_any = trivy.ran or checkov.ran

    # -- verdict (fail beats skip; skip only when EVERY scanner was unavailable)
    if errored:
        verdict = "fail"
    elif not ran_any:
        verdict = "skip"
    elif any(finding.severity in FAIL_SEVERITIES for finding in findings):
        verdict = "fail"
    elif findings:
        verdict = "pass"
    else:
        verdict = "pass"

    # -- advisory disclosure for non-blocking findings, per scanner
    if verdict == "pass" and findings:
        for res in (trivy, checkov):
            counts: Dict[str, int] = {}
            for finding in res.findings:
                counts[finding.severity] = counts.get(finding.severity, 0) + 1
            if counts:
                parts = ", ".join(f"{count} {severity}" for severity, count in sorted(counts.items()))
                warnings.append(f"{res.tool}: {parts} finding(s) — advisory")

    # -- a single scanner missing while the other ran is NOT an overall skip:
    #    the verdict follows what ran; the skip is disclosed, not hidden.
    for res in (trivy, checkov):
        if res.skipped and res.reasons:
            warnings.append(f"{res.tool}: skipped — {res.reasons[0].message}")

    severity_counts: Dict[str, int] = {}
    for finding in findings:
        severity_counts[finding.severity] = severity_counts.get(finding.severity, 0) + 1

    outcome = SecurityOutcome(
        verdict=verdict,
        findings=findings,
        severity_counts=severity_counts,
        meta={
            "workspace": str(workspace),
            "images": dict(images),
            "trivy_version": trivy.version or trivy_pin,
            "checkov_version": checkov.version or checkov_pin,
            "duration_s": duration_s,
            "cache_hit": False,
            "skipped": skipped,
        },
        warnings=warnings,
        reasons=reasons,
    )
    if use_cache:
        with _CACHE_LOCK:
            _SCAN_CACHE[cache_key] = outcome
    return outcome
