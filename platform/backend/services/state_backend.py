# SPDX-License-Identifier: MPL-2.0
"""Remote OpenTofu state on MinIO - generated backend blocks + native locking (F2.1).

WHAT this module owns
---------------------
Before F2.1 every ``tofu init`` ran with NO backend configuration, so a project's
authoritative state lived in ``$WORKSPACE_ROOT/<session_id>/terraform.tfstate`` -
on a container-local volume, invisible to anybody else, unrecoverable when the
volume went, and unlocked (two concurrent applies happily corrupted each other).

Three moving parts turn that into per-project remote state, and this module is
the single place that knows about all three:

1. :func:`render_backend_tf` - the PURE renderer producing a ``backend "s3"``
   block (MinIO speaks the S3 API) with ``use_lockfile = true``. Native locking
   rides OpenTofu >= 1.10 conditional writes, so there is NO DynamoDB table
   anywhere in the topology; the runner image already pins tofu 1.12.5
   (``infra/runner-images/versions.env``) and needs no change.
2. :meth:`StateBackendService.provision_bucket` - creates the state bucket and
   switches VERSIONING on (state is precious; an accidental destroy must remain
   recoverable - F2.3 builds restore on top of it).
3. :meth:`StateBackendService.ensure_workspace_backend` - THE RUNNER HOOK BODY.
   Materialises the generated ``.tf`` + a marker file + ``.gitignore`` entries
   inside one sandbox and returns the credential overlay for the tofu child.

WHY THE CREDENTIALS LIVE IN THE CHILD ENV AND NEVER ON DISK
-----------------------------------------------------------
``services.tofu_runner`` spawns tofu ARGV-ONLY and strips almost every
environment variable (VFY-4.1). Command lines are visible to ``ps``, so putting
keys in argv would leak them to every local user; baking them into the generated
``.tf`` would leak them into ``terraform.tfstate``, into plan logs and - worst -
into a git commit the moment F6 repo-adoption runs. Therefore:

  * credentials travel as ``AWS_ACCESS_KEY_ID`` / ``AWS_SECRET_ACCESS_KEY`` in
    the CHILD PROCESS ENVIRONMENT (scoped to the state bucket by IAM-less
    MinIO reality: they are the platform's storage keys, injected per child);
  * the generated ``.tf`` contains ZERO secrets and is ``.gitignore``d together
    with the marker file, so adopting a workspace into a repository can never
    commit them.

WHY A REGISTERED HOOK INSTEAD OF AN IMPORT
------------------------------------------
:mod:`services.tofu_runner` is deliberately stdlib-only and dependency-free: it
sits at the sandbox boundary. It therefore does NOT import this module. Instead
:func:`install_runner_hook` REGISTEPS a wrapped callback on
``services.tofu_runner.CHILD_ENV_HOOK``; the runner calls it opportunistically
and tolerates its absence. The wrapper swallows everything: a broken hook
degrades to today's local-state behaviour, it can never fail a tofu stage.

The hook body is likewise PURE CONFIG + FILESYSTEM (no DB, no network), so the
inline transport (backend/Celery process) and the sidecar transport
(:mod:`services.tofu_runner_sidecar`) behave identically - both call
:func:`install_runner_hook` at startup.

F2.2 rides the SAME seam: :mod:`services.state_encryption` registers a
SECOND body behind this hook (an OpenBao transit KEK per project plus the
``BAO_TOKEN``/``BAO_ADDR`` overlay), and :func:`install_runner_hook` merges
the two overlays so one callback serves both features. Out of scope here:
F2.3 versions/restore/force-unlock and F2.4 drift scheduling. The drift
scheduler and the orchestrator inherit remote state FOR FREE through the
runner hook.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Generated backend block dropped into each sandbox. The ``.gen.tf`` suffix
#: keeps it visually separate from human-authored HCL; ``services.tofu_runner``
#: duplicates the literal (it stays import-light) to decide whether ``init``
#: needs ``-reconfigure -force-copy``.
GEN_BACKEND_FILENAME = "iacgenie_backend.gen.tf"

#: Machine-readable description of the backend a sandbox was wired for. Lives
#: NEXT TO the generated block (never inside it) so operators can tell which
#: bucket/key a workspace last targeted without opening the HCL.
MARKER_FILENAME = ".iacgenie-state.json"

#: Entries appended to the sandbox ``.gitignore`` (created when absent). Both
#: files are GENERATED: committing them would fight the generator and, for the
#: credential story above, would be a secret-leak vector.
GITIGNORE_ENTRIES = (GEN_BACKEND_FILENAME, MARKER_FILENAME)

#: Header written above the generated entries (once - later runs only append
#: whatever is still missing, which is what makes the hook idempotent).
GITIGNORE_HEADER = "# F2.1: generated remote-state scaffolding - never commit"

#: Plain-env knobs (read AT CALL TIME, ``WORKSPACE_ROOT``/``TOFU_RUNNER_MODE``
#: style). Deliberately NOT pydantic settings: the tofu child and the sidecar
#: consume them without loading the whole configuration stack.
ENABLED_ENV = "STATE_BACKEND_ENABLED"
KEY_PREFIX_ENV = "STATE_BACKEND_KEY_PREFIX"
ENDPOINT_ENV = "STATE_BACKEND_ENDPOINT"

#: Truthy spellings accepted for :data:`ENABLED_ENV`. Anything else - including
#: an unset variable - means DISABLED, so pre-F2.1 stacks and unit tests behave
#: exactly as they did before this module existed.
ENABLE_TRUTHY = ("1", "true", "yes", "on")

#: Namespace prefix inside the bucket. Layout: ``<prefix>/<project>/<sid>.tfstate``
#: - one object per SESSION, grouped per project, so F2.3 can offer
#: "states of project X" without scanning the whole bucket.
DEFAULT_KEY_PREFIX = "iacgenie/states"

#: Advertised by the introspection API so a UI never has to guess how mutual
#: exclusion is achieved (S3 conditional writes, not a DynamoDB lease table).
LOCK_MODE = "s3-native-lockfile"

#: Session-ownership meta written by ``services.session_meta`` (literal
#: duplicated on purpose - the hook must not depend on that module importing
#: cleanly inside a hardened sidecar). Carries ``project_id`` (nullable).
SESSION_META_FILENAME = ".iacgenie-tofu.json"

#: Files that PROVE a sandbox belongs to the VFY-3.x simulated-apply flow
#: (mirrors ``services.sim_lifecycle`` / ``services.sim_profiles`` constants).
#: Simulated stacks are throwaway: their state must not pollute the real state
#: bucket, so the hook skips them (see :func:`_is_sim_workspace`).
SIM_MARKER_FILENAMES = (
    "sim_state.json",       # services.sim_lifecycle.SIM_STATE_FILENAME
    "destroy.claim",        # services.sim_lifecycle.CLAIM_FILENAME
    "provider_overrides.tf",  # services.sim_profiles.PROVIDER_OVERRIDES_FILENAME
    "sim_report.json",      # services.sim_profiles.SIM_REPORT_FILENAME
)

#: Sandbox namespaces are reused verbatim as S3 key segments, so anything the
#: session/meta layers could smuggle in (``..``, spaces, quotes) is collapsed.
_UNSAFE_NAMESPACE_RE = re.compile(r"[^A-Za-z0-9._/-]")

#: Accepted shape of a custom ``key_prefix`` (single source of truth: the PATCH
#: endpoint validates with this very pattern). Anchored, non-empty.
KEY_PREFIX_RE = re.compile(r"[A-Za-z0-9/_-]+")

#: Sandbox identifiers accepted as a namespace - same rule as
#: ``services.tofu_runner._SESSION_ID_RE`` (no traversal, no metacharacters).
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

#: Attribute stamped on the registered hook so repeated ``install_runner_hook``
#: calls (app factory + Celery + sidecar boot) stay idempotent.
_INSTALLED_FLAG = "__iacgenie_state_backend_hook__"

#: Column order of a single-setting read. Positional driver rows are zipped
#: against this tuple, so the statement and the tuple must move together.
_SETTING_COLUMNS = (
    "project_id",
    "state_backend_enabled",
    "bucket",
    "key_prefix",
    "created_at",
    "updated_at",
)

#: Same, plus the joined project NAME the list view renders (the LEFT JOIN
#: keeps rows whose project vanished - a state bucket outliving its project row
#: is still somebody's problem to see).
_LIST_COLUMNS = _SETTING_COLUMNS + ("project_name",)

_FIND_SETTING_SQL = (
    "SELECT project_id, state_backend_enabled, bucket, key_prefix, "
    "created_at, updated_at FROM project_state_backends "
    "WHERE project_id = %(project_id)s"
)

_LIST_SETTINGS_SQL = (
    "SELECT psb.project_id, psb.state_backend_enabled, psb.bucket, "
    "psb.key_prefix, psb.created_at, psb.updated_at, p.name AS project_name "
    "FROM project_state_backends psb "
    "LEFT JOIN projects p ON p.id = psb.project_id "
    "ORDER BY psb.project_id"
)

#: One statement for both "first sighting" and "somebody flipped the switch":
#: a conflict updates the mutable columns and stamps ``updated_at``, leaving
#: ``created_at`` truthful.
_UPSERT_SETTING_SQL = (
    "INSERT INTO project_state_backends "
    "(project_id, state_backend_enabled, bucket, key_prefix) "
    "VALUES (%(project_id)s, %(enabled)s, %(bucket)s, %(key_prefix)s) "
    "ON CONFLICT (project_id) DO UPDATE SET "
    "state_backend_enabled = %(enabled)s, "
    "key_prefix = %(key_prefix)s, "
    "updated_at = CURRENT_TIMESTAMP"
)

#: Candidate projects when the provision endpoint is called with no explicit
#: list. Every project row qualifies: the schema has no soft-delete vocabulary
#: (``projects.status`` defaults to ``'active'``), so filtering here would
#: invent one.
_LIST_PROJECT_IDS_SQL = "SELECT id FROM projects ORDER BY id"


# ---------------------------------------------------------------------------
# Environment-derived configuration (read at CALL TIME, never cached)
# ---------------------------------------------------------------------------


def _storage() -> Any:
    """The storage config singleton, imported lazily.

    Laziness keeps this module import-cheap for the sidecar (which needs only
    the hook) and lets tests swap the object wholesale.
    """
    from config.storage_config import storage_config

    return storage_config


def enabled() -> bool:
    """Is remote state switched on for THIS process? (``STATE_BACKEND_ENABLED``)."""
    return str(os.environ.get(ENABLED_ENV, "")).strip().lower() in ENABLE_TRUTHY


def key_prefix() -> str:
    """Object-prefix namespace, trimmed of stray slashes (never empty)."""
    raw = str(os.environ.get(KEY_PREFIX_ENV, "") or "").strip().strip("/")
    return raw or DEFAULT_KEY_PREFIX


def state_bucket() -> str:
    """Name of the MinIO bucket holding every project's state."""
    return str(getattr(_storage(), "MINIO_STATE_BUCKET", "") or "state")


