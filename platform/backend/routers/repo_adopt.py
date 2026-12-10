# SPDX-License-Identifier: MPL-2.0
"""F6.5 — the code-adoption path's HTTP face (EVOLUTION-PLAN F6, design step 2).

Four verbs join the F6.1/F6.3 surface under the SAME ``/api/import`` prefix (a
third router on one prefix is legal FastAPI, and keeping F6.5's endpoints in
their own module keeps the collision radius with its siblings at zero):

==========================================================  ==========================
``POST   /api/import/adopt-repo``                           Point at a repo, evaluate.
``GET    /api/import/adopt-repo/{id}``                      Where that evaluation is.
``GET    /api/import/adopt-repo/{id}/report``               The verdict, verbatim.
``POST   /api/import/adopt-repo/{id}/decision``             Record the human's call.
==========================================================  ==========================

ASYNC IS THE DEFAULT: an evaluation drags a forge read plus three containerised
tofu legs, so ``POST .../adopt-repo`` answers 202 ``evaluating`` after handing
work to ``celery_worker.repo_adopt_evaluate``. ``asyncMode=false`` runs inline
(tests, tiny directories, operators who want the report in one response). A
dispatch failure MARKS THE ROW FAILED and answers 502 - the F6.1 rule: a
phantom pending job is a lie.

READS ARE OPEN, WRITES ARE GOVERNED. Anyone authenticated may watch an
evaluation; only project owner/admin may spend container runtime on somebody's
repository or sign a decision, and every such act is audited best-effort.

THE REPORT IS SERVED VERBATIM. This module adds no opinions of its own: the
machine-readable verdict produced by :mod:`services.repo_adopt` is what the FE
(and a future CI gate) consumes, and a FAILED row answers 200 with its errors
ledger because the ledger IS the answer - turning it into a 502 would hide the
one payload that explains the situation.

All refusals are structured codes (``{"error": CODE, "message": ..., "code":
CODE}``). Machinery lives in :mod:`services.repo_adopt`; this module is the HTTP
face only, and (like routers.import_) stays self-contained - no cross-router
imports.
"""

from __future__ import annotations

import logging
import re
import uuid
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from middleware.auth_middleware import verify_access_token
from services import repo_adopt as svc

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/import", tags=["import"])

#: Roles allowed to START an evaluation or SIGN a decision (mirrors routers.import_).
MANAGER_ROLES = ("owner", "admin")

#: Audit actions stamped around the adoption path.
ACTION_ADOPT_STARTED = "import.adopt_repo.started"
ACTION_ADOPT_COMPLETED = "import.adopt_repo.completed"
ACTION_DECISION = "import.adopt_repo.decision"

#: Celery task performing the evaluation (defined in celery_worker.py).
TASK_REPO_ADOPT = "celery_worker.repo_adopt_evaluate"

#: ``owner/name`` - the only shape the Gitea REST API accepts as a repo slug.
_REPO_SLUG = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")

#: Coordinate ceilings. Generous, but finite: these strings reach a URL and a
#: database column, and an unbounded identifier is a DoS waiting for a name.
_BRANCH_MAX_LENGTH = 255
_PATH_MAX_LENGTH = 512
_REF_MAX_LENGTH = 255
_NOTES_MAX_LENGTH = 2000


# ---------------------------------------------------------------------------
# Seams (lazy + duck-typed, exactly like routers.import_generate)
# ---------------------------------------------------------------------------


def _current_adapter() -> Optional[Any]:
    """Live DB adapter, or ``None`` when this process has no database."""
    try:
        from app_factory import db_provider
    except Exception as exc:  # noqa: BLE001 - import-time failures are absence
        logger.debug("repo_adopt router: app_factory/db_provider unavailable: %s", exc)
        return None
    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        return None
    if not any(hasattr(adapter, verb) for verb in ("execute_query", "execute_command")):
        return None
    return adapter


async def get_repo_adopt_adapter() -> Optional[Any]:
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
# Error helpers (family copied from routers.import_generate, codes adjusted)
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
        "No database adapter is connected; repo adoption cannot run, be read or be decided.",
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
        logger.debug("repo adopt RBAC ownership probe failed for %s: %s", project_id, exc)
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
        logger.debug("repo adopt RBAC roster probe failed for %s: %s", project_id, exc)
    return None


