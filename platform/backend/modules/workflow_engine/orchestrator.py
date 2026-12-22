# SPDX-License-Identifier: MPL-2.0
"""
LangGraph Workflow Orchestrator

Builds a StateGraph DAG from the existing state machine VALID_TRANSITIONS,
providing LangGraph-powered execution alongside the existing state machine.
"""

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception_type,
)

from langgraph.graph import StateGraph, START, END

from modules.workflow_engine.checkpoint_saver import (
    get_checkpointer_async,
)
from modules.workflow_engine.graph_state import WorkflowState
from modules.workflow_engine.state_machine import SessionState
from .event_broadcast import EventBroadcastService
from models.iac_state import IaCState
from models.error_classes import ErrorClass
from agents.clarify_agent import ClarifyAgent
from services.tofu_runner import StageResult, TofuRunner

from modules.agent_executor.models import AgentType
from agents.git_agent import GitAgent
from agents.ci_agent import CICIAgent

logger = logging.getLogger(__name__)

# Metadata keys owned by OTHER writers (diagram task, diagram re-export,
# approve route). The graph-state snapshot must never persist these: they
# were stamped directly into the DB column AFTER this run's checkpoint was
# taken, so writing them back would resurrect stale values over fresh audit
# stamps (kanban t_4a784ef9 lost-update storm).
_FOREIGN_METADATA_PREFIXES = ("diagram_",)
_FOREIGN_METADATA_KEYS = frozenset(
    {
        "approved_diagram_key",
        "human_review_decision",
        "human_review_decided_at",
        "human_review_action",
    }
)

# Map SessionState values to LangGraph node names

_STATE_TO_NODE: Dict[SessionState, str] = {
    SessionState.CREATED: "start",
    SessionState.CLARIFY: "clarify",
    SessionState.CODING: "coding",
    SessionState.VALIDATING: "validating",
    SessionState.PLANNING: "planning",
    SessionState.APPLYING: "applying",
    SessionState.TESTING: "testing",
    SessionState.GIT_PUSH: "git_push",
    SessionState.CI_TRIGGER: "ci_trigger",
    SessionState.CI_MONITOR: "ci_monitor",
    SessionState.COMPLETED: "end",
    SessionState.FAILED: "fail",
    SessionState.HUMAN_REVIEW: "human_review",
}


# ---------------------------------------------------------------------------
# VFY-1.1 verify/repair loop constants
# ---------------------------------------------------------------------------

MAX_STAGE_ATTEMPTS = 3  # runs allowed per tofu stage before escalation
MAX_SESSION_REPAIRS = 6  # total LLM repairs allowed per session
VERIFY_SEQUENCE = ("fmt", "init", "validate")
# P3.1: final pseudo-stage of the validating node — cross-artifact tfstate→inventory
# contract gate (services.output_contract). Appended ONLY when ≥1 CM component
# declares a non-empty targets.selector; flat/opentofu-only specs keep seq
# byte-identical (legacy zero-diff).
CONTRACT_OUTPUTS_STAGE = "contract:outputs"
#: Deterministic artifacts owned by services/sim_profiles.transform_stack —
#: the repair LLM must not "fix" validation failures by writing these (the
#: next transform pass overwrites them; observed: session c7483945 repair #1
#: wrote provider_overrides.tf for a contract violation).
_SIM_OWNED_ARTIFACTS = frozenset({"provider_overrides.tf", "sim_report.json"})
STDERR_FALLBACK_BYTES = 4096
IMPLICATED_FILE_BYTES = 4096  # per-file trim for repair prompt
IMPLICATED_TOTAL_BYTES = 12288  # total injected file content cap

_RETRYABLE_PATTERNS = (
    "timeout",
    "timed out",  # CLI/provider spellings of a timeout ("operation timed out")
    "connection",
    "network",
    "failed to install provider",
    "plugin initialization",
    "locking",
    "could not resolve",
    "temporary failure",
    "no space left on device",
)
_HUMAN_PATTERNS = (
    "permission",
    "access denied",
    "unauthorized",
    "forbidden",
    "authentication",
    "quota",
    "limit exceeded",
    "accesskey",
)


# ---------------------------------------------------------------------------
# Node functions — wired to real agents
# ---------------------------------------------------------------------------


def _make_iac_state(state: WorkflowState) -> IaCState:
    """Convert WorkflowState fields to IaCState for agent consumption."""
    import json

    metadata = state.get("metadata", {})
    if not isinstance(metadata, dict):
        metadata = {}

    refined_spec_val = metadata.get("refined_spec")
    if isinstance(refined_spec_val, dict):
        refined_str = json.dumps(refined_spec_val)
    elif refined_spec_val is None:
        refined_str = None
    else:
        refined_str = str(refined_spec_val)

    return IaCState(  # type: ignore[call-arg]
        session_id=state.get("id", ""),
        user_request=state.get("prompt", ""),
        refined_spec=refined_str,
        hcl_code=state.get("generated_code"),
        retry_counts=metadata.get("retry_counts", {}),
        retry_feedback=metadata.get("retry_feedback"),
        clarification_history=metadata.get("clarification_history", []),
        expected_clarification_questions=metadata.get(
            "expected_clarification_questions"
        ),
    )


def _apply_agent_result(
    state: WorkflowState,
    agent_result: Dict[str, Any],
) -> Dict[str, Any]:
    """Map a CommandAgent/GitAgent result into a WorkflowState update dict."""
    update: Dict[str, Any] = {}
    metadata_patch: Dict[str, Any] = {}

    if not agent_result.get("success"):
        update["error_message"] = agent_result.get("error", "Unknown error")
        update["retry_count"] = state.get("retry_count", 0) + 1
        update["status"] = SessionState.FAILED.value
        return update

    # Propagate generated code
    result_data = agent_result.get("result", {})
    if isinstance(result_data, dict):
        output = result_data.get("output")
        if output:
            update["generated_code"] = output

    # Propagate next phase as status update
    next_phase = agent_result.get("next_phase")
    if next_phase:
        update["status"] = (
            next_phase.value if hasattr(next_phase, "value") else str(next_phase)
        )

    # Track retry info
    if isinstance(state.get("metadata"), dict):
        metadata_patch["retry_counts"] = {}
        metadata_patch["retry_feedback"] = agent_result.get("retry_feedback")

    if metadata_patch:
        existing_meta = state.get("metadata", {})
        if not isinstance(existing_meta, dict):
            existing_meta = {}
        existing_meta.update(metadata_patch)
        update["metadata"] = existing_meta

    return update


def _classify_stage_failure(err_text: str, diagnostics: List[Dict[str, Any]]) -> "ErrorClass":
    """Classify a stage failure. Patterns mirror CommandAgent._classify_command_error.

    Returns RETRYABLE for transient infra problems (re-run without LLM),
    HUMAN_REQUIRED for credential/quota problems, CLARIFICATION as the
    diagnostics-driven bucket meaning 'send to LLM repair', FATAL when empty.
    NOTE: human patterns are checked BEFORE generic ones so auth errors like
    'InvalidAccessKeyId' are not mistaken for repairable syntax issues.
    """
    joined = " ".join([err_text or ""] + [str(d.get("message", "")) for d in diagnostics or []]).lower()
    if not joined.strip():
        return ErrorClass.FATAL
    for p in _RETRYABLE_PATTERNS:
        if p in joined:
            return ErrorClass.RETRYABLE
    for p in _HUMAN_PATTERNS:
        if p in joined:
            return ErrorClass.HUMAN_REQUIRED
    return ErrorClass.CLARIFICATION


def _diagnostics_hash(diagnostics: List[Dict[str, Any]], err_text: str) -> str:
    """Stable sha256 over normalized diagnostics (falls back to stderr tail)."""
    norm = sorted(
        (
            {
                "severity": str(d.get("severity")),
                "message": str(d.get("message")),
                "file": str(d.get("file")),
                "line": str(d.get("line")),
                "column": str(d.get("column")),
                "snippet": str(d.get("snippet")),
            }
            for d in diagnostics or []
        ),
        key=lambda x: (x["file"], x["line"], x["message"]),
    )
    payload = json.dumps(norm, sort_keys=True) if norm else (err_text or "").strip()[-STDERR_FALLBACK_BYTES:]
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _close_repair_metric(meta: Dict[str, Any], stage: str, *, resolved: bool) -> None:
    """VFY-4.2: conclude an open repair loop for ``stage``.

    A stage joins the repaired set when a repair is requested for it, and is
    concluded — counted ``resolved=True`` — when the stage later succeeds, or
    ``resolved=False`` when the node escalates while the stage is still open.
    The stage is dropped from the open set either way (no double counting).
    Bookkeeping only: never raises into the graph.
    """
    repaired = meta.get("repaired_stages") or []
    if stage not in repaired:
        return
    repaired.remove(stage)
    meta["repaired_stages"] = repaired
    try:
        from utils.metrics import record_repair_loop

        record_repair_loop(stage, resolved)
    except Exception:  # pragma: no cover - metrics must never bite
        logger.debug("repair-loop metric recording failed", exc_info=True)


def _session_workspace_dir(session_id: str) -> str:
    """Mirror modules.agent_executor.utils.create_session_workspace (env read at call time)."""
    root = os.environ.get("WORKSPACE_ROOT", "/workspace/sandboxes")
    path = os.path.join(root, str(session_id))
    os.makedirs(path, exist_ok=True)
    return path


def _read_implicated_files(ws_dir: str, diagnostics: List[Dict[str, Any]]) -> str:
    """Read only the files diagnostics reference, trimmed. Traversal-safe."""
    names = sorted({str(d.get("file")) for d in diagnostics or [] if d.get("file")})
    if not names:
        return "(no file references in diagnostics — use the stderr tail above)"
    root = Path(ws_dir).resolve()
    chunks: List[str] = []
    total = 0
    for name in names:
        candidate = (root / name).resolve()
        if root not in candidate.parents and candidate != root:
            chunks.append(f"### {name}\n(skipped: path escapes workspace)")
            continue
        if not candidate.is_file():
            chunks.append(f"### {name}\n(file not found in workspace)")
            continue
        try:
            text = candidate.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            chunks.append(f"### {name}\n(unreadable: {e})")
            continue
        if len(text) > IMPLICATED_FILE_BYTES:
            half = IMPLICATED_FILE_BYTES // 2
            text = text[:half] + "\n...[trimmed]\n" + text[-half:]
        header = f"### {name}\n"
        if total + len(header) + len(text) > IMPLICATED_TOTAL_BYTES:
            chunks.append(header + "[trimmed: total budget exceeded]")
            continue
        chunks.append(header + text)
        total += len(header) + len(text)
    return "\n\n".join(chunks)


