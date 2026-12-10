# SPDX-License-Identifier: MPL-2.0
"""F6.3 — the generate step's HTTP face (EVOLUTION-PLAN F6, design step 3).

Three verbs join the F6.1 surface under the SAME ``/api/import`` prefix (a
second router on one prefix is legal FastAPI, and keeping F6.3's endpoints in
their own module keeps the collision radius with the F6.1 router at zero):

=====================================================  ==========================
``POST   /api/import/sessions/{id}/generate``          Kick off the loop.
``GET    /api/import/sessions/{id}/artifacts``         Produced files + summary.
``GET    /api/import/sessions/{id}/report``            Classified residual diff.
=====================================================  ==========================

CONTRACT WITH THE FE WIZARD (F6.6, shipped): ``startGenerate`` posts and then
polls ``getImportSession`` until ``status === 'review_ready'``; the review
screen reads ``artifacts.residual_summary`` ({create, update, destroy}) and
renders per-artifact ``content``. Those exact spellings are answered here —
snake_case ``residual_summary`` INCLUDED, because the FE type declares it and
a camelCase-only answer would silently render zeros.

ASYNC IS THE DEFAULT: the converge loop spends minutes inside a container, so
``POST .../generate`` answers 202 ``generating`` after handing work to
``celery_worker.import_generate``. ``async_mode=false`` runs inline (tests,
tiny selections, operators who want the summary in one response). A dispatch
failure MARKS THE SESSION FAILED and answers 502 — the F6.1 rule: a phantom
pending job is a lie.

AUTHORIZATION MIRRORS routers.import_: reads open to any authenticated
caller, generation restricted to project owner/admin (it spends container
runtime and cloud API quota), every kick-off audited best-effort.

All refusals are structured codes (``{"error": CODE, "message": ..., "code":
CODE}``). The machinery lives in :mod:`services.import_generate`; this module
is the HTTP face only.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from middleware.auth_middleware import verify_access_token
from services import import_generate as gen_svc
from services.import_generate import (
    ARTIFACT_REPORT,
    INLINE_CONTENT_CAP_BYTES,
    MAX_ITERATIONS_CEILING,
    SessionNotReady,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/import", tags=["import"])

#: Roles allowed to START generation (mirrors routers.import_).
MANAGER_ROLES = ("owner", "admin")

#: Audit actions stamped around the generate step.
ACTION_GENERATE_STARTED = "import.generate.started"
ACTION_GENERATE_COMPLETED = "import.generate.completed"

#: Celery task performing the loop (defined in celery_worker.py).
TASK_IMPORT_GENERATE = "celery_worker.import_generate"


# ---------------------------------------------------------------------------
# Seams (lazy + duck-typed, exactly like routers.import_)
# ---------------------------------------------------------------------------


def _current_adapter() -> Optional[Any]:
    """Live DB adapter, or ``None`` when this process has no database."""
    try:
        from app_factory import db_provider
    except Exception as exc:  # noqa: BLE001 - import-time failures are absence
        logger.debug("import_generate router: app_factory/db_provider unavailable: %s", exc)
        return None
    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        return None
    if not any(hasattr(adapter, verb) for verb in ("execute_query", "execute_command")):
        return None
    return adapter


async def get_generate_adapter() -> Optional[Any]:
    """Injectable DB seam (overridden in tests so nothing touches a socket)."""
    return _current_adapter()


def _dispatch_task(task_name: str, *, kwargs: Dict[str, Any]) -> Any:
    """Hand work to Celery. Lazy import: brokers must never be needed to boot."""
    import celery_worker  # noqa: PLC0415 - deliberate lazy broker-dependent import

    return celery_worker.celery_app.send_task(task_name, kwargs=kwargs)


def _audit_engine() -> Any:
    """The F7.10 engine module, imported lazily purely for its audit writer."""
    from services.remediation import autonomy as _audit_eng  # noqa: PLC0415

    return _audit_eng


# ---------------------------------------------------------------------------
# Error helpers (family copied from routers.import_, codes adjusted)
# ---------------------------------------------------------------------------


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
        "No database adapter is connected; import generation cannot run or be read.",
    )


def _user_id(user: Optional[Dict[str, Any]]) -> str:
    return str((user or {}).get("uid") or (user or {}).get("sub") or "")


def _user_email(user: Optional[Dict[str, Any]]) -> str:
    return str((user or {}).get("email") or "").lower()


async def _caller_effective_role(
    uid: str, email: str, project_id: str, adapter: Any
) -> Optional[str]:
    """Ownership => 'owner'; otherwise the team-roster role; else None.

    Copied in SPIRIT from routers.import_ (house pattern: routers stay
    self-contained, no cross-router imports).
    """
    try:
        getter = getattr(adapter, "get_project", None)
        if getter is not None:
            project = await getter(uid, project_id)
            if project:
                return "owner"
    except Exception as exc:  # noqa: BLE001 - fall through to the roster check
        logger.debug("generate RBAC ownership probe failed for %s: %s", project_id, exc)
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
        logger.debug("generate RBAC roster probe failed for %s: %s", project_id, exc)
    return None


def _require_manager(role: Optional[str]) -> None:
    if role not in MANAGER_ROLES:
        raise _http(
            403,
            "IMPORT_MANAGER_REQUIRED",
            "Only project owners and admins can start brownfield generation.",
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
    """Delegate to the engine's audit writer (best effort, never fatal)."""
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
        logger.error(
            "import_generate router: audit entry %s for %s failed: %s",
            action,
            resource_id,
            exc,
        )
        return False


