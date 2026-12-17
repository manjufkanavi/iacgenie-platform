# SPDX-License-Identifier: MPL-2.0
"""Cost API surface (EVOLUTION-PLAN F3.1b).

HTTP skin over the offline-first pricing core built in F3.1a
(:mod:`services.pricing`). Four verbs, each answering one question an operator
actually asks:

===========================  ====================================================
``POST /api/cost/estimate``  What will this stack cost per month, and how MUCH of
                             it do we actually know?
``GET  /api/cost/prices-status``
                             Where did today's numbers come from - the bundled
                             catalogue or a downloaded AWS snapshot - and how OLD
                             is it (dated stamps + a staleness verdict)?
``POST /api/cost/pricing/refresh``
                             User-triggered price refresh. ONLINE-ONLY: refused
                             with 409 while ``AIRGAP_MODE`` is set.
``POST /api/cost/pricing/import-snapshots``
                             Replay a versioned snapshot document (the file that
                             ships inside the air-gap bundle) into the price
                             tables. LEGAL in air-gap mode - it is offline work.
``GET  /api/cost/assumptions``
                             Which usage guesses drive the totals for this project?
``PUT  /api/cost/assumptions``
                             Pin those guesses down (validation at the boundary).
===========================  ====================================================

THREE RULES THIS MODULE REFUSES TO BREAK
----------------------------------------
1. FAIL CLOSED, VISIBLY. An estimate whose resources cannot be mapped travels
   back with ``coverage.unknown > 0`` and ``price_status="unknown_price"`` on the
   offending line. Nothing here converts UNKNOWN into ``0.0``.
2. PROVENANCE IS MANDATORY. Every estimate carries ``prices_as_of`` plus a
   coarse ``source`` (``seed`` | ``database``) and the raw upstream label in
   ``price_source_detail``. Seed figures must never masquerade as live list
   prices, so the seed stamp is repeated in ``prices_source``.
3. NEVER CLAIM A WRITE THAT DID NOT HAPPEN. Without a database adapter the
   assumptions endpoints reply ``"persisted": false`` and echo the validated
   values instead of inventing success. Same story for
   ``GET /prices-status``: ``db_connected`` tells the truth about whether a
   snapshot table was consulted.
4. AIR-GAP IS ANNOUNCED, NOT HIDDEN. ``AIRGAP_MODE=1`` disables the outbound
   price fetch (see :mod:`services.pricing.sync`); the status endpoint says so,
   the refresh endpoint refuses politely, and imported bundle snapshots keep the
   ``fetched_at`` stamp they arrived with so a stale catalogue stays visibly
   stale instead of masquerading as this morning's download.

HOUSE STYLE NOTES
-----------------
Request/response models live in this module (as in every sibling router), the
auth dependency is the very same :func:`~middleware.auth_middleware.verify_access_token`
used by :mod:`routers.cloud_credentials`, and the DB adapter is reached through a
dependency so tests can swap it for a double. The adapter itself is imported
LAZILY: this module must stay importable - and testable - on a machine with no
database drivers installed.
"""

from __future__ import annotations

import json
import logging
import math
import uuid
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from middleware.auth_middleware import require_admin, verify_access_token
from services.pricing import (
    SEED_CHECKSUM,
    SEED_PRICES_AS_OF,
    SEED_SOURCE,
    airgap_enabled,
    airgap_notice,
    estimate_from_specs,
    fetch_and_ingest,
    import_snapshot_document,
    plan_json_estimate,
    seed_terms,
)
from services.pricing.seed import SEED_REGION
from services.pricing.sync import PriceSnapshotDocumentError, PricingSyncError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/cost", tags=["cost"])


# ---------------------------------------------------------------------------
# Documented usage assumptions
# ---------------------------------------------------------------------------
#
# ``services/pricing/service.py`` deliberately does NOT own a defaults table
# (the resolver ships its own numeric defaults), so the API-level whitelist and
# the shipped values live here, next to the endpoint that validates them. These
# are DOCUMENTED GUESSES, not measurements: consuming one caps confidence at
# ``medium`` inside the resolver, and the estimate says so.

#: Built-in usage profile applied when a project pins nothing of its own.
DEFAULT_ASSUMPTIONS: Dict[str, Any] = {
    #: Lambda duration billed per month (512 MB x ~16.7 minutes of continuous run).
    "lambda_gb_seconds_per_month": 512_000_000,
    #: Invocation count per month.
    "lambda_requests_per_month": 3_000_000,
    #: Average stored volume expressed in GB-months.
    "s3_gb_months": 100,
    #: PUT/POST/write-class request count per month.
    "s3_put_requests_per_month": 1_000_000,
    #: Egress (data-transfer-out) volume per month, in GB.
    "data_transfer_gb_per_month": 50,
    #: Flag only: NAT gateways bill hourly. Accepted for forward-compatibility,
    #: IGNORED by the current resolver (there is no NAT term in the catalogue).
    "nat_gateway_hourly": True,
}

#: Additional knobs the resolver understands natively. Exposed so an operator can
#: steer a multi-instance or EBS-heavy profile without waiting for F3.2; they are
#: accepted (and validated) but intentionally NOT part of the shipped defaults.
EXTRA_RESOLVER_ASSUMPTION_KEYS: Tuple[str, ...] = (
    "ec2_instances",
    "s3_requests_per_month",
    "ebs_gb_months",
    "data_transfer_out_gb",
)