def child_endpoint() -> str:
    """Endpoint the TOFU CHILD dials, not the API process.

    ``STATE_BACKEND_ENDPOINT`` wins (compose points it at ``http://minio:9000``
    on the state-only network); otherwise fall back to whatever the backend
    itself uses for MinIO.

    The returned value ALWAYS carries an explicit ``http://`` scheme. OpenTofu's
    S3 backend defaults to HTTPS when no scheme is given, and MinIO in the dev
    stack serves plain HTTP only — a scheme-less ``minio:9000`` therefore fails
    init with "server gave HTTP response to HTTPS client". Normalise here so a
    scheme-less MINIO_ENDPOINT fallback cannot reintroduce that failure.
    """
    raw = str(os.environ.get(ENDPOINT_ENV, "") or "").strip()
    if not raw:
        raw = str(getattr(_storage(), "MINIO_ENDPOINT", "") or "")
    raw = raw.rstrip("/")
    if raw and not raw.startswith(("http://", "https://")):
        raw = f"http://{raw}"
    return raw


def state_region() -> str:
    """Region advertised to the S3 backend (MinIO ignores it, SigV4 wants one)."""
    return str(getattr(_storage(), "MINIO_REGION", "") or "us-east-1")


def credential_overlay() -> Dict[str, str]:
    """Child-environment overlay carrying the STATE-BUCKET credentials.

    Exactly three keys, mapped onto the names the S3 backend reads. Returned as
    a fresh dict every call: the runner merges it into a per-child environment
    and must never receive a shared mutable mapping.
    """
    cfg = _storage()
    return {
        "AWS_ACCESS_KEY_ID": str(getattr(cfg, "MINIO_ACCESS_KEY", "") or ""),
        "AWS_SECRET_ACCESS_KEY": str(getattr(cfg, "MINIO_SECRET_KEY", "") or ""),
        "AWS_REGION": state_region(),
    }


