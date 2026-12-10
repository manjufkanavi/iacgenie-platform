# SPDX-License-Identifier: MPL-2.0
"""Brownfield import sessions + discovery (EVOLUTION-PLAN F6.1).

Step 1-2 of the brownfield-migration wizard, exposed as five verbs under a
single ``/api/import`` surface:

=====================================================  ==============================
``GET    /api/import/regions``                          Curated AWS regions for the picker.
``POST   /api/import/sessions``                         Open a session (optionally scan NOW).
``GET    /api/import/sessions?project_id=``             Recent sessions for a project.
``GET    /api/import/sessions/{id}``                    One session + its summary counts.
``GET    /api/import/sessions/{id}/inventory``          Discovered resources, filterable.
=====================================================  ==============================

Module name is ``import_`` (underscore) because ``import`` is a reserved word
-- the EVOLUTION-PLAN API sketch mandates the dodge rather than renaming the
URL space.

AUTHORIZATION MIRRORS routers.autonomy: READS are open to any authenticated
caller (an inventory listing is not a secret -- the wizard renders it), while
CREATING a session requires the project owner/admin, because starting a scan
spends real cloud API quota against a customer account and decides what the
team is about to migrate. Every creation lands an audit entry (delegated to
the F7.10 engine's writer, best effort: a dead audit sink must not swallow a
successful session).

WHY INLINE VS ASYNC: ``async_mode=false`` (the default) scans synchronously and
answers 201 with the finished inventory summary -- the wizard's first screen
wants numbers, not a spinner. ``async_mode=true`` hands the work to
``celery_worker.import_discover`` and answers 201 ``pending`` for large
accounts; a dispatch failure MARKS THE SESSION FAILED and answers 502 rather
than lying with a phantom pending job.

Every refusal is a structured code (``{"error": CODE, "message": ..., "code":
CODE}``), never prose to be regex-ed downstream. Discovery itself lives in
:mod:`services.import_discovery`; this router is the HTTP face only.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from middleware.auth_middleware import verify_access_token
from services.cloud_adapters.aws import AWS_REGIONS
from services.import_discovery import SCAN_SERVICES
from services import import_discovery as import_svc

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/import", tags=["import"])

#: Roles allowed to OPEN an import session (mirrors routers.autonomy).
MANAGER_ROLES = ("owner", "admin")

#: Audit action stamped on every newly created session.
ACTION_SESSION_CREATED = "import.session.created"

#: Celery task that performs an ``async_mode`` scan (defined in celery_worker.py).
TASK_IMPORT_DISCOVER = "celery_worker.import_discover"

DEFAULT_CLOUD = "aws"
DEFAULT_LIMIT = 50
MAX_LIMIT = 200


# ---------------------------------------------------------------------------
# Seams (lazy + duck-typed, exactly like routers.autonomy)
# ---------------------------------------------------------------------------


def _current_adapter() -> Optional[Any]:
    """Live DB adapter, or ``None`` when this process has no database."""
    try:
        from app_factory import db_provider
    except Exception as exc:  # noqa: BLE001 - import-time failures are absence
        logger.debug("import router: app_factory/db_provider unavailable: %s", exc)
        return None
    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        return None
    if not any(hasattr(adapter, verb) for verb in ("execute_query", "execute_command")):
        return None
    return adapter


async def get_import_adapter() -> Optional[Any]:
    """Injectable DB seam (overridden in tests so nothing touches a socket)."""
    return _current_adapter()


def _session_factory_seam() -> Callable[..., Any]:
    """Resolved-at-CALL-TIME boto session factory (tests swap the service seam).

    Going through :mod:`services.import_discovery` by ATTRIBUTE LOOKUP here is
    deliberate: capturing the default at import time would freeze the production
    function and make ``monkeypatch.setattr(svc, "default_session_factory", ...)``
    a no-op, i.e. a test that passes while exercising nothing.
    """
    return getattr(import_svc, "default_session_factory")


def _secret_reader_seam() -> Callable[..., dict]:
    """Resolved-at-CALL-TIME OpenBao reader seam (same reasoning as above)."""
    return getattr(import_svc, "default_secret_reader")


def _dispatch_task(task_name: str, *, kwargs: Dict[str, Any]) -> Any:
    """Hand work to Celery. Lazy import: brokers must never be needed to boot."""
    import celery_worker  # noqa: PLC0415 - deliberate lazy broker-dependent import

    return celery_worker.celery_app.send_task(task_name, kwargs=kwargs)


def _audit_engine() -> Any:
    """The F7.10 engine module, imported lazily purely for its audit writer."""
    from services.remediation import autonomy as _audit_eng  # noqa: PLC0415

    return _audit_eng


# ---------------------------------------------------------------------------
# Error helpers (family copied from routers.autonomy, codes adjusted)
# ---------------------------------------------------------------------------


def _rejected(message: str, code: str, extra: Optional[Dict[str, Any]] = None) -> HTTPException:
    detail: Dict[str, Any] = {"error": "VALIDATION_ERROR", "message": message, "code": code}
    if extra:
        detail.update(extra)
    return HTTPException(status_code=422, detail=detail)


def _http(
    status_code: int,
    code: str,
    message: str,
    extra: Optional[Dict[str, Any]] = None,
) -> HTTPException:
    detail: Dict[str, Any] = {"error": code, "message": message, "code": code}
    if extra:
        detail.update(extra)
    return HTTPException(status_code=status_code, detail=detail)


def _requires_database() -> HTTPException:
    return _http(
        503,
        "DATABASE_UNAVAILABLE",
        "No database adapter is connected; import sessions cannot be opened or read.",
    )


def _user_id(user: Optional[Dict[str, Any]]) -> str:
    return str((user or {}).get("uid") or (user or {}).get("sub") or "")


def _user_email(user: Optional[Dict[str, Any]]) -> str:
    return str((user or {}).get("email") or "").lower()


def _timestamp(value: Any) -> Optional[str]:
    if value in (None, ""):
        return None
    return str(value)


async def _caller_effective_role(
    uid: str, email: str, project_id: str, adapter: Any
) -> Optional[str]:
    """Ownership => 'owner'; otherwise the team-roster role; else None.

    Copied in SPIRIT from routers.autonomy._caller_effective_role (the house
    pattern: routers stay self-contained, no cross-router imports).
    """
    try:
        getter = getattr(adapter, "get_project", None)
        if getter is not None:
            project = await getter(uid, project_id)
            if project:
                return "owner"
    except Exception as exc:  # noqa: BLE001 - fall through to the roster check
        logger.debug("import RBAC ownership probe failed for %s: %s", project_id, exc)
    try:
        lister = getattr(adapter, "list_team_members", None)
        if lister is not None:
            members: List[Dict[str, Any]] = list(await lister(uid, project_id)) or []
            for member in members:
                if not isinstance(member, dict):
                    continue
                role = str(member.get("role") or "").lower()
                if not role:
                    continue
                if str(member.get("user_id") or member.get("userId") or "") == uid:
                    return role
                if email and str(member.get("email") or "").lower() == email:
                    return role
    except Exception as exc:  # noqa: BLE001
        logger.debug("import RBAC roster probe failed for %s: %s", project_id, exc)
    return None


def _require_manager(role: Optional[str]) -> None:
    if role not in MANAGER_ROLES:
        raise _http(
            403,
            "IMPORT_MANAGER_REQUIRED",
            "Only project owners and admins can open brownfield import sessions.",
        )


async def _write_audit(
    adapter: Any,
    *,
    user_id: str,
    action: str,
    resource_type: str,
    resource_id: Optional[str],
    details: Dict[str, Any],
) -> bool:
    """Delegate to the engine's audit writer (typed path + raw fallback)."""
    try:
        return await _audit_engine()._write_audit(  # noqa: SLF001 - intra-family reuse
            adapter,
            user_id=user_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            details=details,
        )
    except Exception as exc:  # noqa: BLE001 - audit trouble must not fail the request
        logger.error("import router: audit entry %s for %s failed: %s", action, resource_id, exc)
        return False


