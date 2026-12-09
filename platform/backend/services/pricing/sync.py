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
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Awaitable, Callable, Dict, List, Optional, Union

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


class PricingSyncError(RuntimeError):
    """Raised when a price payload cannot be fetched or understood.

    Distinct from "parsed to zero terms": this is an operational failure (DNS,
    TLS, 4xx/5xx, truncated body) that an operator or scheduler must react to.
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

    Raises:
        PricingSyncError: transport blew up, the body was empty, or it parsed to
            zero terms (a shape surprise that deserves attention, not silence).
    """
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
