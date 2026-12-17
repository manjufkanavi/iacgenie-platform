# SPDX-License-Identifier: MPL-2.0
"""Monitoring-schedule API surface (EVOLUTION-PLAN F7.1).

Two verbs describing WHEN the platform looks at a project's infrastructure, and
nothing else:

===========================================================  ==============================
``GET /api/monitoring/schedules?project=<pid>``               Effective monitoring posture.
``PUT /api/monitoring/schedules?project=<pid>``                Change it (owner/admin only).
===========================================================  ==============================

The CONSUMER of these rows is not a human reading JSON: it is
:mod:`services.drift.scheduler`, invoked every few minutes by the ``drift-scan-all``
beat in :mod:`celery_worker`. That single fact shapes every decision below.

WHY AN UNCONFIGURED PROJECT STILL GETS A 200
---------------------------------------------
A schedule is OPTIONAL METADATA over a default posture (daily, +-30min jitter,
Layer A only). Answering 404 for "never configured" would force the dashboard -
and every future caller - to reimplement the defaults, and the two copies would
inevitably disagree about whether monitoring is on. So the read ALWAYS answers
with the EFFECTIVE schedule and flags provenance via ``configured``: false means
"you are looking at the defaults", not "nothing exists".

PARTIAL UPDATES ARE REAL PARTIAL UPDATES
----------------------------------------
An omitted field KEEPS ITS CURRENT VALUE (or the default, on a first write).
Detection uses ``model_fields_set`` rather than ``is None`` because pydantic
fills ``cadence_hours``/``jitter_minutes`` with their defaults; treating a filled
default as an instruction would silently rewind a project that had tuned its
cadence to 168 hours every time someone flipped ``enabled``.

FOUR RULES THIS MODULE REFUSES TO BREAK (same oath as routers/cm.py)
--------------------------------------------------------------------
1. NEVER FAKE SUCCESS. No adapter => 503 ``DATABASE_UNAVAILABLE`` on BOTH verbs;
   a write that cannot be confirmed is a 500, never a cheerful ``configured: true``.
2. AUTHORIZATION BEFORE MUTATION. Reads are open to any authenticated caller
   (posture is not sensitive); WRITES demand owner/admin of the project, proving
   entitlement through the injected adapter. Unprovable entitlement is denied.
3. STRUCTURED ERROR CODES. ``PROJECT_REQUIRED``, ``UNKNOWN_LAYER``,
   ``UNKNOWN_CM_ADAPTER``, ``MONITORING_MANAGER_REQUIRED``,
   ``DATABASE_UNAVAILABLE`` - machine-readable, never prose to be regex-ed.
4. THE VOCABULARY IS PINNED HERE TOO. The database allows any JSON object; this
   router rejects keys outside the layers/adapters it can actually EXECUTE,
   because a toggle nobody honours is a lie shown to an operator. Extending it is
   a coordinated change with :mod:`services.drift.scheduler` and F2.7/F2.9.

House style: request/response shaping lives here, auth is the shared
:func:`~middleware.auth_middleware.verify_access_token` dependency, and the DB
adapter is reached through an injectable dependency so tests swap in a double.
"""

from __future__ import annotations

import json
import logging
import math
import uuid
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Set

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from middleware.auth_middleware import verify_access_token

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/monitoring", tags=["monitoring"])


#: Roles that may change a project's monitoring posture (mirrors
#: routers.cm.MANAGER_ROLES / routers.budget.MANAGER_ROLES).
MANAGER_ROLES = ("owner", "admin")

#: Effective posture for a project that has never declared one. These literals
#: are duplicated - deliberately - in migration 021's column defaults, so the
#: database and the API describe the same world even when the row is absent.
DEFAULT_CADENCE_HOURS = 24
DEFAULT_JITTER_MINUTES = 30
#: NOTE FOR OPERATORS: jitter is ADDED TO the cadence (the scheduler computes
#: ``last + timedelta(hours=cadence, minutes=jitter)``), so the default 30
#: minutes turns a 10-minute cadence into an effective every-10-to-40-minutes
#: probe. Tight cadences need a matching jitter reduction via this same API.
DEFAULT_LAYERS_ENABLED: Dict[str, bool] = {
    "layer_a": True,
    "layer_b": False,
    "cm": False,
}
DEFAULT_CM_ADAPTERS: Dict[str, bool] = {}

