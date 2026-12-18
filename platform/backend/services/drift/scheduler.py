# SPDX-License-Identifier: MPL-2.0
"""Which sandboxes are due for a drift probe, and how one probe behaves.

Public surface (imported verbatim by :mod:`celery_worker`, which is why the
signatures here are CONTRACT, not suggestion):

==============================================  ==========================================
:func:`stagger_window_seconds`                  Spread budget for one sweep (pure).
:func:`calculate_stagger_delay`                 Where in that budget a scan starts (pure).
:func:`enumerate_due_workspaces`                Due workspaces + their timings (sync, quiet).
:func:`scan_one_workspace`                      Probe ONE sandbox, summarize, ledger it.
:func:`layer_b_master_enabled`                  Layer B kill switch (env, pure).
:func:`schedule_layer_b_scans`                   Layer B: due CM projects -> verify runs.
==============================================  ==========================================

LAYER B (CONFIGURATION-MANAGEMENT DRIFT) IS GATED TWICE, DELIBERATELY. The
fleet-wide master switch is :func:`layer_b_master_enabled` (env
``IACGENIE_DRIFT_LAYER_B``, default ON); the gate an operator actually lives
by is per-project ``projects.cm_drift_enabled`` (migration 057), consulted
by :func:`schedule_layer_b_scans`. A due, opted-in project becomes an
ORDINARY queued ``verify`` run stamped ``created_by='drift-scheduler'`` -
the drift events the run produces are the product; the run row is the audit
trail. Both lanes share one ledger (:func:`_persist_scan` writes ``layer``
and ``tool``), so cadence arithmetic stays derived-from-history, never
stored-as-a-deadline, for Layer B exactly as it is for Layer A.

THREE DOCTRINES THIS MODULE REFUSES TO BREAK
--------------------------------------------
1. SCANS NEVER MUTATE STATE. The probe is ``tofu plan -refresh-only
   -detailed-exitcode``: it asks the provider what exists and compares, and it
   writes NOTHING back. A monitoring system that repairs what it observes has
   invented an unattended apply, which is exactly what the approval gates in F7
   exist to prevent. Exit code 2 means "there ARE differences" - it is a FINDING,
   not an error.
2. THE BEAT MUST NOT TURN RED OVER ONE BAD SANDBOX. Every entry point here
   DEGRADES INSTEAD OF RAISING: an unreadable directory skips a workspace, an
   unusable database empties a sweep, a crashing runner produces a ``failed``
   summary. A periodic task that propagates exceptions trains operators to
   ignore the alert channel that matters.
3. TIMING IS DERIVED, NEVER STORED AS A DEADLINE. Nothing persists "next run
   at ..."; cadence is recomputed from the LAST OBSERVED SCAN plus a
   deterministic per-workspace jitter. Lose the schedule row, restart the
   worker, widen the sweep interval - the answer stays correct, because the
   ledger is the only memory.

DETERMINISM MATTERS MORE THAN RANDOMNESS. Jitter comes from SHA-256 of the
workspace id, not from :mod:`random`: the same sandbox gets the same offset
after every restart, so a jitter band spreads load consistently instead of
re-shuffling everyone's phase on each deploy (which would defeat the purpose).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Tunables (defaults mirrored by migrations 021/052 and
# routers/monitoring.py - 052 lowered the cadence floor to 10 minutes;
# every consumer here already reads cadence as a float)
# ---------------------------------------------------------------------------

#: Hours between probes when a project has said nothing. Matches HCP Terraform's
#: "~daily after the last run" convention and the F2.4 plan text.
DEFAULT_CADENCE_HOURS = 24.0

#: Minutes of slack added to a cadence. Without it a fleet provisioned together
#: becomes due together forever; 30 minutes is enough separation to matter and
#: small enough that nobody notices the skew.
DEFAULT_JITTER_MINUTES = 30

#: Where session sandboxes live (same knob :mod:`services.session_meta` reads).
DEFAULT_WORKSPACE_ROOT = "/workspace/sandboxes"

#: Floor on the stagger window. Below a minute the spread is indistinguishable
#: from firing simultaneously, so pretending otherwise would be theatre.
MIN_STAGGER_WINDOW_SECONDS = 60.0

#: Ceiling on the stagger window. Long enough to flatten a large fleet's burst,
#: short enough that the last scan still finishes inside the sweep period.
MAX_STAGGER_WINDOW_SECONDS = 1800.0

#: Fleet-wide fallback cadence for Layer B, in MINUTES, when a project's
#: ``cm_drift_interval_minutes`` is NULL or junk. Mirrors migration 057's
#: column DEFAULT (one day) so the scheduler and the database never disagree.
DEFAULT_CM_DRIFT_INTERVAL_MINUTES = 1440

#: ``created_by`` stamp for runs the SCHEDULER launches with no human request.
#: The house convention for system actors is a short slug (cf. ``cm-drift`` in
#: ``celery_worker.CM_DRIFT_INSERT_RUN_SQL``); this one names the lane that
#: fired so an operator can tell scheduled verifies from button-pushes.
LAYER_B_RUN_ACTOR = "drift-scheduler"

#: Layers/vocabulary a schedule may enable. Layer A is the refresh-only tofu
#: probe implemented here; Layer B is the configuration-management lane whose
#: ADAPTERS live in :mod:`services.drift.cm_events` (F2.7).
#:
#: Layer B's DEFAULT is the master kill switch below - NOT a frozen ``False``.
#: The kill switch is the FLEET-WIDE breaker; the gate operators actually live
#: by is per-project ``projects.cm_drift_enabled`` (migration 057), consulted
#: by :func:`schedule_layer_b_scans`. ``IACGENIE_DRIFT_LAYER_B=false`` silences
#: Layer B everywhere regardless of what any project row says.
LAYER_B_MASTER_ENV = "IACGENIE_DRIFT_LAYER_B"

#: Spellings that turn the kill switch OFF - the repo's usual env-boolean
#: vocabulary (cf. ``celery_worker._cm_drift_truthy``). Anything else,
#: INCLUDING UNSET, leaves Layer B enabled: drift detection is the product's
#: premise, and an operator who wants it off says so explicitly.
_FALSY_ENV_VALUES = frozenset({"0", "false", "no", "off"})


def layer_b_master_enabled() -> bool:
    """Is the Layer B lane allowed to run AT ALL? (fleet-wide kill switch).

    Reads :data:`LAYER_B_MASTER_ENV` at CALL TIME, not import time, so an
    operator toggle survives without a reload and tests can flip it with
    monkeypatch. Default ON when unset; explicit ``0``/``false``/``no``/``off``
    (any case, whitespace tolerated) switches the whole lane off. This is the
    MASTER switch only - WHO gets scanned is decided per project by
    ``projects.cm_drift_enabled`` inside :func:`schedule_layer_b_scans`.
    """
    raw = os.environ.get(LAYER_B_MASTER_ENV)
    text = str(raw if raw is not None else "").strip().lower()
    if not text:
        return True
    return text not in _FALSY_ENV_VALUES


def _default_layers() -> Dict[str, bool]:
    """The default layer posture, RECOMPUTED per call (kill-switch aware)."""
    return {"layer_a": True, "layer_b": layer_b_master_enabled(), "cm": False}


#: Import-time snapshot, kept for any caller that imported the old constant.
#: Live readers (:func:`_as_mapping`) call :func:`_default_layers` instead, so
#: an environment toggle takes effect without a process reload.
_DEFAULT_LAYERS_ENABLED: Dict[str, bool] = _default_layers()

#: Traversal defence for sandbox names - the SAME grammar
#: :mod:`services.tofu_runner` applies to session ids, so a name that survives
#: this check is one the runner will accept too (no ``..``, no absolute paths,
#: no shell metacharacters, no leading dot).
_SAFE_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

#: PUBLIC alias (F2.5). :mod:`services.drift.events` and :mod:`routers.drift`
#: validate sandbox/workspace names against the SAME grammar; exporting it keeps
#: one source of truth for the traversal defence instead of three copies that
#: can disagree. The underscored original stays the internal spelling.
SAFE_NAME_RE = _SAFE_NAME_RE

#: Ledger/tool vocabulary for the rows this module writes.
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
CLASSIFICATION_IN_SYNC = "in_sync"
CLASSIFICATION_DRIFT_DETECTED = "drift_detected"
CLASSIFICATION_FAILED = "failed"
SCAN_LAYER_A = "a"
SCAN_LAYER_B = "b"
SCAN_TOOL_TOFU = "tofu"

#: Attributes tried, in order, when harvesting the runner's TEXT output for
#: normalization (F2.5). :class:`~services.tofu_runner.StageResult` exposes the
#: last few KiB as ``stdout_tail`` (see ``TAIL_BYTES``), not a full ``stdout``;
#: the wider tuple keeps this helper honest if a richer result shape ever lands,
#: and costs nothing when the attribute simply is not there.
RESULT_TEXT_ATTRIBUTES = ("stdout", "output", "stdout_tail", "text")


# ---------------------------------------------------------------------------
# Statement shapes (named placeholders; column-explicit for positional rows)
# ---------------------------------------------------------------------------

_LIST_SCHEDULES_SQL = (
    "SELECT project_id, cadence_hours, jitter_minutes, layers_enabled, enabled "
    "FROM monitoring_schedules"
)

_LAST_SCANS_SQL = (
    "SELECT workspace_id, MAX(started_at) AS last_started FROM drift_scans "
    "GROUP BY workspace_id"
)

#: ``org_id`` rides the same tenant anchor as ``project_id`` (T1 mission D-1,
#: migration 042): the WORKER resolves it from ``projects.org_id``, never from a
#: caller. An unresolvable project yields NULL - an unattributed row that org
#: readers cannot see, which is strictly better than losing the ledger row.
_INSERT_SCAN_SQL = (
    "INSERT INTO drift_scans (id, workspace_id, project_id, layer, tool, status, "
    "classification, exit_code, started_at, finished_at, org_id) VALUES (%(id)s, "
    "%(workspace_id)s, %(project_id)s, %(layer)s, %(tool)s, %(status)s, "
    "%(classification)s, %(exit_code)s, %(started_at)s, %(finished_at)s, %(org_id)s)"
)

# ---------------------------------------------------------------------------
# Layer B statements (kanban t_e3af9830 - CM drift gated by project opt-in)
# ---------------------------------------------------------------------------

#: Eligible projects: opted in via ``cm_drift_enabled`` (migration 057) AND
#: carrying a tool the CM runner can actually execute. ``cm_tool IS NULL`` or
#: ``'none'`` projects can never produce a verify run, so they are excluded
#: here rather than discovered and refused per-project downstream.
_LAYER_B_PROJECTS_SQL = (
    "SELECT id, cm_tool, cm_drift_interval_minutes FROM projects "
    "WHERE cm_drift_enabled = TRUE "
    "AND cm_tool IN ('ansible', 'chef', 'puppet')"
)

#: Newest Layer-B verdict for ONE project. NOTE the column: ``drift_scans``
#: (migrations 021/050) has NO ``created_at`` - its clock columns are
#: ``started_at``/``finished_at``, and ``started_at`` is the one
#: :func:`_persist_scan` ALWAYS writes (``finished_at`` can be NULL for a run
#: that never completed). MAX() over it is the same ledger-derived cadence
#: arithmetic Layer A uses (:data:`_LAST_SCANS_SQL`) - never a stored deadline.
_LAYER_B_LAST_SCAN_SQL = (
    "SELECT MAX(started_at) AS last_started FROM drift_scans "
    "WHERE layer = 'b' AND project_id = %(project_id)s"
)

#: First ENABLED binding of a project - the same resolution
#: :func:`routers.cm._sandbox_resolve_binding` performs. A verify run cannot
#: exist without a binding row (``cm_runs.binding_id`` is NOT NULL), so this
#: read decides whether the project is schedulable AT ALL.
_LAYER_B_FIRST_BINDING_SQL = (
    "SELECT id FROM cm_bindings "
    "WHERE project_id = %(project_id)s AND enabled = TRUE"
)

#: The audit row, written BEFORE the dispatch (same ordering as
#: :func:`routers.cm._launch_run`): a broker outage then costs a visible
#: ``queued`` row plus a log line, never an invisible run. ``mechanism`` stays
#: NULL on purpose - these are ORDINARY verify runs; the drift events they
#: produce are the product, and ``mechanism`` labels sandbox flavours, not
#: provenance. ``created_by`` carries the provenance instead.
_LAYER_B_INSERT_RUN_SQL = (
    "INSERT INTO cm_runs (id, project_id, binding_id, kind, mechanism, status, "
    "celery_task_id, created_by) VALUES (%(id)s, %(project_id)s, %(binding_id)s, "
    "'verify', NULL, 'queued', NULL, %(created_by)s)"
)

#: Best-effort bookkeeping after a successful dispatch (mirrors
#: ``routers/cm._SET_TASK_ID_SQL``): a failure here must NEVER undo a dispatch.
_LAYER_B_SET_TASK_ID_SQL = (
    "UPDATE cm_runs SET celery_task_id = %(celery_task_id)s WHERE id = %(run_id)s"
)


# ---------------------------------------------------------------------------
# Pure helpers (no I/O whatsoever - these are unit-tested without a fixture)
# ---------------------------------------------------------------------------


def stagger_window_seconds(interval_hours: Sequence[float]) -> float:
    """Spread budget for one sweep, in seconds.

    The window is sized by the FASTEST cadence present: if a project scans hourly
    while others scan weekly, spreading the hourly work over a week-long window
    would postpone it absurdly, whereas sizing to the minimum keeps everybody
    responsive. Clamping protects both extremes - a silly-small window is
    indistinguishable from no staggering at all, and a huge one pushes scans past
    their own next due time.

    Non-positive / non-finite intervals are IGNORED rather than clamped: a zero
    or negative cadence is malformed input from a half-written schedule row, and
    letting it define the window would collapse the entire sweep onto t=0.
    """
    positives: List[float] = []
    for raw in interval_hours or ():
        try:
            value = float(raw)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value) or value <= 0.0:
            continue
        positives.append(value)
    if not positives:
        return 0.0

    window = min(positives) * 3600.0
    if window < MIN_STAGGER_WINDOW_SECONDS:
        return MIN_STAGGER_WINDOW_SECONDS
    if window > MAX_STAGGER_WINDOW_SECONDS:
        return MAX_STAGGER_WINDOW_SECONDS
    return window


def calculate_stagger_delay(
    next_scan_after: Any,
    index: int,
    count: int,
    window_seconds: float,
) -> float:
    """Seconds to wait before starting the ``index``-th scan of a sweep.

    LINEAR SPREAD, deliberately: proportional offsets are predictable, easy to
    log, and - crucially - independent of broker latency, so the observed start
    times approximate the intended curve. A random draw would spread equally well
    in expectation but makes a stuck sweep impossible to diagnose.

    ``next_scan_after`` is ACCEPTED BUT UNUSED today. Sweeps are anchored at "now"
    because the beat discovers lateness retroactively; resuming from a stored
    deadline is the natural evolution once F2.5 tracks per-resource scan identity.
    Taking the parameter now keeps that change local to this function instead of
    rippling through the Celery call site.
    """
    del next_scan_after  # forward-compatible placeholder - see docstring

    try:
        window = float(window_seconds)
    except (TypeError, ValueError):
        window = 0.0
    if not math.isfinite(window) or window <= 0.0:
        return 0.0

    try:
        position = int(index)
    except (TypeError, ValueError):
        position = 0
    try:
        total = int(count)
    except (TypeError, ValueError):
        total = 0

    # max(count, 1) so a single-entry sweep divides by one rather than exploding;
    # max(..., 0.0) so a nonsense negative index delays nobody instead of asking
    # Celery for a countdown in the past.
    return max(position * window / max(total, 1), 0.0)


# ---------------------------------------------------------------------------
# Small plumbing helpers (shared by the sync enumerator and the async scanner)
# ---------------------------------------------------------------------------


def _workspace_root(workspace_root: Optional[str] = None) -> Path:
    """Resolve the sandbox root: argument, then environment, then the default."""
    return Path(
        str(workspace_root or os.environ.get("WORKSPACE_ROOT") or DEFAULT_WORKSPACE_ROOT)
    )


def _row_mapper(columns: Sequence[str]):
    """Build a row->dict reader tolerating every shape this codebase meets.

    Cursors hand back tuples, some drivers hand back mappings, SQLAlchemy rows
    expose ``_mapping``. Reading POSITIONALLY against the statement's own column
    list keeps the scheduler honest about what it selected.
    """
    names = tuple(columns)

    def read(row: Any) -> Dict[str, Any]:
        if row is None:
            return {name: None for name in names}
        if isinstance(row, dict):
            return {name: row.get(name) for name in names}
        mapping = getattr(row, "_mapping", None)
        if isinstance(mapping, dict) or callable(getattr(mapping, "get", None)):
            return {name: mapping.get(name) for name in names}
        dump = getattr(row, "_asdict", None)
        if callable(dump):
            try:
                mapped = dump()
                if isinstance(mapped, dict):
                    return {name: mapped.get(name) for name in names}
            except Exception:  # noqa: BLE001 - exotic row types degrade, not crash
                pass
        if isinstance(row, (list, tuple)):
            return {
                name: (row[position] if position < len(row) else None)
                for position, name in enumerate(names)
            }
        return {name: None for name in names}

    return read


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


def _complete(awaitable_result: Any) -> Any:
    """Finish an adapter call made from a SYNCHRONOUS caller.

    The adapter is async; the sweep is not (Celery tasks are plain functions, and
    forcing an event loop on the worker would fight the process model). Outside a
    running loop :func:`asyncio.run` is the obvious answer. INSIDE one, blocking
    the caller would deadlock it, so the coroutine hops to a private loop on a
    scratch thread - ugly, but it keeps the enumerator usable from both worlds
    instead of silently returning nothing.
    """
    if not hasattr(awaitable_result, "__await__"):
        return awaitable_result
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(awaitable_result)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="drift-sweep") as pool:
        return pool.submit(asyncio.run, awaitable_result).result()


def _select(adapter: Any, sql: str, params: Optional[Dict[str, Any]] = None) -> List[Any]:
    """Read through whichever verb the adapter exposes (raises on real faults)."""
    runner = getattr(adapter, "execute_query", None) or getattr(adapter, "execute_command", None)
    if runner is None:
        raise RuntimeError("adapter exposes neither execute_query nor execute_command")
    return _rows(_complete(runner(sql, params or {})))


async def _execute_write(adapter: Any, sql: str, params: Dict[str, Any]) -> Any:
    """Write through the adapter, preferring the mutating verb (cm.py convention)."""
    runner = getattr(adapter, "execute_command", None) or getattr(adapter, "execute_query", None)
    if runner is None:
        raise RuntimeError("adapter exposes neither execute_query nor execute_command")
    result = runner(sql, params)
    if hasattr(result, "__await__"):
        result = await result
    return result


def _as_utc(value: Any) -> Optional[datetime]:
    """Coerce a driver/string timestamp into an AWARE UTC datetime.

    Naive values are assumed UTC rather than local: containers run in UTC, but a
    developer's laptop does not, and comparing a naive local stamp against an
    aware one would either raise or shift a schedule by hours.
    """
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    elif isinstance(value, datetime):
        parsed = value
    else:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _as_mapping(value: Any) -> Dict[str, bool]:
    """Parse a JSON column that may arrive as text or already-decoded mapping.

    Drivers differ, and a corrupt cell must not take the sweep down: unparsable
    content falls back to :func:`_default_layers` (Layer A on; Layer B follows
    the master kill switch), which is the posture every unscheduled project
    effectively has anyway.
    """
    if isinstance(value, dict):
        return {str(k): bool(v) for k, v in value.items()}
    if value in (None, ""):
        return _default_layers()
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (TypeError, ValueError):
            logger.warning("layers_enabled cell is not valid JSON; assuming defaults")
            return _default_layers()
        if isinstance(decoded, dict):
            return {str(k): bool(v) for k, v in decoded.items()}
    return _default_layers()


def _positive_float(value: Any, fallback: float) -> float:
    """Numeric coercion that refuses zeros, negatives and noise."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(number) or number <= 0.0:
        return fallback
    return number