def _require_manager(role: Optional[str]) -> None:
    if role not in MANAGER_ROLES:
        raise _http(
            403,
            "ADOPT_REPO_MANAGER_REQUIRED",
            "Only project owners and admins can point IaCGenie at a repository "
            "or record an adoption decision.",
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
            "repo_adopt router: audit entry %s for %s failed: %s",
            action,
            resource_id,
            exc,
        )
        return False


# ---------------------------------------------------------------------------
# Statements this router issues directly (the service issues the rest)
# ---------------------------------------------------------------------------

_INSERT_EVALUATION_SQL = (
    "INSERT INTO repo_adoption_evaluations (id, project_id, repo, branch, path, "
    "cloud_account_ref, region, status, created_by, created_at) VALUES "
    "(%(id)s, %(project_id)s, %(repo)s, %(branch)s, %(path)s, %(cloud_account_ref)s, "
    "%(region)s, %(status)s, %(created_by)s, %(created_at)s)"
)

#: One read serves all three read endpoints: the summary projection, the report
#: envelope and the decision endpoint's RBAC + lifecycle guards.
_PROBE_EVALUATION_SQL = (
    "SELECT id, project_id, repo, branch, path, status, cloud_account_ref, region, "
    "decision, decided_by, decided_at, decision_notes, errors, report_json, "
    "created_at, updated_at FROM repo_adoption_evaluations WHERE id = %(id)s"
)

_PROBE_COLUMNS = (
    "id",
    "project_id",
    "repo",
    "branch",
    "path",
    "status",
    "cloud_account_ref",
    "region",
    "decision",
    "decided_by",
    "decided_at",
    "decision_notes",
    "errors",
    "report_json",
    "created_at",
    "updated_at",
)


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class AdoptRepoRequest(BaseModel):
    """Body of ``POST /api/import/adopt-repo``.

    Fields default to EMPTY STRINGS rather than being pydantic-required on
    purpose: a missing coordinate must produce THIS family's structured
    ``ADOPT_REPO_INVALID_TARGET`` refusal, and letting pydantic reject the hole
    first would hand the FE a second, differently-shaped 422 to special-case.
    """

    projectId: str = Field(default="", description="Project the adoption belongs to.")
    repo: str = Field(default="", description="'owner/name' slug in the configured Gitea.")
    branch: str = Field(default="", description="Branch, tag or commit sha to evaluate.")
    path: str = Field(
        default=".",
        description="Repo-relative directory holding the IaC ('.' = repository root).",
    )
    cloudAccountRef: Optional[str] = Field(
        default=None,
        description=("Credential reference to probe for live resources; enables the import offer."),
    )
    region: Optional[str] = Field(default=None, description="Region the scan would cover.")
    asyncMode: bool = Field(
        default=True,
        description=(
            "True (default) queues celery_worker.repo_adopt_evaluate and answers "
            "202; False evaluates inline and answers with the full report."
        ),
    )


class DecisionRequest(BaseModel):
    """Body of ``POST /api/import/adopt-repo/{id}/decision``."""

    decision: str = Field(
        default="",
        description="Either 'adopt_as_is' or 'regenerate' - nothing else exists.",
    )
    notes: Optional[str] = Field(
        default=None,
        description="Free-text rationale, kept verbatim for the audit trail (<= 2000 chars).",
    )


# ---------------------------------------------------------------------------
# Coordinate validation (structured 422s, never a pydantic wall)
# ---------------------------------------------------------------------------


def _reject(field: str, message: str) -> HTTPException:
    return _http(422, "ADOPT_REPO_INVALID_TARGET", f"{field}: {message}", {"field": field})


