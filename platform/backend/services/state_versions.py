# SPDX-License-Identifier: MPL-2.0
"""Per-project OpenTofu state version ledger: capture, retain, restore, unlock, export (F2.3).

WHAT this module owns
---------------------
F2.1 (:mod:`services.state_backend`) put every project's authoritative state on
MinIO with BUCKET VERSIONING switched on and native S3 lockfiles
(``use_lockfile = true``, tofu >= 1.10). Versioning alone is an archive nobody
can read: the version ids are opaque, nothing says WHICH apply produced WHICH
blob, nothing prunes them, and a rollback means asking an operator to dig
version ids out of a console.

This module turns that passive history into an OPERABLE one. Five capabilities,
all backed by the ``state_versions`` ledger (migration 028):

1. :meth:`StateVersionsService.capture_snapshot` - copy the LIVE state object to
   a flat, dated, prunable key under ``<prefix>/_versions/<project>/<stamp>-<sid>.tfstate``
   and APPEND one ledger row (sequence number, SHA-256, size, trigger, actor).
   Called after every successful apply, on demand from the API, and automatically
   before every restore.
2. :meth:`StateVersionsService.list_versions` - the queryable ledger, newest
   first, each row flagged with whether its bytes are STILL in storage.
3. :meth:`StateVersionsService.restore_version` - typed-confirm rollback behind
   a server-enforced project-name check, a pre-restore safety net, a lock refusal
   and a post-copy SHA-256 verification.
4. :func:`lock_key_for` / :meth:`StateVersionsService.lock_status` /
   :meth:`StateVersionsService.force_unlock` - OpenTofu NATIVE locks are plain
   S3 objects beside the state key; this module is the only place that knows how
   to find, read and (for admins) delete them.
5. :meth:`StateVersionsService.export_bundle` /
   :meth:`StateVersionsService.run_retention_cleanup` - a DR tar.gz stream and
   the nightly pruner (30 days daily + twelve monthly anchors).

WHY A COPY INSTEAD OF A POINTER AT THE S3 VERSION ID
----------------------------------------------------
A MinIO version id is meaningless outside the bucket that minted it and vanishes
the moment lifecycle rules change. A flat dated key survives policy churn, is
downloadable by an operator with ``mc``/``aws``, and lets retention prune
INDIVIDUAL snapshots (object + row) instead of betting on non-current-version
expiry. Duplication is bounded by the retention policy and by the fact that a
state file is kilobytes, not gigabytes.

HOW SNAPSHOTS FIT THE APPLY FLOW
--------------------------------
:routers.tofu already snapshots the SANDBOX HCL before every stage
(``_capture_snapshot``). This module deliberately does NOT intercept the runner:
it is asynchronous and database/MinIO-bound, so it is only ever reached from the
API layer and from the Celery beat task. The apply hook in :mod:`routers.tofu`
calls :meth:`~StateVersionsService.capture_snapshot` AFTER a successful apply -
best effort, wrapped, logged, never fatal - exactly like the HCL snapshot next
to it. Snapshots must never be the reason an apply fails.

OPTIONAL ENVIRONMENT KNOBS (read at CALL TIME, never cached)
------------------------------------------------------------
===========================================  ========  =================================
Variable                                     Default   Meaning
===========================================  ========  =================================
``STATE_VERSION_RETENTION_DAYS``             ``30``    Daily-window horizon
``STATE_VERSION_RETENTION_MONTHS``           ``12``    Monthly-anchor horizon
===========================================  ========  =================================
Everything else rides F2.1's knobs
(``STATE_BACKEND_ENABLED``, ``STATE_BACKEND_KEY_PREFIX``, MinIO credentials via
:class:`config.storage_config.StorageConfig`). There is NO new switch: when
:func:`services.state_backend.enabled` is False, or the project has no
``project_state_backends`` row, every method here degrades to a no-op (capture
answers ``None``, cleanup finds nothing) and pre-F2.1 stacks behave exactly as
before this module existed. Local-state projects are OUT OF SCOPE by design -
there is no remote object to snapshot.

DEGRADATION IS ALWAYS HONEST
-----------------------------
Reads answer what is provably true (a missing object is reported as
``present_in_storage: false``, never as a phantom version). Mutations never
claim success they cannot prove: a restore verifies the SHA-256 of the bytes it
just wrote and raises rather than reporting victory over a mismatch.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import tarfile
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

# F2.1 owns every coordinate this module needs (bucket, prefix, key layout,
# credentials, adapter plumbing). Referenced THROUGH the module - never copied -
# so the two features can never disagree about where a state file lives, and so
# tests keep swapping one seam (``state_backend._minio_client``) for both.
from services import state_backend

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Days a NON-archive snapshot survives before the cleanup deletes it.
RETENTION_DAILY_DAYS_ENV = "STATE_VERSION_RETENTION_DAYS"

#: Months a PROMOTED monthly anchor survives. Archives are kept at most this
#: long; ``retained_until`` stays NULL for them (the ledger marks, humans prune).
RETENTION_MONTHS_ENV = "STATE_VERSION_RETENTION_MONTHS"

#: Fallback horizons when the environment is silent (the shipped policy).
DEFAULT_RETENTION_DAYS = 30
DEFAULT_RETENTION_MONTHS = 12

#: Object-folder holding durable snapshot copies, BELOW the project namespace:
#: ``<prefix>/_versions/<project>/<stamp>-<sid8>.tfstate``. Underscore-prefixed
#: so a listing of ``<prefix>/<project>/`` never mistakes a snapshot for a live
#: state file (and vice versa).
VERSIONS_SUBDIR = "_versions"

#: Transient DR-export staging folder. Unused by design: bundles STREAM to the
#: client and are never staged (no object, no table, no orphan cleanup). Named
#: here so an operator reading the bucket understands the reserved namespace.
BUNDLES_SUBDIR = "_dr_bundles"

#: Suffix of OpenTofu's NATIVE lockfile object (see :func:`lock_key_for`).
LOCK_SUFFIX = ".tflock"

#: Member names inside a DR bundle.
MANIFEST_FILENAME = "manifest.json"
STATE_MEMBER_FILENAME = "terraform.tfstate"
README_FILENAME = "README.txt"

#: Chunk size the bundle generator yields (small enough to stream, large enough
#: not to drown Starlette in one-byte frames).
BUNDLE_CHUNK_BYTES = 64 * 1024

#: Closed vocabulary of snapshot triggers - mirrored by the CHECK constraint in
#: migration 028. Widening it is a coordinated schema + service change.
TRIGGER_APPLY = "apply"
TRIGGER_MANUAL = "manual"
TRIGGER_PRE_RESTORE = "pre_restore"
TRIGGERS: Tuple[str, ...] = (TRIGGER_APPLY, TRIGGER_MANUAL, TRIGGER_PRE_RESTORE)

# Sentinel error vocabularies. Raised as ``ValueError(code)`` /
# ``RuntimeError(code)`` and translated to HTTP envelopes by routers/state.py -
# the service stays framework-free (unit-testable, reusable from Celery).
ERROR_CONFIRMATION_MISMATCH = "confirmation_mismatch"
ERROR_VERSION_NOT_FOUND = "state_version_not_found"
ERROR_PROJECT_NOT_FOUND = "project_not_found"
ERROR_LOCKED = "state_locked"
ERROR_BACKUP_FAILED = "state_backup_failed"
ERROR_VERIFICATION_FAILED = "restore_verification_failed"
ERROR_STORAGE_UNAVAILABLE = "state_storage_unavailable"

#: Timestamp format of a snapshot object key. Lexical order IS chronological
#: order (UTC, fixed width), which is what makes "newest snapshot" a sort.
STAMP_FORMAT = "%Y%m%dT%H%M%SZ"


# ---------------------------------------------------------------------------
# Configuration (environment, read at CALL TIME - same doctrine as F2.1)
# ---------------------------------------------------------------------------


def _positive_int(raw: Any, fallback: int) -> int:
    """Parse a positive-int knob; anything unusable falls back (never raises)."""
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return fallback
    return value if value > 0 else fallback


def retention_days() -> int:
    """Daily retention horizon in DAYS (``STATE_VERSION_RETENTION_DAYS``)."""
    return _positive_int(os.environ.get(RETENTION_DAILY_DAYS_ENV, ""), DEFAULT_RETENTION_DAYS)


def retention_months() -> int:
    """Monthly-anchor horizon in MONTHS (``STATE_VERSION_RETENTION_MONTHS``)."""
    return _positive_int(
        os.environ.get(RETENTION_MONTHS_ENV, ""), DEFAULT_RETENTION_MONTHS
    )


# ---------------------------------------------------------------------------
# Key derivation (the ONLY places that know how state objects are named)
# ---------------------------------------------------------------------------


def lock_key_for(state_key: str) -> str:
    """Native lockfile object key for one state object: ``<state_key>.tflock``.

    SINGLE DERIVATION POINT. OpenTofu's S3-native locking (``use_lockfile =
    true``, tofu >= 1.10) does not use a DynamoDB lease table - it conditionally
    writes a small JSON object BESIDE the state key.

    PINNED EMPIRICALLY, not guessed: against a real S3 endpoint (moto server)
    with the exact block :func:`services.state_backend.render_backend_tf`
    emits, ``tofu apply`` (OpenTofu 1.12) created

        iacgenie/states/probe-42/sess-abc123.tfstate.tflock

    and released it when the apply finished. The body observed was::

        {"ID": "...", "Operation": "OperationTypeApply", "Info": "",
         "Who": "someone@host", "Version": "1.12.0", "Created": "...Z",
         "Path": "state/iacgenie/states/probe-42/sess-abc123.tfstate"}

    Note ``Info`` is a plain (empty) STRING in modern OpenTofu while older
    lock-info schemas nest ``Who``/``Version`` inside an ``Info`` OBJECT - hence
    the defensive parse in :meth:`StateVersionsService.lock_status`. If a future
    release moves the suffix, THIS function is the only line that changes.
    """
    key = str(state_key or "").strip()
    if not key:
        return ""
    if key.endswith(LOCK_SUFFIX):
        return key
    return key + LOCK_SUFFIX


def _org_folder(org_id: Any) -> str:
    """``org/<id>`` folder for F8.2 tenant partitioning (empty when unnamed).

    Delegates to the CENTRAL builder in :mod:`services.state_backend` so snapshot
    keys and live state keys agree on the shape - two builders disagreeing about
    where a tenant's folders live is how a restore ends up reading another
    tenant's file.
    """
    return state_backend.org_path_segment(org_id)


def version_object_key(
    *,
    prefix: str,
    namespace: str,
    stamp: str,
    sid: str,
    uniquifier: str = "",
    org_id: Any = None,
) -> str:
    """Flat, dated key of one snapshot copy.

    Without an org: ``<prefix>/_versions/<ns>/<stamp>-<sid>.tfstate`` (historic
    shape, byte-identical). With one: the ``org/<org_id>`` folder is inserted
    after ``_versions`` so a tenant's snapshots are enumerable - and purgeable -
    as one prefix.
    """
    root = str(prefix or "").strip("/") or state_backend.DEFAULT_KEY_PREFIX
    ns = state_backend._sanitise_namespace(namespace) or "unknown"
    slug = state_backend._sanitise_namespace(sid)[:8] or uuid.uuid4().hex[:8]
    segments = [root, VERSIONS_SUBDIR]
    org_folder = _org_folder(org_id)
    if org_folder:
        segments.append(org_folder)
    segments.append(ns)
    return "/".join(segments) + f"/{stamp}-{slug}{uniquifier}.tfstate"


def namespace_versions_prefix(prefix: str, namespace: str, org_id: Any = None) -> str:
    """Folder every snapshot of one project lives in (listing/scoping helper).

    ``org_id`` narrows the listing to one tenant's subtree; omitting it keeps the
    historical per-project folder.
    """
    root = str(prefix or "").strip("/") or state_backend.DEFAULT_KEY_PREFIX
    ns = state_backend._sanitise_namespace(namespace) or "unknown"
    segments = [root, VERSIONS_SUBDIR]
    org_folder = _org_folder(org_id)
    if org_folder:
        segments.append(org_folder)
    segments.append(ns)
    return "/".join(segments)


# ---------------------------------------------------------------------------
# Small time helpers (pure - the tests drive them with fixed datetimes)
# ---------------------------------------------------------------------------


def utcnow_naive() -> datetime:
    """Wall-clock UTC as a NAIVE datetime (matches the ``TIMESTAMP`` columns)."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _naive_utc(value: Any) -> Optional[datetime]:
    """Coerce a driver value into a naive UTC datetime (None passthrough)."""
    if value is None or isinstance(value, datetime):
        stamp = value
    else:
        text = str(value or "").strip()
        if not text:
            return None
        try:
            stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if stamp is None:
        return None
    if stamp.tzinfo is not None:
        return stamp.astimezone(timezone.utc).replace(tzinfo=None)
    return stamp


