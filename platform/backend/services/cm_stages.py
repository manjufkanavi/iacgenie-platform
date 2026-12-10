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

import json
import logging
import uuid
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


__all__ = [
    "CmStageRejected",
    "CmStageUnavailable",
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
    "run_stage",
    "run_view",
    "update_binding",
]
