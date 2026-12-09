"""Deterministic G1/G2 gates for the Guarded Remediation Loop (F7.4).

Public surface:

* :func:`services.gates.gate_runner.run_gates` — run both gates over a
  workspace; returns aggregated :class:`GateReport` objects with explainable
  per-check reasons. ``include_g3=True`` appends the semantic plan check.
* :func:`services.gates.semantic_g3.run_g3` /
  :func:`services.gates.semantic_g3.classify_plan` — the G3 semantic plan check
  (F7.5): ephemeral-workspace ``tofu plan`` classified as converges-to-code /
  introduces-destroys / no-effect, with destroys hard-stopped unless an
  administrator typed the confirmation phrase.
* :func:`services.gates.policies_repo.policies_status` /
  :func:`select_bundle` — the SEPARATE policies-repo contract (read-only,
  versioned, severity-driven bundle selection).

Nothing in this package writes to the policies bundle, and no code path here
lets a proposal exempt itself from judgment.
"""

from .gate_runner import GateInputError, run_gates, runner_images, serialise_reports
from .models import CheckResult, GateReport, Reason, Verdict, worst
from .semantic_g3 import classify_plan, run_g3
from .policies_repo import (
    PoliciesRepoError,
    PoliciesStatus,
    policies_dir,
    policies_status,
    select_bundle,
)

__all__ = [
    "CheckResult",
    "GateInputError",
    "GateReport",
    "PoliciesRepoError",
    "PoliciesStatus",
    "Reason",
    "Verdict",
    "classify_plan",
    "policies_dir",
    "policies_status",
    "runner_images",
    "run_g3",
    "run_gates",
    "select_bundle",
    "serialise_reports",
    "worst",
]