def _shift_months(stamp: datetime, months: int) -> datetime:
    """Subtract whole months, CLAMPING the day (Jan 31 - 1 month = Dec 31)."""
    total = (stamp.year * 12 + (stamp.month - 1)) - abs(int(months))
    year, month = divmod(total, 12)
    month += 1
    day = min(stamp.day, _days_in_month(year, month))
    return stamp.replace(year=year, month=month, day=day)


def _days_in_month(year: int, month: int) -> int:
    """Length of ``month`` in ``year`` (February handled, leap years included)."""
    if month == 12:
        nxt = datetime(year + 1, 1, 1)
    else:
        nxt = datetime(year, month + 1, 1)
    return (nxt - datetime(year, month, 1)).days


def _month_key(stamp: datetime) -> Tuple[int, int]:
    """Calendar-month identity used when picking monthly anchors."""
    return (stamp.year, stamp.month)


def _scalar_int(row: Any) -> int:
    """First scalar of a one-column aggregate row (tolerant of dict cursors)."""
    if row is None:
        return 1
    if isinstance(row, dict):
        value = row.get("coalesce")
        if value is None and len(row) == 1:
            value = next(iter(row.values()))
    else:
        values = tuple(row)
        value = values[0] if values else None
    try:
        return int(value)
    except (TypeError, ValueError):
        return 1


