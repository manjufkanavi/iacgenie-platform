# SPDX-License-Identifier: MPL-2.0
"""Getting prices INTO the platform: parse, fingerprint, snapshot (F3.1a).

THREE ENTRY POINTS, ONE RULE
----------------------------
``ingest_payload``   - offline: hand it a payload you already have (bundled file,
                       fixture, curl output) and it fingerprints + snapshots it.
``fetch_and_ingest`` - online: the ONLY place in the pricing package that talks
                       to the network, and even there the transport is
                       INJECTABLE (``transport=url -> str``). Tests therefore
                       never touch the internet, and an air-gapped box can point
                       the transport at an internal mirror.
``ensure_seed_if_empty`` - bootstrap: if the price store is empty, lay down the
                       clearly-labelled bundled catalogue so the very first cost
                       panel is not a wall of UNKNOWNs.

AIR-GAP MODE (F9.8)
-------------------
Setting ``AIRGAP_MODE=1`` makes :func:`fetch_and_ingest` REFUSE to talk to the
public price API before a single byte leaves the process. Prices then arrive the
offline way instead: a versioned snapshot document exported by
``scripts/export_price_snapshots.py`` (shipped inside the release bundle) and
replayed through :func:`import_snapshot_document` /
``POST /api/cost/pricing/import-snapshots``. Importing is pure database work, so
it stays legal in air-gap mode - it is the mechanism, not a workaround.
An operator who deliberately injects a ``transport`` (an internal mirror) opts
back in explicitly and gets a loud warning instead of a refusal.

EVERY FUNCTION TAKES AN INJECTED ``adapter`` (``None`` => in-memory only). That
is deliberate: unit tests must be able to exercise the whole pipeline without a
database, and a dry run on a laptop must not mutate anything. When ``adapter``
is ``None`` the summary still comes back fully formed (``persisted=False``) so
callers cannot mistake a dry run for a committed sync.

FAIL-CLOSED AGAIN, STILL
------------------------
A payload that parses to zero terms is NOT stored as an authoritative snapshot
of "nothing": it is recorded but reported with ``items=0`` and a warning, so an
operator sees the empty sync instead of silently losing yesterday's prices.
Network failures raise :class:`PricingSyncError` - never swallowed here (the
daily Celery beat is the layer that chooses to log-and-continue).
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import (
    Any,
    Awaitable,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from services.pricing.bulk_urls import region_file_url
from services.pricing.parser import (
    compute_attribute_hash,
    parse_bulk_csv,
    parse_bulk_json,
)
from services.pricing.seed import (
    SEED_CHECKSUM,
    SEED_PRICES_AS_OF,
    SEED_SOURCE,
    seed_terms,
)

logger = logging.getLogger(__name__)


#: How long a bulk download may hang before we give up (files are BIG).
FETCH_TIMEOUT_SECONDS = 120

#: Rows per multi-row INSERT. Chunking keeps parameter counts sane on files
#: carrying tens of thousands of terms.
TERM_INSERT_CHUNK = 200

#: Cap on retained in-memory snapshots (dry-run/debug convenience only).
_IN_MEMORY_RETENTION = 32

#: Environment switch declaring an air-gapped installation (EVOLUTION-PLAN F9.8).
#: Read at CALL TIME (never cached at import) so a flipped toggle - in a test or
#: in a container restarted with a new env - takes effect immediately.
AIRGAP_ENV_VAR = "AIRGAP_MODE"

#: Spellings accepted for the air-gap toggle (case-insensitive). Absent or any
#: other value means "we may reach the internet", i.e. the historic behaviour.
_AIRGAP_TRUTHY = frozenset({"1", "true", "yes", "on"})

#: Identity of the portable price-snapshot document produced by
#: ``scripts/export_price_snapshots.py`` and consumed by
#: :func:`import_snapshot_document`. Carried INSIDE the file so a mismatched
#: producer/consumer pair fails loudly instead of half-loading.
PRICE_SNAPSHOT_DOCUMENT_KIND = "iacgenie-price-snapshots"

#: Schema revision of that document. Bump ONLY with a tolerant loader: an older
#: installation must still be able to import a newer file (and say so).
PRICE_SNAPSHOT_SCHEMA_VERSION = 1

#: Document revisions this build knows how to import. Superset-checked, never
#: equality-checked: a future document that merely ADDS fields still loads.
_SUPPORTED_SNAPSHOT_SCHEMA_VERSIONS = frozenset({1})

#: Source label stamped on snapshots imported from a bundle when the document
#: itself does not declare one. Deliberately NOT ``aws_bulk``: an imported price
#: did not come off the wire during THIS sync, and lying about it would defeat
#: the provenance rule every cost screen relies on.
BUNDLE_IMPORT_SOURCE = "bundle"


class PricingSyncError(RuntimeError):
    """Raised when a price payload cannot be fetched or understood.

    Distinct from "parsed to zero terms": this is an operational failure (DNS,
    TLS, 4xx/5xx, truncated body) that an operator or scheduler must react to.
    """


class AirGapModeEnabled(PricingSyncError):
    """Raised when an EXTERNAL fetch is attempted while ``AIRGAP_MODE`` is on.

    Subclasses :class:`PricingSyncError` on purpose: every existing caller (the
    daily Celery beat, the cost router) already treats that as "operational
    failure, keep the previous snapshot", so an air-gapped box degrades exactly
    like an outage instead of crashing a schedule.
    """


class PriceSnapshotDocumentError(PricingSyncError):
    """Raised when a snapshot document cannot be trusted (shape/schema/version).

    Maps to HTTP 422 at the import endpoint: a malformed bundle is an operator
    problem to fix, never something to paper over by importing half of it.
    """


def allow_sync_or_async(func: Callable[..., Awaitable[Dict[str, Any]]]):
    """Expose an async implementation to BOTH sync and async callers.

    The database adapter is asynchronous, but plenty of callers (scripts, Celery
    workers, unit tests) are not. Rather than fork every function into
    ``foo``/``afoo`` twins, the wrapper inspects the caller's context:

    * no running event loop -> run to completion and return the VALUE;
    * running event loop    -> return the coroutine for the caller to ``await``.

    Deterministic either way; the only trap is forgetting to ``await`` inside
    async code, which Python itself complains about loudly.
    """

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> Union[Dict[str, Any], Any]:
        import asyncio

        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(func(*args, **kwargs))
        return func(*args, **kwargs)

    return wrapper


# ---------------------------------------------------------------------------
# Payload handling
# ---------------------------------------------------------------------------


def _sha256_hex(payload: Union[dict, str, bytes]) -> str:
    """Fingerprint the RAW payload, independent of how we parse it."""
    if isinstance(payload, dict):
        blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        data = blob.encode("utf-8")
    elif isinstance(payload, bytes):
        data = payload
    else:
        data = str(payload).encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def parse_payload(
    payload: Union[dict, str, bytes, bytearray],
    service_code: Optional[str] = None,
    region: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Dispatch a raw payload to the right reader (JSON or CSV).

    Detection is by CONTENT, not by extension: a leading brace/bracket means
    JSON, anything else is treated as the CSV dialect (whose ``#`` banner the
    parser strips). Neither reader raises, so an unrecognisable body degrades to
    ``[]`` with a logged warning.
    """
    if isinstance(payload, dict):
        return parse_bulk_json(payload)
    if isinstance(payload, (bytes, bytearray)):
        payload = bytes(payload)
    if isinstance(payload, str):
        stripped = payload.lstrip("\ufeff \t\r\n")
        if stripped[:1] in ("{", "["):
            return parse_bulk_json(stripped)
        return parse_bulk_csv(stripped, service_code=service_code, region=region)
    logger.warning("unsupported price payload type %s", type(payload).__name__)
    return []