def _normalize_path(raw: Any) -> str:
    """Collapse a repo-relative directory request into something trustworthy.

    Rejects absolute paths, backslashes and any ``..`` segment BEFORE the value
    is stored: this string later becomes a filesystem subtree inside a container,
    and sanitising at the boundary is cheaper than trusting every consumer.
    """
    text = str(raw if raw is not None else ".").strip()
    if len(text) > _PATH_MAX_LENGTH:
        raise _reject("path", f"must be at most {_PATH_MAX_LENGTH} characters")
    if "\\" in text:
        raise _reject("path", "must not contain backslashes")
    if text.startswith("/"):
        raise _reject("path", "must be repo-relative (no leading '/')")
    segments = [seg for seg in text.split("/") if seg not in ("", ".")]
    if any(seg == ".." for seg in segments):
        raise _reject("path", "must not traverse upward ('..' segments)")
    return "/".join(segments) or "."


def _validated_target(body: AdoptRepoRequest) -> Dict[str, Any]:
    """Validate + normalize every coordinate, or refuse with a named field."""
    project_id = str(body.projectId or "").strip()
    if not project_id:
        raise _reject("projectId", "is required")

    repo = str(body.repo or "").strip()
    if not _REPO_SLUG.match(repo):
        raise _reject("repo", "must be an 'owner/name' slug (letters, digits, . _ - only)")

    branch = str(body.branch or "").strip()
    if not branch:
        raise _reject("branch", "is required")
    if len(branch) > _BRANCH_MAX_LENGTH:
        raise _reject("branch", f"must be at most {_BRANCH_MAX_LENGTH} characters")

    reference = str(body.cloudAccountRef or "").strip() or None
    if reference is not None and len(reference) > _REF_MAX_LENGTH:
        raise _reject("cloudAccountRef", f"must be at most {_REF_MAX_LENGTH} characters")

    region = str(body.region or "").strip() or None
    if region is not None and len(region) > _REF_MAX_LENGTH:
        raise _reject("region", f"must be at most {_REF_MAX_LENGTH} characters")

    return {
        "projectId": project_id,
        "repo": repo,
        "branch": branch,
        "path": _normalize_path(body.path),
        "cloudAccountRef": reference,
        "region": region,
    }


# ---------------------------------------------------------------------------
# Shared probing + projections
# ---------------------------------------------------------------------------


async def _probe_evaluation(adapter: Any, evaluation_id: str) -> Dict[str, Any]:
    rows = svc._rows(  # noqa: SLF001 - intra-family reuse
        await svc._query(adapter, _PROBE_EVALUATION_SQL, {"id": evaluation_id})  # noqa: SLF001
    )
    if not rows:
        raise _http(
            404, "ADOPT_EVALUATION_NOT_FOUND", f"No repo-adoption evaluation with id '{evaluation_id}'."
        )
    return svc._row_map(rows[0], _PROBE_COLUMNS)  # noqa: SLF001


def _stamp(value: Any) -> Optional[str]:
    return str(value) if value else None


def _error_ledger(record: Dict[str, Any]) -> List[Dict[str, Any]]:
    ledger = svc._maybe_json(record.get("errors"))  # noqa: SLF001
    return ledger if isinstance(ledger, list) else []