# ---------------------------------------------------------------------------
# Statement + column vocabularies (shared with the service where sensible)
# ---------------------------------------------------------------------------

_SESSION_COLUMNS = (
    "id",
    "project_id",
    "cloud_account_ref",
    "cloud",
    "region",
    "status",
    "services_requested",
    "tag_filters",
    "summary_counts",
    "total_resources",
    "errors",
    "created_by",
    "created_at",
    "updated_at",
)

_INSERT_SESSION_SQL = (
    "INSERT INTO import_sessions (id, project_id, cloud_account_ref, cloud, region, "
    "status, services_requested, tag_filters, summary_counts, total_resources, errors, "
    "created_by, created_at) VALUES (%(id)s, %(project_id)s, %(cloud_account_ref)s, "
    "%(cloud)s, %(region)s, %(status)s, %(services_requested)s, %(tag_filters)s, "
    "%(summary_counts)s, %(total_resources)s, %(errors)s, %(created_by)s, %(created_at)s)"
)

_LIST_SESSIONS_SQL = (
    "SELECT " + ", ".join(_SESSION_COLUMNS) + " FROM import_sessions "
    "WHERE project_id = %(pid)s ORDER BY created_at DESC LIMIT %(lim)s"
)

_FETCH_SESSION_SQL = (
    "SELECT " + ", ".join(_SESSION_COLUMNS) + " FROM import_sessions WHERE id = %(id)s"
)

