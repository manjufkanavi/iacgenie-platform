# SPDX-License-Identifier: MPL-2.0
"""Versioned rollback artifact triads: state + code + plan, one clickable undo (F7.9).

WHAT this module owns
---------------------
EVOLUTION-PLAN F7 step 6 promises a *one-click rollback*: an approved remediation
apply must be undoable by somebody staring at a proposal card, without SSH-ing
into a box and hoping the right files are still lying around. Delivering that
promise needs a snapshot taken BEFORE the apply, bundling the three things that
jointly define "the world looked like this":

  * the OPENTOFU STATE that was live (what the cloud actually is),
  * the HCL that produced the approved plan (what we asked the cloud to become),
  * the PLAN document itself (what a human signed off on changing).

Those three are captured as ONE TRIAD into one folder, and one row in the
``rollback_artifacts`` ledger (migration 031) addresses that folder. Restoring is
then three boring operations - push the state bytes back, unpack the code, hand
over the plan - each individually auditable.

TWO STORAGE MODES, CHOSEN EXACTLY LIKE F2.1 CHOOSES THEM
-------------------------------------------------------
``minio``  - the F2.1 remote-state backend is switched on
             (``services.state_backend.enabled()``) AND usable credentials exist
             in the storage config. Artifacts then live beside the state they
             describe, under ``<prefix>/_rollbacks/<project>/<stamp>-<uid8>/``:
             durable, shared between replicas, survivable when a container dies.
``fs``     - otherwise the triad lands in ``_rollbacks/`` UNDER THE WORKSPACE
             ROOT. This is deliberate, honest DEGRADATION rather than a hard
             failure: it mirrors F2.1's own "stay local" doctrine (a project
             without remote state still deserves protection, it just gets it on
             the volume it already trusts). The ledger records which mode was
             used per row, so a rollback never guesses.

The mode is decided IDENTICALLY to F2.1's runner hook - backend enabled plus
credentials present - and NOT by probing whether a state object happens to exist:
where a triad LIVES is a deployment fact, while whether a previous state existed
is a project fact (see ``state_present`` below). Mixing the two would scatter one
project's artifacts across two storages depending on apply order.

FAIL-CLOSED HERE, POLITE UPSTREAM
---------------------------------
Every function in this module RAISES (``CaptureError`` / ``RestoreError``) when a
MECHANICAL fault occurs: no database adapter, an unreadable sandbox, a MinIO
transport error, an artifact whose bytes vanished. Policy - whether a failed
capture blocks an apply, retries it, or merely warns - belongs to the ROUTER,
because only it knows which stage is running and who is waiting. What this module
refuses to do is swallow a fault it cannot justify: a snapshot that silently did
not happen is worse than an apply that stopped, because the operator learns about
it during the incident instead of before it.

Two apparent faults are NOT faults, and treating them as such would be noise:

  * there was no PRIOR STATE (first-ever apply of a brand-new stack);
  * there is no PLAN document (the plan predates caching, or was evicted).
Both are recorded truthfully in the row (``state_present`` False, NULL digests)
and the capture proceeds - code and plan matter even when state does not yet.

EVERYTHING IS HASHED, RESTORES ARE VERIFIED
-------------------------------------------
Each member's SHA-256 and size are recorded in the row and in ``manifest.json``.
``restore_state`` writes the bytes and then READS THE TARGET BACK and compares
digests, raising rather than reporting victory over a mismatch - the same
doctrine F2.3's ledger adopted, and the difference between "rolled back" and
"rolled back, allegedly".

ROLLBACKS ARE THEMSELVES REVERSIBLE
-----------------------------------
A ``pre_restore`` capture is the safety net taken automatically immediately
BEFORE a rollback executes (``restored_from_id`` names the artifact whose
rollback triggered it). Undoing an undo is therefore a supported operation, not
an act of faith.

WHY GENERATED SCAFFOLDING IS EXEMPT
-----------------------------------
The F2.1 runner hook writes its ``backend "s3"`` block INTO the sandbox, and that
file ends in ``.tf``. It is therefore skipped on all three code paths: never
archived, never wiped, never overwritten on extract. Archiving it would freeze a
snapshot of somebody's storage coordinates, and restoring one would repoint (or
delete) the wiring of a project that may have moved since - turning a code
rollback into an unintended state-storage migration.

SCOPE NOTES
-----------
Nothing here PRUNES: ``retained_until`` exists so a future retention beat task
has somewhere to hang a policy, but F7.9 captures and restores only. Nothing here
AUTHORIZES anybody either - permission checks live in the router, which also owns
turning a missing ledger table into an honest HTTP 503.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
import tarfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Vocabulary (mirrored by the CHECK constraints in migration 031)
# ---------------------------------------------------------------------------

#: Triad captured before an approved apply this row protects.
PURPOSE_PRE_APPLY = "pre_apply"

#: Safety backup taken automatically BEFORE a rollback executes, so the rollback
#: itself can be undone.
PURPOSE_PRE_RESTORE = "pre_restore"

#: Artifact lives in MinIO; ``locator`` is an object-key PREFIX.
STORAGE_MINIO = "minio"

#: Artifact lives on the sandbox filesystem; ``locator`` is a PATH RELATIVE to
#: the workspace root (server topology never reaches the database).
STORAGE_FS = "fs"

#: Fixed member names inside every triad folder/object prefix. Four names, no
#: per-artifact pointer columns: a locator plus a name is the whole addressing
#: scheme, which is why an operator can walk the bucket with ``mc`` unaided.
MEMBER_STATE = "terraform.tfstate"
MEMBER_CODE = "code.tar.gz"
MEMBER_PLAN = "plan.json"
MEMBER_MANIFEST = "manifest.json"

#: Complete closed set of readable members (``read_member`` rejects anything else).
MEMBERS = (MEMBER_STATE, MEMBER_CODE, MEMBER_PLAN, MEMBER_MANIFEST)

#: Content type advertised per member. The state file is JSON too, so the only
#: gzip payload in the set is the code tarball.
_CONTENT_TYPES = {
    MEMBER_STATE: "application/json",
    MEMBER_CODE: "application/gzip",
    MEMBER_PLAN: "application/json",
    MEMBER_MANIFEST: "application/json",
}

#: Glob set deciding which sandbox files belong to the code member. Identical to
#: ``routers/tofu.SNAPSHOT_CAPTURE_GLOBS`` - one vocabulary for "this is IaC".
CODE_GLOBS = ("*.tf", "*.tfvars")

#: Per-extension twin of :data:`CODE_GLOBS`, used by the wipe/extract phases
#: where a glob matcher would obscure the actual predicate.
CODE_SUFFIXES = (".tf", ".tfvars")

#: Caps mirroring ``routers/tofu.SNAPSHOT_MAX_FILES`` and the per-file byte cap
#: enforced next to it. A triad must stay small enough to be a rollback point
#: rather than an unbounded copy of someone's scratch directory.
MAX_CODE_FILES = 200
MAX_CODE_FILE_BYTES = 1_048_576

#: Folder name for artifacts, below the project namespace (underscore-prefixed so
#: a listing of ``<prefix>/<project>/`` never mistakes a backup for live state -
#: the convention F2.3 established for ``_versions/``).
ROLLBACKS_SUBDIR = "_rollbacks"


class CaptureError(RuntimeError):
    """Mechanical fault while capturing a triad (the router decides the policy)."""


class RestoreError(RuntimeError):
    """Mechanical fault while restoring a triad - never raised on a mere mismatch
    of opinion, only on a mismatch of BYTES or a missing payload."""


# ---------------------------------------------------------------------------
# Database plumbing (helpers cloned from services/gates/result_store.py)
# ---------------------------------------------------------------------------


def _current_adapter() -> Optional[Any]:
    """Live DB adapter, or ``None`` when this process has no database."""
    try:
        from app_factory import db_provider
    except Exception as exc:  # noqa: BLE001 - import-time failures are absence
        logger.debug("rollback_artifacts: app_factory/db_provider unavailable: %s", exc)
        return None

    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        return None
    if not any(hasattr(adapter, verb) for verb in ("execute_query", "execute_command")):
        return None
    return adapter


async def _run_sql(adapter: Any, sql: str, params: Dict[str, Any], *, write: bool = False) -> Any:
    """Call the adapter's query/command verb, awaiting it only if it is awaitable."""
    runner = getattr(adapter, "execute_command", None) if write else getattr(adapter, "execute_query", None)
    if runner is None:
        runner = getattr(adapter, "execute_query", None) if write else getattr(adapter, "execute_command", None)
    if runner is None:
        raise RuntimeError("adapter exposes neither execute_query nor execute_command")
    # Convert DBAPI pyformat placeholders to SQLAlchemy named binds (text() ignores %(...)s).
    sql = _PYFORMAT_RE.sub(r":\1", sql)
    result = runner(sql, params)
    if hasattr(result, "__await__"):
        result = await result
    return result