def _iso(value: Any) -> Optional[str]:
    """Serialisable form of a timestamp (ISO-8601, ``Z`` suffixed for UTC)."""
    stamp = _naive_utc(value)
    if stamp is None:
        return None
    return stamp.strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# SQL (raw statements, house style: the adapter owns the schema, routers own HTTP)
# ---------------------------------------------------------------------------

#: Columns of one ledger row, positionally zipped against driver tuples.
ROW_COLUMNS: Tuple[str, ...] = (
    "id",
    "project_id",
    "session_id",
    "version_seq",
    "bucket",
    "object_key",
    "sha256",
    "size_bytes",
    "triggered_by",
    "actor_uid",
    "is_archive",
    "retained_until",
    "created_at",
)

_NEXT_SEQ_SQL = (
    "SELECT COALESCE(MAX(version_seq), 0) + 1 FROM state_versions "
    "WHERE project_id = %(project_id)s"
)

_INSERT_ROW_SQL = (
    "INSERT INTO state_versions "
    "(id, project_id, session_id, version_seq, bucket, object_key, sha256, "
    " size_bytes, triggered_by, actor_uid, is_archive, retained_until, created_at) "
    "VALUES (%(id)s, %(project_id)s, %(session_id)s, %(version_seq)s, %(bucket)s, "
    "%(object_key)s, %(sha256)s, %(size_bytes)s, %(triggered_by)s, %(actor_uid)s, "
    "%(is_archive)s, %(retained_until)s, %(created_at)s)"
)

_LOAD_ROW_SQL = (
    "SELECT id, project_id, session_id, version_seq, bucket, object_key, sha256, "
    "size_bytes, triggered_by, actor_uid, is_archive, retained_until, created_at "
    "FROM state_versions WHERE id = %(id)s AND project_id = %(project_id)s"
)

_LOAD_ANY_ROW_SQL = (
    "SELECT id, project_id, session_id, version_seq, bucket, object_key, sha256, "
    "size_bytes, triggered_by, actor_uid, is_archive, retained_until, created_at "
    "FROM state_versions WHERE id = %(id)s"
)

_LIST_ROWS_SQL = (
    "SELECT id, project_id, session_id, version_seq, bucket, object_key, sha256, "
    "size_bytes, triggered_by, actor_uid, is_archive, retained_until, created_at "
    "FROM state_versions WHERE project_id = %(project_id)s "
    "ORDER BY version_seq DESC LIMIT %(limit)s"
)

#: Cleanup scan. The PARTIAL index ``idx_state_versions_pruned`` exists precisely
#: for this predicate: archives carry ``retained_until IS NULL`` forever and must
#: never enter the scan.
_SCAN_EXPIRING_SQL = (
    "SELECT id, project_id, session_id, version_seq, bucket, object_key, sha256, "
    "size_bytes, triggered_by, actor_uid, is_archive, retained_until, created_at "
    "FROM state_versions WHERE retained_until IS NOT NULL "
    "ORDER BY project_id, created_at"
)

#: Already-promoted anchors, so a month is anchored ONCE even across nightly runs.
_SCAN_ARCHIVES_SQL = (
    "SELECT id, project_id, session_id, version_seq, bucket, object_key, sha256, "
    "size_bytes, triggered_by, actor_uid, is_archive, retained_until, created_at "
    "FROM state_versions WHERE is_archive = TRUE"
)

_PROJECT_NAME_SQL = "SELECT name FROM projects WHERE id = %(project_id)s"

_DELETE_ROW_SQL = "DELETE FROM state_versions WHERE id = %(id)s"

_PROMOTE_ROW_SQL = (
    "UPDATE state_versions SET is_archive = TRUE, retained_until = NULL "
    "WHERE id = %(id)s"
)