# ---------------------------------------------------------------------------
# Rendering (PURE - no env, no filesystem, no network)
# ---------------------------------------------------------------------------


def _hcl_quote(value: Any) -> str:
    """Quote an interpolation, escaping backslash/quote so HCL cannot break out."""
    text = "" if value is None else str(value)
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def render_backend_tf(*, bucket: str, key: str, region: str, endpoint: str) -> str:
    """Render the generated ``backend "s3"`` block for one sandbox.

    PURE FUNCTION (the unit tests lean on that): same arguments in, byte-identical
    HCL out. Contains NO credentials - see the module docstring for why.

    Notes on the flags:

    * ``endpoints`` - an ASSIGNMENT (``endpoints = { s3 = ... }``), not the
      ``endpoints { ... }`` block from the Terraform docs: OpenTofu renamed it to
      an object-valued argument and rejects the block spelling outright.
    * ``force_path_style`` - MinIO addresses buckets by path, not by virtual-host
      subdomain (there is no wildcard DNS in the compose stack).
    * ``skip_credentials_validation`` / ``skip_region_validation`` - the usual
      MinIO trio; validating against STS would need an endpoint MinIO does not
      serve and would add a network round trip to every ``init``.
    * ``use_lockfile`` - OpenTofu >= 1.10 native locking through S3 conditional
      writes. This REPLACES the DynamoDB lock table entirely: no extra datastore
      to operate, and the lock dies with the process instead of outliving a crash.
    """
    return (
        "terraform {\n"
        '  backend "s3" {\n'
        f"    bucket                     = {_hcl_quote(bucket)}\n"
        f"    key                        = {_hcl_quote(key)}\n"
        f"    region                     = {_hcl_quote(region)}\n"
        # OpenTofu spells this as an ARGUMENT holding an object, unlike
        # Terraform's ``endpoints { s3 = ... }`` BLOCK - copying the Terraform
        # docs verbatim yields "Unsupported block type" on tofu >= 1.6. Verified
        # against the pinned runner image (tofu 1.12.5).
        f"    endpoints                    = {{ s3 = {_hcl_quote(endpoint)} }}\n"
        "    force_path_style           = true\n"
        "    skip_credentials_validation = true\n"
        "    skip_region_validation     = true\n"
        "    use_lockfile               = true\n"
        "  }\n"
        "}\n"
    )


