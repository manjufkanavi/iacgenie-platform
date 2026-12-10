# SPDX-License-Identifier: MPL-2.0
"""Deterministic verdict vocabulary for the G1/G2 gates (EVOLUTION-PLAN F7.4).

Shared by :mod:`services.gates.gate_runner`, the routers layer and the Celery
task. Pure data — no FastAPI, no SQLAlchemy, no subprocess imports — so the
same structures serialise identically from an API worker and a Celery worker.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional


class Verdict(str, Enum):
    """Outcome of a single check or an aggregated gate.

    ``PASS``      the check ran and found nothing objectionable.
    ``WARN``      the check ran; findings are advisory (e.g. baseline tagging).
    ``FAIL``      the check ran and produced hard denials — blocks the gate.
    ``SKIP``      the check could not run BY DESIGN (no matching files, tool
                  not provisioned in any runner image yet). Carries the reason.
    ``ERROR``     the check attempted to run and broke environmentally (missing
                  image, docker down, tool crash, unparseable output). Inconclusive
                  — gates fail CLOSED: an ERROR gate never counts as passed.
    """

    PASS = "pass"
    WARN = "warn"
    FAIL = "fail"
    SKIP = "skip"
    ERROR = "error"


#: Aggregation precedence — the WORST verdict wins when folding checks into a
#: gate. ERROR outranks WARN (inconclusive blocks) but not FAIL (known-bad is
#: worse than unknown). SKIP is neutral-positive: a gate whose only checks
#: skipped is itself SKIP, never PASS (we refuse to claim cleanliness we did
#: not observe).
VERDICT_RANK: Dict[Verdict, int] = {
    Verdict.PASS: 0,
    Verdict.SKIP: 1,
    Verdict.WARN: 2,
    Verdict.ERROR: 3,
    Verdict.FAIL: 4,
}


def worst(*verdicts: Verdict) -> Verdict:
    """Fold verdicts into the single worst one (see :data:`VERDICT_RANK`)."""
    result = Verdict.PASS
    best = -1
    for verdict in verdicts:
        rank = VERDICT_RANK.get(verdict, VERDICT_RANK[Verdict.ERROR])
        if rank > best:
            best = rank
            result = verdict
    return result


@dataclass
class Reason:
    """One explainable denial/advisory line (F7.13 feeds these to the UI).

    ``code``     stable machine identifier (policy query, tool check id, e.g.
                 ``AWS-0026`` or ``data.iacgenie.baseline.tagging.warn``).
    ``message``  human sentence shown verbatim in the gate checklist.
    ``detail``   optional secondary text (resolution hint, AVD URL, excerpt).
    """

    code: str
    message: str
    detail: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"code": self.code, "message": self.message}
        if self.detail:
            payload["detail"] = self.detail
        return payload


@dataclass
class CheckResult:
    """Outcome of ONE tool invocation inside a gate."""

    gate: str  # "g1" | "g2"
    check: str  # e.g. "tofu_fmt", "conftest", "trivy_config", "checkov"
    tool: str  # executable name as invoked
    verdict: Verdict
    reasons: List[Reason] = field(default_factory=list)
    exit_code: Optional[int] = None
    duration_ms: int = 0
    output_tail: str = ""  # last N bytes of merged output, for audits
    meta: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "gate": self.gate,
            "check": self.check,
            "tool": self.tool,
            "verdict": self.verdict.value,
            "reasons": [reason.to_dict() for reason in self.reasons],
            "exit_code": self.exit_code,
            "duration_ms": self.duration_ms,
            "output_tail": self.output_tail,
            "meta": self.meta,
        }


@dataclass
class GateReport:
    """Aggregated report for one gate (G1 or G2) over one workspace."""

    gate: str
    verdict: Verdict
    checks: List[CheckResult] = field(default_factory=list)
    started_at: str = ""
    finished_at: str = ""
    meta: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "gate": self.gate,
            "verdict": self.verdict.value,
            "checks": [check.to_dict() for check in self.checks],
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "meta": self.meta,
        }


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")