# ---------------------------------------------------------------------------
# Statements this router issues directly (the service issues the rest)
# ---------------------------------------------------------------------------

_PROBE_SESSION_SQL = (
    "SELECT id, project_id, region, status FROM import_sessions WHERE id = %(id)s"
)

_COUNT_SELECTED_SQL = (
    "SELECT COUNT(*) AS cnt FROM import_inventory "
    "WHERE session_id = %(sid)s AND selected = TRUE"
)


def _scalar_cnt(result: Any) -> int:
    """Pull one COUNT out of whatever shape the adapter handed back."""
    rows = gen_svc._rows(result)  # noqa: SLF001 - intra-family reuse
    if not rows:
        return 0
    row = rows[0]
    if isinstance(row, dict):
        value = row.get("cnt")
        if value is None:
            value = row.get("count")
    else:
        try:
            value = row[0]
        except Exception:  # noqa: BLE001 - positional fallback
            value = None
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------------------
# Request model
# ---------------------------------------------------------------------------


class GenerateRequest(BaseModel):
    """Body of ``POST /api/import/sessions/{id}/generate`` (all optional)."""

    max_iterations: Optional[int] = Field(
        default=None,
        ge=1,
        le=MAX_ITERATIONS_CEILING,
        description=(
            "Iteration budget for the plan loop (default 5, ceiling "
            f"{MAX_ITERATIONS_CEILING})."
        ),
    )
    async_mode: bool = Field(
        default=True,
        description=(
            "True (default) queues celery_worker.import_generate and answers "
            "202; False runs the loop inline and answers with the full summary."
        ),
    )


# ---------------------------------------------------------------------------
# Shared probing
# ---------------------------------------------------------------------------


