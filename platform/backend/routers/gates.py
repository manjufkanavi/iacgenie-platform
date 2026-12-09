"""REST surface for the deterministic G1/G2 gates (EVOLUTION-PLAN F7.4).

Endpoints (all authenticated — gates burn runner compute and their verdicts
feed the approval flow, so anonymity buys nothing here):

* ``POST /api/gates/run`` — judge a materialised workspace (the files a
  remediation proposal would apply, or any candidate IaC tree). Returns the
  two aggregated gate reports with explainable per-check reasons, plus the
  policies-bundle version the verdict was made against.
* ``GET /api/gates/policies/status`` — the SEPARATE policies-repo contract:
  resolved path, bundle version, git HEAD, available bundles, and whether the
  service can (spoiler: it should not be able to) write there.

Persistence of gate results onto remediation proposals (``gate_results``)
belongs to the F7.3 proposal flow; this router deliberately stays stateless
so the SAME engine can be called ad-hoc, from Celery (``celery_worker.gate_run``)
and later from the proposal pipeline without a second implementation.

Workspace paths are confined to an allow-list of roots
(``$IACGENIE_GATE_WORKSPACE_ROOTS``, colon-separated; sensible defaults cover
the CM sandbox root and the repo ``tmp/``) — a gate request must not be able
to point the engine at arbitrary filesystem territory.
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from middleware.auth_middleware import verify_access_token
from services.gates import (
    GateInputError,
    policies_dir,
    policies_status,
    run_gates,
    serialise_reports,
)
from services.gates.policies_repo import PoliciesRepoError, repo_root

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/gates", tags=["gates"])

#: Tool families G1 can be forced onto (None ⇒ auto-detect).
KNOWN_KINDS = ("tofu", "ansible", "puppet")

#: Drift severities recognised for strict-bundle selection (F7.4).
KNOWN_SEVERITIES = ("low", "medium", "high", "critical")

#: Drift categories that escalate to the strict bundle.
KNOWN_CATEGORIES = ("security", "cosmetic", "functional", "compliance")


class GateRunRequest(BaseModel):
    """Body of ``POST /api/gates/run``."""

    workspace_path: str = Field(..., description="Directory holding the candidate code to judge")
    kinds: Optional[List[str]] = Field(
        default=None,
        description="Force G1 tool families (tofu/ansible/puppet); omitted ⇒ auto-detect from contents",
    )
    severity: Optional[str] = Field(default=None, description="Drift severity: low|medium|high|critical (high/critical ⇒ strict bundle)")
    category: Optional[str] = Field(default=None, description="Drift category; 'security' ⇒ strict bundle")
    bundle: Optional[str] = Field(default=None, description="Explicit policy bundle override: baseline|strict")


def _allowed_roots() -> List[Path]:
    """Roots a gate workspace may live under (env override, else defaults)."""
    raw = os.getenv("IACGENIE_GATE_WORKSPACE_ROOTS", "").strip()
    if raw:
        roots = [Path(part).expanduser() for part in raw.split(os.pathsep) if part.strip()]
    else:
        cm_root = Path(os.getenv("CM_WORKSPACE_ROOT", "/workspace/sandboxes/cm")).expanduser()
        roots = [cm_root, repo_root() / "tmp"]
    resolved: List[Path] = []
    for root in roots:
        try:
            resolved.append(root.resolve())
        except OSError:  # pragma: no cover - exotic filesystems
            continue
    return resolved


def _confine_workspace(workspace_path: str) -> Path:
    """Resolve + confine a caller-supplied workspace path to the allow-list."""
    candidate = Path(workspace_path).expanduser()
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise HTTPException(status_code=422, detail=f"workspace_path is not resolvable: {exc}") from exc
    roots = _allowed_roots()
    if not roots:
        raise HTTPException(status_code=403, detail="no workspace roots configured (IACGENIE_GATE_WORKSPACE_ROOTS)")
    for root in roots:
        if resolved == root or root in resolved.parents:
            return resolved
    raise HTTPException(
        status_code=403,
        detail=(
            "workspace_path escapes the allowed gate roots "
            f"({[str(r) for r in roots]}); set IACGENIE_GATE_WORKSPACE_ROOTS to extend"
        ),
    )


def _normalise_choices(request: GateRunRequest) -> Dict[str, Any]:
    kinds = None
    if request.kinds is not None:
        kinds = [str(k).strip().lower() for k in request.kinds]
        unknown = [k for k in kinds if k not in KNOWN_KINDS]
        if unknown:
            raise HTTPException(status_code=422, detail=f"unknown kinds {unknown}; expected subset of {list(KNOWN_KINDS)}")
    severity = (request.severity or "").strip().lower() or None
    if severity and severity not in KNOWN_SEVERITIES:
        raise HTTPException(status_code=422, detail=f"unknown severity '{severity}'; expected one of {list(KNOWN_SEVERITIES)}")
    category = (request.category or "").strip().lower() or None
    if category and category not in KNOWN_CATEGORIES:
        raise HTTPException(status_code=422, detail=f"unknown category '{category}'; expected one of {list(KNOWN_CATEGORIES)}")
    bundle = (request.bundle or "").strip().lower() or None
    if bundle and bundle not in ("baseline", "strict"):
        raise HTTPException(status_code=422, detail="bundle must be 'baseline' or 'strict'")
    return {"kinds": kinds, "severity": severity, "category": category, "bundle": bundle}


@router.post("/run")
async def run_gate_suite(
    request: GateRunRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
) -> Dict[str, Any]:
    """Judge a workspace with G1 (syntax) + G2 (policy). Blocking subprocess
    work is pushed to a worker thread so the event loop stays responsive."""
    workspace = _confine_workspace(request.workspace_path)
    choices = _normalise_choices(request)
    try:
        policies_status()  # validate the bundle BEFORE burning compute
    except PoliciesRepoError as exc:
        raise HTTPException(status_code=503, detail=f"policies repository unusable: {exc}") from exc
    try:
        reports = await asyncio.to_thread(
            run_gates,
            workspace,
            kinds=choices["kinds"],
            severity=choices["severity"],
            category=choices["category"],
            bundle=choices["bundle"],
        )
    except GateInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception:  # noqa: BLE001 - never leak a traceback into the proposal flow
        logger.exception("gate run failed on workspace %s", workspace)
        raise HTTPException(status_code=500, detail="gate execution failed; see controller logs") from None

    payload = serialise_reports(reports)
    payload["requested"] = {"workspace_path": str(workspace), **choices}
    try:
        payload["policies"] = policies_status().to_dict()
    except PoliciesRepoError:  # pragma: no cover - pre-validated above
        payload["policies"] = {"error": "policies repository became unreadable mid-run"}
    return payload


@router.get("/policies/status")
async def get_policies_status(
    user: Dict[str, Any] = Depends(verify_access_token),
) -> Dict[str, Any]:
    """Version + governance view of the SEPARATE policies bundle in use.

    Mirrors the design's ``GET /api/remediation/policies/status``; lives here
    because the gates own the bundle contract (F7.3's router deliberately
    ships no policies writer).
    """
    try:
        status = policies_status()
    except PoliciesRepoError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return {
        **status.to_dict(),
        "selection_rules": {
            "baseline": "default bundle — judges EVERY proposal, human or machine",
            "strict": "security-severity drift (severity high/critical or category 'security'), or explicit override",
            "overrides": ["request.bundle", "$IACGENIE_POLICY_BUNDLE"],
        },
        "governance": {
            "repository": "iacgenie-policies (SEPARATE repo, separate owners)",
            "service_write_path": None,
            "note": "the platform has no code path that writes the bundle; agents cannot edit the rules they are judged by",
        },
        "resolved_from": str(policies_dir()),
    }