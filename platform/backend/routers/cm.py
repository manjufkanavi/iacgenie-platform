# SPDX-License-Identifier: MPL-2.0
"""Configuration-Management API surface (EVOLUTION-PLAN F1.2).

Twelve verbs over the pinned runner images shipped by F1.1
(``infra/runner-images/``) and executed by :mod:`services.cm_runner`:

=======================================  ==================================================
``POST /api/cm/{pid}/bindings``          Declare a binding (tool + inventory).
``PUT  /api/cm/{pid}/bindings/{bid}``    Patch one binding (repo / inventory / secrets).
``GET  /api/cm/{pid}/bindings``          List them (filter by type/enabled).
``GET  /api/cm/gitea/status``            Is the forge configured at all?
``POST /api/cm/{pid}/repo-check``        Probe a repository for a playbook.
``POST /api/cm/{pid}/runs``              Enqueue a CONVERGE (mutating) run.
``POST /api/cm/{pid}/verify``            Enqueue a VERIFY (look-only) run.
``POST /api/cm/{pid}/dry-run``           Run check-mode SYNCHRONOUSLY.
``GET  /api/cm/{pid}/preview-specs``     Which previews exist + fidelity badges.
``POST /api/cm/{pid}/preview``           Run ONE preview mechanism SYNCHRONOUSLY.
``GET  /api/cm/{pid}/runs``              Run history, newest first.
``GET  /api/cm/{pid}/inventory``         Aggregate every binding's targets.
=======================================  ==================================================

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
import re
import time
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Literal, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from middleware.auth_middleware import verify_access_token
from middleware.org_context import current_org_id
from services import cm_runner
from services import cm_sim_profiles
from services import preview as preview_service
from services.cm_runner import (
    CmArgvRejected,
    CmBindingRejected,
    CmCliUnavailable,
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

#: Where a binding's host list came from (migration 024). Mirrors
#: :data:`services.cm_runner.INVENTORY_MODES`; ``tofu_outputs`` is the F1.2/F1.3
#: behaviour and therefore the default for every pre-F1.5 row.
INVENTORY_MODES = ("tofu_outputs", "manual")
DEFAULT_INVENTORY_MODE = "tofu_outputs"

#: Prefixes that identify a cloneable repository URL. ``git@`` covers the SCP
#: syntax (``git@gitea.internal:ops/web-stack.git``); the two schemes cover
#: everything a browser-visible Gitea hands out.
REPO_URL_PREFIXES = ("http://", "https://", "git@")

#: Column widths agreed with migration 024 - a longer value would die as a
#: database error instead of a legible 422, so the API measures first.
REPO_URL_MAX_LEN = 512
REPO_BRANCH_MAX_LEN = 255
REPO_SUBDIR_MAX_LEN = 512

#: Branch assumed when a binding names a repository but no ref.
DEFAULT_REPO_BRANCH = "main"

#: Feature 2 (docs/CM-PLATFORM-DESIGN.md): the deployment-sandbox endpoints.
#: ``kind`` MUST stay within the ``cm_runs_kindAllowed`` CHECK (migrations
#: 017/020): 'converge' + ``mechanism='sandbox'`` is the sandbox flavour, so
#: NO schema change was needed and sandbox rows remain queryable with the
#: existing ``GET /runs?kind=converge`` surface.
SANDBOX_RUN_KIND = "converge"
SANDBOX_MECHANISM = "sandbox"

#: Honesty watermark carried by EVERY sandbox response (design doc's risk
#: register: "Honest labeling: 'SIMULATED' watermark").
SANDBOX_WATERMARK = "SIMULATED - throwaway sandbox containers, not real nodes"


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

#: Column order of every ``cm_bindings`` read/write below. The four F1.5
#: repository coordinates sit BETWEEN the binding payload and its audit trail,
#: so a positional driver row stays aligned with the statements here.
_BINDING_COLUMNS = (
    "id",
    "project_id",
    "name",
    "cm_type",
    "inventory",
    "config",
    "secret_ref",
    "enabled",
    # F1.5: WHERE the playbooks live, and WHERE the host list came from.
    "repo_url",
    "repo_branch",
    "repo_subdir",
    "inventory_mode",
    "created_by",
    "created_at",
    "updated_at",
)

_INSERT_BINDING_SQL = (
    "INSERT INTO cm_bindings (id, project_id, name, cm_type, inventory, config, "
    "secret_ref, enabled, repo_url, repo_branch, repo_subdir, inventory_mode, "
    "created_by) VALUES (%(id)s, %(project_id)s, %(name)s, "
    "%(cm_type)s, %(inventory)s::jsonb, %(config)s::jsonb, %(secret_ref)s, "
    "%(enabled)s, %(repo_url)s, %(repo_branch)s, %(repo_subdir)s, "
    "%(inventory_mode)s, %(created_by)s) RETURNING "
    "id, project_id, name, cm_type, inventory, config, secret_ref, enabled, "
    "repo_url, repo_branch, repo_subdir, inventory_mode, "
    "created_by, created_at, updated_at"
)

_FIND_BINDING_SQL = (
    "SELECT id, project_id, name, cm_type, inventory, config, secret_ref, enabled, "
    "repo_url, repo_branch, repo_subdir, inventory_mode, "
    "created_by, created_at, updated_at FROM cm_bindings "
    "WHERE project_id = %(project_id)s AND id = %(binding_id)s"
)

_FIND_BINDING_BY_NAME_SQL = (
    "SELECT id FROM cm_bindings WHERE project_id = %(project_id)s AND name = %(name)s"
)

_LIST_BINDINGS_SQL = (
    "SELECT id, project_id, name, cm_type, inventory, config, secret_ref, enabled, "
    "repo_url, repo_branch, repo_subdir, inventory_mode, "
    "created_by, created_at, updated_at FROM cm_bindings WHERE project_id = %(project_id)s"
)

#: The ONLY columns a PATCH may write, each paired with its assignment. Fixed
#: whitelist on purpose: caller input chooses AMONG these keys, it never
#: composes SQL - the statement below is built from literals only.
_BINDING_ASSIGNMENTS: Dict[str, str] = {
    "name": "name = %(name)s",
    "inventory": "inventory = %(inventory)s::jsonb",
    "config": "config = %(config)s::jsonb",
    "secret_ref": "secret_ref = %(secret_ref)s",
    "enabled": "enabled = %(enabled)s",
    "repo_url": "repo_url = %(repo_url)s",
    "repo_branch": "repo_branch = %(repo_branch)s",
    "repo_subdir": "repo_subdir = %(repo_subdir)s",
    "inventory_mode": "inventory_mode = %(inventory_mode)s",
}

#: Repository coordinates a PATCH may carry (order preserved in the response).
_REPO_FIELDS = ("repo_url", "repo_branch", "repo_subdir")


def _update_binding_sql(fields: Iterable[str]) -> str:
    """Statement for the supplied subset only - never a blanket overwrite.

    ``updated_at`` is ALWAYS stamped: a PATCH that changes nothing still tells
    the truth about when somebody looked at the row, and the alternative (a
    silent no-op that answers 200) hides a client bug.
    """
    assignments = [_BINDING_ASSIGNMENTS[field] for field in fields]
    assignments.append("updated_at = CURRENT_TIMESTAMP")
    return (
        "UPDATE cm_bindings SET "
        + ", ".join(assignments)
        + " WHERE project_id = %(project_id)s AND id = %(binding_id)s"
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
    # Kanban 4.2 targeted remediation (migration 058). Appended LAST so a
    # positional driver row from a pre-058 database maps unchanged and simply
    # reports these two as absent.
    "target_host",
    "source_event_id",
)

_INSERT_RUN_SQL = (
    "INSERT INTO cm_runs (id, project_id, binding_id, kind, mechanism, status, "
    "celery_task_id, created_by, target_host, source_event_id) "
    "VALUES (%(id)s, %(project_id)s, %(binding_id)s, "
    "%(kind)s, %(mechanism)s, %(status)s, %(celery_task_id)s, %(created_by)s, "
    "%(target_host)s, %(source_event_id)s) "
    "RETURNING id, project_id, binding_id, kind, mechanism, status, image, "
    "exit_code, summary, celery_task_id, error, created_by, started_at, "
    "finished_at, created_at, target_host, source_event_id"
)

_SET_TASK_ID_SQL = (
    "UPDATE cm_runs SET celery_task_id = %(celery_task_id)s WHERE id = %(run_id)s"
)

_GET_RUN_SQL = (
    "SELECT id, project_id, binding_id, kind, mechanism, status, image, exit_code, "
    "summary, celery_task_id, error, created_by, started_at, finished_at, created_at, "
    "target_host, source_event_id, log_tail "
    "FROM cm_runs WHERE id = %(run_id)s AND project_id = %(project_id)s"
)

_LIST_RUNS_SQL = (
    "SELECT id, project_id, binding_id, kind, mechanism, status, image, exit_code, "
    "summary, celery_task_id, error, created_by, started_at, finished_at, created_at, "
    "target_host, source_event_id "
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

#: Kanban 4.2 targeted remediation. A host identifier is letters/digits with
#: dots, dashes and underscores - anything else ('web; rm -rf /') is refused
#: BEFORE it can ride a run row toward a shell-adjacent argv.
_TARGET_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,254}$")

#: One drift event, scoped to the project AND the caller org (same COALESCE tenancy
#: shape routers/drift.py uses; a cross-tenant id surfaces as the same 404).
_FIND_EVENT_FOR_REMEDIATE_SQL = (
    "SELECT id, project_id, source, status, workspace_id FROM drift_events "
    "WHERE id = %(event_id)s AND project_id = %(project_id)s "
    "AND COALESCE(drift_events.org_id, (SELECT pj.org_id FROM projects pj "
    "WHERE pj.id = drift_events.project_id)) = %(caller_org)s"
)


class RemediateRequest(BaseModel):
    """Re-converge in response to ONE drift finding (kanban 4.2)."""

    event_id: str = Field(min_length=1, description="Drift event to remediate.")
    limit_host: Optional[str] = Field(
        default=None,
        description="Restrict the converge to this single host (hostname or address).",
    )


# ---------------------------------------------------------------------------
# Repository coordinates (F1.5)
# ---------------------------------------------------------------------------


def _repo_slug(url: Any) -> str:
    """``owner/repo`` out of any clone URL this API accepts, else ``''``.

    Handles both spellings a forge hands out - ``https://host/team/repo.git``
    and the SCP-style ``git@host:team/repo.git`` - and NOTHING else: extra path
    segments beyond the pair are discarded (a forge serves the repository, not
    the tree beneath it), and an unparseable value yields ``''`` so the caller
    answers a structured 422 instead of querying a nonsense slug.
    """
    return cm_runner.repo_slug(url)


def _repo_probe_paths(repo_subdir: Any, repo_url: Any) -> List[str]:
    """Candidate playbook paths to probe, in preference order (blanks skipped).

    Delegates to :func:`services.cm_runner.repo_playbook_paths` so the endpoint
    that TESTS a repository and the runner that MATERIALIZES one can never
    disagree about which file counts as "the playbook".
    """
    return cm_runner.repo_playbook_paths(repo_subdir, repo_url)


def _normalize_repo_field(
    value: Any,
    field: str,
    max_len: int,
    *,
    scheme_checked: bool = False,
) -> Optional[str]:
    """Blank -> ``None``; oversized/uncloneable -> a structured 422.

    Blank-normalisation is the whole point: Settings clears a field by submitting
    an empty string, and storing ``''`` would make "no repository" indistinguishable
    from "a repository named nothing".
    """
    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    if len(cleaned) > max_len:
        raise _rejected(
            f"'{field}' must be at most {max_len} characters (got {len(cleaned)}).",
            "FIELD_TOO_LONG",
        )
    if scheme_checked and not cleaned.startswith(REPO_URL_PREFIXES):
        raise _rejected(
            "'repo_url' must start with http://, https:// or git@.",
            "REPO_URL_INVALID",
        )
    return cleaned


#: Widths agreed with migration 024, keyed by column name.
_REPO_FIELD_WIDTHS = {
    "repo_url": (REPO_URL_MAX_LEN, True),
    "repo_branch": (REPO_BRANCH_MAX_LEN, False),
    "repo_subdir": (REPO_SUBDIR_MAX_LEN, False),
}


def _normalize_repo_value(field: str, value: Any) -> Optional[str]:
    """Normalise ONE repository column (see :func:`_normalize_repo_field`)."""
    max_len, scheme_checked = _REPO_FIELD_WIDTHS[field]
    return _normalize_repo_field(
        value, field, max_len, scheme_checked=scheme_checked
    )


def _normalize_inventory_mode(value: Any) -> str:
    """Lower-cased mode, falling back to the documented default when blank."""
    cleaned = str(value or "").strip().lower()
    return cleaned or DEFAULT_INVENTORY_MODE


def _normalize_repo_coordinates(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Normalise the four repository fields of a CREATE payload.

    Every coordinate is present here (a create states the WHOLE binding), so an
    omitted ``inventory_mode`` becomes the default rather than staying absent -
    the column is NOT NULL by design.
    """
    normalized = {field: _normalize_repo_value(field, payload.get(field)) for field in _REPO_FIELD_WIDTHS}
    normalized["inventory_mode"] = _normalize_inventory_mode(payload.get("inventory_mode"))
    return normalized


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
        # F1.5 repository coordinates. NULL throughout on a pre-024 row.
        "repo_url": record.get("repo_url"),
        "repo_branch": record.get("repo_branch"),
        "repo_subdir": record.get("repo_subdir"),
        # Never echo a mode the renderer has never heard of as if it were real:
        # an unreadable cell degrades to the documented default.
        "inventory_mode": str(record.get("inventory_mode") or DEFAULT_INVENTORY_MODE),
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
        # Kanban 4.2: which host a targeted converge limited itself to, and
        # which drift event sent it. None on every hand-pushed run.
        "target_host": record.get("target_host"),
        "source_event_id": record.get("source_event_id"),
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
    # F1.5: a binding can be declared COMPLETE in one call - the repository it
    # pulls playbooks from, and where its host list came from. Validation is
    # identical to PUT (see _normalize_repo_coordinates).
    repo_url: Optional[str] = Field(
        default=None,
        description="Forge repository (http(s):// or git@host:owner/repo).",
    )
    repo_branch: Optional[str] = Field(default=None, description="Branch/tag/ref.")
    repo_subdir: Optional[str] = Field(default=None, description="Playbook directory.")
    inventory_mode: Optional[Literal["tofu_outputs", "manual"]] = Field(
        default=None,
        description="'tofu_outputs' derives hosts from the tofu state; 'manual' "
        "uses the stored inventory verbatim.",
    )