async def _probe_session(adapter: Any, session_id: str) -> Dict[str, Any]:
    rows = gen_svc._rows(  # noqa: SLF001 - intra-family reuse
        await gen_svc._query(adapter, _PROBE_SESSION_SQL, {"id": session_id})  # noqa: SLF001
    )
    if not rows:
        raise _http(404, "IMPORT_SESSION_NOT_FOUND", f"No import session with id '{session_id}'.")
    return gen_svc._row_map(rows[0], ("id", "project_id", "region", "status"))  # noqa: SLF001


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post("/sessions/{session_id}/generate", status_code=202)
async def start_generate(
    session_id: str,
    body: Optional[GenerateRequest] = None,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_generate_adapter),
) -> Dict[str, Any]:
    """Kick off the generate-config-out loop for a scanned session.

    Authorization FIRST (containers + cloud quota are a governed act), then
    preconditions AT THE BOUNDARY (bad session id => 404, wrong status => 409,
    nothing selected => 422) so the wizard learns WHY before it starts
    polling. The heavy lifting belongs to :func:`services.import_generate.
    run_generate`, reached inline or through Celery.
    """
    request = body or GenerateRequest()
    ident = str(session_id or "").strip()
    if not ident:
        raise _http(404, "IMPORT_SESSION_NOT_FOUND", "A session id is required.")
    if adapter is None:
        raise _requires_database()

    uid = _user_id(user)
    session = await _probe_session(adapter, ident)
    pid = str(session.get("project_id") or "")
    role = await _caller_effective_role(uid, _user_email(user), pid, adapter)
    _require_manager(role)

    status = str(session.get("status") or "")
    if status != gen_svc.STATUS_SCANNED:
        raise _http(
            409,
            "IMPORT_SESSION_NOT_GENERATABLE",
            f"Import session '{ident}' is '{status or 'unknown'}'; generation "
            "starts from a completed scan ('scanned').",
            {"currentStatus": status},
        )

    selected = _scalar_cnt(
        await gen_svc._query(adapter, _COUNT_SELECTED_SQL, {"sid": ident})  # noqa: SLF001
    )
    if selected <= 0:
        raise _http(
            422,
            "IMPORT_NOTHING_SELECTED",
            "No resources are selected for generation; tick resources in the "
            "Discover step first.",
        )

    await _write_audit(
        adapter,
        user_id=uid,
        action=ACTION_GENERATE_STARTED,
        resource_type="import_session",
        resource_id=ident,
        details={
            "project_id": pid,
            "selected_count": selected,
            "max_iterations": request.max_iterations,
            "async_mode": bool(request.async_mode),
        },
    )

    if request.async_mode:
        try:
            _dispatch_task(
                TASK_IMPORT_GENERATE,
                kwargs={"session_id": ident, "max_iterations": request.max_iterations},
            )
        except Exception as exc:  # noqa: BLE001 - a phantom pending job is a lie
            logger.error("generate dispatch failed for session %s: %s", ident, exc)
            await gen_svc._mark_failed(adapter, ident, f"dispatch failed: {exc}")  # noqa: SLF001
            raise _http(
                502,
                "IMPORT_DISPATCH_FAILED",
                f"The import session could not be queued for generation: {exc}",
            ) from exc
        return {
            "sessionId": ident,
            "status": gen_svc.STATUS_GENERATING,
            "asyncMode": True,
            "taskId": TASK_IMPORT_GENERATE,
            "projectId": pid,
            "selectedCount": selected,
            "maxIterations": request.max_iterations,
        }

    # Inline path: the summary IS the response (small selections, tests, CLI).
    try:
        summary = await gen_svc.run_generate(
            adapter,
            ident,
            max_iterations=request.max_iterations,
        )
    except SessionNotReady as exc:
        raise _http(
            exc.http_status,
            "IMPORT_SESSION_NOT_GENERATABLE",
            str(exc),
        ) from exc
    except LookupError as exc:
        raise _http(404, "IMPORT_SESSION_NOT_FOUND", str(exc)) from exc
    except gen_svc.GenerateError as exc:
        raise _http(502, "IMPORT_GENERATE_FAILED", str(exc)) from exc

    await _write_audit(
        adapter,
        user_id=uid,
        action=ACTION_GENERATE_COMPLETED,
        resource_type="import_session",
        resource_id=ident,
        details={
            "project_id": pid,
            "convergence": summary.get("convergence"),
            "iterationsUsed": summary.get("iterationsUsed"),
            "residualCount": summary.get("residualCount"),
        },
    )
    return summary


