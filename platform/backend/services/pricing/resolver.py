# SPDX-License-Identifier: MPL-2.0
"""Deterministic, fail-closed price resolution over normalised terms (F3.1a).

THE CONTRACT
------------
``PriceResolver.lookup(spec)`` answers "what would this cost per month?" from a
set of previously-ingested price terms. Three properties are non-negotiable:

1. **FAIL CLOSED.** No matching term, unusable rate or unpriceable unit yields
   the unknown variant (this module's analogue of :meth:`PriceQuote.unknown`) -
   ``monthly_usd is None`` and
   ``price_status is PriceStatus.UNKNOWN_PRICE``. NEVER ``0.0``: a silent zero is
   indistinguishable from "free" and quietly defeats every budget gate downstream
   (see EVOLUTION-PLAN F3.2 and ``services/cloud_adapters/types.py``).
2. **DETERMINISTIC.** Identical inputs produce bit-identical outputs. Candidates
   are ranked by ``(-attribute-overlap score, adjusted monthly cost, sku)``: the
   BEST match wins, and among equally good matches the CHEAPEST does. The
   ordering is stable, so the answer reproduces across processes and restarts. Money is :class:`~decimal.Decimal` throughout, quantised HALF_UP
   to 4 decimal places.
3. **HONEST ABOUT CONFIDENCE.** Every quote states how much of the answer came
   from real list prices versus OUR assumptions:
   ``high``   - decisive attributes (instance type, volume type, usage type, ...)
                matched exactly and no usage quantity had to be guessed;
   ``medium`` - attributes matched but a usage quantity fell back to a DOCUMENTED
                DEFAULT assumption (see :data:`DEFAULT_ASSUMPTIONS`);
   ``low``    - fuzzy/family match, wildcard region, contradictory soft attribute
                or an unknown quote.

DOCUMENTED DEFAULT USAGE ASSUMPTIONS
------------------------------------
A price alone is not a bill; the missing half is usage. Those numbers belong to
the PROJECT (``cost_assumptions`` table, per-project overrides), but an estimate
must still render before anybody fills them in, so the module ships defaults::

    ec2_instances                 = 1        # neutral scale factor, not a guess
    lambda_gb_seconds_per_month   = 512_000_000   # ~1k GB of continuous exec
                                                  # (~1M short invocations/mo)
    lambda_requests_per_month     = 3_000_000
    s3_gb_months                  = 100      # ~100 GB held for a month
    s3_requests_per_month         = 1_000_000
    ebs_gb_months                 = 100      # ~100 GB gp3 attached
    data_transfer_out_gb          = 100      # internet egress

Using ANY of those defaults (except the neutral ``ec2_instances``) caps the
quote's confidence at ``medium`` and says so in the note. Callers pass real
figures via ``PriceResolver(assumptions={"s3_gb_months": 250})``.

HOURS_PER_MONTH = 730 follows the AWS convention (365*24/12), NOT the calendar
average 730.5/744 - matching the published bills is the whole point.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Sequence, Tuple

from services.cloud_adapters.types import PriceQuote, PriceStatus

logger = logging.getLogger(__name__)


#: AWS billing convention: 365 days x 24h / 12 months. Published invoices agree.
HOURS_PER_MONTH = 730

#: Money granularity used for every published figure.
MONEY_QUANTUM = Decimal("0.0001")

#: Neutral scaling factor: "how many of these resources am I planning?". Defaults
#: to 1 and deliberately does NOT downgrade confidence.
ASSUMPTION_INSTANCE_COUNT = "ec2_instances"

#: Assumptions that represent genuine usage guesses. Consuming a default here
#: caps confidence at ``medium``.
DEFAULT_ASSUMPTIONS: Dict[str, Decimal] = {
    ASSUMPTION_INSTANCE_COUNT: Decimal("1"),
    "lambda_gb_seconds_per_month": Decimal("512000000"),
    "lambda_requests_per_month": Decimal("3000000"),
    "s3_gb_months": Decimal("100"),
    "s3_requests_per_month": Decimal("1000000"),
    "ebs_gb_months": Decimal("100"),
    "data_transfer_out_gb": Decimal("100"),
}

#: Which caller-supplied quantity satisfies which pricing basis. Lets a spec say
#: ``{"storage_gb": 250}`` and have it satisfy an S3 GB-month basis, for example.
QUANTITY_SOURCES: Dict[str, str] = {
    "lambda_gb_seconds_per_month": "gb_seconds",
    "lambda_requests_per_month": "requests",
    "s3_requests_per_month": "requests",
    "requests_per_month": "requests",
    "s3_gb_months": "storage_gb_months",
    "ebs_gb_months": "storage_gb_months",
    "data_transfer_out_gb": "data_transfer_gb",
}

#: Confidence ladder, worst-last.
_CONFIDENCE_ORDER = ("low", "medium", "high")

#: Attributes that DECIDE whether two terms are the same product. A disagreement
#: on any of these disqualifies a candidate outright (no fuzzy shopping).
DECISIVE_ATTRIBUTES: Tuple[str, ...] = (
    "instancetype",
    "operatingsystem",
    "volumetype",
    "volumeapiname",
    "storagemedium",
    "usagetype",
    "operation",
    "productfamily",
    "transferredirection",
)

#: Attributes that only refine the choice. Disagreement lowers confidence but
#: does not disqualify (their encodings vary wildly: "8 GiB" vs 8192).
SOFT_ATTRIBUTES: Tuple[str, ...] = (
    "memory",
    "vcpu",
    "offeringclass",
    "storageclass",
    "gpu",
    "tenancy",
    "capacitystatus",
)

#: Friendly/spec-shorthand -> canonical AWS attribute key (all lower-case).
SPEC_ATTRIBUTE_ALIASES: Dict[str, str] = {
    "service": "_service",
    "service_code": "_service",
    "region": "_region",
    "instance_type": "instancetype",
    "instancetype": "instancetype",
    "instance": "instancetype",
    "volume_type": "volumetype",
    "volumetype": "volumetype",
    "volume_api_name": "volumeapiname",
    "storage_medium": "storagemedium",
    "storagemedium": "storagemedium",
    "storage_class": "storageclass",
    "storageclass": "storageclass",
    "usage_type": "usagetype",
    "usagetype": "usagetype",
    "operation": "operation",
    "product_family": "productfamily",
    "productfamily": "productfamily",
    "memory": "memory",
    "memory_mb": "memory",
    "memorymb": "memory",
    "vcpu": "vcpu",
    "vcpus": "vcpu",
    "cpu": "vcpu",
    "operating_system": "operatingsystem",
    "offering_class": "offeringclass",
    "gpu": "gpu",
    "tenancy": "tenancy",
    "transfer_direction": "transferredirection",
    "transferredirection": "transferredirection",
}

#: Shorthands operators/providers actually type, mapped to real bulk codes.
_SERVICE_CANONICAL: Dict[str, str] = {
    "ec2": "amazonec2",
    "amazonec2": "amazonec2",
    "s3": "amazons3",
    "amazons3": "amazons3",
    "lambda": "awslambda",
    "awslambda": "awslambda",
    "ebs": "amazonebs",
    "amazonebs": "amazonebs",
    "vpc": "amazonvpc",
    "amazonvpc": "amazonvpc",
    "rds": "amazonrds",
    "amazonrds": "amazonrds",
    "elasticache": "amazonelasticache",
    "ecs": "amazonecs",
    "eks": "amazoneks",
    "route53": "amazonroute53",
    "cloudfront": "amazoncloudfront",
    "dynamodb": "amazondynamodb",
}


def canonical_service_code(code: Optional[str]) -> Optional[str]:
    """Map provider shorthand (``ec2``) onto the real bulk spelling (``AmazonEC2``).

    Comparison-only helper: the canonical form is lower-case and never mutates
    stored data, so the original vendor spelling survives into the DB untouched.
    """
    if not code:
        return None
    key = str(code).strip().lower()
    return _SERVICE_CANONICAL.get(key, key)


def quantise_money(amount: Decimal) -> Decimal:
    """Round a Decimal amount to publishable money precision (HALF_UP, 4 dp)."""
    return Decimal(amount).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)


def _to_decimal(value: Any) -> Optional[Decimal]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    try:
        return Decimal(str(value).strip())
    except Exception:
        return None


def _norm_value(value: Any) -> str:
    """Canonical textual form of an attribute value for comparison."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _memory_gib(value: Any) -> Optional[float]:
    """Coerce a memory figure to GiB so ``8192`` compares equal to ``8 GiB``.

    Bare numbers are interpreted as GiB (Terraform ``memory``/operator habit and
    AWS marketing both speak GB); suffixed forms honour KiB/MiB/GiB/TiB.
    """
    number = _to_decimal(value)
    if number is None:
        text = _norm_value(value).lower().replace("gb", "gib").replace(" g b", " gib")
        digits = "".join(ch for ch in text if ch.isdigit() or ch == ".")
        if not digits:
            return None
        number = _to_decimal(digits)
        if number is None:
            return None
    text = _norm_value(value).lower()
    if "tib" in text:
        return float(number) * 1024.0
    if "mib" in text or "mb" in text:
        return float(number) / 1024.0
    if "kib" in text or "kb" in text:
        return float(number) / (1024.0 * 1024.0)
    return float(number)