class BindingUpdate(BaseModel):
    """Partial patch of an existing binding (every field optional).

    ``model_fields_set`` - not ``is None`` - decides what is written: sending
    ``repo_url: null`` CLEARS the coordinate, omitting the key leaves it alone.
    Blank repository strings normalise to ``None`` (Settings clears a field by
    submitting an empty input).
    """

    name: Optional[str] = Field(default=None, min_length=1, max_length=128)
    inventory: Optional[Dict[str, Any]] = None
    config: Optional[Dict[str, Any]] = None
    secret_ref: Optional[str] = None
    enabled: Optional[bool] = None
    repo_url: Optional[str] = None
    repo_branch: Optional[str] = None
    repo_subdir: Optional[str] = None
    inventory_mode: Optional[Literal["tofu_outputs", "manual"]] = None


class RepoCheckRequest(BaseModel):
    """Probe a repository for a playbook WITHOUT saving anything."""

    repo_url: str = Field(min_length=1, description="Any clone URL this API accepts.")
    repo_branch: Optional[str] = Field(default=None)
    repo_subdir: Optional[str] = Field(default=None)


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
    source_event_id: Optional[str] = None,
    target_host: Optional[str] = None,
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
                "target_host": target_host,
                "source_event_id": source_event_id,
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
        "target_host": target_host,
        "source_event_id": source_event_id,
    }