#: Keys an operator may pin. Everything else is a typo worth shouting about.
ALLOWED_ASSUMPTION_KEYS: Tuple[str, ...] = tuple(
    sorted(set(DEFAULT_ASSUMPTIONS) | set(EXTRA_RESOLVER_ASSUMPTION_KEYS))
)

#: Boolean switches (everything else is a non-negative quantity).
BOOLEAN_ASSUMPTION_KEYS: frozenset = frozenset({"nat_gateway_hourly"})

_TRUTHY_FLAGS = frozenset({"true", "t", "yes", "y", "on", "1"})
_FALSY_FLAGS = frozenset({"false", "f", "no", "n", "off", "0"})


# ---------------------------------------------------------------------------
# Price freshness / refresh knobs (EVOLUTION-PLAN F9.8)
# ---------------------------------------------------------------------------

#: Age (in days) past which a snapshot is REPORTED as stale. Surfacing only -
#: nothing here blocks an estimate, because refusing to price a slightly older
#: snapshot would be far worse than showing a dated number.
PRICE_STALENESS_THRESHOLD_DAYS = 30

#: Services the user-triggered refresh covers by default. Mirrors the daily beat
#: list in ``celery_worker.PRICE_SYNC_SERVICE_REGIONS``: each AWS bulk offer is
#: hundreds of megabytes, so the default set stays deliberately small. Callers
#: may widen it explicitly via ``service_codes``.
DEFAULT_REFRESH_SERVICE_CODES: Tuple[str, ...] = ("AmazonEC2", "AmazonS3", "AWSLambda")

#: Region assumed when a refresh names none (the platform's home region).
DEFAULT_REFRESH_REGION = "us-east-1"


# ---------------------------------------------------------------------------
# Pydantic schemas (defined here - house style)
# ---------------------------------------------------------------------------


class CostEstimateRequest(BaseModel):
    """Either an explicit spec list or a tofu plan document - never both."""

    project_id: Optional[str] = Field(
        default=None,
        description=(
            "Optional project whose pinned usage assumptions should be layered "
            "over the documented defaults (requires a database)."
        ),
    )
    region: str = Field(
        default="us-east-1",
        description="Region assumed for resources that do not declare one.",
    )
    plan_json: Optional[Dict[str, Any]] = Field(
        default=None,
        description="Parsed `tofu show -json` plan document.",
    )
    specs: Optional[List[Dict[str, Any]]] = Field(
        default=None,
        description='Explicit resource specs, e.g. {"service": "AmazonEC2", ...}.',
    )


class AssumptionsUpdateRequest(BaseModel):
    """A partial usage profile for one project."""

    project_id: str = Field(..., min_length=1, description="Target project id.")
    assumptions: Dict[str, Any] = Field(
        default_factory=dict,
        description="Subset of the allowed assumption keys to pin.",
    )


class PriceRefreshRequest(BaseModel):
    """Which price slices a user wants pulled from upstream RIGHT NOW."""

    region: str = Field(
        default=DEFAULT_REFRESH_REGION,
        min_length=1,
        description="Region to refresh (each service offer is region-specific).",
    )
    service_codes: Optional[List[str]] = Field(
        default=None,
        description=(
            "AWS bulk service codes to refresh; defaults to the three services the "
            "generator emits by default."
        ),
    )


# ---------------------------------------------------------------------------
# Adapter plumbing (lazy + duck-typed, exactly like services.pricing.sync)
# ---------------------------------------------------------------------------


def _current_adapter() -> Optional[Any]:
    """Live DB adapter, or ``None`` when this process has no database.

    Resolution is deliberately defensive: an installation without DB drivers, a
    worker that never initialised the pool, and a unit test all land on ``None``
    rather than an exception. ``None`` is a legitimate operating mode here - it
    means "serve the bundled catalogue and admit it".
    """
    try:
        from db.db_provider import db_provider  # imported lazily on purpose
    except Exception:
        logger.debug("db_provider unavailable - cost API runs in seed-only mode")
        return None

    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        return None
    if not any(hasattr(adapter, verb) for verb in ("execute_query", "execute_command")):
        return None
    return adapter


async def get_cost_adapter() -> Optional[Any]:
    """Dependency mirroring ``routers/cloud_credentials.get_db``.

    Returns:
        The active adapter, or ``None`` when no database is configured. Injectable
        so router tests can substitute a double (and so they never touch a socket).
    """
    return _current_adapter()


async def _execute(
    adapter: Any, sql: str, params: Optional[Dict[str, Any]] = None
) -> Any:
    """Run SQL through whichever verb the adapter exposes (sync or async)."""
    for verb in ("execute_query", "execute_command"):
        runner = getattr(adapter, verb, None)
        if runner is None:
            continue
        result = runner(sql, params or {})
        if hasattr(result, "__await__"):
            return await result
        return result
    raise RuntimeError("adapter exposes neither execute_query nor execute_command")


