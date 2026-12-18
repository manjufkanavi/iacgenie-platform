# SPDX-License-Identifier: MPL-2.0
"""ONE reusable CM verify trigger: project -> queued ``verify`` run (kanban t_54fb6ffc).

Public surface::

    async def run_cm_verify_for_project(project_id, *, adapter=None,
                                        created_by=DEFAULT_CREATED_BY,
                                        dispatch=None, cm_tool=None) -> Dict
    def run_cm_verify_for_project_sync(project_id, **kwargs) -> Dict
    def dispatch_cm_verify(run_id) -> str

WHY THIS MODULE EXISTS
----------------------
Two very different callers need IDENTICAL enqueue semantics for a CM verify
run: the drift scheduler's Layer B lane
(:func:`services.drift.scheduler.schedule_layer_b_scans`) and any manual or
ops trigger (an admin endpoint, a support script, a future webhook). Before
this module the scheduler carried the logic inline; a second caller would
have meant a second copy of the binding resolution, the audit-first insert
ordering and the dispatch bookkeeping - three things that MUST NOT diverge.
So the sequence lives HERE, once, and the scheduler delegates to it.

WHAT THIS MODULE DELIBERATELY DOES NOT DO
-----------------------------------------
* EXECUTE runs. A trigger enqueues an ORDINARY ``queued`` ``verify`` row and
  hands it to :mod:`celery_worker`'s ``cm_verify`` task, which drives
  :func:`services.cm_runner.execute_cm_run`. There is no second executor and
  there must never be one.
* NORMALIZE drift events. Because the enqueued row is ordinary, the existing
  completion hook (``execute_cm_run`` -> ``_normalize_verify_drift`` ->
  :func:`services.drift.cm_events.normalize_completed_verify_run`) fires for
  trigger-created runs exactly as it does for button-pushes: verdicts ALWAYS
  land in ``drift_events`` through the one execution path. Wiring proof is
  ``tests/unit/test_cm_drift_trigger.py``.
* GATE scheduling policy. ``projects.cm_drift_enabled``, the fleet-wide
  ``IACGENIE_DRIFT_LAYER_B`` kill switch and cadence arithmetic belong to the
  scheduler's eligibility queries. A MANUAL trigger fires on purpose and is
  not second-guessed here; the entry point only refuses what cannot possibly
  work (see the contract below).
* POLICE CLI availability at enqueue time. A missing tool binary is a RUNTIME
  fact, discovered by ``execute_cm_run``'s pre-flight
  (:class:`services.cm_runner.CmCliUnavailable`), which leaves the run row
  FAILED with a ``cli_unavailable:<program>`` error. Re-enqueueing cannot fix
  it, so the trigger neither checks nor caches it - reuse, do not reinvent.

RETURN CONTRACT (never raises; every fault becomes a status dict)
------------------------------------------------------------------
::

    {'status': 'queued',           # the run exists and the broker took it
     'project_id', 'run_id', 'binding_id', 'celery_task_id'}
    {'status': 'skipped', 'reason': 'no_binding', ...}          # nothing to bind
    {'status': 'skipped', 'reason': 'no_cm_tool', ...}          # tool 'none'/unknown/absent
    {'status': 'skipped', 'reason': 'no_database_adapter', ...} # this process has no store
    {'status': 'skipped', 'reason': 'project_id_required', ...} # ghost input
    {'status': 'dispatch_failed',  # the audit row STANDS (audit-first ordering)
     'project_id', 'run_id', 'binding_id', 'error'}
    {'status': 'error', 'project_id', 'error'}                  # store refused a write/read

Ordering is the one non-negotiable: the ``cm_runs`` row is written BEFORE the
Celery dispatch (same doctrine as :func:`routers.cm._launch_run`), so a broker
outage costs a visible ``queued`` row plus a log line - never an invisible
run, and never a retry storm over work nobody picked up.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger(__name__)


#: ``created_by`` stamp when the caller does not identify itself. The house
#: convention for system actors is a short slug (cf. ``drift-scheduler`` in
#: services.drift.scheduler and ``cm-drift`` in celery_worker's F2.7 sweep);
#: callers that KNOW their actor - the scheduler, an authenticated endpoint -
#: should always pass their own so run history stays attributable.
DEFAULT_CREATED_BY = "manual"

#: The tools a verify run can actually execute. Mirrors the allowlist in
#: :class:`routers.cm.BindingCreate` and the eligibility SQL in
#: services.drift.scheduler; kept as a literal here so this module stays
#: import-light (no router imports at module scope). Anything else - NULL,
#: ``'none'``, an empty string, a tool the runner images do not bundle - is a
#: SKIP, not an error: the project simply has no configuration management to
#: verify yet.
RUNNABLE_CM_TOOLS = frozenset({"ansible", "chef", "puppet"})

# ---------------------------------------------------------------------------
# Statement shapes (named placeholders; column-explicit for positional rows)
# ---------------------------------------------------------------------------

#: The project's declared configuration manager (migration 019), consulted
#: ONLY when the caller did not already vouch for ``cm_tool``. Same statement
#: routers/cm.py uses for its preview-spec fallback.
_PROJECT_CM_TOOL_SQL = "SELECT cm_tool FROM projects WHERE id = %(project_id)s"

#: First ENABLED binding of the project - the same resolution
#: :func:`routers.cm._sandbox_resolve_binding` performs. A verify run cannot
#: exist without a binding row (``cm_runs.binding_id`` is NOT NULL), so this
#: read decides whether the project is triggerable AT ALL.
_FIRST_BINDING_SQL = (
    "SELECT id FROM cm_bindings "
    "WHERE project_id = %(project_id)s AND enabled = TRUE"
)

#: The audit row, written BEFORE the dispatch. ``kind``/``status``/``mechanism``
#: are literals checked against the migration 017/020 vocabularies: these are
#: ORDINARY verify runs (``mechanism`` labels sandbox flavours, not provenance -
#: ``created_by`` carries the provenance instead). Column list identical to the
#: scheduler's former inline INSERT so both callers leave byte-equivalent rows.
_INSERT_RUN_SQL = (
    "INSERT INTO cm_runs (id, project_id, binding_id, kind, mechanism, status, "
    "celery_task_id, created_by) VALUES (%(id)s, %(project_id)s, %(binding_id)s, "
    "'verify', NULL, 'queued', NULL, %(created_by)s)"
)

#: Best-effort bookkeeping after a successful dispatch (mirrors
#: ``routers/cm._SET_TASK_ID_SQL``): a failure here must NEVER undo a dispatch.
_SET_TASK_ID_SQL = (
    "UPDATE cm_runs SET celery_task_id = %(celery_task_id)s WHERE id = %(run_id)s"
)


# ---------------------------------------------------------------------------
# Adapter plumbing (duck-typed, lazy - the same discipline cm_runner uses)
# ---------------------------------------------------------------------------


def _resolve_adapter() -> Optional[Any]:
    """The live DB adapter, or ``None`` when this process has no database.

    Lazy import of :func:`services.cm_runner._adapter` (db_provider behind it):
    importing this module must not drag a database driver into a process that
    only ever dispatches, and any import fault degrades to "no db" rather than
    crashing a caller.
    """
    try:
        from services.cm_runner import _adapter  # noqa: PLC0415 - lazy by design
    except Exception:  # noqa: BLE001 - any import fault means "no persistence"
        return None
    try:
        return _adapter()
    except Exception:  # noqa: BLE001 - a broken provider is not this module's fault
        return None


def _rows(result: Any) -> List[Any]:
    """Normalize whatever the driver returned into a list of rows."""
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


def _first_value(rows: List[Any], key: str) -> Any:
    """First column of the FIRST row, tolerating tuple/dict/mapping shapes.

    Reads POSITIONALLY for tuple rows (a single-column SELECT has exactly one
    column, so position 0 is unambiguous) and by name for mappings. Returns
    ``None`` for an empty result set - absence is information here (no binding,
    no project row), never an exception.
    """
    if not rows:
        return None
    row = rows[0]
    if row is None:
        return None
    if isinstance(row, dict):
        return row.get(key)
    mapping = getattr(row, "_mapping", None)
    if isinstance(mapping, dict) or callable(getattr(mapping, "get", None)):
        return mapping.get(key)
    dump = getattr(row, "_asdict", None)
    if callable(dump):
        try:
            mapped = dump()
            if isinstance(mapped, dict):
                return mapped.get(key)
        except Exception:  # noqa: BLE001 - exotic row types degrade, not crash
            pass
    if isinstance(row, (list, tuple)):
        return row[0] if row else None
    return None


async def _read(adapter: Any, sql: str, params: Dict[str, Any]) -> List[Any]:
    """Read through whichever verb the adapter exposes (raises on real faults)."""
    runner = getattr(adapter, "execute_query", None) or getattr(
        adapter, "execute_command", None
    )
    if runner is None:
        raise RuntimeError("adapter exposes neither execute_query nor execute_command")
    result = runner(sql, params or {})
    if hasattr(result, "__await__"):
        result = await result
    return _rows(result)


async def _write(adapter: Any, sql: str, params: Dict[str, Any]) -> Any:
    """Write through the adapter, preferring the mutating verb (cm.py convention)."""
    runner = getattr(adapter, "execute_command", None) or getattr(
        adapter, "execute_query", None
    )
    if runner is None:
        raise RuntimeError("adapter exposes neither execute_query nor execute_command")
    result = runner(sql, params)
    if hasattr(result, "__await__"):
        result = await result
    return result


# ---------------------------------------------------------------------------
# The dispatch seam (tests monkeypatch THIS or pass ``dispatch=``, never Celery)
# ---------------------------------------------------------------------------


def dispatch_cm_verify(run_id: str) -> str:
    """Hand a queued verify run to the ``cm`` queue; return the Celery task id.

    The lazy import mirrors :func:`routers.cm.dispatch_cm`: importing this
    module must not drag the Celery app (broker URL, serializers) into a
    read-only process. Faults PROPAGATE to the caller, which degrades them
    into a ``dispatch_failed`` status - a dead broker empties one trigger, it
    never kills the caller.
    """
    from celery_worker import celery_app  # noqa: PLC0415 - lazy by design

    task = celery_app.tasks["celery_worker.cm_verify"]
    result = task.delay(run_id=run_id)
    return str(getattr(result, "id", "") or "")


# ---------------------------------------------------------------------------
# The entry point
# ---------------------------------------------------------------------------


async def run_cm_verify_for_project(
    project_id: Any,
    *,
    adapter: Any = None,
    created_by: Optional[str] = None,
    dispatch: Optional[Callable[[str], str]] = None,
    cm_tool: Optional[str] = None,
) -> Dict[str, Any]:
    """Enqueue ONE ``verify`` run for ``project_id``; the status dict is the product.

    Keyword arguments (every one has a production default, so the card's
    ``run_cm_verify_for_project(project_id)`` spelling works as-is):

    * ``adapter`` - the database adapter. ``None`` resolves the process default
      via :func:`services.cm_runner._adapter`; still ``None`` => skipped
      (``no_database_adapter``).
    * ``created_by`` - provenance stamp for the run row. Defaults to
      :data:`DEFAULT_CREATED_BY`; the scheduler passes ``'drift-scheduler'``.
    * ``dispatch`` - the Celery seam, ``run_id -> task id``. Defaults to
      :func:`dispatch_cm_verify`. Injected by tests, and by the scheduler so
      ITS monkeypatch seam keeps intercepting.
    * ``cm_tool`` - when the caller ALREADY knows the project's tool (the
      scheduler's eligibility query selected it), passing it skips the
      ``projects`` round-trip entirely. ``None`` => look it up here.

    NEVER RAISES: every fault becomes a status dict (see the module contract).
    A trigger that explodes mid-sweep would colour the health of whatever beat
    it rides on; the house doctrine (services.drift.scheduler, doctrine 2) is
    to degrade instead.
    """
    pid = str(project_id or "").strip()
    if not pid:
        return {"status": "skipped", "reason": "project_id_required", "project_id": pid}

    db = adapter if adapter is not None else _resolve_adapter()
    if db is None:
        logger.debug("cm verify trigger for %s: no database adapter", pid)
        return {
            "status": "skipped",
            "reason": "no_database_adapter",
            "project_id": pid,
        }

    try:
        # 1. Tool gate: only a tool the runner images bundle can produce a
        #    verdict. NULL/'none'/''/unknown all SKIP - a project without a
        #    usable configuration manager is not an error, it is a no-op.
        tool = str(cm_tool or "").strip().lower()
        if not tool:
            rows = await _read(db, _PROJECT_CM_TOOL_SQL, {"project_id": pid})
            tool = str(_first_value(rows, "cm_tool") or "").strip().lower()
        if tool not in RUNNABLE_CM_TOOLS:
            logger.info(
                "cm verify trigger skipped %s: cm_tool %r is not runnable",
                pid,
                tool or None,
            )
            return {
                "status": "skipped",
                "reason": "no_cm_tool",
                "project_id": pid,
                "cm_tool": tool or None,
            }

        # 2. Binding gate: cm_runs.binding_id is NOT NULL, so a project with no
        #    enabled binding is UNSCHEDULABLE, not an error.
        binding_rows = await _read(
            db, _FIRST_BINDING_SQL, {"project_id": pid}
        )
        binding_id = str(_first_value(binding_rows, "id") or "").strip()
        if not binding_id:
            logger.info("cm verify trigger skipped %s: no enabled binding", pid)
            return {
                "status": "skipped",
                "reason": "no_binding",
                "project_id": pid,
            }

        # 3. Audit row FIRST (same ordering as routers/cm._launch_run): a
        #    broker outage then costs a visible queued row plus a log line.
        run_id = uuid.uuid4().hex
        actor = str(created_by or DEFAULT_CREATED_BY).strip() or DEFAULT_CREATED_BY
        await _write(
            db,
            _INSERT_RUN_SQL,
            {
                "id": run_id,
                "project_id": pid,
                "binding_id": binding_id,
                "created_by": actor,
            },
        )
    except Exception as exc:  # noqa: BLE001 - a trigger degrades, never explodes
        logger.warning("cm verify trigger failed for project %s: %s", pid, exc)
        return {"status": "error", "project_id": pid, "error": str(exc)[:512]}

    # 4. Dispatch OUTSIDE the guard above: its fault is a distinct, expected
    #    degradation (the row stands; the next tick or the operator retries).
    fire = dispatch or dispatch_cm_verify
    try:
        task_id = fire(run_id)
    except Exception as exc:  # noqa: BLE001 - broker down is survivable
        logger.warning(
            "cm verify dispatch failed for run %s (project %s): %s",
            run_id,
            pid,
            exc,
        )
        return {
            "status": "dispatch_failed",
            "project_id": pid,
            "run_id": run_id,
            "binding_id": binding_id,
            "error": str(exc)[:512],
        }

    # 5. Best-effort bookkeeping: losing the task id costs traceability, not
    #    the run.
    try:
        await _write(
            db,
            _SET_TASK_ID_SQL,
            {"run_id": run_id, "celery_task_id": task_id or None},
        )
    except Exception as exc:  # noqa: BLE001 - bookkeeping never undoes a dispatch
        logger.debug(
            "could not record celery task id for cm verify run %s: %s", run_id, exc
        )

    logger.info(
        "cm verify trigger queued run %s for project %s (binding %s, by %s)",
        run_id,
        pid,
        binding_id,
        actor,
    )
    return {
        "status": "queued",
        "project_id": pid,
        "run_id": run_id,
        "binding_id": binding_id,
        "celery_task_id": task_id or None,
    }


def run_cm_verify_for_project_sync(project_id: Any, **kwargs: Any) -> Dict[str, Any]:
    """Synchronous bridge for ops scripts and non-async callers.

    Bridges with :func:`services.drift.scheduler._complete` (asyncio.run
    outside a loop; a scratch-thread hop INSIDE one, so calling this from a
    running event loop degrades latency instead of deadlocking it). The lazy
    import keeps the module graph acyclic: the scheduler imports THIS module,
    so THIS module must not import the scheduler at module scope.
    """
    from services.drift.scheduler import _complete  # noqa: PLC0415 - lazy, acyclic

    return _complete(run_cm_verify_for_project(project_id, **kwargs))