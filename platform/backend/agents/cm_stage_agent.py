# SPDX-License-Identifier: MPL-2.0
"""CONFIGURE / VERIFY pipeline stages (EVOLUTION-PLAN F1.3).

WHAT THIS AGENT DOES
--------------------
Two thin agents sit between APPLY and COMPLETE when a project elects a
configuration manager (``projects.cm_tool``, migration 019)::

    APPLY ──(cm_tool == "none")──────────────────────────────► COMPLETE
          └─(cm_tool set)─► CONFIGURE ─► VERIFY ─► COMPLETE
                                  any failure ─► ESCALATE

They differ only in the run kind they launch:

* ``CmStageAgent("converge")`` - the mutating pass; advances to VERIFY;
* ``CmStageAgent("verify")``  - the look-only pass (``--check --diff`` /
  ``bolt plan show --noop`` / an InsSpec preflight); advances to COMPLETE.

Everything interesting is delegated to :mod:`services.cm_stages` (binding
handling, the queued-row-first run insertion, the WebSocket bridge) and
:mod:`services.cm_runner` (containers, argv, persistence). This file contributes
only the POLICY an agent owes the engine:

1. DEFENSE IN DEPTH ON ENTRY. ``initialize()`` returns False unless the state
   carries a ``project_id`` and a real ``cm_tool``. The ApplyAgent gate normally
   prevents these phases from being reached at all; if a resumed checkpoint or a
   hand-built state ever lands here anyway, the agent declines instead of
   inventing a project to manage.
2. INVENTORY COMES FROM THE FACTS. Hosts are derived from the applied stack's
   ``terraform.tfstate`` outputs (:mod:`services.cm_inventory`) and written back
   onto the binding BEFORE the run, so the workspace the container mounts always
   reflects what was actually deployed - never a stale hand-edited list.
3. THE FORGE IS OPTIONAL. When the binding points at a Gitea playbook and
   ``GITEA_URL``/``GITEA_TOKEN`` are configured, the body is fetched and stashed
   as ``config.playbook_content`` (honoured by
   :func:`services.cm_runner.prepare_workspace`). Absent any of that, the stage
   proceeds with what the binding already carries and says so in a warning.
4. VERDICTS ARE THE RUN'S, NOT OURS. Success/failure mirrors the persisted
   ``cm_runs`` row: ``succeeded`` moves on, anything else escalates with the
   runner's own error. There is no path where a stage reports success without a
   container agreeing.

Observability: every log line is republished on the PIPELINE's WebSocket channel
(via :func:`services.cm_stages.make_session_bridge`), and the outcome is appended
to ``state.messages`` with its phase transition so ``get_phase_history()`` shows
CONFIGURE/VERIFY in the trace. ``PipelineRepository.record_phase_history`` is
deliberately NOT used: it needs a ``pipelines`` row this engine never creates.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from agents.base_agent import BaseAgent

from models.error_classes import ErrorClass

from models.iac_state import IaCState

from models.pipeline_phases import PipelinePhase

from services import cm_inventory
from services import cm_runner
from services import cm_stages
from services import gitea_client
from services import spec_components
from services.cm_runner import CmRuntimeError

logger = logging.getLogger(__name__)

#: Extra grace over the runner's own wall clock, so a hung container is reported
#: by US (with a clean escalation) rather than by an unbounded await.
EXECUTION_GRACE_SECONDS = 60

#: Substrings in a failed run's ``error`` column that mean "the substrate had a
#: bad day" rather than "your playbook is broken". Transient failures are
#: classified RETRYABLE; everything else is FATAL.
_TRANSIENT_MARKERS = (
    "runtime_unavailable",
    "timeout",
    "no_database_adapter",
    "secret_unresolved",
    "execution_error",
    "connection",
    "unavailable",
)


def _resolve_broadcaster() -> Any:
    """The process-wide broadcaster, or ``None`` when none is wired up.

    Mirrors :func:`routers.tofu._get_broadcaster`: lazy and defensive, because
    importing ``main`` pulls the whole application in and a missing broadcaster
    must degrade to "logs stay in the logs", never to a failed stage.
    """
    for module_name, attribute in (("main", "global_broadcast"), ("app_factory", "global_broadcast")):
        try:
            module = __import__(module_name, fromlist=[attribute])
            candidate = getattr(module, attribute, None)
        except Exception:  # noqa: BLE001 - offline / import-light contexts
            continue
        if candidate is not None:
            return candidate
    try:
        from modules.workflow_engine.event_broadcast import EventBroadcastService

        return EventBroadcastService()
    except Exception:  # noqa: BLE001 - no event vocabulary at all
        return None


def _is_composite(state: Any) -> bool:
    """Tolerant composite check on an IaCState (never raises)."""
    try:
        from services.spec_components import is_composite_spec

        return is_composite_spec(getattr(state, "refined_spec", None))
    except Exception:  # noqa: BLE001 - detection faults never gate messaging
        return False


async def _fetch_remote_playbook(
    adapter: Any,
    project_id: str,
    binding: Dict[str, Any],
    *,
    stage: str,
    log: Optional[Callable[[str, str], None]] = None,
) -> Dict[str, Any]:
    """Fetch the binding's playbook body from Gitea, when that is possible.

    Never fatal: an unconfigured forge, a missing file or a network blip all
    collapse to "keep what the binding already carries", with a warning. The
    runner's own ``config['playbook']`` semantics remain the floor.
    """
    def _emit(message: str, level: str = "info") -> None:
        if log is not None:
            log(message, level)
        else:
            logger.info(message)

    config = binding.get("config") or {}
    repo = str(config.get("source_repo") or "").strip()
    branch = str(config.get("source_branch") or "").strip()
    path = str(config.get("playbook_path") or "").strip()
    if not (repo and branch and path):
        return binding
    if not gitea_client.configured():
        _emit(
            f"gitea not configured - {stage} stage will use the binding's "
            "local playbook semantics",
            "warning",
        )
        return binding
    try:
        content = await gitea_client.fetch_raw(repo, branch, path)
    except Exception as exc:  # noqa: BLE001 - a forge outage is not a stage failure
        _emit(f"gitea fetch failed for {repo}:{path}: {exc}", "warning")
        return binding
    if not content:
        _emit(
            f"gitea returned no content for {repo}:{branch}/{path} - continuing "
            "with the binding's own playbook",
            "warning",
        )
        return binding
    updated = await cm_stages.update_binding(
        adapter,
        project_id,
        binding,
        config_patch={"playbook_content": content},
    )
    _emit(f"fetched {len(content)} bytes of playbook content from {repo}:{branch}/{path}")
    return updated


async def _provision_generated_playbook(
    adapter: Any,
    project_id: str,
    binding: Dict[str, Any],
    spec: Any,
    work_dir: Optional[str],
    *,
    stage: str,
    log: Optional[Callable[[str, str], None]] = None,
) -> Dict[str, Any]:
    """Stamp the GENERATED CM component files onto the binding (P2.1, additive).

    When the approved spec carries CM components and the session workspace holds
    generated files for the PRIMARY component (``ws/<namespace>/``), the first
    discovered file becomes ``config.playbook_content`` / ``config.playbook`` so
    CONFIGURE converges the GENERATED content (``cm_runner.prepare_workspace``
    honours inline ``playbook_content``). Absent generated files the binding's
    existing source (Gitea/inline) is kept, with a warning. Never fatal;
    multiple CM components: PRIMARY only this card (sequencing = follow-up).
    """
    def _emit(message: str, level: str = "info") -> None:
        if log is not None:
            log(message, level)
        else:
            logger.info(message)

    try:
        from services.config_preview import _discovered_files, _primary_cm_component
        from services.spec_components import resolve_cm_tool

        # Spec-only derivation (no election fallback): "none" here means the
        # SPEC carries no CM component. Tolerates dict / JSON-string specs.
        tool = resolve_cm_tool(spec)
        if tool == "none":
            return binding
        _comp, namespace = _primary_cm_component(spec)
        files = _discovered_files(work_dir, tool, namespace)
        if not files:
            _emit(
                f"{stage} stage: no generated {tool} files found under "
                f"'{namespace}' in the session workspace - keeping the binding's "
                "existing playbook source",
                "warning",
            )
            return binding
        rel, abs_p = files[0]
        content = abs_p.read_text(encoding="utf-8")
        updated = await cm_stages.update_binding(
            adapter,
            project_id,
            binding,
            config_patch={"playbook_content": content, "playbook": Path(rel).name},
        )
        _emit(
            f"{stage} stage provisioned generated playbook '{rel}' "
            f"({len(content)} bytes) for the primary CM component"
        )
        return updated
    except Exception as exc:  # noqa: BLE001 - provisioning is best-effort
        _emit(
            f"{stage} stage generated-playbook provisioning failed (keeping the "
            f"binding's existing source): {exc}",
            "warning",
        )
        return binding


async def run_cm_stage(
    adapter: Any,
    project_id: str,
    session_id: str,
    cm_tool: str,
    work_dir: Optional[str],
    kind: str,
    *,
    broadcaster: Any = None,
    spec: Any = None,
    timeout: Optional[float] = None,
    log: Optional[Callable[[str, str], None]] = None,
) -> "tuple[Dict[str, Any], Dict[str, Any]]":
    """The core CONFIGURE/VERIFY sequence shared by BOTH surfaces (card P2.1).

    ensure_binding → tfstate inventory → update_binding → optional Gitea
    fetch → generated-playbook provisioning → launch_inline_run. Returns
    ``(binding, run)``; interpreting the verdict (and building engine/agent
    envelopes) belongs to the CALLER. Raises the same exceptions
    :meth:`CmStageAgent.execute` always caught (``CmRuntimeError``,
    ``CmStageUnavailable``, ``CmStageRejected``, ``asyncio.TimeoutError``).

    Behavior-preserving extraction of the former ``CmStageAgent.execute`` body
    (steps 1-4); the ONLY behavioral addition is the generated-playbook
    provisioning step, which is inert unless the spec carries CM components and
    the workspace holds their generated files.
    """
    def _emit(message: str, level: str = "info") -> None:
        if log is not None:
            log(message, level)
        else:
            logger.info(message)

    if kind not in cm_stages.LAUNCHABLE_KINDS:
        raise cm_stages.CmStageRejected(
            f"invalid cm stage kind {kind!r}; expected one of "
            f"{', '.join(cm_stages.LAUNCHABLE_KINDS)}"
        )
    stage = cm_stages.STAGE_BY_KIND[kind]

    # 1. Settle the binding this stage acts through (SPEC-derived tool).
    binding = await cm_stages.ensure_binding(
        adapter,
        project_id,
        cm_tool,
        created_by=None,
    )
    _emit(
        f"{stage} stage using cm binding {binding.get('id')} "
        f"({binding.get('cm_type')})"
    )

    # 2. Refresh the inventory from what the apply actually produced.
    inventory = cm_inventory.build_inventory(cm_inventory.extract_outputs(work_dir))

    # P4.1: attach the drift-correlation snapshot ADDITIVELY (inventory's
    # ``correlation`` key rides the existing update_binding write - zero new
    # SQL). Legacy/spec-less runs derive nothing and stay byte-identical.
    carried = (binding.get("inventory") or {}).get("correlation")
    corr: Dict[str, Any] = {}
    cid = spec_components.primary_cm_component_id(spec, cm_tool)
    if cid:
        corr["component_id"] = cid
    trefs = cm_inventory.build_target_refs(inventory, spec, work_dir)
    if trefs:
        corr["target_refs"] = trefs
    if corr:
        inventory["correlation"] = corr
    elif carried:
        # run_cm_stage serves BOTH configure and verify kinds: a spec-less
        # verify must NOT erase a correlation a previous configure persisted.
        inventory["correlation"] = carried

    binding = await cm_stages.update_binding(
        adapter, project_id, binding, inventory=inventory
    )
    summary = cm_inventory.inventory_summary(inventory)
    _emit(
        f"{stage} stage inventory: {summary['hosts']} host(s), "
        f"{summary['groups']} group(s)"
    )

    # 3. Optional Gitea leg: pull the playbook body the binding points at.
    binding = await _fetch_remote_playbook(
        adapter, project_id, binding, stage=stage, log=log
    )

    # 4. Generated-content leg (P2.1): converge the GENERATED playbooks when
    #    the approved spec carries them; inert for legacy sessions.
    binding = await _provision_generated_playbook(
        adapter, project_id, binding, spec, work_dir, stage=stage, log=log
    )

    # 5. Launch the run in-process, streaming onto the pipeline channel.
    effective_broadcaster = (
        broadcaster if broadcaster is not None else _resolve_broadcaster()
    )
    bridge = cm_stages.make_session_bridge(
        effective_broadcaster, session_id, stage=stage
    )
    bridge.announce()

    coro = cm_stages.launch_inline_run(
        adapter,
        project_id,
        binding,
        kind,
        None,
        on_event=bridge,
    )
    run = await asyncio.wait_for(coro, timeout=timeout) if timeout is not None else await coro
    return binding, run


class CmStageAgent(BaseAgent):
    """Runs one configuration-management stage (converge or verify)."""

    def __init__(self, kind: str, broadcaster: Any = None) -> None:
        super().__init__(f"cm_{str(kind or '').strip().lower() or 'stage'}_agent")
        self.kind = str(kind or "").strip().lower()
        if self.kind not in cm_stages.LAUNCHABLE_KINDS:
            # Fail at construction: the engine maps phases to factories, and a
            # silently mistyped kind would launch nothing at all.
            raise ValueError(
                f"invalid cm stage kind {kind!r}; expected one of "
                f"{', '.join(cm_stages.LAUNCHABLE_KINDS)}"
            )
        self.stage = cm_stages.STAGE_BY_KIND[self.kind]
        self._broadcaster = broadcaster
        #: Spec-derived execution tool (P2.1); resolved in initialize().
        self.effective_tool: str = "none"
        self.binding: Optional[Dict[str, Any]] = None
        self.run: Optional[Dict[str, Any]] = None
        self.bridge: Optional[cm_stages.SessionEventBridge] = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def initialize(self, state: IaCState) -> bool:
        """Adopt the state, but only when a CM tool is derivable (P2.1: SPEC first).

        The execution tool comes from ``resolve_cm_tool(refined_spec, election)``:
        a spec-carried CM component wins over the static project election; the
        election is consulted ONLY when the spec carries no CM components (flat
        legacy specs route exactly as before this card existed). The derivation
        SOURCE is logged for observability.
        """
        await super().initialize(state)
        project_id = str(getattr(state, "project_id", "") or "").strip()
        elected = str(getattr(state, "cm_tool", "none") or "none").strip().lower()
        if not project_id:
            self.log_message(
                f"{self.stage} stage skipped: state carries no project_id", "warning"
            )
            return False
        try:
            from services.spec_components import resolve_cm_tool

            effective = resolve_cm_tool(
                getattr(state, "refined_spec", None), elected
            )
        except Exception as exc:  # noqa: BLE001 - degrade to the raw election
            logger.warning(
                "%s stage: resolve_cm_tool failed (%s); falling back to election %r",
                self.stage, exc, elected,
            )
            effective = elected if elected in cm_runner.SUPPORTED_CM_TYPES else "none"
        self.effective_tool = effective
        if effective == "none":
            self.log_message(
                f"{self.stage} stage skipped: neither the spec nor the project "
                "election carries a supported cm_tool",
                "warning",
            )
            return False
        if effective not in cm_runner.SUPPORTED_CM_TYPES:
            self.log_message(
                f"{self.stage} stage skipped: unsupported cm_tool {effective!r}", "error"
            )
            return False
        if effective != elected:
            self.log_message(
                f"{self.stage} stage: spec-derived cm_tool '{effective}' overrides "
                f"the project election '{elected}' (election is the fallback)"
            )
        else:
            logger.info(
                "%s stage: cm_tool '%s' derived from the project election "
                "(spec carries no CM component)", self.stage, effective,
            )
        return True

    async def execute(self) -> Dict[str, Any]:
        """Converge or verify the project's servers, then advance the DAG.

        P2.1: the core sequence lives in :func:`run_cm_stage` (shared with the
        LangGraph orchestrator CM legs); this method contributes only the agent
        envelope — state adoption, timeouts, error classification and the
        verdict-from-the-run-row contract.
        """
        assert self.state is not None, "CmStageAgent.execute() called before initialize()"
        state = self.state
        # Hoisted so the timeout handler below can always quote the budget, even
        # if something upstream raised before the launch was assembled.
        timeout = cm_runner.timeout_for_kind(self.kind) + EXECUTION_GRACE_SECONDS
        try:
            adapter = cm_stages.current_adapter()
            if adapter is None:
                return self._failure(
                    "no database adapter - configuration-management state is unavailable",
                    ErrorClass.RETRYABLE,
                )

            binding, run = await run_cm_stage(
                adapter,
                state.project_id or "",
                state.session_id,
                self.effective_tool,
                state.work_dir,
                self.kind,
                broadcaster=self._broadcaster,
                spec=getattr(state, "refined_spec", None),
                timeout=timeout,
                log=self.log_message,
            )
            state.cm_binding_id = binding.get("id")
            self.binding = binding
            self.run = run
        except asyncio.TimeoutError:
            return self._failure(
                f"{self.stage} run exceeded its {timeout}s budget",
                ErrorClass.RETRYABLE,
            )
        except (CmRuntimeError, cm_stages.CmStageUnavailable) as exc:
            # Substrate trouble (no docker, no image, unresolved secret, no row):
            # retryable in principle, escalated in practice - a human decides.
            return self._failure(f"{self.stage} stage unavailable: {exc}", ErrorClass.RETRYABLE)
        except cm_stages.CmStageRejected as exc:
            return self._failure(f"{self.stage} stage rejected: {exc}", ErrorClass.FATAL)
        except Exception as exc:  # noqa: BLE001 - the engine owns the escalation
            self.log_message(f"{self.stage} stage crashed: {exc}", "error")
            return self._failure(
                f"{self.stage} stage crashed: {type(exc).__name__}: {exc}",
                ErrorClass.FATAL,
            )

        # Verdict from the persisted row - never from our own optimism.
        status = str(run.get("status") or "")
        run_id = run.get("id")
        exit_code = run.get("exit_code")
        if status == cm_runner.STATUS_SUCCEEDED:
            next_phase = (
                PipelinePhase.VERIFY
                if self.kind == cm_stages.KIND_CONVERGE
                else PipelinePhase.COMPLETE
            )
            self.log_message(f"{self.stage} run {run_id} succeeded (exit {exit_code})")
            self._record(
                f"{self.stage} run {run_id} succeeded (exit_code={exit_code})",
                next_phase,
            )
            return {
                "success": True,
                "next_phase": next_phase,
                "result": {
                    "run_id": run_id,
                    "exit_code": exit_code,
                    "stage": self.stage,
                    "binding_id": (self.binding or {}).get("id"),
                },
            }

        error = str(
            run.get("error")
            or f"{self.stage} run finished with status {status or 'unknown'}"
        )
        error_class = self._classify_run_failure(error)
        # P2.1 composite honesty: on a composite session a failed CONFIGURE/VERIFY
        # leaves BOTH layers live — name them so operators know the rollback
        # scope (message-level only; rollback ordering is a documented follow-up).
        if _is_composite(state):
            layer = "converged" if self.kind == cm_stages.KIND_CONVERGE else "verified"
            error = (
                f"{error} | COMPOSITE SESSION: infrastructure is APPLIED but "
                f"configuration was NOT {layer}; rollback scope spans BOTH layers "
                "(see the session rollback artifact set)"
            )
        self.log_message(f"{self.stage} run {run_id} did not succeed: {error}", "error")
        return self._failure(
            f"{self.stage} run {run_id} {status or 'unfinished'}: {error}",
            error_class,
        )

    async def handle_error(self, error: Exception) -> Dict[str, Any]:
        """Classify a stage failure for the engine's escalation policy."""
        error_class = self.classify_error(error)
        if isinstance(error, (CmRuntimeError, cm_stages.CmStageUnavailable, asyncio.TimeoutError)):
            error_class = ErrorClass.RETRYABLE
        elif isinstance(error, cm_stages.CmStageRejected):
            error_class = ErrorClass.FATAL
        message = f"{self.stage} stage error: {error}"
        return {
            "error_class": error_class,
            "message": message,
            "can_retry": error_class == ErrorClass.RETRYABLE,
            "retry_feedback": message,
        }

    async def cleanup(self) -> None:
        """Release references; the run row and its logs outlive this agent."""
        self.log_message(
            f"{self.stage} stage finished (binding={(self.binding or {}).get('id')}, "
            f"run={(self.run or {}).get('id')})"
        )
        self.bridge = None
        self.run = None
        self.binding = None

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------
    async def _apply_remote_playbook(
        self, adapter: Any, binding: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Delegate to the shared module-level fetch (P2.1 extraction)."""
        return await _fetch_remote_playbook(
            adapter,
            self.state.project_id if self.state else "",
            binding,
            stage=self.stage,
            log=self.log_message,
        )

    def _classify_run_failure(self, error: str) -> ErrorClass:
        """Transient substrings mean RETRYABLE; a failing playbook is FATAL."""
        lowered = str(error or "").lower()
        if any(marker in lowered for marker in _TRANSIENT_MARKERS):
            return ErrorClass.RETRYABLE
        return ErrorClass.FATAL

    def _failure(self, error: str, error_class: ErrorClass) -> Dict[str, Any]:
        """Uniform failure envelope + the state message ``get_phase_history`` reads."""
        self._record(error, PipelinePhase.ESCALATE)
        return {
            "success": False,
            "error": error,
            "error_class": error_class,
            "next_phase": PipelinePhase.ESCALATE,
            "stage": self.stage,
        }

    def _record(self, content: str, phase_transition: PipelinePhase) -> None:
        """Append the outcome to the state transcript (best effort)."""
        if self.state is None:
            return
        try:
            self.state.add_message("agent", content, phase_transition=phase_transition)
        except Exception as exc:  # noqa: BLE001 - transcripts never break a stage
            logger.debug("cm stage could not record its outcome: %s", exc)


__all__ = ["CmStageAgent", "EXECUTION_GRACE_SECONDS", "run_cm_stage"]