def _values_agree(attribute: str, ours: Any, theirs: Any) -> bool:
    """Compare one attribute value, tolerating unit spellings for memory."""
    if attribute == "memory":
        left, right = _memory_gib(ours), _memory_gib(theirs)
        if left is not None and right is not None:
            return abs(left - right) <= max(0.01, right * 0.01)
    return _norm_value(ours).lower() == _norm_value(theirs).lower()


#: Markers identifying AUXILIARY METERS - charges for extra consumption sitting
#: on top of a resource (requests served, egress bytes, snapshots, ancillary
#: networking) rather than describing the resource itself. When a caller's spec
#: says nothing about them, they are ranked far BELOW the primary dimension so a
#: bare "price me an S3 bucket" question answers with STORAGE, not with the cost
#: of a hundred-thousandth of a GET request.
AUXILIARY_METER_MARKERS: Tuple[str, ...] = (
    "request",
    "datatransfer",
    "data transfer",
    "snapshot",
    "endpoint",
    "publicipv4",
    "natgateway",
    "monitoring",
)

#: Ranking weights. Large enough to reorder candidates, small enough to stay
#: legible in a debugger. Applied to the RANKING KEY ONLY - the published
#: ``monthly_usd`` is always the term's true cost.
RESERVATION_PENALTY = Decimal("1000000")
AUXILIARY_METER_PENALTY = Decimal("100000")
NON_DEFAULT_TIER_PENALTY = Decimal("1000")