def _build_cm_repair_prompt(
    state: WorkflowState, req: Dict[str, Any], ws_dir: str, component: Dict[str, Any]
) -> str:
    """Compose the constrained coder prompt for a failed CM component stage.

    Card P1.2: the repair retry for a ``cm:<component_id>`` validation failure
    carries THAT component's tool-correct prompt-pack rules (embedded in the
    USER prompt so routing works on every executor path), only its own
    diagnostics, and only its implicated files. Namespaced FILE names keep
    both writers (executor legacy path and the traversal-safe repair writer)
    landing files under ``cm/<id>/`` with zero writer changes.
    """
    comp_id = str(component.get("id") or "component")
    tool = str(component.get("tool") or "")
    namespace = str(component.get("namespace") or "")
    try:
        from services.coder_prompt_packs import get_system_prompt

        pack = get_system_prompt(tool)
    except ValueError:
        pack = "(no prompt pack available for this tool)"
    diags = req.get("diagnostics") or [
        {"severity": "error", "message": (req.get("stderr_tail") or "unknown error")[:STDERR_FALLBACK_BYTES]}
    ]
    diags_json = json.dumps(diags, indent=2)[:4000]
    stderr_tail = (req.get("stderr_tail") or "")[:STDERR_FALLBACK_BYTES]
    files_blob = _read_implicated_files(ws_dir, diags)
    stage = req.get("stage", "?")
    return f"""You are repairing {tool} configuration-management code for component '{comp_id}' that failed the '{stage}' stage.

## Component specification
{json.dumps(component, indent=2)}

## Tool correctness rules (mandatory)
{pack}

## Stage diagnostics (JSON)
{diags_json}

## stderr tail
{stderr_tail}

## Current contents of implicated files
{files_blob}

## Instructions
- Change ONLY what the diagnostics implicate for component '{comp_id}'. Do not restructure, rename, or regenerate unrelated content.
- Respond with the corrected files using this STRICT contract — one block per CHANGED file, full content:

FILE: <{namespace}/relative/path>
<full corrected file content>
END_FILE

- File names MUST stay under the '{namespace}/' namespace. Put NOTHING outside the FILE:/END_FILE blocks."""


def _build_repair_prompt(state: WorkflowState, req: Dict[str, Any], ws_dir: str) -> str:
    """Compose the constrained coder prompt for a single failed tofu stage."""
    # P1.2: CM component repairs get the tool-correct prompt; everything else
    # keeps the legacy OpenTofu template byte-identical below.
    _component = req.get("component")
    if isinstance(_component, dict) and _component.get("id"):
        return _build_cm_repair_prompt(state, req, ws_dir, _component)
    meta = state.get("metadata") or {}
    spec = meta.get("refined_spec")
    if spec is None:
        spec_str = "(none)"
    else:
        # P1.1: project CM components out of the tofu-only repair prompt.
        # Byte-identical to json.dumps for flat dict specs and str() for
        # non-dict specs (spec_components.coder_spec_text).
        from services.spec_components import coder_spec_text

        spec_str = coder_spec_text(spec)
    diags = req.get("diagnostics") or [
        {"severity": "error", "message": (req.get("stderr_tail") or "unknown error")[:STDERR_FALLBACK_BYTES]}
    ]
    diags_json = json.dumps(diags, indent=2)[:4000]
    stderr_tail = (req.get("stderr_tail") or "")[:STDERR_FALLBACK_BYTES]
    files_blob = _read_implicated_files(ws_dir, diags)
    stage = req.get("stage", "?")
    return f"""You are repairing OpenTofu code that failed the '{stage}' stage.

## Original specification
{spec_str}

## Stage diagnostics (JSON)
{diags_json}

## stderr tail
{stderr_tail}

## Current contents of implicated files
{files_blob}

## Instructions
- Change ONLY what the diagnostics implicate. Do not restructure, rename, or regenerate unrelated resources.
- Respond with the corrected files using this STRICT contract — one block per CHANGED file, full content:

FILE: <relative/path.tf>
<full corrected file content>
END_FILE

- Include every file you changed, in full. Put NOTHING outside the FILE:/END_FILE blocks."""


def _node_name_upper(node_name: str) -> str:
    """Uppercase a node name into its SessionState member name (validating->VALIDATING)."""
    return node_name.upper()


async def _node_coding(
    state: WorkflowState,
    agent_executor: Optional[Any] = None,
) -> Dict[str, Any]:
    """Generate code via AgentExecutor, then run format and init commands."""
    session_id = state.get("id", "")
    prompt = state.get("prompt", "")
    generated_code = state.get("generated_code", "")
    logger.info("Node: coding — generating code for session %s", session_id)

    # T5: load the approved diagram block ONCE per node run (not per retry
    # attempt). Lazy import avoids cycles (in-node import pattern already used
    # elsewhere in this module). The loader never raises; this except is
    # belt-and-braces only.
    approved_diagram: Optional[str] = None
    try:
        from services.diagram_context import load_approved_diagram_context

        approved_diagram = await load_approved_diagram_context(
            session_id, state.get("metadata")
        )
    except Exception as e:
        logger.info("approved diagram load errored for session %s: %s", session_id, e)
    if approved_diagram:
        logger.info(
            "Injecting approved diagram block (%d chars) into coder prompt for session %s",
            len(approved_diagram),
            session_id,
        )

    # Step 1: Generate code via AgentExecutor if available
    if agent_executor and prompt:
        import asyncio

        max_retries = 3
        retry_delays = [2, 5, 10]
        agent_result = None
        for attempt in range(max_retries):
            try:
                agent_result = await agent_executor.run_agent_task(
                    agent_type=AgentType.CODER,
                    session_id=session_id,
                    build_id=session_id,
                    iteration=1,
                    context={
                        "prompt": prompt,
                        "provider": state.get("metadata", {}).get("provider", "aws"),
                        "model": state.get("metadata", {}).get("model", "default"),
                        "refined_spec": state.get("metadata", {}).get("refined_spec"),
                        "model_config": state.get("metadata", {}).get("model_config"),
                        "approved_diagram": approved_diagram,
                    },
                )
                break
            except Exception as e:
                if attempt < max_retries - 1:
                    delay = retry_delays[attempt]
                    logger.warning(
                        "Agent task attempt %d failed, retrying in %ds: %s",
                        attempt + 1,
                        delay,
                        e,
                    )
                    await asyncio.sleep(delay)
                else:
                    logger.error(
                        "Agent task failed after %d attempts: %s",
                        max_retries,
                        e,
                        exc_info=True,
                    )
                    return _apply_agent_result(
                        state, {"success": False, "error": str(e)}
                    )

        if agent_result:
            if (
                not agent_result.get("success", True)
                or agent_result.get("status") == "failed"
            ):
                error_msg = agent_result.get(
                    "error", "Agent task failed with unknown error"
                )
                logger.error(
                    f"AgentExecutor failed for session {session_id}: {error_msg}"
                )
                return _apply_agent_result(
                    state, {"success": False, "error": error_msg}
                )

            files = agent_result.get("result", {}).get("files", [])
            if files:
                generated_code = json.dumps(files)
                logger.info(
                    "AgentExecutor generated %d files for session %s",
                    len(files),
                    session_id,
                )
            else:
                logger.warning(
                    "AgentExecutor returned no files for session %s", session_id
                )
                return _apply_agent_result(
                    state, {"success": False, "error": "Agent returned no files"}
                )

    # Coding successful — the graph continues into the verifying phases.
    # Reset ALL validation-cursor state: fresh code means the previous round's
    # stage_cursor/stage_attempts/diagnostic_hashes/repair_count are stale.
    # Without this, a re-approved session resumes the validating node at the
    # OLD failed stage (e.g. 'validate'), skipping fmt+init — and validate
    # then fails with "Missing required provider" because init never ran.
    return {
        "generated_code": generated_code,
        "status": SessionState.CODING.value,
        "retry_count": state.get("retry_count", 0),
        "error_message": None,  # clear any prior error from a previous attempt
        "stage_cursor": {},
        "stage_attempts": {},
        "diagnostic_hashes": {},
        "repair_count": 0,
        "repair_request": {},
    }


async def _node_git_push(state: WorkflowState) -> Dict[str, Any]:
    """Push generated code to git repository."""
    logger.info("Node: git_push session %s", state.get("id"))
    acs = _make_iac_state(state)

    agent = GitAgent()
    await agent.initialize(acs)
    result = await agent.execute()
    await agent.cleanup()

    if not result["success"]:
        return _apply_agent_result(state, result)

    # Git push succeeded — move to CI trigger
    return {"status": SessionState.GIT_PUSH.value}


async def _node_ci_trigger(state: WorkflowState) -> Dict[str, Any]:
    """Trigger CI pipeline via provider API."""
    logger.info("Node: ci_trigger session %s", state.get("id"))
    acs = _make_iac_state(state)

    agent = CICIAgent(mode="trigger")
    await agent.initialize(acs)
    result = await agent.execute()

    if not result["success"]:
        return _apply_agent_result(state, result)

    # Store the CI run ID for monitoring
    ci_run_id = result.get("result", {}).get("ci_run_id")
    update: Dict[str, Any] = {"status": SessionState.CI_TRIGGER.value}
    if ci_run_id:
        if not isinstance(state.get("metadata"), dict):
            update["metadata"] = {}
        else:
            update["metadata"] = dict(state.get("metadata", {}))
        update["metadata"]["ci_run_id"] = ci_run_id
    return update


async def _node_ci_monitor(state: WorkflowState) -> Dict[str, Any]:
    """Monitor CI pipeline results."""
    logger.info("Node: ci_monitor session %s", state.get("id"))
    acs = _make_iac_state(state)

    # Get the CI run ID from metadata
    metadata = state.get("metadata", {})
    if isinstance(metadata, dict):
        acs.retry_feedback = metadata.get("ci_run_id")  # reuse for transport

    agent = CICIAgent(mode="monitor")
    await agent.initialize(acs)
    result = await agent.execute()

    if not result["success"]:
        error_class = result.get("error_class")
        if error_class == ErrorClass.RETRYABLE:
            # CI still running — signal to retry monitoring
            return {"status": SessionState.CI_MONITOR.value}
        return _apply_agent_result(state, result)

    return {"status": SessionState.CI_MONITOR.value}


async def _node_human_review(state: WorkflowState) -> Dict[str, Any]:
    """Escalate to human reviewer."""
    logger.info("Node: human_review session %s", state.get("id"))
    return {"status": SessionState.HUMAN_REVIEW.value}