async def _launch_run(
    adapter: Any,
    *,
    project_id: str,
    binding: Dict[str, Any],
    kind: str,
    task_name: str,
    user: Dict[str, Any],
    mechanism: Optional[str] = None,
    source_event_id: Optional[str] = None,
    target_host: Optional[str] = None,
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
        mechanism=mechanism,
        source_event_id=source_event_id,
        target_host=target_host,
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

    # F1.5 repository coordinates - validated for the same reason: a rejected
    # binding must not leave a half-created row behind.
    repo_coordinates = _normalize_repo_coordinates(
        {
            "repo_url": body.repo_url,
            "repo_branch": body.repo_branch,
            "repo_subdir": body.repo_subdir,
            "inventory_mode": body.inventory_mode,
        }
    )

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
                    **repo_coordinates,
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


@router.put("/{project_id}/bindings/{binding_id}")
async def update_binding(
    project_id: str,
    binding_id: str,
    body: BindingUpdate,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_cm_adapter),
) -> Dict[str, Any]:
    """Partially update a binding - repository coordinates included (F1.5).

    WHAT IS WRITTEN is decided by ``model_fields_set``, not by ``None``: sending
    ``repo_url: null`` CLEARS the coordinate while omitting the key leaves the
    stored value alone. Blank repository strings normalise to ``None`` (Settings
    clears an input by submitting ""), so "no repository" is one honest state.

    The same guards as CREATE apply: ``config.argv`` is checked against the tool
    allowlist (``ARGV_NOT_ALLOWED``) BEFORE anything is written, and a binding
    belonging to another project answers the ordinary 404 (existence across
    tenants is never disclosed).
    """
    pid = _clean_project_id(project_id)
    if adapter is None:
        raise _requires_database()
    await _require_cm_manager(pid, user or {}, adapter)
    # 404 BINDING_NOT_FOUND when the id is foreign or absent - and the fresh
    # row feeds the argv check below (the allowlist is per TOOL).
    current = await _fetch_binding(adapter, pid, binding_id)

    sent = body.model_fields_set
    params: Dict[str, Any] = {"project_id": pid, "binding_id": str(binding_id or "").strip()}
    fields: List[str] = []

    if "name" in sent:
        name = str(body.name or "").strip()
        if not name:
            raise _rejected("'name' must not be blank.", "BINDING_NAME_REQUIRED")
        params["name"] = name
        fields.append("name")

    if "inventory" in sent:
        params["inventory"] = json.dumps(body.inventory or {})
        fields.append("inventory")

    if "config" in sent:
        config = dict(body.config or {})
        if config.get("argv") is not None:
            try:
                config["argv"] = cm_runner.validate_argv(current.get("cm_type"), config["argv"])
            except CmArgvRejected as exc:
                raise _rejected(str(exc), "ARGV_NOT_ALLOWED") from exc
        params["config"] = json.dumps(config)
        fields.append("config")

    if "secret_ref" in sent:
        # PATH only, as everywhere else in this module.
        params["secret_ref"] = (body.secret_ref or "").strip() or None
        fields.append("secret_ref")

    if "enabled" in sent:
        params["enabled"] = bool(body.enabled)
        fields.append("enabled")

    # Repository coordinates: EACH SUPPLIED FIELD stands on its own, so patching
    # repo_url alone never wipes the branch or subdir the binding already had.
    for field in _REPO_FIELDS:
        if field in sent:
            params[field] = _normalize_repo_value(field, getattr(body, field))
            fields.append(field)
    if "inventory_mode" in sent:
        params["inventory_mode"] = _normalize_inventory_mode(body.inventory_mode)
        fields.append("inventory_mode")

    try:
        await _query(adapter, _update_binding_sql(fields), params, write=True)
    except Exception as exc:  # noqa: BLE001 - a failed write is not a silent success
        logger.error("failed to update cm binding %s of %s: %s", binding_id, pid, exc)
        raise _http(
            500,
            "CM_PERSIST_FAILED",
            "Could not persist the configuration-management binding update.",
        ) from exc

    # Re-read rather than echo our own values: the row is the truth (rule 2 of
    # services.cm_stages applies here too - defaults, triggers and races land in
    # the database, not in this process's guesswork).
    return {"binding": await _fetch_binding(adapter, pid, binding_id), "updated": True}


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