def _cells(row: Any) -> List[Any]:
    """Positional cells of a driver row (dict rows included, positionally ordered)."""
    if isinstance(row, dict):
        return list(row.values())
    if isinstance(row, (list, tuple)):
        return list(row)
    try:
        # T14 (kanban t_c9685858): a sqlalchemy.engine.Row IS a sequence over
        # VALUES; wrapping it as ONE cell shifted every positional read below
        # (cells[0], cells[:6], ...). Only true scalars degrade to a single cell.
        return list(row)
    except TypeError:  # noqa: BLE001 - non-iterable scalars are the last resort
        return [row]


def _json_loads_lenient(raw: Any) -> Any:
    """Decode a JSON column value, tolerating drivers that hand back text/bytes."""
    if isinstance(raw, (dict, list, bool, int, float)) or raw is None:
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


# ---------------------------------------------------------------------------
# Assumption validation
# ---------------------------------------------------------------------------


def _rejected(
    key: str, message: str, code: str, extra: Optional[Dict[str, Any]] = None
) -> HTTPException:
    detail: Dict[str, Any] = {
        "error": "VALIDATION_ERROR",
        "message": message,
        "code": code,
    }
    detail.update(extra or {})
    return HTTPException(status_code=422, detail=detail)


def _coerce_quantity(key: str, raw: Any) -> Any:
    """Coerce a usage quantity to a JSON-safe non-negative number."""
    if isinstance(raw, bool):  # bool is an int subclass - never a quantity
        raise _rejected(
            key,
            f"Cost assumption '{key}' expects a number, received a boolean.",
            "INVALID_COST_ASSUMPTION_VALUE",
            {"key": key, "allowed_keys": list(ALLOWED_ASSUMPTION_KEYS)},
        )
    try:
        value = Decimal(str(raw).strip())
    except (AttributeError, InvalidOperation, TypeError, ValueError):
        raise _rejected(
            key,
            f"Cost assumption '{key}' expects a number, received {raw!r}.",
            "INVALID_COST_ASSUMPTION_VALUE",
            {"key": key, "allowed_keys": list(ALLOWED_ASSUMPTION_KEYS)},
        )
    if not math.isfinite(float(value)) or value < 0:
        raise _rejected(
            key,
            f"Cost assumption '{key}' must be a finite, non-negative number.",
            "INVALID_COST_ASSUMPTION_VALUE",
            {"key": key, "allowed_keys": list(ALLOWED_ASSUMPTION_KEYS)},
        )
    return int(value) if value == value.to_integral_value() else float(value)


def _coerce_flag(key: str, raw: Any) -> bool:
    """Coerce a boolean switch, accepting the usual textual spellings."""
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)) and raw in (0, 1):
        return bool(raw)
    token = str(raw).strip().lower()
    if token in _TRUTHY_FLAGS:
        return True
    if token in _FALSY_FLAGS:
        return False
    raise _rejected(
        key,
        f"Cost assumption '{key}' expects a boolean, received {raw!r}.",
        "INVALID_COST_ASSUMPTION_VALUE",
        {"key": key, "allowed_keys": list(ALLOWED_ASSUMPTION_KEYS)},
    )


def _validate_assumption(raw_key: Any, raw_value: Any) -> Tuple[str, Any]:
    """Whitelist-check one assumption and normalise its value.

    Raises:
        HTTPException: 422 for an unknown key (listing every allowed key) or an
            unusable value. Rejecting typos at the boundary beats storing a knob
            the resolver silently ignores forever.
    """
    key = str(raw_key).strip()
    if key not in ALLOWED_ASSUMPTION_KEYS:
        raise _rejected(
            key,
            (
                f"Unknown cost assumption '{key}'. "
                f"Allowed keys: {', '.join(ALLOWED_ASSUMPTION_KEYS)}."
            ),
            "UNKNOWN_COST_ASSUMPTION",
            {
                "key": key,
                "allowed_keys": list(ALLOWED_ASSUMPTION_KEYS),
                "defaults": dict(DEFAULT_ASSUMPTIONS),
            },
        )
    if key in BOOLEAN_ASSUMPTION_KEYS:
        return key, _coerce_flag(key, raw_value)
    return key, _coerce_quantity(key, raw_value)


def _validate_assumptions(payload: Dict[str, Any]) -> Dict[str, Any]:
    validated: Dict[str, Any] = {}
    for raw_key, raw_value in (payload or {}).items():
        key, value = _validate_assumption(raw_key, raw_value)
        validated[key] = value
    return validated


def _effective(values: Dict[str, Any]) -> Dict[str, Any]:
    """Defaults with the pinned overrides laid on top (the resolver's view)."""
    merged: Dict[str, Any] = dict(DEFAULT_ASSUMPTIONS)
    merged.update(values or {})
    return merged


# ---------------------------------------------------------------------------
# Persistence helpers (cost_assumptions, migration 014)
# ---------------------------------------------------------------------------


async def _load_project_assumptions(adapter: Any, project_id: str) -> Dict[str, Any]:
    """Stored overrides for a project, restricted to whitelisted keys."""
    rows = await _execute(
        adapter,
        "SELECT key, value FROM cost_assumptions WHERE project_id = %(project_id)s "
        "ORDER BY key",
        {"project_id": project_id},
    )
    stored: Dict[str, Any] = {}
    for row in rows or []:
        cells = _cells(row)
        if len(cells) < 2:
            continue
        key, value = cells[0], _json_loads_lenient(cells[1])
        key = str(key).strip()
        if key not in ALLOWED_ASSUMPTION_KEYS:
            # Written by something older/other than this API: ignore rather than
            # feed an unrecognised knob into the resolver.
            logger.warning("ignoring unsupported stored cost assumption '%s'", key)
            continue
        stored[key] = value
    return stored


