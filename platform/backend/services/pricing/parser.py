# SPDX-License-Identifier: MPL-2.0
"""Normalising readers for AWS bulk price-list payloads (EVOLUTION-PLAN F3.1a).

WHY THIS MODULE EXISTS
----------------------
AWS ships prices as enormous, deeply nested, inconsistently shaped documents:
a several-hundred-megabyte JSON tree of ``products`` + ``terms`` (Offer /
Reserved / Exclusive grants), or a flattened CSV whose first dozen lines are
``#`` comments followed by a header row stuffed with embedded double quotes.
Every consumer that touches that shape directly ends up re-implementing the
same fragile walking code - and quietly inventing prices when a shape surprises
it.

Instead, both formats are folded HERE into one tiny normalised term contract::

    {
      "sku":          "SKUJZ4QW...",              # offer/term SKU
      "service_code": "AmazonEC2",                # real bulk spelling
      "usage_type":   "Timers",                   # or None
      "operation":    "Run",                      # or None
      "region":       "us-east-1",                # or None (wildcard)
      "attributes":   {"instanceType": "t3.micro", ...},
      "rate":         {"unit": "Hrs",
                       "per_unit": Decimal("0.0104"),
                       "currency": "USD",
                       "dimensions": {...}},
    }

Rules honoured throughout:

* PURE FUNCTIONS - input in, list out. No network, no filesystem, no clock.
  That is what makes the unit tests able to assert on exotic payloads in
  microseconds, and what lets an air-gapped install parse a bundle copied in
  from a connected machine.
* MONEY STAYS DECIMAL. ``per_unit`` is a :class:`~decimal.Decimal` built from
  the published digit string, never a float, so ``0.0104 * 730`` is exactly
  ``7.592`` and not ``7.591999999999999``. Convert with ``float()`` at the API
  edge only.
* NEVER RAISE. Unrecognised or malformed payloads yield ``[]`` plus a logged
  warning. A pricing reader that throws mid-import aborts a sync halfway
  through a snapshot; an empty result is visible, recoverable and fail-closed
  (the resolver then reports UNKNOWN rather than guessing).
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)


#: Rate units we understand well enough to price. Anything else is carried
#: through verbatim and left to the resolver (which fails closed on it).
UNIT_HOURS = "Hours"
UNIT_QUANTITY = "Quantity"
UNIT_GB_MONTH = "GB-Month"
UNIT_REQUESTS = "Requests"

#: Keys lifted out of a term's ``termAttributes`` block because they change the
#: price materially (reserved vs on-demand, 1-year commitment discount, ...).
TERM_ATTRIBUTE_KEYS: tuple[str, ...] = (
    "LeaseContractLength",
    "OfferingClass",
    "PurchaseOption",
    "Product Family",
    "Scope",
    "ReserveZoneId",
)

#: Attribute keys that DISCRIMINATE one price from another. Their combination is
#: hashed into ``price_terms.attribute_hash`` so the resolver can index-match
#: instead of scanning thousands of near-identical rows.
DISCRIMINATING_ATTRIBUTES: tuple[str, ...] = (
    "capacitystatus",
    "cluster",
    "gpu",
    "instanceType",
    "memory",
    "operatingSystem",
    "preInstalledSw",
    "productFamily",
    "storageClass",
    "storageMedium",
    "transferDirection",
    "usagetype",
    "vcpu",
    "volumeApiName",
    "volumeSize",
    "volumeType",
)


# ---------------------------------------------------------------------------
# Small coercion helpers (pure)
# ---------------------------------------------------------------------------


def to_decimal(value: Any) -> Optional[Decimal]:
    """Best-effort Decimal coercion for published price strings/numbers.

    Tolerates the cosmetic decorations AWS sprinkles over numbers (``$``,
    thousands separators, stray whitespace) and returns ``None`` for anything
    genuinely un-parseable rather than raising.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        # str() first: Decimal(float) would drag in binary floating-point noise.
        return Decimal(str(value))
    text = str(value).strip().replace("$", "").replace(",", "")
    if not text:
        return None
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def _clean_str(value: Any) -> Optional[str]:
    """Strip/normalise a scalar into ``str`` or ``None`` (never ``"None"``)."""
    if value is None:
        return None
    if isinstance(value, (dict, list, tuple)):
        return None
    text = str(value).strip()
    return text or None


