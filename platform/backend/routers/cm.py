"""Configuration-Management API surface (EVOLUTION-PLAN F1.2).

Nine verbs over the pinned runner images shipped by F1.1
(``infra/runner-images/``) and executed by :mod:`services.cm_runner`:

================================================================  ==========================================
``POST /api/cm/{pid}/bindings``                                    Declare a binding (tool + inventory).
``GET  /api/cm/{pid}/bindings``                                    List them (filter by type/enabled).
``POST /api/cm/{pid}/runs``                                        Enqueue a CONVERGE (mutating) run.
``POST /api/cm/{pid}/verify``                                      Enqueue a VERIFY (look-only) run.
``POST /api/cm/{pid}/dry-run``                                     Run check-mode SYNCHRONOUSLY.
``GET  /api/cm/{pid}/preview-specs``                               Which previews exist + fidelity badges.
``POST /api/cm/{pid}/preview``                                     Run ONE preview mechanism SYNCHRONOUSLY.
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
   is a profile preflight and the response never pretends otherwise. F1.4
   generalises the label: ``/preview`` responses carry an explicit fidelity
   badge, and an advisory badge ALWAYS ships its caveat. Secrets are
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
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from middleware.auth_middleware import verify_access_token
from services import cm_runner
from services import preview as preview_service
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
    # F1.4: WHICH preview mechanism produced a kind='preview' row (NULL
    # otherwise); the vocabulary lives in services/preview.py, not the schema.
    "mechanism",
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
    "INSERT INTO cm_runs (id, project_id, binding_id, kind, mechanism, status, "
    "celery_task_id, created_by) VALUES (%(id)s, %(project_id)s, %(binding_id)s, "
    "%(kind)s, %(mechanism)s, %(status)s, %(celery_task_id)s, %(created_by)s) "
    "RETURNING id, project_id, binding_id, kind, mechanism, status, image, "
    "exit_code, summary, celery_task_id, error, created_by, started_at, "
    "finished_at, created_at"
)

_SET_TASK_ID_SQL = (
    "UPDATE cm_runs SET celery_task_id = %(celery_task_id)s WHERE id = %(run_id)s"
)

_GET_RUN_SQL = (
    "SELECT id, project_id, binding_id, kind, mechanism, status, image, exit_code, "
    "summary, celery_task_id, error, created_by, started_at, finished_at, created_at "
    "FROM cm_runs WHERE id = %(run_id)s AND project_id = %(project_id)s"
)

_LIST_RUNS_SQL = (
    "SELECT id, project_id, binding_id, kind, mechanism, status, image, exit_code, "
    "summary, celery_task_id, error, created_by, started_at, finished_at, created_at "
    "FROM cm_runs WHERE project_id = %(project_id)s"
)

_LIST_INVENTORY_SQL = (
    "SELECT id, name, cm_type, inventory FROM cm_bindings "
    "WHERE project_id = %(project_id)s AND enabled = TRUE ORDER BY name"
)

#: The project's configuration-manager choice (migration 019). Read ONLY by
#: GET /preview-specs so the matrix can fall back to the project's declared
#: tool when no enabled binding exists yet.
_GET_PROJECT_CM_TOOL_SQL = "SELECT cm_tool FROM projects WHERE id = %(project_id)s"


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
        "mechanism": record.get("mechanism"),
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


class PreviewRequest(BaseModel):
    """Run ONE preview mechanism for a binding (synchronous, F1.4)."""

    binding_id: str = Field(min_length=1)
    mechanism: str = Field(
        min_length=1,
        description="Key into services.preview.PREVIEW_MECHANISMS (e.g. 'chef_why_run').",
    )
    session_id: Optional[str] = Field(
        default=None,
        description="REQUIRED only for the delegated 'tofu_plan' mechanism.",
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
    mechanism: Optional[str] = None,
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
                "mechanism": mechanism,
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
        "mechanism": mechanism,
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
    kind: Optional[str] = Query(default=None, description="converge | verify | dry-run | preview"),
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


def _tofu_plan_inspector() -> Any:
    """Seam for the tofu-plan delegation: the process-wide tofu runner.

    Imported LAZILY (and rebound by tests) so importing this router never
    drags the tofu stack - and its workspace assumptions - into a process
    that only serves configuration-management traffic.
    """
    from routers.tofu import get_runner  # noqa: PLC0415 - lazy by design

    return get_runner()


async def _delegate_tofu_plan(session_id: str) -> Dict[str, Any]:
    """Answer a ``tofu_plan`` preview from the tofu session pipeline.

    No ``cm_runs`` row is written: the plan JSON is READ from an existing
    session and nothing is executed here, so there is no run to audit. The
    response wears the AUTHORITATIVE badge - ``tofu show -json`` IS the
    solver's own output, which is why the plan pipeline is delegated to
    instead of being re-implemented beside it.
    """
    if not session_id:
        raise _rejected(
            "The tofu plan lives in the tofu session pipeline; pass "
            "'session_id' or use GET /api/tofu/sessions/{session_id}/plan.",
            "USE_TOFU_PLAN_API",
        )
    runner = _tofu_plan_inspector()
    try:
        plan = await runner.show_plan_json(session_id)
    except ValueError as exc:
        raise _rejected(str(exc), "INVALID_SESSION_ID") from exc
    return {
        "run_id": None,
        "ok": plan is not None,
        "fidelity": preview_service.fidelity_badge(preview_service.TOFU_PLAN_MECHANISM_ID),
        "plan": plan,
        "source": "tofu_show_json",
    }


async def _execute_sync_preview(
    adapter: Any,
    *,
    pid: str,
    binding: Dict[str, Any],
    kind: str,
    mechanism_id: Optional[str],
    build_plan: Callable[[], Tuple[str, List[str]]],
    created_by: str,
) -> Dict[str, Any]:
    """ONE synchronous execution path shared by ``/dry-run`` and ``/preview``.

    Identical sequence for BOTH callers - the F1.2/F1.3 invariant that
    router-inline and Celery execution leave identically shaped rows behind:
    insert the run row -> resolve image + argv and render the workspace
    (``build_plan``) -> record the plan on the row BEFORE executing (a
    crashed runner stays attributable) -> stream the pinned runner image in
    a worker thread (the API event loop stays free) -> persist the terminal
    state -> assemble the response.

    ``mechanism_id`` separates the two flavours: ``None`` for the classic
    dry-run, the mechanism key for an F1.4 preview. Previews additionally
    persist ``cm_runs.mechanism`` and extend the ``summary`` JSON with the
    fidelity badge plus the parsed preview summary; dry-run rows keep their
    historical shape untouched.

    SECRETS ARE STILL NOT RESOLVED HERE (house rule, both flavours): a
    binding that needs credentials fails inside the container - the honest
    result for a preview. Use ``/verify`` for the credentialed path.
    """
    cm_type = str(binding.get("cm_type") or "").strip().lower()
    run = await _insert_run(
        adapter,
        project_id=pid,
        binding=binding,
        kind=kind,
        status=cm_runner.STATUS_RUNNING,
        celery_task_id=None,
        created_by=created_by,
        mechanism=mechanism_id,
    )
    run_id = run["id"]
    started = time.monotonic()

    def _preview_extras(tail_text: str) -> Dict[str, Any]:
        """Summary/response additions for previews; ``{}`` for dry-runs."""
        if mechanism_id is None:
            return {}
        extras: Dict[str, Any] = {"mechanism": mechanism_id}
        try:
            extras["fidelity"] = preview_service.fidelity_badge(mechanism_id)
        except preview_service.PreviewUnknownMechanism:
            # Unreachable through the API (validated before dispatch); a
            # table edit racing an in-flight request must not corrupt rows.
            logger.warning("preview mechanism %s vanished from the table", mechanism_id)
            return extras
        try:
            extras["preview_summary"] = preview_service.parse_preview_output(
                cm_type, mechanism_id, tail_text
            )
        except Exception as exc:  # noqa: BLE001 - parsing never sinks a record
            logger.debug("preview summary parse failed for %s: %s", mechanism_id, exc)
            extras["preview_summary"] = {"parsed": False}
        return extras

    async def _finish(status: str, exit_code: Optional[int], tail: str, error: Optional[str],
                      duration_ms: int, timed_out: bool = False) -> None:
        summary: Dict[str, Any] = {
            "duration_ms": duration_ms,
            "timed_out": timed_out,
            "channels": {},
        }
        summary.update(_preview_extras(tail or ""))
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
            logger.warning("could not persist %s %s: %s", kind, run_id, exc)

    # Plan first, CONTAINER SECOND: recording the image + argv before execution
    # keeps a crashed runner attributable (same ordering as the Celery executor).
    try:
        image, argv = build_plan()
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
            cm_runner.timeout_for_kind(kind),
            None,
        )
    except CmRuntimeError as exc:
        duration_ms = int((time.monotonic() - started) * 1000)
        logger.error("%s for %s has no runtime: %s", kind, pid, exc)
        await _finish(cm_runner.STATUS_FAILED, None, "", "runtime_unavailable", duration_ms)
        raise _http(
            503,
            "RUNTIME_UNAVAILABLE",
            "The container runtime or the pinned runner image is unavailable, so "
            f"the {kind} could not be executed.",
        ) from exc
    except Exception as exc:  # noqa: BLE001 - a crashed preview is a failed preview
        duration_ms = int((time.monotonic() - started) * 1000)
        logger.exception("%s crashed for %s", kind, pid)
        await _finish(
            cm_runner.STATUS_FAILED,
            None,
            "",
            f"execution_error:{type(exc).__name__}"[:512],
            duration_ms,
        )
        raise _http(
            500,
            f"{kind.upper().replace('-', '_')}_FAILED",
            f"The {kind} could not be completed.",
        ) from exc

    exit_code = result.get("exit_code")
    timed_out = bool(result.get("timed_out"))
    duration_ms = int((time.monotonic() - started) * 1000)
    ok = exit_code == 0 and not timed_out
    tail = str(result.get("output_tail") or "")
    await _finish(
        cm_runner.STATUS_SUCCEEDED if ok else cm_runner.STATUS_FAILED,
        exit_code,
        tail,
        "timeout" if timed_out else (None if ok else f"exit_{exit_code}"),
        duration_ms,
        timed_out,
    )

    payload: Dict[str, Any] = {
        "run_id": run_id,
        "ok": ok,
        "exit_code": exit_code,
        "duration_ms": duration_ms,
        "output_tail": tail,
        "image": image,
        "argv": argv,
    }
    if mechanism_id is None:
        # Classic dry-run: historical response shape plus the additive
        # "mechanism": None (F1.4 keeps ONE payload builder, not two).
        payload["mechanism"] = None
        payload["note"] = (
            "Look-only preview of the binding's dry-run vector; chef previews are "
            "InsSpec profile preflights (chef has no native noop)."
            if cm_type == "chef"
            else "Look-only preview; no remote state was mutated."
        )
        return payload

    extras = _preview_extras(tail)
    payload["mechanism"] = mechanism_id
    payload["fidelity"] = extras.get("fidelity")
    payload["preview_summary"] = extras.get("preview_summary", {"parsed": False})
    badge = payload["fidelity"] or {}
    caveat = badge.get("caveat")
    # The advisory caveat rides along in the RESPONSE BODY as well as the
    # badge - a UI that renders only the note still tells the truth.
    payload["note"] = (
        str(caveat)
        if badge.get("tier") == "advisory" and caveat
        else "Look-only preview; no remote state was mutated."
    )
    return payload


@router.post("/{project_id}/dry-run")
async def dry_run(
    project_id: str,
    body: DryRunRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_cm_adapter),
) -> Dict[str, Any]:
    """Execute the LOOK-ONLY vector of a binding SYNCHRONOUSLY and report it.

    Thin caller of :func:`_execute_sync_preview` (F1.4 moved the mechanics
    there so ``/dry-run`` and ``/preview`` share ONE audited path). The
    response shape is unchanged apart from the additive ``mechanism: null``.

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
    cm_type = str(binding.get("cm_type") or "").strip().lower()
    override_argv = (binding.get("config") or {}).get("argv")
    return await _execute_sync_preview(
        adapter,
        pid=pid,
        binding=binding,
        kind="dry-run",
        mechanism_id=None,
        build_plan=lambda: (
            cm_runner.resolve_image(cm_type),
            cm_runner.build_argv(cm_type, "dry-run", Path("."), override_argv=override_argv),
        ),
        created_by=_user_id(user),
    )