@router.post("/{project_id}/remediate", status_code=202)
async def remediate(
    project_id: str,
    body: RemediateRequest,
    request: Request,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_cm_adapter),
) -> Dict[str, Any]:
    """Targeted re-converge for ONE drift finding (kanban 4.2).

    MUTATES the targets - same warning class as ``/runs``: this enqueues a real
    converge, not a preview. 202 because the run executes on the ``cm`` queue;
    the row is persisted BEFORE the dispatch, so a broker outage still leaves a
    visible ``queued`` run behind.
    """
    pid = _clean_project_id(project_id)
    if adapter is None:
        raise _requires_database()
    await _require_cm_manager(pid, user or {}, adapter)

    caller_org = current_org_id(request)
    event_id = str(body.event_id or "").strip()

    rows = _rows(
        await _query(
            adapter,
            _FIND_EVENT_FOR_REMEDIATE_SQL,
            {"event_id": event_id, "project_id": pid, "caller_org": caller_org},
        )
    )
    if not rows:
        # Unknown id AND another project's (or another tenant's) id answer the
        # SAME 404 - no existence leak across either boundary.
        raise _http(
            404,
            "DRIFT_EVENT_NOT_FOUND",
            f"No drift event '{event_id}' in project '{pid}'.",
        )
    event = row_to_dict(rows[0], ("id", "project_id", "source", "status", "workspace_id"))

    binding_rows = _rows(await _query(adapter, _LIST_INVENTORY_SQL, {"project_id": pid}))
    if not binding_rows:
        raise _rejected(
            f"No enabled CM bindings for project '{pid}'.",
            "CM_NO_ENABLED_BINDINGS",
            {"project_id": pid},
        )
    bindings = [
        row_to_dict(row, ("id", "name", "cm_type", "inventory")) for row in binding_rows
    ]

    # Bindings are selected from the LIST rows, not re-fetched via
    # _fetch_binding: _insert_run only reads binding["id"], and every column
    # the selection logic itself needs (cm_type, name, inventory) is already
    # projected by _LIST_INVENTORY_SQL - a second query would be ceremony.
    source = str(event.get("source") or "").strip().lower()
    typed = [b for b in bindings if str(b.get("cm_type") or "").lower() == source]
    if len(typed) == 1:
        binding = typed[0]
    elif len(bindings) == 1:
        # Single-tool projects: no type match needed, the choice is obvious.
        binding = bindings[0]
    else:
        raise _rejected(
            "Cannot resolve which binding to remediate: several are enabled and "
            f"none matches source '{source}'.",
            "REMEDIATE_BINDING_UNRESOLVED",
            {
                "candidates": [
                    {"id": b.get("id"), "name": b.get("name"), "cm_type": b.get("cm_type")}
                    for b in bindings
                ]
            },
        )

    raw = str(body.limit_host or "").strip()
    if raw and not _TARGET_HOST_RE.fullmatch(raw):
        raise _rejected(
            f"'{raw}' is not a usable host identifier.",
            "UNSAFE_TARGET_HOST",
            {"limit_host": raw},
        )
    limit_host = raw or None

    run = await _launch_run(
        adapter,
        project_id=pid,
        binding=binding,
        kind="converge",
        task_name="cm_converge",
        user=user or {},
        mechanism="drift_remediate",
        source_event_id=event_id,
        target_host=limit_host,
    )

    # Best effort, same pattern as routers/drift.py: the audit sink must never
    # sink the mutation it describes.
    try:
        from services.audit import log_admin_action

        log_admin_action(
            actor=_user_id(user),
            org_id=caller_org,
            action="cm.remediate",
            resource_type="cm_run",
            resource_id=run["id"],
            details={
                "event_id": event_id,
                "binding_id": binding.get("id"),
                "limit_host": limit_host,
                "project_id": pid,
            },
        )
    except Exception:  # noqa: BLE001 - the audit sink must never sink the mutation
        logger.warning("cm remediate audit entry for run %s failed to record", run["id"])

    logger.info("cm remediate run %s queued for event %s by %s", run["id"], event_id, _user_id(user))
    return {"run": run, "accepted": True, "event_id": event_id}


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
        # Before the workspace exists, before the container exists: a CLI the
        # pinned image does not bundle is answered here, cheaply and honestly.
        cm_runner.ensure_cli_available(cm_type, argv)
        workspace = await asyncio.to_thread(cm_runner.prepare_workspace, pid, binding)
    except CmCliUnavailable as exc:
        # 409, NOT 422: the argv passed policy validation perfectly well - the
        # deployment simply cannot honour it. A conflict with reality, not with
        # the input contract, so the codes must not blur.
        duration_ms = int((time.monotonic() - started) * 1000)
        logger.warning("%s for %s has no CLI: %s", kind, pid, exc.program)
        await _finish(
            cm_runner.STATUS_FAILED, None, "", f"cli_unavailable:{exc.program}"[:512], duration_ms
        )
        raise _http(409, "CLI_UNAVAILABLE", str(exc)) from exc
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
    except CmCliUnavailable as exc:
        # Defence in depth: cm_runner.run_stream refuses the same gap itself,
        # but the row classification must survive even if that ordering moves.
        duration_ms = int((time.monotonic() - started) * 1000)
        logger.warning("%s for %s has no CLI: %s", kind, pid, exc.program)
        await _finish(
            cm_runner.STATUS_FAILED, None, "", f"cli_unavailable:{exc.program}"[:512], duration_ms
        )
        raise _http(409, "CLI_UNAVAILABLE", str(exc)) from exc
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