#: Object-path segment introduced by F8.2 when a key is org-scoped. Reads as a
#: folder in every S3 browser and keeps "list one tenant's states" a prefix scan.
ORG_PATH_SEGMENT = "org"


def org_path_segment(org_id: Any) -> str:
    """Path fragment for one org: ``org/<sanitised-org-id>`` (empty when unnamed).

    Sanitisation is the same routine the project namespace uses, so a crafted org
    id cannot traverse out of its own folder (``../`` and friends collapse).
    """
    # Slashes are folded as well: a sanitiser that leaves "/" inside a segment
    # would silently reopen the folder structure (and with it, traversal).
    segment = _sanitise_namespace(org_id).replace("/", "-").strip("-")
    return f"{ORG_PATH_SEGMENT}/{segment}" if segment else ""


def state_key(
    project_id: str,
    session_id: str,
    prefix: Optional[str] = None,
    *,
    org_id: Optional[str] = None,
) -> str:
    """Canonical object key for one sandbox.

    Without an org: ``<prefix>/<project>/<sid>.tfstate`` (historical shape - kept
    byte-identical so existing objects stay reachable).

    With one (F8.2): ``<prefix>/org/<org_id>/<project>/<sid>.tfstate``. The org
    segment is what makes object storage tenant-partitioned at the CENTRAL
    builder rather than per caller: every state path in the platform is minted
    here, so a single change partitions uploads, downloads, lifecycle rules and
    ``mc mirror`` scopes alike. Passing ``org_id`` on an install that already has
    objects at the old shape ORPHANS them - the move is an ops operation
    (copy/rewrite), never something a code change pretends to have done.
    """
    namespace = _sanitise_namespace(project_id) or _sanitise_namespace(session_id)
    root = (prefix or key_prefix()).strip("/")
    segments = [root]
    org_segment = org_path_segment(org_id)
    if org_segment:
        segments.append(org_segment)
    segments.append(namespace)
    return "/".join(segments) + f"/{session_id}.tfstate"


def _sanitise_namespace(value: Any) -> str:
    """Collapse anything unusable in an S3 key segment (traversal included)."""
    text = str(value or "").strip().strip("/")
    text = _UNSAFE_NAMESPACE_RE.sub("-", text)
    return text.strip(".") or ""


# ---------------------------------------------------------------------------
# Filesystem helpers (the hook body is FS + config ONLY)
# ---------------------------------------------------------------------------


def _write_if_changed(path: Path, text: str) -> bool:
    """Write ``text`` only when the file is missing or differs. True when written."""
    try:
        if path.is_file() and path.read_text(encoding="utf-8") == text:
            return False
        path.write_text(text, encoding="utf-8")
        return True
    except OSError as exc:  # pragma: no cover - exercised via monkeypatched FS
        logger.warning("state backend: cannot write %s: %s", path, exc)
        raise