@router.get("/sessions/{session_id}/artifacts")
async def list_session_artifacts(
    session_id: str,
    include_content: bool = Query(
        default=True,
        description="Embed file content inline for artifacts under the byte cap.",
    ),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_generate_adapter),
) -> Dict[str, Any]:
    """Everything the last generate run produced, plus the FE's summary chip.

    ``residual_summary`` is deliberately snake_case: the shipped FE type
    (``importService.ResidualSummary``) reads ``artifacts.residual_summary``
    and would silently render zeros against a camelCase-only answer.
    """
    ident = str(session_id or "").strip()
    if not ident:
        raise _http(404, "IMPORT_SESSION_NOT_FOUND", "A session id is required.")
    if adapter is None:
        raise _requires_database()

    await _probe_session(adapter, ident)  # 404 before an empty (misleading) list
    rows = await gen_svc.list_artifacts(adapter, ident)

    root = gen_svc.artifact_root()
    artifacts: List[Dict[str, Any]] = []
    residual_summary: Optional[Dict[str, int]] = None
    convergence: Optional[str] = None

    for artifact in rows:
        entry: Dict[str, Any] = {
            "id": artifact.get("id"),
            "kind": artifact.get("kind"),
            "name": artifact.get("name"),
            "storage": artifact.get("storage"),
            "sizeBytes": artifact.get("sizeBytes"),
            "sha256": artifact.get("sha256"),
            "createdAt": artifact.get("createdAt"),
            "url": None,
        }
        meta = artifact.get("meta")
        if artifact.get("kind") == ARTIFACT_REPORT and str(artifact.get("name") or "") == "report.json":
            if isinstance(meta, dict):
                summary = meta.get("residualSummary")
                if isinstance(summary, dict):
                    residual_summary = {
                        "create": int(summary.get("create") or 0),
                        "update": int(summary.get("update") or 0),
                        "destroy": int(summary.get("destroy") or 0),
                    }
                convergence = meta.get("convergence")
        if include_content and int(artifact.get("sizeBytes") or 0) <= INLINE_CONTENT_CAP_BYTES:
            content = gen_svc.read_artifact_content(root, artifact)
            if content is not None:
                try:
                    entry["content"] = content.decode("utf-8")
                except UnicodeDecodeError:
                    entry["content"] = None
                    entry["encoding"] = "binary"
        artifacts.append(entry)

    return {
        "sessionId": ident,
        "artifacts": artifacts,
        "residual_summary": residual_summary,
        "convergence": convergence,
        "total": len(artifacts),
    }


@router.get("/sessions/{session_id}/report")
async def get_session_report(
    session_id: str,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_generate_adapter),
) -> Dict[str, Any]:
    """The classified residual-diff report — the review UI's primary feed.

    Recomputed from the PERSISTED artifacts (deterministic: same files in,
    same classifications out) rather than cached, so a classifier improvement
    retro-corrects older sessions. Plan excerpts are re-attached when the
    run's report directory still exists inside the retention window.
    """
    ident = str(session_id or "").strip()
    if not ident:
        raise _http(404, "IMPORT_SESSION_NOT_FOUND", "A session id is required.")
    if adapter is None:
        raise _requires_database()

    await _probe_session(adapter, ident)
    rows = await gen_svc.list_artifacts(adapter, ident)

    report_row = next(
        (
            row
            for row in reversed(rows)
            if row.get("kind") == ARTIFACT_REPORT and str(row.get("name") or "") == "report.json"
        ),
        None,
    )
    if report_row is None:
        raise _http(
            404,
            "IMPORT_NO_REPORT",
            f"Session '{ident}' has no generation report yet; run the generate step first.",
        )

    root = gen_svc.artifact_root()
    report_bytes = gen_svc.read_artifact_content(root, report_row)
    report_payload: Optional[Dict[str, Any]] = None
    if report_bytes is not None:
        try:
            parsed = json.loads(report_bytes.decode("utf-8"))
            report_payload = parsed if isinstance(parsed, dict) else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            report_payload = None

    raw_meta = report_row.get("meta")
    meta: Dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    report_dir = None
    candidate_dir = str(meta.get("reportDir") or "")
    if candidate_dir:
        from pathlib import Path as _Path  # noqa: PLC0415

        probe = _Path(candidate_dir)
        if probe.exists():
            report_dir = probe

    classified = gen_svc.classify_report(report_payload, report_dir=report_dir)

    return {
        "sessionId": ident,
        "convergence": classified["convergence"],
        "iterationsUsed": classified["iterationsUsed"],
        "maxIterations": classified["maxIterations"] or meta.get("maxIterations"),
        "residualCount": classified["residualCount"],
        "residualSummary": classified["residualSummary"],
        "categories": classified["categories"],
        "advice": classified["advice"],
        "residuals": classified["residuals"],
        "generatedAt": classified["generatedAt"] or meta.get("generatedAt"),
        "storedMeta": meta,
    }