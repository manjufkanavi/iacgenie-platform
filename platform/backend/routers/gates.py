# SPDX-License-Identifier: MPL-2.0
"""REST surface for the deterministic gates (EVOLUTION-PLAN F7.4 + F7.5).

Endpoints (all authenticated — gates burn runner compute and their verdicts
feed the approval flow, so anonymity buys nothing here):

* ``POST /api/gates/run`` — judge a materialised workspace (the files a
  remediation proposal would apply, or any candidate IaC tree). Returns the
  two aggregated gate reports with explainable per-check reasons, plus the
  policies-bundle version the verdict was made against.
* ``POST /api/gates/g3`` — the SEMANTIC plan check (F7.5): what would this change
  actually do? Destroys are a hard stop that only an administrator can wave
  through by typing an exact phrase.
* ``POST /api/gates/g4`` — the SANDBOX gate (F7.6): apply the candidate in an
  ephemeral Floci sandbox, smoke-verify every resource with real probes, then
  tear the sandbox down automatically. Optionally attaches the verdict to a
  remediation proposal (``proposal_id``).
* ``POST /api/gates/critique`` — the DUAL-MODEL critique (F7.7): the same local
  endpoint as the drafting agent, under an adversarial reviewer persona, asked
  "what could go wrong?". Judgement by proposal id (loaded from the store) or
  by inline payload; attached to ``gate_results`` best-effort.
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
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from middleware.auth_middleware import verify_access_token
# F8.4: ability floors (policy in services/permissions.py; endpoint map and
# exemptions in routers/abilities.py).
from routers.abilities import require_ability
from services.gates import (
    CritiqueInputError,
    GateInputError,
    attach_gate_report,
    load_proposal_payload,
    normalize_inline_proposal,
    policies_dir,
    policies_status,
    proposal_has_draft_content,
    run_critique,
    run_g3,
    run_g4,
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

#: Typed phrase an administrator must submit to acknowledge destroys (F7.5).
#: Matched CASE-SENSITIVELY against the trimmed submission: a confirmation a
#: button click can satisfy is not a confirmation — the retyping friction IS the
#: deliberation the design asks for.
DESTROY_CONFIRMATION_PHRASE = "APPLY CHANGES THAT DESTROY RESOURCES"

#: Roles allowed to acknowledge a destroy. ``verify_access_token`` returns the
#: JWT's ``role`` claim verbatim, so the tier test is a plain membership check —
#: deliberately tighter than routers.monitoring's per-project manager guard,
#: because waving through a destroy is a platform-level act, not a project one.
ADMIN_ROLES = frozenset({"admin", "owner"})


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


class GateG3Request(BaseModel):
    """Body of ``POST /api/gates/g3`` (the semantic plan check)."""

    workspace_path: str = Field(..., description="Candidate IaC tree to plan (confined to the allowed gate roots)")
    diff: Optional[str] = Field(
        default=None,
        description="Unified diff of the proposal; applied inside the ephemeral workspace before planning",
    )
    state_file: Optional[str] = Field(
        default=None,
        description="tfstate snapshot staged as terraform.tfstate; omitted => plan runs against EMPTY state (disclosed)",
    )
    destroy_confirmation: Optional[str] = Field(
        default=None,
        description=(
            "Administrator acknowledgement of destroys — must equal "
            "'APPLY CHANGES THAT DESTROY RESOURCES' exactly (case-sensitive)"
        ),
    )


class GateG4Request(BaseModel):
    """Body of ``POST /api/gates/g4`` (the sandbox apply + smoke gate)."""

    workspace_path: str = Field(..., description="Candidate IaC tree to sandbox-apply (confined to the allowed gate roots)")
    diff: Optional[str] = Field(
        default=None,
        description="Unified diff of the proposal; applied inside the sandbox before transform/apply",
    )
    proposal_id: Optional[str] = Field(
        default=None,
        description=(
            "Remediation proposal this run judges; when supplied the verdict is "
            "ATTACHED to the proposal (gate_results, best effort — failure never "
            "changes the gate verdict, it is disclosed in the response)"
        ),
    )


class GateCritiqueRequest(BaseModel):
    """Body of ``POST /api/gates/critique`` (the dual-model critique, F7.7).

    Supply EXACTLY ONE source for the proposal under review:

    * ``proposal_id`` — the persisted draft is loaded from the store (404 when
      absent, 422 when it carries no drafted content yet); or
    * ``proposal`` — an inline drafted-proposal payload (title/summary/
      reasoning/expected_outcome/unified_diff/diff_files/blast_radius), for
      ad-hoc judgements that never touched the proposals table.
    """

    proposal_id: Optional[str] = Field(
        default=None,
        description="Persisted proposal to critique; its verdict is attached to gate_results (best effort)",
    )
    proposal: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Inline drafted-proposal payload (mutually exclusive with proposal_id)",
    )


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


def _confined_path(candidate: str, *, label: str) -> Path:
    """Resolve a caller-supplied path and prove it lives under an allowed root.

    Shared by the workspace and the state-file confinement so both are judged by
    ONE rule: a gate request may only ever point the engine at territory the
    deployment explicitly opened up.
    """
    try:
        resolved = Path(candidate).expanduser().resolve()
    except OSError as exc:
        raise HTTPException(status_code=422, detail=f"{label} is not resolvable: {exc}") from exc
    roots = _allowed_roots()
    if not roots:
        raise HTTPException(status_code=403, detail="no workspace roots configured (IACGENIE_GATE_WORKSPACE_ROOTS)")
    for root in roots:
        if resolved == root or root in resolved.parents:
            return resolved
    raise HTTPException(
        status_code=403,
        detail=(
            f"{label} escapes the allowed gate roots "
            f"({[str(r) for r in roots]}); set IACGENIE_GATE_WORKSPACE_ROOTS to extend"
        ),
    )


def _confine_workspace(workspace_path: str) -> Path:
    """Resolve + confine a caller-supplied workspace path to the allow-list."""
    return _confined_path(workspace_path, label="workspace_path")


def _confine_state_file(state_file: str) -> Path:
    """Confine a tfstate snapshot by its PARENT DIRECTORY (same roots as workspaces).

    A state file is credential-shaped — resource ids, endpoints and occasionally
    plaintext secrets — so it earns the same confinement as the code beside it
    rather than arriving as a free-form absolute path.
    """
    confined = _confined_path(state_file, label="state_file")
    if not confined.is_file():
        raise HTTPException(status_code=422, detail=f"state_file is not a readable file: {confined}")
    return confined


def _destroy_confirmation_state(submission: Optional[str]) -> Tuple[bool, bool]:
    """``(presented, valid)`` for a typed destroy confirmation.

    Trimmed but CASE-SENSITIVE: whitespace tolerance spares an accidental newline
    from ruining an otherwise deliberate act, while casing keeps the phrase from
    becoming a formality anyone can satisfy programmatically.
    """
    text = (submission or "").strip()
    if not text:
        return False, False
    return True, text == DESTROY_CONFIRMATION_PHRASE


def _is_admin(user: Dict[str, Any]) -> bool:
    """ADMIN-tier test on the JWT role claim (see :data:`ADMIN_ROLES`)."""
    return str((user or {}).get("role") or "").strip().lower() in ADMIN_ROLES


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


@router.post(
    "/run",
    dependencies=[Depends(require_ability("gate:run"))],
)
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


@router.post(
    "/g3",
    dependencies=[Depends(require_ability("gate:run"))],
)
async def run_semantic_gate(
    request: GateG3Request,
    user: Dict[str, Any] = Depends(verify_access_token),
) -> Dict[str, Any]:
    """Judge a workspace SEMANTICALLY: what would this change actually do? (F7.5).

    Authorisation happens BEFORE the expensive plan run — a malformed confirmation
    phrase answers 422 and a non-administrator presenting one answers 403, so
    neither burns runner compute. With no confirmation supplied the engine still
    runs and ANSWERS WITH THE HARD STOP (``verdict: fail`` + reason code
    ``g3_destroy_hard_stop``): the refusal is the response, and re-submitting the
    same request with the exact phrase turns it into a disclosed WARN.

    The response echoes WHICH inputs were supplied, never the confirmation text
    itself — an audit trail does not need a copy of the incantation.
    """
    workspace = _confine_workspace(request.workspace_path)
    presented, valid = _destroy_confirmation_state(request.destroy_confirmation)
    if presented and not valid:
        raise HTTPException(
            status_code=422,
            detail=f"destroy_confirmation does not match; type exactly: '{DESTROY_CONFIRMATION_PHRASE}'",
        )
    if presented and not _is_admin(user):
        raise HTTPException(
            status_code=403,
            detail="acknowledging resource destruction requires an administrator (admin/owner) role",
        )

    state_file = _confine_state_file(request.state_file) if request.state_file else None
    try:
        report = await asyncio.to_thread(
            run_g3,
            workspace,
            diff=request.diff,
            state_file=state_file,
            destroy_confirmed=valid,
        )
    except GateInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception:  # noqa: BLE001 - never leak a traceback into the proposal flow
        logger.exception("G3 semantic plan check failed on workspace %s", workspace)
        raise HTTPException(status_code=500, detail="gate execution failed; see controller logs") from None

    payload = serialise_reports([report])
    payload["classification"] = (report.meta or {}).get("classification")
    payload["requested"] = {
        "workspace_path": str(workspace),
        "diff_supplied": bool(request.diff and request.diff.strip()),
        "state_file_supplied": state_file is not None,
        "destroy_confirmation_supplied": presented,
        "destroy_confirmation_accepted": valid,
    }
    return payload


@router.post(
    "/g4",
    dependencies=[Depends(require_ability("gate:run"))],
)
async def run_sandbox_gate(
    request: GateG4Request,
    user: Dict[str, Any] = Depends(verify_access_token),
) -> Dict[str, Any]:
    """Apply a workspace in an ephemeral Floci sandbox, smoke it, tear it down (F7.6).

    The LAST deterministic gate and the only one that observes real behaviour:
    every created resource is probed back into existence against the emulator
    before the sandbox is destroyed (emptiness proved by re-probing). Requires
    ``IACGENIE_SIM_ENABLED`` and a reachable Floci endpoint; without them the
    gate answers an honest SKIP that names the missing provisioning.

    ``proposal_id`` attaches the verdict to a remediation proposal
    (``gate_results``); attachment problems are disclosed in ``attachment``
    and NEVER alter the gate verdict.
    """
    workspace = _confine_workspace(request.workspace_path)
    try:
        report = await run_g4(workspace, diff=request.diff, proposal_id=request.proposal_id)
    except GateInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception:  # noqa: BLE001 - never leak a traceback into the proposal flow
        logger.exception("G4 sandbox gate failed on workspace %s", workspace)
        raise HTTPException(status_code=500, detail="gate execution failed; see controller logs") from None

    payload = serialise_reports([report])
    payload["attachment"] = await attach_gate_report(report, proposal_id=request.proposal_id)
    payload["requested"] = {
        "workspace_path": str(workspace),
        "diff_supplied": bool(request.diff and request.diff.strip()),
        "proposal_id": (request.proposal_id or "").strip() or None,
    }
    return payload


@router.post(
    "/critique",
    dependencies=[Depends(require_ability("gate:run"))],
)
async def run_dual_model_critique(
    request: GateCritiqueRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
) -> Dict[str, Any]:
    """Adversarial second pass over a drafted proposal (F7.7).

    The SAME local endpoint as the drafting agent answers under a critic
    persona — "what could go wrong?" — and the judgement is folded into the
    house verdict ladder (worst of declared risk level and recommendation).
    Model-side faults never raise: they come back as an honest ERROR verdict
    (inconclusive, fail-closed), because a critique that cannot run must not
    masquerade as a clean bill of health.

    Source rules: exactly ONE of ``proposal_id`` / ``proposal``. With
    ``proposal_id`` the persisted draft is loaded (404 when missing, 422 when
    it has no drafted content) and the verdict is ATTACHED to the proposal
    (``gate_results``, best effort — attachment problems are disclosed in
    ``attachment`` and never alter the verdict).
    """
    proposal_id = str(request.proposal_id or "").strip() or None
    inline = request.proposal
    if proposal_id and inline is not None:
        raise HTTPException(
            status_code=422,
            detail="supply EITHER 'proposal_id' OR an inline 'proposal', not both — the critic must judge one known artefact",
        )
    if not proposal_id and inline is None:
        raise HTTPException(
            status_code=422,
            detail="'proposal_id' or an inline 'proposal' is required — there is nothing to critique",
            # Structured code, not prose to regex: every consumer of this API
            # parses codes (house rule from routers.remediation).
        )

    if proposal_id:
        payload = await load_proposal_payload(proposal_id)
        if payload is None:
            raise HTTPException(status_code=404, detail=f"No remediation proposal with id '{proposal_id}'.")
        if not proposal_has_draft_content(payload):
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Proposal '{proposal_id}' carries no drafted content yet — "
                    "drafting (F7.3) must succeed before a critique means anything."
                ),
            )
    else:
        payload = normalize_inline_proposal(inline or {})
        if not proposal_has_draft_content(payload):
            raise HTTPException(
                status_code=422,
                detail="inline proposal carries no drafted content (need title/summary/reasoning and/or a diff)",
            )

    try:
        # proposal_id travels INSIDE the payload (loader/inline normaliser put
        # it there); run_critique itself stays DB-free.
        report = await run_critique(payload)
    except CritiqueInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception:  # noqa: BLE001 - never leak a traceback into the proposal flow
        logger.exception("dual-model critique failed for proposal %s", proposal_id or "<inline>")
        raise HTTPException(status_code=500, detail="critique execution failed; see controller logs") from None

    out = serialise_reports([report])
    out["attachment"] = await attach_gate_report(report, proposal_id=proposal_id)
    out["requested"] = {
        "proposal_id": proposal_id,
        "inline_proposal_supplied": inline is not None,
        "source": "persisted" if proposal_id else "inline",
    }
    return out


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