#: Vendor DEFAULT tiers, preferred when the caller named no tier at all. Without
#: this, a bare "price me a bucket" would answer with the bargain-bin storage
#: class (Standard-IA) purely because it is the cheapest number in the table.
DEFAULT_TIER_PREFERENCES: Dict[str, str] = {
    "amazons3": "Standard",
    "amazonebs": "gp3",
}

#: Word-boundary matcher for request-flavoured usage types/operations.
_REQUEST_RE = re.compile(r"\brequest")


@dataclass
class ResolvedQuote(PriceQuote):
    """A :class:`PriceQuote` enriched with resolver-specific honesty fields.

    Extending the shared seam type means routers/Celery keep speaking
    ``PriceQuote`` while gaining ``confidence``. ``monthly_usd`` is a quantised
    :class:`~decimal.Decimal` (never a float) whenever the status is ``KNOWN``.
    """

    confidence: str = "low"

    def to_dict(self) -> Dict[str, Any]:
        """JSON-safe rendering: money as a fixed-precision STRING.

        Strings, not floats, because ``0.0104 * 730`` must survive the trip to a
        browser and back as ``"7.5920"`` rather than ``7.591999999999999``.
        """
        return {
            "monthly_usd": (
                str(quantise_money(self.monthly_usd))
                if self.monthly_usd is not None
                else None
            ),
            "price_status": (
                self.price_status.value
                if isinstance(self.price_status, PriceStatus)
                else self.price_status
            ),
            "confidence": self.confidence,
            "prices_as_of": self.prices_as_of,
            "service_code": self.service_code,
            "note": self.note,
        }