def _append_gitignore(workspace: Path) -> None:
    """Append the generated entries to ``<workspace>/.gitignore`` (creating it).

    Idempotent by CONTENT: an entry already present is left alone, so re-running
    the hook ten thousand times produces one line per file, never a growing pile.
    """
    path = workspace / ".gitignore"
    existing: List[str] = []
    if path.is_file():
        try:
            existing = path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            logger.debug("state backend: unreadable .gitignore %s: %s", path, exc)
            existing = []
    present = {line.strip() for line in existing}
    missing = [entry for entry in GITIGNORE_ENTRIES if entry not in present]
    if not missing:
        return
    chunk = list(existing)
    if chunk and chunk[-1].strip():
        chunk.append("")
    chunk.append(GITIGNORE_HEADER)
    chunk.extend(missing)
    path.write_text("\n".join(chunk) + "\n", encoding="utf-8")


def _read_session_meta(workspace: Path) -> Dict[str, Any]:
    """Parsed ``.iacgenie-tofu.json`` ({} when absent/unparsable - never raises)."""
    path = workspace / SESSION_META_FILENAME
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _is_sim_workspace(workspace: Path) -> bool:
    """True when this sandbox belongs to the VFY-3.x simulated-apply flow.

    Simulated stacks are ephemeral by contract (retention hours, auto-destroy):
    pushing their state into the real bucket would litter it with objects that
    describe infrastructure which never existed. Detected through the artefacts
    the sim flow itself writes, plus an explicit ``"sim": true`` flag in the
    session meta for callers that know better than any heuristic.
    """
    if any((workspace / name).exists() for name in SIM_MARKER_FILENAMES):
        return True
    return _read_session_meta(workspace).get("sim") is True


def _resolve_project_id(workspace: Path, session_id: str) -> str:
    """Project namespace for this sandbox; falls back to the session id.

    Attribution beats anonymity: ``services.session_meta`` records the owning
    project at workflow start, and grouping by project is what makes the bucket
    browsable per customer. A session with no meta (manually seeded sandbox,
    pre-F2.1 workspace) still gets a sane, collision-free namespace.
    """
    meta = _read_session_meta(workspace)
    project_id = meta.get("project_id")
    if isinstance(project_id, str) and project_id.strip():
        namespace = _sanitise_namespace(project_id)
        if namespace:
            return namespace
    return _sanitise_namespace(session_id) or session_id


# ---------------------------------------------------------------------------
# Persistence helpers (lazy adapter - the sidecar never has a database)
# ---------------------------------------------------------------------------


def _adapter() -> Optional[Any]:
    """Live DB adapter, or ``None`` when this process has no database."""
    try:
        from db.db_provider import db_provider  # imported lazily on purpose
    except Exception:  # noqa: BLE001 - any import fault degrades to "no db"
        logger.debug("db_provider unavailable - state backend runs without persistence")
        return None
    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        return None
    if not any(hasattr(adapter, verb) for verb in ("execute_query", "execute_command")):
        return None
    return adapter


async def _query(
    adapter: Any, sql: str, params: Dict[str, Any], *, write: bool = False
) -> Any:
    """Run one statement through whichever verb the adapter exposes."""
    reader = getattr(adapter, "execute_query", None)
    writer = getattr(adapter, "execute_command", None)
    runner = (writer if write else reader) or (reader if write else writer)
    if runner is None:
        raise RuntimeError("adapter exposes neither execute_query nor execute_command")
    result = runner(sql, params)
    if hasattr(result, "__await__"):
        result = await result
    return result


def _row_to_dict(row: Any, columns: tuple = _SETTING_COLUMNS) -> Dict[str, Any]:
    """Normalise a driver row (mapping OR sequence) into a plain dict."""
    if isinstance(row, dict):
        return dict(row)
    values = tuple(row)
    return dict(zip(columns, values))


def _setting_view(row: Dict[str, Any]) -> Dict[str, Any]:
    """Public shape of one ``project_state_backends`` row."""
    return {
        "project_id": str(row.get("project_id") or ""),
        "name": str(row.get("project_name") or ""),
        "enabled": bool(row.get("state_backend_enabled")),
        "bucket": str(row.get("bucket") or state_bucket()),
        "key_prefix": str(row.get("key_prefix") or DEFAULT_KEY_PREFIX),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
    }


def bucket_versioning_enabled(bucket: str) -> bool:
    """BEST-EFFORT probe: is versioning ON for ``bucket``? False when unsure.

    Answers the question F2.3's restore UX depends on ("can I get yesterday's
    state back?"). Any transport hiccup reports ``False`` rather than guessing -
    an optimistic ``True`` would promise recovery that cannot happen.
    """
    try:
        from minio.versioningconfig import ENABLED

        client = _minio_client()
        config = client.get_bucket_versioning(bucket)
        return str(config.status if config is not None else "").upper() == str(
            ENABLED
        ).upper()
    except Exception as exc:  # noqa: BLE001 - introspection never breaks a caller
        logger.debug("state backend: versioning probe failed for %s: %s", bucket, exc)
        return False