def _normalise_header(cell: str) -> str:
    """Canonical form of a CSV header cell: ``Pricing:Currency`` -> ``pricing_currency``."""
    text = (cell or "").strip().lstrip("\ufeff").lower()
    for sep in (":", "-", "/", ".", "|"):
        text = text.replace(sep, "_")
    text = "".join(ch if ch.isalnum() else "_" for ch in text)
    while "__" in text:
        text = text.replace("__", "_")
    return text.strip("_")


#: Canonical CSV column -> normalised term field. Multiple spellings per field
#: because AWS has renamed columns across publications.
_CSV_COLUMN_ALIASES: Dict[str, tuple[str, ...]] = {
    "service_code": (
        "offer_code",
        "offercode",
        "service_code",
        "servicecode",
        "product_code",
    ),
    "sku": ("sku", "product_sku", "termsku", "term_sku", "group_description"),
    "product_family": ("product_family", "family"),
    "attributes": ("attributes", "attribute", "attrs"),
    "usage_type": ("usage_type", "usagetype"),
    "operation": ("operation",),
    "region": ("region", "location"),
    "description": ("description",),
    "begin_range": ("begin_range",),
    "end_range": ("end_range",),
    "lease_contract_length": ("lease_contract_length", "reservation_term"),
    "purchase_option": ("purchase_option",),
    "offering_class": ("offering_class",),
    "currency": ("pricing_currency", "currency"),
    "unit": ("unit",),
    "per_unit": ("per_unit", "perunit", "price_per_unit"),
    "max_amount_effect": ("max_amount_effect",),
    "min_amount_effect": ("min_amount_effect",),
}

_ALIAS_LOOKUP: Dict[str, str] = {
    alias: field for field, aliases in _CSV_COLUMN_ALIASES.items() for alias in aliases
}


def parse_attribute_blob(blob: Any) -> Dict[str, str]:
    """Parse an AWS bulk CSV ``Attributes`` cell into a dict.

    The published shape is ``key:value;key:value`` (colons inside values are
    rare but tolerated by splitting on the FIRST colon only). Comma- or
    semicolon-separated variants seen in third-party mirrors are accepted too.
    """
    text = _clean_str(blob)
    if not text:
        return {}
    out: Dict[str, str] = {}
    for chunk in text.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        separator = ":" if ":" in chunk else ("=" if "=" in chunk else None)
        if separator is None:
            continue
        key, _, value = chunk.partition(separator)
        key = key.strip()
        if not key:
            continue
        out[key] = value.strip()
    return out


