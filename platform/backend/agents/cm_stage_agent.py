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
from typing import Any, Dict, Optional

from agents.base_agent import BaseAgent

from models.error_classes import ErrorClass

from models.iac_state import IaCState

from models.pipeline_phases import PipelinePhase

from services import cm_inventory
from services import cm_runner
from services import cm_stages
from services import gitea_client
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
        self.binding: Optional[Dict[str, Any]] = None
        self.run: Optional[Dict[str, Any]] = None
        self.bridge: Optional[cm_stages.SessionEventBridge] = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    async def initialize(self, state: IaCState) -> bool:
        """Adopt the state, but only when configuration management is elected."""
        await super().initialize(state)
        project_id = str(getattr(state, "project_id", "") or "").strip()
        cm_tool = str(getattr(state, "cm_tool", "none") or "none").strip().lower()
        if not project_id:
            self.log_message(
                f"{self.stage} stage skipped: state carries no project_id", "warning"
            )
            return False
        if cm_tool == "none":
            self.log_message(
                f"{self.stage} stage skipped: project has no cm_tool elected", "warning"
            )
            return False
        if cm_tool not in cm_runner.SUPPORTED_CM_TYPES:
            self.log_message(
                f"{self.stage} stage skipped: unsupported cm_tool {cm_tool!r}", "error"
            )
            return False
        return True

    async def execute(self) -> Dict[str, Any]:
        """Converge or verify the project's servers, then advance the DAG."""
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

            # 1. Settle the binding this stage acts through.
            binding = await cm_stages.ensure_binding(
                adapter,
                state.project_id or "",
                state.cm_tool,
                created_by=None,
            )
            state.cm_binding_id = binding.get("id")
            self.binding = binding
            self.log_message(
                f"{self.stage} stage using cm binding {binding.get('id')} "
                f"({binding.get('cm_type')})"
            )

            # 2. Refresh the inventory from what the apply actually produced.
            inventory = cm_inventory.build_inventory(
                cm_inventory.extract_outputs(state.work_dir)
            )
            binding = await cm_stages.update_binding(
                adapter, state.project_id or "", binding, inventory=inventory
            )
            self.binding = binding
            summary = cm_inventory.inventory_summary(inventory)
            self.log_message(
                f"{self.stage} stage inventory: {summary['hosts']} host(s), "
                f"{summary['groups']} group(s)"
            )

            # 3. Optional Gitea leg: pull the playbook body the binding points at.
            binding = await self._apply_remote_playbook(adapter, binding)

            # 4. Launch the run in-process, streaming onto the pipeline channel.
            broadcaster = (
                self._broadcaster
                if self._broadcaster is not None
                else _resolve_broadcaster()
            )
            bridge = cm_stages.make_session_bridge(
                broadcaster, state.session_id, stage=self.stage
            )
            self.bridge = bridge
            bridge.announce()

            run = await asyncio.wait_for(
                cm_stages.launch_inline_run(
                    adapter,
                    state.project_id or "",
                    binding,
                    self.kind,
                    None,
                    on_event=bridge,
                ),
                timeout=timeout,
            )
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

        # 5. Verdict from the persisted row - never from our own optimism.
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
        """Fetch the binding's playbook body from Gitea, when that is possible.

        Never fatal: an unconfigured forge, a missing file or a network blip all
        collapse to "keep what the binding already carries", with a warning. The
        runner's own ``config['playbook']`` semantics remain the floor.
        """
        config = binding.get("config") or {}
        repo = str(config.get("source_repo") or "").strip()
        branch = str(config.get("source_branch") or "").strip()
        path = str(config.get("playbook_path") or "").strip()
        if not (repo and branch and path):
            return binding
        if not gitea_client.configured():
            self.log_message(
                f"gitea not configured - {self.stage} stage will use the binding's "
                "local playbook semantics",
                "warning",
            )
            return binding
        try:
            content = await gitea_client.fetch_raw(repo, branch, path)
        except Exception as exc:  # noqa: BLE001 - a forge outage is not a stage failure
            self.log_message(f"gitea fetch failed for {repo}:{path}: {exc}", "warning")
            return binding
        if not content:
            self.log_message(
                f"gitea returned no content for {repo}:{branch}/{path} - continuing "
                "with the binding's own playbook",
                "warning",
            )
            return binding
        assert self.state is not None
        updated = await cm_stages.update_binding(
            adapter,
            self.state.project_id or "",
            binding,
            config_patch={"playbook_content": content},
        )
        self.log_message(
            f"fetched {len(content)} bytes of playbook content from {repo}:{branch}/{path}"
        )
        return updated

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


__all__ = ["CmStageAgent", "EXECUTION_GRACE_SECONDS"]