def _minio_client() -> Any:
    """Fresh MinIO client aimed at the backend's own endpoint (SDK is lazy)."""
    from minio import Minio

    cfg = _storage()
    endpoint = str(getattr(cfg, "MINIO_ENDPOINT", "") or "")
    endpoint = endpoint.replace("http://", "").replace("https://", "").rstrip("/")
    return Minio(
        endpoint=endpoint,
        access_key=str(getattr(cfg, "MINIO_ACCESS_KEY", "") or ""),
        secret_key=str(getattr(cfg, "MINIO_SECRET_KEY", "") or ""),
        secure=bool(getattr(cfg, "MINIO_SECURE", False)),
    )


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class StateBackendService:
    """Provisioning + introspection for the remote OpenTofu state bucket.

    Split along the process boundary on purpose:

    * :meth:`ensure_workspace_backend` is SYNCHRONOUS and touches nothing but
      the environment and one sandbox directory - it runs inside the tofu
      runner hook, in the backend, in Celery and in the hardened sidecar alike;
    * everything else (bucket provisioning, the ``project_state_backends``
      rows) is asynchronous and database/MinIO-bound, so it is only ever
      reached from the API layer.
    """

    # -- the runner hook body ----------------------------------------------

    def ensure_workspace_backend(self, session_id: str) -> Optional[Dict[str, str]]:
        """Materialise the remote-state wiring for one sandbox (THE HOOK BODY).

        Steps (each cheap, each idempotent):

        1. bail out when :data:`ENABLED_ENV` is off, the session id is malformed
           or the sandbox does not exist yet;
        2. bail out for simulated sandboxes (their state is disposable);
        3. resolve the project namespace from ``.iacgenie-tofu.json``, falling
           back to the session id;
        4. regenerate ``iacgenie_backend.gen.tf`` WHENEVER it is missing or
           differs (a moved bucket must heal itself on the next stage);
        5. rewrite the ``.iacgenie-state.json`` marker;
        6. append the two generated filenames to ``.gitignore``;
        7. return the three-variable credential overlay for the child process.

        Returns ``None`` whenever nothing was wired - the runner then behaves
        exactly as it did before F2.1 (local filesystem state).
        """
        if not enabled():
            return None

        sid = str(session_id or "").strip()
        if not _SESSION_ID_RE.fullmatch(sid):
            logger.debug("state backend: refusing unusual session id %r", session_id)
            return None

        from services.session_meta import session_workspace_root

        workspace = Path(session_workspace_root()) / sid
        if not workspace.is_dir():
            logger.debug(
                "state backend: no sandbox at %s - staying on local state", workspace
            )
            return None
        if _is_sim_workspace(workspace):
            logger.info(
                "state backend: session=%s is a simulated sandbox - keeping local state",
                sid,
            )
            return None

        # NO CREDENTIALS => NO REMOTE STATE. Handing tofu an empty
        # AWS_ACCESS_KEY_ID would turn every stage into an opaque SigV4 failure
        # AFTER the sandbox already believed it had a backend. Staying local is
        # the honest degradation (and the check happens BEFORE anything is
        # written, so no generated block is left behind to force -reconfigure).
        overlay = credential_overlay()
        if not overlay["AWS_ACCESS_KEY_ID"] or not overlay["AWS_SECRET_ACCESS_KEY"]:
            logger.warning(
                "state backend: no MinIO credentials in this process - session=%s "
                "stays on local state",
                sid,
            )
            return None

        project_id = _resolve_project_id(workspace, sid)
        bucket = state_bucket()
        key = state_key(project_id, sid)
        hcl = render_backend_tf(
            bucket=bucket,
            key=key,
            region=state_region(),
            endpoint=child_endpoint(),
        )

        _write_if_changed(workspace / GEN_BACKEND_FILENAME, hcl)
        marker = json.dumps(
            {
                "enabled": True,
                "bucket": bucket,
                "key": key,
                "project_id": project_id,
            },
            indent=2,
            sort_keys=True,
        )
        _write_if_changed(workspace / MARKER_FILENAME, marker + "\n")
        _append_gitignore(workspace)

        logger.info(
            "state backend: session=%s wired to s3://%s/%s (project=%s)",
            sid,
            bucket,
            key,
            project_id,
        )
        return overlay

    # -- provisioning (API-facing, MinIO + database) ------------------------

    async def provision_bucket(
        self, project_ids: Optional[List[str]] = None
    ) -> bool:
        """Create the state bucket WITH VERSIONING and upsert its project rows.

        Called by ``POST /api/state/backends/provision``. Never raises: a
        storage outage answers ``False`` and leaves the callers to report it
        honestly (rule 1 of the CM/Budget routers - never fake success).
        """
        bucket = state_bucket()
        try:
            client = _minio_client()
            if not client.bucket_exists(bucket):
                client.make_bucket(bucket)
                logger.info("state backend: created bucket %s", bucket)
            from minio.versioningconfig import ENABLED, VersioningConfig

            client.set_bucket_versioning(bucket, VersioningConfig(ENABLED))
        except Exception as exc:  # noqa: BLE001 - provisioning is best-effort
            logger.error("state backend: cannot provision bucket %s: %s", bucket, exc)
            return False

        wanted = (
            [str(pid).strip() for pid in project_ids if str(pid or "").strip()]
            if project_ids is not None
            else await self._all_project_ids()
        )
        rows_ok = True
        for project_id in wanted:
            if not await self.upsert_project_setting(
                project_id, enabled=True, key_prefix=key_prefix()
            ):
                rows_ok = False
        if not rows_ok:
            logger.warning(
                "state backend: bucket %s ready but some project rows did not land",
                bucket,
            )
            return False
        logger.info(
            "state backend: provisioned %s for %d project(s)", bucket, len(wanted)
        )
        return True

    @staticmethod
    async def _all_project_ids() -> List[str]:
        """Every project id, for the "provision everything" flavour."""
        adapter = _adapter()
        if adapter is None:
            return []
        try:
            result = await _query(adapter, _LIST_PROJECT_IDS_SQL, {})
        except Exception as exc:  # noqa: BLE001 - a missing table is survivable
            logger.warning("state backend: cannot list projects: %s", exc)
            return []
        ids: List[str] = []
        for row in _rows_of(result):
            if isinstance(row, dict):
                value = row.get("id")
            else:
                values = tuple(row)
                value = values[0] if values else None
            if value:
                ids.append(str(value))
        return ids

    # -- introspection / mutation of the rows -------------------------------

    async def get_project_setting(self, project_id: str) -> Dict[str, Any]:
        """Stored setting for one project, or ``{}`` when there is no row."""
        adapter = _adapter()
        if adapter is None:
            return {}
        result = await _query(
            adapter, _FIND_SETTING_SQL, {"project_id": str(project_id or "").strip()}
        )
        rows = _rows_of(result)
        if not rows:
            return {}
        return _setting_view(_row_to_dict(rows[0]))

    async def set_project_setting(
        self, project_id: str, *, enabled: bool, key_prefix: Optional[str]
    ) -> Dict[str, Any]:
        """Flip the switch and/or retarget the prefix; returns the fresh row.

        Without a database there is nothing to persist, so the answer is ``{}``
        and the caller reports 503 rather than claiming a change it cannot prove.
        """
        pid = str(project_id or "").strip()
        adapter = _adapter()
        if adapter is None or not pid:
            return {}
        prefix = str(key_prefix or "").strip().strip("/") or DEFAULT_KEY_PREFIX
        await _query(
            adapter,
            _UPSERT_SETTING_SQL,
            {
                "project_id": pid,
                "enabled": bool(enabled),
                "bucket": state_bucket(),
                "key_prefix": prefix,
            },
            write=True,
        )
        row = await self.get_project_setting(pid)
        return row or {
            "project_id": pid,
            "enabled": bool(enabled),
            "bucket": state_bucket(),
            "key_prefix": prefix,
            "created_at": None,
            "updated_at": None,
        }

    async def upsert_project_setting(
        self, project_id: str, *, enabled: bool, key_prefix: Optional[str]
    ) -> bool:
        """Persist one project's switch + prefix (the provisioning path).

        Distinct from :meth:`set_project_setting` because provisioning writes a
        KNOWN-GOOD triple (enabled, bucket, prefix) and must survive a single
        bad row: a project that cannot be written is logged and skipped while
        the remaining ones still land.
        """
        pid = str(project_id or "").strip()
        adapter = _adapter()
        if adapter is None or not pid:
            return False
        prefix = str(key_prefix or "").strip().strip("/") or DEFAULT_KEY_PREFIX
        try:
            result = await _query(
                adapter,
                _UPSERT_SETTING_SQL,
                {
                    "project_id": pid,
                    "enabled": bool(enabled),
                    "bucket": state_bucket(),
                    "key_prefix": prefix,
                },
                write=True,
            )
        except Exception as exc:  # noqa: BLE001 - one bad row must not abort the rest
            logger.warning("state backend: cannot upsert row for %s: %s", pid, exc)
            return False
        del result  # success is proven by the absence of an exception
        return True

    async def list_backends(self) -> List[Dict[str, Any]]:
        """Every provisioned project row, enriched with the bucket's versioning.

        Shared by ``GET /api/state/backends`` and ``GET /api/persistence/state-summary``
        so the two surfaces can never disagree about what is provisioned.
        """
        adapter = _adapter()
        rows: List[Dict[str, Any]] = []
        if adapter is not None:
            result = await _query(adapter, _LIST_SETTINGS_SQL, {})
            rows = [
                _setting_view(_row_to_dict(row, _LIST_COLUMNS))
                for row in _rows_of(result)
            ]
        versioning = await asyncio.to_thread(bucket_versioning_enabled, state_bucket())
        for row in rows:
            row["versioning"] = versioning
        return rows

    async def describe_backend(self, project_id: str) -> Optional[Dict[str, Any]]:
        """Full picture for one project, or ``None`` when nothing is provisioned.

        Includes the RENDERED backend block - secret-free by construction, so
        showing it to an operator (or pasting it into a ticket) is safe.
        """
        pid = str(project_id or "").strip()
        row = await self.get_project_setting(pid)
        if not row:
            return None
        bucket = str(row.get("bucket") or state_bucket())
        prefix = str(row.get("key_prefix") or DEFAULT_KEY_PREFIX)
        versioning = await asyncio.to_thread(bucket_versioning_enabled, bucket)
        return {
            "project_id": pid,
            "enabled": bool(row.get("enabled")),
            "bucket": bucket,
            "key_template": f"{prefix.strip('/')}/{{project_id}}/{{session_id}}.tfstate",
            "region": state_region(),
            "endpoint": child_endpoint(),
            "versioning": versioning,
            "backend_hcl": render_backend_tf(
                bucket=bucket,
                key="{project_id}/{session_id}.tfstate",
                region=state_region(),
                endpoint=child_endpoint(),
            ),
            "lock_mode": LOCK_MODE,
        }