async def _store_assumptions(
    adapter: Any, project_id: str, values: Dict[str, Any]
) -> int:
    """Upsert one row per assumption (unique on ``(project_id, key)``).

    Returns:
        Number of rows written - surfaced so the caller can report an honest
        ``persisted`` flag instead of guessing.
    """
    stamped = datetime.now(timezone.utc)
    written = 0
    for key, value in sorted(values.items()):
        await _execute(
            adapter,
            "INSERT INTO cost_assumptions (id, project_id, key, value, updated_at) "
            "VALUES (%(id)s, %(project_id)s, %(key)s, %(value)s, %(updated_at)s) "
            "ON CONFLICT (project_id, key) DO UPDATE SET "
            "value = EXCLUDED.value, updated_at = EXCLUDED.updated_at",
            {
                "id": str(uuid.uuid4()),
                "project_id": project_id,
                "key": key,
                "value": json.dumps(value),
                "updated_at": stamped,
            },
        )
        written += 1
    return written


# ---------------------------------------------------------------------------
# Prices-status helpers
# ---------------------------------------------------------------------------


def _catalogue_coverage() -> Dict[str, Any]:
    """What the BUNDLED catalogue can price (offline capability badge)."""
    terms = seed_terms()
    services = sorted(
        {str(term.get("service_code")) for term in terms if term.get("service_code")}
    )
    return {"services": services, "term_count": len(terms)}


def _seed_snapshot_view() -> List[Dict[str, Any]]:
    """Project the bundled catalogue into the snapshot-row shape.

    These are NOT database rows - they are labelled ``synthesized`` and carry the
    seed checksum/stamp so a consumer can never mistake them for a download.
    """
    grouped: Dict[Tuple[str, str], int] = {}
    for term in seed_terms():
        key = (str(term.get("service_code")), str(term.get("region") or SEED_REGION))
        grouped[key] = grouped.get(key, 0) + 1
    return [
        {
            "service_code": service_code,
            "region": region,
            "effective_date": SEED_PRICES_AS_OF,
            "source": SEED_SOURCE,
            "item_count": count,
            "checksum": SEED_CHECKSUM,
            "synthesized": True,
        }
        for (service_code, region), count in sorted(grouped.items())
    ]


async def _fetch_snapshot_rows(adapter: Any) -> List[Dict[str, Any]]:
    """Latest snapshot per (service, region) straight from ``price_snapshots``."""
    rows = await _execute(
        adapter,
        "SELECT service_code, region, effective_date, source, checksum, item_count "
        "FROM price_snapshots ORDER BY service_code, region, effective_date DESC",
    )
    seen: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for row in rows or []:
        cells = _cells(row)
        if len(cells) < 6:
            continue
        service_code, region, effective_date, source, checksum, item_count = cells[:6]
        pair = (str(service_code), str(region))
        if pair in seen:
            continue  # oldest duplicate: the newest one already won
        seen[pair] = {
            "service_code": service_code,
            "region": region,
            "effective_date": (
                effective_date.isoformat()
                if hasattr(effective_date, "isoformat")
                else effective_date
            ),
            "source": source,
            "item_count": item_count,
            "checksum": checksum,
            "synthesized": False,
        }
    return [seen[key] for key in sorted(seen)]


def _days_between(older_iso: Optional[str], now: datetime) -> Optional[int]:
    """Whole days between an ISO date/timestamp and ``now`` (``None`` if unknown).

    Only the DATE part matters for staleness, so a full timestamp is truncated -
    a snapshot fetched at 23:59 yesterday is one day old, not twenty-three hours.
    """
    if not older_iso:
        return None
    text = str(older_iso).strip().replace("Z", "+00:00")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    reference = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
    return max(0, (reference - moment).days)


def _freshness_block(
    stamps: List[Dict[str, Any]], *, source: str, note: Optional[str] = None
) -> Dict[str, Any]:
    """Summarise snapshot currency as DATED STAMPS plus a staleness verdict.

    ``prices_as_of`` here is the OLDEST stamp in play (a total mixing a fresh EC2
    file with a stale S3 file is only as trustworthy as the stale one), while
    ``newest_effective_date`` shows the best case. ``stale`` is ``None`` when the
    stamps could not be determined at all - unknown stays unknown rather than
    being rounded down to "fresh".
    """
    now = datetime.now(timezone.utc)
    per_service: List[Dict[str, Any]] = []
    ages: List[int] = []
    stale_services: List[str] = []

    for stamp in stamps:
        effective = stamp.get("effective_date")
        age = _days_between(effective, now) if effective else None
        entry = {
            "service_code": stamp.get("service_code"),
            "region": stamp.get("region"),
            "effective_date": effective,
            "fetched_at": stamp.get("fetched_at"),
            "source": stamp.get("source"),
            "age_days": age,
            "stale": None if age is None else age >= PRICE_STALENESS_THRESHOLD_DAYS,
        }
        per_service.append(entry)
        if age is None:
            continue
        ages.append(age)
        if entry["stale"]:
            stale_services.append(
                f"{entry['service_code']}/{entry['region']} ({age}d)"
            )

    dates = sorted(
        str(stamp["effective_date"]) for stamp in stamps if stamp.get("effective_date")
    )
    return {
        "checked_at": now.isoformat(timespec="seconds"),
        "threshold_days": PRICE_STALENESS_THRESHOLD_DAYS,
        "prices_as_of": dates[0] if dates else None,
        "newest_effective_date": dates[-1] if dates else None,
        "oldest_age_days": max(ages) if ages else None,
        "stale": bool(stale_services) if dates else None,
        "stale_services": stale_services,
        "per_service": per_service,
        "source": source,
        "air_gap": airgap_enabled(),
        "air_gap_note": airgap_notice(),
        "refresh_endpoint": "/api/cost/pricing/refresh",
        "note": note,
    }


