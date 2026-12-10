# SPDX-License-Identifier: MPL-2.0
"""GCP Cloud Billing Catalogue -> the house normalised price term (P5.1 / F5.6).

WHY A SECOND READER NEXT TO :mod:`services.pricing.parser`
---------------------------------------------------------
``parser`` speaks AWS: a several-hundred-megabyte ``products``+``terms`` tree, or
the flattened CSV dialect with its ``#`` banner. GCP publishes prices through a
completely different door - the Cloud Billing API's ``projects/*/skus`` list, a
flat array of SKU objects whose money sits in
``pricingInfo[].pricingExpression.tieredRates[].unitCost`` (older accounts still
serve ``pricingInfo[].rate``). Translating THAT shape is done here so the AWS
reader stays focused and, more importantly, so every DOWNSTREAM stage stays
untouched: these functions emit the very same normalised term contract as
:func:`~services.pricing.parser.parse_bulk_json`, assembled through the same
:func:`~services.pricing.parser.build_term` funnel. The resolver, the immutable
snapshot writer and the estimation facade cannot tell the clouds apart.

Rules inherited from the package (and restated because they bite):

* PURE READERS - no network, no filesystem, no clock. :func:`parse_gcp_catalog`
  is a function in, terms out, which is what keeps unit tests instantaneous and
  what lets an air-gapped install ingest a catalogue copied in by hand.
* MONEY STAYS DECIMAL. ``per_unit`` is a :class:`~decimal.Decimal` built from the
  published digit string, never a float. Floats enter only at the API edge.
* NEVER RAISE. An unrecognisable payload yields ``[]`` plus a logged warning. A
  pricing reader that throws mid-import aborts a sync half-way through a
  snapshot; an empty result is visible, recoverable and FAILS CLOSED (the
  resolver then reports UNKNOWN rather than guessing).
* UNIT HONESTY. GCP metering units collapse onto the three bases the resolver can
  actually scale (:data:`UNIT_HOURS`, :data:`UNIT_REQUESTS`,
  :data:`UNIT_GB_MONTH`). Anything else is stored as ``Quantity`` WITH NO
  DISCERNIBLE DRIVER, which the resolver refuses - an exotic GCP meter therefore
  produces UNKNOWN, never an invented multiplier. Fabricating a zero is the sin
  this whole package exists to prevent (EVOLUTION-PLAN F3.2).

PROVENANCE
----------
Snapshots written by :func:`ingest_gcp_skus` carry ``source='gcp_catalog'`` in
``price_snapshots``, so a GCP figure can never masquerade as an AWS bulk download
(or vice versa) when somebody audits a number six months later.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator
from decimal import Decimal, InvalidOperation
from typing import Any

from services.pricing.parser import build_term, to_decimal
from services.pricing.sync import allow_sync_or_async, ingest_terms

logger = logging.getLogger(__name__)


#: ``price_snapshots.source`` label for GCP-derived snapshots. Part of the
#: snapshot UNIQUE key, so an AWS re-sync can never overwrite a GCP one.
GCP_PRICE_SOURCE = "gcp_catalog"

#: Metering bases the resolver can scale into a monthly figure.
UNIT_HOURS = "Hours"
UNIT_REQUESTS = "Requests"
UNIT_GB_MONTH = "GB-Month"

#: Everything else: carried verbatim, and deliberately UNSCALABLE by the
#: resolver (see the module docstring - that is the fail-closed lever).
UNIT_UNSPECIFIED = "Quantity"

#: Machine-family prefixes recognised inside a SKU description. GCP names its
#: machine types ``<family>-<shape>[-<suffix>]`` (``n2-standard-4``,
#: ``e2-medium``, ``t2a-standard-16``); the description is the ONLY place the
#: catalogue puts them, so this heuristic is what turns "price me an n2-standard-4"
#: into a decisive attribute match instead of a family-level shrug.
_MACHINE_FAMILIES: tuple[str, ...] = (
    "e2",
    "e3",
    "n1",
    "n2",
    "n2d",
    "n4",
    "t2a",
    "t2d",
    "t2ultra",
    "c2",
    "c2d",
    "c3",
    "c3d",
    "m1",
    "m2",
    "m3",
    "z3",
    "h3",
    "x4",
)

_MACHINE_TOKEN_RE = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)+")


# ---------------------------------------------------------------------------
# Tiny coercions (pure)
# ---------------------------------------------------------------------------


def _text(value: Any) -> str | None:
    """Scalar -> stripped ``str`` or ``None`` (never the string ``"None"``)."""
    if value is None or isinstance(value, (dict, list, tuple)):
        return None
    text = str(value).strip()
    return text or None


def _money(value: Any) -> Decimal | None:
    """Published unit cost -> exact Decimal, or ``None`` (never a guess)."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        # Tolerate the cosmetic decorations vendors sprinkle over numbers.
        return to_decimal(text)