async def _node_clarify(
    state: WorkflowState,
    event_broadcast: Optional["EventBroadcastService"] = None,
) -> Dict[str, Any]:
    """Run ClarifyAgent — LLM analyzes prompt, asks questions or produces spec."""
    session_id = state.get("id", "")
    logger.info("Node: clarify session %s", session_id)
    acs = _make_iac_state(state)

    # Extract model_config from state metadata if available
    model_config = (
        state.get("metadata", {}).get("model_config")
        if isinstance(state.get("metadata"), dict)
        else None
    )

    # If model_config is missing or doesn't have an API key, try to load from DB
    if (
        not model_config
        or not model_config.get("api_key")
        or model_config.get("api_key") == "dummy"
    ):
        try:
            from app_factory import db_provider

            user_id = state.get("user_id")
            metadata = state.get("metadata", {})
            if isinstance(metadata, dict):
                project_id = metadata.get("project_id")
                provider = metadata.get("provider", "openai")

                if user_id and project_id is not None:
                    configs = await db_provider.list_model_configs(user_id, project_id)
                    for cfg in configs:
                        if cfg.get("provider") == provider:
                            config_dict = cfg.get("config", {})
                            temp = float(cfg.get("temperature", 70)) / 100.0
                            model_config = {
                                "provider": cfg.get("provider", "custom"),
                                "model_name": cfg.get("model_name"),
                                "api_key": cfg.get("api_key", "dummy"),
                                "base_url": config_dict.get("base_url"),
                                "max_tokens": cfg.get("max_tokens", 8192),
                                "temperature": temp,
                                "timeout": cfg.get("timeout", 120),
                            }
                            break
        except Exception as e:
            logger.warning(
                f"Failed to fetch model config from DB in _node_clarify: {e}"
            )

    agent = ClarifyAgent()
    await agent.initialize(acs, model_config=model_config)
    result = await agent.execute()
    await agent.cleanup()

    if not result.get("success"):
        # Check if failure is due to clarification questions (not an error)
        questions = result.get("questions")
        message = result.get("message")
        options = result.get("options", [])
        if questions or message:
            if event_broadcast:
                event_broadcast.broadcast_clarify_question(
                    session_id, questions or [message], options=options
                )
            meta = state.get("metadata", {}) or {}
            if not isinstance(meta, dict):
                meta = {}

            # Add the first generated question to clarification_history so it's not lost
            history = meta.get("clarification_history", [])
            history.append(
                {
                    "role": "assistant",
                    "content": message or (questions[0] if questions else ""),
                    "options": options,
                }
            )
            meta["clarification_history"] = history

            meta["retry_feedback"] = json.dumps(
                {
                    "message": message or (questions[0] if questions else ""),
                    "options": options,
                }
            )
            return {"status": SessionState.HUMAN_REVIEW.value, "metadata": meta}
        return _apply_agent_result(state, result)

    # Store refined spec in metadata for downstream nodes
    spec = result.get("result", {}).get("refined_spec")
    update: Dict[str, Any] = {"status": SessionState.HUMAN_REVIEW.value}
    if spec:
        meta = state.get("metadata", {}) or {}
        if not isinstance(meta, dict):
            meta = {}
        meta["refined_spec"] = spec
        update["metadata"] = meta
    if event_broadcast:
        event_broadcast.broadcast_clarify_complete(session_id, has_spec=bool(spec))
        if spec:
            event_broadcast.broadcast_human_review(
                session_id,
                reason="Please review the generated specification",
                refined_spec=spec,
            )

    # T3/BUG(t_e554d388): enqueue diagram generation once a spec exists.
    # Shared helper so BOTH clarify-completion paths trigger it (this graph
    # node + POST /api/clarify/answer in main.py). The helper lazy-imports
    # celery_worker (avoids the import cycle) and swallows enqueue failures
    # so they can never break the clarify gate.
    from services.diagram_trigger import maybe_enqueue_diagram

    maybe_enqueue_diagram(session_id, spec)

    return update


async def _node_fail(state: WorkflowState) -> Dict[str, Any]:
    """Terminal failure state."""
    logger.warning("Node: fail — session %s", state.get("id"))
    return {"status": SessionState.FAILED.value}


async def _node_end(state: WorkflowState) -> Dict[str, Any]:
    """Terminal success node — marks the session COMPLETED."""
    logger.info("Node: end — session %s completed", state.get("id"))
    return {"status": SessionState.COMPLETED.value, "route_hint": ""}


# Routing functions — return the next node name based on current state value


def _route_after_coding(state: WorkflowState) -> str:
    """After coding: validating, unless retry bounds or FAILED status."""
    if _get_status_str(state) == SessionState.FAILED.value:
        return "fail"
    if state.get("retry_count", 0) >= state.get("max_iterations", 5):
        return "fail"
    return "validating"


_ADVANCE_TARGETS = {
    "validating": "planning",
    "planning": "applying",
    # P2.1: applying -> configuring -> verifying -> testing (CM legs). Legacy
    # non-composite sessions skip-routing applies straight to "testing" via
    # _route_after_applying (byte-identical observable sequence).
    "applying": "configuring",
    "configuring": "verifying",
    "verifying": "testing",
    "testing": "end",
}


def _route_after_stage_node(node_name: str) -> Callable[[WorkflowState], str]:
    """Router for factory-built stage nodes; decision travels in state['route_hint']."""

    def router(state: WorkflowState) -> str:
        hint = state.get("route_hint") or "advance"
        if hint == "human_review":
            return "human_review"
        if hint == "fail":
            return "fail"
        if hint == "repair":
            return "repair"
        if hint == "rerun":
            return node_name
        return _ADVANCE_TARGETS[node_name]

    return router


def _route_after_applying(state: WorkflowState) -> str:
    """After apply: composite sessions detour into the CM legs; everyone else
    keeps applying -> testing DIRECTLY (P2.1 deterministic skip-routing keeps
    the legacy phase sequence and edge set byte-identical)."""
    hint = state.get("route_hint") or "advance"
    if hint == "human_review":
        return "human_review"
    if hint == "fail":
        return "fail"
    if hint == "repair":
        return "repair"
    if hint == "rerun":
        return "applying"
    try:
        from services.spec_components import is_composite_spec

        meta = state.get("metadata") or {}
        if is_composite_spec(meta.get("refined_spec")):
            return "configuring"
    except Exception:  # noqa: BLE001 - detection faults take the legacy path
        logger.debug("composite detection failed after applying", exc_info=True)
    return "testing"


def _route_after_cm_leg(node_name: str) -> Callable[[WorkflowState], str]:
    """Router for CM leg nodes (P2.1): advance | human_review | fail only.

    No LLM repair for CM legs — converge mutates remote state; a failure is
    escalated, never auto-repaired (mirrors CmStageAgent doctrine).
    """

    def router(state: WorkflowState) -> str:
        hint = state.get("route_hint") or "advance"
        if hint == "human_review":
            return "human_review"
        if hint == "fail":
            return "fail"
        return _ADVANCE_TARGETS[node_name]

    return router


def _route_after_repair(state: WorkflowState) -> str:
    """After repair: back to the cursor node, or escalate when bounds hit."""
    hint = state.get("route_hint")
    if hint == "human_review":
        return "human_review"
    if hint == "fail":
        return "fail"
    # Hard safety net — the stage node reports an exhausted budget (with a
    # reason) before this ever trips, so the escalation stays diagnosable.
    if state.get("repair_count", 0) > MAX_SESSION_REPAIRS:
        return "human_review"
    cursor = state.get("stage_cursor") or {}
    node = cursor.get("node")
    if node in ("validating", "planning", "applying", "testing"):
        return node
    return "human_review"


def _route_after_clarify(state: WorkflowState) -> str:
    """After clarify, go to human_review (questions), coding (spec ready), or fail."""
    status = state.get("status", "")
    if status == SessionState.HUMAN_REVIEW.value:
        return "human_review"
    if status == SessionState.FAILED.value:
        return "fail"
    return "coding"


# Node dispatch table

_NODE_MAP = {
    "clarify": _node_clarify,
    "coding": _node_coding,
    "git_push": _node_git_push,
    "ci_trigger": _node_ci_trigger,
    "ci_monitor": _node_ci_monitor,
    "human_review": _node_human_review,
    "fail": _node_fail,
    "end": _node_end,
}


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=30),
    reraise=True,
    retry=retry_if_exception_type(Exception),
)
async def _retry_upload_artifact(**kwargs: Any) -> None:
    """Upload a single artifact to MinIO with retry.

    Decorated with tenacity so transient MinIO/network failures
    are retried automatically before propagating the exception.
    """
    persister = kwargs.pop("persister")
    await persister.upload_artifact(**kwargs)