# ---------------------------------------------------------------------------
# Forge endpoints (F1.5) - Gitea status + repository probe
# ---------------------------------------------------------------------------
# Neither verb collides with a ``/{project_id}/...`` route above: FastAPI matches
# the literal first segment, and no project-scoped path uses ``gitea`` or ends in
# ``status`` / ``repo-check``.


@router.get("/gitea/status")
async def gitea_status(
    user: Dict[str, Any] = Depends(verify_access_token),
) -> Dict[str, Any]:
    """Is the platform able to talk to a forge AT ALL? (authentication only).

    Answers the question the Settings screen asks before it offers a "Test
    connection" button: with ``GITEA_URL``/``GITEA_TOKEN`` absent, every
    repository probe would fail for reasons the user cannot fix in a browser.

    The URL is echoed REDACTED (userinfo stripped) and the TOKEN IS NEVER part
    of this response - a status endpoint that leaks credentials to prove it has
    them would be a vulnerability, not a diagnostic. ``services.gitea_client`` is
    imported lazily so this router keeps its zero-heavy-import posture.
    """
    from services import gitea_client  # noqa: PLC0415 - lazy by design

    base = gitea_client._base_url()  # noqa: SLF001 - the module's own knob reader
    return {
        "configured": bool(gitea_client.configured()),
        "url": gitea_client.redacted_target(base) or None,
    }


@router.post("/{project_id}/repo-check")
async def repo_check(
    project_id: str,
    body: RepoCheckRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
) -> Dict[str, Any]:
    """Probe a repository for a playable playbook - WITHOUT saving anything.

    Authentication only: nothing is persisted, nothing is mutated, so this is a
    read-shaped verb that happens to speak HTTP POST (it carries a body).

    HONEST NEGATIVES ARE THE PRODUCT. An unconfigured forge is a 503
    ``GITEA_UNAVAILABLE`` (the platform cannot answer, and pretending otherwise
    would be a lie); a reachable forge that carries NONE of the candidate paths
    is a perfectly good ``200`` with ``ok: false`` and the per-path table showing
    exactly what was tried. The candidate ladder is the runner's own
    (:func:`services.cm_runner.repo_playbook_paths`), so a green check here means
    the converge will find the same file.
    """
    pid = _clean_project_id(project_id)
    repo_url = _normalize_repo_field(
        body.repo_url, "repo_url", REPO_URL_MAX_LEN, scheme_checked=True
    )
    if not repo_url:
        raise _rejected("'repo_url' must not be blank.", "REPO_URL_REQUIRED")
    slug = _repo_slug(repo_url)
    if not slug:
        raise _rejected(
            "'repo_url' does not name an owner/repository (expected owner/repo).",
            "REPO_URL_INVALID",
        )
    branch = (
        _normalize_repo_field(body.repo_branch, "repo_branch", REPO_BRANCH_MAX_LEN)
        or DEFAULT_REPO_BRANCH
    )
    subdir = _normalize_repo_field(body.repo_subdir, "repo_subdir", REPO_SUBDIR_MAX_LEN)
    paths = _repo_probe_paths(subdir, repo_url)

    from services import gitea_client  # noqa: PLC0415 - lazy by design

    if not gitea_client.configured():
        raise _http(
            503,
            "GITEA_UNAVAILABLE",
            "GITEA_URL / GITEA_TOKEN are not configured, so no repository can be "
            "probed from this deployment.",
        )

    probed: List[Dict[str, Any]] = []
    found_any = False
    for candidate in paths:
        try:
            content = await gitea_client.fetch_raw(slug, branch, candidate)
        except Exception as exc:  # noqa: BLE001 - a forge outage is a MISS, not a 500
            logger.warning("repo-check probe of %s:%s%s failed: %s", slug, branch, candidate, exc)
            content = None
        found = bool(str(content or "").strip())
        found_any = found_any or found
        probed.append({"path": candidate, "found": found})

    return {
        "ok": found_any,
        "probed": probed,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "project_id": pid,
        "slug": slug,
        "branch": branch,
    }


# ---------------------------------------------------------------------------
# Deployment sandbox (docs/CM-PLATFORM-DESIGN.md Feature 2)
# ---------------------------------------------------------------------------
# Converge-in-node topology (card t_a24f8311): containers ARE the nodes -
# spawn_node_containers() materialises throwaway containers FROM the pinned
# runner image with the sandbox workspace mounted at /workspace, labelled
# iacgenie-session=<session>; the workspace inventory renders localhost hosts
# (never real hosts), and converge+verify exec INSIDE the node itself as root
# via cm_runner.sandbox_exec. Teardown removes by label. Every response
# carries the SIMULATED watermark - a sandbox verdict is never presented as a
# real deploy.


class SandboxDeployRequest(BaseModel):
    """Optional overrides for one sandbox deploy (all fields optional)."""

    node_count: Optional[int] = Field(
        default=None, ge=1, le=10, description="Sandbox node containers to spawn."
    )
    image: Optional[str] = Field(
        default=None,
        description="Override the tool's default sandbox node image.",
    )
    playbooks: Optional[Dict[str, str]] = Field(
        default=None,
        description=(
            "filename -> content mapping written into the sandbox workspace. "
            "When omitted the project's first enabled binding supplies the "
            "playbook (inline content or repo materialisation)."
        ),
    )


_SANDBOX_SESSION_PREFIX = "sandbox-"


def _sandbox_session_id(project_id: str) -> str:
    return f"{_SANDBOX_SESSION_PREFIX}{project_id}-{uuid.uuid4().hex[:8]}"