def compute_attribute_hash(term: Dict[str, Any]) -> str:
    """Stable sha256 over the discriminating attributes of one normalised term.

    Deterministic across processes (sorted keys, compact separators, no reliance
    on dict insertion order) so the same logical rate always hashes identically
    and the DB index is meaningful.
    """
    attributes = term.get("attributes") or {}
    picked = {k: v for k, v in attributes.items() if k.lower() in _DISCRIMINATING_LOWER}
    payload = json.dumps(picked, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


#: Lower-cased membership set for the fast lookup above (AWS mixes cases).
_DISCRIMINATING_LOWER = frozenset(k.lower() for k in DISCRIMINATING_ATTRIBUTES)


# ---------------------------------------------------------------------------
# JSON (products + terms) reader
# ---------------------------------------------------------------------------


def build_term(
    *,
    sku: Optional[str],
    service_code: Optional[str],
    region: Optional[str],
    usage_type: Optional[str],
    operation: Optional[str],
    attributes: Dict[str, Any],
    unit: Optional[str],
    per_unit: Optional[Decimal],
    currency: Optional[str],
    dimensions: Dict[str, Any],
) -> Dict[str, Any]:
    """Assemble ONE normalised term - the single funnel keeping the shape honest.

    Shared by both readers and by :mod:`services.pricing.seed`, so a hand-authored
    seed row is structurally identical to a freshly downloaded one.
    """
    return {
        "sku": sku,
        "service_code": service_code,
        "usage_type": usage_type,
        "operation": operation,
        "region": region,
        "attributes": attributes,
        "rate": {
            "unit": unit,
            "per_unit": per_unit,
            "currency": currency,
            "dimensions": dimensions,
        },
    }


def _extract_product_attributes(product: Any) -> Dict[str, Any]:
    if not isinstance(product, dict):
        return {}
    attributes = product.get("attributes")
    return dict(attributes) if isinstance(attributes, dict) else {}


def _iter_term_entries(
    group_body: Any,
) -> Iterable[tuple[Optional[str], Dict[str, Any]]]:
    """Yield ``(fallback_sku, term_dict)`` for one terms-group body.

    Handles the documented ``{"<TermSku>": {...}}`` mapping and the flattened
    list shape some export tools emit.
    """
    if isinstance(group_body, dict):
        for term_sku, term in group_body.items():
            if isinstance(term, dict):
                yield _clean_str(term_sku), term
    elif isinstance(group_body, list):
        for position, term in enumerate(group_body):
            if isinstance(term, dict):
                yield str(position), term


def parse_bulk_json(payload: Any) -> List[Dict[str, Any]]:
    """Normalise an AWS bulk JSON offer document.

    Args:
        payload: Parsed document (dict) or a JSON string/bytes blob. Both the
            ``products`` + ``terms`` shape and degenerate variants (missing
            products, list-shaped terms, bare rate dictionaries) are probed.

    Returns:
        Normalised terms (possibly ``[]``). Never raises: an unrecognisable
        document logs a warning and yields ``[]`` so callers can treat "no
        prices" as a legitimate, visible outcome.
    """
    document = payload
    if isinstance(document, (str, bytes, bytearray)):
        try:
            document = json.loads(
                bytes(document) if isinstance(document, bytearray) else document
            )
        except (ValueError, UnicodeDecodeError) as exc:
            logger.warning(
                "bulk JSON payload is not valid JSON (%s); yielding no terms", exc
            )
            return []

    if not isinstance(document, dict):
        logger.warning(
            "bulk JSON payload has unsupported top-level type %s; yielding no terms",
            type(document).__name__,
        )
        return []

    products_raw = document.get("products")
    terms_raw = document.get("terms")
    products = products_raw if isinstance(products_raw, dict) else {}
    if not isinstance(terms_raw, dict) and not isinstance(terms_raw, list):
        logger.warning(
            "bulk JSON payload has neither a 'terms' mapping nor a 'terms' list "
            "(keys=%s); yielding no terms",
            sorted(document.keys())[:8],
        )
        return []

    # The offer document knows its own service code; products generally do not.
    metadata = document.get("metadata")
    metadata = metadata if isinstance(metadata, dict) else {}
    offer_service = _clean_str(
        document.get("offerCode")
        or document.get("OfferCode")
        or metadata.get("serviceName")
    )

    terms: List[Dict[str, Any]] = []
    skipped_no_service = 0
    groups = (
        terms_raw.items() if isinstance(terms_raw, dict) else (("Offer", terms_raw),)
    )

    for group_name, group_body in groups:
        for fallback_sku, term in _iter_term_entries(group_body):
            skus = term.get("skus") if isinstance(term.get("skus"), list) else []
            term_skus = [_clean_str(s) for s in skus if _clean_str(s)] or [fallback_sku]

            term_attributes = term.get("termAttributes")
            term_attributes = (
                term_attributes if isinstance(term_attributes, dict) else {}
            )

            dimensions_block = term.get("priceDimensions")
            if not isinstance(dimensions_block, dict):
                dimensions_block = (
                    term.get("priceList")
                    if isinstance(term.get("priceList"), dict)
                    else {}
                )
            if not dimensions_block:
                # Degenerate single-rate term: rate sits directly on the term.
                dimensions_block = {"inline": term}

            for dim_sku, dimension in dimensions_block.items():
                dimension = dimension if isinstance(dimension, dict) else {}
                primary_sku = term_skus[0] if term_skus else None
                product = products.get(primary_sku) if primary_sku else None
                attributes = _extract_product_attributes(product)

                for key in TERM_ATTRIBUTE_KEYS:
                    if key in term_attributes:
                        attributes.setdefault(key, term_attributes[key])
                if _clean_str(group_name):
                    attributes.setdefault("termType", _clean_str(group_name))

                price_per_unit = dimension.get("pricePerUnit")
                if not isinstance(price_per_unit, dict):
                    price_per_unit = {}
                currency = _clean_str(next(iter(price_per_unit), None)) or "USD"
                per_unit = to_decimal(price_per_unit.get(currency))
                if per_unit is None:
                    per_unit = to_decimal(next(iter(price_per_unit.values()), None))

                service_code = (
                    _clean_str(attributes.get("serviceCode"))
                    or _clean_str(attributes.get("serviceName"))
                    or offer_service
                )
                region = _clean_str(
                    attributes.get("region") or attributes.get("location")
                )
                usage_type = _clean_str(
                    dimension.get("usagetype")
                    or dimension.get("usageType")
                    or attributes.get("usagetype")
                    or term_attributes.get("UsageType")
                )
                operation = _clean_str(
                    dimension.get("operation") or attributes.get("operation")
                )

                if not service_code:
                    skipped_no_service += 1
                    continue

                for sku in term_skus:
                    attributes_copy = dict(attributes)
                    attributes_copy.setdefault("_source", "aws_bulk")
                    terms.append(
                        build_term(
                            sku=_clean_str(dim_sku) or sku,
                            service_code=service_code,
                            region=region,
                            usage_type=usage_type,
                            operation=operation,
                            attributes=attributes_copy,
                            unit=_clean_str(dimension.get("unit")),
                            per_unit=per_unit,
                            currency=currency,
                            dimensions={
                                "begin_range": _clean_str(dimension.get("beginRange")),
                                "end_range": _clean_str(dimension.get("endRange")),
                                "description": _clean_str(dimension.get("description")),
                                "applies_to": (
                                    dimension.get("appliesTo")
                                    if isinstance(dimension.get("appliesTo"), list)
                                    else []
                                ),
                            },
                        )
                    )

    if skipped_no_service:
        logger.warning(
            "dropped %d bulk JSON term(s) with no resolvable service code",
            skipped_no_service,
        )
    if not terms:
        logger.warning("bulk JSON payload yielded zero normalised terms")
    return terms


# ---------------------------------------------------------------------------
# CSV reader
# ---------------------------------------------------------------------------


def _strip_comment_lines(text: str) -> str:
    """Drop the ``#``-prefixed publication banner AWS prepends to CSV offers."""
    kept: List[str] = []
    for line in text.splitlines():
        stripped = line.lstrip("\ufeff").lstrip()
        if stripped.startswith("#"):
            continue
        kept.append(line)
    return "\n".join(kept)


def parse_bulk_csv(
    text: Any,
    service_code: Optional[str] = None,
    region: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Normalise an AWS bulk CSV offer file.

    The file opens with ``#`` comment lines, then a header row whose cells carry
    embedded double quotes, then data rows with quoted commas. Stripping the
    banners and handing the remainder to :mod:`csv` handles all three quirks.

    Args:
        text: Raw CSV text (or bytes).
        service_code: Fallback service code for publications whose CSV has no
            offer-code column (the code is implied by the URL that fetched it).
        region: Fallback region for the same reason.

    Returns:
        Normalised terms in the SAME shape as :func:`parse_bulk_json`, or ``[]``
        for unreadable input. Never raises.
    """
    if isinstance(text, (bytes, bytearray)):
        try:
            text = bytes(text).decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            logger.warning("bulk CSV payload is not decodable UTF-8 (%s)", exc)
            return []
    if not isinstance(text, str) or not text.strip():
        logger.warning("bulk CSV payload is empty or not text; yielding no terms")
        return []

    body = _strip_comment_lines(text)
    if not body.strip():
        logger.warning(
            "bulk CSV payload contained only comment lines; yielding no terms"
        )
        return []

    try:
        rows = list(csv.reader(io.StringIO(body)))
    except csv.Error as exc:
        logger.warning(
            "bulk CSV payload could not be parsed (%s); yielding no terms", exc
        )
        return []

    rows = [row for row in rows if any((cell or "").strip() for cell in row)]
    if len(rows) < 2:
        logger.warning("bulk CSV payload has no header+data rows; yielding no terms")
        return []

    header = [_ALIAS_LOOKUP.get(_normalise_header(cell)) for cell in rows[0]]
    if not any(field for field in header):
        logger.warning("bulk CSV header recognised no known columns; yielding no terms")
        return []

    terms: List[Dict[str, Any]] = []
    for offset, row in enumerate(rows[1:], start=2):
        try:
            cells: Dict[str, str] = {}
            for field, cell in zip(header, row):
                if field and field not in cells:
                    cells[field] = (cell or "").strip()

            attributes = parse_attribute_blob(cells.get("attributes"))
            resolved_service = (
                _clean_str(cells.get("service_code"))
                or _clean_str(attributes.get("serviceCode"))
                or service_code
            )
            if not resolved_service:
                continue

            resolved_region = _clean_str(cells.get("region")) or region
            per_unit = to_decimal(cells.get("per_unit"))
            unit = _clean_str(cells.get("unit"))
            currency = _clean_str(cells.get("currency")) or "USD"

            for key, field in (
                ("leaseContractLength", "lease_contract_length"),
                ("purchaseOption", "purchase_option"),
                ("offeringClass", "offering_class"),
            ):
                value = _clean_str(cells.get(field))
                if value:
                    attributes.setdefault(key, value)

            product_family = _clean_str(cells.get("product_family"))
            if product_family:
                attributes.setdefault("productFamily", product_family)

            attributes.setdefault("_source", "aws_bulk")

            dimensions = {
                "begin_range": _clean_str(cells.get("begin_range")),
                "end_range": _clean_str(cells.get("end_range")),
                "description": _clean_str(cells.get("description")),
                "max_amount_effect": to_decimal(cells.get("max_amount_effect")),
                "min_amount_effect": to_decimal(cells.get("min_amount_effect")),
                "applies_to": [],
            }

            terms.append(
                build_term(
                    sku=_clean_str(cells.get("sku")),
                    service_code=resolved_service,
                    region=resolved_region,
                    usage_type=_clean_str(cells.get("usage_type"))
                    or _clean_str(attributes.get("usagetype")),
                    operation=_clean_str(cells.get("operation")),
                    attributes=attributes,
                    unit=unit,
                    per_unit=per_unit,
                    currency=currency,
                    dimensions=dimensions,
                )
            )
        except Exception as exc:  # pragma: no cover - defensive, one bad row
            # A single malformed row must not abort a multi-million-row file.
            logger.warning("skipping malformed bulk CSV row %d (%s)", offset, exc)
            continue

    if not terms:
        logger.warning("bulk CSV payload yielded zero normalised terms")
    return terms