def _row_dict(row: Any) -> Dict[str, Any]:
    """Normalise a driver row (mapping OR sequence) into a plain dict."""
    return state_backend._row_to_dict(row, ROW_COLUMNS)


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class StateVersionsService:
    """Capture / list / restore / lock / export / prune one project's state history.

    Asynchronous and database + MinIO bound: reachable from the API layer and
    from the Celery beat task ONLY. Two exceptions are synchronous ON PURPOSE -
    :meth:`lock_status` and :meth:`force_unlock` are pure-MinIO mechanics that
    must stay callable from anywhere (including a test with no database), and
    routers wrap them in :func:`asyncio.to_thread`.
    """

    # -- capture ------------------------------------------------------------

    async def capture_snapshot(
        self,
        *,
        project_id: str,
        session_id: Optional[str],
        triggered_by: str,
        actor_uid: Optional[str] = None,
        live_key: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """Copy the LIVE state object to a versioned key and append a ledger row.

        Args:
            project_id: Owning project (also the object namespace).
            session_id: Sandbox that produced the state; ``None`` for manual
                captures, in which case the newest live object wins.
            triggered_by: One of :data:`TRIGGERS`.
            actor_uid: Authenticated principal, ``None`` for automated applies.
            live_key: OPTIONAL explicit source object (a restore knows exactly
                which key it is rolling forward from; skipping the discovery
                listing removes any chance of snapshotting the WRONG state).

        Returns the ledger row, or ``None`` when there is nothing to snapshot.

        NEVER RAISES. A snapshot is insurance, not a precondition: any fault -
        backend disabled, no ``project_state_backends`` row, unreachable MinIO,
        lost sequence-number race - is logged and answered with ``None``. This
        mirrors :func:`routers.tofu._capture_snapshot`, whose whole contract is
        that a failed snapshot cannot break the run that asked for it.
        """
        try:
            trigger = str(triggered_by or "").strip()
            if trigger not in TRIGGERS:
                logger.warning(
                    "state versions: refusing unknown trigger %r for project %s",
                    triggered_by,
                    project_id,
                )
                return None
            pid = str(project_id or "").strip()
            if not pid:
                return None
            if not state_backend.enabled():
                logger.debug(
                    "state versions: remote state disabled - no snapshot for %s", pid
                )
                return None

            backend = await state_backend.state_backend_service.get_project_setting(pid)
            if not backend or not backend.get("enabled"):
                # Local-state project: there is no remote object to copy. Honest
                # no-op rather than a fabricated row (disclosed in the docstring).
                logger.debug(
                    "state versions: project %s has no remote state backend", pid
                )
                return None

            bucket = str(backend.get("bucket") or state_backend.state_bucket())
            prefix = str(backend.get("key_prefix") or state_backend.key_prefix())
            namespace = state_backend._sanitise_namespace(pid) or pid
            sid = str(session_id or "").strip()

            source = str(live_key or "").strip() or await self._discover_live_key(
                bucket=bucket, prefix=prefix, namespace=namespace, session_id=sid
            )
            if not source:
                logger.info(
                    "state versions: no live state object under %s/%s - nothing to snapshot",
                    prefix,
                    namespace,
                )
                return None

            client = state_backend._minio_client()
            response = client.get_object(bucket, source)
            try:
                payload = response.read()
            finally:
                close = getattr(response, "close", None)
                if callable(close):
                    close()
            digest = hashlib.sha256(payload).hexdigest()

            stamp = utcnow_naive().strftime(STAMP_FORMAT)
            target = version_object_key(
                prefix=prefix, namespace=namespace, stamp=stamp, sid=sid or "manual"
            )
            if self._object_exists(client, bucket, target):
                # Two captures inside one second for one session would collide;
                # the sequence number stays dense, so widen the key instead.
                target = version_object_key(
                    prefix=prefix,
                    namespace=namespace,
                    stamp=stamp,
                    sid=sid or "manual",
                    uniquifier="-" + uuid.uuid4().hex[:6],
                )
            client.put_object(
                bucket,
                target,
                io.BytesIO(payload),
                length=len(payload),
                content_type="application/octet-stream",
            )

            created = utcnow_naive()
            row = await self._insert_row(
                {
                    "id": str(uuid.uuid4()),
                    "project_id": pid,
                    "session_id": sid or None,
                    "version_seq": 0,  # replaced by the allocation below
                    "bucket": bucket,
                    "object_key": target,
                    "sha256": digest,
                    "size_bytes": len(payload),
                    "triggered_by": trigger,
                    "actor_uid": str(actor_uid or "").strip() or None,
                    "is_archive": False,
                    "retained_until": created + timedelta(days=retention_days()),
                    "created_at": created,
                }
            )
            if row is None:
                return None
            logger.info(
                "state versions: captured %s #%s (%s bytes, sha256=%s..) for project %s",
                target,
                row.get("version_seq"),
                len(payload),
                digest[:12],
                pid,
            )
            return row
        except Exception as exc:  # noqa: BLE001 - snapshots never break a caller
            logger.warning(
                "state versions: snapshot capture failed for project %s (non-fatal): %s",
                project_id,
                exc,
            )
            return None

    async def _discover_live_key(
        self, *, bucket: str, prefix: str, namespace: str, session_id: str
    ) -> str:
        """Locate the object holding this project's CURRENT state (``""`` if none).

        The canonical key (``state_backend.state_key``) is tried first because
        that is what the runner hook told tofu to write. When it misses - the
        session id differed, the sandbox was recycled, the state was restored
        from a snapshot - the namespace prefix is listed and the NEWEST
        ``.tfstate`` wins. Snapshot copies are filtered out explicitly: they live
        below ``_versions/`` and must never masquerade as the live state.
        """
        client = state_backend._minio_client()
        if session_id:
            canonical = state_backend.state_key(namespace, session_id, prefix)
            if self._object_exists(client, bucket, canonical):
                return canonical
        marker = f"/{VERSIONS_SUBDIR}/"
        newest_key = ""
        newest_seen: Optional[datetime] = None
        try:
            for obj in client.list_objects(
                bucket, prefix=f"{prefix.strip('/')}/{namespace}/", recursive=True
            ):
                name = str(getattr(obj, "object_name", "") or "")
                if not name.endswith(".tfstate") or marker in f"/{name}":
                    continue
                seen = _naive_utc(getattr(obj, "last_modified", None))
                if newest_seen is not None and seen is not None and seen <= newest_seen:
                    continue
                newest_key, newest_seen = name, seen
        except Exception as exc:  # noqa: BLE001 - a listing fault is a miss, not a crash
            logger.warning(
                "state versions: cannot list %s/%s in %s: %s", bucket, prefix, namespace, exc
            )
            return ""
        return newest_key

    async def _insert_row(self, values: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Allocate the next per-project sequence and INSERT, retrying once.

        ``MAX(version_seq) + 1`` races when two processes snapshot one project
        simultaneously; the loser trips ``uq_state_versions_seq`` and tries
        again with a freshly allocated number. Losing twice is rare enough to be
        worth reporting rather than looping on.
        """
        adapter = state_backend._adapter()
        if adapter is None:
            logger.warning(
                "state versions: no database adapter - snapshot %s not recorded",
                values.get("object_key"),
            )
            return None
        for attempt in (1, 2):
            try:
                allocated = await state_backend._query(
                    adapter, _NEXT_SEQ_SQL, {"project_id": values["project_id"]}
                )
                rows = state_backend._rows_of(allocated)
                seq = _scalar_int(rows[0]) if rows else 1
                candidate = dict(values)
                candidate["version_seq"] = seq
                await state_backend._query(
                    adapter, _INSERT_ROW_SQL, candidate, write=True
                )
                return self._view(candidate)
            except Exception as exc:  # noqa: BLE001 - unique violation => retry once
                if attempt == 2:
                    logger.warning(
                        "state versions: cannot record snapshot for project %s: %s",
                        values.get("project_id"),
                        exc,
                    )
                    return None
                logger.info(
                    "state versions: sequence race for project %s - retrying once",
                    values.get("project_id"),
                )
        return None

    # -- listing ------------------------------------------------------------

    async def list_versions(
        self,
        project_id: str,
        *,
        include_expired: bool = False,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Ledger rows newest-first, each flagged with live-storage presence.

        ``present_in_storage`` costs one HEAD per row and is the difference
        between a ledger that lies and one that helps: after a retention run a
        pruned row must visibly say so instead of promising a rollback that
        cannot happen. A HEAD that ERRORS is treated as absent (conservative).
        """
        pid = str(project_id or "").strip()
        adapter = state_backend._adapter()
        if not pid or adapter is None:
            return []
        capped = max(1, min(int(limit or 100), 1000))
        try:
            result = await state_backend._query(
                adapter, _LIST_ROWS_SQL, {"project_id": pid, "limit": capped}
            )
        except Exception as exc:  # noqa: BLE001 - a missing table is survivable
            logger.warning("state versions: cannot list versions for %s: %s", pid, exc)
            return []
        rows = [_row_dict(row) for row in state_backend._rows_of(result)]
        if not include_expired:
            now = utcnow_naive()
            rows = [
                row
                for row in rows
                if row.get("retained_until") is None
                or (_naive_utc(row.get("retained_until")) or now) > now
            ]
        client = state_backend._minio_client()
        views: List[Dict[str, Any]] = []
        for row in rows:
            view = self.public_view(row) or {}
            # Presence is probed with the STORED bucket (a row freezes the
            # coordinates it was written to; the service default may have moved).
            view["present_in_storage"] = self._object_exists(
                client, str(row.get("bucket") or ""), str(row.get("object_key") or "")
            )
            views.append(view)
        return views

    # -- restore ------------------------------------------------------------

    async def restore_version(
        self,
        *,
        project_id: str,
        version_id: str,
        confirm_project_name: str,
        actor_uid: str,
    ) -> Dict[str, Any]:
        """Roll the live state back to one ledger row (typed confirmation).

        ORDER OF OPERATIONS IS THE SAFETY DESIGN:

        1. the caller must type the project's EXACT name (case sensitive, no
           trimming sympathy) or nothing happens - this is the load-bearing
           property, enforced HERE because a browser prompt can be scripted away
           and a server check cannot;
        2. the version row must belong to THIS project (a foreign id is a 404,
           never a cross-project read);
        3. the snapshot bytes must still exist (a pruned version fails loudly
           instead of restoring an empty object);
        4. a ``pre_restore`` backup is captured BEFORE anything is overwritten -
           a rollback must itself be reversible, and the backup doubles as the
           forensic record of what the live state looked like at that moment
           (even when step 5 then refuses the restore);
        5. a held native lock refuses the restore: racing a live apply is how
           state corruption actually happens;
        6. the copy is server-side (``copy_object``, no download/upload round
           trip) and VERIFIED: the live object is re-hashed and compared against
           the ledger's ``sha256``. A mismatch raises rather than pretending.

        Raises ``ValueError``/``RuntimeError`` carrying one of the
        ``ERROR_*`` codes; :mod:`routers.state` maps them onto HTTP envelopes.
        """
        pid = str(project_id or "").strip()
        vid = str(version_id or "").strip()
        adapter = state_backend._adapter()
        if adapter is None:
            raise RuntimeError(ERROR_STORAGE_UNAVAILABLE)

        name = await self._project_name(adapter, pid)
        if name is None:
            raise ValueError(ERROR_PROJECT_NOT_FOUND)
        typed = str(confirm_project_name or "")
        # EXACT equality on purpose: stripping or lower-casing would let a typo
        # ("Prod-A" for "prod-a") sail through the one gate protecting the data.
        if typed != name:
            raise ValueError(ERROR_CONFIRMATION_MISMATCH)

        row = await self._load_row(adapter, pid, vid)
        if row is None:
            raise ValueError(ERROR_VERSION_NOT_FOUND)

        backend = await state_backend.state_backend_service.get_project_setting(pid)
        if not backend or not backend.get("enabled"):
            raise ValueError(ERROR_VERSION_NOT_FOUND)
        bucket = str(backend.get("bucket") or state_backend.state_bucket())
        prefix = str(backend.get("key_prefix") or state_backend.key_prefix())
        namespace = state_backend._sanitise_namespace(pid) or pid
        sid = str(row.get("session_id") or "").strip()

        client = state_backend._minio_client()
        source_key = str(row.get("object_key") or "")
        if not source_key or not self._object_exists(client, bucket, source_key):
            raise ValueError(ERROR_VERSION_NOT_FOUND)

        if sid:
            # The version remembers which sandbox produced it, so the canonical
            # key is the honest target - no listing, no ambiguity.
            live_key = state_backend.state_key(namespace, sid, prefix)
        else:
            live_key = await self._discover_live_key(
                bucket=bucket, prefix=prefix, namespace=namespace, session_id=""
            )
        if not live_key:
            # Restoring onto a namespace with no live object is legitimate (a
            # brand-new project taking its first state), so the copy creates it.
            live_key = state_backend.state_key(namespace, sid or "restored", prefix)

        backup = await self.capture_snapshot(
            project_id=pid,
            session_id=row.get("session_id"),
            triggered_by=TRIGGER_PRE_RESTORE,
            actor_uid=actor_uid,
            live_key=live_key if self._object_exists(client, bucket, live_key) else None,
        )

        lock = self.lock_status(pid, live_key=live_key, bucket=bucket)
        if lock.get("locked"):
            raise ValueError(ERROR_LOCKED)

        source_bucket = str(row.get("bucket") or bucket)
        client.copy_object(source_bucket, source_key, bucket, live_key)

        written = self._fetch_digest(client, bucket, live_key)
        expected = str(row.get("sha256") or "").strip().lower()
        if not expected or written != expected:
            raise RuntimeError(ERROR_VERIFICATION_FAILED)

        result = {
            "restored": True,
            "restored_version": self.public_view(row),
            "backup_version": self.public_view(backup) if backup else None,
            "sha256": expected,
            "live_key": live_key,
        }
        self._audit("state_version_restored", {"project_id": pid, **result})
        logger.info(
            "state versions: project %s rolled back to version %s (sha256=%s..)",
            pid,
            row.get("version_seq"),
            expected[:12],
        )
        return result

    async def _project_name(self, adapter: Any, project_id: str) -> Optional[str]:
        """Project name for the typed confirmation (``None`` when unknown)."""
        try:
            result = await state_backend._query(adapter, _PROJECT_NAME_SQL, {"project_id": project_id})
        except Exception as exc:  # noqa: BLE001 - an unreadable project is unknown
            logger.warning("state versions: cannot read project %s: %s", project_id, exc)
            return None
        rows = state_backend._rows_of(result)
        if not rows:
            return None
        first = rows[0]
        value = first.get("name") if isinstance(first, dict) else tuple(first)[0]
        return None if value is None else str(value)

    async def _load_row(self, adapter: Any, project_id: str, version_id: str) -> Optional[Dict[str, Any]]:
        """One ledger row, SCOPED to the project (cross-project reads are 404s)."""
        try:
            result = await state_backend._query(
                adapter, _LOAD_ROW_SQL, {"project_id": project_id, "id": version_id}
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("state versions: cannot load version %s: %s", version_id, exc)
            return None
        rows = state_backend._rows_of(result)
        if not rows:
            return None
        return _row_dict(rows[0])

    # -- locks --------------------------------------------------------------

    def lock_status(
        self,
        project_id: str,
        *,
        live_key: Optional[str] = None,
        bucket: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Is this project's state currently locked, and by whom? SYNCHRONOUS.

        Pure MinIO: no database, no cache, nothing that could make it awkward to
        call from a health probe or a unit test. The lock IS an object (see
        :func:`lock_key_for`), so the question is answered by looking.

        With ``live_key`` given the lock object is stat-ed directly; otherwise
        the project namespace is LISTED and any ``*.tflock`` beside a live state
        counts - which also covers "some other session holds it" without knowing
        that session's id in advance.

        The body is parsed DEFENSIVELY: modern OpenTofu writes
        ``{"ID","Operation","Who","Version","Created","Path","Info":""}`` while
        older lock-info schemas nest ``Who``/``Version`` inside an ``Info``
        object. Unknown shapes degrade to ``holder: None`` with ``raw`` intact -
        an operator can always read the truth, and a parser bug can never hide a
        lock.
        """
        pid = str(project_id or "").strip()
        target_bucket = str(bucket or state_backend.state_bucket())
        empty: Dict[str, Any] = {
            "locked": False,
            "lock_key": None,
            "holder": None,
            "raw": None,
            "last_modified": None,
            "bucket": target_bucket,
            "project_id": pid,
        }
        if not pid:
            return empty
        client = state_backend._minio_client()
        prefix = state_backend.key_prefix()
        namespace = state_backend._sanitise_namespace(pid) or pid

        explicit = str(live_key or "").strip()
        if explicit:
            lock_key = lock_key_for(explicit)
            last_modified = self._stat_last_modified(client, target_bucket, lock_key)
        else:
            lock_key, last_modified = self._find_lock_key(
                client, target_bucket, prefix, namespace
            )
        if not lock_key:
            return empty

        try:
            response = client.get_object(target_bucket, lock_key)
            try:
                raw = response.read().decode("utf-8", errors="replace")
            finally:
                close = getattr(response, "close", None)
                if callable(close):
                    close()
        except Exception as exc:  # noqa: BLE001 - raced deletion / vanished lock
            logger.debug(
                "state versions: lock %s unreadable in %s: %s", lock_key, target_bucket, exc
            )
            # The object was listed microseconds ago and is gone now: the holder
            # finished. Reporting "locked" on a corpse would freeze every restore.
            return empty
        return {
            "locked": True,
            "lock_key": lock_key,
            "holder": _parse_holder(raw),
            "raw": raw,
            "last_modified": last_modified,
            "bucket": target_bucket,
            "project_id": pid,
        }

    def _find_lock_key(
        self, client: Any, bucket: str, prefix: str, namespace: str
    ) -> Tuple[str, Optional[datetime]]:
        """Newest ``*.tflock`` beside the live state of one project.

        Returns ``(key, last_modified)`` - ``("", None)`` when nothing is locked.
        Snapshot copies are excluded explicitly: a versioned object never carries
        a lock, and counting one would report a permanent phantom lock.
        """
        try:
            newest = ""
            newest_seen: Optional[datetime] = None
            for obj in client.list_objects(
                bucket, prefix=f"{prefix.strip('/')}/{namespace}/", recursive=True
            ):
                name = str(getattr(obj, "object_name", "") or "")
                if not name.endswith(LOCK_SUFFIX):
                    continue
                if f"/{VERSIONS_SUBDIR}/" in f"/{name}":
                    continue
                seen = _naive_utc(getattr(obj, "last_modified", None))
                if newest_seen is not None and seen is not None and seen <= newest_seen:
                    continue
                newest, newest_seen = name, seen
            return newest, newest_seen
        except Exception as exc:  # noqa: BLE001 - unknowable lock state is "free"
            logger.warning(
                "state versions: cannot inspect locks under %s/%s: %s", bucket, namespace, exc
            )
            return "", None

    @staticmethod
    def _stat_last_modified(client: Any, bucket: str, key: str) -> Optional[datetime]:
        """Last-modified of one object (``None`` when it cannot be determined)."""
        try:
            stat = client.stat_object(bucket, key)
        except Exception:  # noqa: BLE001 - a missing lock simply has no timestamp
            return None
        return _naive_utc(getattr(stat, "last_modified", None))

    def force_unlock(
        self, project_id: str, *, admin_uid: str, reason: str
    ) -> Dict[str, Any]:
        """Delete the lock object. MECHANICS ONLY - policy and audit live upstream.

        Idempotent BY CONTRACT: unlocking a project that is not locked is a
        successful no-op (``unlocked: False``), because the operator's goal
        ("let me proceed") is satisfied either way and a 404 here would train
        people to ignore the endpoint. Authorization (admin) and the audit trail
        are the router's job - the house split every mutating endpoint in this
        repo follows.
        """
        del admin_uid, reason  # carried by the router's audit entry, not by the delete
        pid = str(project_id or "").strip()
        if not pid:
            raise ValueError(ERROR_PROJECT_NOT_FOUND)
        status = self.lock_status(pid)
        if not status.get("locked"):
            return {
                "unlocked": False,
                "removed_key": None,
                "previous_holder": None,
                "bucket": status.get("bucket"),
                "project_id": pid,
            }
        lock_key = str(status.get("lock_key") or "")
        client = state_backend._minio_client()
        try:
            client.remove_object(str(status.get("bucket") or state_backend.state_bucket()), lock_key)
        except Exception as exc:  # noqa: BLE001 - a wedged lock deserves a loud failure
            raise RuntimeError(ERROR_STORAGE_UNAVAILABLE) from exc
        logger.warning(
            "state versions: FORCE-UNLOCK removed lock %s for project %s", lock_key, pid
        )
        return {
            "unlocked": True,
            "removed_key": lock_key,
            "previous_holder": status.get("holder"),
            "bucket": status.get("bucket"),
            "project_id": pid,
        }

    # -- DR export ----------------------------------------------------------

    async def export_bundle(
        self, project_id: str, version_id: str
    ) -> Tuple[Iterator[bytes], str, Dict[str, Any]]:
        """Build a disaster-recovery ``tar.gz`` for one version. STREAMED.

        Members:

        * ``manifest.json`` - provenance (project, sequence, sha256, sizes,
          trigger, exporter, export time) plus the BACKEND COORDINATES without
          credentials, so a stranger handed this tarball knows exactly which S3
          slot the state belonged to;
        * ``terraform.tfstate`` - the version's bytes;
        * ``README.txt`` - how to put it back (``mc``/``aws`` copy-back and the
          ``tofu init -reconfigure`` note).

        No staging object and no bundle table: the tarball is assembled in
        memory (state files are kilobytes) and yielded straight to the client,
        so a failed download leaves nothing behind to GC.
        """
        pid = str(project_id or "").strip()
        vid = str(version_id or "").strip()
        adapter = state_backend._adapter()
        if adapter is None:
            raise RuntimeError(ERROR_STORAGE_UNAVAILABLE)
        row = await self._load_row(adapter, pid, vid)
        if row is None:
            raise ValueError(ERROR_VERSION_NOT_FOUND)

        backend = await state_backend.state_backend_service.get_project_setting(pid)
        bucket = str(row.get("bucket") or (backend or {}).get("bucket") or state_backend.state_bucket())
        client = state_backend._minio_client()
        source_key = str(row.get("object_key") or "")
        if not source_key or not self._object_exists(client, bucket, source_key):
            raise ValueError(ERROR_VERSION_NOT_FOUND)
        response = client.get_object(bucket, source_key)
        try:
            payload = response.read()
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                close()

        exported_at = utcnow_naive()
        manifest = {
            "project_id": pid,
            "version_seq": row.get("version_seq"),
            "version_id": vid,
            "sha256": str(row.get("sha256") or ""),
            "size_bytes": int(row.get("size_bytes") or len(payload)),
            "created_at": _iso(row.get("created_at")),
            "triggered_by": row.get("triggered_by"),
            "actor_uid": row.get("actor_uid"),
            "exported_at": _iso(exported_at),
            "backend": {
                "bucket": bucket,
                "key": state_backend.state_key(
                    state_backend._sanitise_namespace(pid) or pid,
                    str(row.get("session_id") or ""),
                    (backend or {}).get("key_prefix"),
                ),
                "endpoint": state_backend.child_endpoint(),
                "region": state_backend.state_region(),
                "lock_mode": state_backend.LOCK_MODE,
            },
        }
        readme = _bundle_readme(manifest)
        blob = _tar_gz(
            [(MANIFEST_FILENAME, json.dumps(manifest, indent=2, sort_keys=True).encode()),
             (STATE_MEMBER_FILENAME, payload),
             (README_FILENAME, readme.encode())]
        )
        blob.seek(0)
        filename = _bundle_filename(pid, row, exported_at)
        return _chunk_reader(blob), filename, manifest

    # -- retention ----------------------------------------------------------

    async def run_retention_cleanup(self, *, now: Optional[datetime] = None) -> Dict[str, Any]:
        """Nightly pruning: 30 days daily + twelve monthly anchors. THE BEAT BODY.

        Policy, evaluated against each row's ``created_at``:

        * younger than :func:`retention_days` - KEEP untouched;
        * older than :func:`retention_months` - DELETE (row + object);
        * in between - the EARLIEST survivor of each calendar month per project
          becomes the monthly ANCHOR (``is_archive = TRUE``,
          ``retained_until = NULL``), every other row of that month is DELETED.

        Already-promoted anchors are consulted too, so a month is anchored ONCE
        across nightly runs instead of gaining a fresh anchor every night.

        Object deletion is BEST EFFORT and the ledger row is deleted REGARDLESS:
        the ledger drives pruning, storage converges eventually. Counting a
        stubborn object as a failed prune would leave a row alive forever
        pointing at bytes that are already gone.

        Returns ``{"deleted": n, "archived": m, "errors": k}``.
        """
        summary = {"deleted": 0, "archived": 0, "errors": 0}
        adapter = state_backend._adapter()
        if adapter is None:
            logger.info("state versions: retention cleanup skipped - no database adapter")
            return summary
        moments = _naive_utc(now) or utcnow_naive()
        days = retention_days()
        months = retention_months()
        daily_cut = moments - timedelta(days=days)
        monthly_cut = _shift_months(moments, months)

        try:
            result = await state_backend._query(adapter, _SCAN_EXPIRING_SQL, {})
            candidates = [_row_dict(row) for row in state_backend._rows_of(result)]
            archived_rows = await self._existing_archives(adapter)
        except Exception as exc:  # noqa: BLE001 - a missing table is survivable
            logger.warning("state versions: retention scan failed: %s", exc)
            return summary
        if not candidates:
            return summary

        anchored_months = {
            _month_key(created)
            for created in (_naive_utc(row.get("created_at")) for row in archived_rows)
            if created is not None
        }

        # One honest classification pass: every candidate lands in exactly one
        # bucket, so a row can never be both anchored and deleted by accident.
        doomed: List[Dict[str, Any]] = []
        aged: List[Dict[str, Any]] = []
        for row in candidates:
            if row.get("is_archive"):
                # An anchor is EXEMPT by definition. Promotion clears
                # ``retained_until``, but a row edited by hand (or written by an
                # older build) could still carry a stale horizon - pruning it
                # would silently erase the one copy the policy promises to keep.
                continue
            created = _naive_utc(row.get("created_at"))
            if created is None:
                # Undated rows cannot be aged honestly; deleting them would be a
                # guess, and guessing with destructive intent is never allowed.
                logger.warning(
                    "state versions: row %s has no created_at - left untouched", row.get("id")
                )
                continue
            if created > daily_cut:
                continue  # inside the daily window: kept, not even examined further
            if created <= monthly_cut:
                doomed.append(row)  # past the monthly horizon: prune
                continue
            aged.append(row)

        # Monthly anchoring: the EARLIEST survivor of each calendar month per
        # project wins; a month that already carries an anchor (from an earlier
        # nightly run) contributes no new anchor, so its survivors are pruned.
        groups: Dict[Tuple[str, Tuple[int, int]], List[Dict[str, Any]]] = {}
        for row in aged:
            # Dated by construction (the pass above skipped undated rows); the
            # fallback keeps the ranking total without an assert that `-O` eats.
            created = _naive_utc(row.get("created_at")) or moments
            groups.setdefault(
                (str(row.get("project_id") or ""), _month_key(created)), []
            ).append(row)

        anchors: List[Dict[str, Any]] = []
        for (project, month), members in groups.items():
            if month in anchored_months:
                doomed.extend(members)
                continue
            ranked = sorted(
                members,
                key=lambda row: (
                    _naive_utc(row.get("created_at")) or moments,
                    int(row.get("version_seq") or 0),
                    str(row.get("id") or ""),
                ),
            )
            anchors.append(ranked[0])
            doomed.extend(ranked[1:])

        for row in anchors:
            try:
                await state_backend._query(
                    adapter, _PROMOTE_ROW_SQL, {"id": row["id"]}, write=True
                )
                summary["archived"] += 1
            except Exception as exc:  # noqa: BLE001 - one bad row must not stall the run
                logger.warning("state versions: cannot archive %s: %s", row.get("id"), exc)
                summary["errors"] += 1

        for row in doomed:
            await self._drop(adapter, row, summary)

        logger.info(
            "state versions: retention cleanup deleted=%s archived=%s errors=%s",
            summary["deleted"],
            summary["archived"],
            summary["errors"],
        )
        return summary

    async def _existing_archives(self, adapter: Any) -> List[Dict[str, Any]]:
        """Already-promoted anchors (consulted so a month anchors only once)."""
        try:
            result = await state_backend._query(adapter, _SCAN_ARCHIVES_SQL, {})
        except Exception as exc:  # noqa: BLE001
            logger.warning("state versions: cannot read existing archives: %s", exc)
            return []
        return [_row_dict(row) for row in state_backend._rows_of(result)]

    async def _drop(
        self, adapter: Any, row: Dict[str, Any], summary: Dict[str, int]
    ) -> bool:
        """Delete one pruned snapshot: object first (best effort), then the row."""
        client = state_backend._minio_client()
        bucket = str(row.get("bucket") or "")
        key = str(row.get("object_key") or "")
        if bucket and key:
            try:
                client.remove_object(bucket, key)
            except Exception as exc:  # noqa: BLE001 - storage lags the ledger on purpose
                logger.warning(
                    "state versions: cannot delete object %s in %s (row still pruned): %s",
                    key,
                    bucket,
                    exc,
                )
                summary["errors"] += 1
        try:
            await state_backend._query(adapter, _DELETE_ROW_SQL, {"id": row["id"]}, write=True)
        except Exception as exc:  # noqa: BLE001
            logger.warning("state versions: cannot delete ledger row %s: %s", row.get("id"), exc)
            summary["errors"] += 1
            return False
        summary["deleted"] += 1
        return True

    # -- shared helpers -----------------------------------------------------

    @staticmethod
    def _object_exists(client: Any, bucket: str, key: str) -> bool:
        """HEAD-based existence probe (False on ANY fault - conservative)."""
        if not bucket or not key:
            return False
        try:
            client.head_object(bucket, key)
            return True
        except Exception:  # noqa: BLE001 - absence and outage look alike to a UI
            return False

    @staticmethod
    def _fetch_digest(client: Any, bucket: str, key: str) -> str:
        """SHA-256 of the object currently stored under ``key`` (``""`` on fault)."""
        try:
            response = client.get_object(bucket, key)
            try:
                return hashlib.sha256(response.read()).hexdigest()
            finally:
                close = getattr(response, "close", None)
                if callable(close):
                    close()
        except Exception:  # noqa: BLE001 - the caller treats "" as a mismatch
            return ""

    @staticmethod
    def _view(row: Dict[str, Any]) -> Dict[str, Any]:
        """Internal row shape (every persisted column, timestamps untouched)."""
        view = dict(row)
        view["is_archive"] = bool(view.get("is_archive"))
        return view

    @staticmethod
    def public_view(row: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """Wire shape of one ledger row (what the API/UI consumes)."""
        if not row:
            return None
        return {
            "id": str(row.get("id") or ""),
            "version_seq": row.get("version_seq"),
            "created_at": _iso(row.get("created_at")),
            "triggered_by": str(row.get("triggered_by") or ""),
            "actor_uid": row.get("actor_uid"),
            "is_archive": bool(row.get("is_archive")),
            "retained_until": _iso(row.get("retained_until")),
            "size_bytes": int(row.get("size_bytes") or 0),
            "sha256": str(row.get("sha256") or ""),
            "object_key": str(row.get("object_key") or ""),
        }

    @staticmethod
    def _audit(event: str, details: Dict[str, Any]) -> None:
        """Best-effort audit trail; a missing observability stack is not fatal."""
        try:
            from observability.audit_logger import AuditLogger

            AuditLogger().log_event(event, details)
        except Exception as exc:  # noqa: BLE001 - auditing must never break a restore
            logger.warning("state versions: audit event %s failed: %s", event, exc)


def _parse_holder(raw: str) -> Optional[Dict[str, Any]]:
    """Defensive parse of an OpenTofu lockfile body.

    Handles BOTH generations of the schema: modern OpenTofu hoists ``Who`` /
    ``Version`` / ``Created`` to the top level and leaves ``Info`` as an empty
    string, older lock-info payloads nest them inside an ``Info`` OBJECT.
    Anything unparsable yields ``None`` - the raw text is always returned
    alongside, so no information is ever lost to a parser assumption.
    """
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    nested = payload.get("Info")
    info = nested if isinstance(nested, dict) else {}
    holder: Dict[str, Any] = {}
    for field in ("who", "version", "operation", "created", "path", "id"):
        value = payload.get(field.title())
        if value in (None, ""):
            value = info.get(field.title())
        if value not in (None, ""):
            holder[field] = value
    return holder or None


def _tar_gz(members: Sequence[Tuple[str, bytes]]) -> io.BytesIO:
    """Pack ``(name, bytes)`` pairs into an in-memory gzip tarball."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, payload in members:
            info = tarfile.TarInfo(name=name)
            info.size = len(payload)
            info.mtime = int(datetime.now(timezone.utc).timestamp())
            archive.addfile(info, io.BytesIO(payload))
    buffer.seek(0)
    return buffer


def _chunk_reader(blob: io.BytesIO) -> Iterator[bytes]:
    """Yield a buffered blob in :data:`BUNDLE_CHUNK_BYTES` slices."""
    while True:
        piece = blob.read(BUNDLE_CHUNK_BYTES)
        if not piece:
            return
        yield piece


def _bundle_filename(project_id: str, row: Dict[str, Any], exported_at: datetime) -> str:
    """Download name: ``<project>-v<seq>-<date>.tfstate.tar.gz`` (header-safe)."""
    slug = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in str(project_id))
    seq = str(row.get("version_seq") or 0)
    stamp = exported_at.strftime("%Y%m%d")
    return f"{slug or 'project'}-v{seq}-{stamp}.tfstate.tar.gz"


def _bundle_readme(manifest: Dict[str, Any]) -> str:
    """Operator-facing restore instructions shipped inside every bundle."""
    backend = manifest.get("backend") or {}
    return (
        "IaCGenie state disaster-recovery bundle\n"
        "======================================\n\n"
        f"This archive holds ONE snapshot of a project's OpenTofu state.\n"
        f"  project_id : {manifest.get('project_id')}\n"
        f"  version    : #{manifest.get('version_seq')} ({manifest.get('version_id')})\n"
        f"  sha256     : {manifest.get('sha256')}\n"
        f"  captured   : {manifest.get('created_at')} ({manifest.get('triggered_by')})\n"
        f"  exported   : {manifest.get('exported_at')}\n\n"
        "RESTORE\n"
        "------\n"
        "Prefer the platform API - it takes a pre_restore backup, refuses while\n"
        "another apply holds the lock, and verifies the checksum afterwards:\n\n"
        "    POST /api/state/{project_id}/versions/{version_id}/restore\n"
        "         {\"confirm_project_name\": \"<exact project name>\"}\n\n"
        "Manual restoration (emergency only):\n\n"
        f"    mc cp terraform.tfstate {backend.get('bucket')}/{backend.get('key')}\n"
        "    # or: aws s3 cp terraform.tfstate \"s3://{backend.get('bucket')}/{backend.get('key')}\"\n\n"
        "Then re-point any sandbox that kept a stale local state:\n\n"
        "    tofu init -reconfigure -force-copy\n\n"
        "Verify before trusting it:\n\n"
        f"    sha256sum terraform.tfstate   # must equal {manifest.get('sha256')}\n"
    )


# Singleton used by the routers and the Celery beat task.
state_versions_service = StateVersionsService()
