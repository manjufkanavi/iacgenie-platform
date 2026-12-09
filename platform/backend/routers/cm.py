"""Configuration-Management API surface (EVOLUTION-PLAN F1.2).

Seven verbs over the pinned runner images shipped by F1.1
(``infra/runner-images/``) and executed by :mod:`services.cm_runner`:

================================================================  ==========================================
``POST /api/cm/{pid}/bindings``                                    Declare a binding (tool + inventory).
``GET  /api/cm/{pid}/bindings``                                    List them (filter by type/enabled).
``POST /api/cm/{pid}/runs``                                        Enqueue a CONVERGE (mutating) run.
``POST /api/cm/{pid}/verify``                                      Enqueue a VERIFY (look-only) run.
``POST /api/cm/{pid}/dry-run``                                     Run check-mode SYNCHRONOUSLY.
``GET  /api/cm/{pid}/runs``                                        Run history, newest first.
``GET  /api/cm/{pid}/inventory``                                   Aggregate every binding's targets.
================================================================  ==========================================

Streaming is FREE here: the Celery tasks publish ``WorkflowEvent``s on the Redis
job channel keyed by the RUN id, and :mod:`routers.ws_pipeline` already forwards
whatever it sees on that channel to clients connected at ``/ws/{run_id}``. No
WebSocket code changed, so a browser watching a converge sees
``stage_started`` -> ``log_entry``* -> ``session_complete``.

WHY A SEPARATE ROUTER MODULE (SAME DISCIPLINE AS budget.py / cost.py)
---------------------------------------------------------------------
The adapter is resolved LAZILY behind an injectable dependency, so this module
imports - and tests - on a machine with no database drivers installed. Mutations
additionally require an owner/admin of the project, reusing the same role
vocabulary as :mod:`routers.budget`.

FOUR RULES THIS MODULE REFUSES TO BREAK
--------------------------------------
1. NEVER FAKE SUCCESS. No adapter => a mutation answers 503, never a fictional
   ``201``. No docker/image => 503 ``RUNTIME_UNAVAILABLE``. A dispatched run that
   cannot be queued leaves its row ``queued`` and says so (``QUEUE_UNAVAILABLE``).
2. TENANT BOUNDARIES ARE ABSOLUTE. A binding belonging to project A is a 404 when
   addressed under project B - existence across tenants is not disclosed.
3. VALIDATION ANSWERS STRUCTURED CODES. Machine-readable ``code`` fields
   (``BINDING_EXISTS``, ``ARGV_NOT_ALLOWED``, ``BINDING_NOT_FOUND``, ...) instead
   of prose the frontend has to regex.
4. A DRY-RUN IS LABELLED AS ONE. It executes the LOOK-ONLY vector of the tool
   (``--check --diff`` / ``bolt plan show --noop`` / an InsSpec profile preflight)
   and reports the tool's own exit code. Chef has no native noop; its "dry-run"
   is a profile preflight and the response never pretends otherwise. Secrets are
   deliberately NOT resolved in the API process (see the endpoint docstring).

House style: request/response models live here, auth is the shared
:func:`~middleware.auth_middleware.verify_access_token` dependency, and the DB
adapter is reachable through a dependency so tests can swap it for a double.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from middleware.auth_middleware import verify_access_token
from services import cm_runner
from services.cm_runner import (
    CmArgvRejected,
    CmBindingRejected,
    CmRuntimeError,
    FINISH_RUN_SQL,
    RECORD_RUN_PLAN_SQL,
    row_to_dict,
    truncate_log_tail,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/cm", tags=["configuration-management"])


#: Roles that may mutate a project's configuration management (mirrors
#: routers.budget.MANAGER_ROLES / routers.crud.check_admin_or_owner).
MANAGER_ROLES = ("owner", "admin")

#: Page window for GET /runs.
DEFAULT_RUN_LIMIT = 50
MAX_RUN_LIMIT = 200


# ---------------------------------------------------------------------------
# Adapter plumbing (lazy + duck-typed, exactly like routers.budget / routers.cost)
# ---------------------------------------------------------------------------


def _current_adapter() -> Optional[Any]:
    """Live DB adapter, or ``None`` when this process has no database."""
    try:
        from db.db_provider import db_provider  # imported lazily on purpose
    except Exception:  # noqa: BLE001 - any import fault degrades to "no db"
        logger.debug("db_provider unavailable - cm API runs without persistence")
        return None

    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        return None
    if not any(hasattr(adapter, verb) for verb in ("execute_query", "execute_command")):
        return None
    return adapter


async def get_cm_adapter() -> Optional[Any]:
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
    """Rule 1: without a store there is nothing to promise."""
    return _http(
        503,
        "CM_NO_DATABASE",
        "No database adapter is connected; configuration-management state cannot "
        "be read or written.",
    )


def _clean_project_id(project_id: Any) -> str:
    pid = str(project_id or "").strip()
    if not pid:
        raise _rejected("'project_id' must not be blank.", "PROJECT_ID_REQUIRED")
    return pid


def _user_id(user: Optional[Dict[str, Any]]) -> str:
    return str((user or {}).get("uid") or (user or {}).get("sub") or "")


# ---------------------------------------------------------------------------
# Authorisation (mutations only - reads stay open to authenticated callers)
# ---------------------------------------------------------------------------


async def _require_cm_manager(project_id: str, user: Dict[str, Any], adapter: Any) -> None:
    """403 unless the caller owns the project or holds owner/admin on it.

    Logic mirrors :func:`routers.budget._require_budget_manager` (ownership
    first, then the team roster) rebuilt against the INJECTED adapter so this
    module keeps its zero-driver-import guarantee. Entitlement that cannot be
    PROVED is a denial.
    """
    uid = _user_id(user)
    try:
        getter = getattr(adapter, "get_project", None)
        if getter is not None:
            project = await getter(uid, project_id)
            if project:
                return
    except Exception as exc:  # noqa: BLE001 - fall through to the roster check
        logger.debug("cm RBAC ownership probe failed for %s: %s", project_id, exc)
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
        logger.debug("cm RBAC roster probe failed for %s: %s", project_id, exc)

    raise _http(
        403,
        "CM_MANAGER_REQUIRED",
        "Only project owners and admins can change configuration management.",
    )


# ---------------------------------------------------------------------------
# Statement shapes (column-explicit so positional driver rows stay readable)
# ---------------------------------------------------------------------------

_BINDING_COLUMNS = (
    "id",
    "project_id",
    "name",
    "cm_type",
    "inventory",
    "config",
    "secret_ref",
    "enabled",
    "created_by",
    "created_at",
    "updated_at",
)

_INSERT_BINDING_SQL = (
    "INSERT INTO cm_bindings (id, project_id, name, cm_type, inventory, config, "
    "secret_ref, enabled, created_by) VALUES (%(id)s, %(project_id)s, %(name)s, "
    "%(cm_type)s, %(inventory)s::jsonb, %(config)s::jsonb, %(secret_ref)s, "
    "%(enabled)s, %(created_by)s) RETURNING "
    "id, project_id, name, cm_type, inventory, config, secret_ref, enabled, "
    "created_by, created_at, updated_at"
)

_FIND_BINDING_SQL = (
    "SELECT id, project_id, name, cm_type, inventory, config, secret_ref, enabled, "
    "created_by, created_at, updated_at FROM cm_bindings "
    "WHERE project_id = %(project_id)s AND id = %(binding_id)s"
)

_FIND_BINDING_BY_NAME_SQL = (
    "SELECT id FROM cm_bindings WHERE project_id = %(project_id)s AND name = %(name)s"
)

_LIST_BINDINGS_SQL = (
    "SELECT id, project_id, name, cm_type, inventory, config, secret_ref, enabled, "
    "created_by, created_at, updated_at FROM cm_bindings WHERE project_id = %(project_id)s"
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

_SET_TASK_ID_SQL = (
    "UPDATE cm_runs SET celery_task_id = %(celery_task_id)s WHERE id = %(run_id)s"
)

_GET_RUN_SQL = (
    "SELECT id, project_id, binding_id, kind, status, image, exit_code, summary, "
    "celery_task_id, error, created_by, started_at, finished_at, created_at "
    "FROM cm_runs WHERE id = %(run_id)s AND project_id = %(project_id)s"
)

_LIST_RUNS_SQL = (
    "SELECT id, project_id, binding_id, kind, status, image, exit_code, summary, "
    "celery_task_id, error, created_by, started_at, finished_at, created_at "
    "FROM cm_runs WHERE project_id = %(project_id)s"
)

_LIST_INVENTORY_SQL = (
    "SELECT id, name, cm_type, inventory FROM cm_bindings "
    "WHERE project_id = %(project_id)s AND enabled = TRUE ORDER BY name"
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


def _binding_view(row: Any) -> Dict[str, Any]:
    record = row_to_dict(row, _BINDING_COLUMNS)
    return {
        "id": record.get("id"),
        "project_id": record.get("project_id"),
        "name": record.get("name"),
        "cm_type": record.get("cm_type"),
        "inventory": _as_payload(record.get("inventory")),
        "config": _as_payload(record.get("config")),
        # A KV PATH is metadata, not a credential - safe to echo (house rule:
        # paths and counts only, contents never).
        "secret_ref": record.get("secret_ref"),
        "enabled": bool(record.get("enabled")),
        "created_by": record.get("created_by"),
        "created_at": _json_safe(record.get("created_at")),
        "updated_at": _json_safe(record.get("updated_at")),
    }


def _run_view(row: Any) -> Dict[str, Any]:
    record = row_to_dict(row, _RUN_COLUMNS)
    return {
        "id": record.get("id"),
        "project_id": record.get("project_id"),
        "binding_id": record.get("binding_id"),
        "kind": record.get("kind"),
        "status": record.get("status"),
        "image": record.get("image"),
        "exit_code": record.get("exit_code"),
        "summary": _as_payload(record.get("summary")),
        "celery_task_id": record.get("celery_task_id"),
        "error": record.get("error"),
        "created_by": record.get("created_by"),
        "started_at": _json_safe(record.get("started_at")),
        "finished_at": _json_safe(record.get("finished_at")),
        "created_at": _json_safe(record.get("created_at")),
    }


def _as_payload(value: Any) -> Any:
    """JSONB cells arrive as str (some drivers) or dict/list - normalise both."""
    if isinstance(value, (dict, list)):
        return value
    if value in (None, ""):
        return {}
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (TypeError, ValueError):
            return value
    return value


# ---------------------------------------------------------------------------
# Celery dispatch seam (tests monkeypatch THIS, never Celery itself)
# ---------------------------------------------------------------------------


def dispatch_cm(task_name: str, run_id: str) -> str:
    """Hand a run to the ``cm`` queue and return the Celery task id.

    The import is lazy on purpose: importing this router must not drag the Celery
    app (broker URL, serializers) into a process that only serves reads - the
    same precaution :mod:`routers.workflow` takes. Failures PROPAGATE; the caller
    turns them into an honest 503 rather than swallowing them.
    """
    from celery_worker import celery_app  # noqa: PLC0415 - lazy by design

    task = celery_app.tasks[f"celery_worker.{task_name}"]
    result = task.delay(run_id=run_id)
    return str(getattr(result, "id", "") or "")


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class BindingCreate(BaseModel):
    """Declare one configuration-management binding for a project."""

    name: str = Field(min_length=1, max_length=128)
    cm_type: Literal["ansible", "chef", "puppet"]
    inventory: Dict[str, Any] = Field(default_factory=dict)
    config: Dict[str, Any] = Field(default_factory=dict)
    secret_ref: Optional[str] = Field(
        default=None,
        description=(
            "OpenBao/Vault KV PATH holding this binding's credentials. Injected "
            "into the runner container as CM_SECRET at run time; never logged."
        ),
    )
    enabled: bool = True


class RunRequest(BaseModel):
    """Launch a run for an existing binding."""

    binding_id: str = Field(min_length=1)


class DryRunRequest(BaseModel):
    """Preview a binding in check mode (synchronous)."""

    binding_id: str = Field(min_length=1)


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


async def _fetch_binding(adapter: Any, project_id: str, binding_id: str) -> Dict[str, Any]:
    """Binding scoped to the project, or a 404 that discloses nothing.

    Tenant rule: addressing project A's binding under project B answers exactly
    the same 404 as a nonexistent id, so the API cannot be used to enumerate
    other tenants' bindings.
    """
    rows = _rows(
        await _query(
            adapter,
            _FIND_BINDING_SQL,
            {"project_id": project_id, "binding_id": str(binding_id or "").strip()},
        )
    )
    if not rows:
        raise _http(
            404,
            "BINDING_NOT_FOUND",
            f"No configuration-management binding '{binding_id}' in this project.",
        )
    return _binding_view(rows[0])


async def _insert_run(
    adapter: Any,
    *,
    project_id: str,
    binding: Dict[str, Any],
    kind: str,
    status: str,
    celery_task_id: Optional[str],
    created_by: str,
) -> Dict[str, Any]:
    run_id = uuid.uuid4().hex
    inserted = _rows(
        await _query(
            adapter,
            _INSERT_RUN_SQL,
            {
                "id": run_id,
                "project_id": project_id,
                "binding_id": binding["id"],
                "kind": kind,
                "status": status,
                "celery_task_id": celery_task_id,
                "created_by": created_by,
            },
            write=True,
        )
    )
    if inserted:
        return _run_view(inserted[0])
    # The insert reported nothing: echo the values WE asked for, flagged as such.
    return {
        "id": run_id,
        "project_id": project_id,
        "binding_id": binding["id"],
        "kind": kind,
        "status": status,
        "image": None,
        "exit_code": None,
        "summary": {},
        "celery_task_id": celery_task_id,
        "error": None,
        "created_by": created_by,
        "started_at": None,
        "finished_at": None,
        "created_at": None,
    }


async def _launch_run(
    adapter: Any,
    *,
    project_id: str,
    binding: Dict[str, Any],
    kind: str,
    task_name: str,
    user: Dict[str, Any],
) -> Dict[str, Any]:
    """Persist a ``queued`` run, then enqueue it on the ``cm`` queue.

    Ordering matters: the row is written BEFORE the dispatch, so a broker outage
    costs an operator a visible ``queued`` row plus a 503 - never a run that
    happened invisibly, and never a 202 for work nobody picked up.
    """
    run = await _insert_run(
        adapter,
        project_id=project_id,
        binding=binding,
        kind=kind,
        status=cm_runner.STATUS_QUEUED,
        celery_task_id=None,
        created_by=_user_id(user),
    )
    try:
        task_id = dispatch_cm(task_name, run["id"])
    except Exception as exc:  # noqa: BLE001 - broker down is an availability fact
        logger.error("cm %s dispatch failed for run %s: %s", task_name, run["id"], exc)
        raise _http(
            503,
            "QUEUE_UNAVAILABLE",
            "The run was recorded but could not be queued; retry when the "
            "worker/broker is reachable.",
        ) from exc

    try:
        await _query(
            adapter,
            _SET_TASK_ID_SQL,
            {"run_id": run["id"], "celery_task_id": task_id or None},
            write=True,
        )
    except Exception as exc:  # noqa: BLE001 - bookkeeping must not undo a dispatch
        logger.warning("could not record celery task id for run %s: %s", run["id"], exc)
    run["celery_task_id"] = task_id or None
    return run


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post("/{project_id}/bindings", status_code=201)
async def create_binding(
    project_id: str,
    body: BindingCreate,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_cm_adapter),
) -> Dict[str, Any]:
    """Declare a binding: which tool manages this project, and where.

    ``config.argv`` is validated AGAINST THE TOOL ALLOWLIST at declaration time
    (``ARGV_NOT_ALLOWED``), so a nonsensical command vector is caught here rather
    than as an inscrutable exec failure inside a throwaway container hours later.
    """
    pid = _clean_project_id(project_id)
    if adapter is None:
        raise _requires_database()
    await _require_cm_manager(pid, user or {}, adapter)

    name = str(body.name or "").strip()
    if not name:
        raise _rejected("'name' must not be blank.", "BINDING_NAME_REQUIRED")

    # Validate the override BEFORE touching the database: a rejected binding must
    # not leave a half-created row behind.
    config = dict(body.config or {})
    if config.get("argv") is not None:
        try:
            config["argv"] = cm_runner.validate_argv(body.cm_type, config["argv"])
        except CmArgvRejected as exc:
            raise _rejected(str(exc), "ARGV_NOT_ALLOWED") from exc

    existing = _rows(
        await _query(adapter, _FIND_BINDING_BY_NAME_SQL, {"project_id": pid, "name": name})
    )
    if existing:
        raise _http(
            409,
            "BINDING_EXISTS",
            f"A binding named '{name}' already exists in this project.",
        )

    try:
        inserted = _rows(
            await _query(
                adapter,
                _INSERT_BINDING_SQL,
                {
                    "id": uuid.uuid4().hex,
                    "project_id": pid,
                    "name": name,
                    "cm_type": body.cm_type,
                    "inventory": json.dumps(body.inventory or {}),
                    "config": json.dumps(config),
                    "secret_ref": (body.secret_ref or "").strip() or None,
                    "enabled": bool(body.enabled),
                    "created_by": _user_id(user),
                },
                write=True,
            )
        )
    except Exception as exc:  # noqa: BLE001 - race loser on the UNIQUE pair
        if _is_duplicate_key(exc):
            raise _http(
                409,
                "BINDING_EXISTS",
                f"A binding named '{name}' already exists in this project.",
            ) from exc
        logger.error("failed to persist cm binding for %s: %s", pid, exc)
        raise _http(
            500,
            "CM_PERSIST_FAILED",
            "Could not persist the configuration-management binding.",
        ) from exc

    if not inserted:
        raise _http(
            500,
            "CM_PERSIST_FAILED",
            "The binding was not confirmed in storage; nothing was created.",
        )
    return {"binding": _binding_view(inserted[0]), "persisted": True}


def _is_duplicate_key(exc: BaseException) -> bool:
    """Detect a UNIQUE-violation across the drivers this platform ships."""
    text = f"{type(exc).__name__} {exc}".lower()
    return "unique" in text or "duplicate key" in text or "uq_cm_bindings_project_name" in text


@router.get("/{project_id}/bindings")
async def list_bindings(
    project_id: str,
    cm_type: Optional[str] = Query(default=None, description="Filter by tool."),
    enabled: Optional[bool] = Query(default=None, description="Filter by enabled flag."),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_cm_adapter),
) -> Dict[str, Any]:
    """Declared bindings for a project (any authenticated caller may read)."""
    pid = _clean_project_id(project_id)
    if adapter is None:
        return {"bindings": [], "count": 0, "db_connected": False}

    sql = _LIST_BINDINGS_SQL
    params: Dict[str, Any] = {"project_id": pid}
    clauses: List[str] = []
    if cm_type:
        clauses.append(" AND cm_type = %(cm_type)s")
        params["cm_type"] = str(cm_type).strip().lower()
    if enabled is not None:
        clauses.append(" AND enabled = %(enabled)s")
        params["enabled"] = bool(enabled)
    sql += "".join(clauses) + " ORDER BY created_at DESC"

    rows = _rows(await _query(adapter, sql, params))
    bindings = [_binding_view(row) for row in rows]
    return {"bindings": bindings, "count": len(bindings), "db_connected": True}


@router.post("/{project_id}/runs", status_code=202)
async def launch_run(
    project_id: str,
    body: RunRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_cm_adapter),
) -> Dict[str, Any]:
    """Enqueue a CONVERGE - this MUTATES the targets named in the inventory.

    Progress streams at ``/ws/{run_id}``; the row is the durable record.
    """
    pid = _clean_project_id(project_id)
    if adapter is None:
        raise _requires_database()
    await _require_cm_manager(pid, user or {}, adapter)
    binding = await _fetch_binding(adapter, pid, body.binding_id)
    run = await _launch_run(
        adapter,
        project_id=pid,
        binding=binding,
        kind="converge",
        task_name="cm_converge",
        user=user or {},
    )
    return {"run": run, "accepted": True}


@router.post("/{project_id}/verify", status_code=202)
async def launch_verify(
    project_id: str,
    body: RunRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_cm_adapter),
) -> Dict[str, Any]:
    """Enqueue a VERIFY - the look-only counterpart of ``/runs``.

    Safe to repeat (check-mode), which is why the underlying Celery task retries
    transient faults while ``cm_converge`` deliberately does not.
    """
    pid = _clean_project_id(project_id)
    if adapter is None:
        raise _requires_database()
    await _require_cm_manager(pid, user or {}, adapter)
    binding = await _fetch_binding(adapter, pid, body.binding_id)
    run = await _launch_run(
        adapter,
        project_id=pid,
        binding=binding,
        kind="verify",
        task_name="cm_verify",
        user=user or {},
    )
    return {"run": run, "accepted": True}


@router.get("/{project_id}/runs")
async def list_runs(
    project_id: str,
    kind: Optional[str] = Query(default=None, description="converge | verify | dry-run"),
    status: Optional[str] = Query(default=None, description="queued | running | succeeded | failed"),
    limit: int = Query(default=DEFAULT_RUN_LIMIT, ge=1, le=MAX_RUN_LIMIT),
    offset: int = Query(default=0, ge=0),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_cm_adapter),
) -> Dict[str, Any]:
    """Run history for a project, newest first, paginated.

    ``log_tail`` is intentionally ABSENT: full output streamed live over the
    WebSocket, and the durable tail belongs to the run-detail consumer, not to a
    list page that would drag megabytes through the dashboard.
    """
    pid = _clean_project_id(project_id)
    if adapter is None:
        return {"runs": [], "count": 0, "limit": limit, "offset": offset, "db_connected": False}

    sql = _LIST_RUNS_SQL
    params: Dict[str, Any] = {"project_id": pid, "limit": limit, "offset": offset}
    clauses: List[str] = []
    if kind:
        clauses.append(" AND kind = %(kind)s")
        params["kind"] = str(kind).strip().lower()
    if status:
        clauses.append(" AND status = %(status)s")
        params["status"] = str(status).strip().lower()
    sql += "".join(clauses) + " ORDER BY created_at DESC LIMIT %(limit)s OFFSET %(offset)s"

    rows = _rows(await _query(adapter, sql, params))
    runs = [_run_view(row) for row in rows]
    return {
        "runs": runs,
        "count": len(runs),
        "limit": limit,
        "offset": offset,
        "db_connected": True,
    }


@router.get("/{project_id}/inventory")
async def get_inventory(
    project_id: str,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_cm_adapter),
) -> Dict[str, Any]:
    """Aggregate the targets every ENABLED binding declares.

    Normalisation is delegated to :func:`services.cm_runner.normalize_hosts` so
    the dashboard and the rendered inventories can never disagree. A binding with
    an empty inventory contributes an EMPTY host list - this endpoint never
    fabricates targets to make a total look healthier.
    """
    pid = _clean_project_id(project_id)
    if adapter is None:
        return {"targets": [], "totals": {"hosts": 0, "bindings": 0}, "db_connected": False}

    rows = _rows(await _query(adapter, _LIST_INVENTORY_SQL, {"project_id": pid}))
    targets: List[Dict[str, Any]] = []
    total_hosts = 0
    for row in rows:
        record = row_to_dict(row, ("id", "name", "cm_type", "inventory"))
        hosts = cm_runner.normalize_hosts(_as_payload(record.get("inventory")))
        total_hosts += len(hosts)
        targets.append(
            {
                "binding_id": record.get("id"),
                "name": record.get("name"),
                "cm_type": record.get("cm_type"),
                "hosts": hosts,
            }
        )
    return {
        "targets": targets,
        "totals": {"hosts": total_hosts, "bindings": len(targets)},
        "db_connected": True,
    }


@router.post("/{project_id}/dry-run")
async def dry_run(
    project_id: str,
    body: DryRunRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_cm_adapter),
) -> Dict[str, Any]:
    """Execute the LOOK-ONLY vector of a binding SYNCHRONOUSLY and report it.

    Mechanics: render the workspace, build the ``dry-run`` argv, run the pinned
    runner image in a worker THREAD (the API event loop stays free), persist the
    outcome to ``cm_runs`` and answer with the tool's own exit code.

    Two deliberate limitations, both documented rather than hidden:

    * SECRETS ARE NOT RESOLVED HERE. Resolving ``secret_ref`` inside the API
      process would spread credential-handling across hosts; a binding that needs
      credentials will fail inside the container, which is the honest result for
      a preview. Use ``/verify`` for the credentialed path.
    * Requires the docker socket on the API container (compose grants it for
      exactly this endpoint). Absent runtime => 503 ``RUNTIME_UNAVAILABLE``,
      never a synthetic ``ok: true``.
    """
    pid = _clean_project_id(project_id)
    if adapter is None:
        raise _requires_database()
    await _require_cm_manager(pid, user or {}, adapter)
    binding = await _fetch_binding(adapter, pid, body.binding_id)

    run = await _insert_run(
        adapter,
        project_id=pid,
        binding=binding,
        kind="dry-run",
        status=cm_runner.STATUS_RUNNING,
        celery_task_id=None,
        created_by=_user_id(user),
    )
    run_id = run["id"]
    started = time.monotonic()

    async def _finish(status: str, exit_code: Optional[int], tail: str, error: Optional[str],
                      duration_ms: int, timed_out: bool = False) -> None:
        summary = {"duration_ms": duration_ms, "timed_out": timed_out, "channels": {}}
        try:
            await _query(
                adapter,
                FINISH_RUN_SQL,
                {
                    "run_id": run_id,
                    "status": status,
                    "exit_code": exit_code,
                    "log_tail": truncate_log_tail(tail or ""),
                    "summary": json.dumps(summary),
                    "error": error,
                },
                write=True,
            )
        except Exception as exc:  # noqa: BLE001 - losing the row must not mask the result
            logger.warning("could not persist dry-run %s: %s", run_id, exc)

    # Plan first, CONTAINER SECOND: recording the image + argv before execution
    # keeps a crashed runner attributable (same ordering as the Celery executor).
    try:
        image = cm_runner.resolve_image(binding["cm_type"])
        argv = cm_runner.build_argv(
            binding["cm_type"],
            "dry-run",
            Path("."),
            override_argv=(binding.get("config") or {}).get("argv"),
        )
        workspace = await asyncio.to_thread(cm_runner.prepare_workspace, pid, binding)
    except (CmArgvRejected, CmBindingRejected, ValueError) as exc:
        duration_ms = int((time.monotonic() - started) * 1000)
        await _finish(cm_runner.STATUS_FAILED, None, "", "argv_rejected", duration_ms)
        raise _rejected(str(exc), "ARGV_NOT_ALLOWED") from exc

    await _query(
        adapter,
        RECORD_RUN_PLAN_SQL,
        {"run_id": run_id, "image": image, "argv": json.dumps(argv)},
        write=True,
    )

    try:
        result = await asyncio.to_thread(
            cm_runner.run_stream,
            image,
            argv,
            workspace,
            {},
            cm_runner.timeout_for_kind("dry-run"),
            None,
        )
    except CmRuntimeError as exc:
        duration_ms = int((time.monotonic() - started) * 1000)
        logger.error("dry-run for %s has no runtime: %s", pid, exc)
        await _finish(cm_runner.STATUS_FAILED, None, "", "runtime_unavailable", duration_ms)
        raise _http(
            503,
            "RUNTIME_UNAVAILABLE",
            "The container runtime or the pinned runner image is unavailable, so "
            "the dry-run could not be executed.",
        ) from exc
    except Exception as exc:  # noqa: BLE001 - a crashed preview is a failed preview
        duration_ms = int((time.monotonic() - started) * 1000)
        logger.exception("dry-run crashed for %s", pid)
        await _finish(
            cm_runner.STATUS_FAILED,
            None,
            "",
            f"execution_error:{type(exc).__name__}"[:512],
            duration_ms,
        )
        raise _http(
            500,
            "DRY_RUN_FAILED",
            "The dry-run could not be completed.",
        ) from exc

    exit_code = result.get("exit_code")
    timed_out = bool(result.get("timed_out"))
    duration_ms = int((time.monotonic() - started) * 1000)
    ok = exit_code == 0 and not timed_out
    await _finish(
        cm_runner.STATUS_SUCCEEDED if ok else cm_runner.STATUS_FAILED,
        exit_code,
        str(result.get("output_tail") or ""),
        "timeout" if timed_out else (None if ok else f"exit_{exit_code}"),
        duration_ms,
        timed_out,
    )

    return {
        "run_id": run_id,
        "ok": ok,
        "exit_code": exit_code,
        "duration_ms": duration_ms,
        "output_tail": str(result.get("output_tail") or ""),
        "image": image,
        "argv": argv,
        "note": (
            "Look-only preview of the binding's dry-run vector; chef previews are "
            "InsSpec profile preflights (chef has no native noop)."
            if binding["cm_type"] == "chef"
            else "Look-only preview; no remote state was mutated."
        ),
    }