def _naive_utc_now() -> datetime:
    """Naive UTC timestamp for TIMESTAMP columns (house practice: no tz games)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _gmt_stamp(moment: Optional[datetime] = None) -> str:
    """ISO-8601 UTC stamp with a trailing ``Z`` - the wire format manifests use."""
    moment = moment or _naive_utc_now()
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", moment.utctimetuple())


#: Every ledger column, in TABLE order. Used both to normalise driver rows and to
#: spell the SELECT lists - drivers hand back positional tuples far more often
#: than mappings, so the order IS the contract.
_COLUMNS = (
    "id",
    "project_id",
    "session_id",
    "artifact_seq",
    "purpose",
    "storage",
    "locator",
    "state_bucket",
    "state_sha256",
    "state_size_bytes",
    "state_present",
    "code_sha256",
    "code_size_bytes",
    "code_file_count",
    "plan_sha256",
    "plan_size_bytes",
    "approved_plan_sha256",
    "apply_run_id",
    "actor_uid",
    "rolled_back_at",
    "rolled_back_by",
    "restored_from_id",
    "retained_until",
    "created_at",
)

_TEXT_COLUMNS = (
    "id",
    "project_id",
    "session_id",
    "purpose",
    "storage",
    "locator",
    "state_bucket",
    "state_sha256",
    "code_sha256",
    "plan_sha256",
    "approved_plan_sha256",
    "apply_run_id",
    "actor_uid",
    "rolled_back_by",
    "restored_from_id",
)

_INT_COLUMNS = ("artifact_seq", "state_size_bytes", "code_size_bytes", "code_file_count", "plan_size_bytes")

_BOOL_COLUMNS = ("state_present",)

#: Timestamped columns (TIMESTAMP in migration 031). ``rolled_back_by`` is a NAME,
#: not an instant - it belongs to the text group despite the misleading prefix.
_DATETIME_COLUMNS = ("rolled_back_at", "retained_until", "created_at")


def _rows_of(result: Any) -> List[Dict[str, Any]]:
    """Squeeze a driver result into a list of plain dicts.

    Normalising HERE (rather than at each call site) is what lets one code path
    serve psycopg tuples, RealDictRow mappings and hand-built test doubles
    alike - the same trick ``services.state_backend._row_to_dict`` plays.

    WHICH keys win depends on the row shape: a SQLAlchemy ``Row`` carries its
    query's REAL column names in ``_mapping`` (a RowMapping, not a dict), and
    those names always win - positional zipping against :data:`_COLUMNS` is
    only valid when the projection IS the ledger shape, and ``_SEQ_SQL``
    projects ONE column. Rows without a mapping (psycopg tuples, sqlite3-style
    rows) fall back to the positional zip, whose contract is that column order
    matches :data:`_COLUMNS`.
    """
    if result is None:
        return []
    if isinstance(result, dict):
        return [dict(result)]
    rows = result if isinstance(result, (list, tuple)) else [result]
    out: List[Dict[str, Any]] = []
    for row in rows:
        if row is None:
            continue
        if isinstance(row, dict):
            out.append(dict(row))
            continue
        # WHY: a SQLAlchemy Row carries its query's REAL column names in
        # ``_mapping`` (a RowMapping, not a dict). Positional zipping against
        # ``_COLUMNS`` is only correct when the projection IS the ledger shape;
        # an aggregate like ``_SEQ_SQL`` selects ONE column, and the zip would
        # file ``next_seq`` under ``'id'`` (kanban T17: every re-apply fell back
        # to seq 1 and died on uq_rollback_artifacts_seq). Same widening as
        # routers/drift.py::_map_row (T9/T14).
        mapping = getattr(row, "_mapping", None)
        if isinstance(mapping, dict) or callable(getattr(mapping, "get", None)):
            out.append({key: mapping.get(key) for key in mapping.keys()})
            continue
        # True positional drivers (psycopg tuples / hand-built test doubles)
        # whose column order matches ``_COLUMNS``.
        out.append(dict(zip(_COLUMNS, tuple(row))))
    return out


def _describe_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """Public view of one ledger row: strings/ints/bools coerced, timestamps ISO.

    Anything crossing the API boundary becomes JSON-friendly here, so a router
    never has to remember which columns arrived as ``Decimal``/``date``/``bytes``.
    Unknown columns are dropped deliberately: the ledger shape is explicit.
    """
    source = row if isinstance(row, dict) else dict(zip(_COLUMNS, tuple(row or ())))
    out: Dict[str, Any] = {}
    for column in _COLUMNS:
        value = source.get(column)
        if value is None:
            out[column] = None
        elif column in _DATETIME_COLUMNS:
            out[column] = value.isoformat() if isinstance(value, datetime) else str(value)
        elif column in _BOOL_COLUMNS:
            out[column] = bool(value)
        elif column in _INT_COLUMNS:
            try:
                out[column] = int(value)
            except (TypeError, ValueError):
                out[column] = None
        elif column in _TEXT_COLUMNS:
            out[column] = str(value)
        else:
            # Unrecognised column: stringify rather than drop it, so a schema that
            # grew ahead of this module still renders instead of going blank.
            out[column] = str(value)
    return out


def _sha256(data: bytes) -> str:
    """Hex SHA-256 of ``data`` - the only proof a restore put the right bytes back."""
    return hashlib.sha256(bytes(data or b"")).hexdigest()


def _minio_client() -> Any:
    """Fresh MinIO client, delegated to F2.1's factory.

    The indirection exists SO TESTS CAN MONKEYPATCH THIS MODULE'S ATTRIBUTE
    instead of reaching into ``services.state_backend``; production behaviour is
    identical either way. The SDK import itself stays lazy inside F2.1 (the venv
    historically lacked ``minio``), so this module never imports it at top level.
    """
    from services import state_backend

    return state_backend._minio_client()


# ---------------------------------------------------------------------------
# Small filesystem / transport helpers
# ---------------------------------------------------------------------------


def _looks_absent(exc: BaseException) -> bool:
    """Is this transport exception an ANSWER ("no such object") rather than a FAULT?

    Duck-typed ON PURPOSE: ``minio.error.S3Error`` carries a lowercase ``code``
    attribute (``NoSuchKey``, ``NoSuchBucket``, ...), and testing against that
    attribute keeps this module importable - and its absence-handling testable -
    without the SDK installed. Anything lacking a recognisable code is treated as
    a genuine fault, because guessing "absent" would erase real outages.
    """
    code = str(getattr(exc, "code", "") or "").strip().lower()
    if not code:
        return False
    return "nosuch" in code or "objectdoesnotexist" in code


def _fetch_object_or_none(client: Any, bucket: str, key: str) -> Optional[bytes]:
    """Bytes at ``(bucket, key)``, ``None`` when the object provably does not exist.

    Non-absence faults PROPAGATE: the caller decides whether that is a capture
    fault, a restore fault, or a degraded read.
    """
    try:
        response = client.get_object(bucket, key)
    except Exception as exc:  # noqa: BLE001 - classified, never guessed away
        if _looks_absent(exc):
            return None
        raise
    try:
        return bytes(response.read())
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            close()


def _read_marker(workspace: Path) -> Dict[str, Any]:
    """Parsed F2.1 marker file (``{}`` when absent or unparsable - never raises).

    The marker is what tells us WHICH bucket/key a sandbox actually targets;
    trusting the configured default instead would restore into the wrong place
    whenever an operator moved a project.
    """
    path = workspace / _marker_name()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _marker_name() -> str:
    """Filename of the F2.1 marker, read through the module that defines it."""
    from services import state_backend

    return str(getattr(state_backend, "MARKER_FILENAME", ".iacgenie-state.json"))


def _credentials_present() -> bool:
    """Are USABLE MinIO credentials configured? Empty keys mean "none"."""
    from services import state_backend

    overlay = state_backend.credential_overlay()
    return bool(str(overlay.get("AWS_ACCESS_KEY_ID") or "").strip()) and bool(
        str(overlay.get("AWS_SECRET_ACCESS_KEY") or "").strip()
    )


def _minio_mode_enabled() -> bool:
    """Deployment fact: SHOULD artifacts live in MinIO? (backend on + creds)."""
    from services import state_backend

    return bool(state_backend.enabled()) and _credentials_present()


def _relative_parts(relative: Path) -> bool:
    """True when every path component is safe (no leading dot, no traversal)."""
    return not any(part.startswith(".") or part == ".." for part in relative.parts)


def _matches_code_glob(relative: Path) -> bool:
    """Is this relative path IaC according to :data:`CODE_GLOBS`?"""
    return any(relative.match(pattern) for pattern in CODE_GLOBS)


def _is_code_named(name: str) -> bool:
    """Extension-based twin of :func:`_matches_code_glob` (wipe/extract sides)."""
    return str(name).endswith(CODE_SUFFIXES)


def _generated_code_names() -> Tuple[str, ...]:
    """Runner-hook-GENERATED files that must never enter, lose or overwrite code.

    ``services.state_backend`` materialises its ``backend "s3"`` block INSIDE the
    sandbox, and it ends in ``.tf`` - so a naïve glob sweeps it up. That would be
    a nasty surprise: the block is INFRASTRUCTURE, not authored IaC (the hook
    re-creates it on the next stage), and a rollback that deleted it - or
    overwrote it with a stale copy pointing at an old bucket - would silently
    DEMOTE a remote-state project to local state in the middle of an incident.
    Resolved through F2.1 rather than hardcoded, so the exemption cannot drift.
    """
    from services import state_backend

    return (str(getattr(state_backend, "GEN_BACKEND_FILENAME", "iacgenie_backend.gen.tf")),)


def _gather_code(workspace: Path) -> Tuple[List[Tuple[str, Path]], List[str], bool, int]:
    """Collect sandbox HCL into ``(ordered_candidates, skipped_large, truncated, omitted)``.

    Dot-directories are excluded outright (generated scaffolding, caches and the
    F2.1 marker itself all live there), oversized files are LISTED rather than
    silently dropped, and the file cap keeps one enormous workspace from turning
    a rollback point into a tarbomb. Sorting makes the archive reproducible.
    """
    candidates: List[Tuple[str, Path]] = []
    skipped_large: List[str] = []
    for path in sorted(workspace.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(workspace)
        if not _relative_parts(relative):
            continue
        if not _matches_code_glob(relative):
            continue
        rel = relative.as_posix()
        if rel in _generated_code_names():
            continue  # generated scaffolding, re-created by the runner hook
        try:
            size = path.stat().st_size
        except OSError:
            continue
        if size > MAX_CODE_FILE_BYTES:
            skipped_large.append(rel)
            continue
        candidates.append((rel, path))

    omitted = max(len(candidates) - MAX_CODE_FILES, 0)
    return candidates[:MAX_CODE_FILES], skipped_large, omitted > 0, omitted


def _pack_code(files: List[Tuple[str, Path]]) -> Tuple[bytes, List[str]]:
    """Build the code tarball IN MEMORY; returns ``(payload, member_names)``.

    Memory rather than a spool file because the caps bound the payload to a few
    megabytes and a temp file would introduce a cleanup obligation (and a
    half-written artifact) for no benefit.
    """
    buffer = io.BytesIO()
    packed: List[str] = []
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for rel, source in files:
            archive.add(source, arcname=rel, recursive=False)
            packed.append(rel)
    return buffer.getvalue(), packed


def _plan_payload(descriptor: Dict[str, Any], *, minio_mode: bool) -> Tuple[Optional[bytes], Optional[str]]:
    """Resolve the plan member from a plan-cache descriptor.

    Priority mirrors how much of the plan we can actually prove:
      1. the cached MinIO object (full fidelity, biggest);
      2. the PARSED plan re-serialised canonically (stable bytes, no network);
      3. nothing but a digest - recorded so the approved-plan BINDING survives
         even when the document itself has been evicted from the cache.
    Returns ``(payload_bytes_or_None, descriptor_digest_or_None)``.
    """
    from services import state_backend

    info = descriptor if isinstance(descriptor, dict) else {}
    digest_raw = str(info.get("sha256") or "").strip() or None
    parsed = info.get("parsed")
    minio_key = str(info.get("plan_minio_key") or "").strip()

    if minio_mode and minio_key:
        try:
            fetched = _fetch_object_or_none(
                _minio_client(), state_backend.state_bucket(), minio_key
            )
        except Exception as exc:  # noqa: BLE001 - absence handled, faults are fatal
            if _looks_absent(exc):
                logger.info("rollback_artifacts: plan object %s vanished - degrading", minio_key)
                fetched = None
            else:
                raise CaptureError(f"plan read failed for {minio_key}: {exc}") from exc
        if fetched is not None:
            return fetched, digest_raw

    if isinstance(parsed, dict):
        return json.dumps(parsed, indent=2, sort_keys=True).encode("utf-8"), digest_raw

    # Digest-only descriptor: no bytes to ship, but the binding still matters.
    return None, digest_raw


def _publish(
    *,
    storage: str,
    locator: str,
    bucket: str,
    root: Path,
    members: Dict[str, bytes],
) -> None:
    """Write every member of the triad, in the given order (manifest LAST).

    Ordering is a promise to readers: a folder whose ``manifest.json`` exists is
    a COMPLETE triad, so a crashed capture leaves a folder nobody mistakes for a
    usable rollback point.
    """
    if storage == STORAGE_MINIO:
        client = _minio_client()
        for name, payload in members.items():
            try:
                client.put_object(
                    bucket,
                    f"{locator}/{name}",
                    io.BytesIO(payload),
                    length=len(payload),
                    content_type=_CONTENT_TYPES.get(name, "application/octet-stream"),
                )
            except Exception as exc:  # noqa: BLE001 - surfaced, never retried blindly
                raise CaptureError(f"artifact upload failed for {bucket}/{locator}/{name}: {exc}") from exc
        return

    directory = root / locator
    try:
        directory.mkdir(parents=True, exist_ok=True)
        for name, payload in members.items():
            (directory / name).write_bytes(payload)
    except OSError as exc:
        raise CaptureError(f"artifact write failed under {directory}: {exc}") from exc


# ---------------------------------------------------------------------------
# SQL (explicit column lists - house style, and the ledger shape stays legible)
# ---------------------------------------------------------------------------

#: DBAPI pyformat placeholder (%(name)s) -> SQLAlchemy named bind (:name).
#: ``sqlalchemy.text`` does NOT treat ``%(name)s`` as a bind parameter, so
#: every statement is rewritten at execution time (see ``_run_sql``).
_PYFORMAT_RE = re.compile(r"%\((\w+)\)s")

_SELECT_COLUMNS = ", ".join(_COLUMNS)

_SEQ_SQL = (
    "SELECT COALESCE(MAX(artifact_seq), 0) + 1 AS next_seq "
    "FROM rollback_artifacts WHERE project_id = %(project_id)s"
)

_INSERT_SQL = (
    "INSERT INTO rollback_artifacts ("
    "id, project_id, session_id, artifact_seq, purpose, storage, locator, "
    "state_bucket, state_sha256, state_size_bytes, state_present, "
    "code_sha256, code_size_bytes, code_file_count, "
    "plan_sha256, plan_size_bytes, approved_plan_sha256, "
    "apply_run_id, actor_uid, restored_from_id, retained_until, created_at"
    ") VALUES ("
    "%(id)s, %(project_id)s, %(session_id)s, %(artifact_seq)s, %(purpose)s, %(storage)s, %(locator)s, "
    "%(state_bucket)s, %(state_sha256)s, %(state_size_bytes)s, %(state_present)s, "
    "%(code_sha256)s, %(code_size_bytes)s, %(code_file_count)s, "
    "%(plan_sha256)s, %(plan_size_bytes)s, %(approved_plan_sha256)s, "
    "%(apply_run_id)s, %(actor_uid)s, %(restored_from_id)s, %(retained_until)s, %(created_at)s"
    ")"
)

_LIST_BASE_SQL = f"SELECT {_SELECT_COLUMNS} FROM rollback_artifacts"

_LIST_TAIL_SQL = " ORDER BY created_at DESC, artifact_seq DESC LIMIT %(limit)s"

#: The FILTERLESS listing. Both predicates are appended between the two halves
#: when a caller narrows the read (session and/or project), which is why the
#: statement is assembled rather than frozen - the projection and the ordering
#: never vary, only the WHERE does.
_LIST_SQL = f"{_LIST_BASE_SQL}{_LIST_TAIL_SQL}"

_GET_SQL = f"SELECT {_SELECT_COLUMNS} FROM rollback_artifacts WHERE id = %(id)s"

# GUARDED update: the ``IS NULL`` predicate makes a repeat click a no-op instead
# of rewriting history, so ``rolled_back_at`` stays the FIRST restoration instant.
_MARK_SQL = (
    "UPDATE rollback_artifacts SET rolled_back_at = %(now)s, rolled_back_by = %(actor)s "
    "WHERE id = %(id)s AND rolled_back_at IS NULL"
)


# ---------------------------------------------------------------------------
# Internal capture machinery
# ---------------------------------------------------------------------------


def _read_state_bytes(*, workspace: Path, marker: Dict[str, Any], minio_mode: bool) -> Optional[bytes]:
    """Current state bytes, or ``None`` when there genuinely is no prior state.

    Resolution order mirrors the runner hook: the sandbox MARKER wins (it is what
    the last ``tofu init`` actually targeted), the configured bucket is the
    fallback, and a plain ``terraform.tfstate`` on disk is the local-mode answer.
    """
    from services import state_backend

    if minio_mode:
        bucket = str(marker.get("bucket") or "").strip() or state_backend.state_bucket()
        key = str(marker.get("key") or "").strip()
        if not key:
            logger.warning(
                "rollback_artifacts: sandbox %s advertises remote state without a key - "
                "capturing without state bytes",
                workspace.name,
            )
            return None
        try:
            return _fetch_object_or_none(_minio_client(), bucket, key)
        except Exception as exc:  # noqa: BLE001 - absence is an answer, outages are not
            if _looks_absent(exc):
                logger.info("rollback_artifacts: no state object at %s/%s", bucket, key)
                return None
            raise CaptureError(f"remote state read failed for {bucket}/{key}: {exc}") from exc

    local = workspace / MEMBER_STATE
    if local.is_file():
        try:
            return local.read_bytes()
        except OSError as exc:
            raise CaptureError(f"unreadable local state {local}: {exc}") from exc
    return None


async def _next_sequence(adapter: Any, project_id: str) -> int:
    """Next dense per-project sequence number (allocation is NOT guessable).

    Guessing on failure would hand two triads the same number and let the UNIQUE
    constraint reject the SECOND one - i.e. lose a rollback point. A fault here
    therefore aborts the capture loudly.
    """
    try:
        result = await _run_sql(adapter, _SEQ_SQL, {"project_id": project_id})
    except Exception as exc:  # noqa: BLE001 - re-raised as a capture fault
        raise CaptureError(
            f"cannot allocate an artifact sequence for {project_id}: "
            f"{_explain_ledger_fault(str(exc), verb='select')}"
        ) from exc
    rows = _rows_of(result)
    raw = rows[0].get("next_seq") if rows else None
    try:
        return int(raw)
    except (TypeError, ValueError):
        logger.warning("rollback_artifacts: unusable next_seq %r - falling back to 1", raw)
        return 1


def _is_unique_race(detail: str) -> bool:
    """Did this failure come from the ``(project_id, artifact_seq)`` uniqueness?"""
    lowered = str(detail or "").lower()
    if "uq_rollback_artifacts_seq" in lowered:
        return True
    return "duplicate key" in lowered and "rollback_artifacts" in lowered


def _explain_ledger_fault(detail: str, *, verb: str = "insert") -> str:
    """Human sentence for a failed ledger statement.

    A MISSING TABLE is translated into its remedy rather than echoed: the router
    turns this into an honest 503, and "relation does not exist" tells an
    operator nothing about which revision they forgot to apply. Shared by the
    sequence allocation and the INSERT because both meet the same wall first.
    """
    squashed = str(detail or "").lower().replace(" ", "")
    if "rollback_artifacts" in squashed and ("doesnotexist" in squashed or "undefinedtable" in squashed):
        return (
            "rollback_artifacts table is missing - apply migration 031 "
            "(rollback artifacts) before capturing triads"
        )
    return f"rollback_artifacts {verb} failed: {str(detail)[:400]}"


async def _persist_row(
    adapter: Any,
    params: Dict[str, Any],
    project_id: str,
) -> int:
    """INSERT one ledger row, retrying ONCE when the sequence raced. Returns the seq."""
    try:
        await _run_sql(adapter, _INSERT_SQL, params, write=True)
        return int(params["artifact_seq"])
    except Exception as exc:  # noqa: BLE001 - classified, then escalated
        detail = str(exc)
        if not _is_unique_race(detail):
            raise CaptureError(_explain_ledger_fault(detail)) from exc
        logger.warning(
            "rollback_artifacts: sequence %s raced for project %s - reallocating once",
            params["artifact_seq"],
            project_id,
        )
        params = {**params, "artifact_seq": await _next_sequence(adapter, project_id)}
        try:
            await _run_sql(adapter, _INSERT_SQL, params, write=True)
        except Exception as retry_exc:  # noqa: BLE001 - second loss is a real fault
            raise CaptureError(_explain_ledger_fault(str(retry_exc))) from retry_exc
        return int(params["artifact_seq"])


# ---------------------------------------------------------------------------
# Public surface (the router wiring is written against these names)
# ---------------------------------------------------------------------------


async def capture_snapshot(
    *,
    session_id: str,
    workspace_root: str,
    purpose: str = PURPOSE_PRE_APPLY,
    actor_uid: Optional[str] = None,
    plan_descriptor: Optional[Dict[str, Any]] = None,
    apply_run_id: Optional[str] = None,
    approved_plan_sha256: Optional[str] = None,
    restored_from_id: Optional[str] = None,
    adapter: Optional[Any] = None,
) -> Dict[str, Any]:
    """Freeze one state+code+plan triad and append its ledger row.

    Raises :class:`CaptureError` on any MECHANICAL fault (no adapter, unreadable
    sandbox, transport error, unwritable ledger). A missing prior state or a
    missing plan document is NOT a fault - both are recorded truthfully.
    """
    sid = str(session_id or "").strip()
    if not sid:
        raise CaptureError("capture_snapshot requires a session_id")

    wanted_purpose = str(purpose or "").strip()
    if wanted_purpose not in (PURPOSE_PRE_APPLY, PURPOSE_PRE_RESTORE):
        raise CaptureError(f"unknown purpose {purpose!r} (expected pre_apply or pre_restore)")

    db = adapter if adapter is not None else _current_adapter()
    if db is None:
        raise CaptureError("no database adapter in this process - the artifact ledger cannot be written")

    root = Path(str(workspace_root or ""))
    workspace = root / sid
    if not workspace.is_dir():
        raise CaptureError(f"sandbox '{sid}' is not a directory under {root}")

    # Lazy import: F2.1 owns EVERY coordinate this feature needs (marker name,
    # bucket, prefix, credentials, project namespace). Going through the module
    # keeps the two features from ever disagreeing about where state lives, and
    # keeps this module import-cheap for callers without the storage stack.
    from services import state_backend

    project_id = str(state_backend._resolve_project_id(workspace, sid))
    minio_mode = _minio_mode_enabled()
    marker = _read_marker(workspace)

    state_bytes = _read_state_bytes(workspace=workspace, marker=marker, minio_mode=minio_mode)
    code_files, skipped_large, truncated, omitted = _gather_code(workspace)
    try:
        code_bytes, code_members = _pack_code(code_files)
    except (OSError, tarfile.TarError) as exc:
        raise CaptureError(f"code packing failed for {sid}: {exc}") from exc

    plan_bytes, descriptor_sha = _plan_payload(
        plan_descriptor if isinstance(plan_descriptor, dict) else {}, minio_mode=minio_mode
    )

    # Folder identity: a sortable UTC stamp (lexical order IS chronological) plus
    # eight random hex digits, so two captures inside one second never collide.
    folder = f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{uuid.uuid4().hex[:8]}"
    artifact_id = uuid.uuid4().hex
    created_at = _naive_utc_now()
    created_iso = _gmt_stamp(created_at)

    if minio_mode:
        storage = STORAGE_MINIO
        bucket = state_backend.state_bucket()
        locator = f"{state_backend.key_prefix().strip('/')}/{ROLLBACKS_SUBDIR}/{project_id}/{folder}"
    else:
        storage = STORAGE_FS
        bucket = ""
        # RELATIVE on purpose: the database records a path under the workspace
        # root, never a mount point belonging to whoever ran the capture.
        locator = f"{ROLLBACKS_SUBDIR}/{project_id}/{folder}"

    members: Dict[str, bytes] = {
        MEMBER_CODE: code_bytes,
    }
    member_digests: Dict[str, Dict[str, Any]] = {
        MEMBER_CODE: {"sha256": _sha256(code_bytes), "size_bytes": len(code_bytes)},
    }
    if state_bytes is not None:
        members[MEMBER_STATE] = state_bytes
        member_digests[MEMBER_STATE] = {"sha256": _sha256(state_bytes), "size_bytes": len(state_bytes)}
    if plan_bytes is not None:
        members[MEMBER_PLAN] = plan_bytes
        member_digests[MEMBER_PLAN] = {"sha256": _sha256(plan_bytes), "size_bytes": len(plan_bytes)}

    manifest = {
        "artifact_id": artifact_id,
        "session_id": sid,
        "project_id": project_id,
        "purpose": wanted_purpose,
        "storage": storage,
        "created_at": created_iso,
        "members": member_digests,
        "code": {
            "files": code_members,
            "truncated": truncated,
            "truncated_remaining": omitted,
            "skipped_large": skipped_large,
        },
        "plan_present": plan_bytes is not None,
        "state_present": state_bytes is not None,
    }
    manifest_bytes = json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8")
    # Manifest LAST: presence of the manifest is the completeness signal.
    members[MEMBER_MANIFEST] = manifest_bytes
    member_digests[MEMBER_MANIFEST] = {"sha256": _sha256(manifest_bytes), "size_bytes": len(manifest_bytes)}

    _publish(storage=storage, locator=locator, bucket=bucket, root=root, members=members)

    # Bytes are published FIRST, the sequence allocated after: a ledger fault
    # then orphans objects under _rollbacks/ (undiscoverable, prunable by an
    # operator) instead of leaving a row that POINTS AT NOTHING - a dangling
    # ledger entry would break every restore that trusts it.
    allocated_seq = await _next_sequence(db, project_id)

    params: Dict[str, Any] = {
        "id": artifact_id,
        "project_id": project_id,
        "session_id": sid or None,
        "artifact_seq": allocated_seq,
        "purpose": wanted_purpose,
        "storage": storage,
        "locator": locator,
        "state_bucket": bucket or None,
        "state_sha256": _sha256(state_bytes) if state_bytes is not None else None,
        "state_size_bytes": len(state_bytes) if state_bytes is not None else None,
        "state_present": state_bytes is not None,
        "code_sha256": _sha256(code_bytes),
        "code_size_bytes": len(code_bytes),
        "code_file_count": len(code_members),
        "plan_sha256": _sha256(plan_bytes) if plan_bytes is not None else None,
        "plan_size_bytes": len(plan_bytes) if plan_bytes is not None else None,
        "approved_plan_sha256": str(approved_plan_sha256 or "").strip() or None,
        "apply_run_id": str(apply_run_id or "").strip() or None,
        "actor_uid": str(actor_uid or "").strip() or None,
        "restored_from_id": str(restored_from_id or "").strip() or None,
        # Pruning is somebody ELSE's job (a future retention beat); F7.9 keeps.
        "retained_until": None,
        "created_at": created_at,
    }
    seq = await _persist_row(db, params, project_id)

    logger.info(
        "rollback_artifacts: captured %s triad %s (#%s) for project %s session %s in %s",
        wanted_purpose,
        artifact_id,
        seq,
        project_id,
        sid,
        storage,
    )
    return {
        "artifact_id": artifact_id,
        "project_id": project_id,
        "session_id": sid,
        "artifact_seq": seq,
        "purpose": wanted_purpose,
        "storage": storage,
        "locator": locator,
        "state": {
            "present": state_bytes is not None,
            "sha256": _sha256(state_bytes) if state_bytes is not None else None,
            "size_bytes": len(state_bytes) if state_bytes is not None else None,
        },
        "code": {
            "sha256": _sha256(code_bytes),
            "size_bytes": len(code_bytes),
            "file_count": len(code_members),
            "truncated": truncated,
            "skipped_large": skipped_large,
        },
        "plan": {
            "present": plan_bytes is not None,
            "sha256": _sha256(plan_bytes) if plan_bytes is not None else None,
            "size_bytes": len(plan_bytes) if plan_bytes is not None else None,
            # Recorded even when the document is gone: the approved-plan BINDING
            # ("which approval authorised this apply?") outlives the cache entry.
            "descriptor_sha256": descriptor_sha,
        },
        "approved_plan_sha256": params["approved_plan_sha256"],
        "apply_run_id": params["apply_run_id"],
        "actor_uid": params["actor_uid"],
        "created_at": created_iso,
    }


async def list_artifacts(
    *,
    session_id: Optional[str] = None,
    project_id: Optional[str] = None,
    adapter: Optional[Any] = None,
    limit: int = 50,
) -> List[Dict[str, Any]]:
    """Ledger rows, newest first (both filters combine when both are supplied).

    READS DEGRADE: no adapter or a failing query answers ``[]`` with a warning.
    Showing an empty list is a mild understatement; crashing a proposal screen
    because the ledger is unreachable would be a lie of a different flavour.
    """
    db = adapter if adapter is not None else _current_adapter()
    if db is None:
        logger.warning("rollback_artifacts: listing skipped - no database adapter in this process")
        return []

    clauses: List[str] = []
    params: Dict[str, Any] = {}
    sid = str(session_id or "").strip()
    pid = str(project_id or "").strip()
    if sid:
        clauses.append("session_id = %(session_id)s")
        params["session_id"] = sid
    if pid:
        clauses.append("project_id = %(project_id)s")
        params["project_id"] = pid
    sql = _LIST_SQL
    if clauses:
        sql = f"{_LIST_BASE_SQL} WHERE {' AND '.join(clauses)}{_LIST_TAIL_SQL}"
    try:
        capped = max(int(limit or 50), 1)
    except (TypeError, ValueError):
        capped = 50
    params["limit"] = capped

    try:
        result = await _run_sql(db, sql, params)
    except Exception as exc:  # noqa: BLE001 - reads degrade, they never fabricate
        logger.warning("rollback_artifacts: listing failed: %s", exc)
        return []
    return [_describe_row(row) for row in _rows_of(result)]


async def get_artifact(artifact_id: str, *, adapter: Optional[Any] = None) -> Optional[Dict[str, Any]]:
    """One ledger row by id, or ``None`` (unknown id, no adapter, query fault)."""
    wanted = str(artifact_id or "").strip()
    if not wanted:
        return None
    db = adapter if adapter is not None else _current_adapter()
    if db is None:
        logger.warning("rollback_artifacts: lookup of %s skipped - no database adapter", wanted)
        return None
    try:
        result = await _run_sql(db, _GET_SQL, {"id": wanted})
    except Exception as exc:  # noqa: BLE001 - reads degrade
        logger.warning("rollback_artifacts: lookup of %s failed: %s", wanted, exc)
        return None
    rows = _rows_of(result)
    return _describe_row(rows[0]) if rows else None


async def mark_rolled_back(
    artifact_id: str,
    *,
    actor_uid: Optional[str],
    adapter: Optional[Any] = None,
) -> bool:
    """Stamp a triad as consumed (FIRST restoration wins; repeats are no-ops).

    Returns True when a row was touched. Honest caveat: some drivers hide the
    affected-row count, in which case "no exception" is the best evidence
    available and True is returned - the alternative (raising) would punish a
    successful restore for a limitation of the connection pool.
    """
    wanted = str(artifact_id or "").strip()
    if not wanted:
        return False
    db = adapter if adapter is not None else _current_adapter()
    if db is None:
        logger.warning("rollback_artifacts: cannot mark %s rolled back - no database adapter", wanted)
        return False
    try:
        result = await _run_sql(
            db,
            _MARK_SQL,
            {"now": _naive_utc_now(), "actor": str(actor_uid or "").strip() or None, "id": wanted},
            write=True,
        )
    except Exception as exc:  # noqa: BLE001 - a WRITE never claims success it lacks proof of
        logger.warning("rollback_artifacts: marking %s rolled back failed: %s", wanted, exc)
        return False
    rowcount = getattr(result, "rowcount", None)
    if isinstance(rowcount, int) and not isinstance(rowcount, bool):
        return rowcount > 0
    return True


async def read_member(
    row: Dict[str, Any],
    member: str,
    *,
    workspace_root: str,
) -> Optional[bytes]:
    """Bytes of one member of a triad, or ``None`` when that member is absent.

    Only the four FIXED member names are addressable: arbitrary caller-supplied
    strings would turn a read helper into a path-traversal oracle.
    """
    from services import state_backend

    name = str(member or "")
    if name not in MEMBERS:
        raise ValueError(f"unknown artifact member {member!r} (expected one of {MEMBERS})")

    record = row if isinstance(row, dict) else {}
    storage = str(record.get("storage") or "").strip().lower()
    locator = str(record.get("locator") or "").strip().strip("/")
    if not locator:
        raise ValueError("artifact row carries no locator - nothing to read")

    if storage == STORAGE_MINIO:
        bucket = str(record.get("state_bucket") or "").strip() or state_backend.state_bucket()
        return _fetch_object_or_none(_minio_client(), bucket, f"{locator}/{name}")

    if storage == STORAGE_FS:
        path = Path(str(workspace_root or "")) / locator / name
        try:
            return path.read_bytes()
        except FileNotFoundError:
            return None

    raise ValueError(f"unknown artifact storage mode {record.get('storage')!r}")


def _live_target(row: Dict[str, Any], workspace: Path) -> Tuple[str, str, str]:
    """Where a restore must write: ``("minio", bucket, key)`` or ``("local", "", "")``.

    Marker-first for the same reason capture is: the sandbox knows which bucket
    its last ``tofu init`` targeted, and honouring that beats recomputing a key
    from configuration that may have moved since.
    """
    from services import state_backend

    marker = _read_marker(workspace)
    creds_present = _credentials_present()
    bucket = str(marker.get("bucket") or "").strip()
    key = str(marker.get("key") or "").strip()
    if marker.get("enabled") is True and creds_present and bucket and key:
        return STORAGE_MINIO, bucket, key
    if bool(state_backend.enabled()) and creds_present:
        project_id = str(row.get("project_id") or "").strip()
        sid = str(row.get("session_id") or "").strip()
        return STORAGE_MINIO, state_backend.state_bucket(), state_backend.state_key(project_id, sid)
    return "local", "", ""


def _row_declares_state(row: Dict[str, Any]) -> bool:
    """Does the ledger CLAIM this triad carries state bytes?

    Tolerant on purpose: older/hand-built rows may lack ``state_present``, in
    which case a recorded digest is the only available evidence.
    """
    declared = row.get("state_present")
    digest = str(row.get("state_sha256") or "").strip()
    if declared is None:
        return bool(digest)
    return bool(declared) or bool(digest)


async def restore_state(
    row: Dict[str, Any],
    *,
    workspace_root: str,
    adapter: Optional[Any] = None,
) -> Dict[str, Any]:
    """Push an artifact's state bytes back onto the LIVE target and VERIFY them.

    Verification is mandatory: the target is read straight back and hashed
    against the ledger digest. A mismatch raises rather than reporting success -
    claiming a rollback that did not stick is the one outcome worse than no
    rollback at all.
    """
    record = dict(row or {})
    artifact_id = str(record.get("id") or "").strip()
    # The adapter argument exists for THIN rows: a caller holding only an id can
    # have the row refreshed, because restoring without a digest would be an
    # unverifiable claim dressed up as a rollback.
    if artifact_id and adapter is not None and not str(record.get("state_sha256") or "").strip():
        fresh = await get_artifact(artifact_id, adapter=adapter)
        if fresh:
            record.update(fresh)

    sid = str(record.get("session_id") or "").strip()
    if not sid:
        raise RestoreError("artifact row carries no session_id - the live target cannot be located")
    if not _row_declares_state(record):
        raise RestoreError("artifact carries no state bytes - nothing to restore")

    workspace = Path(str(workspace_root or "")) / sid
    try:
        data = await read_member(record, MEMBER_STATE, workspace_root=str(workspace_root or ""))
    except ValueError as exc:
        raise RestoreError(str(exc)) from exc
    if data is None:
        raise RestoreError("artifact carries no state bytes - nothing to restore")

    target, bucket, key = _live_target(record, workspace)

    if target == STORAGE_MINIO:
        client = _minio_client()
        try:
            client.put_object(
                bucket,
                key,
                io.BytesIO(data),
                length=len(data),
                content_type=_CONTENT_TYPES[MEMBER_STATE],
            )
        except Exception as exc:  # noqa: BLE001 - a refused write is a failed restore
            raise RestoreError(f"state write failed for {bucket}/{key}: {exc}") from exc
        location: Dict[str, Any] = {"target": STORAGE_MINIO, "bucket": bucket, "key": key}
    else:
        destination = workspace / MEMBER_STATE
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
        except OSError as exc:
            raise RestoreError(f"state write failed for {destination}: {exc}") from exc
        location = {"target": "local", "path": str(destination)}

    expected = str(record.get("state_sha256") or "").strip()
    if not expected:
        raise RestoreError("ledger row carries no state_sha256 - refusing an unverified restore")
    try:
        if target == STORAGE_MINIO:
            observed = _fetch_object_or_none(_minio_client(), bucket, key)
        else:
            observed = (workspace / MEMBER_STATE).read_bytes()
    except OSError as exc:
        raise RestoreError(f"post-restore verification could not read the target: {exc}") from exc
    if observed is None:
        raise RestoreError("post-restore verification found no object at the target")
    if _sha256(observed) != expected.lower():
        raise RestoreError(
            f"post-restore digest mismatch for {bucket or workspace / MEMBER_STATE}: "
            f"stored {_sha256(observed)} != ledger {expected}"
        )

    logger.info(
        "rollback_artifacts: restored state of artifact %s to %s (%s bytes verified)",
        artifact_id,
        target,
        len(data),
    )
    return {**location, "sha256_verified": True, "size_bytes": len(data)}


async def restore_code(row: Dict[str, Any], *, workspace_root: str) -> Dict[str, Any]:
    """Replace the sandbox HCL with the artifact's code member (WIPE then EXTRACT).

    The wipe is what makes this a rollback rather than an overlay: leftover
    resources from the bad apply must disappear, or the next plan mixes old and
    new intentions. Extraction is defensive anyway - absolute paths, ``..``
    segments, dot-directories and non-IaC extensions are SKIPPED and REPORTED,
    because a tampered or hand-edited artifact must not be able to plant files
    outside the sandbox.
    """
    record = dict(row or {})
    sid = str(record.get("session_id") or "").strip()
    if not sid:
        raise RestoreError("artifact row carries no session_id - the sandbox cannot be located")

    workspace = Path(str(workspace_root or "")) / sid
    try:
        workspace.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RestoreError(f"sandbox {workspace} could not be prepared: {exc}") from exc

    try:
        tar_bytes = await read_member(record, MEMBER_CODE, workspace_root=str(workspace_root or ""))
    except ValueError as exc:
        raise RestoreError(str(exc)) from exc
    if tar_bytes is None:
        raise RestoreError("artifact carries no code archive - nothing to restore")

    wiped = 0
    skipped: List[str] = []
    for path in sorted(workspace.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(workspace)
        if not _relative_parts(relative) or not _is_code_named(path.name):
            continue
        if relative.as_posix() in _generated_code_names():
            continue  # keep the remote-state wiring alive across a rollback
        try:
            path.unlink()
            wiped += 1
        except OSError as exc:
            logger.warning("rollback_artifacts: could not wipe %s: %s", path, exc)
            skipped.append(relative.as_posix())

    restored: List[str] = []
    try:
        with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:gz") as archive:
            for entry in archive.getmembers():
                name = str(entry.name).replace("\\", "/")
                segments = tuple(PurePosixPath(name).parts)
                if (
                    not entry.isfile()
                    or name.startswith("/")
                    or ".." in segments
                    or any(segment.startswith(".") for segment in segments)
                    or not _is_code_named(name)
                    or name in _generated_code_names()
                ):
                    skipped.append(name)
                    continue
                destination = workspace / name
                try:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    handle = archive.extractfile(entry)
                    if handle is None:
                        skipped.append(name)
                        continue
                    destination.write_bytes(handle.read())
                except (OSError, tarfile.TarError) as exc:
                    logger.warning("rollback_artifacts: could not extract %s: %s", name, exc)
                    skipped.append(name)
                    continue
                restored.append(name)
    except tarfile.TarError as exc:
        raise RestoreError(f"code archive of artifact {record.get('id')} is unreadable: {exc}") from exc

    logger.info(
        "rollback_artifacts: restored code for artifact %s (%s files, %s wiped, %s skipped)",
        record.get("id"),
        len(restored),
        wiped,
        len(skipped),
    )
    return {"restored": restored, "skipped": skipped, "wiped": wiped}