_INVENTORY_COLUMNS = (
    "id",
    "session_id",
    "service",
    "resource_type",
    "cloud_id",
    "name",
    "arn",
    "region",
    "tags_json",
    "selected",
    "discovered_at",
)

_INVENTORY_ORDER_CLAUSE = "ORDER BY service, resource_type, cloud_id"


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------


def _maybe_json(value: Any) -> Any:
    """Tolerant JSON-column decoder (drivers hand back str OR dict OR None)."""
    return import_svc._maybe_json(value)  # noqa: SLF001 - intra-family reuse


def _cell_true(value: Any) -> bool:
    """Truthiness for BOOLEAN cells across drivers (bool / 't' / 1 / 'true')."""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in ("t", "true", "yes", "1")


def _dump_json(value: Any) -> Optional[str]:
    """Serialize a JSON column value; ``None`` stays ``None`` (NULL in SQL).

    ``services_requested`` relies on this distinction: NULL means "scan every
    supported service", an empty list would mean "scan nothing".
    """
    if value is None:
        return None
    return json.dumps(value, default=str)


def _session_row_to_api(row: Any) -> Dict[str, Any]:
    """One ``import_sessions`` row -> the camelCase API shape.

    Accepts a positional RowSequence, a mapping-row or a plain dict, so the
    router behaves identically however the adapter decodes results -- and so
    :func:`services.import_discovery.run_discovery`'s freshly-built summary can
    be rendered by the SAME function (both spell their keys with the column
    names above).
    """
    record = import_svc._row_map(row, _SESSION_COLUMNS)  # noqa: SLF001 - intra-family reuse
    return {
        "id": record.get("id"),
        "projectId": record.get("project_id"),
        "cloudAccountRef": record.get("cloud_account_ref"),
        "cloud": record.get("cloud") or DEFAULT_CLOUD,
        "region": record.get("region"),
        "status": record.get("status"),
        "servicesRequested": _maybe_json(record.get("services_requested")),
        "tagFilters": _maybe_json(record.get("tag_filters")) or {},
        "summaryCounts": _maybe_json(record.get("summary_counts")) or {},
        "totalResources": int(record.get("total_resources") or 0),
        "errors": _maybe_json(record.get("errors")) or [],
        "createdBy": record.get("created_by"),
        "createdAt": _timestamp(record.get("created_at")),
        "updatedAt": _timestamp(record.get("updated_at")),
    }


def _inventory_row_to_api(row: Any) -> Dict[str, Any]:
    """One ``import_inventory`` row -> the camelCase API shape (tags decoded)."""
    record = import_svc._row_map(row, _INVENTORY_COLUMNS)  # noqa: SLF001 - intra-family reuse
    return {
        "id": record.get("id"),
        "sessionId": record.get("session_id"),
        "service": record.get("service"),
        "resourceType": record.get("resource_type"),
        "cloudId": record.get("cloud_id"),
        "name": record.get("name"),
        "arn": record.get("arn"),
        "region": record.get("region"),
        "tags": _maybe_json(record.get("tags_json")) or {},
        "selected": _cell_true(record.get("selected")),
        "discoveredAt": _timestamp(record.get("discovered_at")),
    }