async def _fetch_snapshot_stamps(adapter: Any) -> List[Dict[str, Any]]:
    """Per-slice currency stamps (effective date + upstream fetch timestamp).

    A SEPARATE read from :func:`_fetch_snapshot_rows` on purpose: the status
    endpoint's snapshot projection is a frozen contract its clients already
    parse, while freshness needs ``created_at`` too. Best effort - a driver that
    chokes on the extra column degrades the stamp block, never the whole status.
    """
    rows = await _execute(
        adapter,
        "SELECT service_code, region, effective_date, created_at, source "
        "FROM price_snapshots ORDER BY service_code, region, effective_date DESC",
    )
    seen: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for row in rows or []:
        cells = _cells(row)
        if len(cells) < 4:
            continue
        service_code, region, effective_date, created_at = cells[:4]
        source = cells[4] if len(cells) > 4 else None
        pair = (str(service_code), str(region))
        if pair in seen:
            continue  # newest row already won (ORDER BY puts it first)
        seen[pair] = {
            "service_code": service_code,
            "region": region,
            "effective_date": (
                effective_date.isoformat()
                if hasattr(effective_date, "isoformat")
                else (str(effective_date) if effective_date is not None else None)
            ),
            "fetched_at": (
                created_at.isoformat()
                if hasattr(created_at, "isoformat")
                else (str(created_at) if created_at is not None else None)
            ),
            "source": source,
        }
    return [seen[key] for key in sorted(seen)]


# ---------------------------------------------------------------------------
# Provenance decoration
# ---------------------------------------------------------------------------


def _annotate_provenance(
    document: Dict[str, Any], *, adapter: Optional[Any]
) -> Dict[str, Any]:
    """Add the API-level provenance block on top of the service document.

    ``source`` is the COARSE bucket the brief asks for (``seed`` | ``database``);
    ``price_source_detail`` preserves the finer upstream label (``aws_bulk``,
    ``mixed``, ...) so collapsing it here loses no information. ``prices_source``
    repeats the seed stamp whenever the bundled catalogue answered, because a
    rounded-off demo price deserves to be shouted about.
    """
    enriched = dict(document or {})
    raw_source = enriched.get("source")
    seed_backed = raw_source == SEED_SOURCE or (raw_source is None and adapter is None)
    enriched["source"] = "seed" if seed_backed else "database"
    enriched["prices_source"] = SEED_PRICES_AS_OF if seed_backed else None
    enriched["price_source_detail"] = raw_source
    return enriched


# ---------------------------------------------------------------------------
# Boot hook
# ---------------------------------------------------------------------------


async def prime_pricing_seed() -> Dict[str, Any]:
    """BEST-EFFORT startup warm-up: guarantee the in-memory catalogue exists.

    Never raises - a pricing bootstrap problem must not stop the API from booting
    (every endpoint degrades to honest UNKNOWN quotes without it).

    Returns:
        The ``ensure_seed_if_empty`` summary, or ``{}`` when it could not run.
    """
    try:
        from services.pricing.sync import ensure_seed_if_empty

        summary = ensure_seed_if_empty(None)
        if hasattr(summary, "__await__"):
            summary = await summary
        summary = summary or {}
        logger.info(
            "pricing seed ready (in-memory): items=%s prices_as_of=%s",
            summary.get("items"),
            summary.get("prices_as_of") or SEED_PRICES_AS_OF,
        )
        return summary
    except Exception:
        logger.warning("pricing seed warm-up skipped (non-fatal)", exc_info=True)
        return {}


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post("/estimate")
async def estimate_cost(
    body: CostEstimateRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_cost_adapter),
) -> Dict[str, Any]:
    """Monthly cost estimate for explicit specs or a tofu plan document.

    Exactly one of ``plan_json`` / ``specs`` must be supplied; supplying both (or
    neither) leaves the intent ambiguous, which is a 422 rather than a guess.

    Raises:
        HTTPException: 422 for a missing/ambiguous input, 500 when the pricing
            service blows up (details logged, never returned).
    """
    has_plan = body.plan_json is not None
    has_specs = body.specs is not None

    if not has_plan and not has_specs:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "VALIDATION_ERROR",
                "message": (
                    "Provide exactly one of 'plan_json' or 'specs'; neither was sent."
                ),
                "code": "COST_ESTIMATE_INPUT_REQUIRED",
                "allowed_inputs": ["plan_json", "specs"],
            },
        )
    if has_plan and has_specs:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "VALIDATION_ERROR",
                "message": (
                    "Send EITHER 'plan_json' OR 'specs', not both - the estimate "
                    "would silently ignore one of them."
                ),
                "code": "COST_ESTIMATE_INPUT_AMBIGUOUS",
                "allowed_inputs": ["plan_json", "specs"],
            },
        )

    assumptions: Optional[Dict[str, Any]] = None
    if body.project_id and adapter is not None:
        try:
            assumptions = await _load_project_assumptions(adapter, body.project_id)
        except Exception:
            # A broken assumption read must not kill the estimate; the resolver
            # falls back to its documented defaults and says so.
            logger.exception(
                "cost estimate: could not load assumptions for project %s",
                body.project_id,
            )
            assumptions = None

    try:
        if has_plan:
            document = await plan_json_estimate(
                body.plan_json,
                region=body.region,
                assumptions=assumptions,
                adapter=adapter,
            )
        else:
            document = await estimate_from_specs(
                list(body.specs or []),
                region=body.region,
                assumptions=assumptions,
                adapter=adapter,
            )
    except HTTPException:
        raise
    except Exception:
        logger.exception("cost estimate failed (region=%s)", body.region)
        raise HTTPException(
            status_code=500,
            detail={
                "error": "ESTIMATION_FAILED",
                "message": (
                    "The pricing service could not produce an estimate. "
                    "See server logs for the cause."
                ),
                "code": "PRICING_ESTIMATE_FAILED",
            },
        )

    return _annotate_provenance(document, adapter=adapter)