#: Default converge-in-node manifests (card t_a24f8311): a minimal NGINX web
#: server per tool, used when the caller supplies NO playbook and the project
#: has no binding with inline content. Each installs nginx from the node image's
#: OFFLINE apt-cache (no update_cache - that prunes cached lists), writes managed
#: content to /var/www/html/index.html, and starts nginx. policy-rc.d denies
#: service auto-start in containers, so nginx is launched as a bare process with
#: a pidfile guard (idempotent re-run == verify). These are SANDBOX defaults,
#: clearly labelled SIMULATED - never presented as reviewed production code.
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
  content => "<h1>IaCGenie sandbox - managed by puppet</h1>\\n",
  mode    => '0644',
}

exec { 'start-nginx':
  command => 'nginx',
  unless  => 'test -f /run/nginx.pid',
  path    => ['/usr/sbin', '/usr/bin', '/bin'],
}
""",
    },
}


def _sandbox_default_manifests(cm_tool: str) -> Optional[Dict[str, str]]:
    """The default sandbox manifest mapping for ``cm_tool`` (or None)."""
    return dict(_SANDBOX_DEFAULT_MANIFESTS.get(str(cm_tool or "").strip().lower(), {})) or None


def _sandbox_stage_ok(cm_tool: str, stage: str, result: Dict[str, Any]) -> bool:
    """Was one sandbox converge/verify stage successful?

    Exit-code semantics differ per tool, so a bare ``== 0`` is wrong:
      * ansible / chef: 0 = success.
      * puppet with ``--detailed-exitcodes``: 0 = no changes, **2 = changes
        applied** (both are success); 4 = failure, plus other non-zero codes.
    A timed-out stage is never ok regardless of tool.
    """
    if result.get("timed_out"):
        return False
    code = result.get("exit_code")
    tool = str(cm_tool or "").strip().lower()
    if tool == "puppet" and stage in ("converge", "verify"):
        return code in (0, 2)
    return code == 0


def _sandbox_playbooks_for_binding(binding: Dict[str, Any]) -> Optional[Dict[str, Dict[str, str]]]:
    """Best-effort playbook extraction from a binding row, in the same priority
    order services.cm_runner.prepare_workspace uses: inline content first, then
    a workspace-relative path. Returns None when the binding carries neither -
    the caller then answers 409 NO_PLAYBOOK rather than fabricating code."""
    config = binding.get("config") or {}
    if not isinstance(config, dict):
        return None
    tool = str(binding.get("cm_type") or "").strip().lower()
    inline = config.get("playbook_content")
    if isinstance(inline, str) and inline.strip():
        filename = str(config.get("playbook") or "").strip() or {
            "ansible": "site.yml",
            "chef": "recipe.rb",
            "puppet": "site.pp",
        }.get(tool, "site.yml")
        return {tool: {filename: inline}}
    path = str(config.get("playbook") or "").strip()
    if path:
        # Path-only bindings rely on repo materialisation at run time; the
        # sandbox has no clone step here, so treat as "no inline source".
        return None
    return None


async def _sandbox_materialize_repo_playbook(
    binding: Dict[str, Any], cm_tool: str
) -> Optional[Dict[str, Dict[str, str]]]:
    """Fetch a repository-bound binding's playbook from the forge (F1.5 parity).

    Mirrors :func:`services.cm_runner._materialize_bound_repository`'s ladder
    (:func:`cm_runner.repo_playbook_paths`) but returns the CONTENT for the
    sandbox workspace renderer instead of writing to a binding workspace —
    the sandbox converges in throwaway containers and never touches the
    binding workspace. Returns ``None`` when the binding names no repository,
    the forge is unconfigured, or none of the candidate paths exist: the
    caller then falls through to the default manifest / NO_PLAYBOOK exactly
    as before. A forge read FAULT is logged and degraded, never raised —
    one unreachable forge must not brick every sandbox deploy of every
    project (the binding-check endpoint remains the loud probe).
    """
    repo_url = str(binding.get("repo_url") or "").strip()
    if not repo_url:
        return None
    slug = _repo_slug(repo_url)
    if not slug:
        return None
    branch = str(binding.get("repo_branch") or "").strip() or "main"
    subdir = binding.get("repo_subdir")
    paths = _repo_probe_paths(subdir, repo_url)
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
                    "sandbox repo materialisation: %s:%s%s probe failed: %s",
                    slug, branch, candidate, exc,
                )
                continue
            if content:
                logger.info(
                    "sandbox materialised playbook for binding %s from %s@%s (%s)",
                    binding.get("id"), slug, branch, candidate,
                )
                return {tool: {filename: content}}
    except Exception as exc:  # noqa: BLE001 - forge absence degrades, never raises
        logger.warning("sandbox repo materialisation unavailable: %s", exc)
        return None
    return None


async def _sandbox_resolve_binding(adapter: Any, project_id: str) -> Dict[str, Any]:
    """First ENABLED binding of the project, or an empty dict (sandbox may
    still run with caller-supplied playbooks)."""
    rows = _rows(await _query(adapter, _LIST_BINDINGS_SQL + " AND enabled = TRUE", {"project_id": project_id}))
    if not rows:
        return {}
    return _binding_view(rows[0])


def _sandbox_node_name_pattern(project_id: str) -> "re.Pattern[str]":
    """Regex pinning THIS project's sandbox NODE container names.

    Deploy mints ``sandbox-<pid>-<uuid4hex[:8]>`` per call (the random suffix
    is what allows parallel sessions), so neither status nor teardown can know
    the exact session label up front - and docker's label filters are
    exact-match only. Node names ARE deterministic per target
    (``iacgenie-sandbox-<session>-<idx>``, see cm_sim_profiles.TARGET_NAME_PREFIX),
    so the project-scoped match happens HERE, in Python, against an escaped
    pid plus the strict suffix shape: any pid shape either matches exactly or
    not at all (fail closed, and no regex injection into docker filters).
    """
    return re.compile(
        r"^"
        + re.escape(
            cm_sim_profiles.TARGET_NAME_PREFIX
            + f"{_SANDBOX_SESSION_PREFIX}{project_id}"
        )
        + r"-[0-9a-f]{8}-\d+$"
    )


def _sandbox_node_rows(binary: str, project_id: str) -> List[Dict[str, str]]:
    """Enumerate this project's sandbox nodes (argv-only, read-only).

    Returns ``[{"name", "image", "status"}]`` for every container - INCLUDING
    EXITED ones, because a crash-leaked node must stay enumerable and
    removable - that carries the platform's node role label AND whose name
    matches this project's session pattern (:func:`_sandbox_node_name_pattern`).
    Degrades to ``[]`` on any docker fault: an inspection hiccup must never
    sink status or teardown.
    """
    import subprocess as _sp  # argv-only, read-only inspection

    pattern = _sandbox_node_name_pattern(project_id)
    try:
        proc = _sp.run(
            [binary, "ps", "-a", "--filter", "label=iacgenie-role=node",
             "--format", "{{.Names}}\t{{.Image}}\t{{.Status}}"],
            capture_output=True, text=True, timeout=10,
        )
    except Exception as exc:  # noqa: BLE001 - docker absence degrades to empty list
        logger.debug("sandbox node enumeration failed: %s", exc)
        return []
    rows: List[Dict[str, str]] = []
    for line in (proc.stdout or "").splitlines():
        parts = line.split("\t")
        if len(parts) >= 3 and pattern.match(parts[0].strip()):
            rows.append({"name": parts[0], "image": parts[1], "status": parts[2]})
    return rows


@router.post("/{project_id}/sandbox/deploy", status_code=202)
async def sandbox_deploy(
    project_id: str,
    body: Optional[SandboxDeployRequest] = None,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_cm_adapter),
) -> Dict[str, Any]:
    """Converge + verify a generated stack against THROWAWAY sandbox containers.

    Fail-closed chain: policy resolution -> topology gates -> apply_guard
    ('converge') -> render workspace -> spawn (workspace mounted) -> exec
    converge + verify INSIDE the node -> honest report. A profile that cannot
    mutate (tfstate-mirror / plan-only) refuses here with 409.
    """
    pid = _clean_project_id(project_id)
    req = body or SandboxDeployRequest()
    if req.node_count is not None and not (1 <= int(req.node_count) <= 10):
        raise _rejected("node_count must be between 1 and 10.", "INVALID_NODE_COUNT")

    try:
        policy = await cm_sim_profiles.resolve_policy(pid)
    except ValueError as exc:
        raise _rejected(str(exc), "INVALID_SIM_PROFILE") from exc
    if not policy.enabled:
        raise _http(
            409,
            "SANDBOX_DISABLED",
            "The deployment sandbox is not enabled for this project; enable it "
            "in project settings first.",
        )
    # Topology (converge-in-node, card t_a24f8311): ALL THREE tools converge
    # LOCALLY inside a single tool-capable node container (root + offline
    # apt-cache). Single-node only until an SSH fleet topology lands; custom
    # node images are refused so the pinned sandbox-node image is always used.
    if policy.cm_tool not in cm_runner.SANDBOX_NODE_IMAGE_BY_TOOL:
        raise _http(
            501,
            "TOPOLOGY_NOT_WIRED",
            f"Sandbox converge does not support cm_tool '{policy.cm_tool}'; "
            f"expected one of {', '.join(sorted(cm_runner.SANDBOX_NODE_IMAGE_BY_TOOL))}.",
        )
    if req.image:
        raise _http(
            422,
            "PINNED_NODE_IMAGE",
            "Sandbox converge runs inside the pinned sandbox-node image; custom "
            "node images are refused until a multi-image topology lands.",
        )

    if req.node_count:
        policy.node_count = int(req.node_count)
    if policy.node_count > 1:
        raise _http(
            409,
            "SINGLE_NODE_TOPOLOGY",
            "Sandbox converge is single-node until the SSH node topology lands; "
            "request node_count=1.",
        )

    session_id = _sandbox_session_id(pid)
    try:
        cm_sim_profiles.apply_guard(session_id, policy, "converge")
    except cm_sim_profiles.SimPolicyRefused as exc:
        raise _http(409, "SIM_POLICY_REFUSED", str(exc)) from exc

    # Playbook source priority: explicit body > first enabled binding's inline
    # content > the tool's DEFAULT sandbox nginx manifest (clearly SIMULATED).
    playbooks: Optional[Dict[str, Dict[str, str]]] = None
    if req.playbooks:
        playbooks = {policy.cm_tool: dict(req.playbooks)}
    else:
        binding = await _sandbox_resolve_binding(adapter, pid) if adapter is not None else {}
        if binding:
            playbooks = _sandbox_playbooks_for_binding(binding)
        if not playbooks and binding:
            # F1.5 parity: a repository-bound binding materialises its playbook
            # from the forge here too — the sandbox must converge the SAME code
            # the binding declares, never a locally fabricated substitute.
            playbooks = await _sandbox_materialize_repo_playbook(binding, policy.cm_tool)
        if not playbooks:
            defaults = _sandbox_default_manifests(policy.cm_tool)
            if defaults:
                playbooks = {policy.cm_tool: defaults}
        if not playbooks:
            raise _http(
                409,
                "NO_PLAYBOOK",
                "No playbook source: pass 'playbooks' in the request body or "
                "configure an enabled binding with inline playbook content.",
            )

    # converge-in-node topology (card t_a24f8311): the node container IS a
    # tool-capable sandbox image (runner CLI + root + offline nginx apt-cache)
    # with the sandbox workspace mounted; converge and verify exec INSIDE it
    # (as root - package installs need it) against a localhost inventory. No
    # docker.sock inside any tool container, no SSH.
    try:
        policy.image = cm_runner.resolve_sandbox_node_image(policy.cm_tool)
        workspace = cm_runner.render_sandbox_workspace(session_id, policy, project_id=pid, playbooks=playbooks)
        containers = cm_runner.spawn_node_containers(session_id, policy, workspace=workspace)
    except (CmRuntimeError, CmBindingRejected) as exc:
        raise _http(500, "SANDBOX_SETUP_FAILED", str(exc)) from exc

    node = containers[0]
    converge_argv = cm_runner.sandbox_argv(policy.cm_tool, "converge")
    verify_argv = cm_runner.sandbox_argv(policy.cm_tool, "verify")
    converge_result = await asyncio.to_thread(cm_runner.sandbox_exec, node, converge_argv, 300, "root")
    verify_result = await asyncio.to_thread(cm_runner.sandbox_exec, node, verify_argv, 300, "root")

    report = cm_sim_profiles.build_sim_report(policy, [
        {"stage": "converge", "node": node, **{k: converge_result.get(k) for k in ("exit_code", "timed_out")}},
        {"stage": "verify", "node": node, **{k: verify_result.get(k) for k in ("exit_code", "timed_out")}},
    ])

    # Persist an auditable run row (kind=converge + mechanism=sandbox keeps the
    # existing cm_runs CHECK constraints satisfied; no schema change needed).
    run_record: Dict[str, Any] = {"id": uuid.uuid4().hex, "status": cm_runner.STATUS_SUCCEEDED}
    if adapter is not None:
        try:
            binding_row = await _sandbox_resolve_binding(adapter, pid)
            if binding_row:
                inserted = await _insert_run(
                    adapter,
                    project_id=pid,
                    binding=binding_row,
                    kind=SANDBOX_RUN_KIND,
                    status=cm_runner.STATUS_RUNNING,
                    celery_task_id=None,
                    created_by=_user_id(user),
                    mechanism=SANDBOX_MECHANISM,
                )
                run_record = inserted
                succeeded = _sandbox_stage_ok(policy.cm_tool, "converge", converge_result) and \
                    _sandbox_stage_ok(policy.cm_tool, "verify", verify_result)
                await _query(
                    adapter,
                    FINISH_RUN_SQL,
                    {
                        "run_id": run_record["id"],
                        "status": cm_runner.STATUS_SUCCEEDED if succeeded else cm_runner.STATUS_FAILED,
                        "exit_code": converge_result.get("exit_code"),
                        "log_tail": truncate_log_tail(
                            str(converge_result.get("output_tail") or "")
                            + "\n--- verify ---\n"
                            + str(verify_result.get("output_tail") or "")
                        ),
                        "summary": json.dumps({"session_id": session_id, "containers": containers, "report": report}),
                        "error": None if succeeded else "sandbox converge or verify exited non-zero",
                    },
                    write=True,
                )
                run_record["status"] = cm_runner.STATUS_SUCCEEDED if succeeded else cm_runner.STATUS_FAILED
        except Exception as exc:  # noqa: BLE001 - persistence must not sink a completed sandbox run
            logger.warning("sandbox run persistence failed for %s: %s", pid, exc)

    return {
        "run_id": run_record.get("id"),
        "session_id": session_id,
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
    }


@router.get("/{project_id}/sandbox/status")
async def sandbox_status(
    project_id: str,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_cm_adapter),
) -> Dict[str, Any]:
    """Policy summary + live sandbox containers + last sandbox run, if any."""
    pid = _clean_project_id(project_id)
    try:
        policy = await cm_sim_profiles.resolve_policy(pid)
    except ValueError:
        policy = None

    containers: List[Dict[str, Any]] = []
    binary = cm_runner.docker_binary()
    if binary is not None:
        # Project-scoped match happens client-side (deploy mints a RANDOM
        # session suffix per call, so an exact session-label filter could
        # never match) - see _sandbox_node_rows for the why.
        containers = _sandbox_node_rows(binary, pid)

    last_run: Optional[Dict[str, Any]] = None
    if adapter is not None:
        try:
            rows = _rows(await _query(
                adapter,
                _LIST_RUNS_SQL + " AND mechanism = %(mechanism)s ORDER BY created_at DESC LIMIT 1",
                {"project_id": pid, "mechanism": SANDBOX_MECHANISM},
            ))
            if rows:
                last_run = _run_view(rows[0])
        except Exception as exc:  # noqa: BLE001
            logger.debug("sandbox last-run lookup failed: %s", exc)

    return {
        "policy": {
            "enabled": bool(policy.enabled) if policy else False,
            "profile": policy.profile if policy else None,
            "cm_tool": policy.cm_tool if policy else None,
            "node_count": policy.node_count if policy else None,
            "image": policy.image if policy else None,
        } if policy else None,
        "containers": containers,
        "last_run": last_run,
        "sim": True,
        "watermark": SANDBOX_WATERMARK,
    }


@router.delete("/{project_id}/sandbox")
async def sandbox_teardown(
    project_id: str,
    session_id: Optional[str] = Query(default=None, description="Omit to tear down ALL sessions of this project."),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_cm_adapter),
) -> Dict[str, Any]:
    """Remove throwaway sandbox containers (role-labelled nodes whose names
    match this project's session pattern; exited ones included). Idempotent:
    zero removed is a success, not an error."""
    pid = _clean_project_id(project_id)
    targets = [str(session_id).strip()] if session_id else None
    removed = 0
    if targets:
        for sid in targets:
            removed += await cm_runner.teardown_sandbox_nodes(sid)
    else:
        # All sessions: deploy mints a RANDOM session suffix per call, so the
        # exact session label is unknowable here - enumerate the role-labelled
        # nodes (including exited ones, so a crash-leaked node is still
        # removable) and match this project's name pattern client-side (see
        # _sandbox_node_rows), then remove by name.
        binary = cm_runner.docker_binary()
        if binary is not None:
            import subprocess as _sp  # argv-only removal

            for row in _sandbox_node_rows(binary, pid):
                name = str(row.get("name") or "").strip()
                if not name or any(c in name for c in " \n\t"):
                    continue
                try:
                    rm = _sp.run([binary, "rm", "-f", name], capture_output=True, text=True, timeout=15)
                    if rm.returncode == 0:
                        removed += 1
                except Exception as exc:  # noqa: BLE001
                    logger.warning("sandbox sweep: rm failed for %s: %s", name, exc)
    return {"removed": removed, "sim": True, "watermark": SANDBOX_WATERMARK}


@router.get("/{project_id}/sandbox/logs/{run_id}")
async def sandbox_logs(
    project_id: str,
    run_id: str,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_cm_adapter),
) -> Dict[str, Any]:
    """Output tail of one sandbox run. Reads the durable cm_runs.log_tail the
    deploy endpoint wrote; live streaming during a run is a future addition."""
    pid = _clean_project_id(project_id)
    if adapter is None:
        raise _requires_database()
    rows = _rows(await _query(adapter, _GET_RUN_SQL, {"run_id": str(run_id).strip(), "project_id": pid}))
    if not rows:
        raise _http(404, "RUN_NOT_FOUND", f"No run '{run_id}' in this project.")
    record = _run_view(rows[0])
    log_tail = ""
    raw = rows[0]
    try:
        mapping = row_to_dict(raw, ("log_tail",))
        log_tail = str(mapping.get("log_tail") or "")
    except Exception:  # noqa: BLE001 - driver shapes vary; degrade to empty
        pass
    return {
        "run_id": record.get("id"),
        "status": record.get("status"),
        "exit_code": record.get("exit_code"),
        "log_tail": log_tail,
        "sim": True,
        "watermark": SANDBOX_WATERMARK,
    }
