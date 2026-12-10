# SPDX-License-Identifier: MPL-2.0
"""Org -> database-engine routing: shared RLS by default, dedicated by choice (P5.8).

THE QUESTION THIS ANSWERS
-------------------------
Every request, task and repository eventually asks one question: *which
PostgreSQL do my rows live in?* Until P5.8 the answer had exactly one value -
the process-wide shared engine, separated between tenants by the RLS policies of
migration 043. F8's research concluded that shape is right for the mass market
but wrong for enterprises that buy PHYSICAL isolation (their own instance, their
own backup window, their own resize): "shared RLS for the mass, dedicated DB for
enterprise/BYOK".

So the answer became data. :table:`org_engines` (migration 049) holds one row
per organisation::

    org_id | engine_kind ('shared'|'dedicated') | dsn_ref | status | created_at

and this module turns that row into a connection target. Everything else - the
org-context middleware, ``db.tenant_scope``, ``db.db_provider`` - asks here and
gets an :class:`EngineTarget` back. Nobody else reads the table.

THE DSN IS NEVER IN THE DATABASE
--------------------------------
``dsn_ref`` is a POINTER (``openbao:secret/data/org-engines/acme#dsn``), not a
connection string, because a DSN carries username AND password and the registry
is replicated, dumped and screenshotted. The credential is fetched from the
secret store at resolution time using the same OpenBao/KV conventions the rest
of the platform uses (address + token from the environment, ``X-Vault-Token`` in
a HEADER, never argv - see :mod:`services.state_encryption`). Three belts:

* migration 049 has a CHECK constraint refusing any ``dsn_ref`` containing
  ``://``;
* :func:`parse_secret_ref` REFUSES a value that looks like a DSN even if the
  constraint is somehow absent (older database, hand-inserted row);
* the resolved DSN lives only in memory, is ``repr=False`` on the target and is
  masked in every log line and metric label.

FAILURES FALL BACK TO SHARED, LOUDLY
------------------------------------
A dedicated engine that cannot be reached must not take the platform down, and
must not quietly pretend to be somewhere else either. When the secret is
missing, the row is not ``active``, the probe fails or the driver is unusable,
:func:`resolve`/:func:`engine_for` return the SHARED target and bump
:data:`ENGINE_ROUTING_FALLBACK_TOTAL` plus a WARNING log naming the reason.
Shared RLS still isolates that tenant correctly - falling back is a latency and
capacity regression, never a security one. Silence would be the dangerous
choice: an org silently riding shared hardware believes it is isolated.

CACHING SAFELY
--------------
Resolutions are cached because a per-request registry query is waste, and the
cache is keyed through :func:`utils.cache_keys.cache_key` so every entry is
org-prefixed (``org:<id>:engines:...``) and a tenant purge can enumerate it
exactly. Positive entries live ``ENGINE_ROUTE_CACHE_TTL_SECONDS`` (default 300s);
MISSES and failures live shorter (:data:`DEFAULT_MISS_TTL_SECONDS`, 15s) so a
transient secret-store blip heals quickly while still not being hammered - those
two are constants, not knobs, because a debounce nobody can tune is a debounce
nobody sets to zero. Registration changes call :func:`invalidate`.

LICENSING (F9.4)
----------------
Dedicated capacity is an enterprise entitlement. Per the license-guard
philosophy (``middleware/license_guard.py``: warn-only unless an operator opts
in), an install WITHOUT the entitlement still routes dedicated rows but logs a
WARNING and counts :data:`ENGINE_DEDICATED_UNLICENSED_TOTAL`. Set
``ENGINE_DEDICATED_LICENSE_ENFORCED=true`` to make the same condition a HARD
gate that falls back to shared instead.

SCOPE (deliberate)
------------------
Routing decides the CONNECTION TARGET. It does not migrate data, does not
provision databases (``scripts/provision_dedicated_db.sh`` does that) and does
not relax RLS: a dedicated database is migrated by the same alembic chain, so
the 043 policies still stand there as defence in depth. Moving an org between
engines is an OPERATIONAL act with a dump/restore behind it, not a flag flip -
see ``docs/HYBRID-TENANCY.md``.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple

from prometheus_client import Counter

from utils.cache_keys import cache_key

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

#: Mass-market engine: the process-wide pool, separated by RLS (migration 043).
ENGINE_SHARED = "shared"

#: Enterprise engine: one PostgreSQL per organisation, addressed by secret ref.
ENGINE_DEDICATED = "dedicated"

#: Lifecycle of a registry row. Only ACTIVE rows are routable.
STATUS_PROVISIONING = "provisioning"
STATUS_ACTIVE = "active"
STATUS_RETIRED = "retired"

#: Cache namespace for resolutions (third segment of the org-prefixed key).
CACHE_NAMESPACE = "engines"

#: Seconds a successful resolution stays trusted. Bounds staleness after an
#: operator repoints an org; short enough that a rollback propagates promptly.
DEFAULT_CACHE_TTL_SECONDS = 300.0

#: Seconds a MISS or FAILURE stays remembered. Unknown orgs and broken secret
#: refs are re-checked soon, so neither a new registration nor a healed
#: secret-store outage waits five minutes - but neither is retried per request.
DEFAULT_MISS_TTL_SECONDS = 15.0

#: Seconds a failed dedicated probe stays remembered before retrying.
DEFAULT_PROBE_VERDICT_TTL_SECONDS = 30.0

#: Connect timeout (seconds) applied to the dedicated-engine reachability probe.
DEFAULT_PROBE_TIMEOUT_SECONDS = 3.0

#: Entitlement name an F9.4 grant must carry for dedicated capacity.
DEFAULT_LICENSE_FEATURE = "dedicated-db"

#: Default OpenBao KV v2 mount holding engine pointers.
DEFAULT_KV_MOUNT = "secret"

#: Reasons recorded on :data:`ENGINE_ROUTING_FALLBACK_TOTAL`.
FALLBACK_DISABLED = "router-disabled"
FALLBACK_UNKNOWN_ORG = "unknown-org"
FALLBACK_NO_ROW = "no-registry-row"
FALLBACK_NOT_ACTIVE = "status-not-active"
FALLBACK_SECRET_MISSING = "secret-ref-empty"
FALLBACK_SECRET_UNRESOLVED = "secret-unresolved"
FALLBACK_REF_IS_DSN = "ref-is-a-dsn"
FALLBACK_UNREACHABLE = "dedicated-unreachable"
FALLBACK_LICENSE_DENIED = "license-denied"
FALLBACK_NO_DSN = "no-dsn"

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})


class EngineRouterError(RuntimeError):
    """Base class for routing failures that callers are expected to handle."""


class SecretRefRejected(EngineRouterError):
    """Raised when a registry ``dsn_ref`` is not a usable secret pointer."""


# ---------------------------------------------------------------------------
# Metrics - the "loud" half of "fall back loudly"
# ---------------------------------------------------------------------------

ENGINE_ROUTING_DECISIONS_TOTAL = Counter(
    "engine_routing_decisions_total",
    "Engine resolutions by engine kind and how the decision was reached",
    ["engine", "outcome"],
)

#: THE alarm metric: every time an org wanted dedicated hardware and got the
#: shared pool instead. Non-zero and rising means an enterprise tenant is not
#: where its contract says it is.
ENGINE_ROUTING_FALLBACK_TOTAL = Counter(
    "engine_routing_fallback_total",
    "Dedicated-target resolutions that fell back to the shared engine, by reason",
    ["reason"],
)

ENGINE_SECRET_RESOLUTION_TOTAL = Counter(
    "engine_secret_resolution_total",
    "Secret-store fetches for engine DSN refs, by result",
    ["result"],
)

ENGINE_DEDICATED_PROBE_TOTAL = Counter(
    "engine_dedicated_probe_total",
    "Reachability probes of dedicated engines, by result",
    ["result"],
)

ENGINE_DEDICATED_UNLICENSED_TOTAL = Counter(
    "engine_dedicated_unlicensed_total",
    "Dedicated resolutions served without the F9.4 entitlement (warn-only)",
)

ENGINE_ROUTING_CACHE_TOTAL = Counter(
    "engine_routing_cache_total",
    "Resolution cache lookups, by result",
    ["result"],
)


# ---------------------------------------------------------------------------
# Environment knobs (read at CALL time, state_encryption style)
# ---------------------------------------------------------------------------

ENABLED_ENV = "ENGINE_ROUTER_ENABLED"
CACHE_TTL_ENV = "ENGINE_ROUTE_CACHE_TTL_SECONDS"
ADDR_ENV = "ENGINE_ROUTER_OPENBAO_ADDR"
TOKEN_ENV = "ENGINE_ROUTER_OPENBAO_TOKEN"
KV_MOUNT_ENV = "ENGINE_KV_MOUNT"
LICENSE_FEATURE_ENV = "ENGINE_DEDICATED_LICENSE_FEATURE"
LICENSE_ENFORCED_ENV = "ENGINE_DEDICATED_LICENSE_ENFORCED"

#: Ambient fallbacks honoured before giving up on an OpenBao endpoint.
AMBIENT_ADDR_ENVS = ("OPENBAO_ADDR", "VAULT_ADDR")
AMBIENT_TOKEN_ENVS = ("OPENBAO_TOKEN", "VAULT_TOKEN")


def _flag(name: str, default: bool) -> bool:
    raw = str(os.environ.get(name, "") or "").strip().lower()
    if not raw:
        return default
    return raw in _TRUE_VALUES


def _number(name: str, default: float) -> float:
    raw = str(os.environ.get(name, "") or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        logger.warning("engine_router: %s=%r is not numeric - using %.1f", name, raw, default)
        return default
    return value if value >= 0 else default


def enabled() -> bool:
    """Is routing consulted at all? On by default: every row is ``shared``."""
    return _flag(ENABLED_ENV, True)


def cache_ttl() -> float:
    return _number(CACHE_TTL_ENV, DEFAULT_CACHE_TTL_SECONDS)


def miss_ttl() -> float:
    """How long a MISS or FAILURE is remembered (constant, not a knob).

    Deliberately not configurable: it is a debounce, and exposing a debounce as
    configuration invites someone to set it to zero and turn every request into
    a registry query plus a secret-store call.
    """
    return DEFAULT_MISS_TTL_SECONDS


def probe_verdict_ttl() -> float:
    """How long a failed reachability verdict stands before retrying."""
    return DEFAULT_PROBE_VERDICT_TTL_SECONDS


def probe_timeout() -> float:
    """Connect timeout (seconds) for the dedicated reachability probe."""
    return DEFAULT_PROBE_TIMEOUT_SECONDS


def kv_mount() -> str:
    raw = str(os.environ.get(KV_MOUNT_ENV, "") or "").strip().strip("/")
    return raw or DEFAULT_KV_MOUNT


def license_feature() -> str:
    raw = str(os.environ.get(LICENSE_FEATURE_ENV, "") or "").strip()
    return raw or DEFAULT_LICENSE_FEATURE


def license_enforced() -> bool:
    """Hard-gate dedicated capacity on the entitlement (default: warn only)."""
    return _flag(LICENSE_ENFORCED_ENV, False)


# ---------------------------------------------------------------------------
# The resolution result
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EngineTarget:
    """Which engine serves one org, and how that was decided.

    Immutable on purpose: a target is a DECISION made at a moment, and letting
    a caller mutate the object another coroutine is holding is how routing
    decisions start disagreeing with the registry.

    ``dsn`` is deliberately ``repr=False`` - a stray ``%r`` in a log formatter
    must not print a credential. Use :meth:`masked_dsn` for diagnostics.
    """

    org_id: Optional[str]
    engine_kind: str = ENGINE_SHARED
    #: ``registry`` | ``default`` | ``fallback`` - provenance of the decision.
    source: str = "default"
    #: Human/machine reason, also the metric label on fallbacks.
    reason: str = ""
    #: Secret pointer (never a DSN). None for shared targets.
    dsn_ref: Optional[str] = None
    #: Resolved connection string. Present only for dedicated targets.
    dsn: Optional[str] = field(default=None, repr=False)
    #: Whether the F9.4 grant carries the dedicated entitlement.
    entitled: bool = True

    @property
    def is_dedicated(self) -> bool:
        return self.engine_kind == ENGINE_DEDICATED

    @property
    def fell_back(self) -> bool:
        """True when a DEDICATED intent ended up on the shared engine.

        Narrow on purpose: an org whose registry row says ``shared`` did not fall
        back, it was routed. Only ``source == 'fallback'`` means the platform
        wanted dedicated hardware and could not have it - the condition the
        fallback metric and the paging rule care about.
        """
        return self.source == "fallback"

    def masked_dsn(self) -> str:
        """Credential-free rendering of the DSN, safe for logs and issues."""
        return mask_dsn(self.dsn) if self.dsn else ""

    def as_dict(self) -> Dict[str, Any]:
        """Serialisable view for APIs/logs. Contains NO secret material."""
        return {
            "org_id": self.org_id,
            "engine_kind": self.engine_kind,
            "source": self.source,
            "reason": self.reason,
            "dsn_ref": self.dsn_ref,
            "entitled": self.entitled,
            "dedicated": self.is_dedicated,
        }


def mask_dsn(dsn: Optional[str]) -> str:
    """Render a DSN with its userinfo stripped (``postgresql://***@host:5432/db``).

    Host and database name are operationally essential when debugging routing;
    the password absolutely is not.
    """
    text = str(dsn or "")
    if "://" not in text:
        return "***" if text else ""
    scheme, _, remainder = text.partition("://")
    if "@" not in remainder:
        return f"{scheme}://{remainder}"
    credentials, _, hostpart = remainder.rpartition("@")
    user = credentials.split(":", 1)[0].strip()
    principal = f"[{user}:***]" if user else "[***]"
    return f"{scheme}://{principal}@{hostpart}"


# ---------------------------------------------------------------------------
# Resolution cache (org-prefixed keys, bounded lifetimes)
# ---------------------------------------------------------------------------


class _TTLCache:
    """Tiny thread-safe TTL map. Values are ``(expiry_monotonic, payload)``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: Dict[str, Tuple[float, Any]] = {}

    def get(self, key: str) -> Any:
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expiry, payload = entry
            if expiry <= now:
                del self._entries[key]
                return None
            return payload

    def put(self, key: str, payload: Any, ttl: float) -> None:
        if ttl <= 0:
            return
        with self._lock:
            self._entries[key] = (time.monotonic() + ttl, payload)

    def discard(self, key: str) -> None:
        with self._lock:
            self._entries.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


_targets = _TTLCache()
_probe_verdicts = _TTLCache()
_engines: Dict[Tuple[str, bool], Any] = {}
_session_factories: Dict[Tuple[str, bool, int], Any] = {}
_engines_lock = threading.Lock()


def _target_key(org_id: Any) -> Optional[str]:
    """Org-prefixed cache key, or None when there is no tenant to key on.

    Returning None (rather than passing an empty org to :func:`cache_key`, which
    rightly refuses it) keeps tenant-less requests out of the cache entirely:
    an unscoped key is the leak this module must not introduce.
    """
    if org_id is None or str(org_id).strip() == "":
        return None
    return cache_key(org_id, CACHE_NAMESPACE, "route")


def invalidate(org_id: Any) -> None:
    """Forget a cached resolution (call after repointing or retiring a row)."""
    key = _target_key(org_id)
    if key:
        _targets.discard(key)
    _probe_verdicts.discard(str(org_id or ""))
    with _engines_lock:
        for flavour in (True, False):
            _engines.pop((str(org_id or ""), flavour), None)
        for ident in [key for key in _session_factories if key[0] == str(org_id or "")]:
            _session_factories.pop(ident, None)


def reset_cache() -> None:
    """Drop every cached resolution/target - test and shutdown hygiene."""
    _targets.clear()
    _probe_verdicts.clear()
    with _engines_lock:
        _engines.clear()
        _session_factories.clear()


# ---------------------------------------------------------------------------
# Registry access
# ---------------------------------------------------------------------------

_REGISTRY_SQL = """
SELECT engine_kind, dsn_ref, status
FROM org_engines
WHERE org_id::text = :org_id
"""


def _registry_engine() -> Any:
    """The platform engine that OWNS the registry (never a dedicated one).

    Chicken-and-egg: the registry decides where to connect, so it can only ever
    live on the shared engine. Delegates to the same preference order the RLS
    scope uses so both layers agree on what "shared" means.
    """
    from db.tenant_scope import shared_engine

    return shared_engine(async_pref=False)


def registry_available() -> bool:
    """Is there a registry to consult? PostgreSQL only, like RLS itself.

    SQLite (ordinary unit tests, dev sandboxes) has no ``org_engines`` table and
    no dedicated engines by definition, so answering "shared" WITHOUT touching
    the database keeps those environments free of pointless connection attempts.
    """
    try:
        engine = _registry_engine()
    except Exception:  # noqa: BLE001 - no engine configured is a legitimate "no"
        logger.debug("engine_router: no shared engine available", exc_info=True)
        return False
    dialect = getattr(getattr(engine, "engine", engine), "dialect", None)
    return getattr(dialect, "name", "") == "postgresql"


def registry_row(org_id: Any) -> Optional[Dict[str, Any]]:
    """The registry row for ``org_id``, or None (never raises).

    Comparison is on ``org_id::text`` so the non-UUID placeholders the test
    suites use behave like unknown orgs instead of raising a cast error; the
    column type still enforces UUID on every WRITE.
    """
    if org_id is None or str(org_id).strip() == "":
        return None
    from sqlalchemy import text

    try:
        engine = _registry_engine()
    except Exception:  # noqa: BLE001
        logger.debug("engine_router: registry engine unavailable", exc_info=True)
        return None
    try:
        with engine.connect() as connection:
            row = connection.execute(
                text(_REGISTRY_SQL), {"org_id": str(org_id)}
            ).first()
    except Exception:
        # Missing table (pre-049 database), pool exhaustion, RLS denial: all of
        # them mean "cannot prove a dedicated assignment", which is shared.
        logger.debug("engine_router: registry lookup unavailable", exc_info=True)
        return None
    if row is None:
        return None
    mapping = row._mapping if hasattr(row, "_mapping") else dict(row)
    return {
        "engine_kind": str(mapping.get("engine_kind") or ENGINE_SHARED),
        "dsn_ref": (str(mapping["dsn_ref"]) if mapping.get("dsn_ref") else None),
        "status": str(mapping.get("status") or STATUS_ACTIVE),
    }


# ---------------------------------------------------------------------------
# Secret refs -> DSN (OpenBao/KV, the platform's existing convention)
# ---------------------------------------------------------------------------

#: Marker that distinguishes an explicit ``mount:path#field`` ref from a bare
#: KV path. Accepted spellings, longest prefix first:
#:   openbao:secret/data/org-engines/acme#dsn
#:   bao:secret/data/...#dsn
#:   vault:secret/data/...#dsn
#:   secret/data/org-engines/acme          (bare KV v2 path, implicit "dsn" field)
_SCHEME_MARKERS = ("openbao:", "bao:", "vault:")

#: Substrings that betray a connection string parked in a pointer column.
_DSN_HINTS = ("://", "postgres", "postgresql", "mysql", "mongodb")


def parse_secret_ref(ref: Any) -> Tuple[str, str]:
    """Split a registry pointer into ``(api_path, field)``.

    Raises :class:`SecretRefRejected` for anything that smells like a DSN: the
    registry stores POINTERS, and accepting a pasted connection string here is
    how a plaintext credential gets into a log line twenty frames downstream.
    """
    text = str(ref or "").strip()
    if not text:
        raise SecretRefRejected("dsn_ref is empty")

    lowered = text.lower()
    if any(hint in lowered for hint in _DSN_HINTS):
        # "postgres" appearing in a KV path would be pathological; refusing is
        # cheaper than discovering the mistake in a connection error.
        raise SecretRefRejected(
            "dsn_ref looks like a connection string - store a secret-store "
            "pointer instead (e.g. openbao:secret/data/org-engines/<org>#dsn)"
        )

    for marker in _SCHEME_MARKERS:
        if lowered.startswith(marker):
            text = text[len(marker):]
            break

    api_path, _, field_name = text.partition("#")
    api_path = api_path.strip().strip("/")
    if not api_path:
        raise SecretRefRejected("dsn_ref carries no secret path")
    mount = kv_mount()
    if not api_path.startswith(f"{mount}/"):
        # Terse spellings ("<name>", "<group>/<name>") are qualified with the
        # configured mount and the KV v2 ``data/`` segment. A path that already
        # begins with the mount is left EXACTLY as written - qualification is
        # idempotent, which is what stops a correct pointer from being doubled.
        api_path = f"{mount}/data/{api_path}"
    return api_path, (field_name.strip() or "dsn")


def _openbao_addr() -> str:
    """Endpoint chain: dedicated var -> ambient OpenBao/Vault -> storage config."""
    raw = str(os.environ.get(ADDR_ENV, "") or "").strip()
    if not raw:
        for name in AMBIENT_ADDR_ENVS:
            raw = str(os.environ.get(name, "") or "").strip()
            if raw:
                break
    if not raw:
        try:
            from config.storage_config import storage_config

            raw = str(getattr(storage_config, "VAULT_ADDR", "") or "").strip()
        except Exception:  # noqa: BLE001 - settings absent in bare contexts
            raw = ""
    return raw.rstrip("/")


def _openbao_token() -> str:
    """Token chain: dedicated var -> ambient OpenBao/Vault ("" when unset)."""
    raw = str(os.environ.get(TOKEN_ENV, "") or "").strip()
    if not raw:
        for name in AMBIENT_TOKEN_ENVS:
            raw = str(os.environ.get(name, "") or "").strip()
            if raw:
                break
    return raw


def _kv_request(api_path: str, *, timeout: float = 5.0) -> Dict[str, Any]:
    """One authenticated KV read. Mirrors ``services.state_encryption._bao_request``.

    The token travels in a HEADER only (never argv, never a query string) and
    every fault surfaces as :class:`SecretRefRejected` so callers degrade to the
    shared engine instead of crashing a request.
    """
    addr = _openbao_addr()
    if not addr:
        raise SecretRefRejected("no OpenBao address configured for engine DSN refs")
    token = _openbao_token()
    if not token:
        raise SecretRefRejected("no OpenBao token configured for engine DSN refs")

    url = f"{addr}/v1/{api_path.lstrip('/')}"
    request = urllib.request.Request(url, headers={"X-Vault-Token": token}, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=float(timeout)) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        raise SecretRefRejected(f"secret store answered {exc.code} for engine ref") from exc
    except Exception as exc:  # noqa: BLE001 - transport faults are refusals too
        raise SecretRefRejected(f"secret store unreachable: {exc}") from exc
    try:
        parsed = json.loads(raw.decode("utf-8", "replace")) if raw else {}
    except ValueError as exc:
        raise SecretRefRejected("secret store returned non-JSON") from exc
    return parsed if isinstance(parsed, dict) else {}


def resolve_secret_ref(ref: Any) -> str:
    """Fetch the DSN a registry pointer refers to. Returns the raw connection string.

    Understands both KV layouts the platform meets in the wild: KV v2 nests the
    payload under ``data.data``, KV v1 puts it directly under ``data``.
    """
    api_path, field_name = parse_secret_ref(ref)
    payload = _kv_request(api_path)
    data = payload.get("data")
    inner = data.get("data") if isinstance(data, dict) and isinstance(data.get("data"), dict) else data
    value = ""
    if isinstance(inner, dict):
        value = str(inner.get(field_name) or inner.get("dsn") or "")
    if not value:
        ENGINE_SECRET_RESOLUTION_TOTAL.labels(result="miss").inc()
        raise SecretRefRejected(f"secret ref carries no '{field_name}' value")
    ENGINE_SECRET_RESOLUTION_TOTAL.labels(result="hit").inc()
    return value


# ---------------------------------------------------------------------------
# Licensing (F9.4) - warn-only by default
# ---------------------------------------------------------------------------


def dedicated_entitlement() -> Tuple[bool, str]:
    """Does this install's F9.4 grant include dedicated capacity?

    Returns ``(entitled, reason)``. An uninstallable/unreadable license is
    treated as ENTITLED with reason ``license-unavailable``: losing the license
    file must not evict a paying enterprise off its own database.
    """
    try:
        from services import license_service

        state = license_service.evaluate_now()
    except Exception:  # noqa: BLE001 - licensing is advisory here, never fatal
        return True, "license-unavailable"

    features = {str(item).strip().lower() for item in (getattr(state, "features", None) or [])}
    if not state.licensed:
        return False, "no-license"
    if "*" in features or license_feature().lower() in features:
        return True, "feature-granted"
    return False, "feature-absent"


# ---------------------------------------------------------------------------
# Decision helpers
# ---------------------------------------------------------------------------


def shared_target(org_id: Any, reason: str = "", *, source: str = "default") -> EngineTarget:
    """Neutral SHARED target - the answer when routing cannot say otherwise.

    Public because callers outside this module (the org-context middleware) need
    to represent "shared, for reason X" without constructing the dataclass by
    hand and drifting from the field meanings.
    """
    return EngineTarget(
        org_id=(str(org_id) if org_id else None),
        engine_kind=ENGINE_SHARED,
        source=source,
        reason=reason,
    )


def _remember(key: Optional[str], target: EngineTarget, ttl: float) -> None:
    if key:
        _targets.put(key, target, ttl)


def _record_fallback(reason: str, org_id: Any, detail: str = "") -> None:
    ENGINE_ROUTING_FALLBACK_TOTAL.labels(reason=reason).inc()
    logger.warning(
        "engine_router: org=%s falls back to the SHARED engine (%s)%s",
        org_id,
        reason,
        f" - {detail}" if detail else "",
    )


# ---------------------------------------------------------------------------
# Public resolution API
# ---------------------------------------------------------------------------


def resolve(org_id: Any) -> EngineTarget:
    """Decide which engine serves ``org_id`` (cached, never raises).

    Precedence: disabled router -> shared; no org -> shared (tenant-less
    requests ride the shared pool, exactly as before P5.8); no registry row ->
    shared (UNKNOWN ORG IS SHARED, never an error - a fresh install, a SQLite
    dev box and a not-yet-backfilled org all land here); shared row -> shared;
    dedicated row -> dedicated, subject to status, entitlement and a resolvable
    secret ref.
    """
    if not enabled():
        return shared_target(org_id, FALLBACK_DISABLED)

    key = _target_key(org_id)
    if key is None:
        # No tenant to key on: nothing is cached and nothing is looked up.
        return shared_target(org_id, "no-org-context")

    cached = _targets.get(key)
    if cached is not None:
        ENGINE_ROUTING_CACHE_TOTAL.labels(result="hit").inc()
        return cached
    ENGINE_ROUTING_CACHE_TOTAL.labels(result="miss").inc()

    try:
        row = registry_row(org_id)
    except Exception:  # noqa: BLE001 - a broken registry lookup is a shared answer
        logger.debug("engine_router: registry lookup raised", exc_info=True)
        row = None
    if row is None:
        target = shared_target(org_id, FALLBACK_UNKNOWN_ORG)
        _remember(key, target, miss_ttl())
        ENGINE_ROUTING_DECISIONS_TOTAL.labels(engine=ENGINE_SHARED, outcome="unknown-org").inc()
        return target

    kind = row["engine_kind"]
    status = row["status"]
    ref = row["dsn_ref"]

    if kind != ENGINE_DEDICATED:
        target = EngineTarget(
            org_id=str(org_id),
            engine_kind=ENGINE_SHARED,
            source="registry",
            reason="registry-shared",
        )
        _remember(key, target, cache_ttl())
        ENGINE_ROUTING_DECISIONS_TOTAL.labels(engine=ENGINE_SHARED, outcome="registry").inc()
        return target

    if status != STATUS_ACTIVE:
        _record_fallback(FALLBACK_NOT_ACTIVE, org_id, f"status={status}")
        target = shared_target(org_id, FALLBACK_NOT_ACTIVE, source="fallback")
        _remember(key, target, miss_ttl())
        ENGINE_ROUTING_DECISIONS_TOTAL.labels(
            engine=ENGINE_SHARED, outcome=FALLBACK_NOT_ACTIVE
        ).inc()
        return target

    if not ref:
        _record_fallback(FALLBACK_SECRET_MISSING, org_id, "dedicated row has no dsn_ref")
        target = shared_target(org_id, FALLBACK_SECRET_MISSING, source="fallback")
        _remember(key, target, miss_ttl())
        ENGINE_ROUTING_DECISIONS_TOTAL.labels(
            engine=ENGINE_SHARED, outcome=FALLBACK_SECRET_MISSING
        ).inc()
        return target

    entitled, entitlement_reason = dedicated_entitlement()
    if not entitled:
        ENGINE_DEDICATED_UNLICENSED_TOTAL.inc()
        if license_enforced():
            _record_fallback(FALLBACK_LICENSE_DENIED, org_id, entitlement_reason)
            target = shared_target(org_id, FALLBACK_LICENSE_DENIED, source="fallback")
            _remember(key, target, miss_ttl())
            ENGINE_ROUTING_DECISIONS_TOTAL.labels(
                engine=ENGINE_SHARED, outcome=FALLBACK_LICENSE_DENIED
            ).inc()
            return target
        logger.warning(
            "engine_router: org=%s is routed to a DEDICATED engine but the F9.4 "
            "grant lacks '%s' (%s) - warn-only posture, continuing",
            org_id,
            license_feature(),
            entitlement_reason,
        )

    try:
        dsn = resolve_secret_ref(ref)
    except SecretRefRejected as exc:
        reason = FALLBACK_REF_IS_DSN if "connection string" in str(exc) else FALLBACK_SECRET_UNRESOLVED
        _record_fallback(reason, org_id, str(exc))
        target = shared_target(org_id, reason, source="fallback")
        _remember(key, target, miss_ttl())
        ENGINE_ROUTING_DECISIONS_TOTAL.labels(engine=ENGINE_SHARED, outcome=reason).inc()
        return target

    target = EngineTarget(
        org_id=str(org_id),
        engine_kind=ENGINE_DEDICATED,
        source="registry",
        reason=f"registry-dedicated:{entitlement_reason}",
        dsn_ref=str(ref),
        dsn=dsn,
        entitled=entitled,
    )
    _remember(key, target, cache_ttl())
    ENGINE_ROUTING_DECISIONS_TOTAL.labels(engine=ENGINE_DEDICATED, outcome="registry").inc()
    logger.info(
        "engine_router: org=%s routes to a DEDICATED engine (ref=%s, %s)",
        org_id,
        ref,
        mask_dsn(dsn),
    )
    return target


def route_for_request(org_id: Any) -> EngineTarget:
    """Request-path spelling of :func:`resolve` (used by the org-context hook).

    Separate name so the call site reads as intent, and so the middleware hook
    stays a one-liner that cannot accidentally grow policy of its own.
    """
    return resolve(org_id)


def resolve_for_task(org_id: Any) -> EngineTarget:
    """Celery/background spelling of :func:`resolve`.

    Workers have no JWT, so the org arrives as an explicit task parameter
    (``task.delay(org_id=...)``) and is fed straight in here - the same rule
    :mod:`db.tenant_scope` imposes on tenant pinning.
    """
    return resolve(org_id)


# ---------------------------------------------------------------------------
# Connection targets
# ---------------------------------------------------------------------------


def _normalised_url(dsn: Optional[str], *, async_pref: bool) -> str:
    """Driver-normalised DSN: ``+asyncpg`` only survives on the async flavour."""
    text = str(dsn or "").strip()
    if not text:
        return ""
    if async_pref:
        if text.startswith("postgresql://"):
            return "postgresql+asyncpg://" + text[len("postgresql://"):]
        return text
    return text.replace("postgresql+asyncpg://", "postgresql://")


def _probe_dsn(dsn: str) -> bool:
    """Can we actually reach this database? ``SELECT 1`` inside a timeout.

    A dedicated engine that accepts connections but hangs is worse than one that
    refuses them, hence the explicit ``connect_timeout``.
    """
    from sqlalchemy import create_engine, text

    url = _normalised_url(dsn, async_pref=False)
    if not url:
        return False
    engine = None
    try:
        engine = create_engine(
            url,
            pool_pre_ping=True,
            connect_args={"connect_timeout": max(1, int(probe_timeout()))},
        )
        with engine.connect() as connection:
            connection.execute(text("SELECT 1")).scalar_one()
        ENGINE_DEDICATED_PROBE_TOTAL.labels(result="ok").inc()
        return True
    except Exception as exc:  # noqa: BLE001 - any fault means "not reachable now"
        ENGINE_DEDICATED_PROBE_TOTAL.labels(result="failed").inc()
        logger.warning("engine_router: dedicated probe failed: %s", exc.__class__.__name__)
        return False
    finally:
        if engine is not None:
            try:
                engine.dispose()
            except Exception:  # noqa: BLE001 - disposal is best effort
                pass


def _reachable(target: EngineTarget) -> bool:
    """Cached reachability verdict for a dedicated target."""
    if not target.is_dedicated or not target.dsn:
        return False
    verdict_key = str(target.org_id or "")
    cached = _probe_verdicts.get(verdict_key)
    if cached is not None:
        return bool(cached)
    reachable = _probe_dsn(target.dsn)
    _probe_verdicts.put(verdict_key, reachable, probe_verdict_ttl())
    return reachable


def shared_engine(*, async_pref: bool = False) -> Any:
    """The process-wide shared engine (delegate kept public for readability)."""
    from db.tenant_scope import shared_engine as _shared

    return _shared(async_pref=async_pref)


def engine_for(target: EngineTarget, *, async_pref: bool = False) -> Any:
    """SQLAlchemy engine for a resolved target, falling back to shared.

    Dedicated engines are built LAZILY and pooled per (org, flavour): creating
    one per request would exhaust the database. When the target is unreachable
    the shared engine is returned instead, counted on
    :data:`ENGINE_ROUTING_FALLBACK_TOTAL` and warned about - the org keeps
    working on shared RLS hardware until its engine comes back.
    """
    if not target.is_dedicated:
        return shared_engine(async_pref=async_pref)

    flavour = bool(async_pref)
    cache_ident = (str(target.org_id or ""), flavour)
    with _engines_lock:
        existing = _engines.get(cache_ident)
    if existing is not None:
        return existing

    url = _normalised_url(target.dsn, async_pref=async_pref)
    if not url:
        _record_fallback(FALLBACK_NO_DSN, target.org_id, "dedicated target carried no DSN")
        return shared_engine(async_pref=async_pref)

    if not _reachable(target):
        _record_fallback(FALLBACK_UNREACHABLE, target.org_id, mask_dsn(target.dsn))
        return shared_engine(async_pref=async_pref)

    from sqlalchemy import create_engine

    kwargs: Dict[str, Any] = {"pool_pre_ping": True, "pool_size": 5, "max_overflow": 5}
    # Typed ``Any`` on purpose: one variable holds EITHER flavour and the two
    # classes share no base mypy can reconcile. Callers treat engines duck-typed
    # everywhere else in this package (see db/tenant_scope).
    engine: Any
    if flavour:
        from sqlalchemy.ext.asyncio import create_async_engine

        engine = create_async_engine(url, **kwargs)
    else:
        engine = create_engine(url, **kwargs)
    with _engines_lock:
        _engines[cache_ident] = engine
    logger.info(
        "engine_router: org=%s connected to its DEDICATED engine (%s)",
        target.org_id,
        mask_dsn(target.dsn),
    )
    return engine


def session_factory_for(target: EngineTarget, *, async_pref: bool = False) -> Any:
    """Session factory bound to a target's engine, cached per (org, flavour).

    Building a :class:`~sqlalchemy.orm.sessionmaker` per call would be harmless
    but pointless; binding one to a POOL that is rebuilt per call would exhaust
    the database. One factory per engine, reused.
    """
    engine = engine_for(target, async_pref=async_pref)
    if engine is None:
        return None
    ident = (str(target.org_id or ""), bool(async_pref), id(engine))
    with _engines_lock:
        existing = _session_factories.get(ident)
    if existing is not None:
        return existing
    factory: Any  # either flavour; see the note in engine_for()
    if async_pref:
        from sqlalchemy.ext.asyncio import async_sessionmaker

        factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    else:
        from sqlalchemy.orm import sessionmaker

        factory = sessionmaker(bind=engine, expire_on_commit=False)
    with _engines_lock:
        _session_factories[ident] = factory
    return factory


def describe(org_id: Any) -> Dict[str, Any]:
    """Diagnostic view of a resolution (no secret material, safe to expose)."""
    return resolve(org_id).as_dict()