class PriceResolver:
    """Match a resource spec against normalised price terms and price it.

    Args:
        terms: Normalised terms (output of :mod:`services.pricing.parser` or
            :func:`services.pricing.seed.seed_terms`). Empty is legal - every
            lookup then fails closed.
        assumptions: Usage-profile overrides layered OVER
            :data:`DEFAULT_ASSUMPTIONS` (partial dicts are fine).
        prices_as_of: Stamp of the snapshot these terms came from, echoed onto
            every quote so consumers can display provenance.
    """

    def __init__(
        self,
        terms: Optional[Sequence[Dict[str, Any]]] = None,
        assumptions: Optional[Dict[str, Any]] = None,
        prices_as_of: Optional[str] = None,
    ) -> None:
        self.terms: List[Dict[str, Any]] = [
            t for t in (terms or []) if isinstance(t, dict)
        ]
        self.prices_as_of = prices_as_of
        self.assumptions: Dict[str, Decimal] = dict(DEFAULT_ASSUMPTIONS)
        #: Keys the CALLER actually supplied. Anything priced from a key absent
        #: here came from :data:`DEFAULT_ASSUMPTIONS` and therefore caps the
        #: quote at ``medium`` confidence - the distinction that stops a
        #: guesswork number masquerading as a researched one.
        self.explicit_assumptions: set = set((assumptions or {}).keys())
        for key, value in (assumptions or {}).items():
            coerced = _to_decimal(value)
            if coerced is None:
                logger.warning("ignoring non-numeric cost assumption %s=%r", key, value)
                continue
            self.assumptions[str(key)] = coerced

    # -- public surface -----------------------------------------------------

    def coverage(self) -> Dict[str, Any]:
        """Describe what this resolver can actually price (for UI badges/logs)."""
        services = sorted(
            {
                str(term.get("service_code"))
                for term in self.terms
                if term.get("service_code")
            }
        )
        return {"services": services, "term_count": len(self.terms)}

    def lookup(self, spec: Dict[str, Any]) -> ResolvedQuote:
        """Resolve one resource spec to a monthly USD quote (fail-closed).

        Args:
            spec: ``{"service": "AmazonEC2", "region": "us-east-1",
                     "instance_type": "t3.micro", ...}``. Recognised shorthands
                     are listed in :data:`SPEC_ATTRIBUTE_ALIASES`; anything else
                     under ``"attributes"`` is merged in verbatim.

        Returns:
            :class:`ResolvedQuote` with ``price_status=KNOWN`` and a quantised
            ``monthly_usd``, or the fail-closed unknown variant.
        """
        if not isinstance(spec, dict):
            return self._unknown(
                None, "spec is not a mapping; refusing to guess a price"
            )

        hints, quantities, explicit_qty = self._split_spec(spec)
        service = hints.pop("_service", None) or spec.get("service_code")
        region = hints.pop("_region", None) or spec.get("region") or "us-east-1"
        region = _norm_value(region)

        if not service:
            return self._unknown(
                None, "spec carries no 'service'; refusing to guess a price"
            )

        wanted_service = canonical_service_code(service)
        spec_text = " ".join(
            f"{key} {value}" for key, value in spec.items() if value is not None
        )
        candidates: List[Tuple[Any, ...]] = []
        for index, term in enumerate(self.terms):
            evaluated = self._evaluate(
                term,
                hints,
                wanted_service,
                region,
                quantities,
                explicit_qty,
                spec_text,
                index,
            )
            if evaluated is not None:
                candidates.append(evaluated)

        if not candidates:
            return self._unknown(
                service,
                f"FAIL-CLOSED: no price term for service={service!r} region={region!r} "
                f"among {len(self.terms)} loaded term(s)",
            )

        # Rank: strongest attribute overlap first, then cheapest, then sku and
        # finally load order so the winner is byte-stable across runs. Candidate
        # tuple: (-score, rank-adjusted cost, TRUE cost, confidence, note, sku,
        # term, unwanted meters, index).
        candidates.sort(
            key=lambda item: (item[0], item[1], _norm_value(item[5]), item[8])
        )
        _score, _rank_key, monthly, confidence, note, _sku, _term, _meters, _index = (
            candidates[0]
        )

        return ResolvedQuote(
            monthly_usd=monthly,
            price_status=PriceStatus.KNOWN,
            prices_as_of=self.prices_as_of,
            # Echo the VENDORS spelling of the service that actually priced this,
            # not whatever shorthand the caller typed.
            service_code=_term.get("service_code") or service,
            note=note,
            confidence=confidence,
        )

    # -- internals ----------------------------------------------------------

    def _unknown(self, service: Optional[str], note: str) -> ResolvedQuote:
        """The fail-closed exit ramp: no number, loudly labelled."""
        logger.debug("price lookup failed closed: %s", note)
        return ResolvedQuote(
            monthly_usd=None,
            price_status=PriceStatus.UNKNOWN_PRICE,
            prices_as_of=self.prices_as_of,
            service_code=service,
            note=note,
            confidence="low",
        )

    @staticmethod
    def _split_spec(
        spec: Dict[str, Any],
    ) -> Tuple[Dict[str, str], Dict[str, Decimal], Optional[Decimal]]:
        """Split a spec into attribute hints, quantity hints and an explicit qty."""
        hints: Dict[str, str] = {}
        quantities: Dict[str, Decimal] = {}

        raw_items: List[Tuple[str, Any]] = list(spec.items())
        nested = spec.get("attributes")
        if isinstance(nested, dict):
            raw_items.extend(nested.items())
        for key, value in raw_items:
            if value is None or isinstance(value, (dict, list)):
                continue
            canonical = SPEC_ATTRIBUTE_ALIASES.get(
                _norm_value(key).lower().replace("-", "_")
            )
            if canonical is None:
                # Unknown keys are kept under their own name: harmless, and lets
                # callers pass through exotic AWS attributes verbatim.
                hints[_norm_value(key).lower()] = _norm_value(value)
                continue
            if canonical in ("_service", "_region"):
                hints[canonical] = _norm_value(value)
                continue
            if canonical == "memory" and _norm_value(key).lower() in (
                "memory_mb",
                "memorymb",
            ):
                # Terraform/operators speak MiB here; AWS list prices speak GiB.
                mega_bytes = _to_decimal(value)
                hints[canonical] = (
                    str(mega_bytes / Decimal(1024))
                    if mega_bytes is not None
                    else _norm_value(value)
                )
                continue
            hints[canonical] = _norm_value(value)

        explicit_qty = None
        for key in ("quantity", "qty", "amount"):
            if spec.get(key) is not None:
                explicit_qty = _to_decimal(spec.get(key))
                break

        # Quantity shorthands are filed under the QUANTITY_SOURCES namespaces so
        # the resolver can tell WHICH pricing basis a caller answered.
        for key, value in spec.items():
            normalised_key = _norm_value(key).lower().replace("-", "_")
            coerced = _to_decimal(value)
            if coerced is None:
                continue
            if normalised_key in ("gb_seconds", "gbseconds", "gb_second", "gb_sec"):
                quantities["gb_seconds"] = coerced
            elif normalised_key in ("requests", "request_count", "invocations"):
                quantities["requests"] = coerced
            elif normalised_key in (
                "storage_gb",
                "volume_gb",
                "gb_months",
                "stored_gb",
            ):
                quantities["storage_gb_months"] = coerced
            elif normalised_key in ("transfer_gb", "data_transfer_gb", "egress_gb"):
                quantities["data_transfer_gb"] = coerced

        return hints, quantities, explicit_qty

    def _evaluate(
        self,
        term: Dict[str, Any],
        hints: Dict[str, str],
        wanted_service: Optional[str],
        region: str,
        quantities: Dict[str, Decimal],
        explicit_qty: Optional[Decimal],
        spec_text: str,
        index: int,
    ) -> Optional[Tuple[Any, ...]]:
        """Score one term; ``None`` means disqualified."""
        term_service = canonical_service_code(term.get("service_code"))
        if wanted_service and term_service != wanted_service:
            return None

        term_region = _norm_value(term.get("region")) if term.get("region") else ""
        region_exact = bool(term_region) and term_region.lower() == region.lower()
        if term_region and not region_exact:
            # A term scoped to another region tells us nothing about this one.
            return None

        attributes = term.get("attributes") or {}
        lowered = {_norm_value(k).lower(): v for k, v in attributes.items()}

        score = 0
        decisive_matches = 0
        soft_mismatch = False
        for key, ours in hints.items():
            if key not in DECISIVE_ATTRIBUTES and key not in SOFT_ATTRIBUTES:
                continue
            if key not in lowered:
                continue
            agrees = _values_agree(key, ours, lowered[key])
            if key in DECISIVE_ATTRIBUTES:
                if not agrees:
                    return None  # decisive contradiction -> not the same product
                score += 100
                decisive_matches += 1
            else:
                if agrees:
                    score += 10
                else:
                    score -= 5
                    soft_mismatch = True

        if region_exact:
            score += 50

        priced = self._price_term(term, quantities, explicit_qty)
        if priced is None:
            return None
        monthly, defaulted_assumption, note_parts = priced

        # Reservation-grade terms are far cheaper per hour but only make sense
        # when the caller asked for a commitment. Deprioritise them otherwise so
        # a bare "t3.micro" question never answers with a 1-year reserved rate.
        committed = bool(lowered.get("leasecontractlength")) or _norm_value(
            lowered.get("purchaseoption", "")
        ).lower() in ("all upfront", "partial upfront", "no upfront")
        asked_commitment = any(
            k in hints
            for k in ("offeringclass", "leasecontractlength", "purchaseoption")
        )
        penalty = (
            RESERVATION_PENALTY if (committed and not asked_commitment) else Decimal(0)
        )

        # Auxiliary meters only compete when the caller mentioned them somehow.
        term_text = " ".join(
            _norm_value(part)
            for part in (
                term.get("usage_type"),
                term.get("operation"),
                ((term.get("rate") or {}).get("dimensions") or {}).get("description"),
            )
            if part
        )
        unwanted_meters = auxiliary_meter_markers(term_text) - auxiliary_meter_markers(
            spec_text
        )
        if unwanted_meters:
            penalty += AUXILIARY_METER_PENALTY

        # Untiered question -> assume the vendor default tier, not the cheapest.
        asked_tier = any(k in hints for k in ("storageclass", "volumetype"))
        preferred_tier = DEFAULT_TIER_PREFERENCES.get(wanted_service or "")
        if preferred_tier and not asked_tier:
            declared_tier = lowered.get("storageclass") or lowered.get("volumetype")
            if (
                declared_tier
                and _norm_value(declared_tier).lower() != preferred_tier.lower()
            ):
                penalty += NON_DEFAULT_TIER_PENALTY

        confidence = "high"
        if decisive_matches == 0:
            confidence = "low"
        if not term_region:
            confidence = "low"  # wildcard-region term: family match only
        if soft_mismatch:
            confidence = "low"
        if defaulted_assumption:
            confidence = _worst(confidence, "medium")

        note = "; ".join(note_parts) if note_parts else None
        return (
            -score,  # rank: higher attribute overlap sorts first
            monthly + penalty,  # rank: cheapest first, penalties folded in
            monthly,  # the TRUE published figure
            confidence,
            note,
            term.get("sku"),
            term,
            unwanted_meters,
            index,
        )

    def _price_term(
        self,
        term: Dict[str, Any],
        quantities: Dict[str, Decimal],
        explicit_qty: Optional[Decimal] = None,
    ) -> Optional[Tuple[Decimal, bool, List[str]]]:
        """Turn one term's rate into a monthly Decimal.

        Returns ``(monthly_total, used_defaulted_assumption, notes)`` or ``None``
        when the rate cannot be priced honestly (fail closed).
        """
        rate = term.get("rate") or {}
        unit = _norm_value(rate.get("unit")) if rate.get("unit") else ""
        per_unit = _to_decimal(rate.get("per_unit"))
        if per_unit is None:
            return None

        basis, assumption_key = self._classify_basis(term, unit.lower())
        notes: List[str] = []
        defaulted = False

        if basis == "hours":
            quantity = Decimal(HOURS_PER_MONTH)
            count = self.assumptions.get(ASSUMPTION_INSTANCE_COUNT, Decimal(1))
            notes.append(
                f"{per_unit.normalize():f} USD/{unit} x {HOURS_PER_MONTH} h/mo "
                f"x {count.normalize():f} unit(s)"
            )
            total = per_unit * quantity * count
        elif basis == "quantity":
            if explicit_qty is not None:
                # The caller stated the usage outright: nothing is assumed.
                quantity, defaulted, label = (
                    explicit_qty,
                    False,
                    "caller-supplied quantity",
                )
            else:
                quantity, defaulted, label = self._resolve_quantity(
                    assumption_key, quantities, term
                )
            if quantity is None:
                return None
            notes.append(
                f"{per_unit.normalize():f} USD x {quantity.normalize():f} {label}"
            )
            total = per_unit * quantity
        else:
            # Unpriceable unit (e.g. a bare "Quantity" with no discernible
            # driver). Guessing a multiplier would manufacture a number; refuse.
            return None

        if total < 0:
            return None
        return (quantise_money(total), defaulted, notes)

    def _classify_basis(
        self, term: Dict[str, Any], unit_lower: str
    ) -> Tuple[str, Optional[str]]:
        """Decide HOW a rate scales: hourly, per assumed quantity, or unpriceable."""
        if unit_lower in ("hrs", "hr", "hour", "hours"):
            return ("hours", None)

        attributes = term.get("attributes") or {}
        haystack = " ".join(
            _norm_value(part).lower()
            for part in (
                term.get("usage_type"),
                term.get("operation"),
                ((term.get("rate") or {}).get("dimensions") or {}).get("description"),
                attributes.get("usagetype"),
                attributes.get("transferDirection"),
            )
            if part
        )
        service = canonical_service_code(term.get("service_code")) or ""

        if (
            "gb-second" in haystack
            or "gbsec" in haystack
            or unit_lower in ("gb-second", "gbsec")
        ):
            return ("quantity", "lambda_gb_seconds_per_month")
        if "datatransfer" in haystack or (
            "transfer" in haystack and "byte" in haystack
        ):
            return ("quantity", "data_transfer_out_gb")
        if _REQUEST_RE.search(haystack):
            if service == "amazons3":
                return ("quantity", "s3_requests_per_month")
            if service == "awslambda":
                return ("quantity", "lambda_requests_per_month")
            return ("quantity", "requests_per_month")
        if unit_lower in ("gb-month", "gbmonth") or (
            "gb" in haystack and ("month" in haystack or "storage" in haystack)
        ):
            if service == "amazonebs":
                return ("quantity", "ebs_gb_months")
            return ("quantity", "s3_gb_months")
        # Anything else (including a bare "Quantity" with no discernible driver)
        # is refused rather than multiplied by an invented number.
        return ("unknown", None)

    def _resolve_quantity(
        self,
        assumption_key: Optional[str],
        quantities: Dict[str, Decimal],
        term: Dict[str, Any],
    ) -> Tuple[Optional[Decimal], bool, str]:
        """Pick the usage quantity for a Quantity-basis rate.

        Priority: (1) a quantity the CALLER supplied in the spec, (2) a
        project/operator assumption, (3) the documented module default - which
        still prices, but flags the quote ``medium`` confidence. Returning
        ``None`` fails the lookup closed.

        Returns:
            ``(quantity, used_documented_default, human_label)``.
        """
        override_source = QUANTITY_SOURCES.get(assumption_key or "")
        if override_source:
            supplied = quantities.get(override_source)
            if supplied is not None:
                return (supplied, False, "caller-supplied quantity")

        if assumption_key and assumption_key in self.assumptions:
            # Present but never overridden => we are leaning on the documented
            # default, so the quote must admit it.
            defaulted = assumption_key not in self.explicit_assumptions
            label = f"{'defaulted ' if defaulted else ''}assumption {assumption_key}"
            return (self.assumptions[assumption_key], defaulted, label)

        logger.warning(
            "no quantity basis for term sku=%r; failing closed", term.get("sku")
        )
        return (None, True, "unusable quantity basis")


def auxiliary_meter_markers(text: str) -> frozenset:
    """Which auxiliary-meter markers appear in a blob of pricing prose."""
    lowered = (text or "").lower()
    return frozenset(m for m in AUXILIARY_METER_MARKERS if m in lowered)


def _worst(first: str, second: str) -> str:
    """Lowest-confidence wins (order: low < medium < high)."""
    try:
        return min(first, second, key=_CONFIDENCE_ORDER.index)
    except ValueError:
        return "low"