#: Reserved key inside ``price_terms.rate_json`` carrying the term's NORMALISED
#: ATTRIBUTES. The table schema is deliberately narrow (rate blob + a hash of
#: the discriminating attributes, no wide attribute column), yet the resolver
#: needs those attributes to tell ``t3.micro`` from ``t3.medium``. Riding them in
#: the same JSON document keeps one row per term and full round-trip fidelity
#: without widening the schema.
ATTRIBUTE_PAYLOAD_KEY = "_attributes"


def _serialize_term_payload(term: Dict[str, Any]) -> str:
    """Serialise one term's rate PLUS its attributes for ``rate_json``.

    Decimals become strings (JSON has no decimal type); the reader turns them
    back into exact :class:`~decimal.Decimal` values.
    """
    payload = dict(term.get("rate") or {})
    payload[ATTRIBUTE_PAYLOAD_KEY] = term.get("attributes") or {}
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def _deserialise_term_payload(blob: Any) -> tuple:
    """Inverse of :func:`_serialize_term_payload` -> ``(rate, attributes)``."""
    if isinstance(blob, dict):
        payload = dict(blob)
    else:
        try:
            payload = json.loads(blob) if blob else {}
        except (TypeError, ValueError):
            logger.warning("unreadable rate_json blob; treating rate as unknown")
            payload = {}
    attributes = payload.pop(ATTRIBUTE_PAYLOAD_KEY, None)
    rate = {
        key: value for key, value in payload.items() if key != ATTRIBUTE_PAYLOAD_KEY
    }
    per_unit = rate.get("per_unit")
    if per_unit is not None:
        try:
            rate["per_unit"] = Decimal(str(per_unit))
        except Exception:
            rate["per_unit"] = None
    return rate, (attributes if isinstance(attributes, dict) else {})


# ---------------------------------------------------------------------------
# In-memory stand-in for the database (adapter=None)
# ---------------------------------------------------------------------------

_IN_MEMORY_SNAPSHOTS: List[Dict[str, Any]] = []


def _remember(snapshot: Dict[str, Any]) -> None:
    """Record a snapshot in the process-local store, bounding its size."""
    _IN_MEMORY_SNAPSHOTS[:] = [
        existing
        for existing in _IN_MEMORY_SNAPSHOTS
        if existing["snapshot_id"] != snapshot["snapshot_id"]
    ]
    _IN_MEMORY_SNAPSHOTS.append(snapshot)
    del _IN_MEMORY_SNAPSHOTS[:-_IN_MEMORY_RETENTION]


def _clear_in_memory() -> None:
    """Test/seam helper: wipe the process-local price store."""
    _IN_MEMORY_SNAPSHOTS.clear()


# ---------------------------------------------------------------------------
# Adapter plumbing (duck-typed; never imported eagerly)
# ---------------------------------------------------------------------------


async def _run(adapter: Any, sql: str, params: Optional[Dict[str, Any]] = None) -> Any:
    """Execute SQL through whichever verb the adapter exposes."""
    for verb in ("execute_query", "execute_command"):
        runner = getattr(adapter, verb, None)
        if runner is None:
            continue
        result = runner(sql, params or {})
        if hasattr(result, "__await__"):
            return await result
        return result
    raise PricingSyncError("adapter exposes neither execute_query nor execute_command")


def _scalar(rows: Any, default: Any = None) -> Any:
    """Pull the first cell out of whatever shape the driver returned."""
    try:
        first = rows[0]
    except (TypeError, IndexError, KeyError):
        return default
    if isinstance(first, dict):
        return next(iter(first.values()), default)
    if isinstance(first, (list, tuple)):
        return first[0] if first else default
    return first


