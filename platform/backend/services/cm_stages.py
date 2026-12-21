# SPDX-License-Identifier: MPL-2.0
"""Reusable CONFIGURE / VERIFY stage orchestration (EVOLUTION-PLAN F1.3).

WHAT THIS MODULE OWNS
---------------------
F1.2 delivered the PRIMITIVES: :mod:`services.cm_runner` drives a pinned runner
container and persists every transition to ``cm_runs`` (migration 017), and
:mod:`routers.cm` exposes them over HTTP. F1.3 makes those primitives a PIPELINE
STAGE. This module is the seam that makes that possible without dragging FastAPI
into the engine:

* :func:`ensure_binding` - find-or-create the ``cm_bindings`` row a project's
  configuration management runs against, idempotently;
* :func:`update_binding` - refresh its inventory / config after the tofu outputs
  have been turned into hosts (:mod:`services.cm_inventory`);
* :func:`launch_inline_run` - persist a ``queued`` ``cm_runs`` row and execute it
  IN-PROCESS through :func:`services.cm_runner.execute_cm_run`;
* :func:`make_session_bridge` - translate runner events into ``WorkflowEvent``s
  on the PIPELINE's WebSocket channel, so a browser watching a deploy watches the
  converge too.

It is deliberately framework-free (no FastAPI, no ORM, plain SQL through the
duck-typed adapter) so the LangGraph ``WorkflowOrchestrator`` can adopt the exact
same functions later - the agentic engine is wired today, LangGraph is a
follow-up, and a stage that only one engine CAN use would be rewritten anyway.

WHY INLINE RATHER THAN CELERY
-----------------------------
The Celery tasks (``cm_converge`` / ``cm_verify``) publish on a channel keyed by
the RUN id, which detaches the logs from the pipeline session a user is watching.
Running in-process keeps the event loop responsive (``execute_cm_run`` dispatches
blocking work through ``asyncio.to_thread``) AND lands every log line on the
pipeline's own channel. It also matches the existing inline ``start_pipeline``
posture: the API process already runs the agentic engine end to end.

FOUR RULES THIS MODULE REFUSES TO BREAK
--------------------------------------
1. THE ROW PRECEDES THE WORK. ``cm_runs`` is written ``queued`` BEFORE the run is
   executed, mirroring :func:`routers.cm._launch_run`. A crash mid-await therefore
   leaves a VISIBLE ``queued`` row to investigate, never work that happened
   invisibly.
2. NO FAITH IN THE CACHE OF THE DATABASE. Bindings are re-read after a write, and
   a unique-violation race is resolved by re-reading rather than by generating a
   second binding.
3. SECRETS STAY POINTERS. Nothing here reads, copies or transmits a secret
   VALUE; ``secret_ref`` is an OpenBao path resolved at run time inside
   :func:`services.cm_runner`.
4. OBSERVERS NEVER BREAK A RUN. Every broadcast degrades to a log line: a dead
   Redis must not turn a healthy converge into a failed stage.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional

from services import cm_runner
from services.cm_runner import row_to_dict

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

#: Run kinds this module may launch. ``dry-run`` exists in the schema but is an
#: interactive API affordance, never a pipeline stage.
KIND_CONVERGE = "converge"
KIND_VERIFY = "verify"
LAUNCHABLE_KINDS = (KIND_CONVERGE, KIND_VERIFY)

#: Pipeline-stage labels used on the WebSocket wire (mirror PipelinePhase values).
STAGE_CONFIGURE = "configure"
STAGE_VERIFY = "verify"

STAGE_BY_KIND: Dict[str, str] = {
    KIND_CONVERGE: STAGE_CONFIGURE,
    KIND_VERIFY: STAGE_VERIFY,
}

#: Deterministic binding name for pipeline-driven runs. Fixed on purpose: the
#: point of :func:`ensure_binding` is that twenty deploys share ONE binding
#: instead of forking twenty slightly different truths.
PIPELINE_BINDING_NAME = "pipeline"

# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class CmStageRejected(ValueError):
    """The caller asked for something the schema forbids (bad kind, bad tool)."""


class CmStageUnavailable(RuntimeError):
    """The stage cannot proceed: no adapter, or the binding could not be settled.

    Distinct from a FAILED RUN: nothing was executed, so the agent escalates
    rather than reporting a container verdict.
    """


# ---------------------------------------------------------------------------
# Adapter plumbing (lazy + duck-typed, exactly like routers/cm.py)
# ---------------------------------------------------------------------------


def current_adapter() -> Optional[Any]:
    """Live DB adapter, or ``None`` when this process has no database."""
    try:
        from db.db_provider import db_provider  # imported lazily on purpose
    except Exception:  # noqa: BLE001 - any import fault degrades to "no db"
        logger.debug("db_provider unavailable - cm stages have no persistence")
        return None
    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        return None
    if not any(hasattr(adapter, verb) for verb in ("execute_query", "execute_command")):
        return None
    return adapter


async def _query(adapter: Any, sql: str, params: Dict[str, Any], *, write: bool = False) -> Any:
    """Run one statement through whichever verb the adapter exposes."""
    runner = getattr(adapter, "execute_query", None) or getattr(adapter, "execute_command", None)
    if write:
        runner = getattr(adapter, "execute_command", None) or getattr(adapter, "execute_query", None)
    if runner is None:
        raise RuntimeError("adapter exposes neither execute_query nor execute_command")
    result = runner(sql, params)
    if hasattr(result, "__await__"):
        result = await result
    return result


def _rows(result: Any) -> List[Any]:
    """Normalise a driver result into a list of rows (tolerant of shapes)."""
    if result is None:
        return []
    if isinstance(result, (list, tuple)):
        return list(result)
    fetch_all = getattr(result, "fetchall", None)
    if callable(fetch_all):
        try:
            return list(fetch_all())
        except TypeError:
            return []
    return [result]


def _is_unique_violation(exc: BaseException) -> bool:
    """Detect a UNIQUE-violation across the drivers this platform ships."""
    text = f"{type(exc).__name__} {exc}".lower()
    return "unique" in text or "duplicate key" in text or "uq_cm_bindings_project_name" in text


# ---------------------------------------------------------------------------
# Statement shapes (identical column order to routers/cm.py)
# ---------------------------------------------------------------------------

#: Kept BYTE-FOR-BYTE in step with ``routers.cm._BINDING_COLUMNS``: the two
#: modules read the same table through different doors, and a divergence here
#: would silently drop columns from every stage-driven binding (``row_to_dict``
#: fills absents with ``None`` rather than complaining). F1.5 adds the four
#: repository coordinates in the same position on both sides.
BINDING_COLUMNS = (
    "id",
    "project_id",
    "name",
    "cm_type",
    "inventory",
    "config",
    "secret_ref",
    "enabled",
    "repo_url",
    "repo_branch",
    "repo_subdir",
    "inventory_mode",
    "created_by",
    "created_at",
    "updated_at",
)

_FIND_BINDING_SQL = (
    "SELECT id, project_id, name, cm_type, inventory, config, secret_ref, enabled, "
    "repo_url, repo_branch, repo_subdir, inventory_mode, "
    "created_by, created_at, updated_at FROM cm_bindings "
    "WHERE project_id = %(project_id)s AND name = %(name)s LIMIT 1"
)

_INSERT_BINDING_SQL = (
    "INSERT INTO cm_bindings (id, project_id, name, cm_type, inventory, config, "
    "secret_ref, enabled, created_by) VALUES (%(id)s, %(project_id)s, %(name)s, "
    "%(cm_type)s, %(inventory)s::jsonb, %(config)s::jsonb, %(secret_ref)s, "
    "%(enabled)s, %(created_by)s) RETURNING "
    "id, project_id, name, cm_type, inventory, config, secret_ref, enabled, "
    "created_by, created_at, updated_at"
)

_UPDATE_BINDING_SQL = (
    "UPDATE cm_bindings SET inventory = %(inventory)s::jsonb, "
    "config = %(config)s::jsonb, updated_at = CURRENT_TIMESTAMP "
    "WHERE project_id = %(project_id)s AND id = %(binding_id)s"
)

_RUN_COLUMNS = (
    "id",
    "project_id",
    "binding_id",
    "kind",
    "status",
    "image",
    "exit_code",
    "summary",
    "celery_task_id",
    "error",
    "created_by",
    "started_at",
    "finished_at",
    "created_at",
)

_INSERT_RUN_SQL = (
    "INSERT INTO cm_runs (id, project_id, binding_id, kind, status, celery_task_id, "
    "created_by) VALUES (%(id)s, %(project_id)s, %(binding_id)s, %(kind)s, "
    "%(status)s, %(celery_task_id)s, %(created_by)s) RETURNING "
    "id, project_id, binding_id, kind, status, image, exit_code, summary, "
    "celery_task_id, error, created_by, started_at, finished_at, created_at"
)

_GET_RUN_SQL = (
    "SELECT id, project_id, binding_id, kind, status, image, exit_code, summary, "
    "celery_task_id, error, created_by, started_at, finished_at, created_at "
    "FROM cm_runs WHERE id = %(run_id)s"
)


# ---------------------------------------------------------------------------
# Payload shaping
# ---------------------------------------------------------------------------


def _as_mapping(value: Any) -> Dict[str, Any]:
    """Coerce a JSONB cell (possibly a JSON string on some drivers) to a dict."""
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, (bytes, bytearray)):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError:
            return {}
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return dict(parsed) if isinstance(parsed, Mapping) else {}
    return {}


def binding_view(row: Any) -> Dict[str, Any]:
    """Driver row -> binding dict (same keys :mod:`routers.cm` returns)."""
    record = row_to_dict(row, BINDING_COLUMNS)
    return {
        "id": record.get("id"),
        "project_id": record.get("project_id"),
        "name": record.get("name"),
        "cm_type": record.get("cm_type"),
        "inventory": _as_mapping(record.get("inventory")),
        "config": _as_mapping(record.get("config")),
        # A KV PATH is metadata, not a credential - echoing it is safe.
        "secret_ref": record.get("secret_ref"),
        "enabled": bool(record.get("enabled")),
        # F1.5 repository coordinates (migration 024); NULL pre-024.
        "repo_url": record.get("repo_url"),
        "repo_branch": record.get("repo_branch"),
        "repo_subdir": record.get("repo_subdir"),
        "inventory_mode": record.get("inventory_mode") or cm_runner.DEFAULT_INVENTORY_MODE,
        "created_by": record.get("created_by"),
        "created_at": record.get("created_at"),
        "updated_at": record.get("updated_at"),
    }


def run_view(row: Any) -> Dict[str, Any]:
    """Driver row -> run dict (same keys :mod:`routers.cm` returns)."""
    record = row_to_dict(row, _RUN_COLUMNS)
    return {
        "id": record.get("id"),
        "project_id": record.get("project_id"),
        "binding_id": record.get("binding_id"),
        "kind": record.get("kind"),
        "status": record.get("status"),
        "image": record.get("image"),
        "exit_code": record.get("exit_code"),
        "summary": _as_mapping(record.get("summary")),
        "celery_task_id": record.get("celery_task_id"),
        "error": record.get("error"),
        "created_by": record.get("created_by"),
        "started_at": record.get("started_at"),
        "finished_at": record.get("finished_at"),
        "created_at": record.get("created_at"),
    }


# ---------------------------------------------------------------------------
# Binding lifecycle
# ---------------------------------------------------------------------------


async def _fetch_binding(adapter: Any, project_id: str, name: str) -> Optional[Dict[str, Any]]:
    rows = _rows(
        await _query(adapter, _FIND_BINDING_SQL, {"project_id": project_id, "name": name})
    )
    return binding_view(rows[0]) if rows else None


async def ensure_binding(
    adapter: Any,
    project_id: str,
    cm_tool: str,
    *,
    name: Optional[str] = None,
    inventory: Optional[Mapping[str, Any]] = None,
    config_patch: Optional[Mapping[str, Any]] = None,
    created_by: Optional[str] = None,
) -> Dict[str, Any]:
    """Find-or-create the binding a project's pipeline runs against.

    Args:
        adapter: Duck-typed DB adapter (``execute_query`` / ``execute_command``).
        project_id: Owning project.
        cm_tool: One of :data:`services.cm_runner.SUPPORTED_CM_TYPES`.
        name: Binding name; defaults to :data:`PIPELINE_BINDING_NAME` so repeated
            deploys converge the SAME row instead of forking siblings.
        inventory: Desired inventory (merged over nothing - it REPLACES, because
            the tofu outputs are the current truth).
        config_patch: Shallow merge onto the stored ``config`` (argv overrides,
            playbook pointers, ...).
        created_by: Attribution stamped on newly created rows only.

    Returns:
        The binding dict as stored (authoritative, freshly read).

    Raises:
        CmStageRejected: unsupported tool or blank identifiers.
        CmStageUnavailable: no adapter, or the row could not be settled.
    """
    if adapter is None:
        raise CmStageUnavailable("no database adapter - cannot settle a cm binding")
    pid = str(project_id or "").strip()
    binding_name = str(name or PIPELINE_BINDING_NAME).strip()
    tool = str(cm_tool or "").strip().lower()
    if not pid or not binding_name:
        raise CmStageRejected("project_id and binding name are required")
    if tool not in cm_runner.SUPPORTED_CM_TYPES:
        raise CmStageRejected(
            f"unsupported cm_tool {cm_tool!r}; expected one of "
            f"{', '.join(cm_runner.SUPPORTED_CM_TYPES)}"
        )

    existing = await _fetch_binding(adapter, pid, binding_name)
    if existing is not None:
        desired_inventory = (
            dict(inventory) if inventory is not None else existing["inventory"]
        )
        desired_config = dict(existing["config"])
        desired_config.update(dict(config_patch or {}))
        if desired_inventory != existing["inventory"] or desired_config != existing["config"]:
            await _query(
                adapter,
                _UPDATE_BINDING_SQL,
                {
                    "project_id": pid,
                    "binding_id": existing["id"],
                    "inventory": json.dumps(desired_inventory),
                    "config": json.dumps(desired_config),
                },
                write=True,
            )
            refreshed = await _fetch_binding(adapter, pid, binding_name)
            return refreshed or existing
        return existing

    try:
        inserted = _rows(
            await _query(
                adapter,
                _INSERT_BINDING_SQL,
                {
                    "id": uuid.uuid4().hex,
                    "project_id": pid,
                    "name": binding_name,
                    "cm_type": tool,
                    "inventory": json.dumps(dict(inventory or {})),
                    "config": json.dumps(dict(config_patch or {})),
                    "secret_ref": None,
                    "enabled": True,
                    "created_by": created_by,
                },
                write=True,
            )
        )
    except Exception as exc:  # noqa: BLE001 - a concurrent creator wins the race
        if _is_unique_violation(exc):
            raced = await _fetch_binding(adapter, pid, binding_name)
            if raced is not None:
                logger.info(
                    "cm binding %s/%s appeared concurrently - adopting it",
                    pid,
                    binding_name,
                )
                return raced
        raise CmStageUnavailable(f"could not persist cm binding: {exc}") from exc

    if inserted:
        return binding_view(inserted[0])
    # The INSERT reported nothing: trust a re-read over optimism.
    settled = await _fetch_binding(adapter, pid, binding_name)
    if settled is None:
        raise CmStageUnavailable(
            f"cm binding {pid}/{binding_name} was not confirmed in storage"
        )
    return settled


async def update_binding(
    adapter: Any,
    project_id: str,
    binding: Mapping[str, Any],
    *,
    inventory: Optional[Mapping[str, Any]] = None,
    config_patch: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Refresh a binding's inventory / config, then return the stored truth.

    Passing neither is a no-op that still returns the current row, so callers can
    chain unconditionally.
    """
    if adapter is None:
        raise CmStageUnavailable("no database adapter - cannot update a cm binding")
    binding_id = str(binding.get("id") or "").strip()
    pid = str(project_id or binding.get("project_id") or "").strip()
    if not binding_id or not pid:
        raise CmStageRejected("binding id and project id are required")

    current = _as_mapping(binding.get("inventory"))
    config = _as_mapping(binding.get("config"))
    if inventory is not None:
        current = dict(inventory)
    if config_patch:
        config = dict(config)
        config.update(dict(config_patch))

    if inventory is not None or config_patch:
        await _query(
            adapter,
            _UPDATE_BINDING_SQL,
            {
                "project_id": pid,
                "binding_id": binding_id,
                "inventory": json.dumps(current),
                "config": json.dumps(config),
            },
            write=True,
        )

    rows = _rows(
        await _query(
            adapter, _FIND_BINDING_SQL, {"project_id": pid, "name": binding.get("name")}
        )
    )
    if rows:
        return binding_view(rows[0])
    # Fall back to the projected values when the re-read finds nothing (a fake
    # adapter that does not implement the finder, a lagging replica): the caller
    # still learns what it asked for, flagged rather than invented.
    return {
        "id": binding_id,
        "project_id": pid,
        "name": binding.get("name"),
        "cm_type": binding.get("cm_type"),
        "inventory": current,
        "config": config,
        "secret_ref": binding.get("secret_ref"),
        "enabled": bool(binding.get("enabled", True)),
        "created_by": binding.get("created_by"),
        "created_at": binding.get("created_at"),
        "updated_at": binding.get("updated_at"),
    }