@router.get("/prices-status")
async def prices_status(
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_cost_adapter),
) -> Dict[str, Any]:
    """Where the current price figures come from, and how wide the coverage is.

    With no database this answers from the bundled catalogue and says so plainly
    (``db_connected: false``, synthesized snapshot rows, an explanatory note).
    """
    notes: List[str] = []
    snapshots: List[Dict[str, Any]] = []
    db_connected = False

    if adapter is None:
        notes.append(
            "no database adapter configured - reporting the bundled seed "
            "catalogue; database snapshots appear after the first pricing sync"
        )
    else:
        try:
            snapshots = await _fetch_snapshot_rows(adapter)
            db_connected = True
        except Exception:
            logger.exception("prices-status: could not read price_snapshots")
            notes.append(
                "price_snapshots could not be read - falling back to the "
                "bundled seed catalogue"
            )

    if not snapshots:
        snapshots = _seed_snapshot_view()
        if db_connected:
            notes.append(
                "no price snapshots stored yet - the bundled seed catalogue is "
                "in effect until the first sync lands"
            )

    non_seed = [row for row in snapshots if row.get("source") != SEED_SOURCE]
    if non_seed and not any(row.get("source") == SEED_SOURCE for row in snapshots):
        notes.append("every snapshot came from a download; the seed catalogue is idle")

    # Freshness is a SECOND, best-effort read: dated stamps + a staleness verdict
    # (F9.8). Losing it must never cost the operator the snapshot list above.
    freshness_notes: List[str] = []
    if adapter is None:
        freshness = _freshness_block(
            [
                {
                    "service_code": row.get("service_code"),
                    "region": row.get("region"),
                    "effective_date": row.get("effective_date"),
                    "fetched_at": None,
                    "source": row.get("source"),
                }
                for row in snapshots
            ],
            source="seed",
            note=(
                "no database - stamps describe the bundled catalogue, which is "
                "approximate list pricing rather than a measured download"
            ),
        )
    else:
        try:
            stamps = await _fetch_snapshot_stamps(adapter)
            freshness = _freshness_block(
                stamps or [
                    {
                        "service_code": row.get("service_code"),
                        "region": row.get("region"),
                        "effective_date": row.get("effective_date"),
                        "fetched_at": None,
                        "source": row.get("source"),
                    }
                    for row in snapshots
                ],
                source="database",
            )
        except Exception:
            logger.exception("prices-status: could not read price snapshot stamps")
            freshness = _freshness_block([], source="unknown", note="stamp read failed")
            freshness_notes.append(
                "price snapshot stamps could not be read - freshness is UNKNOWN "
                "(treat displayed prices as potentially stale)"
            )

    if freshness.get("stale"):
        notes.append(
            "price snapshots are STALE (>= "
            f"{PRICE_STALENESS_THRESHOLD_DAYS} days old): "
            + ", ".join(freshness["stale_services"])
        )
    notes.extend(freshness_notes)

    return {
        "snapshots": snapshots,
        # Seed is "active" while nothing newer-than-the-catalogue has landed.
        "seed_active": not non_seed,
        "coverage": _catalogue_coverage(),
        "db_connected": db_connected,
        "freshness": freshness,
        "notes": notes,
    }