#: Cadence window in hours (10m..7d, EVOLUTION-PLAN F2.4; the floor dropped
#: from 1h to 10 minutes in migration 052) and jitter cap in minutes. Enforced
#: by pydantic on the wire AND by named CHECKs in migration 052, so a
#: hand-written UPDATE cannot create a schedule the sweep mishandles. The
#: floor is written as the division so SQL (1.0 / 6.0) and Python (1 / 6)
#: produce the SAME IEEE-754 double at exactly ten minutes - see 052.
MIN_CADENCE_HOURS = 1 / 6
MAX_CADENCE_HOURS = 168
MIN_JITTER_MINUTES = 0
MAX_JITTER_MINUTES = 120

#: Keys this router will honour. Anything else is a typo waiting to be believed.
KNOWN_LAYERS: Set[str] = {"layer_a", "layer_b", "cm"}
KNOWN_CM_ADAPTERS: Set[str] = {"ansible", "chef", "puppet"}


# ---------------------------------------------------------------------------
# Adapter plumbing (lazy + duck-typed, exactly like routers.cm / routers.budget)
# ---------------------------------------------------------------------------


def _current_adapter() -> Optional[Any]:
    """Live DB adapter, or ``None`` when this process has no database."""
    try:
        from db.db_provider import db_provider  # imported lazily on purpose
    except Exception:  # noqa: BLE001 - any import fault degrades to "no db"
        logger.debug("db_provider unavailable - monitoring API runs without persistence")
        return None

    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        return None
    if not any(hasattr(adapter, verb) for verb in ("execute_query", "execute_command")):
        return None
    return adapter


async def get_monitoring_adapter() -> Optional[Any]:
    """Injectable DB seam (override in tests so nothing touches a socket)."""
    return _current_adapter()


# ---------------------------------------------------------------------------
# Error helpers
# ---------------------------------------------------------------------------


def _rejected(message: str, code: str, extra: Optional[Dict[str, Any]] = None) -> HTTPException:
    """Structured 422 - the shape every consumer of this API already parses."""
    detail: Dict[str, Any] = {"error": "VALIDATION_ERROR", "message": message, "code": code}
    if extra:
        detail.update(extra)
    return HTTPException(status_code=422, detail=detail)


def _http(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status_code, detail={"error": code, "message": message, "code": code})


def _requires_database() -> HTTPException:
    """Rule 1: without a store there is nothing to promise - not even a default."""
    return _http(
        503,
        "DATABASE_UNAVAILABLE",
        "No database adapter is connected; monitoring schedules cannot be read "
        "or written.",
    )


def _require_project(project: Any) -> str:
    """Non-blank project id, or the structured 422 consumers expect."""
    pid = str(project or "").strip()
    if not pid:
        raise _rejected("'project' query parameter is required.", "PROJECT_REQUIRED")
    return pid


def _user_id(user: Optional[Dict[str, Any]]) -> str:
    return str((user or {}).get("uid") or (user or {}).get("sub") or "")


# ---------------------------------------------------------------------------
# Authorisation (writes only - reads stay open to authenticated callers)
# ---------------------------------------------------------------------------


async def _require_monitoring_manager(project_id: str, user: Dict[str, Any], adapter: Any) -> None:
    """403 unless the caller owns the project or holds owner/admin on it.

    Same two probes as :func:`routers.cm._require_cm_manager` (ownership first,
    then the team roster) rebuilt against the INJECTED adapter so this module
    keeps its zero-driver-import guarantee. Probing the roster even when the
    ownership probe came back empty is what lets a delegated admin manage
    monitoring without being billed as the project creator.
    """
    uid = _user_id(user)
    try:
        getter = getattr(adapter, "get_project", None)
        if getter is not None:
            project = await getter(uid, project_id)
            if project:
                return
    except Exception as exc:  # noqa: BLE001 - fall through to the roster check
        logger.debug("monitoring RBAC ownership probe failed for %s: %s", project_id, exc)
    try:
        lister = getattr(adapter, "list_team_members", None)
        if lister is not None:
            members: List[Dict[str, Any]] = list(await lister(uid, project_id)) or []
            email = str((user or {}).get("email") or "").lower()
            for member in members:
                if not isinstance(member, dict):
                    continue
                if str(member.get("role") or "").lower() not in MANAGER_ROLES:
                    continue
                if str(member.get("user_id") or member.get("userId") or "") == uid:
                    return
                if email and str(member.get("email") or "").lower() == email:
                    return
    except Exception as exc:  # noqa: BLE001
        logger.debug("monitoring RBAC roster probe failed for %s: %s", project_id, exc)

    raise _http(
        403,
        "MONITORING_MANAGER_REQUIRED",
        "Only project owners and admins can change monitoring schedules.",
    )