def _decision_block(record: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    decision = record.get("decision")
    if not decision:
        return None
    return {
        "decision": decision,
        "decidedBy": record.get("decided_by"),
        "decidedAt": _stamp(record.get("decided_at")),
        "notes": record.get("decision_notes"),
    }


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post("/adopt-repo", status_code=202)
async def start_repo_adoption(
    body: AdoptRepoRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_repo_adopt_adapter),
) -> Dict[str, Any]:
    """Point the platform at somebody's repository and evaluate it.

    Adapter presence FIRST (without the roster nobody can be authorised, and a
    403 caused by a server-side outage would blame the caller), then RBAC (this
    spends container runtime on code the platform does not own), then coordinate
    validation, then the row. The evaluation itself belongs to
    :func:`services.repo_adopt.run_evaluation`, reached inline or via Celery.
    """
    uid = _user_id(user)
    if adapter is None:
        raise _requires_database()

    pid = str(body.projectId or "").strip()
    role = await _caller_effective_role(uid, _user_email(user), pid, adapter)
    _require_manager(role)

    target = _validated_target(body)
    evaluation_id = uuid.uuid4().hex
    await svc._query(  # noqa: SLF001 - intra-family reuse
        adapter,
        _INSERT_EVALUATION_SQL,
        {
            "id": evaluation_id,
            "project_id": target["projectId"],
            "repo": target["repo"],
            "branch": target["branch"],
            "path": target["path"],
            "cloud_account_ref": target["cloudAccountRef"],
            "region": target["region"],
            "status": svc.STATUS_PENDING,
            "created_by": uid,
            "created_at": svc._naive_utc_now(),  # noqa: SLF001
        },
        write=True,
    )

    await _write_audit(
        adapter,
        user_id=uid,
        action=ACTION_ADOPT_STARTED,
        resource_type="repo_adoption",
        resource_id=evaluation_id,
        details={
            "project_id": target["projectId"],
            "repo": target["repo"],
            "branch": target["branch"],
            "path": target["path"],
            "has_cloud_coordinates": bool(target["cloudAccountRef"] and target["region"]),
            "async_mode": bool(body.asyncMode),
        },
    )

    if bool(body.asyncMode):
        try:
            _dispatch_task(TASK_REPO_ADOPT, kwargs={"evaluation_id": evaluation_id})
        except Exception as exc:  # noqa: BLE001 - a phantom pending job is a lie
            logger.error("repo adoption dispatch failed for %s: %s", evaluation_id, exc)
            await svc._mark_failed(adapter, evaluation_id, f"dispatch failed: {exc}")  # noqa: SLF001
            raise _http(
                502,
                "ADOPT_REPO_DISPATCH_FAILED",
                f"The repository could not be queued for evaluation: {exc}",
            ) from exc
        return {
            "evaluationId": evaluation_id,
            "status": svc.STATUS_EVALUATING,
            "projectId": target["projectId"],
            "repo": target["repo"],
            "branch": target["branch"],
            "path": target["path"],
            "asyncMode": True,
            "taskId": TASK_REPO_ADOPT,
        }

    # Inline path: the report IS the response (tiny directories, tests, CLI).
    try:
        report = await svc.run_evaluation(adapter, evaluation_id)
    except svc.EvaluationNotFound as exc:
        raise _http(404, "ADOPT_EVALUATION_NOT_FOUND", str(exc)) from exc
    except svc.RepoAdoptError as exc:
        # Mechanical fault (forge, docker, image): the row already carries the
        # ledger, so the transport layer only has to say "this did not run".
        raise _http(502, "ADOPT_REPO_EVALUATION_FAILED", str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - the row already carries the ledger
        logger.error("inline repo adoption evaluation failed for %s: %s", evaluation_id, exc)
        raise _http(
            502,
            "ADOPT_REPO_EVALUATION_FAILED",
            f"The repository could not be evaluated: {exc}",
        ) from exc

    await _write_audit(
        adapter,
        user_id=uid,
        action=ACTION_ADOPT_COMPLETED,
        resource_type="repo_adoption",
        resource_id=evaluation_id,
        details={
            "project_id": target["projectId"],
            "overallVerdict": (report.get("providerReport") or {}).get("overallVerdict"),
            "sandboxVerdict": (report.get("sandbox") or {}).get("verdict"),
            "collectedFiles": len(report.get("collectedFiles") or []),
        },
    )

    payload = dict(report)
    payload["evaluationId"] = evaluation_id
    payload["status"] = payload.get("status") or svc.STATUS_EVALUATED
    return payload


@router.get("/adopt-repo/{evaluation_id}")
async def get_repo_adoption(
    evaluation_id: str,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_repo_adopt_adapter),
) -> Dict[str, Any]:
    """Where one evaluation stands - the poll target while a worker chews on it."""
    ident = str(evaluation_id or "").strip()
    if not ident:
        raise _http(404, "ADOPT_EVALUATION_NOT_FOUND", "An evaluation id is required.")
    if adapter is None:
        raise _requires_database()

    record = await _probe_evaluation(adapter, ident)
    return {
        "evaluationId": record.get("id"),
        "projectId": record.get("project_id"),
        "repo": record.get("repo"),
        "branch": record.get("branch"),
        "path": record.get("path"),
        "status": record.get("status"),
        "cloudAccountRef": record.get("cloud_account_ref"),
        "region": record.get("region"),
        "decision": record.get("decision"),
        "decidedBy": record.get("decided_by"),
        "decidedAt": _stamp(record.get("decided_at")),
        "createdAt": _stamp(record.get("created_at")),
        "updatedAt": _stamp(record.get("updated_at")),
        "errorCount": len(_error_ledger(record)),
    }