def _matches_service(sku_service: str | None, wanted: str | None) -> bool:
    """Does this SKU belong to the service the caller asked to price?

    Comparison ignores spacing/casing (``"Compute Engine"`` vs
    ``computeengine``) and accepts either direction of containment, because the
    catalogue spells services for HUMANS while our specs spell them for CODE.
    An unidentified SKU is kept: refusing it would discard real prices on a
    technicality, and the resolver still filters by ``service_code``.
    """
    if not wanted:
        return True
    if not sku_service:
        return True

    def squash(text: str) -> str:
        return re.sub(r"[^a-z0-9]", "", text.lower())

    left, right = squash(sku_service), squash(wanted)
    if not left or not right:
        return True
    return left == right or left.endswith(right) or right.endswith(left)


def _extract_machine_type(description: Any) -> str | None:
    """Best-effort machine type out of a SKU description (heuristic, documented)."""
    text = _text(description)
    if not text:
        return None
    for token in _MACHINE_TOKEN_RE.findall(text.lower()):
        family = token.split("-", 1)[0]
        if family in _MACHINE_FAMILIES:
            return token
    return None


# ---------------------------------------------------------------------------
# Walking a catalogue payload (tolerant: shapes drift between API versions)
# ---------------------------------------------------------------------------


def iter_gcp_skus(payload: Any) -> Iterator[dict[str, Any]]:
    """Yield every SKU object buried in a Cloud Billing catalogue payload.

    Accepted shapes (all observed in the wild, all tolerated):

    * ``{"resources": [{"skus": [...]}, ...]}`` - the documented list response;
    * ``{"skus": [...]}`` - the flattened variant;
    * a bare ``[...]`` list of SKU objects;
    * a SINGLE sku object.

    Non-dict/list junk is skipped with a warning rather than raised.
    """
    if isinstance(payload, (str, bytes, bytearray)):
        logger.warning("GCP catalogue payload arrived as raw bytes/text; ignoring")
        return
    if isinstance(payload, dict):
        if "skus" in payload:
            yield from _iterate_skus(payload.get("skus"))
            return
        resources = payload.get("resources")
        if isinstance(resources, list):
            for resource in resources:
                if isinstance(resource, dict):
                    yield from _iterate_skus(resource.get("skus"))
                else:
                    logger.warning(
                        "unexpected catalogue resource entry of type %s",
                        type(resource).__name__,
                    )
            return
        if "pricingInfo" in payload or "category" in payload:
            yield payload
            return
        logger.warning(
            "GCP catalogue payload has no recognisable SKU container (keys=%s)",
            sorted(payload)[:8],
        )
        return
    if isinstance(payload, list):
        yield from _iterate_skus(payload)


def _iterate_skus(container: Any) -> Iterator[dict[str, Any]]:
    if not isinstance(container, list):
        return
    for sku in container:
        if isinstance(sku, dict):
            yield sku
        else:
            logger.warning("skipping non-object GCP SKU entry %r", type(sku).__name__)


# ---------------------------------------------------------------------------
# One SKU -> one normalised term
# ---------------------------------------------------------------------------


def _pricing_infos(sku: dict[str, Any]) -> list[dict[str, Any]]:
    infos = sku.get("pricingInfo")
    if not isinstance(infos, list):
        # Some mirrors nest the expression directly on the SKU.
        direct = sku.get("pricingExpression")
        return [direct] if isinstance(direct, dict) else []
    return [info for info in infos if isinstance(info, dict)]


def _chosen_pricing_info(sku: dict[str, Any]) -> dict[str, Any] | None:
    """Newest-priced information block wins (catalogues accumulate history).

    Ordered by ``startTime`` descending; ties keep document order, so the answer
    is deterministic across processes.
    """
    infos = _pricing_infos(sku)
    if not infos:
        return None

    def started(info: dict[str, Any]) -> str:
        return _text(info.get("startTime")) or ""

    # max() keeps the FIRST of equal stamps, matching document order.
    return max(infos, key=started)