def _bounded_int(value: Any, fallback: int, *, minimum: int = 0) -> int:
    """Integer coercion floored at ``minimum`` (negative jitter is meaningless)."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return fallback
    return max(number, minimum)


def _deterministic_jitter_minutes(workspace_id: str, jitter_minutes: int) -> int:
    """Stable per-workspace offset drawn from the hash ring, in minutes.

    Hash-derived rather than random so the offset is IDENTICAL across restarts:
    a fixed phase per sandbox is what actually separates the fleet's load, while
    reshuffling phases on every deploy would recreate the pile-up we stagger to
    avoid. ``% (cap + 1)`` keeps zero (no jitter) reachable when a project asks
    for it explicitly.
    """
    cap = max(int(jitter_minutes), 0)
    digest = hashlib.sha256(f"drift-jitter:{workspace_id}".encode("utf-8")).hexdigest()
    return int(digest, 16) % (cap + 1)


def _contains(candidate: Path, root: Path) -> bool:
    """True when ``candidate`` resolves INSIDE ``root`` (symlinks included)."""
    try:
        candidate.resolve().relative_to(root.resolve())
    except (OSError, ValueError):
        return False
    return True


def _mapped_project_id(directory: Path) -> str:
    """Project id advertised by a sandbox's ``iacgenie.json``, or ``""``.

    Optional by design: a sandbox nobody has claimed still deserves drift
    coverage (at the default cadence), and a missing/garbled manifest must never
    make a workspace invisible to the sweep.
    """
    manifest = directory / "iacgenie.json"
    if not manifest.is_file():
        return ""
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.debug("ignoring unreadable iacgenie.json in %s: %s", directory, exc)
        return ""
    if not isinstance(data, dict):
        return ""
    raw = data.get("project_id")
    if not isinstance(raw, str) or not raw.strip():
        return ""
    return raw.strip()


def _looks_like_workspace(directory: Path) -> bool:
    """A sandbox is a directory holding at least one ``*.tf`` file.

    Cheap and structural: scanning directories with no OpenTofu code would burn
    provider calls and produce permanently meaningless verdicts.
    """
    try:
        return any(path.is_file() for path in directory.glob("*.tf"))
    except OSError as exc:  # pragma: no cover - flaky filesystem
        logger.debug("cannot inspect %s: %s", directory, exc)
        return False


# ---------------------------------------------------------------------------
# Enumeration (called synchronously by the sweep)
# ---------------------------------------------------------------------------


def _load_schedules(adapter: Any) -> Tuple[Dict[str, Dict[str, Any]], Set[str]]:
    """Split schedule rows into PARTICIPATING (by project) and SUPPRESSED (by project).

    Participating rows supply cadence and jitter. Suppressed rows - monitoring
    switched off, or Layer A specifically declined - suppress their projects
    ENTIRELY instead of merely withholding a cadence: falling back to the default
    for a project that asked not to be scanned would resurrect exactly the work
    the operator switched off, which is the loudest way to betray a setting.

    Read faults PROPAGATE on purpose: this table is the only source of opt-out
    knowledge, so failing to read it must silence the sweep (the caller turns it
    into ``[]``) rather than revert every project to defaults and scan opt-outs
    on schedule. Guessing here is worse than waiting five minutes.
    """
    rows = _select(adapter, _LIST_SCHEDULES_SQL, {})

    read_row = _row_mapper(("project_id", "cadence_hours", "jitter_minutes", "layers_enabled", "enabled"))
    cadenced: Dict[str, Dict[str, Any]] = {}
    suppressed: Set[str] = set()
    for row in rows:
        record = read_row(row)
        project_id = str(record.get("project_id") or "").strip()
        if not project_id:
            continue
        if not record.get("enabled"):
            suppressed.add(project_id)
            continue
        if not _as_mapping(record.get("layers_enabled")).get("layer_a"):
            suppressed.add(project_id)
            continue
        cadenced[project_id] = {
            "cadence_hours": _positive_float(record.get("cadence_hours"), DEFAULT_CADENCE_HOURS),
            "jitter_minutes": _bounded_int(record.get("jitter_minutes"), DEFAULT_JITTER_MINUTES),
        }
    return cadenced, suppressed


def _last_scan_ledger(adapter: Any) -> Dict[str, datetime]:
    """Most recent probe per workspace, or ``{}`` when unknowable.

    Best-effort by contract: with no history EVERYTHING looks newly due, which is
    noisy but safe, versus refusing to scan at all because a reporting table is
    missing - the opposite failure, and the dangerous one.
    """
    try:
        rows = _select(adapter, _LAST_SCANS_SQL, {})
    except Exception as exc:  # noqa: BLE001 - absence of history is survivable
        logger.warning("drift sweep could not read drift_scans ledger: %s", exc)
        return {}

    read_row = _row_mapper(("workspace_id", "last_started"))
    ledger: Dict[str, datetime] = {}
    for row in rows:
        record = read_row(row)
        workspace_id = str(record.get("workspace_id") or "").strip()
        started = _as_utc(record.get("last_started"))
        if workspace_id and started is not None:
            ledger[workspace_id] = started
    return ledger


def _discover_workspaces(root: Path) -> List[Tuple[str, str]]:
    """``(workspace_id, project_id)`` pairs for immediate child sandboxes.

    Only IMMEDIATE children are considered - deeper trees belong to nested tools,
    not to session sandboxes - and names failing :data:`_SAFE_NAME_RE` are
    skipped, which is what stops a hostile directory literally named ``../etc``
    from becoming a path fragment handed to a runner.
    """
    if not root.is_dir():
        logger.debug("drift sweep: workspace root %s is not a directory", root)
        return []
    try:
        children = sorted(path for path in root.iterdir() if path.is_dir())
    except OSError as exc:
        logger.warning("drift sweep cannot list %s: %s", root, exc)
        return []

    discovered: List[Tuple[str, str]] = []
    for child in children:
        name = child.name
        if not _SAFE_NAME_RE.fullmatch(name):
            logger.debug("drift sweep skipping unsafe workspace name %r", name)
            continue
        if not _looks_like_workspace(child):
            continue
        discovered.append((name, _mapped_project_id(child)))
    return discovered


def enumerate_due_workspaces(
    adapter: Any,
    now: datetime,
    workspace_root: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Workspaces whose cadence has elapsed, with the timing the sweep needs.

    Each entry carries ``workspace_id``, ``project_id``, ``interval_hours`` (fed
    to :func:`stagger_window_seconds`) and ``next_scan_after`` (ISO deadline, or
    ``""`` for a sandbox that has never been probed - which is always due).

    NEVER RAISES. This runs on a five-minute beat; a traceback here would spam
    the worker log and enqueue nothing, so every fault degrades to "fewer
    workspaces this tick" and the NEXT tick tries again. Sorted by workspace id
    purely so the resulting stagger order - and therefore the log - is stable.
    """
    if adapter is None:
        logger.debug("drift sweep: no database adapter, nothing scheduled")
        return []

    moment = _as_utc(now) or datetime.now(timezone.utc)
    root = _workspace_root(workspace_root)

    try:
        schedules, suppressed = _load_schedules(adapter)
        discovered = _discover_workspaces(root)
        ledger = _last_scan_ledger(adapter)
    except Exception as exc:  # noqa: BLE001 - the beat survives its own surprises
        # Includes "monitoring_schedules is unreadable/absent": silencing the
        # sweep beats guessing, and the next tick simply asks again.
        logger.warning("drift sweep aborted, nothing enqueued: %s", exc)
        return []

    due: List[Dict[str, Any]] = []
    for workspace_id, project_id in discovered:
        if project_id and project_id in suppressed:
            logger.debug("drift sweep skipping %s: project %s opted out", workspace_id, project_id)
            continue
        schedule = schedules.get(project_id) if project_id else None
        cadence = schedule["cadence_hours"] if schedule else DEFAULT_CADENCE_HOURS
        jitter_cap = schedule["jitter_minutes"] if schedule else DEFAULT_JITTER_MINUTES
        jitter = _deterministic_jitter_minutes(workspace_id, jitter_cap)

        last = ledger.get(workspace_id)
        if last is None:
            # Never probed => due immediately, and there is no deadline to quote.
            due_now = True
            next_scan_after = ""
        else:
            next_due = last + timedelta(hours=cadence, minutes=jitter)
            due_now = moment >= next_due
            next_scan_after = next_due.isoformat()

        if not due_now:
            continue
        due.append(
            {
                "workspace_id": workspace_id,
                "project_id": project_id,
                "interval_hours": float(cadence),
                "next_scan_after": next_scan_after,
            }
        )

    due.sort(key=lambda entry: entry["workspace_id"])
    return due