@router.get("/adopt-repo/{evaluation_id}/report")
async def get_repo_adoption_report(
    evaluation_id: str,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_repo_adopt_adapter),
) -> Dict[str, Any]:
    """The persisted evaluation report, served verbatim plus the decision block.

    Three outcomes, deliberately asymmetric: an EVALUATED row answers 200 with
    the report; a FAILED row answers 200 with its errors ledger (the ledger is
    the diagnosis - wrapping it in a 502 would hide it behind transport noise);
    a row still working answers 409 telling the caller to keep polling.
    """
    ident = str(evaluation_id or "").strip()
    if not ident:
        raise _http(404, "ADOPT_EVALUATION_NOT_FOUND", "An evaluation id is required.")
    if adapter is None:
        raise _requires_database()

    record = await _probe_evaluation(adapter, ident)
    status = str(record.get("status") or "")
    errors = _error_ledger(record)

    if status == svc.STATUS_FAILED:
        return {
            "evaluationId": ident,
            "status": status,
            "errors": errors,
            "report": None,
        }

    report = svc._maybe_json(record.get("report_json"))  # noqa: SLF001
    if not isinstance(report, dict):
        raise _http(
            409,
            "ADOPT_EVALUATION_NOT_COMPLETE",
            f"Evaluation '{ident}' has no report yet; status is '{status or 'unknown'}'.",
            {"currentStatus": status},
        )

    return {
        "evaluationId": ident,
        "status": status,
        "report": report,
        "decision": _decision_block(record),
    }


@router.post("/adopt-repo/{evaluation_id}/decision")
async def record_adoption_decision(
    evaluation_id: str,
    body: DecisionRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_repo_adopt_adapter),
) -> Dict[str, Any]:
    """Sign the adopt-as-is / regenerate call. Immutable once written.

    The row is probed BEFORE the RBAC check because the project (and hence the
    roster that governs it) lives on the row; the decision itself is validated
    and stamped by :func:`services.repo_adopt.record_decision`, which refuses a
    second decision louder than it refuses a nonsense word.
    """
    ident = str(evaluation_id or "").strip()
    if not ident:
        raise _http(404, "ADOPT_EVALUATION_NOT_FOUND", "An evaluation id is required.")
    if adapter is None:
        raise _requires_database()

    record = await _probe_evaluation(adapter, ident)
    pid = str(record.get("project_id") or "")

    uid = _user_id(user)
    role = await _caller_effective_role(uid, _user_email(user), pid, adapter)
    _require_manager(role)

    notes = body.notes
    if notes is not None and len(str(notes)) > _NOTES_MAX_LENGTH:
        raise _http(
            400,
            "ADOPT_DECISION_INVALID",
            f"notes: must be at most {_NOTES_MAX_LENGTH} characters.",
        )

    try:
        row = await svc.record_decision(adapter, ident, body.decision, actor=uid, notes=notes)
    except svc.DecisionInvalid as exc:
        raise _http(exc.http_status, "ADOPT_DECISION_INVALID", str(exc)) from exc
    except svc.EvaluationNotFound as exc:
        raise _http(404, "ADOPT_EVALUATION_NOT_FOUND", str(exc)) from exc

    await _write_audit(
        adapter,
        user_id=uid,
        action=ACTION_DECISION,
        resource_type="repo_adoption",
        resource_id=ident,
        details={
            "project_id": pid,
            "decision": str(body.decision or "").strip(),
            "notes_length": len(str(notes)) if notes else 0,
        },
    )

    return {
        "evaluationId": ident,
        "status": row.get("status"),
        "decision": {
            "decision": row.get("decision"),
            "decidedBy": row.get("decided_by"),
            "decidedAt": _stamp(row.get("decided_at")),
            "notes": row.get("decision_notes"),
        },
    }