@router.get("/{project_id}/preview-specs")
async def get_preview_specs(
    project_id: str,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_cm_adapter),
) -> Dict[str, Any]:
    """Which previews exist for this project, and how trustworthy each is.

    Pure READ (authentication only, no manager role): the matrix is assembled
    from the project's chosen ``cm_tool`` (migration 019) plus its ENABLED
    bindings via :func:`services.preview.spec_matrix` - nothing is executed
    here. Reads degrade like :func:`list_bindings`: no adapter => empty
    matrix, honestly flagged ``db_connected: false``.
    """
    pid = _clean_project_id(project_id)
    tiers = {tier: dict(meta) for tier, meta in preview_service.BADGE_META.items()}
    if adapter is None:
        return {"matrix": [], "tiers": tiers, "db_connected": False}

    cm_tool = await _lookup_project_cm_tool(adapter, pid)
    rows = _rows(
        await _query(adapter, _LIST_BINDINGS_SQL + " AND enabled = TRUE", {"project_id": pid})
    )
    bindings = [view for view in (_binding_view(row) for row in rows) if view.get("enabled")]
    return {
        "matrix": preview_service.spec_matrix(cm_tool, bindings),
        "tiers": tiers,
        "db_connected": True,
    }


async def _lookup_project_cm_tool(adapter: Any, project_id: str) -> Optional[str]:
    """Best-effort read of ``projects.cm_tool``; ``None`` when unknowable.

    A pre-019 database (or a driver quirk) must not sink the read: the matrix
    still lists the universal tofu_plan pointer plus every enabled binding's
    mechanisms - only the no-bindings fallback needs this column.
    """
    try:
        rows = _rows(await _query(adapter, _GET_PROJECT_CM_TOOL_SQL, {"project_id": project_id}))
    except Exception as exc:  # noqa: BLE001 - degradation beats a dead endpoint
        logger.debug("projects.cm_tool unreadable for %s: %s", project_id, exc)
        return None
    if not rows:
        return None
    record = row_to_dict(rows[0], ("cm_tool",))
    value = record.get("cm_tool")
    return str(value).strip().lower() if value else None


