# SPDX-License-Identifier: MPL-2.0
"""OpenBao KEK provisioning + OpenTofu state/plan encryption (F2.2).

WHAT this module owns
---------------------
F2.1 (:mod:`services.state_backend`) moved every project's authoritative state
into MinIO - but the objects landed there in PLAINTEXT. Anyone who could read
the bucket could read every address, certificate and connection string a stack
ever produced. F2.2 closes that hole with OpenTofu's built-in encryption
(opentofu.org/docs/language/state/encryption), driven by OpenBao's TRANSIT
engine, which the stack already runs (``infra/docker-compose/`` service
``openbao``).

Four moving parts, all living here:

1. :func:`render_encryption_tf` - the PURE renderer producing a ``terraform {
   encryption { … } }`` block: an ``openbao`` key provider, an ``aes_gcm``
   method and ``state``/``plan`` stanzas. Byte-stable, secret-free.
2. :meth:`StateEncryptionService.provision` - mounts the transit engine (when
   missing) and creates one key per project, recording the coordinates in
   ``project_state_encryption`` (migration 026).
3. :meth:`StateEncryptionService.rotate_key` - rotates a project's KEK. Transit
   RETAINS every previous version, so rotation is backward compatible: state
   encrypted under v1 stays readable, and the next apply re-encrypts under v2.
4. :meth:`StateEncryptionService.ensure_workspace_encryption` - THE SECOND
   RUNNER HOOK BODY. Materialises the generated ``.tf`` + marker +
   ``.gitignore`` entries inside one sandbox and returns the ``BAO_TOKEN`` /
   ``BAO_ADDR`` overlay for the tofu child.

WHY THE TOKEN LIVES IN THE CHILD ENV AND NEVER ON DISK
------------------------------------------------------
Identical doctrine to F2.1 (see :mod:`services.state_backend`): ``tofu`` is
spawned argv-only with a scrubbed environment, command lines are visible to
``ps``, and a generated ``.tf`` ends up in ``terraform.tfstate``, in plan logs
and - worst - in a git commit the moment F6 repo-adoption runs. Therefore the
rendered block omits the ``token`` attribute ENTIRELY and OpenTofu picks the
credential up from the environment (``BAO_TOKEN`` / ``BAO_ADDR``), supplied per
child by the hook overlay. Neither the HCL nor the marker file ever contains a
secret, and both are ``.gitignore``d together.

HOOK PURITY (why this module reads plain env, not pydantic settings)
--------------------------------------------------------------------
Like its F2.1 sibling, :meth:`~StateEncryptionService.ensure_workspace_encryption`
touches NOTHING but the environment and one sandbox directory - no database, no
network - so the inline transport (backend/Celery process) and the hardened
sidecar (:mod:`services.tofu_runner_sidecar`) behave identically. Everything
else (transit mounting, key creation, rows) is asynchronous and
database/OpenBao-bound and is only ever reached from the API layer.

OPS PREREQUISITE - READ THIS BEFORE FLIPPING THE GLOBAL SWITCH
--------------------------------------------------------------
With ``STATE_ENCRYPTION_ENABLED=1`` the hook renders encryption for EVERY real
sandbox, and a missing transit key makes ``tofu init`` FAIL LOUDLY (that is the
point of ``enforced = true``: silent plaintext is not an option). Operators must
therefore run ``POST /api/state/backends/encryption/provision`` - which creates
the mount and a key for every project - BEFORE turning the toggle on. Full
procedure, verification and compromise handling: ``docs/RUNBOOK-state-encryption.md``.

Degradation is deliberate and asymmetric:

* toggle OFF (the default) => nothing is rendered, state stays plaintext, the
  platform behaves exactly as it did after F2.1;
* toggle ON but no token/address in this process => WARN and render nothing
  (an empty ``BAO_TOKEN`` would turn every stage into an opaque crypto failure
  AFTER the sandbox believed it was protected);
* toggle ON, wired, but the key is missing => ``tofu init`` fails loudly. Loud
  beats silent for data-at-rest protection.

OUT OF SCOPE (deliberately): automatic re-encryption of existing state after a
rotation (transit keeps old versions decryptable; a plan/apply cycle does the
re-encryption - documented in the runbook, not automated here), key deletion
and OpenBao unsealing ceremony automation.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Generated encryption block dropped into each sandbox. Like F2.1's
#: ``iacgenie_backend.gen.tf`` the ``.gen.tf`` suffix marks it machine-owned;
#: OpenTofu merges every ``*.tf`` in the directory, so no wiring is needed.
GEN_ENCRYPTION_FILENAME = "iacgenie_encryption.gen.tf"

#: Machine-readable description of the encryption a sandbox was wired for. Lives
#: NEXT TO the generated block (never inside it) so an operator can tell WHICH
#: key a workspace last targeted without opening the HCL.
MARKER_FILENAME = ".iacgenie-encryption.json"

#: Entries appended to the sandbox ``.gitignore`` (created when absent). Both
#: files are GENERATED: committing them fights the generator, and the marker
#: would advertise the tenant's key layout to whoever clones the repo.
GITIGNORE_ENTRIES = (GEN_ENCRYPTION_FILENAME, MARKER_FILENAME)

#: Header written above the generated entries (once - later runs only append
#: whatever is still missing, which is what makes the hook idempotent).
GITIGNORE_HEADER = "# F2.2: generated state-encryption scaffolding - never commit"

#: Plain-env knobs (read AT CALL TIME, ``STATE_BACKEND_ENABLED`` style).
#: Deliberately NOT pydantic settings: the tofu child and the sidecar consume
#: them without loading the whole configuration stack.
ENABLED_ENV = "STATE_ENCRYPTION_ENABLED"
ADDR_ENV = "STATE_ENCRYPTION_OPENBAO_ADDR"
TOKEN_ENV = "STATE_ENCRYPTION_OPENBAO_TOKEN"
TRANSIT_MOUNT_ENV = "STATE_ENCRYPTION_TRANSIT_MOUNT"
KEY_LENGTH_ENV = "STATE_ENCRYPTION_KEY_LENGTH"
ENFORCED_ENV = "STATE_ENCRYPTION_ENFORCED"

#: Ambient fallbacks honoured before giving up (both are already set in the
#: compose stack, so a deployment usually needs no new variable at all).
AMBIENT_ADDR_ENV = "OPENBAO_ADDR"

#: Truthy spellings accepted for :data:`ENABLED_ENV` / :data:`ENFORCED_ENV`.
#: Anything else - including an unset variable - means FALSE, so pre-F2.2 stacks
#: and unit tests behave exactly as they did before this module existed.
ENABLE_TRUTHY = ("1", "true", "yes", "on")

#: Transit mount used when nothing overrides it. Matches migration 026's column
#: default and the policy shipped in ``infra/openbao/policies/``.
DEFAULT_TRANSIT_MOUNT = "transit"

#: AES key size offered to the transit engine. 32 bytes = AES-256-GCM, the
#: strongest tier OpenTofu's openbao provider accepts.
DEFAULT_KEY_LENGTH = 32

#: Only these bit strengths exist in the AEAD world OpenTofu implements.
ALLOWED_KEY_LENGTHS = (16, 24, 32)

#: Master-key TYPE OpenBao's transit engine actually offers for AES-GCM.
#: MEASURED against OpenBao 2.6 (``bao write transit/keys/x type=...``): the
#: vocabulary is ``aes256-gcm96`` and ``chacha20-poly1305``; the intuitive
#: ``aesgcm-256`` is REJECTED with "unknown key type". One AES-GCM master key
#: exists, so :data:`KEY_LENGTH_ENV` tunes the OpenTofu-side DATA key, not the
#: master key - stated plainly here so nobody thinks 16 downgrades the KEK.
TRANSIT_KEY_TYPE_AES_GCM = "aes256-gcm96"

#: Envelope algorithms understood by the renderer (OpenTofu ships exactly two).
ALLOWED_ALGORITHMS = ("aes_gcm", "aes_gcmbc")

#: Method/algo used unless a row says otherwise.
DEFAULT_ALGORITHM = "aes_gcm"

#: Whether a workspace REFUSES to run unencrypted. True everywhere by default:
#: the honest setting for data at rest. Flipping it off keeps the ciphertext
#: machinery in place but lets an unprotected stage proceed (migration/debug).
DEFAULT_ENFORCED = True

#: Per-project key name prefix. Names are transit key identifiers, so the same
#: sanitiser F2.1 uses for S3 key segments collapses anything exotic.
KEY_NAME_PREFIX = "iacgenie-state-"

#: OpenTofu reads the token and the address from the environment; these are the
#: two names it honours (and the ONLY keys the hook overlay may return).
CHILD_TOKEN_ENV = "BAO_TOKEN"
CHILD_ADDR_ENV = "BAO_ADDR"

#: Session-ownership meta written by ``services.session_meta`` (literal
#: duplicated on purpose - the hook must not depend on that module importing
#: cleanly inside a hardened sidecar). Carries ``project_id`` (nullable).
SESSION_META_FILENAME = ".iacgenie-tofu.json"

#: Files that PROVE a sandbox belongs to the VFY-3.x simulated-apply flow
#: (copied verbatim from :mod:`services.state_backend`). Simulated stacks are
#: throwaway: encrypting their state buys nothing and costs a round trip.
SIM_MARKER_FILENAMES = (
    "sim_state.json",       # services.sim_lifecycle.SIM_STATE_FILENAME
    "destroy.claim",        # services.sim_lifecycle.CLAIM_FILENAME
    "provider_overrides.tf",  # services.sim_profiles.PROVIDER_OVERRIDES_FILENAME
    "sim_report.json",      # services.sim_profiles.SIM_REPORT_FILENAME
)

#: Sandbox namespaces are reused verbatim as transit key names, so anything the
#: session/meta layers could smuggle in (``..``, spaces, quotes) is collapsed -
#: same rule as F2.1's ``_UNSAFE_NAMESPACE_RE``.
_UNSAFE_NAMESPACE_RE = re.compile(r"[^A-Za-z0-9._/-]")

#: Sandbox identifiers accepted by the hook - same rule as
#: ``services.tofu_runner._SESSION_ID_RE`` (no traversal, no metacharacters).
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

#: Stricter alphabet for a TRANSIT KEY IDENTIFIER. F2.1's namespace regex
#: keeps "/" and "." because S3 key segments tolerate them; a Vault/OpenBao
#: key name treats "/" as a PATH SEPARATOR, so "../../x" must never survive
#: derivation. Everything outside this set collapses to "-".
_UNSAFE_KEY_COMPONENT_RE = re.compile(r"[^A-Za-z0-9._-]+")

#: Runs of separators are folded, and leading/trailing "-" "." are trimmed,
#: so pathological inputs degrade to a short, boring, UNIQUE-per-input name.
_REDUNDANT_SEPARATOR_RE = re.compile(r"-{2,}")

#: Wall-clock ceiling for one OpenBao HTTP call. Short on purpose: a hung KMS
#: must degrade a stage, not wedge the pipeline.
DEFAULT_BAO_TIMEOUT = 10.0

#: Column order of a single-setting read. Positional driver rows are zipped
#: against this tuple, so the statement and the tuple must move together.
_SETTING_COLUMNS = (
    "project_id",
    "encryption_enabled",
    "transit_mount",
    "key_name",
    "key_length",
    "algorithm",
    "enforced",
    "latest_key_version",
    "rotated_at",
    "created_at",
    "updated_at",
)

#: Same, plus the joined project NAME the list view renders (the LEFT JOIN keeps
#: rows whose project vanished - a KEK outliving its project row is still
#: somebody's problem to see).
_LIST_COLUMNS = _SETTING_COLUMNS + ("project_name",)

_FIND_SETTING_SQL = (
    "SELECT project_id, encryption_enabled, transit_mount, key_name, "
    "key_length, algorithm, enforced, latest_key_version, rotated_at, "
    "created_at, updated_at FROM project_state_encryption "
    "WHERE project_id = %(project_id)s"
)

_LIST_SETTINGS_SQL = (
    "SELECT pse.project_id, pse.encryption_enabled, pse.transit_mount, "
    "pse.key_name, pse.key_length, pse.algorithm, pse.enforced, "
    "pse.latest_key_version, pse.rotated_at, pse.created_at, pse.updated_at, "
    "p.name AS project_name "
    "FROM project_state_encryption pse "
    "LEFT JOIN projects p ON p.id = pse.project_id "
    "ORDER BY pse.project_id"
)

#: One statement for both "first sighting" and "somebody toggled the switch": a
#: conflict updates the mutable columns and stamps ``updated_at``, leaving
#: ``created_at`` truthful. ``latest_key_version`` travels with it because
#: OpenBao - not this table - owns that counter and the service merely caches it.
_UPSERT_SETTING_SQL = (
    "INSERT INTO project_state_encryption "
    "(project_id, encryption_enabled, transit_mount, key_name, key_length, "
    "algorithm, enforced, latest_key_version) "
    "VALUES (%(project_id)s, %(enabled)s, %(transit_mount)s, %(key_name)s, "
    "%(key_length)s, %(algorithm)s, %(enforced)s, %(latest_key_version)s) "
    "ON CONFLICT (project_id) DO UPDATE SET "
    "encryption_enabled = %(enabled)s, "
    "enforced = %(enforced)s, "
    "latest_key_version = %(latest_key_version)s, "
    "updated_at = CURRENT_TIMESTAMP"
)

#: Rotation writes the SAME coordinates but forces ``rotated_at`` forward.
#: Written as an upsert so rotating a project whose row somehow vanished still
#: tells the truth instead of silently dropping the rotation.
_ROTATE_ROW_SQL = (
    "INSERT INTO project_state_encryption "
    "(project_id, encryption_enabled, transit_mount, key_name, key_length, "
    "algorithm, enforced, latest_key_version, rotated_at) "
    "VALUES (%(project_id)s, TRUE, %(transit_mount)s, %(key_name)s, "
    "%(key_length)s, %(algorithm)s, TRUE, %(latest_key_version)s, "
    "CURRENT_TIMESTAMP) "
    "ON CONFLICT (project_id) DO UPDATE SET "
    "latest_key_version = %(latest_key_version)s, "
    "rotated_at = CURRENT_TIMESTAMP, "
    "updated_at = CURRENT_TIMESTAMP"
)

#: Candidate projects when the provision endpoint is called with no explicit
#: list (same query, same rationale as F2.1: the schema has no soft delete).
_LIST_PROJECT_IDS_SQL = "SELECT id FROM projects ORDER BY id"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class BaoError(RuntimeError):
    """OpenBao refused the call or could not be reached.

    Message text NEVER embeds the token: exceptions end up in tracebacks, log
    aggregators and - occasionally - bug reports.
    """


def _looks_like_already_exists(exc: BaseException) -> bool:
    """True when OpenBao rejected a CREATE because the thing is already there.

    Vault/OpenBao answer 400/500 depending on version with phrasings like
    ``path already in use at transit/`` or ``error making entry``, so the check
    is a substring scan rather than a status-code equality contest.
    """
    lowered = str(exc).lower()
    return "already in use" in lowered or "already exists" in lowered


def _looks_like_permission_denied(exc: BaseException) -> bool:
    """True for a 403 - measured, and surprising: see :meth:`ensure_transit_mount`.

    Against OpenBao 2.6, ``POST /sys/mounts/transit`` on an ALREADY-mounted path
    answers ``403 permission denied`` rather than "path already in use" when the
    caller may not create mounts. Treating that as a hard failure would brick
    provisioning for exactly the least-privilege principals the shipped policy
    describes (they cannot mount, and never need to). The denial is therefore
    treated as "ask the listing instead", and the listing decides.
    """
    lowered = str(exc).lower()
    return "answered 403" in lowered or "permission denied" in lowered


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
    """Is state encryption switched on for THIS process? (``STATE_ENCRYPTION_ENABLED``)."""
    return str(os.environ.get(ENABLED_ENV, "")).strip().lower() in ENABLE_TRUTHY


def openbao_addr() -> str:
    """Address the TOFU CHILD dials, not the API process.

    Fallback chain: ``STATE_ENCRYPTION_OPENBAO_ADDR`` -> ambient ``OPENBAO_ADDR``
    (already exported to the backend/worker containers) -> the storage config's
    ``VAULT_ADDR``. Trailing slashes are stripped so concatenating ``/v1`` can
    never produce ``//v1``.
    """
    raw = str(os.environ.get(ADDR_ENV, "") or "").strip()
    if not raw:
        raw = str(os.environ.get(AMBIENT_ADDR_ENV, "") or "").strip()
    if not raw:
        raw = str(getattr(_storage(), "VAULT_ADDR", "") or "").strip()
    return raw.rstrip("/")


def openbao_token() -> str:
    """Platform token used for the transit calls ("" when none is configured).

    No default and no fallback: guessing a credential would either fail
    obscurely or - worse - succeed against the wrong vault.
    """
    return str(os.environ.get(TOKEN_ENV, "") or "").strip()


def token_present() -> bool:
    """Is there a token to hand the child (and to use ourselves)?"""
    return bool(openbao_token())


def transit_mount() -> str:
    """Transit mount path (no leading/trailing slash), never empty."""
    raw = str(os.environ.get(TRANSIT_MOUNT_ENV, "") or "").strip().strip("/")
    return raw or DEFAULT_TRANSIT_MOUNT


def transit_path(mount: Optional[str] = None) -> str:
    """Engine path spelled the way the ``openbao`` key provider wants it.

    THE SINGLE PLACE this spelling lives (risk note 2 of the F2.2 plan): the
    provider prepends ``/v1`` itself, so the mount must arrive WITH a leading
    slash. Fix it here and every rendered block follows.
    """
    raw = str(mount if mount is not None else transit_mount()).strip().strip("/")
    return f"/{raw}" if raw else "/"


def key_length() -> int:
    """AES key strength in bytes (16/24/32); junk falls back to the default.

    Falling back (instead of raising) is deliberate for a hook body: a typo in
    one environment variable must degrade the key SIZE, not take down every
    tofu stage. The renderer still refuses nonsense, so a bad value can never
    reach HCL unnoticed.
    """
    raw = str(os.environ.get(KEY_LENGTH_ENV, "") or "").strip()
    if not raw:
        return DEFAULT_KEY_LENGTH
    try:
        size = int(raw)
    except ValueError:
        logger.warning(
            "state encryption: %s=%r is not an integer - using %d",
            KEY_LENGTH_ENV,
            raw,
            DEFAULT_KEY_LENGTH,
        )
        return DEFAULT_KEY_LENGTH
    if size not in ALLOWED_KEY_LENGTHS:
        logger.warning(
            "state encryption: %s=%d is not one of %s - using %d",
            KEY_LENGTH_ENV,
            size,
            list(ALLOWED_KEY_LENGTHS),
            DEFAULT_KEY_LENGTH,
        )
        return DEFAULT_KEY_LENGTH
    return size


def enforced_flag() -> bool:
    """Must a workspace REFUSE to run unencrypted? (defaults to YES)."""
    raw = str(os.environ.get(ENFORCED_ENV, "")).strip().lower()
    if not raw:
        return DEFAULT_ENFORCED
    return raw in ENABLE_TRUTHY


def key_name_for(project_ns: str) -> str:
    """Deterministic transit key name for one project namespace.

    Starts from the SAME namespace F2.1 uses for the state key (so a human
    can correlate the two) and then tightens it to the alphabet a transit
    key identifier allows - see :data:`_UNSAFE_KEY_COMPONENT_RE`.
    """
    component = _sanitise_key_component(_sanitise_namespace(project_ns))
    return f"{KEY_NAME_PREFIX}{component}" if component else KEY_NAME_PREFIX[:-1]


def transit_key_type(length: Optional[int] = None) -> str:
    """Master-key TYPE OpenBao expects when creating a project's KEK.

    Always :data:`TRANSIT_KEY_TYPE_AES_GCM`: transit publishes exactly one
    AES-GCM key type (AES-256-GCM, 96-bit nonce), verified against OpenBao 2.6.
    ``length`` is accepted for symmetry/validation only - an unsupported size
    falls back to the default rather than asking OpenBao for a type that does
    not exist (which would fail every provision with an opaque 400).
    """
    size = int(length if length is not None else key_length())
    if size not in ALLOWED_KEY_LENGTHS:
        size = DEFAULT_KEY_LENGTH
    del size  # every admitted length maps onto the single AES-GCM master type
    return TRANSIT_KEY_TYPE_AES_GCM


# ---------------------------------------------------------------------------
# Rendering (PURE - no env, no filesystem, no network)
# ---------------------------------------------------------------------------


def _hcl_quote(value: Any) -> str:
    """Quote an interpolation, escaping backslash/quote so HCL cannot break out."""
    text = "" if value is None else str(value)
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def render_encryption_tf(
    *,
    key_name: str,
    address: str,
    transit_path: str,
    key_length: int,
    algorithm: str = DEFAULT_ALGORITHM,
    enforced: bool = True,
) -> str:
    """Render the generated ``terraform { encryption { … } }`` block.

    PURE FUNCTION (the unit tests lean on that): same arguments in, byte-identical
    HCL out. Contains NO credentials - the ``token`` attribute is omitted on
    purpose and OpenTofu reads ``BAO_TOKEN``/``BAO_ADDR`` from the child
    environment (see the module docstring).

    Keyword-only. The parameter intentionally SHARES the name of the
    :func:`transit_path` helper (it carries the value that helper computes):
    this function is PURE and never calls it, so the shadowing stays inside
    this frame and callers keep the natural spelling.
    """
    if int(key_length) not in ALLOWED_KEY_LENGTHS:
        raise ValueError(
            f"key_length must be one of {list(ALLOWED_KEY_LENGTHS)} bytes, "
            f"got {key_length!r}"
        )
    algo = str(algorithm or "").strip().lower()
    if algo not in ALLOWED_ALGORITHMS:
        raise ValueError(
            f"algorithm must be one of {list(ALLOWED_ALGORITHMS)}, got {algorithm!r}"
        )
    enforce_literal = "true" if enforced else "false"
    return (
        "terraform {\n"
        "  encryption {\n"
        '    key_provider "openbao" "iacgenie_state" {\n'
        f"      key_name            = {_hcl_quote(key_name)}\n"
        # NOT a secret: an address is routing information. Rendering it keeps
        # the block readable and debuggable; the token is the sensitive half.
        f"      address             = {_hcl_quote(address)}\n"
        f"      transit_engine_path = {_hcl_quote(transit_path)}\n"
        f"      key_length          = {int(key_length)}\n"
        "    }\n"
        f'    method "{algo}" "iacgenie_state" {{\n'
        "      keys = key_provider.openbao.iacgenie_state\n"
        "    }\n"
        "    state {\n"
        f"      enforced = {enforce_literal}\n"
        f"      method   = method.{algo}.iacgenie_state\n"
        "    }\n"
        "    plan {\n"
        f"      enforced = {enforce_literal}\n"
        f"      method   = method.{algo}.iacgenie_state\n"
        "    }\n"
        "  }\n"
        "}\n"
    )


def _sanitise_namespace(value: Any) -> str:
    """Collapse anything unusable in a namespace (traversal included)."""
    text = str(value or "").strip().strip("/")
    text = _UNSAFE_NAMESPACE_RE.sub("-", text)
    return text.strip(".") or ""


def _sanitise_key_component(value: Any) -> str:
    """Collapse a namespace into something safe as a transit key identifier."""
    text = _UNSAFE_KEY_COMPONENT_RE.sub("-", str(value or "").strip())
    text = _REDUNDANT_SEPARATOR_RE.sub("-", text)
    return text.strip("-.") or ""


# ---------------------------------------------------------------------------
# OpenBao transport (stdlib urllib - the house pattern, no hvac dependency)
# ---------------------------------------------------------------------------


def _bao_request(
    method: str,
    path: str,
    *,
    addr: str,
    token: str,
    payload: Optional[dict] = None,
    timeout: float = DEFAULT_BAO_TIMEOUT,
) -> dict:
    """One authenticated call against the OpenBao HTTP API.

    Raises :class:`BaoError` on any non-2xx answer or transport fault - callers
    translate that into an honest ``False`` rather than a fabricated success.
    The token travels in a HEADER only (never argv, never a URL query string).
    """
    url = f"{str(addr or '').rstrip('/')}/v1{path if str(path).startswith('/') else '/' + str(path)}"
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Vault-Token"] = str(token)
    request = urllib.request.Request(
        url, data=body, headers=headers, method=str(method).upper()
    )
    try:
        with urllib.request.urlopen(request, timeout=float(timeout)) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            raw_body = exc.read()
            if raw_body:
                parsed = json.loads(raw_body.decode("utf-8", "replace"))
                errors = parsed.get("errors") if isinstance(parsed, dict) else None
                if isinstance(errors, list) and errors:
                    detail = "; ".join(str(item) for item in errors)
                elif isinstance(parsed, dict):
                    detail = json.dumps(parsed)[:200]
        except Exception:  # noqa: BLE001 - the status code is the useful part
            pass
        raise BaoError(
            f"OpenBao {request.method} {path} answered {exc.code}"
            + (f": {detail}" if detail else "")
        ) from exc
    except Exception as exc:  # noqa: BLE001 - transport faults are BaoErrors too
        raise BaoError(f"OpenBao {request.method} {path} unreachable: {exc}") from exc

    if not raw:
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8", "replace"))
    except ValueError as exc:
        raise BaoError(f"OpenBao {request.method} {path} returned non-JSON") from exc
    return parsed if isinstance(parsed, dict) else {}


def _latest_key_version(info: Dict[str, Any]) -> int:
    """Authoritative ``latest_version`` out of a ``GET /transit/keys/<name>`` body."""
    data = info.get("data") if isinstance(info.get("data"), dict) else {}
    try:
        return int(data.get("latest_version") or 1)
    except (TypeError, ValueError):
        return 1


def _mounted_transit_paths(listing: Dict[str, Any]) -> Dict[str, Any]:
    """Flatten ``GET /sys/mounts`` into ``{"transit": {...}}`` keyed without slashes."""
    data = listing.get("data") if isinstance(listing.get("data"), dict) else {}
    flattened: Dict[str, Any] = {}
    for raw_key, meta in data.items():
        if isinstance(meta, dict):
            flattened[str(raw_key).strip("/")] = meta
    return flattened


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
        logger.warning("state encryption: cannot write %s: %s", path, exc)
        raise


def _append_gitignore(workspace: Path) -> None:
    """Append the generated entries to ``<workspace>/.gitignore`` (creating it).

    Own little helper (NOT shared with F2.1) on purpose: the two hooks own
    different entry tuples and different headers, and coupling them would mean
    editing one feature to ship another. Idempotent by CONTENT, exactly like its
    sibling, so re-running the hook never grows the file.
    """
    path = workspace / ".gitignore"
    existing: List[str] = []
    if path.is_file():
        try:
            existing = path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            logger.debug("state encryption: unreadable .gitignore %s: %s", path, exc)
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
    """True when this sandbox belongs to the VFY-3.x simulated-apply flow."""
    if any((workspace / name).exists() for name in SIM_MARKER_FILENAMES):
        return True
    return _read_session_meta(workspace).get("sim") is True


def _resolve_project_id(workspace: Path, session_id: str) -> str:
    """Project namespace for this sandbox; falls back to the session id.

    Copied from F2.1 so a project's KEK name and its state key ALWAYS derive
    from the same namespace - a divergence here would strand state under a key
    nobody can find again.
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
        logger.debug("db_provider unavailable - state encryption runs without persistence")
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