class WorkflowOrchestrator:
    """LangGraph-based workflow orchestrator.

    Builds a StateGraph DAG from the existing state machine VALID_TRANSITIONS
    and provides run() and resume() methods for workflow execution with
    checkpoint persistence via PostgresSaver.
    """

    def __init__(
        self,
        postgres_url: Optional[str] = None,
        event_broadcast: Optional[EventBroadcastService] = None,
        agent_executor: Optional[Any] = None,
        finalizer: Optional[Callable] = None,
        tofu_runner: Optional[Any] = None,
    ):
        self._broadcast = event_broadcast or EventBroadcastService()
        self._agent_executor = agent_executor
        self._tofu_runner = tofu_runner if tofu_runner is not None else TofuRunner()
        self._graph = self._build_graph()
        self._checkpoint_url = postgres_url
        self._finalizer = finalizer

    # ------------------------------------------------------------------
    # Node wrapper — broadcasts phase transitions
    # ------------------------------------------------------------------

    def _wrap_node(self, node_func: Any, node_name: str) -> Any:
        """Wrap a node function to broadcast status transitions."""

        async def _wrapped(state: WorkflowState) -> Dict[str, Any]:
            old_status = state.get("status")
            updates = await node_func(state)
            new_status = updates.get("status", old_status)
            session_id = state.get("id", "")

            error_message = updates.get("error_message")
            if error_message and new_status == SessionState.FAILED.value:
                self._broadcast.broadcast_session_failed(session_id, error_message)

            if old_status and new_status and old_status != new_status:
                self._broadcast.broadcast_phase_transition(
                    session_id,
                    old_status,
                    new_status,
                )
                logger.debug(
                    "Broadcast phase_transition: %s → %s (session %s)",
                    old_status,
                    new_status,
                    session_id,
                )

            return updates

        return _wrapped

    def _wrap_coding_node(
        self,
        node_func: Callable,
        agent_executor: Optional[Any],
    ) -> Callable:
        """Wrap the coding node with agent_executor injected."""

        async def _wrapped(state: WorkflowState) -> Dict[str, Any]:
            old_status = state.get("status")
            updates = await node_func(state, agent_executor=agent_executor)
            new_status = updates.get("status", old_status)
            session_id = state.get("id", "")

            if old_status and new_status and old_status != new_status:
                self._broadcast.broadcast_phase_transition(
                    session_id,
                    old_status,
                    new_status,
                )
                logger.debug(
                    "Broadcast phase_transition: %s → %s (session %s)",
                    old_status,
                    new_status,
                    session_id,
                )

            return updates

        return _wrapped

    def _wrap_clarify_node(
        self,
        node_func: Callable,
        event_broadcast: Optional["EventBroadcastService"],
    ) -> Callable:
        """Wrap the clarify node with event_broadcast injected."""

        async def _wrapped(state: WorkflowState) -> Dict[str, Any]:
            old_status = state.get("status") or "CREATED"
            session_id = state.get("id", "")

            # Proactively broadcast transition to CLARIFY phase
            if self._broadcast:
                try:
                    self._broadcast.broadcast_phase_transition(
                        session_id,
                        old_status,
                        "CLARIFY",
                    )
                    logger.debug(
                        "Broadcast proactive phase_transition: %s → CLARIFY (session %s)",
                        old_status,
                        session_id,
                    )
                except Exception:
                    pass

            updates = await node_func(state, event_broadcast=event_broadcast)
            new_status = updates.get("status", old_status)

            if new_status and "CLARIFY" != new_status:
                self._broadcast.broadcast_phase_transition(
                    session_id,
                    "CLARIFY",
                    new_status,
                )
                logger.debug(
                    "Broadcast phase_transition: CLARIFY → %s (session %s)",
                    new_status,
                    session_id,
                )

            return updates

        return _wrapped

    # ------------------------------------------------------------------
    # VFY-1.1 verify/repair loop nodes
    # ------------------------------------------------------------------

    def _make_stage_node(
        self,
        node_name: str,
        stages: tuple,
        allow_repair: bool,
    ) -> Callable:
        """Build a node that runs tofu stages in order with repair/escalation routing.

        On entry, resumes from metadata cursor when it points at this node
        (so a repair re-runs only the failed stage, not the whole sequence).
        Writes its decision into state['route_hint']:
          advance | rerun | repair | human_review | fail
        """
        ok_status = SessionState[_node_name_upper(node_name)].value  # validating->VALIDATING etc.

        async def _node(state: WorkflowState) -> Dict[str, Any]:
            session_id = state.get("id", "")
            meta = dict(state.get("metadata") or {})
            attempts = dict(state.get("stage_attempts") or {})
            hashes = {k: list(v) for k, v in (state.get("diagnostic_hashes") or {}).items()}
            cursor = dict(state.get("stage_cursor") or {})
            validation_results = dict(state.get("validation_results") or {})

            seq = list(stages)
            # P1.2: per-component CM pseudo-stages (validating node ONLY).
            # Flat/opentofu-only specs normalize to zero CM components and the
            # sequence stays byte-identical. The namespace map is recomputed
            # with a FRESH `seen` dict over normalized-component order — the
            # same deterministic-by-position algorithm the coder run uses, so
            # the mapping matches byte-for-byte (parity pinned in tests).
            cm_components: Dict[str, Dict[str, Any]] = {}
            # P3.1: declared output contracts (CM components whose targets carry a
            # non-empty selector). Non-empty ⇒ final pseudo-stage appended after
            # the per-component checks; empty ⇒ legacy sequence stays byte-identical.
            contract_targets: List[Dict[str, Any]] = []
            if node_name == "validating":
                try:
                    from services.coder_prompt_packs import component_namespace
                    from services.spec_components import CM_TOOLS, normalize_spec

                    _norm = normalize_spec(meta.get("refined_spec"))
                    _comps = _norm.get("components") if isinstance(_norm, dict) else None
                    if isinstance(_comps, list) and _comps:
                        _seen: Dict[str, int] = {}
                        for _comp in _comps:
                            if not isinstance(_comp, dict):
                                continue
                            _ns = component_namespace(_comp, _seen)
                            if _comp.get("tool") in CM_TOOLS:
                                _cid = _comp.get("id")
                                if isinstance(_cid, str) and _cid:
                                    cm_components[f"cm:{_cid}"] = {
                                        "component": _comp,
                                        "namespace": _ns,
                                    }
                                    # P3.1: collect declared selectors — the tfstate→
                                    # inventory contract this node enforces last.
                                    _tgts = _comp.get("targets")
                                    _sel = (
                                        _tgts.get("selector")
                                        if isinstance(_tgts, dict) else None
                                    )
                                    if isinstance(_sel, str) and _sel.strip():
                                        contract_targets.append({
                                            "id": _cid,
                                            "tool": _comp.get("tool"),
                                            "selector": _sel.strip(),
                                        })
                        if cm_components:
                            seq.extend(cm_components.keys())
                        if contract_targets:
                            seq.append(CONTRACT_OUTPUTS_STAGE)
                except Exception as e:  # noqa: BLE001 - never break the legacy lane
                    logger.warning(
                        "%s: CM stage extension failed for session %s: %s",
                        node_name, session_id, e,
                    )
                    cm_components = {}
                    contract_targets = []
            start = 0
            if cursor.get("node") == node_name and cursor.get("stage") in seq:
                start = seq.index(cursor["stage"])

            def _escalate(
                reason: str,
                dest: str = "human_review",
                gate: Optional[str] = None,
            ) -> Dict[str, Any]:
                status = (
                    SessionState.HUMAN_REVIEW.value
                    if dest == "human_review"
                    else SessionState.FAILED.value
                )
                update: Dict[str, Any] = {
                    "status": status,
                    "route_hint": dest,
                    "escalation_reason": reason,
                    "stage_attempts": attempts,
                    "diagnostic_hashes": hashes,
                    "metadata": meta,
                    # Escalation TERMINATES the run: a stage_cursor stamped by
                    # the failing stage must not leak into a later resumed run
                    # (post-plan-gate resumes route START→planning WITHOUT
                    # passing CODING, where _node_coding's cursor reset never
                    # runs).
                    "stage_cursor": {},
                }
                # Gate-aware pause stamping: lets the finalizer record WHICH
                # gate we paused at so the frontend renders the matching
                # review screen (approve→spec-loop fix). ALWAYS write the key:
                # a resumed run's checkpoint may still carry a STALE label from
                # an earlier pause (e.g. plan_approval); omitting the key would
                # let the finalizer treat that stale value as this pause's
                # explicit label and render the wrong review screen. Empty
                # string = "no explicit label" -> the finalizer derives "other"
                # from the escalation reason.
                update["pending_human_gate"] = gate or ""
                return update

            if node_name in ("planning", "validating"):
                # VFY-3.2 parity with the applying node: when simulation is
                # enabled and the operator intent targets Floci, the tofu
                # stages MUST run against the same transformed stack apply
                # will use. Without this, validate/plan dial real AWS with
                # dummy credentials (STS 403) AND reject resources Floci does
                # not emulate at all (the transform comments those out plus
                # prunes their dangling references). transform_stack is
                # documented idempotent, so re-running it in later nodes is
                # safe.
                try:
                    import asyncio

                    from services import sim_profiles

                    if sim_profiles.sim_enabled():
                        ws_dir = _session_workspace_dir(session_id)
                        policy = await sim_profiles.resolve_policy(session_id)
                        if policy.sim_target == "floci":
                            report = await asyncio.to_thread(
                                sim_profiles.transform_stack,
                                ws_dir,
                                policy.floci_endpoint,
                            )
                            logger.info(
                                "%s node: floci transform applied for session %s "
                                "(kept=%d skipped=%d)",
                                node_name,
                                session_id,
                                len(report.get("resources_kept", [])),
                                len(report.get("resources_skipped", [])),
                            )
                except Exception as e:  # noqa: BLE001 - fail closed, diagnosable
                    logger.warning("%s sim-guard failed for %s: %s", node_name, session_id, e)
                    return _escalate(f"{node_name} sim-guard failed: {e}")

            if node_name == "applying":
                # VFY-2.2 human gate: refuse to apply without an approved plan record.
                try:
                    from services import plan_pipeline
                    from human_loop.approval_service import ApprovalService
                    entry = plan_pipeline.get_cached_plan(session_id)
                    latest_sha = entry.get("sha256") if isinstance(entry, dict) else None
                    if latest_sha is None:
                        latest_sha = await plan_pipeline.latest_plan_sha_from_db(session_id)
                    gate_ok, gate_reason = await ApprovalService().check_apply_gate(
                        session_id, latest_sha
                    )
                    if not gate_ok:
                        logger.info("Applying node gated for session %s: %s", session_id, gate_reason)
                        return _escalate(
                            f"apply blocked by plan gate: {gate_reason}",
                            gate="plan_approval",
                        )
                except Exception as e:
                    logger.warning("plan gate check failed for session %s: %s", session_id, e)
                    return _escalate(  # FAIL CLOSED
                        f"plan gate check failed: {e}",
                        gate="plan_approval",
                    )

                # VFY-3.2 sim guard: refuse apply unless sim_target=floci + sim enabled;
                # transform profile rewrites provider overrides and must pass validate.
                # NOTE: this deliberately SUPERSEDES the VFY-2.2 assumption that plan
                # approval alone unlocks apply — an apply now additionally requires the
                # simulation target (docs/TOFU_VERIFY_LOOP_PLAN.md §6: "apply refuses
                # unless sim_target=floci"), so legacy plan-gate expectations that an
                # approved plan is sufficient no longer hold.
                # DEVIATION: services.sim_profiles' sync filesystem helpers are wrapped in
                # asyncio.to_thread, but `asyncio` is NOT imported at module scope in this
                # file (it is imported locally elsewhere), hence the local import here.
                try:
                    import asyncio

                    from services import sim_profiles

                    ws_dir = _session_workspace_dir(session_id)
                    analysis = await asyncio.to_thread(sim_profiles.analyze_stack, ws_dir)
                    policy = await sim_profiles.resolve_policy(session_id)
                    profile = sim_profiles.decide_profile(policy, analysis)
                    refusal = sim_profiles.apply_guard(policy, profile)
                    if refusal:
                        logger.info("Applying node sim-guarded for session %s: %s",
                                    session_id, refusal)
                        return _escalate(f"simulated apply blocked: {refusal}")
                    if profile.transform:
                        report = await asyncio.to_thread(
                            sim_profiles.transform_stack, ws_dir, policy.floci_endpoint
                        )
                        vres = await self._tofu_runner.run(session_id, "validate", attempt=1)
                        if not (vres is not None and vres.ok):
                            return _escalate(
                                "transformed config failed tofu validate; apply refused")
                        try:
                            self._broadcast.broadcast_sim_update(session_id, {
                                "profile": profile.id,
                                "skipped": report.get("resources_skipped", []),
                                "kept_count": len(report.get("resources_kept", []))})
                        except Exception:
                            pass
                except Exception as e:
                    logger.warning("sim guard failed for session %s: %s", session_id, e)
                    return _escalate(f"sim guard failed: {e}")   # FAIL CLOSED

            for idx in range(start, len(seq)):
                stage = seq[idx]
                attempt_no = attempts.get(stage, 0) + 1
                attempts[stage] = attempt_no
                self._broadcast.broadcast_stage_started(session_id, stage, attempt_no)

                sr: Optional[StageResult] = None
                infra_error = ""
                cm_entry = cm_components.get(stage)
                contract_mode = stage == CONTRACT_OUTPUTS_STAGE and bool(contract_targets)
                if contract_mode:
                    # P3.1: cross-artifact output-contract gate — NO TofuRunner.
                    # Resolves every declared CM selector against `output "..."`
                    # blocks in the generated .tf sources (root + tofu/ layouts).
                    # A fail synthesizes a StageResult and falls through to the
                    # SAME shared failure machinery as cm:<id>: classification,
                    # attempt budget, identical-hash escalation, repair request
                    # and cursor. The repair_request deliberately carries NO
                    # "component" key ⇒ _build_repair_prompt keeps the legacy
                    # OpenTofu template (golden-pinned) for this stage.
                    import asyncio as _asyncio

                    from services.output_contract import check_output_contract

                    ws_dir = _session_workspace_dir(session_id)
                    try:
                        ccheck = await _asyncio.to_thread(
                            check_output_contract, Path(ws_dir), contract_targets
                        )
                    except Exception as e:  # noqa: BLE001 - checker never raises by contract
                        logger.exception("Output contract checker raised for stage %s", stage)
                        _close_repair_metric(meta, stage, resolved=False)
                        return _escalate(f"output contract check crashed for '{stage}': {e}")

                    self._broadcast.broadcast_stage_finished(
                        session_id, stage, ccheck.verdict in ("pass", "skip"),
                        ccheck.duration_ms,
                        0 if ccheck.verdict in ("pass", "skip") else 1,
                    )
                    _c_diags = ccheck.diagnostics()
                    if _c_diags:
                        self._broadcast.broadcast_diagnostics(
                            session_id, stage, len(_c_diags), _c_diags[:20]
                        )
                    # Persisted record (UI/attribution parity with cm:<id> stages).
                    _c_rec = ccheck.records()
                    _c_rec["stage"] = stage
                    _c_rec["attempt"] = attempt_no
                    validation_results[stage] = _c_rec
                    if ccheck.verdict == "pass":
                        # VFY-4.2 parity: a repaired contract stage that now passes
                        # concludes its repair loop as resolved.
                        _close_repair_metric(meta, stage, resolved=True)
                        continue
                    if ccheck.verdict == "skip":
                        logger.warning(
                            "stage %s: output contract check skipped for session %s: %s",
                            stage, session_id, ccheck.warning,
                        )
                        _close_repair_metric(meta, stage, resolved=True)
                        continue
                    if ccheck.verdict == "error":
                        # Inconclusive I/O fault — escalated to human_review,
                        # NEVER routed to LLM repair (component_validator doctrine).
                        _close_repair_metric(meta, stage, resolved=False)
                        return _escalate(
                            f"output contract check inconclusive for '{stage}': "
                            f"{(ccheck.warning or '')[:300]}"
                        )
                    # verdict == "fail": synthesize a StageResult and fall through
                    # to the EXISTING failure machinery unchanged.
                    sr = StageResult(
                        stage=stage,
                        attempt=attempt_no,
                        exit_code=1,
                        ok=False,
                        stdout_tail="",
                        stderr_tail=ccheck.summary_message(),
                        duration_ms=ccheck.duration_ms,
                        diagnostics=_c_diags,
                        artifacts={
                            "violations": [v.to_dict() for v in ccheck.violations],
                            "outputs_found": list(ccheck.outputs_found),
                        },
                        log_ref=None,
                    )
                elif cm_entry is not None:
                    # P1.2: per-component static validation — NO TofuRunner.
                    # DEVIATION note: `asyncio` is imported locally per this
                    # file's established pattern (module scope stays lean).
                    import asyncio as _asyncio

                    from services.component_validator import validate_component

                    _comp = cm_entry["component"]
                    _ns = cm_entry["namespace"]
                    ws_dir = _session_workspace_dir(session_id)
                    try:
                        check = await _asyncio.to_thread(
                            validate_component, Path(ws_dir), _comp, _ns
                        )
                    except Exception as e:  # noqa: BLE001 - validator never raises by contract
                        logger.exception("Component validator raised for stage %s", stage)
                        _close_repair_metric(meta, stage, resolved=False)
                        return _escalate(f"component validation crashed for '{stage}': {e}")

                    self._broadcast.broadcast_stage_finished(
                        session_id, stage, check.verdict in ("pass", "skip"),
                        check.duration_ms, check.exit_code,
                    )
                    if check.diagnostics:
                        self._broadcast.broadcast_diagnostics(
                            session_id, stage, len(check.diagnostics), check.diagnostics[:20]
                        )
                    # Enriched record for UI/attribution (persisted validation_results).
                    validation_results[stage] = {
                        "stage": stage,
                        "attempt": attempt_no,
                        "component_id": check.component_id,
                        "tool": check.tool,
                        "namespace": check.namespace,
                        "verdict": check.verdict,
                        "mode": check.mode,
                        "warning": check.warning,
                        "exit_code": check.exit_code,
                        "ok": check.verdict in ("pass", "skip"),
                        "diagnostics": list(check.diagnostics),
                        "stderr_tail": check.output_tail,
                        "duration_ms": check.duration_ms,
                    }
                    if check.verdict == "pass":
                        # VFY-4.2 parity: a repaired CM stage that now passes
                        # concludes its repair loop as resolved.
                        _close_repair_metric(meta, stage, resolved=True)
                        continue
                    if check.verdict == "skip":
                        # Skip-with-WARNING never hard-fails (constraint 4).
                        logger.warning(
                            "stage %s: component validation skipped for session %s: %s",
                            stage, session_id, check.warning,
                        )
                        _close_repair_metric(meta, stage, resolved=True)
                        continue
                    if check.verdict == "error":
                        # Inconclusive infra fault — escalated to human_review,
                        # NEVER routed to LLM repair (an infra fault is not a
                        # code defect).
                        _close_repair_metric(meta, stage, resolved=False)
                        return _escalate(
                            f"component validation inconclusive for '{check.component_id}' "
                            f"({check.tool}): {(check.warning or check.output_tail)[:300]}"
                        )
                    # verdict == "fail": synthesize a StageResult and fall through
                    # to the EXISTING failure machinery unchanged — classification,
                    # attempt budget, identical-diagnostic escalation, repair
                    # request and cursor all key off the "cm:<id>" stage string.
                    sr = StageResult(
                        stage=stage,
                        attempt=attempt_no,
                        exit_code=check.exit_code if check.exit_code is not None else 1,
                        ok=False,
                        stdout_tail="",
                        stderr_tail=check.output_tail,
                        duration_ms=check.duration_ms,
                        diagnostics=list(check.diagnostics),
                        artifacts={
                            "component_id": check.component_id,
                            "tool": check.tool,
                            "namespace": check.namespace,
                            "mode": check.mode,
                            "warning": check.warning,
                        },
                        log_ref=None,
                    )
                else:
                    try:
                        sr = await self._tofu_runner.run(session_id, stage, attempt=attempt_no)
                    except Exception as e:  # runner raises only on hostile args/unsupported cmds
                        infra_error = str(e)
                        logger.exception("TofuRunner raised for session %s stage %s", session_id, stage)

                    if sr is not None:
                        self._broadcast.broadcast_stage_finished(
                            session_id, stage, sr.ok, sr.duration_ms, sr.exit_code
                        )
                        if sr.diagnostics:
                            self._broadcast.broadcast_diagnostics(
                                session_id, stage, len(sr.diagnostics), sr.diagnostics[:20]
                            )
                        validation_results[stage] = sr.to_dict()

                ok = bool(sr is not None and sr.ok)
                if ok:
                    # VFY-4.2: a previously-repaired stage that now passes
                    # concludes its repair loop as resolved.
                    _close_repair_metric(meta, stage, resolved=True)
                    continue

                # ---------------- failure path ----------------
                # Under `-json` stages, tofu reports errors on STDOUT and
                # leaves stderr empty — fall back to the parsed diagnostic
                # messages so the repair prompt (and escalation reasons) are
                # never blind.
                diag_blob = "; ".join(
                    str(d.get("message", "")) for d in ((sr.diagnostics if sr is not None else []) or []) if d.get("message")
                )
                err_text = (
                    (sr.stderr_tail if sr is not None else "") or diag_blob or infra_error
                )
                diagnostics = (sr.diagnostics if sr is not None else []) or []
                klass = _classify_stage_failure(err_text, diagnostics)

                if attempts[stage] > MAX_STAGE_ATTEMPTS:
                    _close_repair_metric(meta, stage, resolved=False)
                    return _escalate(
                        f"stage '{stage}' failed {attempts[stage]} times (budget {MAX_STAGE_ATTEMPTS})"
                    )
                if klass == ErrorClass.HUMAN_REQUIRED:
                    _close_repair_metric(meta, stage, resolved=False)
                    return _escalate(f"stage '{stage}' failure requires human intervention: {err_text[:300]}")
                if klass == ErrorClass.RETRYABLE:
                    # Transient infra issue: re-run the SAME stage without LLM.
                    return {
                        "status": ok_status,
                        "route_hint": "rerun",
                        "stage_attempts": attempts,
                        "diagnostic_hashes": hashes,
                        "stage_cursor": {"node": node_name, "stage": stage},
                        "validation_results": validation_results,
                        "metadata": meta,
                        "error_message": None,
                    }
                if not allow_repair:
                    _close_repair_metric(meta, stage, resolved=False)
                    return _escalate(f"stage '{stage}' failed and automated repair is disabled for this node")
                if state.get("repair_count", 0) >= MAX_SESSION_REPAIRS:
                    _close_repair_metric(meta, stage, resolved=False)
                    return _escalate(f"session repair budget exhausted ({MAX_SESSION_REPAIRS})")

                diag_hash = _diagnostics_hash(diagnostics, err_text)
                hist = hashes.setdefault(stage, [])
                if hist and hist[-1] == diag_hash:
                    _close_repair_metric(meta, stage, resolved=False)
                    return _escalate(
                        f"no progress: identical diagnostics detected twice for stage '{stage}'"
                    )
                hist.append(diag_hash)

                meta["repair_request"] = {
                    "stage": stage,
                    "node": node_name,
                    "attempt": attempt_no,
                    "error_class": klass.name,
                    "diagnostics": diagnostics,
                    "stderr_tail": (err_text or "")[-STDERR_FALLBACK_BYTES:],
                }
                if cm_entry is not None:
                    # P1.2: name the failing component for tool-correct routing.
                    meta["repair_request"]["component"] = {
                        "id": cm_entry["component"].get("id"),
                        "tool": cm_entry["component"].get("tool"),
                        "namespace": cm_entry["namespace"],
                    }
                # VFY-4.2: mark the stage as having an OPEN repair loop; it is
                # concluded (resolved=true/false) when the stage later succeeds
                # or this node escalates.
                repaired = meta.get("repaired_stages") or []
                if stage not in repaired:
                    repaired.append(stage)
                meta["repaired_stages"] = repaired
                return {
                    "status": ok_status,
                    "route_hint": "repair",
                    "stage_attempts": attempts,
                    "diagnostic_hashes": hashes,
                    "stage_cursor": {"node": node_name, "stage": stage},
                    "repair_request": meta["repair_request"],
                    "validation_results": validation_results,
                    "metadata": meta,
                    "error_message": None,  # recoverable failure — NOT a session failure
                }

            # -------- all stages in this node succeeded --------
            meta.pop("repair_request", None)
            update: Dict[str, Any] = {
                "status": ok_status,
                "route_hint": "advance",
                "stage_attempts": attempts,
                "diagnostic_hashes": hashes,
                "stage_cursor": {},
                "repair_request": {},
                "validation_results": validation_results,
                "metadata": meta,
                "error_message": None,
            }
            if node_name == "planning":
                snapshot = validation_results.get("plan") or {}
                if isinstance(snapshot, dict) and snapshot.get("artifacts"):
                    update["plan"] = json.dumps(snapshot.get("artifacts", {}))

                # VFY-2.2: full plan pipeline — parse show JSON, MinIO + tofu_artifacts
                # rows, cache, plan_ready broadcast. Best-effort: never breaks the graph.
                try:
                    from services import plan_pipeline
                    desc = await plan_pipeline.persist_plan_for_session(
                        session_id, self._tofu_runner, broadcaster=self._broadcast,
                        attempt=attempts.get("plan", 1),
                    )
                    if desc:
                        logger.info("plan_ready persisted for session %s: %s", session_id,
                                    desc.get("resource_summary"))
                except Exception as e:
                    logger.warning("plan pipeline failed for session %s (non-fatal): %s", session_id, e)
            return update

        return _node

    def _make_cm_leg_node(self, kind: str) -> Callable:
        """P2.1: build a configuration-management leg node ("converge"/"verify").

        Composite sessions (spec spans infra AND configuration management):
        APPLY → configuring(converge) → verifying → testing. Non-composite
        sessions: SILENT pass-through — NO status change and NO broadcasts
        (≥ the legacy phase sequence stays byte-identical). Failures escalate
        to human_review with a dual-layer message; there is NO LLM repair for
        CM legs (converge mutates remote state). No stage_cursor involvement.
        """
        node_name = "configuring" if kind == "converge" else "verifying"
        ok_status = (
            SessionState.CONFIGURING.value
            if kind == "converge"
            else SessionState.VERIFYING.value
        )

        async def _node(state: WorkflowState) -> Dict[str, Any]:
            session_id = state.get("id", "")
            meta = dict(state.get("metadata") or {})
            spec = meta.get("refined_spec")

            def _silent_skip(reason: str) -> Dict[str, Any]:
                logger.debug(
                    "CM leg '%s': session %s skipped (%s) - silent pass-through",
                    node_name, session_id, reason,
                )
                return {"route_hint": "advance"}

            try:
                from services.spec_components import is_composite_spec

                composite = is_composite_spec(spec)
            except Exception as exc:  # noqa: BLE001 - never mutate a legacy walk
                logger.warning(
                    "CM leg '%s': composite detection failed for %s: %s",
                    node_name, session_id, exc,
                )
                composite = False
            if not composite:
                return _silent_skip("not a composite spec")

            from services import cm_runner
            from services import cm_stages
            from services.spec_components import resolve_cm_tool

            stage_label = cm_stages.STAGE_BY_KIND.get(kind, kind)

            # Best-effort project election (fallback source only; the approved
            # spec wins). Offline/DB-outage contexts degrade to "none".
            elected = "none"
            project_id = str(meta.get("project_id") or "")
            try:
                from db.db_provider import db_provider

                job = await db_provider.get_generation_job(session_id)
                if isinstance(job, dict):
                    project_id = str(job.get("project_id") or project_id)
                    try:
                        from routers.pipeline import _resolve_project_cm_tool

                        elected = str(
                            await _resolve_project_cm_tool(job.get("project_id"))
                            or "none"
                        )
                    except Exception:  # noqa: BLE001 - election is optional here
                        elected = "none"
            except Exception as exc:  # noqa: BLE001 - offline harnesses land here
                logger.debug(
                    "CM leg '%s': job/election lookup unavailable for %s: %s",
                    node_name, session_id, exc,
                )

            tool = resolve_cm_tool(spec, elected)
            if tool == "none":
                # Defense in depth: a composite spec always derives a tool.
                return _silent_skip("no CM tool derivable")
            if not str(project_id or "").strip():
                return {
                    "status": SessionState.HUMAN_REVIEW.value,
                    "route_hint": "human_review",
                    "escalation_reason": (
                        f"{node_name}: no project_id resolvable for the "
                        f"{stage_label} stage (session {session_id})"
                    ),
                }

            ws_dir = _session_workspace_dir(session_id)
            import time as _time

            self._broadcast.broadcast_stage_started(session_id, stage_label, 1)
            started = _time.monotonic()
            try:
                from agents import cm_stage_agent

                adapter = cm_stages.current_adapter()
                if adapter is None:
                    raise RuntimeError(
                        "no database adapter - configuration-management state "
                        "is unavailable"
                    )
                binding, run = await cm_stage_agent.run_cm_stage(
                    adapter,
                    str(project_id),
                    session_id,
                    tool,
                    ws_dir,
                    kind,
                    broadcaster=self._broadcast,
                    spec=spec,
                )
            except Exception as exc:  # noqa: BLE001 - escalate, never repair
                logger.exception(
                    "CM leg '%s' crashed for session %s", node_name, session_id
                )
                self._broadcast.broadcast_stage_finished(
                    session_id, stage_label, False, 0, None
                )
                return {
                    "status": SessionState.HUMAN_REVIEW.value,
                    "route_hint": "human_review",
                    "escalation_reason": (
                        f"{node_name} stage crashed: {type(exc).__name__}: {exc} "
                        "(composite session: infrastructure APPLIED, "
                        f"configuration NOT {stage_label}d)"
                    ),
                }
            duration_ms = int((_time.monotonic() - started) * 1000)
            status = str((run or {}).get("status") or "")
            ok = status == cm_runner.STATUS_SUCCEEDED
            self._broadcast.broadcast_stage_finished(
                session_id,
                stage_label,
                ok,
                duration_ms,
                (run or {}).get("exit_code"),
            )
            if not ok:
                error = str(
                    (run or {}).get("error")
                    or f"{kind} run finished with status {status or 'unknown'}"
                )
                return {
                    "status": SessionState.HUMAN_REVIEW.value,
                    "route_hint": "human_review",
                    "escalation_reason": (
                        f"{node_name} run did not succeed: {error} "
                        "(composite session: infrastructure APPLIED, "
                        f"configuration NOT {stage_label}d; rollback scope "
                        "spans BOTH layers)"
                    ),
                }
            logger.info(
                "CM leg '%s' succeeded for session %s (tool=%s)",
                node_name, session_id, tool,
            )
            return {
                "status": ok_status,
                "route_hint": "advance",
                "error_message": None,
            }

        return _node

    def _make_repair_node(self) -> Callable:
        """LLM self-repair: coder agent fixes only diagnosed files, writes them to the
        workspace, then routes back to the stage recorded in stage_cursor."""

        async def _node(state: WorkflowState) -> Dict[str, Any]:
            session_id = state.get("id", "")
            req = dict(state.get("repair_request") or {})
            stage = req.get("stage", "")
            n = state.get("repair_count", 0) + 1
            meta = dict(state.get("metadata") or {})
            self._broadcast.broadcast_repair_attempt(session_id, n, stage)
            logger.info("Node: repair #%d for session %s stage '%s'", n, session_id, stage)

            def _bail(reason: str) -> Dict[str, Any]:
                return {
                    "status": SessionState.HUMAN_REVIEW.value,
                    "route_hint": "human_review",
                    "escalation_reason": f"repair aborted: {reason}",
                    "repair_count": n,
                    "repair_request": {},
                    "metadata": meta,
                }

            if self._agent_executor is None:
                return _bail("no coder agent available")

            ws_dir = _session_workspace_dir(session_id)
            prompt = _build_repair_prompt(state, req, ws_dir)

            model_config = meta.get("model_config")
            if isinstance(model_config, dict):
                model_config = dict(model_config)
                model_config["temperature"] = 0.2  # lowered for repair calls (plan §5)

            repair_context: Dict[str, Any] = {
                "prompt": prompt,
                "provider": meta.get("provider", "aws"),
                "model": meta.get("model", "default"),
                "refined_spec": meta.get("refined_spec"),
                "model_config": model_config,
                "retry_feedback": json.dumps(
                    {"stage": stage, "diagnostics": req.get("diagnostics", [])}
                ),
                "repair": True,
            }
            # P1.2 (additive): CM component repairs also carry the tool-correct
            # coder system prompt pack; legacy tofu repairs keep the exact
            # legacy context key set (no new keys).
            _comp_req = req.get("component")
            if isinstance(_comp_req, dict) and _comp_req.get("tool"):
                try:
                    from services.coder_prompt_packs import get_system_prompt

                    repair_context["system_prompt"] = get_system_prompt(_comp_req["tool"])
                except ValueError:
                    pass  # unknown tool — the user-prompt pack embed already covers routing
            # P3.1 (additive): the output-contract stage repair carries the
            # named-outputs convention ON TOP of the legacy OpenTofu pack, so
            # the coder knows WHY the outputs are missing. Scoped to the
            # contract stage ONLY — every other repair keeps its exact legacy
            # context key set.
            if stage == CONTRACT_OUTPUTS_STAGE and "system_prompt" not in repair_context:
                try:
                    from services.coder_prompt_packs import get_system_prompt

                    repair_context["system_prompt"] = get_system_prompt(
                        "opentofu", require_named_outputs=True
                    )
                except ValueError:  # pragma: no cover - "opentofu" always resolves
                    pass
            try:
                result = await self._agent_executor.run_agent_task(
                    agent_type=AgentType.CODER,
                    session_id=session_id,
                    build_id=session_id,
                    iteration=n,
                    context=repair_context,
                )
            except Exception as e:
                logger.exception("Repair agent raised for session %s", session_id)
                return _bail(f"repair agent raised: {e}")

            if not result or not result.get("success", True) or result.get("status") == "failed":
                err = (result or {}).get("error", "unknown")
                return _bail(f"repair agent failed: {err}")

            files = (result.get("result") or {}).get("files") or []
            if not files:
                return _bail("repair agent returned no files")

            # Write returned files into the workspace (traversal-safe)
            root = Path(ws_dir).resolve()
            written: List[Dict[str, Any]] = []
            sim_skipped: List[str] = []
            for f in files:
                name = str(f.get("name") or "").strip()
                content = f.get("content")
                if not name or content is None:
                    continue
                rel = Path(name)
                if rel.name in _SIM_OWNED_ARTIFACTS:
                    logger.warning(
                        "Repair agent returned sim-owned artifact %r for session %s "
                        "— skipping (services/sim_profiles owns it)", name, session_id
                    )
                    sim_skipped.append(name)
                    continue
                if rel.is_absolute() or ".." in rel.parts:
                    logger.warning("Skipping unsafe repair file name: %r", name)
                    continue
                dest = (root / rel).resolve()
                if root not in dest.parents:
                    logger.warning("Skipping escaping repair file name: %r", name)
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(str(content), encoding="utf-8")
                written.append(
                    {"name": name, "content": str(content), "language": f.get("language", "hcl")}
                )
            if not written:
                if sim_skipped:
                    return _bail(
                        "repair produced no writable files (only simulation-owned "
                        "artifacts: %s)" % ", ".join(sorted(set(sim_skipped)))
                    )
                return _bail("repair produced no writable files")

            # Merge written files into generated_code (overwrite by name)
            gc = state.get("generated_code", "")
            existing: List[Any] = []
            if gc:
                try:
                    parsed = json.loads(gc)
                    existing = parsed if isinstance(parsed, list) else []
                except (json.JSONDecodeError, TypeError):
                    existing = [{"name": "main.tf", "content": gc, "language": "hcl"}]
            by_name = {
                f.get("name"): f for f in existing if isinstance(f, dict) and f.get("name")
            }
            for wf in written:
                by_name[wf["name"]] = wf

            meta.pop("repair_request", None)
            meta["last_repair"] = {"n": n, "stage": stage, "files": [w["name"] for w in written]}
            return {
                "status": SessionState.CODING.value,  # regeneration semantics: route back through CODING
                "generated_code": json.dumps(list(by_name.values())),
                "repair_count": n,
                "current_iteration": state.get("current_iteration", 0) + 1,
                "repair_request": {},
                "route_hint": "back_to_stage",
                "metadata": meta,
                "error_message": None,
            }

        return _node

    # ------------------------------------------------------------------
    # Graph construction
    # ------------------------------------------------------------------

    def _build_graph(self) -> StateGraph:
        """Build the LangGraph StateGraph from VALID_TRANSITIONS."""
        graph = StateGraph(WorkflowState)

        # Static nodes from _NODE_MAP (coding/clarify get special injections)
        for node_func in _NODE_MAP.values():
            name = node_func.__name__.replace("_node_", "")
            if name == "coding":
                graph.add_node(
                    name,
                    self._wrap_coding_node(node_func, self._agent_executor),  # type: ignore[arg-type]
                )
            elif name == "clarify":
                graph.add_node(
                    name,
                    self._wrap_clarify_node(node_func, self._broadcast),  # type: ignore[arg-type]
                )
            else:
                graph.add_node(name, self._wrap_node(node_func, name))

        # Factory-built tofu stage nodes (VFY-1.1): validating runs fmt->init->validate,
        # planning runs plan, applying runs apply, testing re-validates post-apply.
        graph.add_node(
            "validating",
            self._wrap_node(self._make_stage_node("validating", VERIFY_SEQUENCE, True), "validating"),
        )
        graph.add_node(
            "planning", self._wrap_node(self._make_stage_node("planning", ("plan",), True), "planning")
        )
        graph.add_node(
            "applying", self._wrap_node(self._make_stage_node("applying", ("apply",), True), "applying")
        )
        graph.add_node(
            "testing", self._wrap_node(self._make_stage_node("testing", ("validate",), False), "testing")
        )
        # P2.1 CM legs between applying and testing (composite sessions only;
        # non-composite sessions skip-route past them silently).
        graph.add_node(
            "configuring", self._wrap_node(self._make_cm_leg_node("converge"), "configuring")
        )
        graph.add_node(
            "verifying", self._wrap_node(self._make_cm_leg_node("verify"), "verifying")
        )
        graph.add_node("repair", self._wrap_node(self._make_repair_node(), "repair"))

        # START -> conditionally route to clarify or coding. A THIRD target
        # exists for post-plan-gate resumes: when the previous run already
        # produced validated code AND an approved plan, re-running CODING
        # would mint a NEW plan sha and the apply gate would reject it forever
        # (approved-sha vs fresh-sha mismatch loop). Such sessions route
        # straight to PLANNING: same sandbox code -> identical plan -> gate
        # passes -> apply proceeds.
        def _route_start(state: WorkflowState) -> str:
            metadata = state.get("metadata", {})
            if isinstance(metadata, dict):
                if metadata.get("skip_coding"):
                    return "planning"
                if metadata.get("skip_clarify"):
                    return "coding"
            return "clarify"

        graph.add_conditional_edges(
            START,
            _route_start,
            {"clarify": "clarify", "coding": "coding", "planning": "planning"},
        )

        # Conditional edges for all non-terminal states
        _wire_conditional_edges(graph)

        return graph

    def _default_route(self, node: str) -> str:
        """Happy-path successor of a node. Mirrors _wire_conditional_edges (parity-tested)."""
        _next = {
            "start": "clarify",
            "clarify": "coding",
            "coding": "validating",
            "validating": "planning",
            "planning": "applying",
            "applying": "configuring",
            "configuring": "verifying",
            "verifying": "testing",
            "testing": "end",
            "end": END,
            "git_push": "ci_trigger",
            "ci_trigger": "ci_monitor",
            "ci_monitor": "end",
        }
        return _next.get(node, "fail")

    # ------------------------------------------------------------------
    # Execution
    # ------------------------------------------------------------------

    async def run(
        self,
        session_id: str,
        prompt: str,
        model_config: Optional[Dict[str, Any]] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Execute a new workflow from START to a terminal state.

        Args:
            session_id: Session UUID.
            prompt: User's natural language request.
            model_config: Model configuration dict (provider, model_name, api_key, etc.).
            **kwargs: Additional state fields (build_id, user_id, git_repo_url, etc.)
        """
        initial_state: Dict[str, Any] = {
            "id": session_id,
            "prompt": prompt,
            "status": SessionState.CREATED.value,
            "current_iteration": 0,
            "max_iterations": kwargs.get("max_iterations", 5),
            "retry_count": 0,
            **{k: v for k, v in kwargs.items() if k in WorkflowState.__annotations__},
        }

        if model_config:
            if "metadata" not in initial_state:
                initial_state["metadata"] = {}
            initial_state["metadata"]["model_config"] = model_config

        app = self._graph.compile(
            checkpointer=await get_checkpointer_async(self._checkpoint_url)
        )
        config: Dict[str, Any] = {"configurable": {"thread_id": session_id}}

        try:
            result = await app.ainvoke(initial_state, config=config)  # type: ignore[call-overload]
            logger.info(
                "Workflow run completed for session %s: status=%s",
                session_id,
                result.get("status"),
            )
            # Finalize: delegate to external finalizer if provided, else use built-in
            if self._finalizer:
                await self._finalizer(session_id, result)
            else:
                await self._finalize(session_id, result)
            return {"session_id": session_id, "state": result}
        except Exception:
            logger.exception("Workflow run failed for session %s", session_id)
            # Do NOT call _finalize on failure — the Celery worker's fallback
            # path will update the DB with the correct status.  Writing
            # status=failed here races with the fallback's status=completed.
            return {
                "session_id": session_id,
                "state": {
                    "status": SessionState.FAILED.value,
                    "error": "execution_failed",
                },
            }

    async def resume(
        self, session_id: str, thread_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """Resume a workflow from its last checkpoint.

        Args:
            session_id: Session UUID (used as thread_id by default).
            thread_id: Optional override for checkpoint lookup.
        """
        tid = thread_id or session_id
        app = self._graph.compile(
            checkpointer=await get_checkpointer_async(self._checkpoint_url)
        )
        config: Dict[str, Any] = {"configurable": {"thread_id": tid}}

        try:
            # Get the latest state from checkpoint
            result = await app.aget_state(config=config)  # type: ignore[arg-type]
            if not result.values:
                return {"session_id": session_id, "error": "no_checkpoint_found"}

            logger.info(
                "Resuming workflow for session %s (thread_id=%s)", session_id, tid
            )
            # Resume execution from saved state
            final_state = await app.ainvoke(result.values, config=config)  # type: ignore[call-overload]
            logger.info(
                "Workflow resumed for session %s: status=%s",
                session_id,
                final_state.get("status"),
            )
            if self._finalizer:
                await self._finalizer(session_id, final_state)
            else:
                await self._finalize(session_id, final_state)
            return {"session_id": session_id, "state": final_state}
        except Exception:
            logger.exception("Workflow resume failed for session %s", session_id)
            return {"session_id": session_id, "error": "resume_failed"}

    def _reconstruct_state(self, persisted: Dict[str, Any]) -> Dict[str, Any]:
        """Bridge persistence layer state to LangGraph WorkflowState."""
        return {
            "messages": [],
            "id": persisted.get("id") or "",
            "build_id": persisted.get("build_id") or "",
            "user_id": persisted.get("user_id") or "",
            "prompt": persisted.get("prompt") or "",
            "status": persisted.get("status") or "",
            "current_iteration": persisted.get("current_iteration", 0),
            "max_iterations": persisted.get("max_iterations", 5),
            "retry_count": persisted.get("retry_count", 0),
            "git_repo_url": persisted.get("git_repo_url") or "",
            "git_branch": persisted.get("git_branch") or "",
            "ci_provider": persisted.get("ci_provider") or "",
            "ci_inputs": persisted.get("ci_inputs") or {},
            "generated_code": persisted.get("generated_code") or "",
            "validation_results": persisted.get("validation_results") or {},
            "plan": persisted.get("plan") or "",
            "metadata": persisted.get("metadata") or {},
        }

    def _parse_generated_code_to_files(self, generated_code: str) -> list:
        """Convert WorkflowState.generated_code (string) to generation_jobs.code format.

        If generated_code is a JSON array string, parse it directly.
        If raw text, wrap as [{name: 'main.tf', content: text, language: 'hcl'}].
        """
        if not generated_code:
            return []
        try:
            parsed = json.loads(generated_code)
            if isinstance(parsed, list):
                return parsed
        except (json.JSONDecodeError, TypeError):
            pass
        # Wrap raw text as single file
        return [{"name": "main.tf", "content": generated_code, "language": "hcl"}]

    async def _finalize(
        self,
        session_id: str,
        final_state: Dict[str, Any],
    ) -> None:
        """Update session status, write code to MinIO, emit events.

        Generated code is stored as objects in the MinIO 'artifacts' bucket.
        File content and metadata are persisted to the DB so the frontend
        status endpoint can serve them back.
        File metadata is stored back into final_state so the Celery worker
        can include it in its SESSION_COMPLETE broadcast.
        """
        status = final_state.get("status", SessionState.FAILED.value)
        generated_code = final_state.get("generated_code", "")

        logger.info(
            "Finalizing session %s with status=%s",
            session_id,
            status,
        )

        file_list: List[Dict[str, Any]] = []
        if generated_code:
            files = self._parse_generated_code_to_files(generated_code)

            # Upload each file to MinIO with retry
            try:
                from modules.artifact_store.artifact_persister import (
                    artifact_persister as persister,
                )

                for file_obj in files:
                    filepath = file_obj["name"]  # e.g. "modules/eks/main.tf"
                    content_bytes = file_obj["content"].encode("utf-8")
                    await _retry_upload_artifact(
                        persister=persister,
                        session_id=session_id,
                        iteration_num=1,
                        artifact_type="code",
                        filename=filepath,
                        content=content_bytes,
                    )
                    # Keep full file objects (with content) so the DB and
                    # frontend can serve them without a MinIO round-trip.
                    file_list.append(
                        {
                            "name": filepath,
                            "content": file_obj["content"],
                            "language": file_obj.get("language", "hcl"),
                            "size": len(content_bytes),
                        }
                    )
                logger.info(
                    "Uploaded %d file(s) to MinIO for session %s",
                    len(files),
                    session_id,
                )
            except Exception:
                logger.exception(
                    "Failed to upload artifacts to MinIO for session %s after retries",
                    session_id,
                )
                # Even if MinIO failed, still persist file content to DB
                for file_obj in files:
                    file_list.append(
                        {
                            "name": file_obj["name"],
                            "content": file_obj["content"],
                            "language": file_obj.get("language", "hcl"),
                        }
                    )

        # Update DB with status and full file objects (including content)
        try:
            from db.db_provider import db_provider
            from modules.workflow_engine.session_manager import session_manager

            error_msg = final_state.get("error_message")
            # Only propagate error to session state when the workflow actually failed.
            # MinIO upload failures during a COMPLETED workflow should not mark the
            # session as errored (the code is still saved to DB).
            is_failed = status not in (
                SessionState.COMPLETED.value,
                SessionState.HUMAN_REVIEW.value,
            )
            if error_msg and is_failed:
                try:
                    await session_manager.set_error(session_id, error_msg)
                except Exception as e:
                    logger.warning(
                        "Failed to set error on session %s: %s", session_id, str(e)
                    )

            # Force update the in-memory session status so WebSocket endpoint detects the terminal state
            try:
                session = await session_manager.get_session(session_id)
                if session:
                    if isinstance(status, str):
                        status_upper = status.upper()
                        if status_upper in ("COMPLETED", "COMPLETE"):
                            session.status = SessionState.COMPLETED
                        elif status_upper in ("FAILED", "FAIL"):
                            session.status = SessionState.FAILED
                        elif status_upper in SessionState.__members__:
                            session.status = SessionState[status_upper]
                        else:
                            session.status = SessionState.FAILED
                    elif isinstance(status, SessionState):
                        session.status = status
                    else:
                        session.status = SessionState.FAILED
            except Exception as e:
                logger.warning("Failed to update in-memory session status: %s", e)

            db_payload: Dict[str, Any] = {"status": status}
            # Persist generated code whenever we HAVE it, independent of the
            # terminal-vs-pause status.  A session that pauses at HUMAN_REVIEW
            # straight after CODING used to leave db_payload["code"] unset, so
            # GET /api/workflow/<sid>/code answered [] and the Monaco workspace
            # had nothing to display until (if ever) the run reached COMPLETED.
            if file_list:
                db_payload["code"] = file_list
            if error_msg:
                db_payload["error"] = error_msg

            meta = final_state.get("metadata")
            # Lost-update guard (kanban t_4a784ef9): the graph-state metadata
            # snapshot predates any DB-side stamps landed DURING this run
            # (diagram task, approve route). Never ship it wholesale and never
            # ship foreign-owned keys back — merge SQL-side instead so
            # concurrent writers' keys survive.
            safe_meta: Dict[str, Any] = {}
            if isinstance(meta, dict):
                for _k, _v in meta.items():
                    if _k.startswith(_FOREIGN_METADATA_PREFIXES) or _k in _FOREIGN_METADATA_KEYS:
                        continue
                    safe_meta[_k] = _v

            # Gate-aware pause stamping (approve→spec-loop fix): record WHICH
            # gate a HUMAN_REVIEW pause belongs to so the frontend can render
            # the plan-approval view instead of re-showing the SPEC panel.
            # Precedence: the stage node's explicit label wins; otherwise a
            # paused run WITH an escalation reason is "other", and a bare
            # question-less pause is the clarify/spec approval gate.
            if str(status).upper() == SessionState.HUMAN_REVIEW.value:
                _gate = final_state.get("pending_human_gate")
                if not _gate:
                    _gate = (
                        "other"
                        if final_state.get("escalation_reason")
                        else "spec_approval"
                    )
                safe_meta["pending_human_gate"] = _gate
                # The escalation reason lives only on graph state; stamp it
                # beside the gate so the status endpoint can surface it.
                if final_state.get("escalation_reason"):
                    safe_meta["escalation_reason"] = final_state["escalation_reason"]
                if _gate == "plan_approval":
                    try:
                        from services import plan_pipeline as _plan_pipeline

                        _plan_sha = await _plan_pipeline.latest_plan_sha_from_db(
                            session_id
                        )
                        if _plan_sha:
                            safe_meta["pending_plan_sha256"] = _plan_sha
                    except Exception:  # noqa: BLE001 - best-effort, never fatal
                        logger.debug(
                            "pending_plan_sha256 lookup failed for %s (non-fatal)",
                            session_id,
                        )

            await db_provider.update_generation_job(
                session_id,
                db_payload,
            )
            if safe_meta:
                try:
                    await db_provider.merge_generation_job_metadata(
                        session_id, safe_meta
                    )
                except Exception:
                    logger.warning(
                        "Metadata merge failed during finalize for session %s",
                        session_id,
                    )
        except Exception:
            logger.warning(
                "DB update failed during finalize for session %s", session_id
            )

        # GEN-BUG desync fix: persist the terminal/pause state to the
        # session_states table as well. The API process serves
        # /api/workflow/<sid>/status from its in-memory SessionManager;
        # without this the session stayed CODING forever after the worker
        # finished or failed.
        try:
            from db.adapters.persistence_adapter import persistence_adapter

            _upper = str(status).upper()
            if _upper in ("COMPLETED", "COMPLETE"):
                _mapped = SessionState.COMPLETED.value
            elif _upper in ("FAILED", "FAIL"):
                _mapped = SessionState.FAILED.value
            elif _upper in SessionState.__members__:
                _mapped = SessionState[_upper].value
            else:
                _mapped = SessionState.FAILED.value
            persistence_adapter.update_session_status(
                session_id=session_id,
                status=_mapped,
                error_message=final_state.get("error_message"),
            )
        except Exception as _sync_err:
            logger.warning(
                "Failed to sync session state for %s: %s", session_id, _sync_err
            )

        # Store file list in final_state for Celery worker to pick up
        final_state["generated_files"] = file_list

        # Emit completion/failure/review event to Redis pub/sub
        if status == SessionState.COMPLETED.value:
            self._broadcast.broadcast_session_complete(
                session_id, "success", files=file_list
            )
        elif status == SessionState.HUMAN_REVIEW.value:
            meta = final_state.get("metadata", {})
            refined_spec = meta.get("refined_spec") if isinstance(meta, dict) else None
            self._broadcast.broadcast_human_review(
                session_id,
                final_state.get("error_message")
                or final_state.get("escalation_reason")
                or "Waiting for human review",
                refined_spec=refined_spec,
            )
        else:
            self._broadcast.broadcast_session_failed(
                session_id, final_state.get("error_message", "Workflow failed")
            )


def _wire_conditional_edges(graph: StateGraph) -> StateGraph:
    """Wire the VFY-1.1 verify/repair topology.

    git_push/ci_trigger/ci_monitor remain REGISTERED but intentionally unwired:
    GitAgent requires a provisioned container (fatal without one) and the target
    architecture (docs/TOFU_VERIFY_LOOP_PLAN.md §3) terminates at testing -> end.
    They stay available for future wiring/resume compatibility.
    """
    # clarify: questions/spec-gate -> human_review; FAILED -> fail; else coding
    graph.add_conditional_edges(
        "clarify",
        _route_after_clarify,
        {"coding": "coding", "human_review": "human_review", "fail": "fail"},
    )
    # coding -> validating (retry-bounded)
    graph.add_conditional_edges(
        "coding", _route_after_coding, {"validating": "validating", "fail": "fail"}
    )

    # stage nodes: advance | rerun(self) | repair | human_review | fail
    for node_name in ("validating", "planning"):
        nxt = _ADVANCE_TARGETS[node_name]
        graph.add_conditional_edges(
            node_name,
            _route_after_stage_node(node_name),
            {
                nxt: nxt,
                "repair": "repair",
                node_name: node_name,
                "human_review": "human_review",
                "fail": "fail",
            },
        )
    # applying: same contract PLUS the P2.1 deterministic skip-routing target
    # "testing" (legacy non-composite sessions keep applying -> testing direct;
    # only composite specs detour through the CM legs). Both edges stay wired.
    graph.add_conditional_edges(
        "applying",
        _route_after_applying,
        {
            "configuring": "configuring",
            "testing": "testing",
            "repair": "repair",
            "applying": "applying",
            "human_review": "human_review",
            "fail": "fail",
        },
    )
    # P2.1 CM legs: advance | human_review | fail (no repair, no rerun).
    for cm_node in ("configuring", "verifying"):
        nxt = _ADVANCE_TARGETS[cm_node]
        graph.add_conditional_edges(
            cm_node,
            _route_after_cm_leg(cm_node),
            {
                nxt: nxt,
                "human_review": "human_review",
                "fail": "fail",
            },
        )
    # testing: no LLM repair (allow_repair=False) — advance to end
    graph.add_conditional_edges(
        "testing",
        _route_after_stage_node("testing"),
        {
            "end": "end",
            "testing": "testing",
            "human_review": "human_review",
            "fail": "fail",
        },
    )
    # repair: back to cursor node or escalate
    graph.add_conditional_edges(
        "repair",
        _route_after_repair,
        {
            "validating": "validating",
            "planning": "planning",
            "applying": "applying",
            "testing": "testing",
            "human_review": "human_review",
            "fail": "fail",
        },
    )
    # end / human_review / fail are sinks (no outgoing edges).
    return graph


def _get_status_str(state: WorkflowState) -> str:
    """Helper to safely extract the string value of the status."""
    status = state.get("status", "")
    return status.value if hasattr(status, "value") else str(status)