@router.post("/pricing/refresh")
async def refresh_prices(
    body: Optional[PriceRefreshRequest] = None,
    user: Dict[str, Any] = Depends(require_admin),
    adapter: Optional[Any] = Depends(get_cost_adapter),
) -> Dict[str, Any]:
    """USER-TRIGGERED price refresh - the online counterpart of the bundle import.

    Pulls the requested AWS bulk offers through
    :func:`services.pricing.sync.fetch_and_ingest` (the pricing package's ONLY
    network site) and stores each as a NEW immutable snapshot, leaving history
    intact. Admin-only: this spends bandwidth and mutates shared price data.

    AIR-GAP BEHAVIOUR: with ``AIRGAP_MODE`` set the endpoint refuses with 409
    before touching a socket. The supported offline path is
    ``POST /api/cost/pricing/import-snapshots`` with a document shipped inside
    the bundle - see platform/docs/AIRGAP.md.

    Partial failure is reported, never hidden: each service comes back with its
    outcome, and the call answers 502 only when NOTHING was refreshed (a caller
    must never read a failed refresh as success).

    Raises:
        HTTPException: 403 for a non-admin, 409 in air-gap mode, 503 without a
            database, 502 when every requested service failed.
    """
    if airgap_enabled():
        notice = airgap_notice() or ""
        logger.warning(
            "price refresh refused for %s: air-gap mode", user.get("uid")
        )
        raise HTTPException(
            status_code=409,
            detail={
                "error": "AIR_GAP_MODE",
                "message": (
                    "Price refresh is disabled: this installation runs with "
                    "AIRGAP_MODE set. Import a price-snapshot document instead "
                    "(POST /api/cost/pricing/import-snapshots)."
                ),
                "code": "AIRGAP_REFRESH_REFUSED",
                "hint": notice,
                "alternative": "/api/cost/pricing/import-snapshots",
            },
        )

    if adapter is None:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "PRICING_STORAGE_UNAVAILABLE",
                "message": (
                    "No database adapter is configured, so a refreshed snapshot "
                    "could not be stored. Refusing to pretend otherwise."
                ),
                "code": "COST_ADAPTER_MISSING",
            },
        )

    requested = (body.service_codes if body else None) or list(
        DEFAULT_REFRESH_SERVICE_CODES
    )
    region = (body.region if body and body.region else DEFAULT_REFRESH_REGION).strip()

    results: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    for service_code in requested:
        code = str(service_code).strip()
        if not code:
            continue
        try:
            # ``fetch_and_ingest`` is dual-mode (allow_sync_or_async): inside this
            # coroutine it hands back awaitable work rather than blocking here.
            summary = await fetch_and_ingest(adapter, code, region)
        except PricingSyncError as exc:
            # Operational failure (DNS, TLS, throttling, surprising shape): the
            # previous snapshot stays authoritative and the resolver keeps
            # failing closed on whatever it cannot price.
            logger.warning("price refresh failed for %s/%s: %s", code, region, exc)
            errors.append({"service_code": code, "region": region, "error": str(exc)})
            results.append({"service_code": code, "region": region, "status": "error"})
            continue
        results.append(
            {
                "service_code": code,
                "region": region,
                "status": "ok",
                "items": summary.get("items"),
                "effective_date": summary.get("effective_date"),
                "checksum": summary.get("checksum"),
                "snapshot_id": summary.get("snapshot_id"),
                "source": summary.get("source"),
            }
        )

    refreshed = len([row for row in results if row["status"] == "ok"])
    if requested and refreshed == 0:
        raise HTTPException(
            status_code=502,
            detail={
                "error": "PRICE_REFRESH_FAILED",
                "message": (
                    "None of the requested price offers could be refreshed; the "
                    "previous snapshots remain authoritative."
                ),
                "code": "PRICE_REFRESH_UPSTREAM_FAILURE",
                "errors": errors,
            },
        )

    return {
        "requested": [row["service_code"] for row in results],
        "region": region,
        "refreshed": refreshed,
        "failed": len(errors),
        "results": results,
        "errors": errors,
        "air_gap": False,
        "note": (
            None
            if not errors
            else "some services failed to refresh; their previous snapshots stand"
        ),
    }


@router.post("/pricing/import-snapshots")
async def import_price_snapshots(
    document: Dict[str, Any] = Body(
        ...,
        description=(
            "Versioned price-snapshot document as dumped by "
            "scripts/export_price_snapshots.py (kind=iacgenie-price-snapshots)."
        ),
    ),
    user: Dict[str, Any] = Depends(require_admin),
    adapter: Optional[Any] = Depends(get_cost_adapter),
) -> Dict[str, Any]:
    """Import bundled price snapshots - the OFFLINE refresh path (F9.8).

    Accepts the JSON document that ships inside the release bundle and replays it
    through the same write path a live download uses, preserving each snapshot's
    ``effective_date``, ``source``, ``checksum`` and ``fetched_at`` so an imported
    catalogue never impersonates a fresh download. No network is involved, which
    is exactly why it stays legal while ``AIRGAP_MODE`` is set.

    Malformed or future-schema documents are refused with 422 (with the reasons),
    and individually unusable snapshots are SKIPPED and reported - a half-loaded
    bundle is surfaced, never smoothed over.

    Raises:
        HTTPException: 403 for a non-admin, 422 for an unusable document (or one
            that imported nothing), 503 without a database.
    """
    if adapter is None:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "PRICING_STORAGE_UNAVAILABLE",
                "message": (
                    "No database adapter is configured, so snapshots cannot be "
                    "stored. Nothing was imported."
                ),
                "code": "COST_ADAPTER_MISSING",
            },
        )

    try:
        summary = await import_snapshot_document(adapter, document or {})
    except PriceSnapshotDocumentError as exc:
        logger.warning("price snapshot import rejected: %s", exc)
        raise HTTPException(
            status_code=422,
            detail={
                "error": "SNAPSHOT_DOCUMENT_INVALID",
                "message": str(exc),
                "code": "PRICE_SNAPSHOT_DOCUMENT_REJECTED",
            },
        ) from exc

    if summary["imported"] == 0:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "SNAPSHOT_DOCUMENT_EMPTY",
                "message": (
                    "The document contained no importable snapshot; existing price "
                    "data was left untouched."
                ),
                "code": "PRICE_SNAPSHOT_NOTHING_IMPORTED",
                "skipped": summary["skipped"],
                "warnings": summary["warnings"],
            },
        )

    logger.info(
        "price snapshots imported by %s: %d snapshot(s), %d term(s), prices_as_of=%s",
        user.get("uid"),
        summary["imported"],
        summary["items"],
        summary["prices_as_of"],
    )
    return {
        "imported": summary["imported"],
        "skipped": summary["skipped"],
        "items": summary["items"],
        "snapshots": summary["snapshots"],
        "schema_version": summary["schema_version"],
        "prices_as_of": summary["prices_as_of"],
        "fetched_at": summary["fetched_at"],
        "warnings": summary["warnings"],
        "persisted": summary["persisted"],
        "air_gap": summary["air_gap"],
        "note": (
            "Prices came from the imported bundle; refresh them by importing a "
            "newer document (or clearing AIRGAP_MODE on a host with egress)."
            if summary["air_gap"]
            else None
        ),
    }