def _unit_cost(info: dict[str, Any]) -> tuple[Decimal | None, str | None]:
    """Extract ``(per_unit, currency)`` from one pricing-info block.

    Reads the MODERN shape first (``pricingExpression.tieredRates[].unitCost`` -
    the top tier is the marginal price, which is the honest one to publish) and
    falls back to the retired ``rate.amount`` / ``rate.nightlyAmount`` fields.
    Divides by ``displayQuantity`` so a "per 1000 units" quote becomes a per-unit
    price; an unpublishable quantity yields ``None`` (fail closed).
    """
    expression = info.get("pricingExpression")
    currency = _text(info.get("currencyCode")) or _text(
        (expression or {}).get("currencyCode") if isinstance(expression, dict) else None
    )

    if isinstance(expression, dict):
        tiers = expression.get("tieredRates")
        if isinstance(tiers, list) and tiers:
            top = tiers[-1] if isinstance(tiers[-1], dict) else {}
            costs = top.get("rates") if isinstance(top.get("rates"), list) else None
            raw = None
            if isinstance(costs, list) and costs and isinstance(costs[0], dict):
                raw = costs[0].get("units")
                currency = currency or _text(costs[0].get("currencyCode"))
            if raw is None:
                raw = top.get("unitCost")
            per_unit = _money(raw)
            if per_unit is not None:
                divisor = to_decimal(expression.get("displayQuantity"))
                if divisor is not None and divisor != 0:
                    per_unit = per_unit / divisor
                return per_unit, currency

    rate = info.get("rate")
    if isinstance(rate, dict):
        for key in ("amount", "regular", "nightlyAmount"):
            value = _money(rate.get(key))
            if value is not None:
                return value, currency or _text(rate.get("currencyCode"))
    return None, currency


def _classify_unit(info: dict[str, Any], sku: dict[str, Any]) -> str:
    """Collapse a GCP metering unit onto a basis the resolver can scale.

    Order matters: hours win (a per-hour compute rate must never be mistaken for
    storage), then requests, then GB-months. Anything unrecognized stays
    :data:`UNIT_UNSPECIFIED`, which the resolver REFUSES rather than multiply.
    """
    expression = info.get("pricingExpression")
    haystack_parts: list[str] = []
    if isinstance(expression, dict):
        for key in ("usageUnit", "usageUnitDescription", "baseUnit", "baseUnits"):
            value = expression.get(key)
            if isinstance(value, list):
                haystack_parts.extend(_text(item) or "" for item in value)
            else:
                haystack_parts.append(_text(value) or "")
    category = sku.get("category")
    if isinstance(category, dict):
        for key in ("resourceFamily", "usageType", "resourceGroup"):
            haystack_parts.append(_text(category.get(key)) or "")
    haystack = " ".join(haystack_parts).lower()

    if "hour" in haystack or "-hr" in haystack:
        return UNIT_HOURS
    if "request" in haystack or "operation" in haystack or "query" in haystack:
        return UNIT_REQUESTS
    if "gb" in haystack and (
        "month" in haystack or "storage" in haystack or "byte-month" in haystack
    ):
        return UNIT_GB_MONTH
    return UNIT_UNSPECIFIED