# ---------------------------------------------------------------------------
# Request model
# ---------------------------------------------------------------------------


class CreateImportSessionRequest(BaseModel):
    """Body of ``POST /api/import/sessions``."""

    project_id: str = Field(..., description="Project the imported infrastructure belongs to.")
    cloud_account_ref: str = Field(
        ..., description="cloud_credentials.id whose identity the scan assumes."
    )
    region: str = Field(default="us-east-1", description="Region to discover.")
    services: Optional[List[str]] = Field(
        default=None,
        description=(
            "Subset of the scannable services (ec2, s3, iam, lambda, rds, dynamodb, "
            "sqs, sns); omitted or null means ALL of them."
        ),
    )
    tag_filters: Dict[str, str] = Field(
        default_factory=dict,
        description="Restrict the scan to resources carrying these tags.",
    )
    async_mode: bool = Field(
        default=False,
        description="True enqueues celery_worker.import_discover instead of scanning inline.",
    )


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def _validated_services(services: Optional[List[str]]) -> Optional[List[str]]:
    """Lowercase, de-duplicate and veto anything the scanner cannot scan."""
    if services is None:
        return None
    cleaned: List[str] = []
    for raw in services:
        name = str(raw or "").strip().lower()
        if not name or name not in SCAN_SERVICES:
            raise _rejected(
                f"Unknown import service '{raw}'. Pick from the scannable services.",
                "UNKNOWN_IMPORT_SERVICE",
                {"allowed_services": list(SCAN_SERVICES)},
            )
        if name not in cleaned:
            cleaned.append(name)
    if not cleaned:
        raise _rejected(
            "'services' was supplied but names no scannable service; omit it to scan everything.",
            "UNKNOWN_IMPORT_SERVICE",
            {"allowed_services": list(SCAN_SERVICES)},
        )
    return cleaned


def _validated_tag_filters(tag_filters: Optional[Dict[str, str]]) -> Dict[str, str]:
    """Non-blank key AND value, trimmed. A half-written filter is a trap."""
    if not tag_filters:
        return {}
    cleaned: Dict[str, str] = {}
    for raw_key, raw_value in tag_filters.items():
        key = str(raw_key or "").strip()
        value = str(raw_value or "").strip()
        if not key or not value:
            raise _rejected(
                "Tag filters need a non-blank key AND a non-blank value.",
                "INVALID_TAG_FILTER",
            )
        cleaned[key] = value
    return cleaned


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/regions")
async def list_regions(
    user: Dict[str, Any] = Depends(verify_access_token),
) -> Dict[str, Any]:
    """The curated region picker list (any authenticated user).

    Static on purpose: the account-specific ``describe-regions`` call is a
    separate concern, and a page load should never pay for an API round trip.
    """
    return {"regions": list(AWS_REGIONS), "curated": True}


