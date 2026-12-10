# SPDX-License-Identifier: MPL-2.0
"""G1/G2 gate orchestration (EVOLUTION-PLAN F7.4).

One entry point — :func:`run_gates` — folds the syntax (G1) and policy (G2)
check suites into two aggregated :class:`~services.gates.models.GateReport`
objects with explainable per-check reasons. Deterministic, ordered, and
fail-closed:

* a gate with any FAIL is FAIL;
* a gate with any ERROR (inconclusive: tool crashed, image missing where a
  local fallback was impossible, policies repo unreadable) is ERROR — it
  never masquerades as PASS;
* a gate whose checks ALL skipped is SKIP, reporting exactly what was not
  provisioned and why.

SYNC-PURE PYTHON like :mod:`services.cm_runner`: no FastAPI/SQLAlchemy
imports, so the API process (``asyncio.to_thread``) and the Celery worker
(``celery_worker.gate_run``) share one implementation.

Execution backends are resolved per check by :class:`~services.gates.launcher.ToolLauncher`
(container-first against pinned runner images, honest local-binary fallback
on dev machines). Tests inject scripted launchers/outcomes — nothing here
requires docker to be unit-testable.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from . import policy_g2, syntax_g1
from .executors import ContainerRunner
from .launcher import ToolLauncher
from .models import GateReport, Reason, Verdict, utc_now_iso, worst
from .policies_repo import PoliciesRepoError, policies_dir, policies_status

logger = logging.getLogger(__name__)

#: Pinned runner image families (versions come from versions.env via cm_runner).
BASE_IMAGE_FAMILY = "iacgenie-runner-base"


def runner_images() -> Dict[str, str]:
    """Resolve the pinned image tags for every gate tool family.

    Reuses :mod:`services.cm_runner`'s version resolution (``IACGENIE_RUNNER_VERSION``
    env → ``infra/runner-images/versions.env``) so gates and CM runs can never
    disagree about which image generation is authoritative. Falls back to the
    compose default tag when versions.env is unreadable.
    """
    try:
        from services.cm_runner import IMAGE_BY_TYPE, runner_version

        version = runner_version() or "1.0.0"
        # IMAGE_BY_TYPE maps cm_type -> image NAME (no tag); every leg must be
        # pinned to the SAME generation as the base, or docker inspect misses
        # the implicit :latest and the check honestly SKIPs on a missing image.
        return {
            "base": f"{BASE_IMAGE_FAMILY}:{version}",
            "ansible": f"{IMAGE_BY_TYPE.get('ansible', 'iacgenie-runner-cm-ansible')}:{version}",
            "puppet": f"{IMAGE_BY_TYPE.get('puppet', 'iacgenie-runner-cm-puppet')}:{version}",
        }
    except Exception:  # noqa: BLE001 - version file unreadable; degrade loudly-but-usably
        logger.exception("runner version resolution failed — falling back to :1.0.0 tags")
        return {
            "base": f"{BASE_IMAGE_FAMILY}:1.0.0",
            "ansible": "iacgenie-runner-cm-ansible:1.0.0",
            "puppet": "iacgenie-runner-cm-puppet:1.0.0",
        }


def _timeout(env_name: str, default_s: float) -> float:
    raw = os.getenv(env_name, "").strip()
    if not raw:
        return default_s
    try:
        value = float(raw)
        return value if value > 0 else default_s
    except ValueError:
        return default_s


class GateInputError(ValueError):
    """The requested workspace/path is unusable (missing, not a directory…)."""


def _fold(checks: List[Any], *, empty_verdict: Verdict) -> Verdict:
    """Aggregate check verdicts into a gate verdict.

    SKIP is neutral: a gate that ran REAL checks and also skipped an
    unprovisioned tool is judged by what it DID run (the skip is disclosed
    per-check). Only a gate whose checks are ALL skips is itself SKIP — and
    an empty check list is an ERROR (nothing could be arranged at all).
    """
    effective = [check.verdict for check in checks if check.verdict is not Verdict.SKIP]
    if not effective:
        return empty_verdict if not checks else Verdict.SKIP
    return worst(*effective)


def run_gates(
    workspace_path: str | Path,
    *,
    kinds: Optional[Sequence[str]] = None,
    severity: Optional[str] = None,
    category: Optional[str] = None,
    bundle: Optional[str] = None,
    allow_local: Optional[bool] = None,
    include_g3: bool = False,
    destroy_confirmed: bool = False,
) -> List[GateReport]:
    """Run G1 (syntax) + G2 (policy) over ``workspace_path`` (plus opt-in G3).

    Parameters
    ----------
    workspace_path:
        Directory holding the candidate code (materialised proposal files).
    kinds:
        Force the tool families to judge (subset of ``tofu|ansible|puppet``).
        ``None`` ⇒ auto-detect from workspace contents.
    severity / category:
        Drift descriptors driving strict-bundle selection in G2 (F7.4:
        security-severity drift gets the stricter bundle).
    bundle:
        Explicit bundle override (``baseline``/``strict``); wins over
        severity/category heuristics.
    allow_local:
        Permit host-binary fallback when docker/images are unavailable
        (default: ``$IACGENIE_GATES_ALLOW_LOCAL``, else True).
    include_g3:
        Also run the G3 semantic plan check (F7.5) and append it as a THIRD
        report. Off by default: G3 burns a full ``tofu plan`` (minutes of runner
        compute) and callers that only need static judgement should not pay it.
    destroy_confirmed:
        Passed to G3 — whether an administrator already typed the destroy
        confirmation. Turns G3's destroys hard stop into a disclosed WARN; it
        grants no permission to apply (F7.8 owns that).
    """
    workspace = Path(workspace_path).expanduser()
    if not workspace.exists():
        raise GateInputError(f"workspace path does not exist: {workspace}")
    if not workspace.is_dir():
        raise GateInputError(f"workspace path is not a directory: {workspace}")
    workspace = workspace.resolve()

    if allow_local is None:
        allow_local = os.getenv("IACGENIE_GATES_ALLOW_LOCAL", "1").strip().lower() not in {"0", "false", "no"}

    images = runner_images()
    launcher = ToolLauncher(workspace, allow_local=bool(allow_local), policies=policies_dir())

    g1_started = utc_now_iso()
    g1_checks = _run_g1(launcher, images, kinds=kinds)
    g1_report = GateReport(
        gate="g1",
        verdict=_fold(g1_checks, empty_verdict=Verdict.SKIP),
        checks=g1_checks,
        started_at=g1_started,
        finished_at=utc_now_iso(),
        meta={"workspace": str(workspace), "kinds_requested": list(kinds) if kinds else "auto"},
    )

    g2_started = utc_now_iso()
    g2_checks = _run_g2(launcher, images, severity=severity, category=category, bundle=bundle)
    g2_report = GateReport(
        gate="g2",
        verdict=_fold(g2_checks, empty_verdict=Verdict.ERROR),
        checks=g2_checks,
        started_at=g2_started,
        finished_at=utc_now_iso(),
        meta={"workspace": str(workspace)},
    )

    reports: List[GateReport] = [g1_report, g2_report]
    if include_g3:
        # Imported lazily: G3 drags in the pricing seam and the ephemeral-clone
        # machinery, which a caller asking only for G1/G2 should not pay for.
        from . import semantic_g3

        reports.append(
            semantic_g3.run_g3(
                workspace,
                destroy_confirmed=destroy_confirmed,
                allow_local=allow_local,
            )
        )
    return reports


def _run_g1(launcher: ToolLauncher, images: Dict[str, str], *, kinds: Optional[Sequence[str]]) -> List[Any]:
    detected = syntax_g1.detect_kinds(launcher.workspace)
    requested = {str(k).strip().lower() for k in kinds} if kinds else detected
    unknown = requested - {"tofu", "ansible", "puppet"}
    if unknown:
        raise GateInputError(f"unknown tool kinds requested: {sorted(unknown)} (expected tofu|ansible|puppet)")

    checks: List[Any] = []
    fmt_timeout = _timeout("GATE_TIMEOUT_FMT_S", 120)
    validate_timeout = _timeout("GATE_TIMEOUT_VALIDATE_S", 600)
    ansible_timeout = _timeout("GATE_TIMEOUT_ANSIBLE_S", 300)
    puppet_timeout = _timeout("GATE_TIMEOUT_PUPPET_S", 180)

    if "tofu" in requested:
        checks.append(syntax_g1.check_tofu_fmt(launcher, image=images["base"], timeout_s=fmt_timeout))
        checks.append(syntax_g1.check_tofu_validate(launcher, image=images["base"], timeout_s=validate_timeout))
    elif kinds:
        checks.append(
            syntax_g1.CheckResult(
                gate="g1",
                check="tofu_fmt",
                tool="tofu",
                verdict=Verdict.SKIP,
                reasons=[Reason(code="tofu_skipped_by_request", message="Terraform/OpenTofu checks skipped: kinds override did not include 'tofu'")],
            )
        )
    if "ansible" in requested:
        checks.append(syntax_g1.check_ansible(launcher, image=images["ansible"], timeout_s=ansible_timeout))
    if "puppet" in requested:
        checks.append(syntax_g1.check_puppet(launcher, image=images["puppet"], timeout_s=puppet_timeout))
    if not requested:
        checks.append(
            syntax_g1.CheckResult(
                gate="g1",
                check="auto_detection",
                tool="(detector)",
                verdict=Verdict.SKIP,
                reasons=[
                    Reason(
                        code="g1_nothing_detected",
                        message="No tofu/ansible/puppet artefacts detected in the workspace — G1 had nothing to judge",
                    )
                ],
            )
        )
    return checks


def _run_g2(
    launcher: ToolLauncher,
    images: Dict[str, str],
    *,
    severity: Optional[str],
    category: Optional[str],
    bundle: Optional[str],
) -> List[Any]:
    conftest_timeout = _timeout("GATE_TIMEOUT_CONFTEST_S", 180)
    trivy_timeout = _timeout("GATE_TIMEOUT_TRIVY_S", 600)
    checkov_timeout = _timeout("GATE_TIMEOUT_CHECKOV_S", 600)

    try:
        status = policies_status()
        policy_meta: Dict[str, Any] = {
            "policies_path": status.path,
            "policies_version": status.version,
            "policies_git_head": status.git_head,
            "selected_bundle_hint": status.bundles,
        }
    except PoliciesRepoError as exc:
        # Fail CLOSED: no bundle ⇒ no policy judgement ⇒ ERROR, never PASS.
        return [
            syntax_g1.CheckResult(
                gate="g2",
                check="conftest",
                tool="conftest",
                verdict=Verdict.ERROR,
                reasons=[Reason(code="policies_repo_invalid", message=f"Policies repository unusable — G2 cannot judge: {exc}")],
            )
        ]

    checks: List[Any] = [
        policy_g2.check_conftest(
            launcher,
            image=images["base"],
            timeout_s=conftest_timeout,
            bundle=bundle,
            severity=severity,
            category=category,
        ),
        policy_g2.check_trivy(launcher, image=images["base"], timeout_s=trivy_timeout),
        policy_g2.check_checkov(launcher, image=images["base"], timeout_s=checkov_timeout),
    ]
    for check in checks:
        check.meta.setdefault("policies_version", status.version)
        check.meta.setdefault("policies_git_head", status.git_head)
        check.meta.setdefault("policies_path", status.path)
    del policy_meta  # merged into per-check meta above
    return checks


def serialise_reports(reports: Sequence[GateReport]) -> Dict[str, Any]:
    """API/Celery envelope: overall verdict + per-gate reports + roll-up."""
    overall = worst(*(report.verdict for report in reports)) if reports else Verdict.ERROR
    return {
        "overall_verdict": overall.value,
        "generated_at": utc_now_iso(),
        "gates": [report.to_dict() for report in reports],
    }