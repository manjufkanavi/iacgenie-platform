# SPDX-License-Identifier: MPL-2.0
"""G3 — Semantic plan check (EVOLUTION-PLAN F7.5, design §4-G3).

G1 asks "does this compile?", G2 asks "is this allowed?". G3 asks the question
neither can answer: **what would this change actually do?** The engine clones the
candidate workspace into an EPHEMERAL directory, optionally applies the proposed
unified diff there, plans with the pinned runner image and classifies the plan:

=======================================  ==============================================================
``introduces_destroys``                   a delete/replace hides in the plan — HARD STOP unless an
                                          administrator submitted the exact typed confirmation phrase
``converges_to_code``                     additions/updates only: the proposal moves reality towards
                                          the code
``no_effect``                             nothing to apply (empty, no-op or read-only plan)
=======================================  ==============================================================

Vector (argv-only, sequential, each phase with its own wall clock)::

    tofu init -backend=false -input=false -no-color
    tofu plan -detailed-exitcode -input=false -no-color -out tfplan.g3.bin
    tofu show -json tfplan.g3.bin

WHY AN EPHEMERAL CLONE AND NEVER THE CALLER'S TREE
--------------------------------------------------
Planning writes ``.terraform/`` and a saved plan file NEXT TO THE CODE. Pointing
that at a proposal workspace would litter the very tree a reviewer inspects and
would let two concurrent gates fight over one provider cache. Cloning also strips
``.git/`` and ``*.tfstate*``/``tfplan*`` so VCS metadata and a stale local state
can never silently shape a judgement.

THE HONESTY CONTRACT
--------------------
* **Empty state is disclosed.** Without a state snapshot tofu plans against
  nothing, so every pre-existing resource reads as a CREATE and destroys are
  systematically UNDER-detected. That limitation rides along as a WARN advisory
  (:data:`CODE_EMPTY_STATE`), never quietly absorbed into a PASS.
* **Money is never invented.** A monthly figure appears only when EVERY affected
  resource type maps to a rate in :mod:`services.pricing.levers`; otherwise
  ``estimated`` stays ``False`` with a sentence naming the gap. A guessed dollar
  is worse than an admitted blank.
* **Crashes are ERROR, not PASS.** An unexpected exception becomes an ERROR
  report: a gate that fell over proved nothing and must not read as clearance.

Sync-pure like the rest of the package — no FastAPI/SQLAlchemy imports, argv-only
subprocess vectors — so the API (``asyncio.to_thread``), Celery
(``celery_worker.gate_run``) and the F7.3 proposal flow share one implementation.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .gate_runner import GateInputError, _timeout, runner_images
from .launcher import ToolLauncher, ToolMissing
from .models import CheckResult, GateReport, Reason, Verdict, utc_now_iso
from .syntax_g1 import SKIP_DIRS, classify_init_failure

logger = logging.getLogger(__name__)

#: Gate / check / tool identities stamped on every structure this module emits.
GATE = "g3"
CHECK = "tofu_plan"
TOOL = "tofu"

#: Saved plan file inside the ephemeral clone (a distinct name, so a user's own
#: ``tfplan`` artefacts can never collide with the one we are judging).
PLAN_FILE = "tfplan.g3.bin"

#: Where a caller-supplied unified diff lands inside the ephemeral clone.
PATCH_FILE = ".g3-patch.diff"

#: Filename tofu picks up automatically as its state snapshot.
STATE_FILENAME = "terraform.tfstate"

#: Prefix of the throwaway workspace (recognisable in tmp listings and ``ps``).
EPHEMERAL_PREFIX = "iacgenie-g3-"

#: Wall clocks (seconds) per phase; overridable through the *_S env knobs.
INIT_TIMEOUT_S = 600.0
PLAN_TIMEOUT_S = 900.0
SHOW_TIMEOUT_S = 120.0
PATCH_TIMEOUT_S = 120.0

#: Patch-application vectors, tried in order: git understands index/rename
#: metadata and refuses a dirty hunk outright, GNU ``patch`` is the portable net
#: for images or worktrees without git.
GIT_APPLY_ARGV: Tuple[str, ...] = ("git", "apply", "--whitespace=nowarn", PATCH_FILE)
PATCH_FALLBACK_ARGV: Tuple[str, ...] = ("patch", "-p1", "-i", PATCH_FILE)

#: Phase names recorded in the report meta (phase → elapsed milliseconds).
PHASE_PATCH = "patch"
PHASE_INIT = "init"
PHASE_PLAN = "plan"
PHASE_SHOW = "show"

# ---------------------------------------------------------------------------
# Stable reason codes (machine identifiers the UI / F7.13 queries by)
# ---------------------------------------------------------------------------

CODE_NO_ARTEFACTS = "g3_no_tofu_artefacts"
CODE_TOOL_UNAVAILABLE = "g3_tool_unavailable"
CODE_PATCH_FAILED = "g3_patch_failed"
CODE_INIT_ENVIRONMENTAL = "g3_init_environmental"
CODE_INIT_DEFECTIVE = "g3_init_defective"
CODE_EMPTY_STATE = "g3_empty_state_plan"
CODE_PLAN_ERROR = "g3_plan_error"
CODE_SHOW_ERROR = "g3_show_error"
CODE_SHOW_UNPARSEABLE = "g3_show_unparseable"
CODE_HARD_STOP = "g3_destroy_hard_stop"
CODE_ADMIN_CONFIRMED = "g3_destroys_admin_confirmed"
CODE_CONVERGED = "g3_converges_to_code"
CODE_NO_CHANGES = "g3_no_changes"
CODE_INTERNAL = "g3_internal_error"

# ---------------------------------------------------------------------------
# Classification vocabulary (mirrors services.plan_pipeline.parse_show_json)
# ---------------------------------------------------------------------------

CLASSIFICATION_NO_EFFECT = "no_effect"
CLASSIFICATION_CONVERGES = "converges_to_code"
CLASSIFICATION_DESTROYS = "introduces_destroys"

#: Addresses named verbatim in a hard-stop message before truncating — a
#: reviewer needs the blast radius at a glance, not a phone book.
MAX_NAMED_ADDRESSES = 20

#: Ceiling on ``changed_addresses`` so one enormous plan cannot balloon the
#: payload an approval screen renders.
MAX_CHANGED_ADDRESSES = 200

#: Directories never cloned: provider caches (huge, regenerable) and VCS
#: metadata (irrelevant to a plan, and a footgun for ``git apply``).
EXCLUDED_DIRS = frozenset({".terraform", ".git"})

#: File globs dropped from the clone — leftover state/plans belong to whoever
#: produced them, not to this judgement.
EXCLUDED_FILE_PATTERNS = ("*.tfstate*", "tfplan*")


# ---------------------------------------------------------------------------
# Cost estimation (best effort, never a guess, never an exception)
# ---------------------------------------------------------------------------


def _instance_rate_key(attributes: Mapping[str, Any]) -> Optional[Tuple[str, float]]:
    """Rate key + quantity for an ``aws_instance`` change (``None`` ⇒ unpriceable).

    The instance type comes from the PLAN's post-apply attributes, never from a
    default: quoting a t3.micro price for an instance whose type the plan does
    not state would be invention dressed as analysis.
    """
    instance_type = str(attributes.get("instance_type") or "").strip()
    if not instance_type:
        return None
    return f"instance_type:{instance_type}", 1.0


def _nat_gateway_rate_key(_attributes: Mapping[str, Any]) -> Tuple[str, float]:
    """Flat per-gateway charge — the one dimension a NAT gateway bills on here."""
    return "usage_type:NatGateway:Hrs", 1.0


def _volume_rate_key(attributes: Mapping[str, Any]) -> Optional[Tuple[str, float]]:
    """Rate key + GiB for an ``aws_ebs_volume`` change (rate table is $/GiB-month)."""
    volume_type = str(attributes.get("volume_type") or "").strip()
    size = attributes.get("size", attributes.get("volume_size"))
    try:
        gib = float(size) if size is not None else 0.0
    except (TypeError, ValueError):
        gib = 0.0
    if not volume_type or gib <= 0:
        return None
    return f"volume_type:{volume_type}", gib


#: Resource types the pricing seam can price WITHOUT guessing, mapped to
#: ``(pricing service, plan-attribute → (rate key, quantity) reader)``. Absence
#: from this map means UNKNOWN COST, which suppresses the ENTIRE estimate rather
#: than contributing a conveniently flattering zero.
RATE_INDEXED_TYPES: Dict[str, Tuple[str, Callable[[Mapping[str, Any]], Optional[Tuple[str, float]]]]] = {
    "aws_instance": ("AmazonEC2", _instance_rate_key),
    "aws_nat_gateway": ("AmazonVPC", _nat_gateway_rate_key),
    "aws_ebs_volume": ("AmazonEBS", _volume_rate_key),
}


def _price_entry(
    lookup: Callable[..., Optional[float]],
    table: Mapping[Any, Any],
    region: str,
    entry: Mapping[str, Any],
) -> Tuple[Optional[float], Optional[str]]:
    """Price ONE resource change: ``(monthly USD, rate key)`` or ``(None, None)``.

    ``None`` means the plan does not state (or the rate table does not publish)
    everything needed — the caller then declines to estimate at all.
    """
    indexed = RATE_INDEXED_TYPES.get(str(entry.get("type") or ""))
    if indexed is None:  # unpriceable type: the caller declines the whole estimate
        return None, None
    service, reader = indexed
    attributes = entry.get("after")
    sized = reader(attributes if isinstance(attributes, Mapping) else {})
    if not sized:
        return None, None
    key, quantity = sized
    rate = lookup(table, service, region, key)
    if rate is None:
        return None, None
    return float(rate) * float(quantity), f"{service}/{key}"


def _cost_delta(affected_types: Sequence[str], entries: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    """Best-effort monthly cost delta for the plan — or an honest refusal.

    Contract: NEVER raises and NEVER invents a number. Every failure path leaves
    ``estimated=False`` with a concrete ``unavailable_reason`` naming what is
    missing, because an approval screen showing "$0" for a plan it cannot price
    is a lie with a decimal point.
    """
    delta: Dict[str, Any] = {
        "estimated": False,
        "currency": None,
        "monthly_estimate": None,
        "basis": None,
        "unavailable_reason": None,
        "affected_resource_types": sorted(set(affected_types)),
    }
    try:
        if not entries:
            delta["unavailable_reason"] = "the plan document reports no resource changes to price"
            return delta
        unmapped = sorted({str(entry.get("type")) for entry in entries if entry.get("type") not in RATE_INDEXED_TYPES})
        if unmapped:
            delta["unavailable_reason"] = (
                "the pricing seam publishes no per-resource rate for "
                + ", ".join(unmapped)
                + "; refusing to quote a figure that silently omits them"
            )
            return delta

        # Imported lazily: the pricing package is optional machinery and its
        # absence must degrade to "no estimate", not to an import error here.
        from services.pricing import levers  # noqa: PLC0415 - deliberate late seam

        region = str(getattr(levers, "DEFAULT_REGION", "us-east-1"))
        table = levers.build_rate_table(region)
        keys: List[str] = []
        total = 0.0
        for entry in entries:
            monthly, key = _price_entry(levers.rate_for, table, region, entry)
            if monthly is None or key is None:
                delta["unavailable_reason"] = (
                    f"{entry.get('type')} could not be priced from the {region} rate table "
                    "(the plan does not state a priceable size/type); declining to estimate"
                )
                return delta
            total += monthly
            keys.append(key)
        delta.update(
            {
                "estimated": True,
                "currency": "USD",
                "monthly_estimate": round(total, 2),
                "basis": (
                    f"best-effort LOWER BOUND: {len(entries)} changed resource(s) priced from the "
                    "services.pricing lever rate table ("
                    + ", ".join(sorted(set(keys)))
                    + f") at {region}; recurring charges only — one-off fees, data transfer and "
                    "scaled-out replicas are not modelled"
                ),
            }
        )
    except Exception as exc:  # noqa: BLE001 - costing is advisory; it must never sink the gate
        logger.debug("G3 cost estimation unavailable: %s", exc)
        delta["estimated"] = False
        delta["currency"] = None
        delta["monthly_estimate"] = None
        delta["basis"] = None
        delta["unavailable_reason"] = f"cost estimation unavailable ({type(exc).__name__}): {exc}"[:400]
    return delta


# ---------------------------------------------------------------------------
# Plan classification (pure — unit-tested against captured show documents)
# ---------------------------------------------------------------------------


def classify_plan(show: Any) -> Dict[str, Any]:
    """Classify a decoded ``tofu show -json`` document into the G3 vocabulary.

    Action vocabulary mirrors :func:`services.plan_pipeline.parse_show_json` so
    gates and the proposal pipeline can never disagree about what an ``add`` is:
    ``{"add","create"}`` ⇒ addition, ``update`` ⇒ change, ``delete`` ⇒ destroy,
    ``["no-op"]``/``["read"]`` ⇒ inert. A REPLACE arrives as a delete+create pair
    on the SAME address and is charged as a DESTROY (plus the ``replacements``
    tally) — recreating a resource is destruction with extra steps.

    Precedence is destructive-first: ANY delete/replace ⇒ ``introduces_destroys``;
    else any add/update ⇒ ``converges_to_code``; else (no changes, or only
    no-op/read) ⇒ ``no_effect``. Malformed input degrades to ``no_effect``
    instead of raising: G3 reports what it observed, and observing nothing is a
    fact, not a crash.
    """
    counts = {"adds": 0, "updates": 0, "destroys": 0, "replacements": 0, "no_ops": 0, "reads": 0, "total": 0}
    destroyed: List[str] = []
    changed: List[str] = []
    affected_types: List[str] = []
    priced: List[Dict[str, Any]] = []

    changes = show.get("resource_changes") if isinstance(show, dict) else None
    if isinstance(changes, list):
        for entry in changes:
            if not isinstance(entry, dict):
                continue
            counts["total"] += 1
            change = entry.get("change")
            change = change if isinstance(change, dict) else {}
            raw_actions = change.get("actions")
            actions = {str(action).strip().lower() for action in raw_actions if isinstance(action, str)} if isinstance(raw_actions, list) else set()
            address = str(entry.get("address") or "")
            resource_type = str(entry.get("type") or "")

            deleting = "delete" in actions
            replacing = deleting and bool({"add", "create"} & actions)
            adding = not deleting and bool({"add", "create"} & actions)
            updating = not deleting and "update" in actions

            if deleting:
                counts["destroys"] += 1
                if replacing:
                    counts["replacements"] += 1
                if address:
                    destroyed.append(address)
            elif adding:
                counts["adds"] += 1
            elif updating:
                counts["updates"] += 1
            elif actions == {"no-op"}:
                counts["no_ops"] += 1
            elif actions == {"read"}:
                counts["reads"] += 1

            if address and (adding or updating):
                changed.append(address)
            if (deleting or adding or updating) and resource_type:
                affected_types.append(resource_type)
                priced.append({"type": resource_type, "after": change.get("after")})

    if counts["destroys"]:
        classification = CLASSIFICATION_DESTROYS
    elif counts["adds"] or counts["updates"]:
        classification = CLASSIFICATION_CONVERGES
    else:
        classification = CLASSIFICATION_NO_EFFECT

    return {
        "classification": classification,
        "counts": counts,
        "destroyed_addresses": sorted(set(destroyed)),
        "changed_addresses": sorted(set(changed))[:MAX_CHANGED_ADDRESSES],
        "cost_delta": _cost_delta(affected_types, priced),
    }


def _describe_blast_radius(addresses: Sequence[str]) -> str:
    """Render up to :data:`MAX_NAMED_ADDRESSES` addresses, then admit the rest."""
    named = ", ".join(addresses[:MAX_NAMED_ADDRESSES])
    remainder = len(addresses) - min(len(addresses), MAX_NAMED_ADDRESSES)
    if remainder > 0:
        named = f"{named} ...and {remainder} more" if named else f"...and {remainder} more"
    return named


def _fold_classification(classification: Mapping[str, Any], *, destroy_confirmed: bool) -> Tuple[Verdict, List[Reason]]:
    """Map the three-way classification onto a gate verdict.

    ==================================================  ==========  =====================================
    classification                                       confirmed   verdict / reason code
    ==================================================  ==========  =====================================
    ``introduces_destroys``                              no          FAIL / ``g3_destroy_hard_stop``
    ``introduces_destroys``                              yes         WARN / ``g3_destroys_admin_confirmed``
    ``converges_to_code``                                n/a         PASS / ``g3_converges_to_code``
    ``no_effect``                                        n/a         PASS / ``g3_no_changes``
    ==================================================  ==========  =====================================

    A confirmed destroy DISCLOSES (WARN) rather than approves: authorisation to
    apply stays with the F7.8 approval flow (roles, change windows, audit trail).
    G3's job ends at "an administrator knowingly accepted this blast radius".
    """
    kind = str(classification.get("classification") or "")
    counts = classification.get("counts") or {}
    if kind == CLASSIFICATION_DESTROYS:
        addresses = [str(item) for item in (classification.get("destroyed_addresses") or [])]
        subject = _describe_blast_radius(addresses) or "(addresses not reported)"
        if not destroy_confirmed:
            return Verdict.FAIL, [
                Reason(
                    code=CODE_HARD_STOP,
                    message=f"Plan destroys or replaces resources: {subject} — blocked until an administrator acknowledges it with the exact typed confirmation phrase",
                    detail=(
                        "Hard stop per the F7 design (§4-G3): destroys are never accepted implicitly. "
                        "Re-submit with the destroy confirmation phrase typed exactly to record acknowledgement; "
                        "applying the change remains governed by the approval flow."
                    ),
                )
            ]
        return Verdict.WARN, [
            Reason(
                code=CODE_ADMIN_CONFIRMED,
                message=f"Destroys acknowledged by an administrator: {subject}",
                detail="Disclosed, not authorised — applying this change remains gated by the F7.8 approval flow.",
            )
        ]
    if kind == CLASSIFICATION_CONVERGES:
        return Verdict.PASS, [
            Reason(
                code=CODE_CONVERGED,
                message=(
                    f"Plan converges the workspace to code: {counts.get('adds', 0)} add(s), "
                    f"{counts.get('updates', 0)} update(s), no destroys"
                ),
            )
        ]
    return Verdict.PASS, [
        Reason(
            code=CODE_NO_CHANGES,
            message="Plan showed no changes — the proposal is a no-op against the state it was planned from",
        )
    ]


# ---------------------------------------------------------------------------
# Ephemeral workspace plumbing
# ---------------------------------------------------------------------------


def _validated_workspace(workspace_path: str | Path) -> Path:
    """Same admission rules as :func:`services.gates.gate_runner.run_gates`."""
    workspace = Path(workspace_path).expanduser()
    if not workspace.exists():
        raise GateInputError(f"workspace path does not exist: {workspace}")
    if not workspace.is_dir():
        raise GateInputError(f"workspace path is not a directory: {workspace}")
    return workspace.resolve()


def _allow_local_default() -> bool:
    """Host-binary fallback policy (shared knob with G1/G2)."""
    return os.getenv("IACGENIE_GATES_ALLOW_LOCAL", "1").strip().lower() not in {"0", "false", "no"}


def _tmp_root() -> Optional[str]:
    """Pin the ephemeral parent (CI tmpfs); unset ⇒ the platform temp dir."""
    return os.getenv("IACGENIE_G3_TMPROOT", "").strip() or None


def _has_tofu_artefacts(workspace: Path) -> bool:
    """True when any ``*.tf`` sits under the workspace (hidden/vendor dirs skipped)."""
    for dirpath, dirnames, filenames in os.walk(workspace):
        dirnames[:] = [name for name in dirnames if name not in SKIP_DIRS and not name.startswith(".")]
        if any(name.lower().endswith(".tf") for name in filenames):
            return True
    return False


def _is_excluded_artefact(name: str) -> bool:
    lowered = name.lower()
    return any(fnmatch.fnmatch(lowered, pattern) for pattern in EXCLUDED_FILE_PATTERNS)


def _clone_into(source: Path, destination: Path) -> None:
    """Copy the candidate tree into the ephemeral dir, minus caches/VCS/state.

    The SOURCE IS NEVER TOUCHED: a gate that mutated the tree it judges would
    invalidate the diff it was handed and race any concurrent gate.
    """
    for dirpath, dirnames, filenames in os.walk(source):
        relative = Path(dirpath).relative_to(source)
        dirnames[:] = [name for name in dirnames if name not in EXCLUDED_DIRS]
        target = destination / relative
        target.mkdir(parents=True, exist_ok=True)
        for name in filenames:
            if _is_excluded_artefact(name):
                continue
            shutil.copy2(Path(dirpath) / name, target / name)


def _plant_state(destination: Path, state_file: Optional[Path]) -> Tuple[str, Optional[Reason]]:
    """Stage the caller's tfstate snapshot as ``terraform.tfstate``.

    Returns ``(meta value, advisory)``. With NO snapshot tofu plans against EMPTY
    state, so pre-existing resources read as creations and destroys are
    systematically under-detected — a limitation a reviewer must SEE, not infer.
    """
    if state_file is None:
        return "none", Reason(
            code=CODE_EMPTY_STATE,
            message="Planned against EMPTY state (no state_file supplied) — destroy detection is LIMITED: existing resources read as creations",
            detail="Supply a tfstate snapshot so the destroy analysis reflects what really exists.",
        )
    source = Path(state_file)
    try:
        shutil.copyfile(source, destination / STATE_FILENAME)
    except OSError as exc:
        raise GateInputError(f"state_file is unusable: {exc}") from exc
    return source.name, None


def _apply_patch(launcher: ToolLauncher, *, image: str, diff: str) -> Tuple[Optional[str], str]:
    """Apply the proposed unified diff inside the ephemeral clone.

    Returns ``(mechanism, failure_detail)``: ``mechanism`` is the tool that took
    the patch (``git`` or ``patch``), or ``None`` when BOTH refused it — in which
    case the proposal cannot even be evaluated, a FAIL rather than a soft skip.
    """
    patch_path = Path(launcher.workspace) / PATCH_FILE
    patch_path.write_text(diff, encoding="utf-8")
    tails: List[str] = []
    for argv in (list(GIT_APPLY_ARGV), list(PATCH_FALLBACK_ARGV)):
        tool = argv[0]  # the vector's leading token IS the binary we launch
        try:
            outcome = launcher.launch(
                tool=tool,
                image=image,
                argv=argv,
                timeout_s=_timeout("GATE_TIMEOUT_G3_PATCH_S", PATCH_TIMEOUT_S),
                workspace_rw=True,
            )
        except ToolMissing as exc:
            tails.append(f"{tool}: {exc.reason}")
            continue
        if outcome.ok:
            return tool, ""
        tails.append(f"{tool}: {outcome.merged_tail().strip()[-400:]}")
    return None, "\n".join(tail for tail in tails if tail)


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def run_g3(
    workspace_path: str | Path,
    *,
    diff: Optional[str] = None,
    state_file: Optional[str | Path] = None,
    destroy_confirmed: bool = False,
    allow_local: Optional[bool] = None,
) -> GateReport:
    """Semantically judge a candidate workspace with ``tofu plan`` (G3).

    Parameters
    ----------
    workspace_path:
        Candidate IaC tree. Read-only to the engine: everything happens in a
        throwaway clone that is removed before returning.
    diff:
        Unified diff text representing the proposal. Applied inside the clone
        (``git apply``, falling back to ``patch -p1``) BEFORE planning, so the
        verdict describes the PROPOSED code, not the code as it stands.
    state_file:
        Path to a tfstate snapshot. Omitted ⇒ the plan runs against empty state
        and the report says so (destroy detection is then unreliable).
    destroy_confirmed:
        Whether an administrator already supplied the typed confirmation. Flips
        the destroys hard stop from FAIL to a disclosed WARN — it never grants
        permission to apply (F7.8 owns that).
    allow_local:
        Host-binary fallback when docker/images are unavailable (default:
        ``$IACGENIE_GATES_ALLOW_LOCAL``, else True).

    Raises :class:`~services.gates.gate_runner.GateInputError` for an unusable
    workspace/state path; every other surprise becomes an ERROR report, because
    a crashed gate has proved nothing.
    """
    started = utc_now_iso()
    began = time.monotonic()
    workspace = _validated_workspace(workspace_path)
    if allow_local is None:
        allow_local = _allow_local_default()
    try:
        return _plan_and_judge(
            workspace,
            diff=diff,
            state_file=Path(state_file) if state_file is not None else None,
            destroy_confirmed=bool(destroy_confirmed),
            allow_local=bool(allow_local),
            started=started,
            began=began,
        )
    except GateInputError:
        raise
    except Exception as exc:  # noqa: BLE001 - a gate that crashes must never read as cleared
        logger.exception("G3 semantic plan check failed unexpectedly on %s", workspace)
        return GateReport(
            gate=GATE,
            verdict=Verdict.ERROR,
            checks=[
                CheckResult(
                    gate=GATE,
                    check=CHECK,
                    tool=TOOL,
                    verdict=Verdict.ERROR,
                    reasons=[
                        Reason(
                            code=CODE_INTERNAL,
                            message=f"G3 aborted unexpectedly ({type(exc).__name__}) — the plan check proved nothing",
                            detail=str(exc)[-400:] or None,
                        )
                    ],
                )
            ],
            started_at=started,
            finished_at=utc_now_iso(),
            meta={"workspace": str(workspace), "durations_ms": {"total": _elapsed_ms(began)}},
        )


def _elapsed_ms(begin: float) -> int:
    return int((time.monotonic() - begin) * 1000)


def _plan_and_judge(
    workspace: Path,
    *,
    diff: Optional[str],
    state_file: Optional[Path],
    destroy_confirmed: bool,
    allow_local: bool,
    started: str,
    began: float,
) -> GateReport:
    """Clone → (patch) → init → plan → show → classify, cleaning up afterwards."""
    if not _has_tofu_artefacts(workspace):
        return GateReport(
            gate=GATE,
            verdict=Verdict.SKIP,
            checks=[
                CheckResult(
                    gate=GATE,
                    check=CHECK,
                    tool=TOOL,
                    verdict=Verdict.SKIP,
                    reasons=[
                        Reason(
                            code=CODE_NO_ARTEFACTS,
                            message="No Terraform/OpenTofu artefacts (*.tf) in the workspace — G3 had no plan to judge",
                        )
                    ],
                )
            ],
            started_at=started,
            finished_at=utc_now_iso(),
            meta={"workspace": str(workspace), "state_source": "none"},
        )

    ephemeral = Path(tempfile.mkdtemp(prefix=EPHEMERAL_PREFIX, dir=_tmp_root()))
    try:
        _clone_into(workspace, ephemeral)
        launcher = ToolLauncher(ephemeral, allow_local=allow_local)
        image = runner_images()["base"]
        phases: Dict[str, int] = {}
        advisories: List[Reason] = []
        patch_info: Dict[str, Any] = {"applied": False, "mechanism": None}
        state_source = "none"  # rebound once the snapshot is staged; read by stop()

        def stop(verdict: Verdict, reason: Reason, *, exit_code: Optional[int] = None, tail: str = "") -> GateReport:
            """Terminal report for a phase that ended the run early."""
            return GateReport(
                gate=GATE,
                verdict=verdict,
                checks=[
                    CheckResult(
                        gate=GATE,
                        check=CHECK,
                        tool=TOOL,
                        verdict=verdict,
                        reasons=[reason, *advisories],
                        exit_code=exit_code,
                        duration_ms=sum(phases.values()),
                        output_tail=tail,
                        meta={"classification": None, "patch": patch_info, "phases_ms": dict(phases)},
                    )
                ],
                started_at=started,
                finished_at=utc_now_iso(),
                meta={
                    "workspace": str(workspace),
                    "state_source": state_source,
                    "plan_exit_code": None,
                    "destroy_confirmed": destroy_confirmed,
                    "classification": None,
                    "patch": dict(patch_info),
                    "durations_ms": {**phases, "total": _elapsed_ms(began)},
                },
            )

        if diff and diff.strip():
            phase_begin = time.monotonic()
            mechanism, failure = _apply_patch(launcher, image=image, diff=diff)
            phases[PHASE_PATCH] = _elapsed_ms(phase_begin)
            patch_info["mechanism"] = mechanism
            if mechanism is None:
                return stop(
                    Verdict.FAIL,
                    Reason(
                        code=CODE_PATCH_FAILED,
                        message="The proposed diff could not be applied in the ephemeral workspace — the plan check is inconclusive",
                        detail=failure[-800:] or None,
                    ),
                    tail=failure[-2000:],
                )
            patch_info["applied"] = True

        state_source, advisory = _plant_state(ephemeral, state_file)
        if advisory is not None:
            advisories.append(advisory)

        init_argv = ["tofu", "init", "-backend=false", "-input=false", "-no-color"]
        phase_begin = time.monotonic()
        try:
            init = launcher.launch(
                tool=TOOL,
                image=image,
                argv=init_argv,
                timeout_s=_timeout("GATE_TIMEOUT_G3_INIT_S", INIT_TIMEOUT_S),
                workspace_rw=True,
            )
        except ToolMissing as exc:
            return stop(Verdict.SKIP, Reason(code=CODE_TOOL_UNAVAILABLE, message=f"tofu could not be launched for G3: {exc.reason}"))
        phases[PHASE_INIT] = _elapsed_ms(phase_begin)
        if init.error and init.exit_code is None:
            # Nothing ran (spawn failure / wall clock): inconclusive, not defective.
            return stop(
                Verdict.ERROR,
                Reason(
                    code=CODE_INIT_ENVIRONMENTAL,
                    message="tofu init could not be completed (spawn failure or timeout) — the plan check is INCONCLUSIVE",
                    detail=init.merged_tail().strip()[-800:] or None,
                ),
                tail=init.merged_tail(),
            )
        if not init.ok:
            # Same classification as G1's tofu_validate: environmental noise is
            # ERROR (fails closed, retry-worthy), a broken config is FAIL.
            environmental = classify_init_failure(init.stderr, init.stdout) is Verdict.ERROR
            return stop(
                Verdict.ERROR if environmental else Verdict.FAIL,
                Reason(
                    code=CODE_INIT_ENVIRONMENTAL if environmental else CODE_INIT_DEFECTIVE,
                    message=(
                        "tofu init failed — providers/modules could not be resolved, so the plan check is INCONCLUSIVE"
                        if environmental
                        else "tofu init failed — the configuration itself is defective"
                    ),
                    detail=init.merged_tail().strip()[-800:] or None,
                ),
                exit_code=init.exit_code,
                tail=init.merged_tail(),
            )

        plan_argv = ["tofu", "plan", "-detailed-exitcode", "-input=false", "-no-color", "-out", PLAN_FILE]
        phase_begin = time.monotonic()
        try:
            plan = launcher.launch(
                tool=TOOL,
                image=image,
                argv=plan_argv,
                timeout_s=_timeout("GATE_TIMEOUT_G3_PLAN_S", PLAN_TIMEOUT_S),
                workspace_rw=True,
            )
        except ToolMissing as exc:  # pragma: no cover - image vanished mid-run
            return stop(Verdict.SKIP, Reason(code=CODE_TOOL_UNAVAILABLE, message=f"tofu could not be launched for G3: {exc.reason}"))
        phases[PHASE_PLAN] = _elapsed_ms(phase_begin)
        # -detailed-exitcode: 0 = no changes, 2 = changes present, anything else
        # (1, crash, timeout) = the tool could not tell us ⇒ ERROR, never PASS.
        if plan.exit_code not in (0, 2):
            reason = (
                "tofu plan exceeded its wall clock — the plan check is INCONCLUSIVE"
                if plan.timed_out or plan.error
                else f"tofu plan exited {plan.exit_code} — the plan check is INCONCLUSIVE"
            )
            return stop(
                Verdict.ERROR,
                Reason(code=CODE_PLAN_ERROR, message=reason, detail=plan.merged_tail().strip()[-800:] or None),
                exit_code=plan.exit_code,
                tail=plan.merged_tail(),
            )

        show_argv = ["tofu", "show", "-json", PLAN_FILE]
        phase_begin = time.monotonic()
        try:
            shown = launcher.launch(
                tool=TOOL,
                image=image,
                argv=show_argv,
                timeout_s=_timeout("GATE_TIMEOUT_G3_SHOW_S", SHOW_TIMEOUT_S),
                workspace_rw=True,
            )
        except ToolMissing as exc:  # pragma: no cover - image vanished mid-run
            return stop(Verdict.SKIP, Reason(code=CODE_TOOL_UNAVAILABLE, message=f"tofu could not be launched for G3: {exc.reason}"))
        phases[PHASE_SHOW] = _elapsed_ms(phase_begin)
        if shown.exit_code != 0 or shown.error:
            return stop(
                Verdict.ERROR,
                Reason(
                    code=CODE_SHOW_ERROR,
                    message="tofu show could not render the saved plan — the plan check is INCONCLUSIVE",
                    detail=shown.merged_tail().strip()[-800:] or None,
                ),
                exit_code=shown.exit_code,
                tail=shown.merged_tail(),
            )
        try:
            document = json.loads(shown.stdout)
        except (TypeError, ValueError):
            document = None
        if not isinstance(document, dict):
            return stop(
                Verdict.ERROR,
                Reason(
                    code=CODE_SHOW_UNPARSEABLE,
                    message="tofu show -json did not produce a plan document — the plan check is INCONCLUSIVE",
                    detail=(shown.stdout or shown.stderr).strip()[-800:] or None,
                ),
                exit_code=shown.exit_code,
                tail=shown.merged_tail(),
            )

        classification = classify_plan(document)
        verdict, reasons = _fold_classification(classification, destroy_confirmed=destroy_confirmed)
        reasons.extend(advisories)
        check = CheckResult(
            gate=GATE,
            check=CHECK,
            tool=TOOL,
            verdict=verdict,
            reasons=reasons,
            exit_code=plan.exit_code,
            duration_ms=sum(phases.values()),
            output_tail=plan.merged_tail(),
            meta={
                "classification": classification,
                "patch": dict(patch_info),
                "phases_ms": dict(phases),
                "plan_exit_code": plan.exit_code,
                "destroy_confirmed": destroy_confirmed,
            },
        )
        return GateReport(
            gate=GATE,
            verdict=verdict,
            checks=[check],
            started_at=started,
            finished_at=utc_now_iso(),
            meta={
                "workspace": str(workspace),
                "state_source": state_source,
                "plan_exit_code": plan.exit_code,
                "destroy_confirmed": destroy_confirmed,
                "classification": classification,
                "patch": dict(patch_info),
                "durations_ms": {**phases, "total": _elapsed_ms(began)},
            },
        )
    finally:
        # The clone exists to be destroyed: leaving it behind leaks provider
        # caches (megabytes each) and, worse, leaked tfstates.
        shutil.rmtree(ephemeral, ignore_errors=True)
