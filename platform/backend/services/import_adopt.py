# SPDX-License-Identifier: MPL-2.0
"""F6.4 — the ADOPT step: commit generated config, import into project state.

Step 5 of the brownfield-migration wizard (EVOLUTION-PLAN F6) and the first
place in this family where the platform MUTATES something outside itself: it
pushes the reviewed configuration to the project's Gitea repository on a
dedicated migration branch, then runs ``tofu init`` + ``tofu apply`` in an
adoption workspace wired to the F2.1 remote state backend, so the declarative
``import`` blocks move live resources into PROJECT state instead of leaving
them orphaned.

================================================================================  ===========================
Phase                                                                             Where it lives
================================================================================  ===========================
Load + guard (session exists, status is ``review_ready``)                         run_adoption
Collect the generated config out of the run dir                                  _collect_files
Guards default ON (F6.7 lint, locked policy)                                     _guard_pass
Resolve target repo + migration branch                                           _resolve_target
Flip status, open the ledger row                                                 run_adoption
Commit code to the migration branch                                              _commit_wave
State-backend gate (loud, never phantom)                                         _require_state_backend
Snapshot state before                                                            _capture_version
Materialise the adoption workspace                                               _materialise_workspace
``tofu init`` + ``tofu apply`` (the import itself)                               run_adoption
Snapshot state after                                                             _capture_version
Strip import blocks post-success (NON-FATAL)                                     _strip_wave
Register the drift baseline (best effort)                                        _register_drift_baseline
Settle: adoption row ``succeeded``, session ``adopted``                          run_adoption
================================================================================  ===========================

HOUSE RULES OBSERVED (same family as services.import_generate / cm_runner):

* NEVER FAKE SUCCESS. Three refusals are absolute: no generation yet => 409
  ``GENERATION_REQUIRED``; a pruned run dir => 409 ``GENERATED_CONFIG_EXPIRED``;
  a disabled state backend or missing MinIO credentials => 503
  ``STATE_BACKEND_DISABLED``. The third is the dangerous one -- an apply that
  silently landed on LOCAL state would look like a successful adoption while
  moving nothing, so adoption refuses to start rather than pretend.
* BEST-EFFORT LEGS DEGRADE, THEY DO NOT FAIL. Audit writes, state-version
  snapshots, the import-block strip and the drift-baseline registration each
  run inside their own guard: a fault becomes a WARNINGS/ERRORS ledger entry
  and a log line, never a rolled-back adoption. Conversely the FORGE is
  advisory-but-real: a refused ``put_file`` is a 502, because committing the
  code IS the deliverable.
* FAILURE IS SELF-DOCUMENTING. Every phase failure appends ``{"phase", "error"}``
  to the adoption row's ledger, marks the row ``failed`` and RESTORES the
  session to the status it held beforehand (usually ``review_ready``), so a
  failed adoption never strands a session in ``adopting``. Retrying appends a
  NEW row: the ledger is append-friendly, the session status is the truth.
* SEAMS ARE MODULE ATTRIBUTES resolved at CALL TIME (``default_runner_factory``,
  ``default_versions_service``, ``default_collect_fs``) so tests exercise the
  real orchestration around doubles. Gitea is reached through
  :mod:`services.gitea_client` by PLAIN ATTRIBUTE CALL (``gitea_client.put_file``)
  -- the module object is bound once at import but every verb is looked up at
  call time, which is exactly what ``monkeypatch.setattr(gitea_client, ...)``
  replaces; no extra indirection layer earns its keep here.
* DB ACCESS GOES THROUGH the F6.1 helpers (:func:`services.import_discovery.
  _query` et al.); the HCL surgery belongs to :mod:`services.import_lint`.
* ARGV-ONLY SUBPROCESSES and no secret in a log line: this module spawns
  nothing itself (the runner does) and logs coordinates -- repo slug, branch,
  path, state key -- never a token or a credential value.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from services import gitea_client
from services import import_discovery as _discovery
from services import import_lint
from services import state_backend
from services import state_versions
from services import tofu_runner
from services.import_generate import (
    ARTIFACT_IMPORT_BLOCKS,
    ARTIFACT_REPORT,
    ARTIFACT_SKELETON,
    STATUS_REVIEW_READY,
    STORAGE_FS,
    artifact_root,
    list_artifacts,
    read_artifact_content,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Vocabulary (mirrored by migration 035's CHECK constraints)
# ---------------------------------------------------------------------------

#: Session statuses this module writes. BOTH are admitted by migration 033's
#: widened ``import_sessions.status`` CHECK -- it was widened precisely so F6.4
#: would not need another ALTER.
STATUS_ADOPTING = "adopting"
STATUS_ADOPTED = "adopted"

#: Lifecycle of ONE adoption attempt (migration 035 CHECK).
ADOPTION_STATUS_ADOPTING = "adopting"
ADOPTION_STATUS_SUCCEEDED = "succeeded"
ADOPTION_STATUS_FAILED = "failed"
ADOPTION_STATUSES: Tuple[str, ...] = (
    ADOPTION_STATUS_ADOPTING,
    ADOPTION_STATUS_SUCCEEDED,
    ADOPTION_STATUS_FAILED,
)

#: Terminal discovery status borrowed from F6.1 -- referenced so the refusal
#: message for a FAILED session can point at the ledger that explains it.
STATUS_FAILED = _discovery.STATUS_FAILED

#: Migration-branch naming. Deterministic (derived from the session id) so a
#: retry reuses the SAME branch instead of littering ``import-*`` forks, and
#: prefixed so a repo's branch list separates platform work from human work.
DEFAULT_BRANCH_PREFIX = "iacgenie/import-"

#: Audit actions stamped around an adoption.
ACTION_STARTED = "import.adoption.started"
ACTION_SUCCEEDED = "import.adoption.succeeded"
ACTION_FAILED = "import.adoption.failed"

#: Runner commands this flow is allowed to spend (closed set upstream).
COMMAND_INIT = "init"
COMMAND_APPLY = "apply"

#: Purpose stamp written into the adoption workspace's session meta file.
PURPOSE_BROWNFIELD_ADOPTION = "brownfield-adoption"

#: Per-file collection ceiling. A generated ``.tf`` bigger than this is not
#: config anyone reviews; skipping it beats loading megabytes into RAM.
MAX_COLLECTED_FILE_BYTES = 4 * 1024 * 1024

#: How much engine stderr travels with a failure (enough to diagnose, small
#: enough to fit a JSON column and an HTTP error body).
STDERR_TAIL_CHARS = 300

#: Fallback sandbox root, identical to :class:`services.tofu_runner.TofuRunner`.
DEFAULT_WORKSPACE_ROOT = "/workspace/sandboxes"

#: Files the generate step OWNS. A run dir holding only these two has no
#: generated config left to adopt.
SKELETON_FILENAMES = frozenset({"providers.tf", "imports.tf"})


class AdoptError(Exception):
    """A refusal carrying its own HTTP translation (house error envelope).

    Raised for EVERY structured rejection so :mod:`routers.import_adopt` can
    answer ``{"error": CODE, "message": ..., "code": CODE}`` without
    re-deriving policy from prose. Subclass-free on purpose: the three fields
    ARE the contract, and a hierarchy would only invite routers to switch on
    types instead of codes.
    """

    def __init__(self, http_status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.http_status = int(http_status)
        self.code = str(code)
        self.message = str(message)


# ---------------------------------------------------------------------------
# Intra-family reuse (sanctioned: the neighbours do exactly this)
# ---------------------------------------------------------------------------

_query = _discovery._query  # noqa: SLF001
_rows = _discovery._rows  # noqa: SLF001
_row_map = _discovery._row_map  # noqa: SLF001
_maybe_json = _discovery._maybe_json  # noqa: SLF001
_naive_utc_now = _discovery._naive_utc_now  # noqa: SLF001


# ---------------------------------------------------------------------------
# Seams (module attributes, resolved at CALL TIME)
# ---------------------------------------------------------------------------


def workspace_root() -> Path:
    """Sandbox root the runner writes into (env-overridable, like TofuRunner)."""
    raw = str(os.environ.get("WORKSPACE_ROOT", "") or "").strip()
    return Path(raw or DEFAULT_WORKSPACE_ROOT)


def default_runner_factory() -> Any:
    """Build the production :class:`~services.tofu_runner.TofuRunner`.

    The constructor reads ``WORKSPACE_ROOT`` / ``TOFU_BIN`` from the
    environment, and the state-backend hook installed at app boot materialises
    ``iacgenie_backend.gen.tf`` plus the MinIO credentials for whatever session
    id it is handed -- which is why adoption only has to create the workspace
    directory and drop config into it.
    """
    return tofu_runner.TofuRunner()


def default_versions_service() -> Any:
    """The F2.3 state-version ledger service, resolved LAZILY.

    Resolved at call time (rather than captured at import) so a test can swap
    ``import_adopt.default_versions_service`` and still exercise the real
    before/after bracketing around it.
    """
    return getattr(state_versions, "state_versions_service")


def default_collect_fs() -> Path:
    """Filesystem root used to probe generation run dirs (test seam)."""
    return artifact_root()


async def _write_audit(
    adapter: Any,
    *,
    user_id: str,
    action: str,
    resource_type: str,
    resource_id: Optional[str],
    details: Dict[str, Any],
) -> bool:
    """Delegate to the F7.10 engine's audit writer. NEVER raises.

    Same posture as :mod:`routers.import_`: a dead audit sink must not swallow
    a completed adoption, but the attempt itself is logged loudly so a silent
    compliance gap is visible in the logs.
    """
    try:
        from services.remediation import autonomy as _audit_eng  # noqa: PLC0415

        return await _audit_eng._write_audit(  # noqa: SLF001 - intra-family reuse
            adapter,
            user_id=user_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            details=details,
        )
    except Exception as exc:  # noqa: BLE001 - audit trouble is reported, not raised
        logger.error(
            "import adopt: audit entry %s for %s failed: %s", action, resource_id, exc
        )
        return False


# ---------------------------------------------------------------------------
# Statements + column vocabularies
# ---------------------------------------------------------------------------

_ADOPT_SESSION_COLUMNS = (
    "id",
    "project_id",
    "status",
    "region",
    "cloud",
    "cloud_account_ref",
)

_SELECT_ADOPT_SESSION_SQL = (
    "SELECT " + ", ".join(_ADOPT_SESSION_COLUMNS) + " FROM import_sessions WHERE id = %(id)s"
)

_UPDATE_SESSION_STATUS_SQL = (
    "UPDATE import_sessions SET status = %(status)s, updated_at = %(updated_at)s "
    "WHERE id = %(id)s"
)

_SELECT_GIT_REPOSITORIES_SQL = (
    "SELECT id, name, provider, url, branch FROM git_repositories "
    "WHERE project_id = %(pid)s ORDER BY created_at DESC"
)

_MONITORING_EXISTS_SQL = "SELECT 1 FROM monitoring_schedules WHERE project_id = %(pid)s"

#: Deliberately SHORT: every other column takes its migration-021 DEFAULT, so a
#: project that adopts gets the platform's standing monitoring posture rather
#: than a second, divergent copy of the defaults spelled out here.
_INSERT_MONITORING_SQL = (
    "INSERT INTO monitoring_schedules (id, project_id, created_at, updated_at) "
    "VALUES (%(id)s, %(pid)s, %(created_at)s, %(updated_at)s)"
)

_ADOPTION_COLUMNS = (
    "id",
    "session_id",
    "project_id",
    "status",
    "repo_ref",
    "branch",
    "repo_committed",
    "commits_json",
    "state_key",
    "workspace_id",
    "state_version_before",
    "state_version_after",
    "guards_json",
    "guard_report_json",
    "stripped_json",
    "drift_baseline_json",
    "errors",
    "created_by",
    "created_at",
    "updated_at",
)

_INSERT_ADOPTION_SQL = (
    "INSERT INTO import_adoptions (id, session_id, project_id, status, repo_ref, "
    "branch, repo_committed, commits_json, guards_json, errors, created_by, "
    "created_at) VALUES (%(id)s, %(session_id)s, %(project_id)s, %(status)s, "
    "%(repo_ref)s, %(branch)s, %(repo_committed)s, %(commits_json)s, "
    "%(guards_json)s, %(errors)s, %(created_by)s, %(created_at)s)"
)

_SETTLE_ADOPTION_SQL = (
    "UPDATE import_adoptions SET status = %(status)s, "
    "state_version_before = %(state_version_before)s, "
    "state_version_after = %(state_version_after)s, state_key = %(state_key)s, "
    "workspace_id = %(workspace_id)s, repo_committed = %(repo_committed)s, "
    "commits_json = %(commits_json)s, guards_json = %(guards_json)s, "
    "guard_report_json = %(guard_report_json)s, stripped_json = %(stripped_json)s, "
    "drift_baseline_json = %(drift_baseline_json)s, errors = %(errors)s, "
    "updated_at = %(updated_at)s WHERE id = %(id)s"
)

_FAIL_ADOPTION_SQL = (
    "UPDATE import_adoptions SET status = %(status)s, errors = %(errors)s, "
    "updated_at = %(updated_at)s WHERE id = %(id)s"
)

_GET_ADOPTION_SQL = (
    "SELECT " + ", ".join(_ADOPTION_COLUMNS) + " FROM import_adoptions WHERE id = %(id)s"
)

_LIST_ADOPTIONS_SQL = (
    "SELECT " + ", ".join(_ADOPTION_COLUMNS) + " FROM import_adoptions "
    "WHERE session_id = %(sid)s ORDER BY created_at ASC, id ASC"
)


def _dump_json(value: Any) -> Optional[str]:
    """Serialize a JSON column value; ``None`` stays ``None`` (NULL in SQL)."""
    if value is None:
        return None
    return json.dumps(value, default=str)


def _cell_true(value: Any) -> bool:
    """Truthiness for BOOLEAN cells across drivers (bool / 't' / 1 / 'true')."""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value != 0
    return str(value).strip().lower() in ("t", "true", "yes", "1")


def _timestamp(value: Any) -> Optional[str]:
    return None if value in (None, "") else str(value)


def _adoption_row(row: Any) -> Dict[str, Any]:
    """One ``import_adoptions`` row -> a plain dict with decoded JSON columns."""
    record = _row_map(row, _ADOPTION_COLUMNS)
    return {
        "id": record.get("id"),
        "session_id": record.get("session_id"),
        "project_id": record.get("project_id"),
        "status": record.get("status"),
        "repo_ref": record.get("repo_ref"),
        "branch": record.get("branch"),
        "repo_committed": _cell_true(record.get("repo_committed")),
        "commits": _maybe_json(record.get("commits_json")) or [],
        "state_key": record.get("state_key"),
        "workspace_id": record.get("workspace_id"),
        "state_version_before": record.get("state_version_before"),
        "state_version_after": record.get("state_version_after"),
        "guards": _maybe_json(record.get("guards_json")) or {},
        "guard_report": _maybe_json(record.get("guard_report_json")) or [],
        "stripped": _maybe_json(record.get("stripped_json")) or {},
        "drift_baseline": _maybe_json(record.get("drift_baseline_json")) or {},
        "errors": _maybe_json(record.get("errors")) or [],
        "created_by": record.get("created_by"),
        "created_at": _timestamp(record.get("created_at")),
        "updated_at": _timestamp(record.get("updated_at")),
    }


async def get_adoption(adapter: Any, adoption_id: str) -> Optional[Dict[str, Any]]:
    """One adoption attempt by id (``None`` when absent)."""
    rows = _rows(await _query(adapter, _GET_ADOPTION_SQL, {"id": str(adoption_id or "")}))
    if not rows:
        return None
    return _adoption_row(rows[0])


async def list_adoptions(adapter: Any, session_id: str) -> List[Dict[str, Any]]:
    """Every adoption attempt for one session, oldest first (retry history)."""
    rows = _rows(
        await _query(adapter, _LIST_ADOPTIONS_SQL, {"sid": str(session_id or "")})
    )
    return [_adoption_row(row) for row in rows]


# ---------------------------------------------------------------------------
# Phase 1: collect the generated configuration
# ---------------------------------------------------------------------------


def _candidate_run_dirs(artifacts: List[Dict[str, Any]], session_id: str) -> List[Path]:
    """Generation run dirs in PREFERENCE order (newest evidence first).

    The newest ``report.json`` artifact records the absolute workspace path the
    loop actually used -- that is the strongest signal available. The fallback
    scans ``<artifact-root>/<session>/run-*`` by descending mtime, because the
    report row may predate a regeneration or lack its meta.
    """
    root = default_collect_fs()
    candidates: List[Path] = []

    reports = [
        artifact
        for artifact in artifacts
        if str(artifact.get("kind") or "") == ARTIFACT_REPORT
        and str(artifact.get("name") or "") == "report.json"
        and str(artifact.get("storage") or "") == STORAGE_FS
    ]
    if reports:
        newest = reports[-1]  # list_artifacts sorts created_at ASC
        meta = newest.get("meta")
        workspace = str((meta or {}).get("workspace") or "") if isinstance(meta, dict) else ""
        if workspace:
            candidates.append(Path(workspace))
        # Honest cross-check: if the report BYTES are already gone the run dir
        # almost certainly is too. Logged, not fatal -- the directory check
        # below is the authority.
        if read_artifact_content(root, newest) is None:
            logger.info(
                "import adopt: report artifact %s has no readable bytes yet (pruned?)",
                newest.get("id"),
            )

    session_dir = root / str(session_id or "").strip()
    try:
        runs = [entry for entry in session_dir.iterdir() if entry.is_dir()] if session_dir.is_dir() else []
    except OSError as exc:
        logger.warning("import adopt: cannot list run dirs under %s: %s", session_dir, exc)
        runs = []
    runs.sort(key=lambda entry: entry.stat().st_mtime if entry.exists() else 0.0, reverse=True)
    candidates.extend(runs)
    return candidates


def _read_tf_files(run_dir: Path) -> Dict[str, str]:
    """Every ``*.tf`` under ``run_dir`` keyed by BASENAME (sorted, tolerant).

    Unreadable and oversized files are SKIPPED WITH A WARNING rather than
    aborting: one binary blob in the directory must not cost a healthy
    adoption, and a missing file is visible in the commit list anyway.
    """
    files: Dict[str, str] = {}
    try:
        paths = sorted(path for path in run_dir.rglob("*.tf") if path.is_file())
    except OSError as exc:
        logger.warning("import adopt: cannot scan %s: %s", run_dir, exc)
        return files
    for path in paths:
        try:
            size = path.stat().st_size
        except OSError:
            size = 0
        if size > MAX_COLLECTED_FILE_BYTES:
            logger.warning(
                "import adopt: skipping oversized %s (%s bytes)", path.name, size
            )
            continue
        try:
            files[path.name] = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            logger.warning("import adopt: cannot read %s: %s", path, exc)
    return files


async def _collect_files(adapter: Any, session_id: str) -> Dict[str, str]:
    """Generated ``*.tf`` files (basename -> text) for one session.

    Requires BOTH a skeleton and an import-blocks artifact: those are the two
    halves of "generation happened", and adopting without them would mean
    pushing config that cannot import anything.
    """
    artifacts = await list_artifacts(adapter, session_id)
    kinds = {str(artifact.get("kind") or "") for artifact in artifacts}
    if ARTIFACT_SKELETON not in kinds or ARTIFACT_IMPORT_BLOCKS not in kinds:
        raise AdoptError(
            409,
            "GENERATION_REQUIRED",
            "This session has no generated configuration yet; run "
            "POST /api/import/sessions/{id}/generate first.",
        )

    for candidate in _candidate_run_dirs(artifacts, session_id):
        if not candidate.is_dir():
            continue
        files = _read_tf_files(candidate)
        substantive = {
            name for name in files if name not in SKELETON_FILENAMES
        }
        if substantive:
            return files

    raise AdoptError(
        409,
        "GENERATED_CONFIG_EXPIRED",
        "The generation workspace was pruned (run directories are ephemeral by "
        "design); re-run POST /api/import/sessions/{id}/generate to recreate it.",
    )


# ---------------------------------------------------------------------------
# Phase 2: guards default ON (F6.7 lint, locked policy)
# ---------------------------------------------------------------------------


def _guard_pass(files: Dict[str, str]) -> Tuple[Dict[str, str], List[Dict[str, Any]], int]:
    """Inject the adoption guards, then verify what the files actually claim.

    Injection and verification are SEPARATE passes on purpose: injecting tells
    us what we tried to do, ``check_guards`` tells us what a reviewer would see
    if they opened the file. Reporting both keeps the response honest about a
    resource that carried a half-written lifecycle block already.
    """
    guarded: Dict[str, str] = {}
    injected = 0
    for name in sorted(files):
        text, count = import_lint.inject_guards(files[name])
        guarded[name] = text
        injected += count

    report: List[Dict[str, Any]] = []
    for name in sorted(guarded):
        for verdict in import_lint.check_guards(guarded[name]):
            report.append(dict(verdict))
    return guarded, report, injected


# ---------------------------------------------------------------------------
# Phase 3: resolve the target repository + migration branch
# ---------------------------------------------------------------------------


def _slug_from_url(url: str, base_url: str) -> Optional[str]:
    """``owner/name`` from a repository URL, tolerating hosts and base paths.

    Strips the scheme, drops the host component (compared against the
    configured ``GITEA_URL`` so a proxied install with a path prefix still
    resolves), removes a trailing ``.git`` and keeps the LAST two segments.
    ``None`` when fewer than two segments survive -- a slug the forge cannot
    address is worse than a refusal.
    """
    text = str(url or "").strip()
    if not text:
        return None
    if "://" in text:
        text = text.split("://", 1)[1]
    elif "//" in text:
        text = text.lstrip("/")
    if "/" not in text:
        return None
    remainder = text.split("/", 1)[1]
    base_path = str((urlparse(str(base_url or "")).path or "")).strip("/")
    if base_path and remainder.startswith(base_path):
        remainder = remainder[len(base_path) :].lstrip("/")
    remainder = remainder[:-4] if remainder.endswith(".git") else remainder
    segments = [segment for segment in remainder.split("/") if segment]
    if len(segments) < 2:
        return None
    return f"{segments[-2]}/{segments[-1]}"


def _host_of(url: str) -> str:
    """Comparable host (scheme-insensitive, userinfo dropped, lowercased)."""
    text = str(url or "").strip()
    if "://" in text:
        text = text.split("://", 1)[1]
    return text.split("/", 1)[0].split("@")[-1].strip().lower()


async def _resolve_target(
    adapter: Any,
    *,
    project_id: str,
    session_id: str,
    repo_ref: Optional[str],
    branch: Optional[str],
) -> Tuple[str, str]:
    """Decide WHERE the code lands: the ``owner/name`` slug and the branch.

    An explicit ``repo_ref`` always wins (an operator knows their repositories
    better than a heuristic does). Otherwise the project's newest
    ``git_repositories`` row is chosen, PREFERRING one whose host matches the
    configured forge -- a project may legitimately carry a GitHub row too, and
    pushing there would surprise everybody. The branch is derived from the
    session id so a RETRY reuses the same migration branch instead of forking a
    new ``iacgenie/import-*`` each time.
    """
    override = str(repo_ref or "").strip()
    if override:
        slug = override
    else:
        if not gitea_client.configured():
            raise AdoptError(
                422,
                "GITEA_NOT_CONFIGURED",
                "No Gitea forge is configured for this platform; set "
                "GITEA_URL/GITEA_TOKEN, or pass skip_repo_commit=true explicitly "
                "to adopt into state without committing code.",
            )
        rows = _rows(
            await _query(adapter, _SELECT_GIT_REPOSITORIES_SQL, {"pid": project_id})
        )
        if not rows:
            raise AdoptError(
                422,
                "GIT_REPO_REQUIRED",
                f"Project '{project_id}' has no Gitea repository configuration; "
                "attach one in Project Settings -> Git, or pass "
                "skip_repo_commit=true to adopt into state only.",
            )
        wanted_host = _host_of(gitea_client._base_url())  # noqa: SLF001 - coordinate helper
        records = [_row_map(row, ("id", "name", "provider", "url", "branch")) for row in rows]
        preferred = [
            record
            for record in records
            if _host_of(str(record.get("url") or "")) == wanted_host
        ]
        chosen = (preferred or records)[0]
        slug = _slug_from_url(str(chosen.get("url") or ""), gitea_client._base_url())  # noqa: SLF001
        if not slug:
            raise AdoptError(
                422,
                "GIT_REPO_INVALID_URL",
                f"The repository URL '{chosen.get('url')}' does not yield an "
                "'owner/name' slug for the configured forge; fix it in Project "
                "Settings -> Git.",
            )

    branch_name = str(branch or "").strip()
    if not branch_name:
        digest = str(session_id or "").replace("-", "")[:8] or "session"
        branch_name = f"{DEFAULT_BRANCH_PREFIX}{digest}"
    return slug, branch_name


# ---------------------------------------------------------------------------
# Phase 5: commit the guarded config to the migration branch
# ---------------------------------------------------------------------------


def _wave_message(session_id: str) -> str:
    """First-wave commit message (searchable in the forge's history)."""
    digest = str(session_id or "").replace("-", "")[:8]
    return (
        f"feat(iacgenie): adopt brownfield import {digest} — generated config "
        "+ import blocks (F6.4)"
    )


STRIP_MESSAGE = "chore(iacgenie): strip import blocks post-adoption (F6.7 lint)"


async def _commit_wave(
    *,
    repo: str,
    branch: str,
    files: Dict[str, str],
    session_id: str,
    warnings: List[Dict[str, Any]],
) -> Tuple[bool, List[Dict[str, Any]]]:
    """Push every guarded file to the migration branch. Returns ``(committed, commits)``.

    The FIRST write carries Gitea's ``new_branch`` parameter, which forks the
    branch from the repository's default branch -- that is how a migration
    branch appears without a git client anywhere in this process. LATER writes
    are plain updates and MUST carry the blob ``sha`` the forge handed out
    (updating without it is a conflict the forge refuses); asking again to
    create a branch that now exists would only earn an error.

    Each commit entry's ``created`` flag describes the FILE (no sha existed on
    the branch beforehand, i.e. this write added it), which is the fact a
    reviewer scrolling the branch history cares about.

    An ``unknown`` branch existence (``None`` -- network trouble, not a 404) is
    treated as "absent" so the create path is retried tolerantly: sending
    ``new_branch`` for an existing branch is a forgivable error, whereas
    assuming existence and updating a nonexistent branch is not.
    """
    info = await gitea_client.get_repo(repo)
    if not isinstance(info, dict):
        raise AdoptError(
            502,
            "ADOPT_REPO_FAILED",
            f"The forge would not describe repository '{repo}'; adoption cannot "
            "know which branch to fork from.",
        )
    default_branch = str(info.get("default_branch") or "").strip() or None

    exists = await gitea_client.branch_exists(repo, branch)
    if exists is None:
        warnings.append(
            {
                "phase": "repo-commit",
                "note": f"branch existence for '{branch}' is UNKNOWN; attempting creation",
            }
        )
    branch_absent = exists is not True

    message = _wave_message(session_id)
    commits: List[Dict[str, Any]] = []
    ordered = sorted(files)
    for position, name in enumerate(ordered):
        ref = default_branch if branch_absent else branch
        sha = await gitea_client.file_sha(repo, ref, name) if ref else None
        first_write = branch_absent and position == 0
        ok = await gitea_client.put_file(
            repo,
            branch,
            name,
            files[name],
            message,
            new_branch=(branch if first_write else None),
            sha=sha,
        )
        if not ok:
            raise AdoptError(
                502,
                "ADOPT_REPO_FAILED",
                f"The forge refused '{name}' on branch '{branch}' of '{repo}'; "
                "the migration branch may be protected or the repository read-only.",
            )
        commits.append({"path": name, "created": sha is None, "message": message})
    return True, commits


# ---------------------------------------------------------------------------
# Phase 6: the state-backend gate (loud, never phantom)
# ---------------------------------------------------------------------------


def _require_state_backend() -> None:
    """Refuse to adopt unless remote state is reachable AND credentialed.

    The dishonest alternative is an apply that quietly lands on a local tfstate
    inside a throwaway container: the adoption row would say ``succeeded`` while
    nothing entered PROJECT state, and the next person to run a plan against the
    real backend would see every resource as "to be created" -- i.e. destroyed.
    """
    try:
        if not state_backend.enabled():
            raise AdoptError(
                503,
                "STATE_BACKEND_DISABLED",
                "Remote state is disabled (STATE_BACKEND_ENABLED); adoption imports "
                "into PROJECT state (F2 backend), so enable the state backend and "
                "provide MinIO credentials before adopting.",
            )
        overlay = state_backend.credential_overlay() or {}
    except AdoptError:
        raise
    except Exception as exc:  # noqa: BLE001 - an unreadable overlay IS "disabled"
        raise AdoptError(
            503,
            "STATE_BACKEND_DISABLED",
            f"The state-backend credential overlay could not be read: {exc}",
        ) from exc
    if not (str(overlay.get("AWS_ACCESS_KEY_ID") or "") and str(overlay.get("AWS_SECRET_ACCESS_KEY") or "")):
        raise AdoptError(
            503,
            "STATE_BACKEND_DISABLED",
            "State-backend credentials (AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY) "
            "are missing; adoption imports into PROJECT state and cannot proceed "
            "against a bucket it cannot authenticate to.",
        )


# ---------------------------------------------------------------------------
# Phase 7/10: state-version bracketing (best effort, never fatal)
# ---------------------------------------------------------------------------


async def _capture_version(
    *,
    project_id: str,
    session_id: Optional[str],
    actor_uid: str,
    live_key: Optional[str] = None,
    phase: str = "state-version",
    errors: Optional[List[Dict[str, Any]]] = None,
) -> Optional[str]:
    """Snapshot project state; return the ledger row id (or ``None``).

    Insurance, not a precondition: :meth:`capture_snapshot` never raises by
    contract, but a swapped-in double might, so the belt-and-braces guard keeps
    a broken snapshot service from costing a completed adoption.
    """
    try:
        service = default_versions_service()
        snapshot = await service.capture_snapshot(
            project_id=project_id,
            session_id=session_id,
            triggered_by=state_versions.TRIGGER_MANUAL,
            actor_uid=actor_uid,
            live_key=live_key,
        )
        if isinstance(snapshot, dict):
            return snapshot.get("id")
        return None
    except Exception as exc:  # noqa: BLE001 - degradation is the designed outcome
        logger.warning("import adopt: %s snapshot failed for %s: %s", phase, project_id, exc)
        if errors is not None:
            errors.append({"phase": phase, "error": str(exc)})
        return None


# ---------------------------------------------------------------------------
# Phase 8: materialise the adoption workspace
# ---------------------------------------------------------------------------


def _materialise_workspace(
    *,
    adoption_id: str,
    project_id: str,
    session_id: str,
    files: Dict[str, str],
    created_at: Any,
) -> Path:
    """Write the guarded config + session meta into a fresh sandbox directory.

    The workspace id IS the adoption id: it satisfies the runner's session-id
    allow-list, it namespaces the state key, and it makes the trail
    ``import_adoptions.row -> workspace dir -> tfstate object`` trivial to walk.
    ``.iacgenie-tofu.json`` is what the F2.1 runner hook reads to resolve the
    owning project, so the generated backend block lands on the right key.
    """
    workspace = workspace_root() / adoption_id
    workspace.mkdir(parents=True, exist_ok=True)
    for name in sorted(files):
        (workspace / name).write_text(files[name], encoding="utf-8")
    meta = {
        "project_id": project_id,
        "import_session_id": session_id,
        "adoption_id": adoption_id,
        "purpose": PURPOSE_BROWNFIELD_ADOPTION,
        "created_at": _timestamp(created_at),
    }
    (workspace / state_backend.SESSION_META_FILENAME).write_text(
        json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return workspace


# ---------------------------------------------------------------------------
# Phase 11: strip the import blocks (post-success, NON-FATAL)
# ---------------------------------------------------------------------------


async def _strip_wave(
    *,
    repo: str,
    branch: str,
    committed_files: Dict[str, str],
    errors: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Rewrite or delete the committed files now that the imports have landed.

    A strip hiccup must NEVER undo a successful adoption -- the resources are
    already in state and rolling back the commit would strand them with no
    config at all. So the whole phase is fenced: whatever happens, the result is
    a ledger/response entry, and the adoption still settles as ``succeeded``.
    """
    stripped: Dict[str, Any] = {"removedBlocks": 0, "strippedFiles": [], "deletedFiles": []}
    for name in sorted(committed_files):
        cleaned, removed, _addresses = import_lint.strip_import_blocks(committed_files[name])
        if removed <= 0:
            continue
        stripped["removedBlocks"] += int(removed)
        # The file EXISTS on the branch by now, so both the rewrite and the
        # delete owe the forge its current sha (optimistic concurrency: a human
        # who edited the branch meanwhile is refused, not clobbered).
        sha = await gitea_client.file_sha(repo, branch, name)
        if not cleaned.strip():
            # Nothing but import blocks lived in this file: deleting it is tidier
            # than committing an empty husk the next reviewer wonders about.
            deleted = await gitea_client.delete_file(repo, branch, name, sha, STRIP_MESSAGE)
            if deleted:
                stripped["deletedFiles"].append(name)
            else:
                errors.append(
                    {"phase": "strip", "error": f"the forge refused to delete '{name}'"}
                )
            continue
        written = await gitea_client.put_file(
            repo, branch, name, cleaned, STRIP_MESSAGE, sha=sha
        )
        if written:
            stripped["strippedFiles"].append(name)
        else:
            errors.append(
                {"phase": "strip", "error": f"the forge refused to rewrite '{name}'"}
            )
    return stripped


# ---------------------------------------------------------------------------
# Phase 12: drift baseline (best effort)
# ---------------------------------------------------------------------------


async def _register_drift_baseline(adapter: Any, project_id: str) -> Dict[str, Any]:
    """Make sure the project HAS a monitoring schedule so drift gets measured.

    Adoption is the moment infrastructure moves under management; a project
    without a schedule would adopt silently and never learn it drifted. The
    INSERT names only identity columns so every other setting takes its
    migration-021 DEFAULT -- spelling the defaults out here would create a
    second, drifting copy of them.
    """
    try:
        rows = _rows(await _query(adapter, _MONITORING_EXISTS_SQL, {"pid": project_id}))
        existed = bool(rows)
        if not existed:
            stamp = _naive_utc_now()
            await _query(
                adapter,
                _INSERT_MONITORING_SQL,
                {"id": str(uuid.uuid4()), "pid": project_id, "created_at": stamp,
                 "updated_at": stamp},
                write=True,
            )
        return {"registered": True, "existed": existed}
    except Exception as exc:  # noqa: BLE001 - monitoring is downstream of adoption
        logger.warning("import adopt: drift baseline registration failed for %s: %s", project_id, exc)
        return {"registered": False, "existed": False, "error": str(exc)}


# ---------------------------------------------------------------------------
# Phase 0: load + guard
# ---------------------------------------------------------------------------

#: Human explanations for the statuses that CANNOT be adopted, keyed by status
#: so the refusal says something specific instead of a generic shrug.
_NOT_ADOPTABLE_HINTS: Dict[str, str] = {
    STATUS_ADOPTED: "already adopted; a second adoption of the same session would "
    "re-push the same config and re-import the same addresses",
    STATUS_FAILED: "failed; read its errors ledger and repair the scan/generate "
    "step before adopting",
    "generating": "still generating; wait for 'review_ready'",
    "scanned": "not generated yet; run POST /api/import/sessions/{id}/generate",
}


async def _load_session(adapter: Any, session_id: str) -> Dict[str, Any]:
    """Fetch the session and enforce the adoption precondition."""
    rows = _rows(await _query(adapter, _SELECT_ADOPT_SESSION_SQL, {"id": session_id}))
    if not rows:
        raise AdoptError(
            404, "IMPORT_SESSION_NOT_FOUND", f"No import session with id '{session_id}'."
        )
    session = _row_map(rows[0], _ADOPT_SESSION_COLUMNS)
    status = str(session.get("status") or "")
    if status != STATUS_REVIEW_READY:
        hint = _NOT_ADOPTABLE_HINTS.get(status, "adoption starts from a reviewed generation ('review_ready')")
        raise AdoptError(
            409,
            "SESSION_NOT_ADOPTABLE",
            f"Import session '{session_id}' is '{status or 'unknown'}'; {hint}.",
        )
    return session


def _tail(result: Any) -> str:
    """Last slice of a StageResult's stderr (coordinates only, never secrets)."""
    return str(getattr(result, "stderr_tail", "") or "").strip()[-STDERR_TAIL_CHARS:]


# ---------------------------------------------------------------------------
# The orchestration
# ---------------------------------------------------------------------------


async def run_adoption(
    adapter: Any,
    *,
    session_id: str,
    user_id: str,
    user_email: str = "",
    branch: Optional[str] = None,
    repo_ref: Optional[str] = None,
    skip_repo_commit: bool = False,
) -> Dict[str, Any]:
    """Adopt a reviewed generation: commit, import into state, strip, monitor.

    Args:
        adapter: Live DB adapter (duck-typed; the F6.1 ``_query`` vocabulary).
        session_id: Import session in ``review_ready``.
        user_id: Acting principal (ledger ``created_by`` + audit actor).
        user_email: Actor's email; recorded in the audit trail (authorization
            itself is the router's job, so this never gates anything).
        branch: Override for the migration branch name.
        repo_ref: Override for the ``owner/name`` repository slug.
        skip_repo_commit: Dev/demo escape hatch -- import into state WITHOUT
            committing code. Audited, echoed as ``repoCommitted=false``, and
            never silent.

    Returns:
        The settled adoption dict (snake_case; the router camelCases it).

    Raises:
        AdoptError: every structured refusal, carrying (http_status, code,
            message). After the ledger row exists, ANY fault additionally marks
            the row ``failed`` with a self-explaining ledger entry and RESTORES
            the session to its previous status.
    """
    ident = str(session_id or "").strip()
    if not ident:
        raise AdoptError(404, "IMPORT_SESSION_NOT_FOUND", "An import session id is required.")

    session = await _load_session(adapter, ident)
    project_id = str(session.get("project_id") or "")
    previous_status = str(session.get("status") or "")
    adoption_id = str(uuid.uuid4().hex)
    started_at = _naive_utc_now()

    errors: List[Dict[str, Any]] = []
    warnings: List[Dict[str, Any]] = []
    phase = "load"
    flipped = False
    ledger_open = False
    repo_committed = False
    commits: List[Dict[str, Any]] = []
    repo_slug = ""
    branch_name = ""
    state_key: Optional[str] = None
    workspace_id: Optional[str] = None
    version_before: Optional[str] = None
    version_after: Optional[str] = None
    guards_policy = dict(import_lint.GUARDS_POLICY)
    guard_report: List[Dict[str, Any]] = []
    stripped: Dict[str, Any] = {"removedBlocks": 0, "strippedFiles": [], "deletedFiles": []}
    drift_baseline: Dict[str, Any] = {"registered": False, "existed": False}

    try:
        # -- 1. collect the generated configuration --------------------------
        phase = "collect"
        files = await _collect_files(adapter, ident)

        # -- 2. guards default ON -------------------------------------------
        phase = "guards"
        guarded, guard_report, injected = _guard_pass(files)
        logger.info(
            "import adopt: %s guarded file(s) across %d file(s) for session %s",
            injected,
            len(guarded),
            ident,
        )

        # -- 3. resolve the target repository + branch -----------------------
        phase = "resolve-target"
        if skip_repo_commit:
            repo_slug = str(repo_ref or "").strip()
            branch_name = str(branch or "").strip() or f"{DEFAULT_BRANCH_PREFIX}{ident.replace('-', '')[:8]}"
            warnings.append(
                {
                    "phase": "repo-commit",
                    "note": "skip_repo_commit=true: generated code was NOT committed to "
                    "any repository; the state import still happened",
                }
            )
        else:
            repo_slug, branch_name = await _resolve_target(
                adapter,
                project_id=project_id,
                session_id=ident,
                repo_ref=repo_ref,
                branch=branch,
            )

        # -- 4. flip the session + open the ledger row -----------------------
        phase = "flip"
        await _query(
            adapter,
            _UPDATE_SESSION_STATUS_SQL,
            {"id": ident, "status": STATUS_ADOPTING, "updated_at": started_at},
            write=True,
        )
        flipped = True
        await _query(
            adapter,
            _INSERT_ADOPTION_SQL,
            {
                "id": adoption_id,
                "session_id": ident,
                "project_id": project_id,
                "status": ADOPTION_STATUS_ADOPTING,
                "repo_ref": repo_slug or None,
                "branch": branch_name or None,
                "repo_committed": False,
                "commits_json": None,
                "guards_json": _dump_json(guards_policy),
                "errors": _dump_json(errors),
                "created_by": user_id,
                "created_at": started_at,
            },
            write=True,
        )
        ledger_open = True
        await _write_audit(
            adapter,
            user_id=user_id,
            action=ACTION_STARTED,
            resource_type="import_session",
            resource_id=ident,
            details={
                "project_id": project_id,
                "adoption_id": adoption_id,
                "repo_ref": repo_slug or None,
                "branch": branch_name or None,
                "skip_repo_commit": bool(skip_repo_commit),
                "collected_files": sorted(guarded),
                "guards": guards_policy,
                "actor_email": user_email or None,
            },
        )

        # -- 5. commit the code to the migration branch ----------------------
        phase = "repo-commit"
        if skip_repo_commit:
            repo_committed = False
            commits = []
        else:
            repo_committed, commits = await _commit_wave(
                repo=repo_slug,
                branch=branch_name,
                files=guarded,
                session_id=ident,
                warnings=warnings,
            )

        # -- 6. state-backend gate (BEFORE touching any workspace) -----------
        phase = "state-gate"
        _require_state_backend()

        # -- 7. state version BEFORE (best effort) ---------------------------
        phase = "state-version-before"
        version_before = await _capture_version(
            project_id=project_id,
            session_id=None,
            actor_uid=user_id,
            phase="state-version-before",
            errors=errors,
        )

        # -- 8. materialise the adoption workspace ---------------------------
        phase = "workspace"
        _materialise_workspace(
            adoption_id=adoption_id,
            project_id=project_id,
            session_id=ident,
            files=guarded,
            created_at=started_at,
        )
        workspace_id = adoption_id

        # -- 9. engine: init + apply-import ---------------------------------
        # The migration branch KEEPS its code even when the apply fails: a human
        # inspects it. Rolling the commit back would destroy the evidence of
        # what was attempted.
        phase = COMMAND_INIT
        runner = default_runner_factory()
        init_result = await runner.run(adoption_id, COMMAND_INIT)
        if not getattr(init_result, "ok", False):
            detail = _tail(init_result) or "no stderr"
            errors.append({"phase": COMMAND_INIT, "error": detail})
            raise AdoptError(
                502, "STATE_IMPORT_FAILED", f"tofu init failed: {detail}"
            )

        phase = COMMAND_APPLY
        apply_result = await runner.run(adoption_id, COMMAND_APPLY)
        if not getattr(apply_result, "ok", False):
            detail = _tail(apply_result) or "no stderr"
            errors.append({"phase": COMMAND_APPLY, "error": detail})
            raise AdoptError(
                502, "STATE_IMPORT_FAILED", f"apply-import failed: {detail}"
            )

        state_key = state_backend.state_key(project_id, adoption_id)

        # -- 10. state version AFTER (best effort) ---------------------------
        phase = "state-version-after"
        version_after = await _capture_version(
            project_id=project_id,
            session_id=adoption_id,
            actor_uid=user_id,
            live_key=state_key,
            phase="state-version-after",
            errors=errors,
        )

        # -- 11. strip the import blocks (NON-FATAL) -------------------------
        phase = "strip"
        if repo_committed:
            try:
                stripped = await _strip_wave(
                    repo=repo_slug,
                    branch=branch_name,
                    committed_files=guarded,
                    errors=errors,
                )
            except Exception as exc:  # noqa: BLE001 - never undo a success
                logger.warning("import adopt: import-block strip failed for %s: %s", ident, exc)
                errors.append({"phase": "strip", "error": str(exc)})

        # -- 12. drift baseline (best effort) --------------------------------
        phase = "drift-baseline"
        drift_baseline = await _register_drift_baseline(adapter, project_id)

        # -- 13. settle ------------------------------------------------------
        phase = "settle"
        settled_at = _naive_utc_now()
        await _query(
            adapter,
            _SETTLE_ADOPTION_SQL,
            {
                "id": adoption_id,
                "status": ADOPTION_STATUS_SUCCEEDED,
                "state_version_before": version_before,
                "state_version_after": version_after,
                "state_key": state_key,
                "workspace_id": workspace_id,
                "repo_committed": repo_committed,
                "commits_json": _dump_json(commits),
                "guards_json": _dump_json(guards_policy),
                "guard_report_json": _dump_json(guard_report),
                "stripped_json": _dump_json(stripped),
                "drift_baseline_json": _dump_json(drift_baseline),
                "errors": _dump_json(errors),
                "updated_at": settled_at,
            },
            write=True,
        )
        await _query(
            adapter,
            _UPDATE_SESSION_STATUS_SQL,
            {"id": ident, "status": STATUS_ADOPTED, "updated_at": settled_at},
            write=True,
        )
        await _write_audit(
            adapter,
            user_id=user_id,
            action=ACTION_SUCCEEDED,
            resource_type="import_session",
            resource_id=ident,
            details={
                "project_id": project_id,
                "adoption_id": adoption_id,
                "repo_ref": repo_slug or None,
                "branch": branch_name or None,
                "repo_committed": repo_committed,
                "state_key": state_key,
                "state_version_before": version_before,
                "state_version_after": version_after,
                "guards": guards_policy,
                "stripped": stripped,
                "drift_baseline": drift_baseline,
                "skip_repo_commit": bool(skip_repo_commit),
            },
        )
    except Exception as exc:  # noqa: BLE001 - contained body, always
        if isinstance(exc, AdoptError):
            status_code, error_code, message = exc.http_status, exc.code, exc.message
        else:
            logger.exception("import adopt: unexpected fault for session %s", ident)
            status_code, error_code = 500, "ADOPTION_INTERNAL"
            message = f"adoption crashed unexpectedly: {exc}"
        errors.append({"phase": phase, "error": message})

        if ledger_open:
            try:
                await _query(
                    adapter,
                    _FAIL_ADOPTION_SQL,
                    {
                        "id": adoption_id,
                        "status": ADOPTION_STATUS_FAILED,
                        "errors": _dump_json(errors),
                        "updated_at": _naive_utc_now(),
                    },
                    write=True,
                )
            except Exception as inner:  # noqa: BLE001 - the refusal outranks the bookkeeping
                logger.error("import adopt: could not mark adoption %s failed: %s", adoption_id, inner)
        if flipped:
            try:
                await _query(
                    adapter,
                    _UPDATE_SESSION_STATUS_SQL,
                    {"id": ident, "status": previous_status, "updated_at": _naive_utc_now()},
                    write=True,
                )
            except Exception as inner:  # noqa: BLE001
                logger.error(
                    "import adopt: could not restore session %s to '%s': %s",
                    ident,
                    previous_status,
                    inner,
                )
        await _write_audit(
            adapter,
            user_id=user_id,
            action=ACTION_FAILED,
            resource_type="import_session",
            resource_id=ident,
            details={
                "project_id": project_id,
                "adoption_id": adoption_id,
                "phase": phase,
                "code": error_code,
                "error": message,
                "repo_ref": repo_slug or None,
                "branch": branch_name or None,
            },
        )
        if isinstance(exc, AdoptError):
            raise
        raise AdoptError(status_code, error_code, message) from exc

    return {
        "id": adoption_id,
        "session_id": ident,
        "project_id": project_id,
        "status": STATUS_ADOPTED,
        "repo_ref": repo_slug or None,
        "branch": branch_name or None,
        "repo_committed": repo_committed,
        "commits": commits,
        "state_key": state_key,
        "workspace_id": workspace_id,
        "state_version_before": version_before,
        "state_version_after": version_after,
        "guards": guards_policy,
        "guard_report": guard_report,
        "stripped": stripped,
        "drift_baseline": drift_baseline,
        "errors": errors,
        "warnings": warnings,
        "created_at": _timestamp(started_at),
        "updated_at": _timestamp(_naive_utc_now()),
    }


__all__ = [
    "ADOPTION_STATUSES",
    "ADOPTION_STATUS_ADOPTING",
    "ADOPTION_STATUS_FAILED",
    "ADOPTION_STATUS_SUCCEEDED",
    "ACTION_FAILED",
    "ACTION_STARTED",
    "ACTION_SUCCEEDED",
    "AdoptError",
    "DEFAULT_BRANCH_PREFIX",
    "STATUS_ADOPTED",
    "STATUS_ADOPTING",
    "STRIP_MESSAGE",
    "default_collect_fs",
    "default_runner_factory",
    "default_versions_service",
    "get_adoption",
    "list_adoptions",
    "run_adoption",
    "workspace_root",
]