# ---------------------------------------------------------------------------
# One probe (driven by celery_worker.drift_scan_workspace via asyncio.run)
# ---------------------------------------------------------------------------


def _captured_text(result: Any) -> str:
    """Best-effort TEXT harvest from a runner result ("" when there is none).

    F2.5 normalization wants the plan output, and the only carrier the runner
    offers today is a truncated tail (``StageResult.stdout_tail``). Truncation
    degrades PARSING QUALITY, never correctness: :mod:`services.drift.events`
    falls back to one aggregate event when the text yields nothing attributable,
    so a partial plan still records the verdict it proved.

    Reads attributes off whatever object arrived - a doubled, a namespace or a
    real ``StageResult`` all satisfy it - and decodes bytes rather than assuming
    text, because subprocess pipes occasionally hand back raw buffers.
    """
    for attribute in RESULT_TEXT_ATTRIBUTES:
        value = getattr(result, attribute, None)
        if isinstance(value, (bytes, bytearray)):
            value = value.decode("utf-8", "replace")
        if value is None or isinstance(value, bool):
            continue
        harvested = str(value).strip()
        if harvested:
            return harvested
    return ""


async def _persist_scan(
    *,
    db: Any,
    workspace_id: str,
    project_id: Optional[str],
    classification: str,
    exit_code: int,
    started_at: datetime,
    finished_at: datetime,
    scan_id: Optional[str] = None,
    layer: str = SCAN_LAYER_A,
    tool: str = SCAN_TOOL_TOFU,
    org_id: Optional[str] = None,
) -> bool:
    """Append the verdict to the ledger. False whenever it could not be written.

    Losing a ledger row costs the fleet a slightly early next scan; making a scan
    FAILURE out of it would lose the verdict too. Hence: swallow, report, move on.

    ``scan_id`` is SUPPLIED by the caller (F2.5) so the summary it returns can
    name the row it just wrote - normalized events hang off that id. Omitting it
    still works: the id is minted here exactly as before, which keeps every
    pre-existing call site byte-for-byte equivalent.

    ``layer``/``tool`` LABEL WHO PRODUCED the verdict (F2.7). They default to
    Layer A / tofu so the sweeper's call site is unchanged; the CM adapters pass
    ``layer=SCAN_LAYER_B, tool=<cm_type>`` and thereby share one ledger instead
    of growing a second one. Both columns already exist in the DDL (021) and the
    statement below already binds them - this only stops the values being frozen.
    """
    if db is None:
        logger.debug("drift scan for %s not persisted: no database adapter", workspace_id)
        return False
    try:
        await _execute_write(
            db,
            _INSERT_SCAN_SQL,
            {
                "id": scan_id or uuid.uuid4().hex,
                "workspace_id": workspace_id,
                "project_id": project_id or None,
                "layer": layer or SCAN_LAYER_A,
                "tool": tool or SCAN_TOOL_TOFU,
                "status": STATUS_COMPLETED,
                "classification": classification,
                "exit_code": exit_code,
                "started_at": started_at,
                "finished_at": finished_at,
                "org_id": org_id or None,
            },
        )
        return True
    except Exception as exc:  # noqa: BLE001 - the verdict outranks its bookkeeping
        logger.warning("drift scan for %s could not be persisted: %s", workspace_id, exc)
        return False