@router.post("/{project_id}/preview")
async def run_preview(
    project_id: str,
    body: PreviewRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_cm_adapter),
) -> Dict[str, Any]:
    """Execute ONE preview mechanism for a binding SYNCHRONOUSLY (F1.4).

    The uniform facade over :mod:`services.preview`: every executed response
    carries the fidelity badge so the UI never guesses how much to trust a
    preview. TWO honesty rules enforced structurally:

    * an ADVISORY-tier response ALWAYS carries its ``caveat`` (repeated in
      ``note`` as well as inside ``fidelity``);
    * NO exit code upgrades a tier - a failing authoritative result is still
      authoritative ABOUT the failure, never a promotion.

    ``tofu_plan`` is DELEGATED, not re-implemented: with ``session_id`` the
    plan JSON is fetched from the tofu runner (authoritative; no ``cm_runs``
    row - nothing ran here); without one the call is refused with
    ``USE_TOFU_PLAN_API``.

    Same limits as ``/dry-run``: secrets are NOT resolved in the API process
    and the docker socket must be reachable (absent runtime => 503
    ``RUNTIME_UNAVAILABLE``, never a synthetic ``ok: true``).
    """
    pid = _clean_project_id(project_id)
    if adapter is None:
        raise _requires_database()
    await _require_cm_manager(pid, user or {}, adapter)
    binding = await _fetch_binding(adapter, pid, body.binding_id)

    try:
        mechanism = preview_service.get_mechanism(body.mechanism)
    except preview_service.PreviewUnknownMechanism as exc:
        raise _rejected(str(exc), "UNKNOWN_MECHANISM") from exc

    if mechanism.id == preview_service.TOFU_PLAN_MECHANISM_ID:
        # Checked BEFORE the tool match: no binding is ever cm_type 'tofu',
        # so the mismatch guard below would swallow the delegation otherwise.
        return await _delegate_tofu_plan(str(body.session_id or "").strip())

    cm_type = str(binding.get("cm_type") or "").strip().lower()
    if mechanism.tool != cm_type:
        raise _rejected(
            f"Mechanism '{mechanism.id}' previews '{mechanism.tool}', but binding "
            f"'{binding.get('id')}' belongs to '{cm_type}'.",
            "MECHANISM_MISMATCH",
        )

    override_argv = (binding.get("config") or {}).get("argv")
    return await _execute_sync_preview(
        adapter,
        pid=pid,
        binding=binding,
        kind="preview",
        mechanism_id=mechanism.id,
        build_plan=lambda: (
            cm_runner.resolve_image(cm_type),
            preview_service.build_preview_argv(cm_type, mechanism.id, override_argv),
        ),
        created_by=_user_id(user),
    )