@router.post("/sessions", status_code=201)
async def create_import_session(
    body: CreateImportSessionRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_import_adapter),
) -> Dict[str, Any]:
    """Open an import session and (unless ``async_mode``) scan it immediately.

    Authorization comes FIRST -- spending a customer's API quota is a governed
    act -- then validation, then credential resolution, then persistence, then
    either the inline scan or the Celery dispatch.
    """
    pid = str(body.project_id or "").strip()
    ref = str(body.cloud_account_ref or "").strip()
    if not pid:
        raise _rejected("'project_id' is required.", "PROJECT_ID_REQUIRED")
    if not ref:
        raise _rejected("'cloud_account_ref' is required.", "CLOUD_ACCOUNT_REF_REQUIRED")
    if adapter is None:
        raise _requires_database()

    uid = _user_id(user)
    role = await _caller_effective_role(uid, _user_email(user), pid, adapter)
    _require_manager(role)

    region = str(body.region or "").strip()
    if not region:
        raise _rejected("'region' is required.", "REGION_REQUIRED")
    services = _validated_services(body.services)
    tag_filters = _validated_tag_filters(body.tag_filters)

    try:
        await import_svc.resolve_credential(adapter, ref, pid)
    except LookupError as exc:
        raise _http(
            404,
            "IMPORT_CREDENTIAL_NOT_FOUND",
            f"No cloud credential '{ref}' is attached to project '{pid}'.",
        ) from exc
    except PermissionError as exc:
        raise _http(
            422,
            "IMPORT_CREDENTIAL_INACTIVE",
            f"Cloud credential '{ref}' is inactive; activate it before importing.",
        ) from exc
    except ValueError as exc:
        raise _http(
            422,
            "IMPORT_CREDENTIAL_WRONG_PROVIDER",
            f"Cloud credential '{ref}' cannot drive an AWS import: {exc}",
        ) from exc

    session_id = str(uuid.uuid4())
    now = import_svc._naive_utc_now()  # noqa: SLF001 - intra-family reuse
    await import_svc._query(  # noqa: SLF001 - intra-family reuse
        adapter,
        _INSERT_SESSION_SQL,
        {
            "id": session_id,
            "project_id": pid,
            "cloud_account_ref": ref,
            "cloud": DEFAULT_CLOUD,
            "region": region,
            "status": import_svc.STATUS_PENDING,
            "services_requested": _dump_json(services),
            "tag_filters": _dump_json(tag_filters),
            "summary_counts": _dump_json({}),
            "total_resources": 0,
            "errors": _dump_json([]),
            "created_by": uid,
            "created_at": now,
        },
        write=True,
    )

    await _write_audit(
        adapter,
        user_id=uid,
        action=ACTION_SESSION_CREATED,
        resource_type="import_session",
        resource_id=session_id,
        details={
            "project_id": pid,
            "cloud_account_ref": ref,
            "region": region,
            "services_requested": services,
            "tag_filters": tag_filters,
            "async_mode": bool(body.async_mode),
        },
    )

    if body.async_mode:
        try:
            _dispatch_task(TASK_IMPORT_DISCOVER, kwargs={"session_id": session_id})
        except Exception as exc:  # noqa: BLE001 - a phantom pending job is a lie
            logger.error("import dispatch failed for session %s: %s", session_id, exc)
            await import_svc._mark_failed(  # noqa: SLF001 - intra-family reuse
                adapter, session_id, [{"service": None, "error": str(exc)}]
            )
            raise _http(
                502,
                "IMPORT_DISPATCH_FAILED",
                f"The import session could not be queued for discovery: {exc}",
            ) from exc
        return {
            "sessionId": session_id,
            "status": import_svc.STATUS_PENDING,
            "asyncMode": True,
            "taskId": TASK_IMPORT_DISCOVER,
            "projectId": pid,
            "cloudAccountRef": ref,
            "cloud": DEFAULT_CLOUD,
            "region": region,
            "servicesRequested": services,
            "tagFilters": tag_filters,
            "createdAt": _timestamp(now),
        }

    try:
        result = await import_svc.run_discovery(
            adapter=adapter,
            session_id=session_id,
            session_factory=_session_factory_seam(),
            secret_reader=_secret_reader_seam(),
        )
    except LookupError as exc:
        raise _http(
            404,
            "IMPORT_CREDENTIAL_NOT_FOUND",
            f"The cloud credential behind session '{session_id}' vanished mid-scan.",
        ) from exc
    except PermissionError as exc:
        raise _http(
            422,
            "IMPORT_CREDENTIAL_INACTIVE",
            f"The cloud credential behind session '{session_id}' is inactive: {exc}",
        ) from exc
    except Exception as exc:  # noqa: BLE001 - the session row already says 'failed'
        logger.error("inline discovery failed for session %s: %s", session_id, exc)
        raise _http(
            502,
            "IMPORT_DISCOVERY_FAILED",
            f"Discovery ran but did not complete: {exc}",
        ) from exc

    logger.info(
        "import session %s scanned %s resources in %s",
        session_id,
        result.get("total_resources"),
        region,
    )
    # Answer with the STORED row, not the in-memory summary: created_by /
    # created_at / status are facts about the persisted session, and echoing
    # the database is the only way to guarantee the caller sees what a
    # subsequent GET would return. Falling back to the summary keeps a flaky
    # read from turning a completed scan into an error.
    try:
        refreshed = import_svc._rows(  # noqa: SLF001 - intra-family reuse
            await import_svc._query(adapter, _FETCH_SESSION_SQL, {"id": session_id})  # noqa: SLF001
        )
    except Exception as exc:  # noqa: BLE001 - the scan succeeded; degrade, do not fail
        logger.warning("import router: could not re-read session %s: %s", session_id, exc)
        refreshed = []
    if refreshed:
        return _session_row_to_api(refreshed[0])
    return _session_row_to_api(result)