def normalise_gcp_sku(
    sku: Any,
    *,
    service_code: str | None = None,
    region: str | None = None,
) -> dict[str, Any] | None:
    """Fold ONE catalogue SKU into the house normalised term shape.

    Args:
        sku: One SKU object from the Cloud Billing catalogue.
        service_code: Service this snapshot describes; SKUs belonging to a
            DIFFERENT service are dropped (``None`` keeps everything).
        region: Region stamped onto the term when the SKU itself is global.

    Returns:
        A normalised term, or ``None`` when the SKU carries no usable rate - the
        honest outcome: an unpublished price is UNKNOWN, never zero.
    """
    if not isinstance(sku, dict):
        return None

    info = _chosen_pricing_info(sku)
    if info is None:
        logger.debug("GCP SKU %r carries no pricingInfo; skipping", sku.get("name"))
        return None

    per_unit, currency = _unit_cost(info)
    if per_unit is None:
        logger.debug(
            "GCP SKU %r has no readable unit cost; skipping (fail closed)",
            sku.get("name") or sku.get("id"),
        )
        return None

    raw_category = sku.get("category")
    category: dict[str, Any] = raw_category if isinstance(raw_category, dict) else {}
    display_name = _text(category.get("serviceDisplayName")) or _text(
        sku.get("serviceDisplayName")
    )
    if not _matches_service(display_name, service_code):
        return None

    description = _text(sku.get("description"))
    machine_type = _extract_machine_type(description)
    usage_type = _text(category.get("usageType")) or _text(sku.get("usageType"))

    regions = sku.get("serviceRegions")
    region_names = (
        [name for name in (_text(item) for item in regions) if name]
        if isinstance(regions, list)
        else []
    )
    term_region = region_names[0] if region_names else _text(region)

    attributes: dict[str, Any] = {}
    for key, value in (
        ("resourceGroup", _text(category.get("resourceGroup"))),
        ("resourceFamily", _text(category.get("resourceFamily"))),
        ("usageType", usage_type),
        ("serviceDisplayName", display_name),
        ("machineType", machine_type),
        # Alias into the attribute name the resolver scores DECISIVELY, so a
        # spec saying ``instance_type=n2-standard-4`` matches a GCP machine type.
        ("instanceType", machine_type),
        ("description", description),
    ):
        if value:
            attributes[key] = value

    return build_term(
        sku=_text(sku.get("name")) or _text(sku.get("id")),
        service_code=_text(service_code) or display_name,
        region=term_region,
        usage_type=usage_type,
        operation=None,
        attributes=attributes,
        unit=_classify_unit(info, sku),
        per_unit=per_unit,
        currency=currency or "USD",
        dimensions={"description": description} if description else {},
    )


def parse_gcp_catalog(
    payload: Any,
    *,
    service_code: str | None = None,
    region: str | None = None,
) -> list[dict[str, Any]]:
    """Normalise a Cloud Billing catalogue payload into price terms.

    Args:
        payload: A parsed list response (any of the shapes
            :func:`iter_gcp_skus` tolerates), or a JSON string/bytes blob.
        service_code: Restricts the snapshot to one GCP service.
        region: Region stamped onto global SKUs.

    Returns:
        Normalised terms (possibly ``[]``). NEVER raises.
    """
    document = payload
    if isinstance(document, (str, bytes, bytearray)):
        try:
            raw = bytes(document) if isinstance(document, bytearray) else document
            document = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as exc:
            logger.warning("GCP catalogue payload is not valid JSON (%s)", exc)
            return []

    terms: list[dict[str, Any]] = []
    for sku in iter_gcp_skus(document):
        term = normalise_gcp_sku(sku, service_code=service_code, region=region)
        if term is not None:
            terms.append(term)
    if not terms:
        logger.warning(
            "GCP catalogue yielded ZERO price terms (service=%r region=%r)",
            service_code,
            region,
        )
    return terms


# ---------------------------------------------------------------------------
# Write path
# ---------------------------------------------------------------------------


@allow_sync_or_async
async def ingest_gcp_skus(
    adapter: Any,
    skus: Any,
    service_code: str,
    region: str,
    *,
    effective_date: str | None = None,
    checksum: str | None = None,
) -> dict[str, Any]:
    """Persist GCP catalogue SKUs as one immutable ``price_snapshots`` row.

    Thin by design: the WRITER is :func:`services.pricing.sync.ingest_terms`
    (delete-then-refresh, chunked INSERT, summary shape all live there), so GCP
    inherits the immutability + provenance guarantees the AWS path already
    relies on. Only the translation and the ``source`` label are new here.

    Exposed to sync AND async callers via
    :func:`~services.pricing.sync.allow_sync_or_async` - remember to ``await``
    the result when calling from inside a running event loop.

    Args:
        adapter: DB adapter (``db_provider.adapter``) or ``None`` for a dry run
            that normalises + fingerprints but persists nothing.
        skus: Catalogue payload / iterable of SKU objects.
        service_code: GCP service this snapshot describes (e.g. ``ComputeEngine``).
        region: Region coordinate of the snapshot (part of its unique key).
        effective_date: Defaults to today (UTC).
        checksum: Overrides the sha256 computed over the serialised terms.

    Returns:
        The ``ingest_terms`` summary (``snapshot_id``, ``items``, ``checksum``,
        ``effective_date``, ``service_code``, ``region``, ``source``,
        ``persisted``).
    """
    terms = parse_gcp_catalog(skus, service_code=service_code, region=region)
    return await ingest_terms(
        adapter,
        terms,
        service_code,
        region,
        source=GCP_PRICE_SOURCE,
        effective_date=effective_date,
        checksum=checksum,
    )