def _as_bool(value: Any) -> bool:
    """SQL booleans arrive as bool/int depending on the driver; normalise."""
    if isinstance(value, str):
        return value.strip().lower() in ENABLE_TRUTHY
    return bool(value)


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _encryption_view(row: Dict[str, Any]) -> Dict[str, Any]:
    """Public shape of one ``project_state_encryption`` row."""
    return {
        "project_id": str(row.get("project_id") or ""),
        "name": str(row.get("project_name") or ""),
        "enabled": _as_bool(row.get("encryption_enabled")),
        "transit_mount": str(row.get("transit_mount") or transit_mount()),
        "key_name": str(row.get("key_name") or ""),
        "key_length": _as_int(row.get("key_length"), DEFAULT_KEY_LENGTH),
        "algorithm": str(row.get("algorithm") or DEFAULT_ALGORITHM),
        "enforced": _as_bool(row.get("enforced")),
        "latest_key_version": _as_int(row.get("latest_key_version"), 1),
        "rotated_at": row.get("rotated_at"),
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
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


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class StateEncryptionService:
    """Provisioning, rotation and introspection for per-project OpenBao KEKs.

    Split along the process boundary on purpose:

    * :meth:`ensure_workspace_encryption` is SYNCHRONOUS and touches nothing but
      the environment and one sandbox directory - it runs inside the tofu runner
      hook, in the backend, in Celery and in the hardened sidecar alike;
    * everything else (mounting transit, creating/rotating keys, the
      ``project_state_encryption`` rows) is asynchronous and
      database/OpenBao-bound, so it is only ever reached from the API layer.
    """

    # -- the runner hook body ----------------------------------------------

    def ensure_workspace_encryption(self, session_id: str) -> Optional[Dict[str, str]]:
        """Materialise the encryption wiring for one sandbox (THE HOOK BODY).

        Steps (each cheap, each idempotent):

        1. bail out when :data:`ENABLED_ENV` is off, the session id is malformed
           or the sandbox does not exist yet;
        2. bail out for simulated sandboxes (their state is disposable);
        3. bail out - WITH A WARNING - when no token or address is configured:
           an empty ``BAO_TOKEN`` would turn every stage into an opaque crypto
           failure, so staying plaintext is the honest degradation;
        4. resolve the project namespace from ``.iacgenie-tofu.json`` (falling
           back to the session id, exactly as F2.1 does);
        5. regenerate ``iacgenie_encryption.gen.tf`` WHENEVER it is missing or
           differs (a retargeted mount must heal itself on the next stage);
        6. rewrite the ``.iacgenie-encryption.json`` marker;
        7. append the two generated filenames to ``.gitignore``;
        8. return the two-variable ``BAO_TOKEN``/``BAO_ADDR`` overlay.

        Returns ``None`` whenever nothing was wired - the child then runs
        exactly as it did before F2.2.
        """
        if not enabled():
            return None

        sid = str(session_id or "").strip()
        if not _SESSION_ID_RE.fullmatch(sid):
            logger.debug("state encryption: refusing unusual session id %r", session_id)
            return None

        from services.session_meta import session_workspace_root

        workspace = Path(session_workspace_root()) / sid
        if not workspace.is_dir():
            logger.debug("state encryption: no sandbox at %s - skipping", workspace)
            return None
        if _is_sim_workspace(workspace):
            logger.info(
                "state encryption: session=%s is a simulated sandbox - skipping", sid
            )
            return None

        # NO TOKEN => NO ENCRYPTION. Checked BEFORE anything is written so no
        # generated block is left behind to force -reconfigure later.
        token = openbao_token()
        addr = openbao_addr()
        if not token or not addr:
            logger.warning(
                "state encryption: no OpenBao token/address in this process - "
                "session=%s stays UNENCRYPTED",
                sid,
            )
            return None

        project_id = _resolve_project_id(workspace, sid)
        key_name = key_name_for(project_id)
        mount = transit_mount()
        size = key_length()
        hcl = render_encryption_tf(
            key_name=key_name,
            address=addr,
            transit_path=transit_path(mount),
            key_length=size,
            algorithm=DEFAULT_ALGORITHM,
            enforced=enforced_flag(),
        )

        _write_if_changed(workspace / GEN_ENCRYPTION_FILENAME, hcl)
        marker = json.dumps(
            {
                "enabled": True,
                "key_name": key_name,
                "transit_mount": mount,
                "project_id": project_id,
                "algorithm": DEFAULT_ALGORITHM,
                "key_length": size,
                "enforced": enforced_flag(),
            },
            indent=2,
            sort_keys=True,
        )
        _write_if_changed(workspace / MARKER_FILENAME, marker + "\n")
        _append_gitignore(workspace)

        logger.info(
            "state encryption: session=%s wired to transit key %s (mount=%s)",
            sid,
            key_name,
            mount,
        )
        return {CHILD_TOKEN_ENV: token, CHILD_ADDR_ENV: addr}

    # -- provisioning (API-facing, OpenBao + database) ----------------------

    async def provision(self, project_ids: Optional[List[str]] = None) -> bool:
        """Ensure the transit mount, create every key and upsert the rows.

        Called by ``POST /api/state/backends/encryption/provision``. Never
        raises: an OpenBao outage answers ``False`` and leaves the caller to
        report it honestly (rule 1 - never fake success). Ordering matters:
        the MOUNT first, because every key call below assumes it exists.
        """
        mount = transit_mount()
        if not await self.ensure_transit_mount():
            logger.error(
                "state encryption: transit mount %r is not usable - aborting", mount
            )
            return False

        wanted = (
            [str(pid).strip() for pid in project_ids if str(pid or "").strip()]
            if project_ids is not None
            else await self._all_project_ids()
        )
        rows_ok = True
        for project_id in wanted:
            # ensure_key both proves the key exists in OpenBao AND persists the
            # row describing it, so a partial outage cannot leave a key without
            # bookkeeping (nor a row without a key).
            if not await self.ensure_key(project_id):
                rows_ok = False
        if not rows_ok:
            logger.warning(
                "state encryption: mount %s ready but some project keys/rows "
                "did not land",
                mount,
            )
            return False
        logger.info(
            "state encryption: provisioned keys for %d project(s) on mount %s",
            len(wanted),
            mount,
        )
        return True

    async def ensure_transit_mount(self) -> bool:
        """Enable the transit engine, tolerating one that is already mounted.

        Fresh OpenBao installations have no transit mount, so this tries to
        create it and treats "path already in use" as SUCCESS only after
        confirming (via ``GET /sys/mounts``) that the occupant really is a
        transit engine - blindly accepting the error would let a KV mount named
        ``transit`` masquerade as a KMS and poison every key call downstream.
        """
        addr = openbao_addr()
        token = openbao_token()
        mount = transit_mount()
        if not addr or not token:
            logger.warning(
                "state encryption: cannot mount transit - no address/token configured"
            )
            return False
        try:
            _bao_request(
                "POST",
                f"/sys/mounts/{mount}",
                addr=addr,
                token=token,
                payload={"type": "transit"},
            )
            logger.info("state encryption: enabled transit mount %r", mount)
            return True
        except BaoError as exc:
            if _looks_like_already_exists(exc):
                logger.info(
                    "state encryption: transit mount %r already enabled", mount
                )
            elif _looks_like_permission_denied(exc):
                # Common for a least-privilege principal on an existing mount:
                # settling this by LISTING is the honest move, not by guessing.
                logger.debug(
                    "state encryption: may not enable mount %r (%s) - verifying "
                    "through the mount listing",
                    mount,
                    exc,
                )
            else:
                logger.error("state encryption: cannot enable transit mount: %s", exc)
                return False
        # Already there (or merely unverifiable): prove it is the RIGHT thing
        # before believing it.
        try:
            listing = _bao_request("GET", "/sys/mounts", addr=addr, token=token)
        except BaoError as probe_exc:
            logger.error("state encryption: cannot inspect mounts: %s", probe_exc)
            return False
        mounted = _mounted_transit_paths(listing).get(mount)
        if not isinstance(mounted, dict):
            logger.error(
                "state encryption: %r is taken by something that is not a mount", mount
            )
            return False
        if str(mounted.get("type") or "") != "transit":
            logger.error(
                "state encryption: %r is occupied by a %r mount, not transit",
                mount,
                mounted.get("type"),
            )
            return False
        logger.info("state encryption: transit mount %r already present", mount)
        return True

    async def ensure_key(self, project_id: str) -> bool:
        """Create the project's transit key (or adopt one that already exists).

        Idempotent by design: provisioning twice, or provisioning a project
        whose key an operator created by hand, converges instead of failing.
        The authoritative ``latest_version`` is read back from OpenBao and
        cached in the row - OpenBao stays the source of truth.
        """
        pid = str(project_id or "").strip()
        if not pid:
            return False
        addr = openbao_addr()
        token = openbao_token()
        if not addr or not token:
            logger.warning(
                "state encryption: cannot create a key - no address/token configured"
            )
            return False

        key_name = key_name_for(pid)
        size = key_length()
        try:
            _bao_request(
                "POST",
                f"/transit/keys/{key_name}",
                addr=addr,
                token=token,
                payload={"type": transit_key_type(size)},
            )
            logger.info("state encryption: created transit key %s", key_name)
        except BaoError as exc:
            if not _looks_like_already_exists(exc):
                logger.error("state encryption: cannot create key %s: %s", key_name, exc)
                return False
            logger.info("state encryption: transit key %s already exists", key_name)

        try:
            info = _bao_request("GET", f"/transit/keys/{key_name}", addr=addr, token=token)
        except BaoError as exc:
            logger.error("state encryption: cannot read back key %s: %s", key_name, exc)
            return False

        version = _latest_key_version(info)
        if not await self.upsert_project_setting(
            pid, enabled=True, latest_key_version=version
        ):
            return False
        return True

    async def rotate_key(self, project_id: str) -> bool:
        """Rotate one project's KEK; older versions stay DECRYPTABLE.

        Transit keeps the full key history, so rotation is backward compatible:
        state written under v1 still reads, and the next plan/apply rewrites it
        under the new version. Automatic re-encryption of existing state is
        deliberately NOT attempted here (see the runbook, §4).
        """
        pid = str(project_id or "").strip()
        if not pid:
            return False
        addr = openbao_addr()
        token = openbao_token()
        if not addr or not token:
            logger.warning(
                "state encryption: cannot rotate - no address/token configured"
            )
            return False

        key_name = key_name_for(pid)
        try:
            _bao_request(
                "POST",
                f"/transit/keys/{key_name}/rotate",
                addr=addr,
                token=token,
            )
        except BaoError as exc:
            logger.error("state encryption: cannot rotate key %s: %s", key_name, exc)
            return False

        try:
            info = _bao_request("GET", f"/transit/keys/{key_name}", addr=addr, token=token)
        except BaoError as exc:
            logger.error("state encryption: cannot read back rotated key: %s", exc)
            return False

        version = _latest_key_version(info)
        adapter = _adapter()
        if adapter is None:
            # Rotated in OpenBao but unrecordable: say so rather than pretend.
            logger.warning(
                "state encryption: key %s rotated but no database to record it", key_name
            )
            return False
        try:
            await _query(
                adapter,
                _ROTATE_ROW_SQL,
                {
                    "project_id": pid,
                    "transit_mount": transit_mount(),
                    "key_name": key_name,
                    "key_length": key_length(),
                    "algorithm": DEFAULT_ALGORITHM,
                    "latest_key_version": version,
                },
                write=True,
            )
        except Exception as exc:  # noqa: BLE001 - one bad row must not raise
            logger.warning(
                "state encryption: cannot stamp rotation for %s: %s", pid, exc
            )
            return False
        logger.info("state encryption: rotated key %s to v%d", key_name, version)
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
            logger.warning("state encryption: cannot list projects: %s", exc)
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
        return _encryption_view(_row_to_dict(rows[0]))

    async def upsert_project_setting(
        self,
        project_id: str,
        *,
        enabled: bool,
        latest_key_version: Optional[int] = None,
    ) -> bool:
        """Persist one project's encryption row (the provisioning path).

        Distinct from :meth:`set_project_setting` because provisioning writes a
        KNOWN-GOOD quadruple and must survive a single bad row: a project that
        cannot be written is logged and skipped while the remaining ones land.
        """
        pid = str(project_id or "").strip()
        adapter = _adapter()
        if adapter is None or not pid:
            return False
        existing = await self.get_project_setting(pid)
        try:
            await _query(
                adapter,
                _UPSERT_SETTING_SQL,
                {
                    "project_id": pid,
                    "enabled": bool(enabled),
                    "transit_mount": str(
                        existing.get("transit_mount") or transit_mount()
                    ),
                    "key_name": str(existing.get("key_name") or key_name_for(pid)),
                    "key_length": _as_int(
                        existing.get("key_length"), key_length()
                    ),
                    "algorithm": str(
                        existing.get("algorithm") or DEFAULT_ALGORITHM
                    ),
                    "enforced": bool(
                        existing.get("enforced", enforced_flag())
                    ),
                    "latest_key_version": _as_int(
                        latest_key_version,
                        _as_int(existing.get("latest_key_version"), 1),
                    ),
                },
                write=True,
            )
        except Exception as exc:  # noqa: BLE001 - one bad row must not abort the rest
            logger.warning("state encryption: cannot upsert row for %s: %s", pid, exc)
            return False
        return True

    async def set_project_setting(
        self, project_id: str, *, enabled: bool, enforced: Optional[bool]
    ) -> Dict[str, Any]:
        """Flip the switch and/or the enforcement flag; returns the fresh row.

        Without a database there is nothing to persist, so the answer is ``{}``
        and the caller reports 503 rather than claiming a change it cannot prove.
        """
        pid = str(project_id or "").strip()
        adapter = _adapter()
        if adapter is None or not pid:
            return {}
        existing = await self.get_project_setting(pid)
        kept_enforced = (
            bool(existing.get("enforced")) if existing else enforced_flag()
        )
        await _query(
            adapter,
            _UPSERT_SETTING_SQL,
            {
                "project_id": pid,
                "enabled": bool(enabled),
                "transit_mount": str(existing.get("transit_mount") or transit_mount()),
                "key_name": str(existing.get("key_name") or key_name_for(pid)),
                "key_length": _as_int(existing.get("key_length"), key_length()),
                "algorithm": str(existing.get("algorithm") or DEFAULT_ALGORITHM),
                "enforced": bool(kept_enforced if enforced is None else enforced),
                "latest_key_version": _as_int(
                    existing.get("latest_key_version"), 1
                ),
            },
            write=True,
        )
        row = await self.get_project_setting(pid)
        return row or {
            "project_id": pid,
            "name": "",
            "enabled": bool(enabled),
            "transit_mount": transit_mount(),
            "key_name": key_name_for(pid),
            "key_length": key_length(),
            "algorithm": DEFAULT_ALGORITHM,
            "enforced": bool(enforced_flag() if enforced is None else enforced),
            "latest_key_version": 1,
            "rotated_at": None,
            "created_at": None,
            "updated_at": None,
        }

    async def list_encryption(self) -> List[Dict[str, Any]]:
        """Every provisioned project row, joined with the project name."""
        adapter = _adapter()
        if adapter is None:
            return []
        result = await _query(adapter, _LIST_SETTINGS_SQL, {})
        return [
            _encryption_view(_row_to_dict(row, _LIST_COLUMNS))
            for row in _rows_of(result)
        ]

    async def describe_encryption(self, project_id: str) -> Optional[Dict[str, Any]]:
        """Row + LIVE probe for one project, or ``None`` when nothing is provisioned.

        OpenBao is authoritative for ``latest_key_version``: the cached column is
        only a display convenience, so a stale row never misleads an operator
        about which version is currently protecting new writes. When OpenBao is
        unreachable the probe reports ``openbao_reachable: false`` rather than
        echoing the cache as though it had been verified.
        """
        pid = str(project_id or "").strip()
        row = await self.get_project_setting(pid)
        if not row:
            return None
        mount = str(row.get("transit_mount") or transit_mount())
        key_name = str(row.get("key_name") or key_name_for(pid))
        probe = await asyncio.to_thread(
            _probe_key, key_name, row.get("latest_key_version")
        )
        return {
            "project_id": pid,
            "name": str(row.get("name") or ""),
            "enabled": bool(row.get("enabled")),
            "enforced": bool(row.get("enforced")),
            "algorithm": str(row.get("algorithm") or DEFAULT_ALGORITHM),
            "key_name": key_name,
            "transit_mount": mount,
            "transit_path": transit_path(mount),
            "key_length": _as_int(row.get("key_length"), DEFAULT_KEY_LENGTH),
            "latest_key_version": probe["latest_key_version"],
            "rotated_at": row.get("rotated_at"),
            "openbao_reachable": probe["openbao_reachable"],
            "key_exists": probe["key_exists"],
        }


def _probe_key(key_name: str, cached_version: Any) -> Dict[str, Any]:
    """SYNCHRONOUS liveness probe run in a thread by :meth:`describe_encryption`.

    Reports what OpenBao actually says. A refusal (sealed vault, expired token,
    revoked ACL) is indistinguishable from "unreachable" on purpose: both mean
    "we could not verify", and pretending otherwise would reassure an operator
    about protection that is not demonstrably in place.
    """
    answer = {
        "openbao_reachable": False,
        "key_exists": False,
        "latest_key_version": _as_int(cached_version, 1),
    }
    addr = openbao_addr()
    token = openbao_token()
    if not addr or not token:
        return answer
    try:
        info = _bao_request("GET", f"/transit/keys/{key_name}", addr=addr, token=token)
    except BaoError as exc:
        logger.debug("state encryption: probe of %s failed: %s", key_name, exc)
        return answer
    answer["openbao_reachable"] = True
    answer["key_exists"] = True
    answer["latest_key_version"] = _latest_key_version(info)
    return answer


# Singleton used by the routers and the runner-hook installer.
state_encryption_service = StateEncryptionService()
