# SPDX-License-Identifier: MPL-2.0
"""G4 — Sandbox apply + smoke + auto-teardown (EVOLUTION-PLAN F7.6, design §4-G4).

G1 asks "does this compile?", G2 "is this allowed?", G3 "what would this change
do?". G4 is the LAST deterministic gate and the only one that OBSERVES REAL
BEHAVIOUR: the candidate workspace is applied against the Floci emulator in an
EPHEMERAL sandbox, every created resource is probed back into existence (the
smoke test), the evidence is archived, and the sandbox is torn down again —
automatically, with emptiness PROVED by re-probing.

It is built entirely on services that already exist (the design insists on
reuse, not reinvention):

* :mod:`services.sim_profiles`   — decides WHETHER a simulated apply is honest
  (``transform`` profile rewrites provider blocks to Floci and comments out
  resources Floci cannot emulate; ``plan-only`` refuses apply theatre);
* :mod:`services.sim_templates`  — session naming/attribution conventions for
  the sandbox (the ``iacgenie-`` brand keeps emulator objects attributable);
* :mod:`services.sim_lifecycle`  — verification probes, evidence archiving
  (MinIO + sha256), claim-guarded idempotent destruction and the emptiness
  proof;
* :class:`services.tofu_runner.TofuRunner` — the same executor the product
  apply path uses (init → validate → apply → destroy stages).

THE HONESTY CONTRACT
--------------------
* **Simulation off ⇒ SKIP, never PASS.** G4 exists only under
  ``IACGENIE_SIM_ENABLED``; a deployment without the emulator gets an honest
  skip that names the missing provisioning, not a silent green.
* **Unemulatable stacks are not applied.** When the transform profile would
  comment out EVERYTHING (``plan-only``), applying would prove nothing — the
  gate SKIPs and says so.
* **Transformed configs must validate before apply** (the same honesty gate
  ``routers/tofu.py`` enforces): a rewrite that breaks the stack is a FAIL.
* **Smoke means a real probe answered.** A resource counts as verified only
  when a boto3 probe against Floci said so; a failed probe is a miss, never an
  inference.
* **Teardown is disclosed, not hidden.** Success reports the proved emptiness;
  a failed teardown KEEP the sandbox (forensics + retention GC still armed)
  and demotes the gate to WARN with the surviving path named.
* **Auto-cleanup on success.** Once destruction is proved, the sandbox
  directory is removed — the evidence lives in MinIO (best effort), not on
  disk forever.
* **Crashes are ERROR, not PASS** — identical doctrine to G1/G2/G3.

ASYNC CORE, SYNC FACADE
-----------------------
The apply/teardown lifecycle is inherently async (``TofuRunner`` and
``sim_lifecycle`` speak asyncio), unlike the sync-pure G1-G3 engines. This
module therefore exposes :func:`run_g4` (coroutine — the FastAPI router awaits
it directly) and :func:`run_g4_sync` (``asyncio.run`` wrapper for Celery and
other sync callers). Both share ONE implementation.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from .gate_runner import GateInputError, _timeout, runner_images
from .launcher import ToolLauncher, ToolMissing
from .models import CheckResult, GateReport, Reason, Verdict, utc_now_iso
from .semantic_g3 import _apply_patch, _clone_into, _has_tofu_artefacts

logger = logging.getLogger(__name__)

#: Gate identity stamped on every structure this module emits.
GATE = "g4"

#: Prefix of the throwaway sandbox directory (recognisable in listings + ``ps``).
SANDBOX_PREFIX = "g4-"

#: Wall-clock ceilings per tofu stage (seconds); env-tunable like the other gates.
INIT_TIMEOUT_S = 600.0
VALIDATE_TIMEOUT_S = 600.0
APPLY_TIMEOUT_S = 900.0
PATCH_TIMEOUT_S = 120.0

# ---------------------------------------------------------------------------
# Stable reason codes (machine identifiers the UI / F7.13 queries by)
# ---------------------------------------------------------------------------

CODE_NO_ARTEFACTS = "g4_no_tofu_artefacts"
CODE_SIM_DISABLED = "g4_sim_disabled"
CODE_PROFILE_PLAN_ONLY = "g4_profile_plan_only"
CODE_PATCH_FAILED = "g4_patch_failed"
CODE_PREPARED = "g4_sandbox_prepared"
CODE_INIT_FAILED = "g4_init_failed"
CODE_INIT_ENVIRONMENTAL = "g4_init_environmental"
CODE_TRANSFORM_INVALID = "g4_transform_invalid"
CODE_TRANSFORMED = "g4_transformed"
CODE_APPLIED = "g4_applied"
CODE_APPLY_FAILED = "g4_apply_failed"
CODE_APPLY_ENVIRONMENTAL = "g4_apply_environmental"
CODE_SMOKE_ALL_FOUND = "g4_smoke_all_found"
CODE_SMOKE_MISSING = "g4_smoke_missing_resources"
CODE_SMOKE_NO_PROBABLE = "***"
CODE_SMOKE_UPSTREAM = "g4_smoke_skipped_upstream"
CODE_SMOKE_ERROR = "g4_smoke_error"
CODE_TEARDOWN_VERIFIED = "g4_teardown_verified"
CODE_TEARDOWN_RESIDUAL = "g4_teardown_residual"
CODE_TEARDOWN_FAILED = "g4_teardown_failed"
CODE_TEARDOWN_NOT_NEEDED = "g4_teardown_not_needed"
CODE_INTERNAL = "g4_internal_error"

#: Names of the per-phase checks recorded inside the report.
CHECK_PREPARE = "sandbox_prepare"
CHECK_INIT = "tofu_init"
CHECK_VALIDATE = "tofu_validate"
CHECK_APPLY = "tofu_apply"
CHECK_SMOKE = "smoke_verify"
CHECK_TEARDOWN = "sandbox_teardown"

#: How many missing/verified addresses are named before truncating.
MAX_NAMED_ADDRESSES = 20

#: Sentinel meaning "resolve the production collaborators lazily" (mirrors
#: ``sim_lifecycle._AUTO``; spelled locally so this module stays decoupled).
_AUTO = "AUTO"


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _elapsed_ms(begin: float) -> int:
    return int((time.monotonic() - begin) * 1000)


def _new_session_id() -> str:
    """Unique, filesystem- and DNS-safe sandbox session id (``g4-<stamp>-<rand>``)."""
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
    return f"{SANDBOX_PREFIX}{stamp}-{uuid.uuid4().hex[:8]}"


def _stage_fields(result: Any) -> Dict[str, Any]:
    """Normalize a ``StageResult`` (or stand-in/dict) into the fields we persist."""

    def _pick(name: str, default: Any) -> Any:
        value = getattr(result, name, None)
        if value is None and isinstance(result, dict):
            value = result.get(name)
        return default if value is None else value

    return {
        "ok": bool(_pick("ok", False)),
        "exit_code": _pick("exit_code", None),
        "duration_ms": _pick("duration_ms", None),
        "stdout_tail": str(_pick("stdout_tail", "") or ""),
        "stderr_tail": str(_pick("stderr_tail", "") or ""),
    }


def _merge_tail(fields: Dict[str, Any]) -> str:
    return "\n".join(part for part in (fields["stdout_tail"], fields["stderr_tail"]) if part)


def _named(addresses: Sequence[str]) -> str:
    """Render up to :data:`MAX_NAMED_ADDRESSES` addresses, then admit the rest."""
    named = ", ".join(addresses[:MAX_NAMED_ADDRESSES])
    remainder = len(addresses) - min(len(addresses), MAX_NAMED_ADDRESSES)
    if remainder > 0:
        named = f"{named} ...and {remainder} more" if named else f"...and {remainder} more"
    return named


def _allow_local_default() -> bool:
    """Host-binary fallback policy (shared knob with G1-G3)."""
    return os.getenv("IACGENIE_GATES_ALLOW_LOCAL", "1").strip().lower() not in {"0", "false", "no"}


def _make_runner() -> Any:
    """Production :class:`~services.tofu_runner.TofuRunner` (lazy: tests inject their own)."""
    from services.tofu_runner import TofuRunner  # lazy: keeps this module import-cheap

    return TofuRunner()


# ---------------------------------------------------------------------------
# Smoke verdict folding (pure — unit-tested against captured checklists)
# ---------------------------------------------------------------------------


def fold_smoke(checklist: Optional[Dict[str, Any]], *, verify_error: Optional[str] = None) -> tuple:
    """Map a verification checklist onto ``(verdict, reason)`` — the smoke test.

    ``verify_error`` set means the probe pass itself broke: that is ERROR
    (inconclusive), never a silent pass. Otherwise: every probeable resource
    FOUND ⇒ PASS; any MISS ⇒ FAIL naming the misses; nothing probeable ⇒ WARN
    (apply succeeded but the stack has no independently-identified resource a
    probe could confirm — disclosed, not celebrated).
    """
    if verify_error:
        return Verdict.ERROR, Reason(
            code=CODE_SMOKE_ERROR,
            message="Smoke verification could not run — the sandbox apply is UNCONFIRMED",
            detail=str(verify_error)[-800:] or None,
        )
    checklist = checklist if isinstance(checklist, dict) else {}
    items = checklist.get("items") if isinstance(checklist.get("items"), list) else []
    probeable = [item for item in items if isinstance(item, dict) and item.get("found") is not None]
    if not probeable:
        return Verdict.WARN, Reason(
            CODE_SMOKE_NO_PROBABLE,
            "Apply succeeded but no resource has an independently probeable identity — smoke evidence is limited to the apply itself",
        )
    missing = [
        str(item.get("resource"))
        for item in probeable
        if item.get("found") is not True and item.get("resource")
    ]
    if missing:
        return Verdict.FAIL, Reason(
            code=CODE_SMOKE_MISSING,
            message=(
                f"Applied sandbox does NOT hold every resource: {len(missing)} of "
                f"{len(probeable)} probe(s) came back empty: {_named(missing)}"
            ),
            detail="Each miss is a real probe answer from the emulator — the apply claimed successes the sandbox cannot show.",
        )
    found = sum(1 for item in probeable if item.get("found") is True)
    return Verdict.PASS, Reason(
        code=CODE_SMOKE_ALL_FOUND,
        message=f"All {found} probeable resource(s) verified present in the sandbox by live emulator probes",
    )


def fold_teardown(descriptor: Optional[Dict[str, Any]], *, ws_dir: Path) -> tuple:
    """Map a destroy descriptor onto ``(verdict, reason)`` — the auto-teardown check.

    Success is proved EMPTINESS (``absence.all_gone``), not merely exit code 0:
    a destroy that left resources behind is a disclosed WARN. A failed teardown
    keeps the sandbox for forensics (and the retention GC still arms against
    it) and names the surviving path.
    """
    if not isinstance(descriptor, dict):
        return Verdict.WARN, Reason(
            code=CODE_TEARDOWN_FAILED,
            message=f"Sandbox teardown produced no descriptor — workspace retained at {ws_dir}",
        )
    if descriptor.get("already_destroyed") is True:
        return Verdict.PASS, Reason(
            code=CODE_TEARDOWN_VERIFIED,
            message="Sandbox was already destroyed by an earlier teardown pass",
        )
    absence = descriptor.get("absence") if isinstance(descriptor.get("absence"), dict) else {}
    if descriptor.get("ok") is True and absence.get("all_gone") is True:
        destroyed = descriptor.get("resources_destroyed")
        return Verdict.PASS, Reason(
            code=CODE_TEARDOWN_VERIFIED,
            message="Sandbox destroyed and emptiness PROVED by re-probing every former resource",
            detail=f"Emptiness proved by re-probing ({destroyed if destroyed is not None else '?'} resource(s) destroyed).",
        )
    if descriptor.get("ok") is True:
        remaining = absence.get("remaining_count")
        return Verdict.WARN, Reason(
            code=CODE_TEARDOWN_RESIDUAL,
            message=(
                f"Tofu destroy reported success but {remaining if remaining is not None else '?'} resource(s) STILL answer probes"
                if remaining
                else "Tofu destroy reported success but the emptiness proof is incomplete"
            ),
            detail=f"Sandbox retained at {ws_dir} for inspection.",
        )
    return Verdict.WARN, Reason(
        code=CODE_TEARDOWN_FAILED,
        message="Automatic teardown FAILED — sandbox retained for forensics (retention GC remains armed)",
        detail=f"Surviving workspace: {ws_dir}. Re-drive manually via the sim-destroy API.",
    )


# ---------------------------------------------------------------------------
# Report builders
# ---------------------------------------------------------------------------


def _single_skip(check: str, tool: str, reason: Reason, started: str, began: float, meta: Dict[str, Any]) -> GateReport:
    return GateReport(
        gate=GATE,
        verdict=Verdict.SKIP,
        checks=[CheckResult(gate=GATE, check=check, tool=tool, verdict=Verdict.SKIP, reasons=[reason])],
        started_at=started,
        finished_at=utc_now_iso(),
        meta={"durations_ms": {"total": _elapsed_ms(began)}, **meta},
    )


def _internal_error(exc: BaseException, started: str, began: float, meta: Dict[str, Any]) -> GateReport:
    logger.exception("G4 sandbox gate failed unexpectedly")
    return GateReport(
        gate=GATE,
        verdict=Verdict.ERROR,
        checks=[
            CheckResult(
                gate=GATE,
                check="g4",
                tool="(engine)",
                verdict=Verdict.ERROR,
                reasons=[
                    Reason(
                        code=CODE_INTERNAL,
                        message=f"G4 aborted unexpectedly ({type(exc).__name__}) — the sandbox apply proved nothing",
                        detail=str(exc)[-400:] or None,
                    )
                ],
            )
        ],
        started_at=started,
        finished_at=utc_now_iso(),
        meta={"durations_ms": {"total": _elapsed_ms(began)}, **meta},
    )


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------


async def run_g4(
    workspace_path: str | Path,
    *,
    diff: Optional[str] = None,
    proposal_id: Optional[str] = None,
    runner: Any = None,
    endpoint: Optional[str] = None,
    probers: Optional[Dict[str, Callable[[str], bool]]] = None,
    persister: Any = _AUTO,
    repo: Any = _AUTO,
    allow_local: Optional[bool] = None,
) -> GateReport:
    """Apply a candidate workspace in an ephemeral Floci sandbox, smoke it, tear it down.

    Parameters
    ----------
    workspace_path:
        Candidate IaC tree (the files a remediation proposal would apply).
        Read-only to the engine: everything happens inside a throwaway sandbox.
    diff:
        Unified diff of the proposal; applied inside the sandbox BEFORE the
        transform/apply phases, so the verdict judges the PROPOSED code.
    proposal_id:
        Soft reference recorded in the report meta; persistence of the gate
        result onto the proposal is :mod:`services.gates.result_store`'s job
        (see :func:`run_g4_with_attachment`).
    runner:
        Injected executor (tests); ``None`` ⇒ production :class:`TofuRunner`.
    endpoint:
        Floci endpoint; ``None`` ⇒ :func:`services.sim_profiles.default_endpoint`.
    probers:
        Injected smoke-probe callables (tests); ``None`` ⇒ real boto3 probes.
    persister / repo:
        Evidence-archive collaborators forwarded to
        :func:`services.sim_lifecycle.record_apply_lifecycle`
        (``"AUTO"`` ⇒ resolve lazily; ``None`` ⇒ archival disabled).
    allow_local:
        Host-binary fallback for the patch phase (default:
        ``$IACGENIE_GATES_ALLOW_LOCAL``, else True).

    Raises :class:`~services.gates.gate_runner.GateInputError` for an unusable
    workspace; every other surprise becomes an ERROR report.
    """
    started = utc_now_iso()
    began = time.monotonic()
    workspace = Path(workspace_path).expanduser()
    if not workspace.exists():
        raise GateInputError(f"workspace path does not exist: {workspace}")
    if not workspace.is_dir():
        raise GateInputError(f"workspace path is not a directory: {workspace}")
    workspace = workspace.resolve()
    if allow_local is None:
        allow_local = _allow_local_default()

    from services import sim_lifecycle, sim_profiles  # lazy: stdlib-only, but keep imports local

    meta_base: Dict[str, Any] = {"workspace": str(workspace), "proposal_id": proposal_id}

    # 1) Nothing to judge? (same admission rule as G3)
    if not _has_tofu_artefacts(workspace):
        return _single_skip(
            CHECK_PREPARE,
            "(detector)",
            Reason(
                code=CODE_NO_ARTEFACTS,
                message="No Terraform/OpenTofu artefacts (*.tf) in the workspace — G4 had nothing to apply",
            ),
            started,
            began,
            meta_base,
        )

    # 2) The sandbox simulator is administrative: off ⇒ honest SKIP, never PASS.
    if not sim_profiles.sim_enabled():
        return _single_skip(
            CHECK_PREPARE,
            "(sim)",
            Reason(
                code=CODE_SIM_DISABLED,
                message=(
                    "Simulated apply is DISABLED (set IACGENIE_SIM_ENABLED=true and provide a "
                    "Floci endpoint) — G4 cannot observe behaviour without the emulator"
                ),
            ),
            started,
            began,
            meta_base,
        )

    try:
        return await _sandbox_cycle(
            workspace,
            diff=diff,
            proposal_id=proposal_id,
            runner=runner,
            endpoint=endpoint,
            probers=probers,
            persister=persister,
            repo=repo,
            allow_local=bool(allow_local),
            started=started,
            began=began,
            meta_base=meta_base,
            sim_lifecycle=sim_lifecycle,
            sim_profiles=sim_profiles,
        )
    except GateInputError:
        raise
    except Exception as exc:  # noqa: BLE001 - a crashed gate must never read as cleared
        return _internal_error(exc, started, began, meta_base)


async def _sandbox_cycle(
    workspace: Path,
    *,
    diff: Optional[str],
    proposal_id: Optional[str],
    runner: Any,
    endpoint: Optional[str],
    probers: Optional[Dict[str, Callable[[str], bool]]],
    persister: Any,
    repo: Any,
    allow_local: bool,
    started: str,
    began: float,
    meta_base: Dict[str, Any],
    sim_lifecycle: Any,
    sim_profiles: Any,
) -> GateReport:
    """Clone → (patch) → profile → (transform+validate) → init → apply → smoke → teardown."""
    ep = str(endpoint or "").strip() or sim_profiles.default_endpoint()
    executor = runner if runner is not None else _make_runner()
    session_id = _new_session_id()
    ws_dir = Path(executor.workspace_root) / session_id
    phases: Dict[str, int] = {}
    checks: List[CheckResult] = []
    meta: Dict[str, Any] = {
        **meta_base,
        "session_id": session_id,
        "sandbox_dir": str(ws_dir),
        "endpoint": ep,
        "profile": None,
        "durations_ms": {},
    }

    def finish(verdict: Verdict) -> GateReport:
        meta["durations_ms"] = {**phases, "total": _elapsed_ms(began)}
        return GateReport(
            gate=GATE,
            verdict=verdict,
            checks=checks,
            started_at=started,
            finished_at=utc_now_iso(),
            meta=dict(meta),
        )

    def add(check: str, tool: str, verdict: Verdict, reasons: List[Reason], **extra: Any) -> None:
        checks.append(
            CheckResult(
                gate=GATE,
                check=check,
                tool=tool,
                verdict=verdict,
                reasons=reasons,
                exit_code=extra.pop("exit_code", None),
                duration_ms=extra.pop("duration_ms", 0),
                output_tail=extra.pop("output_tail", ""),
                meta=extra,
            )
        )

    # -- Phase 1: prepare the sandbox (clone + optional patch + profile) -----
    phase_begin = time.monotonic()
    ws_dir.mkdir(parents=True, exist_ok=True)
    _clone_into(workspace, ws_dir)
    patch_info: Dict[str, Any] = {"applied": False, "mechanism": None}
    if diff and diff.strip():
        launcher = ToolLauncher(ws_dir, allow_local=allow_local)
        mechanism, failure = _apply_patch(
            launcher,
            image=runner_images()["base"],
            diff=diff,
        )
        patch_info["mechanism"] = mechanism
        if mechanism is None:
            phases[CHECK_PREPARE] = _elapsed_ms(phase_begin)
            add(
                CHECK_PREPARE,
                "(filesystem)",
                Verdict.FAIL,
                [
                    Reason(
                        code=CODE_PATCH_FAILED,
                        message="The proposed diff could not be applied in the sandbox — G4 is inconclusive",
                        detail=failure[-800:] or None,
                    )
                ],
                patch=dict(patch_info),
            )
            # Nothing was ever applied: remove the unfinished sandbox outright.
            shutil.rmtree(ws_dir, ignore_errors=True)
            meta["sandbox_removed"] = True
            meta["sandbox_dir"] = None
            return finish(Verdict.FAIL)
        patch_info["applied"] = True
    phases[CHECK_PREPARE] = _elapsed_ms(phase_begin)

    analysis = sim_profiles.analyze_stack(str(ws_dir))
    policy = sim_profiles.SimPolicy(
        sim_target="floci",
        sim_profile_id=None,
        sim_enabled=True,  # the master switch was already checked in run_g4
        floci_endpoint=ep,
    )
    profile = sim_profiles.decide_profile(policy, analysis)
    meta["profile"] = profile.id
    refusal = sim_profiles.apply_guard(policy, profile)
    if refusal:
        # Reached mainly by the plan-only downgrade: a stack Floci cannot
        # emulate AT ALL would be applied as theatre — refuse honestly.
        add(
            CHECK_PREPARE,
            "(sim)",
            Verdict.SKIP,
            [
                Reason(
                    code=CODE_PROFILE_PLAN_ONLY,
                    message=f"Simulated apply refused by the honesty guard: {refusal}",
                    detail=(
                        f"Analysis: {len(analysis.kept)} emulatable resource(s) kept, "
                        f"{len(analysis.skipped)} skipped. G4 would prove nothing by applying."
                    ),
                )
            ],
            analysis={
                "kept": len(analysis.kept),
                "skipped": len(analysis.skipped),
            },
        )
        shutil.rmtree(ws_dir, ignore_errors=True)
        meta["sandbox_dir"] = None
        meta["sandbox_removed"] = True
        return finish(Verdict.SKIP)

    add(
        CHECK_PREPARE,
        "(filesystem)",
        Verdict.PASS,
        [
            Reason(
                code=CODE_PREPARED,
                message=(
                    f"Sandbox prepared for session {session_id} (profile '{profile.id}'): "
                    f"{len(analysis.kept)} emulatable resource(s), {len(analysis.skipped)} outside Floci coverage"
                ),
            )
        ],
        patch=dict(patch_info),
        analysis={"kept": len(analysis.kept), "skipped": len(analysis.skipped)},
    )

    # -- Phase 2: transform (only under the transform profile) ---------------
    transform_summary: Optional[Dict[str, Any]] = None
    if profile.transform:
        report = sim_profiles.transform_stack(str(ws_dir), ep)
        transform_summary = {
            "kept": len(report.get("resources_kept") or []),
            "skipped": len(report.get("resources_skipped") or []),
        }
        meta["transform"] = transform_summary

    # -- Phase 3: init (+ validate when the config was rewritten) -----------
    phase_begin = time.monotonic()
    try:
        init = _stage_fields(await executor.run(session_id, "init", attempt=1, timeout=_timeout("GATE_TIMEOUT_G4_INIT_S", INIT_TIMEOUT_S)))
    except Exception as exc:  # noqa: BLE001 - spawn failures are environmental
        phases[CHECK_INIT] = _elapsed_ms(phase_begin)
        add(CHECK_INIT, "tofu", Verdict.ERROR, [
            Reason(code=CODE_INIT_ENVIRONMENTAL, message=f"tofu init could not run — G4 is INCONCLUSIVE: {exc}"),
        ])
        return await _finish_after_apply_blocked(finish, add, phases, meta, checks, executor, session_id, ws_dir, ep, probers, persister, repo, sim_lifecycle)
    phases[CHECK_INIT] = _elapsed_ms(phase_begin)
    if not init["ok"]:
        add(CHECK_INIT, "tofu", Verdict.FAIL, [
            Reason(
                code=CODE_INIT_FAILED,
                message="tofu init failed in the sandbox — the stack cannot even be prepared for apply",
                detail=_merge_tail(init)[-800:] or None,
            ),
        ], exit_code=init["exit_code"], output_tail=_merge_tail(init)[-2000:])
        return await _finish_after_apply_blocked(finish, add, phases, meta, checks, executor, session_id, ws_dir, ep, probers, persister, repo, sim_lifecycle)
    add(CHECK_INIT, "tofu", Verdict.PASS, [Reason(code="g4_init_ok", message="tofu init succeeded in the sandbox")],
        exit_code=init["exit_code"], duration_ms=phases[CHECK_INIT])

    if profile.transform:
        phase_begin = time.monotonic()
        try:
            validated = _stage_fields(await executor.run(session_id, "validate", attempt=1, timeout=_timeout("GATE_TIMEOUT_G4_VALIDATE_S", VALIDATE_TIMEOUT_S)))
        except Exception as exc:  # noqa: BLE001
            phases[CHECK_VALIDATE] = _elapsed_ms(phase_begin)
            add(CHECK_VALIDATE, "tofu", Verdict.ERROR, [
                Reason(code=CODE_TRANSFORM_INVALID, message=f"Validation of the transformed stack could not run: {exc}"),
            ])
            return await _finish_after_apply_blocked(finish, add, phases, meta, checks, executor, session_id, ws_dir, ep, probers, persister, repo, sim_lifecycle)
        phases[CHECK_VALIDATE] = _elapsed_ms(phase_begin)
        if not validated["ok"]:
            add(CHECK_VALIDATE, "tofu", Verdict.FAIL, [
                Reason(
                    code=CODE_TRANSFORM_INVALID,
                    message="The transformed stack does NOT validate — the honesty gate refuses to apply a rewrite it cannot prove sound",
                    detail=_merge_tail(validated)[-800:] or None,
                ),
            ], exit_code=validated["exit_code"], output_tail=_merge_tail(validated)[-2000:], transform=dict(transform_summary or {}))
            return await _finish_after_apply_blocked(finish, add, phases, meta, checks, executor, session_id, ws_dir, ep, probers, persister, repo, sim_lifecycle)
        add(CHECK_VALIDATE, "tofu", Verdict.PASS, [
            Reason(code=CODE_TRANSFORMED, message=f"Transformed stack validates ({transform_summary['kept']} kept / {transform_summary['skipped']} skipped)")
        ], exit_code=validated["exit_code"], duration_ms=phases[CHECK_VALIDATE], transform=dict(transform_summary or {}))

    # -- Phase 4: apply ------------------------------------------------------
    phase_begin = time.monotonic()
    apply_error: Optional[str] = None
    apply_fields: Optional[Dict[str, Any]] = None
    try:
        apply_fields = _stage_fields(await executor.run(session_id, "apply", attempt=1, timeout=_timeout("GATE_TIMEOUT_G4_APPLY_S", APPLY_TIMEOUT_S)))
    except Exception as exc:  # noqa: BLE001 - runner explosion is environmental
        apply_error = str(exc)
    phases[CHECK_APPLY] = _elapsed_ms(phase_begin)

    if apply_error is not None:
        add(CHECK_APPLY, "tofu", Verdict.ERROR, [
            Reason(code=CODE_APPLY_ENVIRONMENTAL, message=f"tofu apply could not run — G4 is INCONCLUSIVE: {apply_error}"),
        ])
        return await _finish_after_apply_blocked(finish, add, phases, meta, checks, executor, session_id, ws_dir, ep, probers, persister, repo, sim_lifecycle, attempt_destroy=True)
    if not apply_fields["ok"]:
        add(CHECK_APPLY, "tofu", Verdict.FAIL, [
            Reason(
                code=CODE_APPLY_FAILED,
                message="tofu apply FAILED in the sandbox — the proposal does not deploy cleanly",
                detail=_merge_tail(apply_fields)[-800:] or None,
            ),
        ], exit_code=apply_fields["exit_code"], output_tail=_merge_tail(apply_fields)[-2000:])
        return await _finish_after_apply_blocked(finish, add, phases, meta, checks, executor, session_id, ws_dir, ep, probers, persister, repo, sim_lifecycle, attempt_destroy=True)
    add(CHECK_APPLY, "tofu", Verdict.PASS, [
        Reason(code=CODE_APPLIED, message="tofu apply succeeded in the sandbox against the Floci emulator"),
    ], exit_code=apply_fields["exit_code"], duration_ms=phases[CHECK_APPLY], output_tail=_merge_tail(apply_fields)[-2000:])

    # -- Phase 5: smoke (real probes) + evidence archive ---------------------
    checklist: Optional[Dict[str, Any]] = None
    verify_error: Optional[str] = None
    phase_begin = time.monotonic()
    try:
        checklist = sim_lifecycle.verify_checklist(str(ws_dir), ep, probers=probers)
    except Exception as exc:  # noqa: BLE001 - a broken probe pass is inconclusive, not clean
        verify_error = str(exc)
    phases[CHECK_SMOKE] = _elapsed_ms(phase_begin)
    smoke_verdict, smoke_reason = fold_smoke(checklist, verify_error=verify_error)
    add(CHECK_SMOKE, "floci-probes", smoke_verdict, [smoke_reason],
        duration_ms=phases[CHECK_SMOKE],
        smoke={"total": (checklist or {}).get("total"), "found_count": (checklist or {}).get("found_count"),
               "all_found": (checklist or {}).get("all_found")} if checklist else {})

    # Evidence archival (best effort; never sinks the gate). Only meaningful
    # after a successful apply — there is nothing retained to archive otherwise.
    try:
        state = await sim_lifecycle.record_apply_lifecycle(
            session_id,
            str(ws_dir),
            None,
            {"stdout_tail": (apply_fields or {}).get("stdout_tail", "")},
            endpoint=ep,
            persister=persister,
            repo=repo,
            checklist=checklist if checklist is not None else None,
        )
        meta["evidence"] = {
            "artifacts": len((state or {}).get("artifacts") or []),
            "destroy_due_at": (state or {}).get("destroy_due_at"),
        }
    except Exception as exc:  # noqa: BLE001 - archival is best effort by definition
        logger.warning("G4: evidence archival degraded for %s: %s", session_id, exc)
        meta["evidence"] = {"error": str(exc)[:400]}

    return await _teardown_phase(finish, add, phases, meta, checks, executor, session_id, ws_dir, ep, persister, repo, sim_lifecycle, apply_ok=True, apply_fields=apply_fields, checklist=checklist, verify_error=verify_error, probers=probers)


async def _finish_after_apply_blocked(
    finish: Any,
    add: Any,
    phases: Dict[str, int],
    meta: Dict[str, Any],
    checks: List[CheckResult],
    executor: Any,
    session_id: str,
    ws_dir: Path,
    ep: str,
    probers: Optional[Dict[str, Callable[[str], bool]]],
    persister: Any,
    repo: Any,
    sim_lifecycle: Any,
    attempt_destroy: bool = False,
) -> GateReport:
    """An apply never succeeded: disclose the skipped smoke, then clean up.

    ``attempt_destroy=False`` (pre-apply phase failure): nothing reached the
    emulator, so removal IS the teardown. ``True`` (apply ran and failed): a
    PARTIAL apply may have left real resources behind, so the claim-guarded
    destroy cycle still runs.
    """
    add("smoke_verify", "floci-probes", Verdict.SKIP, [
        Reason(code=CODE_SMOKE_UPSTREAM, message="Smoke verification skipped — an earlier phase prevented a successful apply"),
    ])
    return await _teardown_phase(finish, add, phases, meta, checks, executor, session_id, ws_dir, ep, persister, repo, sim_lifecycle, apply_ok=False, apply_fields=None, checklist=None, verify_error=None, probers=probers, attempt_destroy=attempt_destroy)


async def _teardown_phase(
    finish: Any,
    add: Any,
    phases: Dict[str, int],
    meta: Dict[str, Any],
    checks: List[CheckResult],
    executor: Any,
    session_id: str,
    ws_dir: Path,
    ep: str,
    persister: Any,
    repo: Any,
    sim_lifecycle: Any,
    *,
    apply_ok: bool,
    apply_fields: Optional[Dict[str, Any]],
    checklist: Optional[Dict[str, Any]],
    verify_error: Optional[str],
    probers: Optional[Dict[str, Callable[[str], bool]]],
    attempt_destroy: bool = True,
) -> GateReport:
    """Phase 6: claim-guarded destroy + emptiness proof + cleanup-on-success."""
    from .gate_runner import _fold

    if not attempt_destroy:
        # Pre-apply phases failed: NOTHING reached the emulator, so there is
        # nothing to destroy — removing the directory IS the complete teardown.
        phases[CHECK_TEARDOWN] = 0
        add(CHECK_TEARDOWN, "tofu", Verdict.SKIP, [
            Reason(
                code=CODE_TEARDOWN_NOT_NEEDED,
                message="No apply ever ran — the sandbox directory was removed without a destroy cycle",
            )
        ])
        shutil.rmtree(ws_dir, ignore_errors=True)
        meta["teardown"] = {"attempted": False}
        meta["sandbox_removed"] = True
        return finish(_fold(checks, empty_verdict=Verdict.ERROR))

    phase_begin = time.monotonic()
    descriptor: Optional[Dict[str, Any]] = None
    teardown_error: Optional[str] = None
    try:
        descriptor = await sim_lifecycle.run_destroy_lifecycle(
            session_id,
            executor,
            str(ws_dir),
            endpoint=ep,
            reason="g4-sandbox-complete",
            persister=persister,
            repo=repo,
        )
    except Exception as exc:  # noqa: BLE001 - teardown reporting must not explode
        teardown_error = str(exc)
    phases[CHECK_TEARDOWN] = _elapsed_ms(phase_begin)

    if teardown_error is not None:
        verdict, reason = Verdict.WARN, Reason(
            code=CODE_TEARDOWN_FAILED,
            message=f"Automatic teardown raised — sandbox retained at {ws_dir}: {teardown_error}",
        )
    else:
        verdict, reason = fold_teardown(descriptor, ws_dir=ws_dir)
    add(CHECK_TEARDOWN, "tofu", verdict, [reason], duration_ms=phases[CHECK_TEARDOWN])
    meta["teardown"] = {
        "ok": bool(isinstance(descriptor, dict) and descriptor.get("ok")),
        "already_destroyed": bool(isinstance(descriptor, dict) and descriptor.get("already_destroyed")),
        "resources_destroyed": (descriptor or {}).get("resources_destroyed") if isinstance(descriptor, dict) else None,
        "all_gone": bool(isinstance(descriptor, dict) and isinstance(descriptor.get("absence"), dict) and descriptor["absence"].get("all_gone")),
        "error": teardown_error,
    }

    # Auto-cleanup: a PROVED-empty sandbox is removed (evidence lives in MinIO);
    # anything less is KEPT for forensics and named in the reason above.
    if verdict is Verdict.PASS:
        shutil.rmtree(ws_dir, ignore_errors=True)
        meta["sandbox_removed"] = True
    else:
        meta["sandbox_removed"] = False

    return finish(_fold(checks, empty_verdict=Verdict.ERROR))


# ---------------------------------------------------------------------------
# Sync facades
# ---------------------------------------------------------------------------


def run_g4_sync(workspace_path: str | Path, **kwargs: Any) -> GateReport:
    """Blocking facade for Celery/sync callers (spins its own event loop)."""
    return asyncio.run(run_g4(workspace_path, **kwargs))


async def run_g4_with_attachment(
    workspace_path: str | Path,
    *,
    proposal_id: Optional[str] = None,
    **kwargs: Any,
) -> Dict[str, Any]:
    """Run G4 and (best effort) ATTACH the report to ``proposal_id`` (F7.6).

    Returns ``{"report": <serialised GateReport>, "attachment": <descriptor>}``.
    Attachment failure never changes the gate verdict — the report is returned
    either way and the attachment descriptor discloses what happened.
    """
    from . import result_store  # lazy: DB-touching seam stays out of the engine

    report = await run_g4(workspace_path, proposal_id=proposal_id, **kwargs)
    attachment = await result_store.attach_gate_report(report, proposal_id=proposal_id)
    return {"report": report.to_dict(), "attachment": attachment}