@router.get("/assumptions")
async def get_assumptions(
    project_id: str = Query(
        ..., min_length=1, description="Project whose usage profile is requested."
    ),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_cost_adapter),
) -> Dict[str, Any]:
    """Effective usage assumptions for a project (overrides over defaults).

    ``assumptions`` is the flat ``[{key, value}]`` row list; ``values`` is the
    same data as a mapping for convenient rendering. Without a database the
    built-in defaults come back with ``persisted: false``.
    """
    pid = project_id.strip()
    if not pid:
        raise _rejected(
            "",
            "'project_id' must not be blank.",
            "PROJECT_ID_REQUIRED",
        )

    stored: Dict[str, Any] = {}
    persisted = False
    note: Optional[str] = None

    if adapter is None:
        note = (
            "no database adapter configured - returning built-in defaults; "
            "nothing was persisted"
        )
    else:
        try:
            stored = await _load_project_assumptions(adapter, pid)
            persisted = True
        except Exception:
            logger.exception("could not read cost assumptions for project %s", pid)
            raise HTTPException(
                status_code=500,
                detail={
                    "error": "ASSUMPTIONS_UNAVAILABLE",
                    "message": (
                        "Stored cost assumptions could not be read. "
                        "See server logs for the cause."
                    ),
                    "code": "COST_ASSUMPTIONS_READ_FAILED",
                },
            )

    effective = _effective(stored)
    return {
        "project_id": pid,
        "assumptions": [
            {"key": key, "value": value} for key, value in sorted(effective.items())
        ],
        "values": effective,
        "defaults": dict(DEFAULT_ASSUMPTIONS),
        "override_keys": sorted(stored),
        "persisted": persisted,
        "note": note,
    }


@router.put("/assumptions")
async def put_assumptions(
    body: AssumptionsUpdateRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_cost_adapter),
) -> Dict[str, Any]:
    """Pin usage assumptions for a project.

    Unknown keys are refused with 422 and the full whitelist, so a typo becomes a
    conversation instead of a silently ignored knob. Writes go through the adapter
    when one exists; otherwise the response states ``persisted: false`` and echoes
    the validated values (dev-mode honesty - never a fake success).

    Raises:
        HTTPException: 422 for a bad key/value, 500 when the write fails.
    """
    pid = body.project_id.strip()
    if not pid:
        raise _rejected("", "'project_id' must not be blank.", "PROJECT_ID_REQUIRED")

    validated = _validate_assumptions(body.assumptions)
    effective = _effective(validated)

    if adapter is None:
        logger.info(
            "cost assumptions validated but not persisted (no adapter): project=%s keys=%s",
            pid,
            sorted(validated),
        )
        return {
            "project_id": pid,
            "assumptions": [
                {"key": key, "value": value} for key, value in sorted(validated.items())
            ],
            "values": validated,
            "effective": effective,
            "defaults": dict(DEFAULT_ASSUMPTIONS),
            "persisted": False,
            "written": 0,
            "note": (
                "no database adapter configured - assumptions validated and "
                "returned, but NOT saved"
            ),
        }

    try:
        written = await _store_assumptions(adapter, pid, validated)
    except Exception:
        logger.exception("could not persist cost assumptions for project %s", pid)
        raise HTTPException(
            status_code=500,
            detail={
                "error": "ASSUMPTIONS_NOT_PERSISTED",
                "message": (
                    "Cost assumptions were validated but could not be saved. "
                    "See server logs for the cause."
                ),
                "code": "COST_ASSUMPTIONS_WRITE_FAILED",
            },
        )

    return {
        "project_id": pid,
        "assumptions": [
            {"key": key, "value": value} for key, value in sorted(validated.items())
        ],
        "values": validated,
        "effective": effective,
        "defaults": dict(DEFAULT_ASSUMPTIONS),
        "persisted": True,
        "written": written,
        "note": None,
    }