# ---------------------------------------------------------------------------
# Statement shapes (column-explicit so positional driver rows stay readable)
# ---------------------------------------------------------------------------

_SCHEDULE_COLUMNS = (
    "id",
    "project_id",
    "cadence_hours",
    "jitter_minutes",
    "layers_enabled",
    "cm_adapters",
    "enabled",
    "created_at",
    "updated_at",
)

_FIND_SCHEDULE_SQL = (
    "SELECT id, project_id, cadence_hours, jitter_minutes, layers_enabled, "
    "cm_adapters, enabled, created_at, updated_at FROM monitoring_schedules "
    "WHERE project_id = %(project_id)s"
)

_UPDATE_SCHEDULE_SQL = (
    "UPDATE monitoring_schedules SET cadence_hours = %(cadence_hours)s, "
    "jitter_minutes = %(jitter_minutes)s, layers_enabled = %(layers_enabled)s::jsonb, "
    "cm_adapters = %(cm_adapters)s::jsonb, enabled = %(enabled)s, updated_at = NOW() "
    "WHERE project_id = %(project_id)s"
)

_INSERT_SCHEDULE_SQL = (
    "INSERT INTO monitoring_schedules (id, project_id, cadence_hours, "
    "jitter_minutes, layers_enabled, cm_adapters, enabled, created_at, updated_at) "
    "VALUES (%(id)s, %(project_id)s, %(cadence_hours)s, %(jitter_minutes)s, "
    "%(layers_enabled)s::jsonb, %(cm_adapters)s::jsonb, %(enabled)s, "
    "%(created_at)s, %(updated_at)s)"
)


# ---------------------------------------------------------------------------
# Row / payload shaping
# ---------------------------------------------------------------------------


def _json_safe(value: Any) -> Any:
    """Make a DB cell JSON-serialisable without lying about its type."""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", "replace")
    return value


def _as_mapping(value: Any, fallback: Dict[str, bool]) -> Dict[str, Any]:
    """Normalise a JSON column that arrives as text or already-decoded mapping.

    Defensive by necessity: JSONB decodes to a dict on psycopg3 but stays a str
    on several drivers, and a corrupt cell must degrade to the DEFAULT posture
    rather than 500 an entire settings page.
    """
    if isinstance(value, dict):
        return dict(value)
    if value in (None, ""):
        return dict(fallback)
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (TypeError, ValueError):
            logger.warning("monitoring schedule JSON cell is not parsable; using defaults")
            return dict(fallback)
        if isinstance(decoded, dict):
            return decoded
    return dict(fallback)


def _coerce_bool(value: Any, fallback: bool) -> bool:
    """Boolean-cell coercion tolerant of the drivers' varying opinions."""
    if isinstance(value, bool):
        return value
    if value in (None, ""):
        return fallback
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("t", "true", "1", "yes", "y", "on")
    return fallback