# ---------------------------------------------------------------------------
# Inline execution
# ---------------------------------------------------------------------------


async def launch_inline_run(
    adapter: Any,
    project_id: str,
    binding: Mapping[str, Any],
    kind: str,
    created_by: Optional[str] = None,
    *,
    on_event: Optional[Callable[[str, Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Persist a ``queued`` run, execute it in-process, return the settled row.

    Ordering is the whole point: the ``cm_runs`` row is committed BEFORE
    :func:`services.cm_runner.execute_cm_run` is awaited, so a cancelled request,
    a killed pod or a docker outage still leaves an auditable row behind.

    Args:
        adapter: Duck-typed DB adapter.
        project_id: Owning project.
        binding: Binding dict as returned by :func:`ensure_binding`.
        kind: ``converge`` or ``verify`` (the CHECK in migration 017 allows
            ``dry-run`` too, but a pipeline never launches one).
        created_by: Attribution for the run row.
        on_event: Runner event hook (typically :func:`make_session_bridge`).

    Returns:
        The run row as stored afterwards, plus ``execution`` carrying the raw
        :func:`services.cm_runner.execute_cm_run` outcome.

    Raises:
        CmStageRejected: unusable kind / identifiers.
        CmStageUnavailable: no adapter, or the row could not be created.
    """
    if adapter is None:
        raise CmStageUnavailable("no database adapter - cannot launch a cm run")
    flavour = str(kind or "").strip().lower()
    if flavour not in LAUNCHABLE_KINDS:
        raise CmStageRejected(
            f"cannot launch a pipeline run of kind {kind!r}; expected one of "
            f"{', '.join(LAUNCHABLE_KINDS)}"
        )
    pid = str(project_id or "").strip()
    binding_id = str(binding.get("id") or "").strip()
    if not pid or not binding_id:
        raise CmStageRejected("project_id and binding id are required")

    run_id = uuid.uuid4().hex
    inserted = _rows(
        await _query(
            adapter,
            _INSERT_RUN_SQL,
            {
                "id": run_id,
                "project_id": pid,
                "binding_id": binding_id,
                "kind": flavour,
                "status": cm_runner.STATUS_QUEUED,
                # NULL on purpose: this run was never handed to a broker.
                "celery_task_id": None,
                "created_by": created_by,
            },
            write=True,
        )
    )
    queued = run_view(inserted[0]) if inserted else {
        "id": run_id,
        "project_id": pid,
        "binding_id": binding_id,
        "kind": flavour,
        "status": cm_runner.STATUS_QUEUED,
        "image": None,
        "exit_code": None,
        "summary": {},
        "celery_task_id": None,
        "error": None,
        "created_by": created_by,
        "started_at": None,
        "finished_at": None,
        "created_at": None,
    }

    execution = await cm_runner.execute_cm_run(run_id, on_event=on_event)

    rows = _rows(await _query(adapter, _GET_RUN_SQL, {"run_id": run_id}))
    settled = run_view(rows[0]) if rows else queued
    settled["execution"] = execution
    return settled


# ---------------------------------------------------------------------------
# WebSocket bridge
# ---------------------------------------------------------------------------


class SessionEventBridge:
    """Translates :mod:`services.cm_runner` events into pipeline WS frames.

    Events are published on the PIPELINE's session channel (not the run-id
    channel the Celery tasks use), which is what makes a converge observable to
    whoever is watching the deploy. Every publication degrades to a debug log:
    an observer outage must never fail a healthy stage.
    """

    def __init__(
        self,
        broadcaster: Any,
        session_id: str,
        *,
        stage: str = STAGE_CONFIGURE,
    ) -> None:
        self._broadcaster = broadcaster
        self._session_id = str(session_id or "")
        self.stage = str(stage or STAGE_CONFIGURE)
        self._announced = False
        #: Frames handed to the broadcaster - asserted by unit tests, and cheap
        #: enough to keep in memory for the lifetime of one stage.
        self.emitted: List[Dict[str, Any]] = []

    # -- publishing ---------------------------------------------------------
    def _publish(self, event_type: Any, data: Dict[str, Any]) -> None:
        """Send one frame, swallowing (but announcing) delivery failures."""
        payload = dict(data)
        payload.setdefault("stage", self.stage)
        try:
            from modules.workflow_engine.event_broadcast import (
                EventType,
                WorkflowEvent,
            )

            event = WorkflowEvent(
                event_type=getattr(EventType, event_type),
                session_id=self._session_id,
                data=payload,
            )
        except Exception as exc:  # noqa: BLE001 - no event vocabulary => no frames
            logger.debug("cm bridge cannot build a %s frame: %s", event_type, exc)
            return
        self.emitted.append(event.to_dict())
        try:
            self._broadcaster.broadcast(event)
        except Exception as exc:  # noqa: BLE001 - observers never break a run
            logger.debug("cm bridge dropped a %s frame: %s", event_type, exc)

    def announce(self) -> None:
        """Mark the stage as started (idempotent; safe to call repeatedly)."""
        if self._announced:
            return
        self._announced = True
        self._publish("STAGE_STARTED", {"stage": self.stage, "attempt": 1})

    # -- runner hook --------------------------------------------------------
    def __call__(self, event: str, payload: Optional[Dict[str, Any]] = None) -> None:
        """``on_event`` hook handed to :func:`services.cm_runner.execute_cm_run`."""
        data = dict(payload or {})
        kind = str(event or "")

        if kind == cm_runner.EVENT_LOG:
            # First sight of output announces the stage: a run that produces no
            # output at all still gets a STAGE_FINISHED, and a run that produces
            # output gets its banner before the first line.
            self.announce()
            self._publish(
                "LOG_ENTRY",
                {
                    "channel": data.get("channel") or "stdout",
                    "line": data.get("line", ""),
                    "run_id": data.get("run_id"),
                },
            )
            return

        if kind == cm_runner.EVENT_COMPLETE:
            self._finish(ok=True, data=data)
            self._publish(
                "SESSION_COMPLETE",
                {"status": "success", "run_id": data.get("run_id")},
            )
            return

        if kind == cm_runner.EVENT_FAILED:
            self._finish(ok=False, data=data)
            self._publish(
                "SESSION_FAILED",
                {"error": data.get("error") or "cm run failed", "run_id": data.get("run_id")},
            )
            return

        logger.debug("cm bridge ignoring unknown event %r", event)

    def _finish(self, *, ok: bool, data: Dict[str, Any]) -> None:
        self.announce()
        self._publish(
            "STAGE_FINISHED",
            {
                "stage": self.stage,
                "ok": ok,
                "duration_ms": data.get("duration_ms", 0),
                "exit_code": data.get("exit_code"),
                "run_id": data.get("run_id"),
            },
        )


def make_session_bridge(
    broadcaster: Any,
    session_id: str,
    *,
    stage: str = STAGE_CONFIGURE,
) -> SessionEventBridge:
    """Build a runner ``on_event`` that republishes onto the pipeline channel.

    Args:
        broadcaster: Anything exposing ``broadcast(WorkflowEvent)`` - typically an
            :class:`~modules.workflow_engine.event_broadcast.EventBroadcastService`.
        session_id: The PIPELINE session id (never the run id): this is the
            channel a browser is already subscribed to.
        stage: Stage label for the frames (``configure`` / ``verify``).
    """
    return SessionEventBridge(broadcaster, session_id, stage=stage)


# ---------------------------------------------------------------------------
# Convenience: the whole stage in one coroutine
# ---------------------------------------------------------------------------


async def run_stage(
    adapter: Any,
    *,
    project_id: str,
    cm_tool: str,
    kind: str,
    inventory: Optional[Mapping[str, Any]] = None,
    config_patch: Optional[Mapping[str, Any]] = None,
    created_by: Optional[str] = None,
    on_event: Optional[Callable[[str, Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Settle the binding, then launch the run - the reusable stage recipe.

    Exists so a second engine (LangGraph) adopts F1.3 by calling ONE function
    instead of reimplementing the ensure-then-launch sequence.
    """
    binding = await ensure_binding(
        adapter,
        project_id,
        cm_tool,
        inventory=inventory,
        config_patch=config_patch,
        created_by=created_by,
    )
    return await launch_inline_run(
        adapter,
        project_id,
        binding,
        kind,
        created_by,
        on_event=on_event,
    )


# ---------------------------------------------------------------------------
# Card T5 — CM stage execution (stage -> argv table + run_cm_stage)
# ---------------------------------------------------------------------------
#
# WHAT THIS SECTION OWNS
# ----------------------
# The kanban CM tracks (constants/stagePipelines.ts: ansible syntax-check ->
# lint -> check -> deploy, chef cookstyle -> test -> converge, puppet
# validate -> plan -> apply) execute through ONE server-side seam:
# :func:`run_cm_stage`. It deliberately bypasses ``execute_cm_run`` (whose
# argv comes from the binding's config, not from a named catalog stage) and
# drives :func:`services.cm_runner.run_stream` DIRECTLY, keeping every F1.3
# rule intact: the ``cm_runs`` row precedes the work, events degrade silently,
# and NO code path in this file can report success that was not observed.
#
# HONESTY IS STRUCTURAL, NOT POLITE:
#  * the availability gate checks each stage's program against
#    :data:`services.cm_runner.IMAGE_BUNDLED_PROGRAMS` BEFORE any DB write or
#    container spawn - chef `test` (inspec) is refused here on purpose; the
#    pinned chef image bundles libraries only (card t_7b5f8634), so there is
#    no CLI to run and no fake success will ever be produced for it;
#  * an execution outcome travels in the RETURNED dict (`ok` derived from the
#    observed exit code), never as a synthesized HTTP-style success;
#  * timeouts are failures, always, regardless of exit code.


#: Execution modes for a catalog stage entry.
CM_STAGE_MODE_CONTAINER = "container"
CM_STAGE_MODE_SANDBOX = "sandbox_deploy"
CM_STAGE_MODE_UNAVAILABLE = "unavailable"

#: THE single stage -> argv source of truth (card T5). Each entry carries:
#:   argv           - the exact argv vector (workspace-relative, argv-only);
#:   kind           - ``verify`` (look-only) or ``converge`` (mutating); the
#:                    migration-017 CHECK also allows ``dry-run`` but no stage
#:                    maps to it, and because T5 bypasses ``execute_cm_run``
#:                    no drift-ledger rows are written despite kind='verify';
#:   ok_exit_codes  - the exit codes that mean SUCCESS for this stage. Default
#:                    ``{0}``; stages that pass ``--detailed-exitcodes`` accept
#:                    ``{0, 2}`` (puppet apply: 2 = changes applied, which IS
#:                    success - see routers/cm._sandbox_stage_ok semantics);
#:   program        - argv[0]; drives the availability gate against
#:                    IMAGE_BUNDLED_PROGRAMS. Every container-mode program is
#:                    in ARGV_ALLOWLIST for its tool (policy) AND in
#:                    IMAGE_BUNDLED_PROGRAMS (reality) - except chef `test`,
#:                    whose program (inspec) is absent from the pinned image BY
#:                    DESIGN and therefore marked mode='unavailable'.
CM_STAGE_ARGV: Dict[str, Dict[str, Dict[str, Any]]] = {
    "ansible": {
        "syntax-check": {
            "mode": CM_STAGE_MODE_CONTAINER,
            "argv": ["ansible-playbook", "--syntax-check", "site.yml"],
            "kind": KIND_VERIFY,
            "ok_exit_codes": frozenset({0}),
            "program": "ansible-playbook",
        },
        "lint": {
            "mode": CM_STAGE_MODE_CONTAINER,
            "argv": ["ansible-lint", "site.yml"],
            "kind": KIND_VERIFY,
            "ok_exit_codes": frozenset({0}),
            "program": "ansible-lint",
        },
        "check": {
            "mode": CM_STAGE_MODE_CONTAINER,
            "argv": [
                "ansible-playbook",
                "--check",
                "--diff",
                "site.yml",
                "-i",
                "inventory.ini",
            ],
            "kind": KIND_VERIFY,
            "ok_exit_codes": frozenset({0}),
            "program": "ansible-playbook",
        },
        # deploy is NOT a container argv: it delegates to the sandbox
        # converge+verify chain (routers/cm.sandbox_deploy semantics).
        "deploy": {
            "mode": CM_STAGE_MODE_SANDBOX,
            "argv": [],
            "kind": KIND_CONVERGE,
            "ok_exit_codes": frozenset(),
            "program": None,
        },
    },
    "chef": {
        "cookstyle": {
            "mode": CM_STAGE_MODE_CONTAINER,
            "argv": ["cookstyle", "."],
            "kind": KIND_VERIFY,
            "ok_exit_codes": frozenset({0}),
            "program": "cookstyle",
        },
        # inspec ships NO executable in the pinned chef image (library-only,
        # card t_7b5f8634). This stage can never execute - it refuses on BOTH
        # sides (client catalog availability:'unavailable' AND the server
        # gate below). NEVER faked.
        "test": {
            "mode": CM_STAGE_MODE_UNAVAILABLE,
            "argv": ["inspec", "exec", "profiles"],
            "kind": KIND_VERIFY,
            "ok_exit_codes": frozenset({0}),
            "program": "inspec",
        },
        # Local-mode convergence: the existing _CONVERGE_ARGV["chef"] vector.
        "converge": {
            "mode": CM_STAGE_MODE_CONTAINER,
            "argv": ["chef-client", "--once", "--json-attributes", "attributes.json"],
            "kind": KIND_CONVERGE,
            "ok_exit_codes": frozenset({0}),
            "program": "chef-client",
        },
    },
    "puppet": {
        "validate": {
            "mode": CM_STAGE_MODE_CONTAINER,
            "argv": ["puppet", "parser", "validate", "site.pp"],
            "kind": KIND_VERIFY,
            "ok_exit_codes": frozenset({0}),
            "program": "puppet",
        },
        # Identical to cm_runner._LOOK_ARGV["puppet"].
        "plan": {
            "mode": CM_STAGE_MODE_CONTAINER,
            "argv": ["bolt", "plan", "show", "--noop"],
            "kind": KIND_VERIFY,
            "ok_exit_codes": frozenset({0}),
            "program": "bolt",
        },
        "apply": {
            "mode": CM_STAGE_MODE_CONTAINER,
            "argv": ["puppet", "apply", "--detailed-exitcodes", "site.pp"],
            "kind": KIND_CONVERGE,
            # puppet --detailed-exitcodes: 0 = no changes, 2 = changes APPLIED.
            # Both are success; 4/other non-zero codes are failure.
            "ok_exit_codes": frozenset({0, 2}),
            "program": "puppet",
        },
    },
}

#: Every stage id any tool knows (the router's first-line guard vocabulary;
#: matches exactly what the frontend sends - ``def.backendStage ?? def.id``,
#: and no CM catalog entry declares a backendStage today).
VALID_CM_STAGES = frozenset(
    stage for stages in CM_STAGE_ARGV.values() for stage in stages
)

#: Per-tool stage vocabulary (the router's second-line guard).
CM_STAGES_BY_TOOL: Dict[str, frozenset] = {
    tool: frozenset(stages) for tool, stages in CM_STAGE_ARGV.items()
}


class CmStageCliUnavailable(CmStageUnavailable):
    """The stage's program is absent from the pinned runner image.

    Carries the structured refusal fields the router turns into a 409
    (``{gate, reason, message, remedy}``) - chef `test` yields
    ``reason == "cli_unavailable:inspec"`` with the LICENSE-README pointer.
    Raised BEFORE any DB write or container spawn.
    """

    def __init__(self, tool: str, program: str) -> None:
        self.tool = str(tool or "").strip().lower()
        self.program = str(program or "").strip()
        self.reason = f"cli_unavailable:{self.program}"
        # Reuse cm_runner's honest explanation verbatim (it already names the
        # licensing/upstream truth instead of inviting a PATH fix).
        self.message = str(cm_runner.CmCliUnavailable(self.tool, self.program))
        if self.tool == "chef" and self.program == "inspec":
            self.remedy = (
                "The chef Test stage is permanently locked while the pinned "
                "runner image ships inspec as a library only. Run Cookstyle "
                "and Converge instead; details: "
                "infra/runner-images/cm-chef/LICENSE-README.md (\u00abThe CLI gap\u00bb)."
            )
        else:
            self.remedy = (
                "Adjust the stage to a program the pinned runner image ships, "
                "or refresh the runner image pin if the CLI is expected there."
            )
        super().__init__(self.message)


class CmStageArgvRejected(CmStageRejected):
    """The stage's argv failed validation / the binding could not be read.

    Distinct from a plain :class:`CmStageRejected` (bad identifiers, 400
    territory) because these carry a FAILED run row classified
    ``argv_rejected:...`` and the router answers 422.
    """


class CmStageRefused(RuntimeError):
    """A policy refusal carrying its HTTP posture (status, code, message).

    Used by the sandbox-deploy port so ``services`` stays framework-free
    while the router propagates the refusals VERBATIM (SANDBOX_DISABLED,
    SIM_POLICY_REFUSED, NO_PLAYBOOK, ...) with the same codes as
    ``routers/cm.py``'s handler.
    """

    def __init__(self, status_code: int, code: str, message: str) -> None:
        self.status_code = int(status_code)
        self.code = str(code)
        self.message = str(message)
        super().__init__(self.message)


def _emit(
    on_event: Optional[Callable[[str, Dict[str, Any]], None]],
    event: str,
    payload: Optional[Dict[str, Any]] = None,
) -> None:
    """Fire one runner event; observers never break a run (same doctrine)."""
    if on_event is None:
        return
    try:
        on_event(event, dict(payload or {}))
    except Exception as exc:  # noqa: BLE001 - observers never break a run
        logger.debug("cm stage event observer failed (%s): %s", event, exc)


# ---------------------------------------------------------------------------
# Sandbox constants mirrored from routers/cm.py (NOT imported: services must
# stay framework-free and a services -> routers import would create a cycle
# the moment any router adopts this module). Keep them byte-identical.
# ---------------------------------------------------------------------------

SANDBOX_RUN_KIND = "converge"   # mirrors routers.cm.SANDBOX_RUN_KIND
SANDBOX_MECHANISM = "sandbox"   # mirrors routers.cm.SANDBOX_MECHANISM
SANDBOX_WATERMARK = (
    "SIMULATED - throwaway sandbox containers, not real nodes"
)  # mirrors routers.cm.SANDBOX_WATERMARK

#: INSERT shape carrying ``mechanism`` (migration 020) - the F1.3
#: ``_INSERT_RUN_SQL`` above predates that column and stays untouched.
_INSERT_SANDBOX_RUN_SQL = (
    "INSERT INTO cm_runs (id, project_id, binding_id, kind, status, mechanism, "
    "celery_task_id, created_by) VALUES (%(id)s, %(project_id)s, "
    "%(binding_id)s, %(kind)s, %(status)s, %(mechanism)s, %(celery_task_id)s, "
    "%(created_by)s)"
)

_LIST_ENABLED_BINDINGS_SQL = (
    "SELECT id, project_id, name, cm_type, inventory, config, secret_ref, enabled, "
    "repo_url, repo_branch, repo_subdir, inventory_mode, "
    "created_by, created_at, updated_at FROM cm_bindings "
    "WHERE project_id = %(project_id)s AND enabled = TRUE"
)

#: Default converge-in-node manifests - MIRROR of routers/cm.py's
#: ``_SANDBOX_DEFAULT_MANIFESTS`` (same comment applies: keep byte-identical;
#: importing the router from a service is a cycle risk). Clearly SIMULATED -
#: never presented as reviewed production code.
_SANDBOX_DEFAULT_MANIFESTS: Dict[str, Dict[str, str]] = {
    "ansible": {
        "site.yml": """- hosts: managed
  gather_facts: false
  tasks:
    - name: install nginx (offline apt cache)
      ansible.builtin.apt:
        name: nginx
        state: present
    - name: write managed landing page
      ansible.builtin.copy:
        dest: /var/www/html/index.html
        content: "<h1>IaCGenie sandbox - managed by ansible</h1>\\n"
        mode: "0644"
    - name: start nginx (pidfile guard keeps re-runs idempotent)
      ansible.builtin.command: nginx
      args:
        creates: /run/nginx.pid
""",
    },
    "chef": {
        "recipe.rb": """# IaCGenie sandbox default - nginx web server (offline apt cache).
package 'nginx'

file '/var/www/html/index.html' do
  content '<h1>IaCGenie sandbox - managed by chef</h1>'
  mode '0644'
end

execute 'start-nginx' do
  command 'nginx'
  not_if { ::File.exist?('/run/nginx.pid') }
end
""",
    },
    "puppet": {
        "site.pp": """# IaCGenie sandbox default - nginx web server (offline apt cache).
package { 'nginx': ensure => installed }

file { '/var/www/html/index.html':
  ensure  => present,
  content = "<h1>IaCGenie sandbox - managed by puppet</h1>\\n",
  mode    = '0644',
}

exec { 'start-nginx':
  command => 'nginx',
  unless  => 'test -f /run/nginx.pid',
  path    => ['/usr/sbin', '/usr/bin', '/bin'],
}
""",
    },
}


def _sandbox_session_id(project_id: str) -> str:
    """Per-deploy sandbox session id - mirror of routers/cm.py's helper."""
    return f"sandbox-{project_id}-{uuid.uuid4().hex[:8]}"


def _sandbox_stage_ok(cm_tool: str, stage: str, result: Mapping[str, Any]) -> bool:
    """Was one sandbox converge/verify stage successful? (mirror of the
    routers/cm.py predicate: puppet --detailed-exitcodes treats 0 AND 2 as
    success; a timed-out stage is never ok regardless of tool.)"""
    if result.get("timed_out"):
        return False
    code = result.get("exit_code")
    tool = str(cm_tool or "").strip().lower()
    if tool == "puppet" and stage in ("converge", "verify"):
        return code in (0, 2)
    return code == 0


async def _first_enabled_binding(adapter: Any, project_id: str) -> Dict[str, Any]:
    """First ENABLED binding of the project, or ``{}`` (sandbox playbook ladder
    may still find caller/default sources). Mirror of routers/cm.py's helper."""
    rows = _rows(await _query(adapter, _LIST_ENABLED_BINDINGS_SQL, {"project_id": project_id}))
    return binding_view(rows[0]) if rows else {}


def _playbooks_from_binding(
    binding: Mapping[str, Any], tool: str
) -> Optional[Dict[str, Dict[str, str]]]:
    """Inline playbook extraction from a binding row (mirror of routers/cm.py's
    ``_sandbox_playbooks_for_binding``): inline content wins; a path-only
    binding relies on repository materialisation, not a clone-less sandbox."""
    config = binding.get("config") or {}
    if not isinstance(config, dict):
        return None
    inline = config.get("playbook_content")
    if isinstance(inline, str) and inline.strip():
        filename = str(config.get("playbook") or "").strip() or {
            "ansible": "site.yml",
            "chef": "recipe.rb",
            "puppet": "site.pp",
        }.get(tool, "site.yml")
        return {tool: {filename: inline}}
    return None


async def _materialize_repo_playbook(
    binding: Mapping[str, Any], cm_tool: str
) -> Optional[Dict[str, Dict[str, str]]]:
    """Fetch a repository-bound binding's playbook from the forge (F1.5 parity
    mirror of routers/cm.py's helper): returns CONTENT for the sandbox
    workspace renderer. Degrades to ``None`` on ANY fault - one unreachable
    forge must not brick every sandbox deploy of every project."""
    repo_url = str(binding.get("repo_url") or "").strip()
    if not repo_url:
        return None
    slug = cm_runner.repo_slug(repo_url)
    if not slug:
        return None
    branch = str(binding.get("repo_branch") or "").strip() or cm_runner.DEFAULT_REPO_BRANCH
    paths = cm_runner.repo_playbook_paths(binding.get("repo_subdir"), repo_url)
    tool = str(cm_tool or "").strip().lower()
    filename = {
        "ansible": "site.yml",
        "chef": "recipe.rb",
        "puppet": "site.pp",
    }.get(tool, "site.yml")
    try:
        from services import gitea_client  # noqa: PLC0415 - lazy by design

        for candidate in paths:
            try:
                content = await gitea_client.fetch_raw(slug, branch, candidate)
            except Exception as exc:  # noqa: BLE001 - degrade per candidate
                logger.warning(
                    "cm stage sandbox: %s:%s%s probe failed: %s", slug, branch, candidate, exc
                )
                continue
            if content:
                return {tool: {filename: content}}
    except Exception as exc:  # noqa: BLE001 - forge absence degrades, never raises
        logger.warning("cm stage sandbox: repo materialisation unavailable: %s", exc)
        return None
    return None


def _ensure_puppet_manifest(workspace: Path) -> None:
    """Card T5 decision 9 fallback: ``prepare_workspace`` materialises puppet
    manifests as ``site.pp`` for the inline/pointer ladder, but a REPOSITORY-
    bound binding keeps the forge's own file names (site.yml). Copy the
    materialised bytes to ``site.pp`` when the manifest is missing there, so
    ``puppet parser validate site.pp`` targets a file that really exists."""
    manifest = workspace / cm_runner.SITE_MANIFEST_FILENAME
    if manifest.is_file():
        return
    legacy = workspace / cm_runner.SITE_PLAYBOOK_FILENAME
    if legacy.is_file():
        manifest.write_bytes(legacy.read_bytes())


async def run_sandbox_deploy(
    adapter: Any,
    *,
    session_id: str,
    project_id: str,
    tool: str,
    created_by: Optional[str] = None,
    on_event: Optional[Callable[[str, Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Port of ``routers/cm.py``'s ``sandbox_deploy`` chain, callable from the
    T5 stage endpoint (ansible ``deploy``).

    Fail-closed order mirrors the handler exactly: policy resolve -> enabled /
    topology / single-node gates -> apply_guard('converge') -> playbook ladder
    (binding inline > repo materialisation > default manifest, else 409
    NO_PLAYBOOK) -> render workspace -> spawn node -> exec converge+verify
    inside the node (root, 300s) -> honest ok incl. puppet 0/2 semantics ->
    FINISH_RUN_SQL row (kind=converge, mechanism=sandbox). NO teardown (the
    handler never tears down either; DELETE /sandbox owns that).

    Refusals raise :class:`CmStageRefused` carrying the SAME status/code the
    handler would answer, so the router propagates them verbatim. Never a
    synthetic success: ``ok`` is derived from the observed exit codes.
    """
    from services import cm_sim_profiles  # noqa: PLC0415 - lazy (cycle discipline)

    key = str(tool or "").strip().lower()
    if key not in cm_runner.SUPPORTED_CM_TYPES:
        raise CmStageRejected(
            f"unsupported cm_tool {tool!r}; expected one of "
            f"{', '.join(cm_runner.SUPPORTED_CM_TYPES)}"
        )
    pid = str(project_id or "").strip()
    if not pid:
        raise CmStageRejected("project_id is required")
    if adapter is None:
        raise CmStageUnavailable("no database adapter - cannot deploy into the sandbox")

    try:
        policy = await cm_sim_profiles.resolve_policy(pid)
    except ValueError as exc:
        raise CmStageRefused(409, "INVALID_SIM_PROFILE", str(exc)) from exc
    if not policy.enabled:
        raise CmStageRefused(
            409,
            "SANDBOX_DISABLED",
            "The deployment sandbox is not enabled for this project; enable it "
            "in project settings first.",
        )
    if policy.cm_tool not in cm_runner.SANDBOX_NODE_IMAGE_BY_TOOL:
        raise CmStageRefused(
            501,
            "TOPOLOGY_NOT_WIRED",
            f"Sandbox converge does not support cm_tool '{policy.cm_tool}'; "
            f"expected one of "
            f"{', '.join(sorted(cm_runner.SANDBOX_NODE_IMAGE_BY_TOOL))}.",
        )
    if str(policy.cm_tool).strip().lower() != key:
        raise CmStageRefused(
            409,
            "CM_TOOL_MISMATCH",
            f"The sandbox policy elects '{policy.cm_tool}' but this deploy "
            f"targeted '{key}' - refusing to converge a different tool than "
            "the project elected.",
        )
    if policy.node_count > 1:
        raise CmStageRefused(
            409,
            "SINGLE_NODE_TOPOLOGY",
            "Sandbox converge is single-node until the SSH node topology lands.",
        )

    sandbox_sid = _sandbox_session_id(pid)
    try:
        cm_sim_profiles.apply_guard(sandbox_sid, policy, "converge")
    except cm_sim_profiles.SimPolicyRefused as exc:
        raise CmStageRefused(409, "SIM_POLICY_REFUSED", str(exc)) from exc

    # Playbook ladder (handler parity; body playbooks have no channel here):
    # first enabled binding inline > its repository > the tool's DEFAULT
    # sandbox manifest (clearly SIMULATED).
    playbooks: Optional[Dict[str, Dict[str, str]]] = None
    binding = await _first_enabled_binding(adapter, pid)
    if binding:
        playbooks = _playbooks_from_binding(binding, key)
        if not playbooks:
            playbooks = await _materialize_repo_playbook(binding, key)
    if not playbooks:
        defaults = _SANDBOX_DEFAULT_MANIFESTS.get(key)
        if defaults:
            playbooks = {key: dict(defaults)}
    if not playbooks:
        raise CmStageRefused(
            409,
            "NO_PLAYBOOK",
            "No playbook source: configure an enabled binding with inline "
            "playbook content (or a bound repository) before deploying.",
        )

    started = time.monotonic()

    # Row PRECEDES the work (house rule 1): the cm_runs row is committed
    # before any container spawns.
    run_id = uuid.uuid4().hex
    stage_binding = await ensure_binding(
        adapter,
        pid,
        str(policy.cm_tool).strip().lower(),
        name="stage-deploy",
        config_patch={"cm_stage": "deploy"},
        created_by=created_by,
    )
    _rows(
        await _query(
            adapter,
            _INSERT_SANDBOX_RUN_SQL,
            {
                "id": run_id,
                "project_id": pid,
                "binding_id": stage_binding["id"],
                "kind": SANDBOX_RUN_KIND,
                "status": cm_runner.STATUS_RUNNING,
                "mechanism": SANDBOX_MECHANISM,
                "celery_task_id": None,
                "created_by": created_by,
            },
            write=True,
        )
    )

    # Converge-in-node topology: the node container IS a tool-capable sandbox
    # image (runner CLI + root + offline apt-cache) with the sandbox workspace
    # mounted; converge and verify exec INSIDE it (as root) against a
    # localhost inventory. CmRuntimeError PROPAGATES (router maps 503).
    try:
        policy.image = cm_runner.resolve_sandbox_node_image(policy.cm_tool)
        workspace = cm_runner.render_sandbox_workspace(
            sandbox_sid, policy, project_id=pid, playbooks=playbooks
        )
        containers = cm_runner.spawn_node_containers(
            sandbox_sid, policy, workspace=workspace
        )
    except cm_runner.CmBindingRejected as exc:
        raise CmStageRefused(500, "SANDBOX_SETUP_FAILED", str(exc)) from exc
    if not containers:
        raise CmStageRefused(
            500, "SANDBOX_SETUP_FAILED", "no sandbox node containers were spawned"
        )

    node = containers[0]
    _emit(
        on_event,
        cm_runner.EVENT_LOG,
        {"channel": "stdout", "line": f"sandbox deploy: converging node {node}"},
    )
    converge_argv = cm_runner.sandbox_argv(policy.cm_tool, "converge")
    verify_argv = cm_runner.sandbox_argv(policy.cm_tool, "verify")
    converge_result = await asyncio.to_thread(
        cm_runner.sandbox_exec, node, converge_argv, 300, "root"
    )
    verify_result = await asyncio.to_thread(
        cm_runner.sandbox_exec, node, verify_argv, 300, "root"
    )

    succeeded = _sandbox_stage_ok(policy.cm_tool, "converge", converge_result) and (
        _sandbox_stage_ok(policy.cm_tool, "verify", verify_result)
    )
    duration_ms = int((time.monotonic() - started) * 1000)
    report = cm_sim_profiles.build_sim_report(
        policy,
        [
            {
                "stage": "converge",
                "node": node,
                **{k: converge_result.get(k) for k in ("exit_code", "timed_out")},
            },
            {
                "stage": "verify",
                "node": node,
                **{k: verify_result.get(k) for k in ("exit_code", "timed_out")},
            },
        ],
    )

    error = None if succeeded else "sandbox converge or verify exited non-zero"
    combined_tail = (
        str(converge_result.get("output_tail") or "")
        + "\n--- verify ---\n"
        + str(verify_result.get("output_tail") or "")
    )
    await _query(
        adapter,
        cm_runner.FINISH_RUN_SQL,
        {
            "run_id": run_id,
            "status": cm_runner.STATUS_SUCCEEDED if succeeded else cm_runner.STATUS_FAILED,
            "exit_code": converge_result.get("exit_code"),
            "log_tail": cm_runner.truncate_log_tail(combined_tail),
            "summary": json.dumps(
                {
                    "cm_stage": "deploy",
                    "tool": key,
                    "session_id": sandbox_sid,
                    "containers": containers,
                    "report": report,
                    "duration_ms": duration_ms,
                }
            ),
            "error": error,
        },
        write=True,
    )

    if succeeded:
        _emit(
            on_event,
            cm_runner.EVENT_COMPLETE,
            {
                "run_id": run_id,
                "exit_code": converge_result.get("exit_code"),
                "duration_ms": duration_ms,
            },
        )
    else:
        _emit(
            on_event,
            cm_runner.EVENT_FAILED,
            {
                "run_id": run_id,
                "exit_code": converge_result.get("exit_code"),
                "error": error or "non_zero_exit",
            },
        )

    # Deploy-shaped body (StageRunner's SimulatedWatermarkBadge contract) PLUS
    # the TofuStageResult-compatible keys the frontend parses.
    return {
        "run_id": run_id,
        "session_id": sandbox_sid,
        "containers": containers,
        "topology": "converge-in-node",
        "node": node,
        "converge": {
            "exit_code": converge_result.get("exit_code"),
            "timed_out": converge_result.get("timed_out"),
            "output_tail": converge_result.get("output_tail"),
        },
        "verify": {
            "exit_code": verify_result.get("exit_code"),
            "timed_out": verify_result.get("timed_out"),
            "output_tail": verify_result.get("output_tail"),
        },
        "report": report,
        "sim": True,
        "watermark": SANDBOX_WATERMARK,
        "accepted": True,
        # T5 response contract: ok derived ONLY from observed exit codes.
        "ok": bool(succeeded),
        "stage": "deploy",
        "tool": key,
        "status": cm_runner.STATUS_SUCCEEDED if succeeded else cm_runner.STATUS_FAILED,
        "exit_code": converge_result.get("exit_code"),
        "duration_ms": duration_ms,
        "stdout_tail": cm_runner.truncate_log_tail(str(converge_result.get("output_tail") or "")),
        "stderr_tail": "",
        "timed_out": bool(
            converge_result.get("timed_out") or verify_result.get("timed_out")
        ),
        "error": error,
        "diagnostics": [],
        "artifacts": {},
    }


async def run_cm_stage(
    adapter: Any,
    *,
    session_id: str,
    project_id: str,
    tool: str,
    stage: str,
    created_by: Optional[str] = None,
    on_event: Optional[Callable[[str, Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Execute ONE catalog CM stage end to end (card T5 - COROUTINE).

    Flow: validate tool/stage -> availability gate (BEFORE any DB write) ->
    sandbox delegation for ``deploy`` -> settle the per-stage binding ->
    insert the ``queued`` ``cm_runs`` row (row precedes work) -> resolve the
    pinned image, render the workspace, validate argv, audit-stamp the plan ->
    stream the runner container through :func:`services.cm_runner.run_stream`
    (argv-only, never a shell) -> persist the terminal state -> emit bridge
    events -> return the TofuStageResult-shaped body.

    The granular stage id lives in the run ``summary`` JSONB and the binding
    name (``stage-<id>``); ``cm_runs.kind`` stays within the migration-017
    CHECK (verify/converge) so NO migration is needed. Because this path
    bypasses ``execute_cm_run``, no drift-ledger rows are written.

    Raises:
        CmStageRejected: unknown tool/stage or blank identifiers (400).
        CmStageCliUnavailable: the stage's program is absent from the pinned
            image - chef ``test``/inspec refuses HERE, before any write
            (router answers structured 409 ``cli_unavailable:<program>``).
        CmStageArgvRejected: argv validation / binding content refusal (422),
            after a FAILED row classified ``argv_rejected:...``.
        CmStageUnavailable: no adapter / settlement failure (409).
        cm_runner.CmRuntimeError: substrate outage - after a FAILED row
            classified ``runtime_unavailable`` (router answers 503).
    """
    key = str(tool or "").strip().lower()
    stage_key = str(stage or "").strip().lower()
    if key not in cm_runner.SUPPORTED_CM_TYPES:
        raise CmStageRejected(
            f"unsupported cm_tool {tool!r}; expected one of "
            f"{', '.join(cm_runner.SUPPORTED_CM_TYPES)}"
        )
    entry = CM_STAGE_ARGV.get(key, {}).get(stage_key)
    if entry is None:
        raise CmStageRejected(
            f"unknown cm stage '{stage}' for tool '{key}'; valid: "
            f"{sorted(CM_STAGE_ARGV[key])}"
        )
    pid = str(project_id or "").strip()
    if not pid:
        raise CmStageRejected("project_id is required")
    sid = str(session_id or "").strip()

    mode = str(entry.get("mode") or CM_STAGE_MODE_CONTAINER)
    program = str(entry.get("program") or "")

    # AVAILABILITY GATE - before ANY DB write, workspace render or container.
    # The pinned image is the reality check (IMAGE_BUNDLED_PROGRAMS), never
    # the allowlist (ARGV_ALLOWLIST is policy). Chef `test` dies here.
    if mode == CM_STAGE_MODE_UNAVAILABLE or (
        program and program not in cm_runner.IMAGE_BUNDLED_PROGRAMS.get(key, frozenset())
    ):
        raise CmStageCliUnavailable(key, program)

    if mode == CM_STAGE_MODE_SANDBOX:
        return await run_sandbox_deploy(
            adapter,
            session_id=sid,
            project_id=pid,
            tool=key,
            created_by=created_by,
            on_event=on_event,
        )

    if adapter is None:
        raise CmStageUnavailable("no database adapter - cannot launch a cm stage run")

    kind = str(entry["kind"])
    argv: List[str] = [str(slot) for slot in entry["argv"]]
    ok_exit_codes = frozenset(entry["ok_exit_codes"])

    # Per-stage binding: idempotent, race-safe, keeps the shared `pipeline`
    # binding untouched and gives every cm_runs.binding_id a real FK. No
    # secret_ref: T5 resolves no secrets (noted as future need).
    binding = await ensure_binding(
        adapter,
        pid,
        key,
        name=f"stage-{stage_key}",
        config_patch={"cm_stage": stage_key},
        created_by=created_by,
    )

    # ROW PRECEDES THE WORK (house rule 1).
    run_id = uuid.uuid4().hex
    _rows(
        await _query(
            adapter,
            _INSERT_RUN_SQL,
            {
                "id": run_id,
                "project_id": pid,
                "binding_id": binding["id"],
                "kind": kind,
                "status": cm_runner.STATUS_QUEUED,
                # NULL on purpose: this run was never handed to a broker.
                "celery_task_id": None,
                "created_by": created_by,
            },
            write=True,
        )
    )

    started = time.monotonic()
    # Throttle behaviour reused verbatim from the executor (private but
    # same-package): buffers ~20 lines / 0.25s into individual EVENT_LOG frames.
    throttle = cm_runner._LogThrottle(on_event)

    async def _finish_failed(error: str, exit_code: Optional[int] = None) -> None:
        summary = {
            "cm_stage": stage_key,
            "tool": key,
            "duration_ms": int((time.monotonic() - started) * 1000),
            "timed_out": False,
        }
        await _query(
            adapter,
            cm_runner.FINISH_RUN_SQL,
            {
                "run_id": run_id,
                "status": cm_runner.STATUS_FAILED,
                "exit_code": exit_code,
                "log_tail": "",
                "summary": json.dumps(summary),
                "error": error[:512],
            },
            write=True,
        )
        _emit(
            on_event,
            cm_runner.EVENT_FAILED,
            {"run_id": run_id, "exit_code": exit_code, "error": error},
        )

    # Preparation phase: image + workspace + argv policy + audit stamp.
    image = ""
    workspace: Optional[Path] = None
    try:
        image = cm_runner.resolve_image(key)
        workspace = cm_runner.prepare_workspace(pid, binding)
        if key == "puppet":
            _ensure_puppet_manifest(workspace)
        cm_runner.validate_argv(key, argv)
        # Defence in depth: the gate above already checked the same fact.
        cm_runner.ensure_cli_available(key, argv)
    except cm_runner.CmCliUnavailable as exc:
        await _finish_failed(f"cli_unavailable:{exc.program}")
        raise CmStageCliUnavailable(key, exc.program) from exc
    except (cm_runner.CmArgvRejected, cm_runner.CmBindingRejected) as exc:
        await _finish_failed(f"argv_rejected:{type(exc).__name__}:{exc}")
        raise CmStageArgvRejected(str(exc)) from exc
    except cm_runner.CmRuntimeError as exc:
        await _finish_failed("runtime_unavailable")
        raise
    except Exception as exc:  # noqa: BLE001 - a prepare fault is loud, never silent
        await _finish_failed(f"execution_error:{type(exc).__name__}")
        raise CmStageUnavailable(f"cm stage {stage_key} could not prepare: {exc}") from exc

    await _query(
        adapter,
        cm_runner.RECORD_RUN_PLAN_SQL,
        {"run_id": run_id, "image": image, "argv": json.dumps(argv)},
        write=True,
    )
    await _query(adapter, cm_runner._MARK_RUNNING_SQL, {"run_id": run_id}, write=True)

    # Execution phase: argv-only docker run, streamed, hard wall clock.
    try:
        result = await asyncio.to_thread(
            cm_runner.run_stream,
            image,
            argv,
            workspace,
            {},
            cm_runner.timeout_for_kind(kind),
            lambda channel, text: throttle.line(channel, text),
        )
    except cm_runner.CmCliUnavailable as exc:
        await _finish_failed(f"cli_unavailable:{exc.program}")
        raise CmStageCliUnavailable(key, exc.program) from exc
    except cm_runner.CmRuntimeError as exc:
        await _finish_failed("runtime_unavailable")
        raise
    except Exception as exc:  # noqa: BLE001 - a crashed run is a failed run
        await _finish_failed(f"execution_error:{type(exc).__name__}")
        raise CmStageUnavailable(
            f"cm stage {stage_key} execution faulted: {type(exc).__name__}"
        ) from exc

    throttle.flush()
    exit_code = result.get("exit_code")
    timed_out = bool(result.get("timed_out"))
    ok = (not timed_out) and exit_code in ok_exit_codes
    duration_ms = int((time.monotonic() - started) * 1000)
    output_tail = str(result.get("output_tail") or "")

    error: Optional[str] = None
    if timed_out:
        error = "timeout"
    elif exit_code is None:
        error = "no_exit_code"
    elif not ok:
        error = f"exit_{exit_code}"

    summary = {
        "cm_stage": stage_key,
        "tool": key,
        "duration_ms": duration_ms,
        "timed_out": timed_out,
    }
    await _query(
        adapter,
        cm_runner.FINISH_RUN_SQL,
        {
            "run_id": run_id,
            "status": cm_runner.STATUS_SUCCEEDED if ok else cm_runner.STATUS_FAILED,
            "exit_code": exit_code,
            "log_tail": cm_runner.truncate_log_tail(output_tail),
            "summary": json.dumps(summary),
            "error": error,
        },
        write=True,
    )

    # Bridge events: exactly the shapes execute_cm_run emits, so a
    # SessionEventBridge works unchanged.
    if ok:
        _emit(
            on_event,
            cm_runner.EVENT_COMPLETE,
            {"run_id": run_id, "exit_code": exit_code, "duration_ms": duration_ms},
        )
    else:
        _emit(
            on_event,
            cm_runner.EVENT_FAILED,
            {
                "run_id": run_id,
                "exit_code": exit_code,
                "error": error or "non_zero_exit",
            },
        )

    logger.info(
        "cm stage %s/%s finished: run=%s ok=%s exit_code=%s duration_ms=%s",
        key,
        stage_key,
        run_id,
        ok,
        exit_code,
        duration_ms,
    )
    return {
        "run_id": run_id,
        "status": cm_runner.STATUS_SUCCEEDED if ok else cm_runner.STATUS_FAILED,
        "ok": bool(ok),
        "exit_code": exit_code,
        "duration_ms": duration_ms,
        "stdout_tail": cm_runner.truncate_log_tail(output_tail),
        "stderr_tail": "",
        "stage": stage_key,
        "tool": key,
        "timed_out": timed_out,
        "error": error,
        "diagnostics": [],
        "artifacts": {},
    }


__all__ = [
    "CM_STAGE_ARGV",
    "CM_STAGES_BY_TOOL",
    "CmStageArgvRejected",
    "CmStageCliUnavailable",
    "CmStageRefused",
    "CmStageRejected",
    "CmStageUnavailable",
    "SANDBOX_MECHANISM",
    "SANDBOX_RUN_KIND",
    "SANDBOX_WATERMARK",
    "VALID_CM_STAGES",
    "KIND_CONVERGE",
    "KIND_VERIFY",
    "LAUNCHABLE_KINDS",
    "PIPELINE_BINDING_NAME",
    "STAGE_CONFIGURE",
    "STAGE_VERIFY",
    "SessionEventBridge",
    "binding_view",
    "current_adapter",
    "ensure_binding",
    "launch_inline_run",
    "make_session_bridge",
    "run_cm_stage",
    "run_sandbox_deploy",
    "run_stage",
    "run_view",
    "update_binding",
]