async def scan_one_workspace(
    *,
    workspace_id: str,
    project_id: Optional[str],
    runner: Any,
    db: Any,
    now: datetime,
    plan_capture: Optional[List[str]] = None,
    normalizer: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """Refresh-only drift probe for ONE sandbox; the summary is the product.

    Keyword-only arguments because :mod:`celery_worker` calls this with names, and
    a reordered positional call would silently probe the wrong sandbox. Async
    because the runner is (``await runner.run(...)``); the Celery task supplies
    its own event loop via :func:`asyncio.run`.

    Classification reads the tool's OWN vocabulary rather than guessing from
    output text: ``0`` means the refreshed state matches the code, ``2`` means
    ``-detailed-exitcode`` saw changes (that is DRIFT, not malfunction), and
    anything else - a missing binary, a locked state, a timeout - is a genuine
    failure whose exit code is preserved so an operator can tell them apart.

    TWO OPT-IN HOOKS ARRIVE WITH F2.5, BOTH DEFAULT-PRESERVING:

    * ``plan_capture`` - a CALLER-OWNED list the harvested plan text is appended
      to. A plan is easily megabytes; shipping it back through the Celery result
      would bloat the broker for a payload almost nobody reads, so the caller
      that wants it brings the bucket.
    * ``normalizer`` - an async (or plain) callable invoked AFTER a successful
      ledger write whose classification is ``drift_detected``, called as
      ``normalizer(db=..., scan=<summary incl. scan_id>, plan_output=...)``. Its
      exceptions are swallowed: turning a VERIFIED drift finding into a task
      failure because its bookkeeping exploded would invert the priority.

    Passing NEITHER reproduces the pre-F2.5 behaviour exactly.

    NEVER RAISES: every branch returns a dict, because a single sick sandbox must
    not colour the health of the beat that fans out to dozens of them.
    """
    wid = str(workspace_id or "").strip()
    pid = str(project_id or "").strip()
    # Minted HERE rather than inside _persist_scan so the summary can NAME the
    # ledger row it wrote: F2.5's normalized events hang off this id, and a
    # retry-safe normalizer needs it BEFORE the insert completes.
    scan_id = uuid.uuid4().hex

    if not _SAFE_NAME_RE.fullmatch(wid):
        # Refuse BEFORE touching the filesystem: the name is the only thing tying
        # this call to a directory, and an unchecked one is a traversal primitive.
        logger.warning("drift scan refused unsafe workspace_id %r", workspace_id)
        return {
            "workspace_id": wid,
            "status": "invalid",
            "error": "unsafe workspace_id",
            "persisted": False,
        }

    started_at = _as_utc(now) or datetime.now(timezone.utc)
    root = _workspace_root()
    path = root / wid
    if not path.is_dir() or not _contains(path, root):
        logger.info("drift scan for %s skipped: %s is not a workspace", wid, path)
        return {
            "workspace_id": wid,
            "project_id": pid,
            "status": "missing_workspace",
            "error": f"workspace directory not found: {path}",
            "persisted": False,
        }

    try:
        result = await runner.run(session_id=wid, command="drift_plan")
    except Exception as exc:  # noqa: BLE001 - a crashed runner is a failed probe
        logger.warning("drift scan crashed for %s: %s", wid, exc)
        return {
            "workspace_id": wid,
            "project_id": pid,
            "status": STATUS_FAILED,
            "error": str(exc),
            "persisted": False,
        }

    if plan_capture is not None:
        harvested = _captured_text(result)
        if harvested:
            try:
                plan_capture.append(harvested)
            except Exception as exc:  # noqa: BLE001 - a hostile sink is not a fault
                logger.debug("plan_capture sink refused text for %s: %s", wid, exc)

    raw_exit = getattr(result, "exit_code", -1)
    try:
        exit_code = int(raw_exit)
    except (TypeError, ValueError):
        exit_code = -1

    if exit_code == 0:
        classification = CLASSIFICATION_IN_SYNC
    elif exit_code == 2:
        classification = CLASSIFICATION_DRIFT_DETECTED
    else:
        classification = CLASSIFICATION_FAILED

    finished_at = datetime.now(timezone.utc)
    # T1 mission D-1: the tenant anchor is the PROJECT (``projects.org_id``,
    # migration 041) - an authoritative DB value, never caller-chosen. Resolved
    # AFTER every cheap refusal so a hostile id costs no I/O; ONE resolution per
    # scan, carried on the summary so the event recorder does not re-query.
    # Unresolvable project => NULL org (unattributed; reads hide it) and the
    # ledger row still lands - losing it would be worse than misfiling nothing.
    from db.tenant_scope import lookup_org_for_project

    org_id = await lookup_org_for_project(db, pid) if pid else None
    persisted = await _persist_scan(
        db=db,
        workspace_id=wid,
        project_id=pid,
        classification=classification,
        exit_code=exit_code,
        started_at=started_at,
        finished_at=finished_at,
        scan_id=scan_id,
        org_id=org_id,
    )

    summary: Dict[str, Any] = {
        "workspace_id": wid,
        "project_id": pid,
        "org_id": org_id,
        "status": STATUS_COMPLETED,
        "classification": classification,
        "exit_code": exit_code,
        "persisted": persisted,
        "scan_id": scan_id,
        "started_at": started_at.isoformat(),
        "finished_at": finished_at.isoformat(),
    }

    if normalizer is not None and persisted and classification == CLASSIFICATION_DRIFT_DETECTED:
        # Normalize the verdict the ledger JUST confirmed. Skipped when the row
        # itself did not land: events pointing at a scan that does not exist are
        # worse than no events, because they look like findings nobody can trace.
        produced: Any = None
        try:
            produced = normalizer(
                db=db,
                scan=dict(summary),
                plan_output="\n".join(plan_capture or ()) or None,
            )
            if hasattr(produced, "__await__"):
                produced = await produced
        except Exception as exc:  # noqa: BLE001 - the verdict outranks its bookkeeping
            logger.warning(
                "drift normalization failed for %s (scan %s): %s", wid, scan_id, exc
            )

        # F2.8: ALERT the humans once the events exist to be talked about. Kept in
        # its OWN try/except (same tone as the neighbours above) because an alarm is
        # a courtesy layered on top of a completed observation: a misconfigured
        # webhook or an unreachable mail provider must never retroactively fail the
        # probe that already spent six minutes contacting the fleet. Dispatch is
        # additionally self-contained (it swallows its own faults), so this guard is
        # belt-and-braces rather than the only net.
        if produced:
            try:
                from services.drift.notifier import (
                    dispatch_drift_alerts,
                    fetch_events_for_scan,
                )

                alert_outcome = await dispatch_drift_alerts(
                    db,
                    workspace_id=wid,
                    project_id=pid,
                    events=await fetch_events_for_scan(db, scan_id),
                )
                logger.info(
                    "drift alerts for %s (scan %s): dispatched=%s reason=%s",
                    wid,
                    scan_id,
                    alert_outcome.get("dispatched"),
                    alert_outcome.get("reason"),
                )
            except Exception as exc:  # noqa: BLE001 - the verdict outranks its alarm
                logger.warning(
                    "drift alert dispatch failed for %s (scan %s): %s", wid, scan_id, exc
                )

    return summary


# ---------------------------------------------------------------------------
# Layer B: configuration-management drift (kanban t_e3af9830)
#
# WHO is scanned is decided PER PROJECT by ``projects.cm_drift_enabled``
# (migration 057); WHETHER the lane runs at all is decided fleet-wide by
# :func:`layer_b_master_enabled`. A due project becomes an ordinary queued
# ``verify`` run stamped ``created_by='drift-scheduler'`` - the existing
# ``cm_verify`` machinery (runner, ledger, event normalizer, notifier) does
# the rest, exactly as it does for a human-pushed verify.
# ---------------------------------------------------------------------------


async def _async_select(
    adapter: Any, sql: str, params: Optional[Dict[str, Any]] = None
) -> List[Any]:
    """Read through the adapter from ASYNC code (awaits the verb when needed).

    The async twin of :func:`_select`: inside a running event loop, hopping to
    a scratch thread (what :func:`_complete` does for sync callers) would be
    pointless overhead, so this simply awaits the coroutine when the driver
    hands one back - and accepts a plain list when it does not.
    """
    runner = getattr(adapter, "execute_query", None) or getattr(adapter, "execute_command", None)
    if runner is None:
        raise RuntimeError("adapter exposes neither execute_query nor execute_command")
    result = runner(sql, params or {})
    if hasattr(result, "__await__"):
        result = await result
    return _rows(result)


#: One-shot latch for the pre-migration warning: a database without migration
#: 057 fails EVERY sweep, and a warning every five minutes trains operators to
#: ignore the channel that matters (doctrine 2). Tests reset it via monkeypatch.
_layer_b_schema_warned = False


async def _get_layer_b_projects(adapter: Any) -> List[Dict[str, Any]]:
    """Projects with CM drift opted in, as ``{project_id, cm_tool, interval_minutes}``.

    Eligibility is the pair of gates migration 057 was written for:
    ``cm_drift_enabled = TRUE`` AND a ``cm_tool`` the runner can execute.
    Projects whose tool is NULL/'none' can never produce a verify run, so the
    SQL excludes them rather than discovering-and-refusing them per tick.

    PRE-MIGRATION DATABASES DEGRADE QUIETLY: if the query fails (columns
    absent because 057 was never applied, unreachable store, ...), log ONCE
    and return ``[]`` - Layer B stays silently off until the migration lands,
    the same discipline :func:`routers.pipeline._resolve_project_cm_tool`
    applies to a missing ``cm_tool`` column. NEVER raises.
    """
    global _layer_b_schema_warned
    if adapter is None:
        return []
    try:
        rows = await _async_select(adapter, _LAYER_B_PROJECTS_SQL, {})
    except Exception as exc:  # noqa: BLE001 - e.g. column missing pre-migration
        if not _layer_b_schema_warned:
            _layer_b_schema_warned = True
            logger.warning(
                "layer B drift disabled until migration 057 is applied "
                "(projects query failed): %s",
                exc,
            )
        else:
            logger.debug("layer B project lookup still failing: %s", exc)
        return []

    read_row = _row_mapper(("id", "cm_tool", "cm_drift_interval_minutes"))
    projects: List[Dict[str, Any]] = []
    for row in rows:
        record = read_row(row)
        project_id = str(record.get("id") or "").strip()
        if not project_id:
            continue
        projects.append(
            {
                "project_id": project_id,
                "cm_tool": str(record.get("cm_tool") or "").strip().lower(),
                "interval_minutes": _bounded_int(
                    record.get("cm_drift_interval_minutes"),
                    DEFAULT_CM_DRIFT_INTERVAL_MINUTES,
                    minimum=1,
                ),
            }
        )
    return projects


async def _last_layer_b_scan(adapter: Any, project_id: str) -> Optional[datetime]:
    """Newest Layer-B ledger stamp for ONE project, or ``None`` (never probed).

    ``drift_scans`` has no ``created_at`` (migrations 021/050): its clock is
    ``started_at``/``finished_at``, and :func:`_persist_scan` ALWAYS writes
    ``started_at``. MAX() over it is the ledger-derived cadence arithmetic
    Layer A already uses - never a stored deadline.
    """
    rows = await _async_select(
        adapter, _LAYER_B_LAST_SCAN_SQL, {"project_id": project_id}
    )
    if not rows:
        return None
    record = _row_mapper(("last_started",))(rows[0])
    return _as_utc(record.get("last_started"))


async def _first_enabled_binding(adapter: Any, project_id: str) -> str:
    """First ENABLED binding id of the project, or ``""``.

    Mirrors :func:`routers.cm._sandbox_resolve_binding`: a verify run cannot
    exist without a binding row (``cm_runs.binding_id`` is NOT NULL), so a
    project with no enabled binding is UNSCHEDULABLE, not an error.
    """
    rows = await _async_select(
        adapter, _LAYER_B_FIRST_BINDING_SQL, {"project_id": project_id}
    )
    if not rows:
        return ""
    record = _row_mapper(("id",))(rows[0])
    return str(record.get("id") or "").strip()


def _dispatch_cm_verify(run_id: str) -> str:
    """Hand a queued verify run to the ``cm`` queue; return the Celery task id.

    The lazy import mirrors :func:`routers.cm.dispatch_cm` (importing this
    module must not drag the Celery app into read-only processes). Faults
    PROPAGATE to the caller, which degrades them into a ``dispatch-failed``
    detail: a dead broker empties one sweep, it never kills the beat.
    """
    from celery_worker import celery_app  # noqa: PLC0415 - lazy by design

    task = celery_app.tasks["celery_worker.cm_verify"]
    result = task.delay(run_id=run_id)
    return str(getattr(result, "id", "") or "")


async def schedule_layer_b_scans(
    adapter: Any, *, now: Optional[datetime] = None
) -> Dict[str, Any]:
    """Enqueue CM verify runs for every DUE, OPTED-IN project. Layer B's beat.

    Per project the cadence is derived from the LEDGER, never stored: due
    means ``now >= last Layer-B scan + cm_drift_interval_minutes`` (a project
    that has never been probed is due immediately). Due projects are turned
    into ordinary queued ``verify`` runs through the existing machinery -
    audit row FIRST (``created_by='drift-scheduler'``, ``mechanism`` NULL),
    then dispatch, then best-effort task-id bookkeeping, the same ordering
    :func:`routers.cm._launch_run` uses.

    Summary::

        {"scanned": n,        # eligible projects inspected
         "enqueued": m,       # verify runs handed to the cm queue
         "skipped": k,        # not-due + no-binding + dispatch-failed + error
         "details": [...]}    # per-project {project_id, cm_tool, status, ...}

    FAIL-SOFT THROUGHOUT: the master kill switch (:data:`LAYER_B_MASTER_ENV`)
    or a missing adapter yields the zero summary; a per-project fault is
    recorded in ``details`` and the loop continues. NEVER raises - this rides
    the same beat as Layer A and must never colour it.
    """
    summary: Dict[str, Any] = {"scanned": 0, "enqueued": 0, "skipped": 0, "details": []}
    if adapter is None or not layer_b_master_enabled():
        return summary

    moment = _as_utc(now) or datetime.now(timezone.utc)
    projects = await _get_layer_b_projects(adapter)
    summary["scanned"] = len(projects)

    for project in projects:
        project_id = project["project_id"]
        detail: Dict[str, Any] = {"project_id": project_id, "cm_tool": project["cm_tool"]}
        try:
            last = await _last_layer_b_scan(adapter, project_id)
            if last is not None:
                next_due = last + timedelta(minutes=project["interval_minutes"])
                if moment < next_due:
                    detail["status"] = "not-due"
                    detail["next_due"] = next_due.isoformat()
                    summary["skipped"] += 1
                    summary["details"].append(detail)
                    continue

            binding_id = await _first_enabled_binding(adapter, project_id)
            if not binding_id:
                # Schedulable-looking project with no runnable binding: SKIP
                # and COUNT it, never fail the sweep over one half-configured
                # project (a binding can be deleted between ticks).
                detail["status"] = "no-binding"
                summary["skipped"] += 1
                summary["details"].append(detail)
                continue

            run_id = uuid.uuid4().hex
            await _execute_write(
                adapter,
                _LAYER_B_INSERT_RUN_SQL,
                {
                    "id": run_id,
                    "project_id": project_id,
                    "binding_id": binding_id,
                    "created_by": LAYER_B_RUN_ACTOR,
                },
            )
            try:
                task_id = _dispatch_cm_verify(run_id)
            except Exception as exc:  # noqa: BLE001 - broker down is survivable
                # The queued row stands (audit-first ordering), so the NEXT
                # tick reconsiders the project - same recovery as the F2.7
                # binding sweep's ``_enqueue_cm_probe``.
                logger.warning(
                    "layer B verify dispatch failed for run %s: %s", run_id, exc
                )
                detail["status"] = "dispatch-failed"
                detail["run_id"] = run_id
                summary["skipped"] += 1
                summary["details"].append(detail)
                continue

            try:
                await _execute_write(
                    adapter,
                    _LAYER_B_SET_TASK_ID_SQL,
                    {"run_id": run_id, "celery_task_id": task_id or None},
                )
            except Exception as exc:  # noqa: BLE001 - bookkeeping never undoes a dispatch
                logger.debug(
                    "could not record celery task id for layer B run %s: %s", run_id, exc
                )

            detail["status"] = "enqueued"
            detail["run_id"] = run_id
            summary["enqueued"] += 1
            summary["details"].append(detail)
        except Exception as exc:  # noqa: BLE001 - one sick project, one detail
            logger.warning(
                "layer B scheduling failed for project %s: %s", project_id, exc
            )
            detail["status"] = "error"
            detail["error"] = str(exc)
            summary["skipped"] += 1
            summary["details"].append(detail)

    if summary["enqueued"]:
        logger.info(
            "layer B drift sweep: %s project(s) inspected, %s verify run(s) enqueued, %s skipped",
            summary["scanned"],
            summary["enqueued"],
            summary["skipped"],
        )
    return summary