@router.get("/sessions")
async def list_import_sessions(
    project: Optional[str] = Query(default=None, alias="project_id", description="Project to list."),
    limit: int = Query(default=DEFAULT_LIMIT, description="Newest-first page size (clamped to 1..%d)." % MAX_LIMIT),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_import_adapter),
) -> Dict[str, Any]:
    """Recent import sessions for one project (any authenticated user)."""
    pid = str(project or "").strip()
    if not pid:
        raise _rejected("'project_id' is required.", "PROJECT_ID_REQUIRED")
    if adapter is None:
        raise _requires_database()
    bounded = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    rows = import_svc._rows(  # noqa: SLF001 - intra-family reuse
        await import_svc._query(  # noqa: SLF001 - intra-family reuse
            adapter,
            _LIST_SESSIONS_SQL,
            {"pid": pid, "lim": bounded},
        )
    )
    sessions = [_session_row_to_api(row) for row in rows]
    return {"sessions": sessions, "total": len(sessions)}


@router.get("/sessions/{session_id}")
async def get_import_session(
    session_id: str,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_import_adapter),
) -> Dict[str, Any]:
    """One session, including its summary counts and partial-failure ledger."""
    ident = str(session_id or "").strip()
    if not ident:
        raise _rejected("'session_id' is required.", "IMPORT_SESSION_NOT_FOUND")
    if adapter is None:
        raise _requires_database()
    rows = import_svc._rows(  # noqa: SLF001 - intra-family reuse
        await import_svc._query(  # noqa: SLF001 - intra-family reuse
            adapter, _FETCH_SESSION_SQL, {"id": ident}
        )
    )
    if not rows:
        raise _http(404, "IMPORT_SESSION_NOT_FOUND", f"No import session with id '{ident}'.")
    return _session_row_to_api(rows[0])


@router.get("/sessions/{session_id}/inventory")
async def list_import_inventory(
    session_id: str,
    service: Optional[str] = Query(default=None, description="Exact service filter, e.g. 'ec2'."),
    selected: Optional[bool] = Query(default=None, description="Filter by the step-2 ticket flag."),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_import_adapter),
) -> Dict[str, Any]:
    """Discovered resources for a session, optionally narrowed.

    The SESSION is probed first so a bad id is a 404 rather than an empty
    (misleadingly successful) listing.
    """
    ident = str(session_id or "").strip()
    if not ident:
        raise _rejected("'session_id' is required.", "IMPORT_SESSION_NOT_FOUND")
    if adapter is None:
        raise _requires_database()

    probe = import_svc._rows(  # noqa: SLF001 - intra-family reuse
        await import_svc._query(  # noqa: SLF001 - intra-family reuse
            adapter, _FETCH_SESSION_SQL, {"id": ident}
        )
    )
    if not probe:
        raise _http(404, "IMPORT_SESSION_NOT_FOUND", f"No import session with id '{ident}'.")

    clauses: List[str] = ["session_id = %(sid)s"]
    params: Dict[str, Any] = {"sid": ident}
    service_filter = str(service or "").strip().lower()
    if service_filter:
        clauses.append("service = %(service)s")
        params["service"] = service_filter
    if selected is not None:
        clauses.append("selected = %(selected)s")
        params["selected"] = bool(selected)
    statement = (
        "SELECT "
        + ", ".join(_INVENTORY_COLUMNS)
        + " FROM import_inventory WHERE "
        + " AND ".join(clauses)
        + " "
        + _INVENTORY_ORDER_CLAUSE
    )
    rows = import_svc._rows(  # noqa: SLF001 - intra-family reuse
        await import_svc._query(adapter, statement, params)
    )
    resources = [_inventory_row_to_api(row) for row in rows]
    by_service: Dict[str, int] = {}
    for resource in resources:
        key = str(resource.get("service") or "")
        by_service[key] = by_service.get(key, 0) + 1
    return {"resources": resources, "total": len(resources), "byService": by_service}