async def _latest_snapshots(
    adapter: Any, region: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Newest snapshot PER SERVICE (optionally restricted to one region).

    Freshness is tracked per service on purpose: refreshing EC2 today says
    nothing about S3, so an estimate must combine the newest slice of EACH
    service rather than trusting whichever file happened to download last.
    ``DISTINCT ON`` is PostgreSQL syntax - this project is Postgres-only.
    """
    where = "WHERE region = :region" if region else ""
    params = {"region": region} if region else {}
    sql = (
        "SELECT DISTINCT ON (service_code) "
        "id, service_code, region, effective_date, source "
        f"FROM price_snapshots {where} "
        "ORDER BY service_code, effective_date DESC, created_at DESC"
    )
    rows = await _run(adapter, sql, params)
    snapshots: List[Dict[str, Any]] = []
    for row in rows or []:
        if isinstance(row, dict):
            snapshots.append(row)
        else:
            snapshots.append(
                {
                    "id": row[0],
                    "service_code": row[1],
                    "region": row[2],
                    "effective_date": row[3],
                    "source": row[4],
                }
            )
    return snapshots


async def _snapshot_terms(adapter: Any, snapshot_id: str) -> List[Dict[str, Any]]:
    sql = (
        "SELECT sku, service_code, usage_type, operation, attribute_hash, rate_json, region "
        "FROM price_terms WHERE snapshot_id = :snapshot_id"
    )
    rows = await _run(adapter, sql, {"snapshot_id": snapshot_id})
    terms: List[Dict[str, Any]] = []
    for row in rows or []:
        if isinstance(row, dict):
            values = row
        else:
            values = {
                "sku": row[0],
                "service_code": row[1],
                "usage_type": row[2],
                "operation": row[3],
                "attribute_hash": row[4],
                "rate_json": row[5],
                "region": row[6],
            }
        rate, attributes = _deserialise_term_payload(values.get("rate_json"))
        attributes.setdefault("attributeHash", values.get("attribute_hash"))
        terms.append(
            {
                "sku": values.get("sku"),
                "service_code": values.get("service_code"),
                "usage_type": values.get("usage_type"),
                "operation": values.get("operation"),
                "region": values.get("region"),
                "attributes": attributes,
                "rate": rate,
            }
        )
    return terms


def _insert_terms_sql(count: int) -> str:
    columns = (
        "id",
        "snapshot_id",
        "sku",
        "service_code",
        "usage_type",
        "operation",
        "attribute_hash",
        "rate_json",
        "region",
    )
    placeholders = ", ".join(
        "(" + ", ".join(f":{column}_{index}" for column in columns) + ")"
        for index in range(count)
    )
    return f"INSERT INTO price_terms ({', '.join(columns)}) VALUES {placeholders}"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def ingest_terms(
    adapter: Any,
    terms: List[Dict[str, Any]],
    service_code: str,
    region: str,
    source: str = "aws_bulk",
    effective_date: Optional[str] = None,
    checksum: Optional[str] = None,
) -> Dict[str, Any]:
    """Persist an ALREADY-NORMALISED term list as one immutable snapshot.

    This is the single write path for the package: :func:`ingest_payload` feeds
    it parsed downloads, :func:`ensure_seed_if_empty` feeds it the bundled
    catalogue. Keeping one writer means one place where the delete-then-insert
    refresh, the chunked INSERT and the summary shape live.

    Args:
        adapter: DB adapter or ``None`` (process-local store only).
        terms: Normalised terms.
        service_code / region: Snapshot coordinates (part of its unique key).
        source: Provenance label.
        effective_date: Defaults to today (UTC).
        checksum: Defaults to a sha256 over the serialised terms.

    Returns:
        ``{snapshot_id, items, checksum, effective_date, service_code, region,
             source, persisted}``.
    """
    digest = (
        checksum
        or hashlib.sha256(
            json.dumps(
                terms, sort_keys=True, separators=(",", ":"), default=str
            ).encode("utf-8")
        ).hexdigest()
    )
    as_of = effective_date or datetime.now(timezone.utc).date().isoformat()
    snapshot_id = str(uuid.uuid4())

    if not terms:
        logger.warning(
            "ingesting ZERO price terms (service=%s region=%s source=%s); recording "
            "the snapshot so the gap stays auditable instead of vanishing",
            service_code,
            region,
            source,
        )

    if adapter is None:
        _remember(
            {
                "snapshot_id": snapshot_id,
                "service_code": service_code,
                "region": region,
                "effective_date": as_of,
                "source": source,
                "checksum": digest,
                "terms": terms,
            }
        )
        persisted = False
    else:
        snapshot_id = await _persist_snapshot(
            adapter, terms, snapshot_id, service_code, region, source, as_of, digest
        )
        persisted = True

    return {
        "snapshot_id": snapshot_id,
        "items": len(terms),
        "checksum": digest,
        "effective_date": as_of,
        "service_code": service_code,
        "region": region,
        "source": source,
        "persisted": persisted,
    }


async def _persist_snapshot(
    adapter: Any,
    terms: List[Dict[str, Any]],
    provisional_id: str,
    service_code: str,
    region: str,
    source: str,
    effective_date: str,
    checksum: str,
) -> str:
    """Upsert the snapshot header then REPLACE its terms; returns the stored id.

    Sequential rather than wrapped in one transaction because the house adapter
    exposes bare ``execute_query``/``execute_command`` verbs with no transaction
    handle. Worst case a crashed sync leaves a snapshot with too FEW terms -
    which the resolver treats as "fewer prices", i.e. more UNKNOWNs, never as
    invented numbers.
    """
    await _run(
        adapter,
        """
        INSERT INTO price_snapshots
            (id, service_code, region, effective_date, source, checksum,
             item_count, created_at)
        VALUES
            (:id, :service_code, :region, CAST(:effective_date AS DATE),
             :source, :checksum, :item_count, NOW())
        ON CONFLICT (service_code, region, effective_date, source)
        DO UPDATE SET checksum = EXCLUDED.checksum,
                      item_count = EXCLUDED.item_count
        """,
        {
            "id": provisional_id,
            "service_code": service_code,
            "region": region,
            "effective_date": effective_date,
            "source": source,
            "checksum": checksum,
            "item_count": len(terms),
        },
    )

    # Resolve the AUTHORITATIVE id: the unique key may have pointed at a row an
    # earlier run already created for this service+region+day+source.
    stored = await _run(
        adapter,
        "SELECT id FROM price_snapshots "
        "WHERE service_code = :service_code AND region = :region "
        "AND effective_date = CAST(:effective_date AS DATE) AND source = :source",
        {
            "service_code": service_code,
            "region": region,
            "effective_date": effective_date,
            "source": source,
        },
    )
    snapshot_id = str(_scalar(stored, provisional_id))

    await _run(
        adapter,
        "DELETE FROM price_terms WHERE snapshot_id = :snapshot_id",
        {"snapshot_id": snapshot_id},
    )
    for start in range(0, len(terms), TERM_INSERT_CHUNK):
        chunk = terms[start : start + TERM_INSERT_CHUNK]
        params: Dict[str, Any] = {}
        for offset, term in enumerate(chunk):
            index = start + offset
            params[f"id_{index}"] = f"{snapshot_id}-{index}"
            params[f"snapshot_id_{index}"] = snapshot_id
            params[f"sku_{index}"] = term.get("sku")
            params[f"service_code_{index}"] = term.get("service_code")
            params[f"usage_type_{index}"] = term.get("usage_type")
            params[f"operation_{index}"] = term.get("operation")
            params[f"attribute_hash_{index}"] = compute_attribute_hash(term)
            params[f"rate_json_{index}"] = _serialize_term_payload(term)
            params[f"region_{index}"] = term.get("region") or region
        await _run(adapter, _insert_terms_sql(len(chunk)), params)

    return snapshot_id


@allow_sync_or_async
async def ingest_payload(
    adapter: Any,
    service_code: str,
    region: str,
    payload: Union[dict, str, bytes, bytearray],
    source: str = "aws_bulk",
    effective_date: Optional[str] = None,
    checksum: Optional[str] = None,
) -> Dict[str, Any]:
    """Parse a raw price payload and store it as a NEW immutable snapshot.

    Args:
        adapter: DB adapter (``db_provider.adapter``) or ``None`` for a dry run
            that parses + fingerprints but persists nothing.
        service_code: Real AWS bulk code, e.g. ``AmazonEC2``.
        region: Target region, e.g. ``us-east-1``.
        payload: Raw JSON document or CSV text.
        source: Provenance label (``aws_bulk`` default, ``seed`` for bundles).
        effective_date: Overrides "today UTC" (the seed snapshot uses its own).
        checksum: Overrides the computed sha256 of the raw payload.

    Returns:
        Summary dict with ``snapshot_id``, ``items``, ``checksum`` and
        ``effective_date`` (plus ``persisted``/``source`` diagnostics).
    """
    terms = parse_payload(payload, service_code=service_code, region=region)
    return await ingest_terms(
        adapter,
        terms,
        service_code,
        region,
        source=source,
        effective_date=effective_date,
        checksum=checksum or _sha256_hex(payload),
    )


# ---------------------------------------------------------------------------
# Air-gap mode (EVOLUTION-PLAN F9.8)
# ---------------------------------------------------------------------------


def airgap_enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    """True when this installation declared itself disconnected (``AIRGAP_MODE``).

    Read from the LIVE environment on every call (``environ`` may be injected by
    a test). Only explicit truthy spellings count: an unset, empty or misspelled
    variable keeps the platform online-capable rather than silently disabling
    every price refresh.
    """
    source: Mapping[str, str] = os.environ if environ is None else environ
    return str(source.get(AIRGAP_ENV_VAR, "") or "").strip().lower() in _AIRGAP_TRUTHY


def airgap_notice() -> Optional[str]:
    """Human-readable notice describing the current connectivity stance.

    Returned (not raised) so screens and status endpoints can SHOW the stance
    next to a price instead of guessing it.
    """
    if not airgap_enabled():
        return None
    return (
        f"{AIRGAP_ENV_VAR} is set: external price fetches are DISABLED. Prices "
        "come from the snapshots shipped in the bundle - refresh them by "
        "importing a newer price-snapshot document (or unset the variable on a "
        "host with egress)."
    )


def _default_transport(url: str) -> str:
    """Production transport: plain ``urllib`` GET, imported lazily.

    Imported INSIDE the function so importing this module (unit tests, linters,
    cold start) never drags in socket machinery, and so a test can substitute a
    fake without monkeypatching stdlib globals.
    """
    from urllib.error import HTTPError, URLError
    from urllib.request import urlopen

    try:
        with urlopen(url, timeout=FETCH_TIMEOUT_SECONDS) as response:  # noqa: S310
            body = response.read()
    except (URLError, HTTPError, OSError, ValueError) as exc:
        raise PricingSyncError(f"could not fetch price file {url}: {exc}") from exc
    if isinstance(body, bytes):
        return body.decode("utf-8", errors="replace")
    return str(body)


@allow_sync_or_async
async def fetch_and_ingest(
    adapter: Any,
    service_code: str,
    region: str,
    transport: Optional[Callable[[str], str]] = None,
    fmt: str = "Json",
) -> Dict[str, Any]:
    """Download one regional bulk offer and ingest it.

    THE ONLY NETWORK SITE in the pricing package. ``transport`` is a callable
    ``url -> str``; supply a fake in tests, or an internal mirror in an
    air-gapped deployment.

    AIR-GAP GUARD: with ``AIRGAP_MODE`` set and NO explicit ``transport``, this
    raises :class:`AirGapModeEnabled` BEFORE any socket is opened - the bundled
    snapshot document is the sanctioned offline path. Passing a ``transport``
    yourself is an explicit operator decision (your mirror, your egress) and is
    therefore honoured, loudly warned about, never blocked.

    Raises:
        AirGapModeEnabled: air-gap mode is on and the default (external)
            transport would have been used.
        PricingSyncError: transport blew up, the body was empty, or it parsed to
            zero terms (a shape surprise that deserves attention, not silence).
    """
    if transport is None and airgap_enabled():
        notice = airgap_notice() or ""
        logger.warning("price fetch refused (%s/%s): %s", service_code, region, notice)
        raise AirGapModeEnabled(notice)
    if transport is not None and airgap_enabled():
        logger.warning(
            "%s is set but an explicit transport was supplied - contacting the "
            "operator-supplied endpoint for %s/%s",
            AIRGAP_ENV_VAR,
            service_code,
            region,
        )

    url = region_file_url(service_code, region, fmt)
    getter = transport or _default_transport
    try:
        body = getter(url)
    except PricingSyncError:
        raise
    except Exception as exc:  # transport-specific failures vary wildly
        raise PricingSyncError(f"could not fetch price file {url}: {exc}") from exc

    if body is None or (hasattr(body, "__len__") and len(body) == 0):
        raise PricingSyncError(f"empty price file returned for {url}")

    summary = await ingest_payload(
        adapter, service_code, region, body, source="aws_bulk"
    )
    if summary["items"] == 0:
        raise PricingSyncError(
            f"fetched {url} but parsed zero price terms (unexpected file shape)"
        )
    summary["url"] = url
    return summary


@allow_sync_or_async
async def ensure_seed_if_empty(adapter: Any) -> Dict[str, Any]:
    """Lay down the bundled catalogue when the price store holds nothing.

    Called at app boot and lazily before the first estimate, so a fresh (or
    air-gapped) installation still renders a cost panel instead of a wall of
    UNKNOWNs. IDEMPOTENT by construction: the snapshot unique key
    ``(service_code, region, effective_date, source)`` makes a repeat refresh
    rather than duplicate, and an unverifiable row count still seeds safely.

    Returns:
        ``{seeded, items, prices_as_of, ...}`` - ``seeded`` is False when real
        snapshots already existed, in which case nothing was overwritten.
    """
    if adapter is None:
        if _IN_MEMORY_SNAPSHOTS:
            latest = _IN_MEMORY_SNAPSHOTS[-1]
            return {
                "seeded": False,
                "reason": "in-memory price store already populated",
                "snapshot_id": latest["snapshot_id"],
                "items": len(latest["terms"]),
                "prices_as_of": latest["effective_date"],
                "source": latest["source"],
                "persisted": False,
            }
    else:
        try:
            rows = await _run(adapter, "SELECT COUNT(*) FROM price_snapshots")
            existing = int(_scalar(rows, 0) or 0)
        except Exception as exc:
            # Cannot verify -> seed anyway. Repetition is safe thanks to the
            # unique key, whereas staying empty blanks every cost panel.
            logger.warning(
                "could not count price_snapshots (%s); seeding regardless", exc
            )
            existing = 0
        if existing > 0:
            return {
                "seeded": False,
                "reason": f"{existing} price snapshot(s) already present",
                "items": 0,
                "prices_as_of": None,
                "persisted": False,
            }

    # One snapshot PER SERVICE keeps per-service freshness intact: refreshing
    # EC2 tomorrow must not imply S3 was refreshed too.
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for term in seed_terms():
        grouped.setdefault(str(term.get("service_code")), []).append(term)

    summaries = [
        await ingest_terms(
            adapter,
            terms,
            service_code,
            "us-east-1",
            source=SEED_SOURCE,
            effective_date=SEED_PRICES_AS_OF,
            checksum=SEED_CHECKSUM,
        )
        for service_code, terms in sorted(grouped.items())
    ]

    return {
        "seeded": True,
        "items": sum(summary["items"] for summary in summaries),
        "prices_as_of": SEED_PRICES_AS_OF,
        "snapshots": summaries,
        "persisted": adapter is not None,
    }


def _provenance(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Collapse per-snapshot stamps into ONE honest provenance block.

    ``prices_as_of`` is the OLDEST stamp among the slices actually used: a total
    assembled from a fresh EC2 file and a stale S3 file is only as current as
    the stale one. Mixed origins are labelled ``mixed`` so the UI cannot claim a
    single source it does not have.
    """
    stamps = sorted(
        str(record["effective_date"])
        for record in records
        if record.get("effective_date")
    )
    sources = {str(record.get("source")) for record in records if record.get("source")}
    return {
        "prices_as_of": stamps[0] if stamps else None,
        "source": (
            sources.pop() if len(sources) == 1 else ("mixed" if sources else None)
        ),
        "snapshot_ids": [record.get("id") for record in records],
    }


@allow_sync_or_async
async def load_terms(adapter: Any, region: Optional[str] = None) -> Dict[str, Any]:
    """Load the freshest price terms available, plus their provenance stamp.

    Combines the newest snapshot of EVERY service (freshness is per service),
    and falls back to the bundled catalogue through :func:`ensure_seed_if_empty`
    when nothing has been ingested yet, so callers never meet an empty resolver
    by accident.

    Returns:
        ``{"terms": [...], "prices_as_of": str|None, "source": str|None,
             "snapshot_id": str|None, "persisted": bool}``.
    """
    if adapter is None:
        if not _IN_MEMORY_SNAPSHOTS:
            await ensure_seed_if_empty(None)
        records = [
            {
                "id": snapshot["snapshot_id"],
                "effective_date": snapshot["effective_date"],
                "source": snapshot["source"],
            }
            for snapshot in _IN_MEMORY_SNAPSHOTS
            if snapshot.get("terms")
        ]
        terms: List[Dict[str, Any]] = []
        for snapshot in _IN_MEMORY_SNAPSHOTS:
            terms.extend(snapshot.get("terms") or [])
        provenance = _provenance(records)
        return {
            "terms": terms,
            "prices_as_of": provenance["prices_as_of"],
            "source": provenance["source"],
            "snapshot_id": (
                provenance["snapshot_ids"][0] if provenance["snapshot_ids"] else None
            ),
            "persisted": False,
        }

    snapshots = await _latest_snapshots(adapter, region=region)
    if not snapshots:
        await ensure_seed_if_empty(adapter)
        snapshots = await _latest_snapshots(
            adapter, region=region
        ) or await _latest_snapshots(adapter)
    if not snapshots:
        return {
            "terms": [],
            "prices_as_of": None,
            "source": None,
            "snapshot_id": None,
            "persisted": True,
        }

    terms = []
    for snapshot in snapshots:
        terms.extend(await _snapshot_terms(adapter, str(snapshot["id"])))
    provenance = _provenance(snapshots)
    return {
        "terms": terms,
        "prices_as_of": provenance["prices_as_of"],
        "source": provenance["source"],
        "snapshot_id": (
            provenance["snapshot_ids"][0] if provenance["snapshot_ids"] else None
        ),
        "persisted": True,
    }


# ---------------------------------------------------------------------------
# Portable price-snapshot documents (EVOLUTION-PLAN F9.8)
# ---------------------------------------------------------------------------
#
# WHY A FILE FORMAT AT ALL
# ------------------------
# An air-gapped installation cannot download prices, but it CAN receive a file.
# ``scripts/export_price_snapshots.py`` dumps ``price_snapshots`` + ``price_terms``
# into one versioned JSON document; that document ships inside the release
# bundle; :func:`import_snapshot_document` replays it through the VERY SAME write
# path a live download uses (:func:`ingest_terms`). One writer, one reader, no
# bespoke SQL dialect to maintain - and the immutability/provenance rules of
# migration 014 survive the trip unchanged.
#
# The loader is deliberately TOLERANT (unknown keys ignored, missing optional
# fields defaulted) and STRICT where it matters (service/region/effective_date
# and a recognised schema revision). Bad entries are SKIPPED WITH A REASON, never
# guessed at: a partially understood bundle must not invent prices.

#: Columns read from ``price_snapshots`` when exporting (order matters: rows are
#: decoded positionally because the house adapter returns heterogeneous rows).
SNAPSHOT_EXPORT_COLUMNS: Tuple[str, ...] = (
    "id",
    "service_code",
    "region",
    "effective_date",
    "source",
    "checksum",
    "item_count",
    "created_at",
)

#: Columns read from ``price_terms`` when exporting.
TERM_EXPORT_COLUMNS: Tuple[str, ...] = (
    "snapshot_id",
    "sku",
    "service_code",
    "usage_type",
    "operation",
    "attribute_hash",
    "rate_json",
    "region",
)


def _row_values(row: Any) -> List[Any]:
    """Cells of a driver row, positionally (mapping rows included, in order)."""
    if isinstance(row, Mapping):
        return list(row.values())
    if isinstance(row, (list, tuple)):
        return list(row)
    return [row]


def _iso_stamp(value: Any) -> Optional[str]:
    """Render a DATE/TIMESTAMP/column value as an ISO string (or ``None``).

    Drivers disagree (``datetime.date``, ``datetime.datetime``, ``str``, ``None``);
    everything collapses to the ISO spelling the document format promises.
    """
    if value is None:
        return None
    iso = getattr(value, "isoformat", None)
    if callable(iso):
        try:
            return str(iso())
        except Exception:  # pragma: no cover - exotic driver types
            return str(value)
    text = str(value).strip()
    return text or None


def _zip_columns(columns: Sequence[str], row: Any) -> Dict[str, Any]:
    """Pair export columns with a driver row, tolerating short rows."""
    values = _row_values(row)
    return {
        column: values[index]
        for index, column in enumerate(columns)
        if index < len(values)
    }


@allow_sync_or_async
async def read_snapshot_dataset(
    adapter: Any,
    *,
    service_codes: Optional[List[str]] = None,
    region: Optional[str] = None,
) -> Dict[str, Any]:
    """Read every price snapshot and its terms out of the price tables.

    READ-ONLY and portable SQL (no ``DISTINCT ON``, no vendor casts): the same
    routine powers the bundle exporter and any ad-hoc audit. Filters are optional
    and applied in Python so the statement text stays trivially testable.

    Args:
        adapter: DB adapter (``None`` => nothing to read; returns an empty set
            rather than raising, because "no database" is a legitimate mode).
        service_codes: Restrict to these AWS bulk service codes.
        region: Restrict to one region.

    Returns:
        ``{snapshots: [...], terms_by_snapshot: {id: [term, ...]},
             snapshot_count, term_count}``.
    """
    if adapter is None:
        return {
            "snapshots": [],
            "terms_by_snapshot": {},
            "snapshot_count": 0,
            "term_count": 0,
        }

    wanted_services = {str(code) for code in (service_codes or [])}
    wanted_region = str(region) if region else None

    snapshot_rows = await _run(
        adapter,
        "SELECT "
        + ", ".join(SNAPSHOT_EXPORT_COLUMNS)
        + " FROM price_snapshots ORDER BY service_code, region, effective_date DESC",
    )

    snapshots: List[Dict[str, Any]] = []
    keep: set = set()
    for row in snapshot_rows or []:
        values = _zip_columns(SNAPSHOT_EXPORT_COLUMNS, row)
        service_code = str(values.get("service_code") or "")
        snapshot_region = str(values.get("region") or "")
        if wanted_services and service_code not in wanted_services:
            continue
        if wanted_region and snapshot_region != wanted_region:
            continue
        entry = {
            "id": str(values.get("id")) if values.get("id") is not None else "",
            "service_code": service_code,
            "region": snapshot_region,
            "effective_date": _iso_stamp(values.get("effective_date")),
            "source": (
                str(values.get("source")) if values.get("source") is not None else None
            ),
            "checksum": (
                str(values.get("checksum")) if values.get("checksum") is not None else None
            ),
            "item_count": values.get("item_count"),
            "fetched_at": _iso_stamp(values.get("created_at")),
        }
        if not entry["id"]:
            continue  # a snapshot without an id cannot own terms
        snapshots.append(entry)
        keep.add(entry["id"])

    term_rows = await _run(
        adapter,
        "SELECT "
        + ", ".join(TERM_EXPORT_COLUMNS)
        + " FROM price_terms ORDER BY snapshot_id, id",
    )

    terms_by_snapshot: Dict[str, List[Dict[str, Any]]] = {key: [] for key in keep}
    for row in term_rows or []:
        values = _zip_columns(TERM_EXPORT_COLUMNS, row)
        snapshot_id = str(values.get("snapshot_id") or "")
        if snapshot_id not in terms_by_snapshot:
            continue  # orphan term row (should not happen; FK forbids it)
        rate, attributes = _deserialise_term_payload(values.get("rate_json"))
        terms_by_snapshot[snapshot_id].append(
            {
                "sku": values.get("sku"),
                "service_code": values.get("service_code"),
                "usage_type": values.get("usage_type"),
                "operation": values.get("operation"),
                "region": values.get("region"),
                "attribute_hash": (
                    str(values.get("attribute_hash"))
                    if values.get("attribute_hash") is not None
                    else None
                ),
                # Stored VERBATIM (including the reserved ``_attributes`` blob) so
                # the round trip loses nothing the resolver discriminates on.
                "rate": rate,
                "attributes": attributes,
            }
        )

    return {
        "snapshots": snapshots,
        "terms_by_snapshot": terms_by_snapshot,
        "snapshot_count": len(snapshots),
        "term_count": sum(len(items) for items in terms_by_snapshot.values()),
    }


def _document_term(term: Dict[str, Any]) -> Dict[str, Any]:
    """Flatten one normalised term into its document representation."""
    attributes = dict(term.get("attributes") or {})
    rate_blob = dict(term.get("rate") or {})
    # ``_attributes`` rides INSIDE the rate blob in the database (see
    # ATTRIBUTE_PAYLOAD_KEY); keep that exact shape so the loader's decoder is
    # the single reader of both worlds.
    rate_blob[ATTRIBUTE_PAYLOAD_KEY] = attributes
    entry: Dict[str, Any] = {
        "sku": term.get("sku"),
        "service_code": term.get("service_code"),
        "usage_type": term.get("usage_type"),
        "operation": term.get("operation"),
        "region": term.get("region"),
        "rate": rate_blob,
    }
    if term.get("attribute_hash"):
        entry["attribute_hash"] = str(term["attribute_hash"])
    return entry


def build_snapshot_document(
    dataset: Dict[str, Any],
    *,
    exported_at: Optional[str] = None,
    origin: str = "",
) -> Dict[str, Any]:
    """Assemble a versioned, self-describing snapshot document.

    Args:
        dataset: Output of :func:`read_snapshot_dataset` (or an equivalent dict).
        exported_at: ISO timestamp override (defaults to now, UTC).
        origin: Free-form provenance label (host/db/bundle version) written into
            the document so an operator can tell WHICH installation exported it.

    Returns:
        A JSON-ready document: ``kind`` + ``schema_version`` + ``fetched_at`` +
        ``exported_at`` + ``counts`` + ``snapshots[].terms[]``.
    """
    snapshots = list(dataset.get("snapshots") or [])
    terms_by_snapshot = dict(dataset.get("terms_by_snapshot") or {})

    serialized: List[Dict[str, Any]] = []
    stamps: List[str] = []
    fetched: List[str] = []
    services: set = set()
    for snapshot in snapshots:
        entry = {
            key: snapshot.get(key)
            for key in (
                "id",
                "service_code",
                "region",
                "effective_date",
                "source",
                "checksum",
                "item_count",
                "fetched_at",
            )
        }
        entry["terms"] = [
            _document_term(term)
            for term in (terms_by_snapshot.get(str(snapshot.get("id"))) or [])
        ]
        if entry.get("effective_date"):
            stamps.append(str(entry["effective_date"]))
        if entry.get("fetched_at"):
            fetched.append(str(entry["fetched_at"]))
        if entry.get("service_code"):
            services.add(str(entry["service_code"]))
        serialized.append(entry)

    return {
        "kind": PRICE_SNAPSHOT_DOCUMENT_KIND,
        "schema_version": PRICE_SNAPSHOT_SCHEMA_VERSION,
        "exported_at": exported_at or datetime.now(timezone.utc).isoformat(),
        # ``fetched_at`` is the DATA'S currency, not the file's: the newest
        # upstream fetch stamp present. Screens warn on staleness from this.
        "fetched_at": max(fetched) if fetched else None,
        "origin": origin,
        "counts": {
            "snapshots": len(serialized),
            "terms": sum(len(entry["terms"]) for entry in serialized),
            "services": sorted(services),
        },
        "prices_as_of": {
            "earliest": min(stamps) if stamps else None,
            "latest": max(stamps) if stamps else None,
        },
        "snapshots": serialized,
    }


_DATE_PATTERN = r"\d{4}-\d{2}-\d{2}"


def _looks_like_date(value: Any) -> bool:
    return bool(re.fullmatch(_DATE_PATTERN, str(value or "").strip()))


def validate_snapshot_document(document: Any) -> Dict[str, Any]:
    """Validate a snapshot document and normalise it into importable entries.

    Accepts either the documented envelope (``{"kind": ..., "snapshots": [...]}``)
    or a bare LIST of snapshot objects, so a hand-curated file works too.

    Raises:
        PriceSnapshotDocumentError: not a document at all, a foreign ``kind``, or
            a ``schema_version`` this build cannot interpret. Those are hard
            errors - importing garbage is worse than refusing it.
    """
    entries_source: Any = document
    schema_version = PRICE_SNAPSHOT_SCHEMA_VERSION
    declared_kind = None

    if isinstance(document, Mapping):
        declared_kind = document.get("kind")
        raw_version = document.get("schema_version")
        if raw_version is not None:
            try:
                schema_version = int(raw_version)
            except (TypeError, ValueError):
                raise PriceSnapshotDocumentError(
                    f"schema_version {raw_version!r} is not an integer"
                ) from None
        entries_source = document.get("snapshots")
    elif not isinstance(document, (list, tuple)):
        raise PriceSnapshotDocumentError(
            "expected a price-snapshot document object (or a list of snapshots)"
        )

    if declared_kind not in (None, PRICE_SNAPSHOT_DOCUMENT_KIND):
        raise PriceSnapshotDocumentError(
            f"document kind {declared_kind!r} is not {PRICE_SNAPSHOT_DOCUMENT_KIND!r}"
        )
    if schema_version not in _SUPPORTED_SNAPSHOT_SCHEMA_VERSIONS:
        raise PriceSnapshotDocumentError(
            f"price-snapshot schema_version {schema_version} is not supported by "
            f"this build (understands {sorted(_SUPPORTED_SNAPSHOT_SCHEMA_VERSIONS)}); "
            "upgrade the platform before importing a newer export"
        )
    if not isinstance(entries_source, (list, tuple)):
        raise PriceSnapshotDocumentError("document carries no 'snapshots' list")

    entries: List[Dict[str, Any]] = []
    warnings: List[str] = []
    for index, raw in enumerate(entries_source):
        if not isinstance(raw, Mapping):
            warnings.append(f"snapshots[{index}]: not an object - skipped")
            continue
        service_code = str(raw.get("service_code") or "").strip()
        region = str(raw.get("region") or "").strip()
        effective_date = str(raw.get("effective_date") or "").strip()
        raw_terms = raw.get("terms")
        if not service_code or not region:
            warnings.append(f"snapshots[{index}]: missing service_code/region - skipped")
            continue
        if not _looks_like_date(effective_date):
            warnings.append(
                f"snapshots[{index}] ({service_code}): effective_date "
                f"'{effective_date}' is not YYYY-MM-DD - skipped"
            )
            continue
        if not isinstance(raw_terms, (list, tuple)) or not raw_terms:
            warnings.append(
                f"snapshots[{index}] ({service_code}): no terms - skipped (an empty "
                "snapshot would erase nothing but prove nothing)"
            )
            continue
        # Terms that carry no usable rate are dropped HERE, with a reason: they
        # would otherwise sail through as unpriceable ghosts.
        normalised = [
            term
            for term in (_document_entry_term(item) for item in raw_terms)
            if term.get("rate")
        ]
        if not normalised:
            warnings.append(
                f"snapshots[{index}] ({service_code}): every term lacked a parsable "
                "rate - skipped"
            )
            continue
        entries.append(
            {
                "index": index,
                "service_code": service_code,
                "region": region,
                "effective_date": effective_date,
                # Left BLANK on purpose when undeclared: applying the default is
                # the IMPORTER's decision (``default_source``), so one document
                # can be re-labelled by a caller without rewriting the file.
                "source": str(raw.get("source") or "").strip(),
                "checksum": (
                    str(raw["checksum"]).strip() if raw.get("checksum") else None
                ),
                "fetched_at": (
                    str(raw["fetched_at"]).strip() if raw.get("fetched_at") else None
                ),
                "terms": normalised,
            }
        )

    return {"schema_version": schema_version, "entries": entries, "warnings": warnings}


def _document_entry_term(raw: Any) -> Dict[str, Any]:
    """Normalise one document term; unusable terms collapse to ``{}`` (dropped)."""
    if not isinstance(raw, Mapping):
        return {}
    rate_blob = raw.get("rate")
    rate, attributes = _deserialise_term_payload(
        rate_blob if isinstance(rate_blob, Mapping) else {}
    )
    # A hand-authored document may keep the attributes OUTSIDE the rate blob.
    extra_attributes = raw.get("attributes")
    if isinstance(extra_attributes, Mapping):
        merged = dict(extra_attributes)
        merged.update(attributes)
        attributes = merged
    return {
        "sku": raw.get("sku"),
        "service_code": raw.get("service_code"),
        "usage_type": raw.get("usage_type"),
        "operation": raw.get("operation"),
        "region": raw.get("region"),
        "attributes": attributes,
        "rate": rate,
    }


@allow_sync_or_async
async def import_snapshot_document(
    adapter: Any,
    document: Any,
    *,
    default_source: str = BUNDLE_IMPORT_SOURCE,
) -> Dict[str, Any]:
    """Replay a snapshot document (bundle file) into the price tables.

    This is the OFFLINE counterpart of :func:`fetch_and_ingest`: no network is
    touched, so it remains legal while ``AIRGAP_MODE`` is set - indeed it is the
    sanctioned way prices reach a disconnected installation.

    Every snapshot goes through :func:`ingest_terms`, the package's single write
    path, so uniqueness, checksums and provenance behave exactly as they do for a
    live download. Declared ``effective_date``/``source``/``checksum`` are
    PRESERVED (a bundle price stays recognisably a bundle price), and a declared
    ``fetched_at`` is written back as the snapshot's fetch stamp so staleness
    warnings keep telling the truth after the import.

    Args:
        adapter: DB adapter or ``None`` (parses + validates, persists nothing).
        document: Parsed snapshot document (or a bare list of snapshots).
        default_source: Source label for entries that declare none.

    Returns:
        Summary: ``{imported, skipped, items, snapshots[], schema_version,
                     prices_as_of, fetched_at, warnings[], persisted, air_gap}``.

    Raises:
        PriceSnapshotDocumentError: the document itself is unusable.
    """
    validated = validate_snapshot_document(document)
    entries: List[Dict[str, Any]] = validated["entries"]
    warnings: List[str] = list(validated["warnings"])

    imported = 0
    items = 0
    skipped: List[Dict[str, Any]] = []
    summaries: List[Dict[str, Any]] = []
    stamps: List[str] = []
    fetched: List[str] = []

    for entry in entries:
        summary = await ingest_terms(
            adapter,
            entry["terms"],
            entry["service_code"],
            entry["region"],
            source=entry["source"] or default_source,
            effective_date=entry["effective_date"],
            checksum=entry["checksum"],
        )
        await _preserve_fetch_stamp(
            adapter, str(summary["snapshot_id"]), entry["fetched_at"]
        )
        imported += 1
        items += int(summary["items"])
        stamps.append(str(summary["effective_date"]))
        if entry["fetched_at"]:
            fetched.append(str(entry["fetched_at"]))
        summaries.append(
            {
                "service_code": entry["service_code"],
                "region": entry["region"],
                "effective_date": summary["effective_date"],
                "source": summary["source"],
                "items": summary["items"],
                "checksum": summary["checksum"],
                "snapshot_id": summary["snapshot_id"],
                "fetched_at": entry["fetched_at"],
            }
        )

    if not entries:
        logger.warning(
            "price-snapshot document yielded ZERO importable snapshots (%d warning(s))",
            len(warnings),
        )

    return {
        "imported": imported,
        "skipped": skipped,
        "items": items,
        "snapshots": summaries,
        "schema_version": validated["schema_version"],
        "prices_as_of": min(stamps) if stamps else None,
        "fetched_at": max(fetched) if fetched else None,
        "warnings": warnings,
        "persisted": adapter is not None,
        "air_gap": airgap_enabled(),
    }


async def _preserve_fetch_stamp(
    adapter: Any, snapshot_id: str, fetched_at: Optional[str]
) -> None:
    """Restore the UPSTREAM fetch stamp on an imported snapshot (best effort).

    ``ingest_terms`` stamps ``created_at`` with ``NOW()`` - correct for a live
    download, misleading for a three-month-old bundle file. Overwriting it with
    the document's own ``fetched_at`` keeps the staleness warning honest. A
    failure here is logged and ignored: the prices themselves already landed.
    """
    if adapter is None or not fetched_at or not snapshot_id:
        return
    try:
        await _run(
            adapter,
            "UPDATE price_snapshots SET created_at = CAST(:fetched_at AS TIMESTAMP) "
            "WHERE id = :snapshot_id",
            {"fetched_at": fetched_at, "snapshot_id": snapshot_id},
        )
    except Exception as exc:  # pragma: no cover - driver-dependent
        logger.warning(
            "could not restore fetched_at=%s on snapshot %s: %s",
            fetched_at,
            snapshot_id,
            exc,
        )