def _rows_of(result: Any) -> List[Any]:
    """Driver results vary wildly; squeeze them into a list of rows."""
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


# Singleton used by the routers, the runner hook installer and the sidecar.
state_backend_service = StateBackendService()


# ---------------------------------------------------------------------------
# Runner-hook registration
# ---------------------------------------------------------------------------


def install_runner_hook() -> bool:
    """Register the state-backend hook on :mod:`services.tofu_runner`.

    IDEMPOTENT and DEFENSIVE. The registered callback catches everything its
    body raises: a hook failure must never break a tofu stage, it merely leaves
    that stage on local state exactly as before F2.1 (logged, never fatal).
    Returns True when the hook is registered afterwards (possibly because it
    already was).
    """
    try:
        from services import tofu_runner
    except Exception as exc:  # noqa: BLE001 - runner import failure is not ours
        logger.warning("state backend: tofu_runner unavailable: %s", exc)
        return False

    if getattr(tofu_runner.CHILD_ENV_HOOK, _INSTALLED_FLAG, False):
        return True

    service = state_backend_service

    def _hook(session_id: str) -> Optional[Dict[str, str]]:
        overlay: Optional[Dict[str, str]] = None
        try:
            overlay = service.ensure_workspace_backend(session_id)
        except Exception:  # noqa: BLE001 - a stage outranks the state wiring
            logger.warning(
                "state backend hook failed for session=%s", session_id, exc_info=True
            )
            overlay = None

        # F2.2: encryption wiring is a SEPARATE, ADDITIVE overlay. Its own
        # try/except guarantees a broken KEK path can never cost the F2.1
        # remote-state wiring (and vice versa); the import is lazy so this
        # module stays import-cheap and the sidecar pays only for what it
        # actually loads. Disabled encryption returns None and leaves the
        # MinIO overlay byte-for-byte untouched.
        try:
            from services import state_encryption

            encrypted = (
                state_encryption.state_encryption_service.ensure_workspace_encryption(
                    session_id
                )
            )
            if encrypted:
                overlay = {**(overlay or {}), **encrypted}
        except Exception:  # noqa: BLE001 - encryption is additive, never fatal
            logger.warning(
                "state encryption hook failed for session=%s",
                session_id,
                exc_info=True,
            )
        return overlay

    setattr(_hook, _INSTALLED_FLAG, True)
    tofu_runner.CHILD_ENV_HOOK = _hook
    logger.info(
        "state backend: runner hook installed (enabled=%s bucket=%s prefix=%s)",
        enabled(),
        state_bucket(),
        key_prefix(),
    )
    return True