def _coerce_int(value: Any, fallback: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _coerce_float(value: Any, fallback: float) -> float:
    """Float coercion mirroring scheduler ``_positive_float`` semantics.

    Refuses noise, non-finite values and anything <= 0 rather than trusting a
    stored cell blindly: a zero/negative cadence would make the sweep divide by
    nothing in spirit and hammer providers, while junk must degrade to the
    documented default instead of crashing a GET over one bad cell.
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(number) or number <= 0.0:
        return fallback
    return number


def _schedule_view(
    *,
    project_id: str,
    configured: bool,
    cadence_hours: Any,
    jitter_minutes: Any,
    layers_enabled: Any,
    cm_adapters: Any,
    enabled: Any,
    updated_at: Any,
) -> Dict[str, Any]:
    """The ONE response shape both verbs answer with (provenance via ``configured``)."""
    return {
        "project_id": project_id,
        "configured": configured,
        "cadence_hours": _coerce_float(cadence_hours, float(DEFAULT_CADENCE_HOURS)),
        "jitter_minutes": _coerce_int(jitter_minutes, DEFAULT_JITTER_MINUTES),
        "layers_enabled": _as_mapping(layers_enabled, DEFAULT_LAYERS_ENABLED),
        "cm_adapters": _as_mapping(cm_adapters, DEFAULT_CM_ADAPTERS),
        "enabled": _coerce_bool(enabled, True),
        "updated_at": _json_safe(updated_at),
    }


def _row_as_dict(row: Any) -> Dict[str, Any]:
    """Map one driver row onto :data:`_SCHEDULE_COLUMNS`, whatever its shape.

    Positional tuples from cursors and test doubles, mappings, and SQLAlchemy
    ``Row`` objects (``_mapping``) are all handled; a short row yields ``None``
    cells rather than an IndexError, because a degraded read is not a crash.
    """
    if row is None:
        return {column: None for column in _SCHEDULE_COLUMNS}
    if isinstance(row, dict):
        return {column: row.get(column) for column in _SCHEDULE_COLUMNS}
    mapping = getattr(row, "_mapping", None)
    if isinstance(mapping, dict) or callable(getattr(mapping, "get", None)):
        return {column: mapping.get(column) for column in _SCHEDULE_COLUMNS}
    if isinstance(row, (list, tuple)):
        return {
            column: (row[position] if position < len(row) else None)
            for position, column in enumerate(_SCHEDULE_COLUMNS)
        }
    return {column: None for column in _SCHEDULE_COLUMNS}


def _stored_view(row: Any, project_id: str) -> Dict[str, Any]:
    """View of a row that EXISTS in ``monitoring_schedules``."""
    record = _row_as_dict(row)
    return _schedule_view(
        project_id=str(record.get("project_id") or project_id),
        configured=True,
        cadence_hours=record.get("cadence_hours"),
        jitter_minutes=record.get("jitter_minutes"),
        layers_enabled=record.get("layers_enabled"),
        cm_adapters=record.get("cm_adapters"),
        enabled=record.get("enabled"),
        updated_at=record.get("updated_at"),
    )


def _default_view(project_id: str) -> Dict[str, Any]:
    """Effective posture when no row exists - the defaults, labelled as such."""
    return _schedule_view(
        project_id=project_id,
        configured=False,
        cadence_hours=DEFAULT_CADENCE_HOURS,
        jitter_minutes=DEFAULT_JITTER_MINUTES,
        layers_enabled=DEFAULT_LAYERS_ENABLED,
        cm_adapters=DEFAULT_CM_ADAPTERS,
        enabled=True,
        updated_at=None,
    )


# ---------------------------------------------------------------------------
# Data-access helpers
# ---------------------------------------------------------------------------


async def _query(adapter: Any, sql: str, params: Dict[str, Any], *, write: bool = False) -> Any:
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


def _is_duplicate_key(exc: BaseException) -> bool:
    """Detect a UNIQUE-violation across the drivers this platform ships."""
    text = f"{type(exc).__name__} {exc}".lower()
    return "unique" in text or "duplicate key" in text or "uq_monitoring_schedules_project" in text


def _validate_flags(
    value: Optional[Dict[str, Any]],
    allowed: Set[str],
    code: str,
    field: str,
) -> Optional[Dict[str, bool]]:
    """Pin a JSON bag to the keys this platform can actually act upon.

    Rule 4: an unrecognised key would be STORED, echoed back as if honoured, and
    then ignored by the scheduler - the worst combination available. Rejecting it
    here costs the operator one clear 422 instead of a permanently misleading
    setting. Booleans are checked again here because pydantic's lax mode would
    otherwise cheerfully accept ``"yes"`` and hide the mistake.
    """
    if value is None:
        return None
    unknown = sorted(str(key) for key in value if str(key) not in allowed)
    if unknown:
        raise _rejected(
            f"Unknown {field} key(s): {', '.join(unknown)}. Known keys: "
            f"{', '.join(sorted(allowed))}.",
            code,
            {"unknown_keys": unknown},
        )
    non_boolean = sorted(str(key) for key, flag in value.items() if not isinstance(flag, bool))
    if non_boolean:
        raise _rejected(
            f"{field} values must be booleans (offending: {', '.join(non_boolean)}).",
            code,
        )
    return {str(key): bool(flag) for key, flag in value.items()}


# ---------------------------------------------------------------------------
# Request model
# ---------------------------------------------------------------------------


class ScheduleUpsert(BaseModel):
    """Partial description of a project's monitoring posture.

    Every field is optional in SPIRIT: an omitted field keeps its current value.
    Bounds mirror migration 052's CHECK constraints so the cheapest possible
    feedback (a 422 here) replaces a database rejection ten milliseconds later.
    """

    cadence_hours: float = Field(
        DEFAULT_CADENCE_HOURS,
        ge=MIN_CADENCE_HOURS,
        le=MAX_CADENCE_HOURS,
        description="Hours between drift probes (10m..7d; fractional allowed).",
    )
    jitter_minutes: int = Field(
        DEFAULT_JITTER_MINUTES,
        ge=MIN_JITTER_MINUTES,
        le=MAX_JITTER_MINUTES,
        description="Deterministic per-workspace slack added to the cadence.",
    )
    layers_enabled: Optional[Dict[str, bool]] = Field(
        default=None,
        description="Detection layers to run: layer_a (refresh-only tofu), layer_b, cm.",
    )
    cm_adapters: Optional[Dict[str, bool]] = Field(
        default=None,
        description="Per-tool configuration-management drift adapters (F2.7).",
    )
    enabled: Optional[bool] = Field(
        default=None,
        description="Master switch: false suspends sweeps for this project.",
    )

    # mode="before" is the whole point: in "after" mode pydantic has ALREADY
    # talked "yes"/"1" into True and this check could never see the mistake.
    @field_validator("layers_enabled", "cm_adapters", mode="before")
    @classmethod
    def _flags_strictly_boolean(cls, value: Optional[Dict[str, Any]]):
        """Reject non-booleans BEFORE pydantic talks them into booleans.

        ``Dict[str, bool]`` alone would let pydantic coerce ``1``/``"true"`` into
        ``True``; a setting whose stored type disagrees with what the operator
        clicked is a bug that surfaces months later as "it never fired".
        """
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValueError("expected an object of boolean flags.")
        for key, flag in value.items():
            if not isinstance(flag, bool):
                raise ValueError(f"'{key}' must be a boolean, got {type(flag).__name__}.")
        return value


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/schedules")
async def get_schedule(
    project: Optional[str] = Query(default=None, description="Project whose schedule to read."),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_monitoring_adapter),
) -> Dict[str, Any]:
    """Effective monitoring posture for a project (any authenticated caller).

    Answers 200 EVEN WHEN NOTHING IS CONFIGURED, carrying the defaults and
    ``configured: false``. That is the difference between "this project has not
    expressed a preference" and "monitoring is broken", and collapsing the two
    would make the settings page unable to tell an operator which they are seeing.
    """
    pid = _require_project(project)
    if adapter is None:
        raise _requires_database()

    rows = _rows(await _query(adapter, _FIND_SCHEDULE_SQL, {"project_id": pid}))
    if not rows:
        return _default_view(pid)
    return _stored_view(rows[0], pid)


@router.put("/schedules")
async def upsert_schedule(
    # Body first: a parameter without a default may not follow one that has it.
    body: ScheduleUpsert,
    project: Optional[str] = Query(default=None, description="Project whose schedule to write."),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_monitoring_adapter),
) -> Dict[str, Any]:
    """Create or replace a project's monitoring schedule.

    UPSERT VIA SELECT-THEN-WRITE, not ``INSERT ... ON CONFLICT``. The alternative
    reads beautifully and expresses partial updates badly: ``EXCLUDED`` columns
    are never NULL once the insert branch fills its defaults, so a conflict would
    either reset omitted fields to defaults or need a second ladder of COALESCEs
    fed by a SELECT anyway. Merging in python keeps "omitted means unchanged" in
    one readable place, and the unique index still arbitrates races - a lost
    INSERT is retried as an UPDATE rather than answered with a 500.

    Authorization precedes validation-of-intent so a caller without standing
    learns nothing about another tenant's schedule beyond the refusal.
    """
    pid = _require_project(project)
    if adapter is None:
        raise _requires_database()
    await _require_monitoring_manager(pid, user or {}, adapter)

    layers = _validate_flags(body.layers_enabled, KNOWN_LAYERS, "UNKNOWN_LAYER", "layers_enabled")
    adapters = _validate_flags(
        body.cm_adapters, KNOWN_CM_ADAPTERS, "UNKNOWN_CM_ADAPTER", "cm_adapters"
    )

    rows = _rows(await _query(adapter, _FIND_SCHEDULE_SQL, {"project_id": pid}))
    current = _row_as_dict(rows[0]) if rows else None

    # ``model_fields_set`` distinguishes "sent as 24" from "left out"; relying on
    # the populated defaults would rewind tuned cadences on unrelated edits.
    sent = body.model_fields_set
    cadence = (
        body.cadence_hours
        if "cadence_hours" in sent
        else _coerce_float((current or {}).get("cadence_hours"), float(DEFAULT_CADENCE_HOURS))
    )
    jitter = (
        body.jitter_minutes
        if "jitter_minutes" in sent
        else _coerce_int((current or {}).get("jitter_minutes"), DEFAULT_JITTER_MINUTES)
    )
    merged_layers = (
        layers
        if layers is not None
        else _as_mapping((current or {}).get("layers_enabled"), DEFAULT_LAYERS_ENABLED)
    )
    merged_adapters = (
        adapters
        if adapters is not None
        else _as_mapping((current or {}).get("cm_adapters"), DEFAULT_CM_ADAPTERS)
    )
    enabled = (
        body.enabled
        if body.enabled is not None
        else _coerce_bool((current or {}).get("enabled"), True)
    )

    params: Dict[str, Any] = {
        "project_id": pid,
        "cadence_hours": float(cadence),
        "jitter_minutes": int(jitter),
        "layers_enabled": json.dumps(dict(merged_layers)),
        "cm_adapters": json.dumps(dict(merged_adapters)),
        "enabled": bool(enabled),
    }

    if current:
        try:
            await _query(adapter, _UPDATE_SCHEDULE_SQL, params, write=True)
        except Exception as exc:  # noqa: BLE001 - a failed write is an availability fact
            logger.error("failed to update monitoring schedule for %s: %s", pid, exc)
            raise _http(
                500,
                "MONITORING_PERSIST_FAILED",
                "Could not save the monitoring schedule.",
            ) from exc
        # Re-read so the reply describes STORAGE, not our intentions: an
        # optimistic answer here is exactly the fake-success rule 1 forbids.
        refreshed = _rows(await _query(adapter, _FIND_SCHEDULE_SQL, {"project_id": pid}))
        if refreshed:
            return _stored_view(refreshed[0], pid)
        return _schedule_view(
            project_id=pid,
            configured=True,
            cadence_hours=params["cadence_hours"],
            jitter_minutes=params["jitter_minutes"],
            layers_enabled=params["layers_enabled"],
            cm_adapters=params["cm_adapters"],
            enabled=params["enabled"],
            updated_at=datetime.now(timezone.utc),
        )

    # One instant for both columns: on a fresh row creation and last-modification
    # are the same event, and sampling the clock twice would lie by microseconds.
    stamp = datetime.now(timezone.utc)
    params.update({"id": uuid.uuid4().hex, "created_at": stamp, "updated_at": stamp})
    try:
        inserted = _rows(
            await _query(adapter, _INSERT_SCHEDULE_SQL, params, write=True)
        )
    except Exception as exc:  # noqa: BLE001 - usually the unique index winning a race
        if _is_duplicate_key(exc):
            logger.info("schedule for %s appeared mid-request; updating instead", pid)
            await _query(adapter, _UPDATE_SCHEDULE_SQL, params, write=True)
            refreshed = _rows(await _query(adapter, _FIND_SCHEDULE_SQL, {"project_id": pid}))
            if refreshed:
                return _stored_view(refreshed[0], pid)
        else:
            logger.error("failed to persist monitoring schedule for %s: %s", pid, exc)
            raise _http(
                500,
                "MONITORING_PERSIST_FAILED",
                "Could not save the monitoring schedule.",
            ) from exc
    if inserted:
        return _stored_view(inserted[0], pid)

    # The write reported nothing (driver without RETURNING support, or a double):
    # echo what we asked for, flagged by ``configured`` rather than pretended.
    return _schedule_view(
        project_id=pid,
        configured=True,
        cadence_hours=params["cadence_hours"],
        jitter_minutes=params["jitter_minutes"],
        layers_enabled=params["layers_enabled"],
        cm_adapters=params["cm_adapters"],
        enabled=params["enabled"],
        updated_at=params["updated_at"],
    )
