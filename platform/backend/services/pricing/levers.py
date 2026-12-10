# SPDX-License-Identifier: MPL-2.0
"""Cost-saving LEVERS: concrete, numbered knobs a reviewer can turn (F3.4).

WHAT A LEVER IS
---------------
A lever is not a discount promise. It is one sentence a human can act on, backed
by two numbers taken from a PRICE SNAPSHOT and the rendered artefacts the
Architect produced::

    {
      "id": "graviton-arm",
      "title": "Move EC2 to ARM (Graviton)",
      "estimated_savings_usd_monthly": 11.68,
      "basis": "t3.medium $0.0416/hr vs t4g.medium $0.0336/hr -> -$11.68/mo at 2 instances ...",
      "confidence": "high",
    }

DOCTRINE
--------
* DETERMINISTIC AND PURE. Every function here takes rendered files, parameters,
  optional quotes and an optional rate table, and returns a list. Nothing is
  fetched, nothing is mutated, nothing depends on wall-clock time.
* NEVER GUESSED. When a rate is missing the lever either stays silent (returns
  ``[]``) or publishes an ADVISORY with ``estimated_savings_usd_monthly=None``.
  An unmeasured saving is reported as unmeasured - the same fail-closed stance
  :mod:`services.pricing.resolver` takes on unknown prices.
* BASIS CITES NUMBERS. A basis without figures is marketing. Every basis names
  the two rates it compared, the hour/year multiplier (730 h/mo, the AWS billing
  convention) and the instance count it multiplied by.
* PROVENANCE IS DISCLOSED. Rates resolved from the bundled snapshot are labelled
  as such; the handful of Graviton counterparts the bundled catalogue does not
  carry come from a clearly-marked REFERENCE tier and say so in the basis.

WHY SOME RATES LIVE HERE AND NOT IN THE SEED
--------------------------------------------
:func:`build_rate_table` prefers the real pricing package
(:mod:`services.pricing.seed` terms through :class:`PriceResolver`). Two things
the seed deliberately omits are nonetheless required to compute lever deltas:

1. Graviton counterparts (``t4g.*``/``m7g.*``/``c7g.*``/``r7g.*``). Shipping them
   inside the seed would quietly upgrade the seed's apparent coverage; keeping
   them in a REFERENCE tier here means the basis can disclose their weaker
   standing, and a real ``aws_bulk`` snapshot transparently replaces them.
2. Total absence of the pricing package (air-gapped trimmed installs). The
   FALLBACK table below repeats the seed's approximations verbatim so levers
   still render instead of vanishing, and :func:`rate_table_report` reports the
   degradation loudly rather than letting it pass as measured data.
"""

from __future__ import annotations

import functools
import logging
import re
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Contract vocabulary
# ---------------------------------------------------------------------------

#: AWS billing convention (365*24/12). Matches services.pricing.resolver.
HOURS_PER_MONTH: float = 730.0

#: Region consulted when neither params nor the artefacts say otherwise.
DEFAULT_REGION: str = "us-east-1"

#: Ceiling on how many levers one option advertises. Six is already a shopping
#: list; more is noise dressed as diligence.
MAX_LEVERS: int = 6

#: Conservative endpoint count assumed when replacing one NAT gateway. Swapping
#: a NAT gateway usually needs BOTH an S3 gateway endpoint (free) and interface
#: endpoints for the APIs the VPC actually calls; assuming two charges is the
#: pessimistic end, which is the honest direction for a saving claim.
ASSUMED_INTERFACE_ENDPOINTS: int = 2

#: Mirrors ``PriceResolver.DEFAULT_ASSUMPTIONS["s3_gb_months"]`` so a lever's
#: dollar figure and an estimate's dollar figure rest on the same assumption.
ASSUMED_S3_GB_MONTHS: float = 100.0

#: Lever identifiers. Stable strings: they are persisted and diffed.
LEVER_GRAVITON: str = "graviton-arm"
LEVER_SPOT: str = "spot-advisory"
LEVER_NAT_GATEWAY: str = "nat-gateway-endpoints"
LEVER_STORAGE_CLASS: str = "storage-class-lifecycle"
LEVER_RIGHTSIZE: str = "rightsizing-dev"

LEVER_IDS: Tuple[str, ...] = (
    LEVER_GRAVITON,
    LEVER_SPOT,
    LEVER_NAT_GATEWAY,
    LEVER_STORAGE_CLASS,
    LEVER_RIGHTSIZE,
)

#: Rate-table provenance labels.
SOURCE_SNAPSHOT: str = "pricing-snapshot"
SOURCE_FALLBACK: str = "fallback-table"
SOURCE_REFERENCE: str = "lever-reference-table"

#: Reported by :func:`rate_table_report` when the pricing package is unusable.
PRICING_ABSENT_NOTE: str = (
    "services.pricing is unavailable; lever rates come from the built-in "
    "approximation table and must not be quoted as list prices"
)

#: Money maths: (service, region, attribute key) -> USD per MONTH.
RateTable = Dict[Tuple[str, str, str], float]

#: Either a mapping, or a callable ``(service, region, attr_key) -> float|None``.
RateSource = Any

# ---------------------------------------------------------------------------
# Instance taxonomy (explicit tables, no cleverness)
# ---------------------------------------------------------------------------

#: x86 generation -> its Arm/Graviton successor of the same generation band.
X86_TO_GRAVITON: Dict[str, str] = {
    "t3": "t4g",
    "m5": "m7g",
    "c5": "c7g",
    "r5": "r7g",
}

#: Size ladder, smallest first. Index order IS the ordering used for
#: right-sizing suggestions.
SIZE_LADDER: Tuple[str, ...] = (
    "nano",
    "micro",
    "small",
    "medium",
    "large",
    "xlarge",
    "2xlarge",
    "4xlarge",
)

#: ``family.size`` shapes we recognise as EC2 instance types.
INSTANCE_TYPE_RE = re.compile(r"^(?P<family>[a-z][a-z0-9\-]{1,12})\.(?P<size>[a-z0-9]{2,12})$")

#: Rendered-file evidence that a stack buys EC2-shaped compute. RESOURCE TYPES
#: ONLY, on purpose: the bare word ``autoscaling`` also occurs inside ECS
#: application-auto-scaling targets, which buy no EC2 instances whatsoever, and
#: telling a Fargate reviewer to buy Spot EC2 would be plain wrong.
COMPUTE_MARKERS: Tuple[str, ...] = (
    "aws_instance",
    "aws_launch_template",
    "aws_autoscaling_group",
)

#: Autoscaling flavour of the same evidence (an ASG is the classic Spot buyer).
AUTOSCALING_MARKERS: Tuple[str, ...] = (
    "aws_autoscaling_group",
    "aws_autoscaling_policy",
    "aws_autoscaling_attachment",
    "aws_launch_template",
)

NAT_MARKER: str = "aws_nat_gateway"
S3_BUCKET_MARKER: str = "aws_s3_bucket"

_NON_PROD_LANGUAGES = ("dev", "development", "staging", "stage", "test", "qa", "sandbox")

# ---------------------------------------------------------------------------
# FALLBACK rate table (ONLY used when services.pricing cannot be imported)
# ---------------------------------------------------------------------------
# !!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!
# !! APPROXIMATE PUBLIC LIST PRICES, us-east-1, MIRRORED FROM             !!
# !! services.pricing.seed so a trimmed install still renders levers.     !!
# !! NOT A BILLING SOURCE OF TRUTH - rate_table_report() says so.         !!
# !!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!!──────────────────────!!!
#
# Shape: (service, region, attribute key, per-unit USD, unit). Units are scaled
# exactly as the pricing resolver scales them: ``Hrs`` x 730 h/mo, ``GB-Month``
# x the documented 100 GB-month assumption.
FALLBACK_RATE_ROWS: Tuple[Tuple[str, str, str, float, str], ...] = (
    ("AmazonEC2", DEFAULT_REGION, "instance_type:t3.nano", 0.0042, "Hrs"),
    ("AmazonEC2", DEFAULT_REGION, "instance_type:t3.micro", 0.0104, "Hrs"),
    ("AmazonEC2", DEFAULT_REGION, "instance_type:t3.small", 0.0208, "Hrs"),
    ("AmazonEC2", DEFAULT_REGION, "instance_type:t3.medium", 0.0416, "Hrs"),
    ("AmazonEC2", DEFAULT_REGION, "instance_type:t3.large", 0.0832, "Hrs"),
    ("AmazonEC2", DEFAULT_REGION, "instance_type:m5.large", 0.096, "Hrs"),
    ("AmazonEC2", DEFAULT_REGION, "instance_type:m5.xlarge", 0.192, "Hrs"),
    ("AmazonEC2", DEFAULT_REGION, "instance_type:m5.2xlarge", 0.384, "Hrs"),
    ("AmazonEC2", DEFAULT_REGION, "instance_type:c5.large", 0.085, "Hrs"),
    ("AmazonEC2", DEFAULT_REGION, "instance_type:c5.xlarge", 0.17, "Hrs"),
    ("AmazonEC2", DEFAULT_REGION, "instance_type:r5.large", 0.126, "Hrs"),
    ("AmazonVPC", DEFAULT_REGION, "usage_type:NatGateway:Hrs", 0.045, "Hrs"),
    ("AmazonVPC", DEFAULT_REGION, "usage_type:InterfaceEndpoint:Hrs", 0.01, "Hrs"),
    ("AmazonVPC", DEFAULT_REGION, "usage_type:PublicIPv4:Hrs", 0.005, "Hrs"),
    ("AmazonS3", DEFAULT_REGION, "storage_class:Standard", 0.023, "GB-Month"),
    ("AmazonS3", DEFAULT_REGION, "storage_class:Standard_IA", 0.0125, "GB-Month"),
    ("AmazonEBS", DEFAULT_REGION, "volume_type:gp3", 0.08, "GB-Month"),
    ("AmazonEBS", DEFAULT_REGION, "volume_type:gp2", 0.10, "GB-Month"),
)

# Reference tier: Graviton counterparts the bundled seed does not carry. These
# are approximate published on-demand Linux/UNIX us-east-1 hourly prices kept
# HERE (not in the seed) so the lever basis can disclose their weaker standing,
# and so an ingested ``aws_bulk`` snapshot always outranks them.
REFERENCE_RATE_ROWS: Tuple[Tuple[str, str, str, float, str], ...] = (
    ("AmazonEC2", DEFAULT_REGION, "instance_type:t4g.nano", 0.0042, "Hrs"),
    ("AmazonEC2", DEFAULT_REGION, "instance_type:t4g.micro", 0.0084, "Hrs"),
    ("AmazonEC2", DEFAULT_REGION, "instance_type:t4g.small", 0.0168, "Hrs"),
    ("AmazonEC2", DEFAULT_REGION, "instance_type:t4g.medium", 0.0336, "Hrs"),
    ("AmazonEC2", DEFAULT_REGION, "instance_type:t4g.large", 0.0672, "Hrs"),
    ("AmazonEC2", DEFAULT_REGION, "instance_type:t4g.xlarge", 0.1344, "Hrs"),
    ("AmazonEC2", DEFAULT_REGION, "instance_type:m7g.large", 0.0816, "Hrs"),
    ("AmazonEC2", DEFAULT_REGION, "instance_type:m7g.xlarge", 0.1632, "Hrs"),
    ("AmazonEC2", DEFAULT_REGION, "instance_type:m7g.2xlarge", 0.3264, "Hrs"),
    ("AmazonEC2", DEFAULT_REGION, "instance_type:c7g.large", 0.0725, "Hrs"),
    ("AmazonEC2", DEFAULT_REGION, "instance_type:c7g.xlarge", 0.145, "Hrs"),
    ("AmazonEC2", DEFAULT_REGION, "instance_type:r7g.large", 0.0952, "Hrs"),
)


# ---------------------------------------------------------------------------
# Small formatting helpers (every basis is a sentence with numbers in it)
# ---------------------------------------------------------------------------


def _money(amount: Optional[float]) -> Optional[str]:
    """Render money for prose: ``-$11.68``. ``None`` stays ``None``."""
    if amount is None:
        return None
    sign = "-" if amount < 0 else ""
    return f"{sign}${abs(float(amount)):,.2f}"


def _hourly(monthly: float) -> str:
    """Inverse of the 730-hour convention, for a readable ``$0.0416/hr``."""
    return f"${float(monthly) / HOURS_PER_MONTH:.4f}/hr"


def _delta_phrase(delta: Optional[float]) -> str:
    """Render a monthly DELTA the way the spec illustrates it: ``-$11.68``.

    A saving is drawn as a NEGATIVE movement in spend (``->$11.68 less``); a
    lever that would cost more is drawn with a leading ``+`` so nobody reads an
    anti-optimisation as a discount.
    """
    if delta is None:
        return "unquantified"
    value = float(delta)
    if value >= 0:
        return f"-${value:,.2f}"
    return f"+${abs(value):,.2f}"


def _hourly_number(monthly: float) -> str:
    """Just the number: ``0.0416``. For bases that already carry a ``$``."""
    return f"{float(monthly) / HOURS_PER_MONTH:.4f}"


def _rounded(amount: Optional[float], places: int = 2) -> Optional[float]:
    if amount is None:
        return None
    return round(float(amount), places)


# ---------------------------------------------------------------------------
# Rate table construction
# ---------------------------------------------------------------------------


def _scale(per_unit: float, unit: str) -> Optional[float]:
    """Convert one published per-unit price into the monthly figure we store."""
    try:
        value = float(per_unit)
    except (TypeError, ValueError):
        return None
    if unit == "Hrs":
        return value * HOURS_PER_MONTH
    if unit == "GB-Month":
        return value * ASSUMED_S3_GB_MONTHS
    return None


def _rows_to_rates(rows: Iterable[Tuple[str, str, str, float, str]]) -> Dict[Tuple[str, str, str], float]:
    rates: Dict[Tuple[str, str, str], float] = {}
    for service, region, attr_key, per_unit, unit in rows:
        monthly = _scale(per_unit, unit)
        if monthly is None:
            continue
        rates[(service, region, attr_key)] = round(monthly, 4)
    return rates


def _attr_key(attributes: Mapping[str, Any], usage_type: Optional[str]) -> Optional[str]:
    """One canonical attribute key per priced term, in decreasing specificity."""

    def cleaned(value: Any) -> Optional[str]:
        text = str(value or "").strip()
        return text or None

    for attribute, prefix in (
        ("instanceType", "instance_type:"),
        ("instance_type", "instance_type:"),
        ("storageClass", "storage_class:"),
        ("volumeType", "volume_type:"),
    ):
        value = cleaned(attributes.get(attribute))
        if value:
            return f"{prefix}{value}"
    usage = cleaned(usage_type) or cleaned(attributes.get("usagetype"))
    if usage:
        return f"usage_type:{usage}"
    return None


def _rates_from_terms(terms: Sequence[Mapping[str, Any]]) -> Tuple[Dict[Tuple[str, str, str], float], int]:
    """Derive monthly rates straight from normalised price TERMS.

    Deliberately independent of the resolver's fuzzy matching: a term already
    states its service, region, unit and per-unit price, so turning it into a
    monthly figure is arithmetic, not judgement. Used to guarantee coverage even
    when a resolver probe would have declined.
    """
    rates: Dict[Tuple[str, str, str], float] = {}
    skipped = 0
    for term in terms or []:
        if not isinstance(term, Mapping):
            skipped += 1
            continue
        service = str(term.get("service_code") or "").strip()
        region = str(term.get("region") or DEFAULT_REGION).strip() or DEFAULT_REGION
        rate = term.get("rate") or {}
        unit = str(rate.get("unit") or "")
        per_unit = rate.get("per_unit")
        attributes = term.get("attributes") or {}
        attr_key = _attr_key(attributes, term.get("usage_type"))
        if not service or attr_key is None:
            skipped += 1
            continue
        monthly = _scale(per_unit, unit) if per_unit is not None else None
        if monthly is None:
            skipped += 1
            continue
        rates[(service, region, attr_key)] = round(monthly, 4)
    return rates, skipped


def _resolver_probe_rates(
    terms: Sequence[Mapping[str, Any]],
    keys: Iterable[Tuple[str, str, str]],
) -> Dict[Tuple[str, str, str], float]:
    """Reach the SAME figures through :class:`PriceResolver` wherever it agrees.

    The resolver is the authority the rest of the platform quotes, so its answer
    wins whenever it returns a KNOWN quote. Anything it declines leaves the
    term-derived arithmetic standing (they are the same multiplication).
    """
    try:
        from services.pricing.resolver import PriceResolver
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("resolver unavailable for lever probes: %s", exc)
        return {}

    probes: List[Tuple[Tuple[str, str, str], Dict[str, Any]]] = []
    for key in sorted(keys):
        service, region, attr_key = key
        prefix, _, value = attr_key.partition(":")
        spec: Dict[str, Any] = {"service": service, "region": region}
        if prefix == "instance_type":
            spec["instance_type"] = value
        elif prefix == "storage_class":
            spec["storage_class"] = value
        elif prefix == "volume_type":
            spec["volume_type"] = value
            spec["storage_gb"] = int(ASSUMED_S3_GB_MONTHS)
        elif prefix == "usage_type":
            spec["usage_type"] = value
        else:
            continue
        probes.append((key, spec))

    resolver = PriceResolver(list(terms))
    rates: Dict[Tuple[str, str, str], float] = {}
    for key, spec in probes:
        try:
            quote = resolver.lookup(spec)
        except Exception as exc:  # noqa: BLE001 - a bad probe is not fatal
            logger.debug("lever probe %s failed: %s", spec, exc)
            continue
        status = str(getattr(quote, "price_status", "") or "")
        monthly = getattr(quote, "monthly_usd", None)
        if monthly is None or "unknown" in status.lower():
            continue
        try:
            rates[key] = round(float(monthly), 4)
        except (TypeError, ValueError):
            continue
    return rates


def _load_seed_terms() -> Optional[List[Dict[str, Any]]]:
    """Bundled snapshot terms, or ``None`` when the pricing package is absent."""
    try:
        from services.pricing.seed import seed_terms
    except Exception as exc:  # ImportError, or a seed that refuses to build
        logger.info("pricing seed unavailable for levers (%s)", exc)
        return None
    try:
        terms = seed_terms()
    except Exception as exc:
        logger.info("pricing seed could not be built for levers (%s)", exc)
        return None
    return list(terms or [])


@functools.lru_cache(maxsize=8)
def build_rate_table_with_provenance(
    region: str = DEFAULT_REGION,
) -> Tuple[RateTable, Dict[Tuple[str, str, str], str]]:
    """Monthly rate table PLUS the provenance label of every entry.

    Resolution order for one key: snapshot terms (confirmed through the resolver
    where it replies) -> fallback table -> reference tier. A later tier NEVER
    overwrites an earlier one, so a genuinely ingested ``aws_bulk`` snapshot
    always outranks our approximations.
    """
    region = str(region or DEFAULT_REGION)
    rates: Dict[Tuple[str, str, str], float] = {}
    provenance: Dict[Tuple[str, str, str], str] = {}

    terms = _load_seed_terms()
    if terms:
        derived, _skipped = _rates_from_terms(terms)
        scoped = {key: value for key, value in derived.items() if key[1] == region}
        probed = _resolver_probe_rates(terms, scoped.keys())
        for key, value in scoped.items():
            rates[key] = probed.get(key, value)
            provenance[key] = SOURCE_SNAPSHOT
    else:
        rates.update(_rows_to_rates(FALLBACK_RATE_ROWS))
        provenance.update(dict.fromkeys(FALLBACK_RATE_ROWS, SOURCE_FALLBACK))
        logger.warning(PRICING_ABSENT_NOTE)

    # The reference tier fills the gaps of BOTH worlds: the Graviton siblings the
    # bundled seed omits, and - when pricing is WHOLLY absent - the shapes
    # FALLBACK_RATE_ROWS never carried. Skipping it in the degraded world would
    # leave an air-gapped trimmed install unable to quantify the very CPU swap it
    # exists to advise (EVOLUTION-PLAN F9.8); ``SOURCE_REFERENCE`` labelling plus
    # ``rate_table_report()['degraded']`` keep telling the truth about how solid
    # such a number is. REGION SCOPED, and a later tier NEVER overwrites an
    # earlier one: quoting a us-east-1 Graviton price for Frankfurt would be a
    # fabrication wearing a decimal point.
    for key, value in _rows_to_rates(REFERENCE_RATE_ROWS).items():
        if key[1] != region or key in rates:
            continue
        rates[key] = value
        provenance[key] = SOURCE_REFERENCE

    return rates, provenance


@functools.lru_cache(maxsize=8)
def build_rate_table(region: str = DEFAULT_REGION) -> RateTable:
    """``(service, region, attribute key) -> USD per month`` for lever maths.

    Example keys::

        ("AmazonEC2", "us-east-1", "instance_type:t3.large")   -> 60.736
        ("AmazonVPC", "us-east-1", "usage_type:NatGateway:Hrs") -> 32.85
        ("AmazonS3",  "us-east-1", "storage_class:Standard_IA") -> 12.5

    Non-empty on every supported install: the pricing package supplies the
    numbers when it is present, the commented fallback above supplies them when
    it is not.
    """
    rates, _provenance = build_rate_table_with_provenance(str(region or DEFAULT_REGION))
    return dict(rates)


def rate_table_report(region: str = DEFAULT_REGION) -> Dict[str, Any]:
    """Self-description of the active rate table - degradation included."""
    region = str(region or DEFAULT_REGION)
    rates, provenance = build_rate_table_with_provenance(region)
    sources = sorted(set(provenance.values()))
    degraded = SOURCE_FALLBACK in sources
    note = PRICING_ABSENT_NOTE if degraded else ""
    if not rates:
        # Neither the snapshot nor the fallback covers this region: say so,
        # because an empty table silently suppressing every lever is worse.
        note = (
            f"no lever rates published for {region}; levers stay advisory or silent"
        )
        degraded = True
    return {
        "region": region,
        "entries": len(rates),
        "sources": sources,
        "degraded": degraded,
        "note": note,
        "prices_as_of": _seed_prices_as_of(),
    }


def _seed_prices_as_of() -> Optional[str]:
    try:
        from services.pricing.seed import SEED_PRICES_AS_OF
    except Exception:  # pragma: no cover - absent pricing package
        return None
    return str(SEED_PRICES_AS_OF)


def rate_for(
    source: Optional[RateSource],
    service: str,
    region: str,
    attr_key: str,
) -> Optional[float]:
    """Look one rate up, accepting a mapping OR a callable accessor."""
    if source is None:
        return None
    key = (str(service), str(region), str(attr_key))
    getter: Optional[Callable[..., Any]] = None
    if callable(source):
        getter = source
    elif isinstance(source, Mapping):
        try:
            value = source.get(key)
        except AttributeError:  # pragma: no cover - exotic mapping
            value = None
        if value is None:
            # Tolerate a flat-string-keyed table too.
            try:
                value = source.get("|".join(key))
            except AttributeError:  # pragma: no cover
                value = None
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    else:
        return None
    try:
        value = getter(*key)
    except Exception as exc:  # noqa: BLE001 - an accessor blow-up is silence
        logger.debug("rate accessor failed for %s: %s", key, exc)
        return None
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Artefact introspection (rendered files -> facts about the stack)
# ---------------------------------------------------------------------------

_VARIABLE_BLOCK_RE = re.compile(
    r'variable\s+"(?P<name>[A-Za-z0-9_.\-]+)"\s*\{(?P<body>[^{}]*)\}', re.S
)
_DEFAULT_LINE_RE = re.compile(r"default\s*=\s*(?P<value>" + r'"[^"\n]*"|-?[0-9]+(?:\.[0-9]+)?|true|false' + r")")
_RESOURCE_HEADER_RE = re.compile(r'resource\s+"(?P<type>[a-z0-9_]+)"\s+"(?P<label>[^"]+)"')


def _joined_blob(rendered_files: Optional[Mapping[str, str]]) -> str:
    """All rendered text, concatenated in PATH ORDER (determinism)."""
    files = rendered_files if isinstance(rendered_files, Mapping) else {}
    chunks: List[str] = []
    for path in sorted(str(key) for key in files):
        value = files.get(path)
        if isinstance(value, str):
            chunks.append(value)
        elif value is not None:
            chunks.append(str(value))
    return "\n".join(chunks)


def _variable_defaults(blob: str) -> Dict[str, Any]:
    """``variable "x" { default = y }`` pairs, string-unquoted."""
    defaults: Dict[str, Any] = {}
    for match in _VARIABLE_BLOCK_RE.finditer(blob):
        name = match.group("name")
        line = _DEFAULT_LINE_RE.search(match.group("body") or "")
        if not line:
            continue
        raw = line.group("value")
        if raw.startswith('"'):
            defaults[name] = raw.strip('"')
        elif raw in ("true", "false"):
            defaults[name] = raw == "true"
        else:
            try:
                defaults[name] = int(raw) if "." not in raw else float(raw)
            except ValueError:  # pragma: no cover - malformed template
                continue
    return defaults


def _resolve_literal(raw: str, defaults: Mapping[str, Any]) -> Optional[str]:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.startswith('"'):
        return text.strip('"').strip() or None
    if text.startswith("var."):
        return defaults.get(text[4:].strip())
    return text


def _attribute_values(blob: str, attribute: str, defaults: Mapping[str, Any]) -> List[str]:
    """Every ``attribute = "literal"`` / ``attribute = var.x`` value seen."""
    pattern = re.compile(rf'\b{re.escape(attribute)}\s*=\s*("(?:[^"\n]*"|var\.[A-Za-z0-9_.\-]+)|var\.[A-Za-z0-9_.\-]+)')
    found: List[str] = []
    for match in pattern.finditer(blob):
        value = _resolve_literal(match.group(1), defaults)
        if value and value not in found:
            found.append(value)
    return found


def _resource_types(blob: str) -> List[str]:
    return [match.group("type") for match in _RESOURCE_HEADER_RE.finditer(blob)]


def _positive_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = int(float(str(value)))
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def normalise_region(params: Mapping[str, Any], blob: str, defaults: Mapping[str, Any]) -> str:
    """Region the artefacts describe; params win, then templates, then default."""
    for candidate in (
        params.get("region"),
        defaults.get("region"),
    ):
        text = str(candidate or "").strip()
        if re.match(r"^[a-z]{2}-[a-z]{4}-[0-9]$", text):
            return text
    return DEFAULT_REGION


def normalise_environment(
    params: Mapping[str, Any], defaults: Mapping[str, Any]
) -> str:
    """Lower-cased deployment lane, or ``""`` when nobody declared one."""
    for candidate in (params.get("environment"), params.get("env"), defaults.get("environment")):
        text = str(candidate or "").strip().lower()
        if text:
            return text
    return ""


def instance_inventory(
    rendered_files: Optional[Mapping[str, str]], params: Optional[Mapping[str, Any]] = None
) -> Dict[str, Any]:
    """What EC2-shaped compute the artefacts (and params) actually describe.

    Returns ``{"types": [...], "count": int, "has_compute": bool,
    "has_autoscaling": bool, "has_nat": bool, "has_s3": bool}``. Types come from
    the rendered files first - the artefacts are the ground truth - and only fall
    back to the ``instance_type`` parameter when the files name no shape.
    """
    params = params if isinstance(params, Mapping) else {}
    blob = _joined_blob(rendered_files)
    defaults = _variable_defaults(blob)
    types_seen = _resource_types(blob)

    candidate_types: List[str] = []
    for value in _attribute_values(blob, "instance_type", defaults):
        if INSTANCE_TYPE_RE.match(value):
            candidate_types.append(value)
    if not candidate_types:
        param_type = str(params.get("instance_type") or "").strip()
        if INSTANCE_TYPE_RE.match(param_type):
            candidate_types.append(param_type)

    has_compute = any(marker in blob for marker in COMPUTE_MARKERS)
    has_autoscaling = any(marker in blob for marker in AUTOSCALING_MARKERS)
    count = 1
    for attribute in ("desired_capacity", "instance_count", "ec2_instances", "min_size"):
        value = _positive_int(params.get(attribute)) or _positive_int(defaults.get(attribute))
        if value:
            count = value
            break
    else:
        count = sum(1 for kind in types_seen if kind == "aws_instance") or 1

    return {
        "types": candidate_types,
        "count": max(1, int(count)),
        "has_compute": has_compute,
        "has_autoscaling": has_autoscaling,
        "has_nat": NAT_MARKER in blob,
        "has_s3": S3_BUCKET_MARKER in blob,
        "resource_types": types_seen,
        "defaults": defaults,
        "region": normalise_region(params, blob, defaults),
        "environment": normalise_environment(params, defaults),
    }


def _context(
    rendered_files: Optional[Mapping[str, str]],
    params: Optional[Mapping[str, Any]],
    rates: Optional[RateSource],
) -> Dict[str, Any]:
    params = dict(params) if isinstance(params, Mapping) else {}
    facts = instance_inventory(rendered_files, params)
    facts["rates"] = rates if rates is not None else build_rate_table(facts["region"])
    facts["params"] = params
    facts["files"] = rendered_files if isinstance(rendered_files, Mapping) else {}
    return facts


def _lever(
    identifier: str,
    title: str,
    savings: Optional[float],
    basis: str,
    confidence: str,
) -> Dict[str, Any]:
    return {
        "id": identifier,
        "title": title,
        "estimated_savings_usd_monthly": _rounded(savings),
        "basis": basis,
        "confidence": confidence if confidence in ("high", "medium", "low") else "low",
    }


def _split_instance(instance_type: str) -> Optional[Tuple[str, str]]:
    match = INSTANCE_TYPE_RE.match(str(instance_type or ""))
    if not match:
        return None
    return match.group("family"), match.group("size")


def _quote_monthly(
    quotes: Optional[Iterable[Any]], instance_type: str
) -> Optional[float]:
    """Monthly figure from a KNOWN EC2 quote the caller already holds.

    Matched on the instance type ONLY: borrowing another shape's price would be
    exactly the quiet substitution the fail-closed doctrine forbids.
    """
    wanted = str(instance_type or "")
    for quote in quotes or []:
        if not isinstance(quote, Mapping):
            continue
        spec = quote.get("spec") if isinstance(quote.get("spec"), Mapping) else quote
        service = str(spec.get("service") or quote.get("service_code") or "")
        shaped = str(spec.get("instance_type") or "")
        if service.lower() != "amazonec2" or shaped != wanted:
            continue
        if str(quote.get("price_status") or "") != "known":
            continue
        try:
            return float(quote.get("monthly_usd"))
        except (TypeError, ValueError):
            continue
    return None


# ---------------------------------------------------------------------------
# The levers
# ---------------------------------------------------------------------------


def graviton_lever(
    rendered_files: Optional[Mapping[str, str]] = None,
    params: Optional[Mapping[str, Any]] = None,
    quotes: Optional[Iterable[Any]] = None,
    rates: Optional[RateSource] = None,
) -> List[Dict[str, Any]]:
    """Swap x86 EC2 for the Arm/Graviton generation of the same size.

    Fires only when the artefacts (or, failing that, the ``instance_type``
    parameter) name an x86 shape whose Graviton sibling has a rate in the table.
    Savings are the published delta times 730 hours times the instance count -
    no utilisation fantasy involved.
    """
    facts = _context(rendered_files, params, rates)
    region = str(facts["region"])
    table: RateSource = facts["rates"]
    count = int(facts["count"])
    emitted: List[Dict[str, Any]] = []

    for instance_type in facts["types"]:
        parts = _split_instance(instance_type)
        if parts is None:
            continue
        family, size = parts
        graviton_family = X86_TO_GRAVITON.get(family)
        if graviton_family is None:
            continue
        if facts["files"] and not facts["has_compute"]:
            # A serverless stack that merely KEEPS an instance_type parameter for
            # comparability is not buying EC2; advising a CPU swap there is noise.
            continue
        counterpart = f"{graviton_family}.{size}"
        x86_rate = rate_for(table, "AmazonEC2", region, f"instance_type:{instance_type}")
        if x86_rate is None:
            # The caller may already hold a KNOWN quote for this exact shape;
            # trusting a figure somebody measured beats refusing to compare.
            x86_rate = _quote_monthly(quotes, instance_type)
        arm_rate = rate_for(table, "AmazonEC2", region, f"instance_type:{counterpart}")

        if x86_rate is None and arm_rate is None:
            continue
        if x86_rate is None or arm_rate is None:
            missing = counterpart if x86_rate is not None else instance_type
            emitted.append(
                _lever(
                    LEVER_GRAVITON,
                    "Move EC2 to ARM (Graviton)",
                    None,
                    (
                        f"{instance_type} priced, {missing} rate not in the snapshot "
                        f"({region}); the swap is technically available but UNQUANTIFIED - "
                        "pull the missing rate before promising a saving"
                    ),
                    "medium",
                )
            )
            continue

        delta = (x86_rate - arm_rate) * count
        basis = (
            f"{instance_type} ${_hourly_number(x86_rate)}/hr vs {counterpart} "
            f"${_hourly_number(arm_rate)}/hr -> {_delta_phrase(delta)}/mo at {count} instance(s) "
            f"[{_hourly_number(abs(x86_rate - arm_rate))}/hr x 730 h/mo x {count}, {region}, "
            "on-demand Linux]; same instruction-set family, benchmark before switching"
        )
        emitted.append(
            _lever(
                LEVER_GRAVITON,
                "Move EC2 to ARM (Graviton)",
                delta,
                basis,
                "high" if delta >= 0 else "medium",
            )
        )
    return emitted


def spot_lever(
    rendered_files: Optional[Mapping[str, str]] = None,
    params: Optional[Mapping[str, Any]] = None,
    quotes: Optional[Iterable[Any]] = None,
    rates: Optional[RateSource] = None,
) -> List[Dict[str, Any]]:
    """Advisory: Spot capacity for non-production EC2/ASG fleets.

    DELIBERATELY UNQUANTIFIED. Spot discounts swing with capacity and instance
    family, and the bundled catalogue carries no spot terms at all, so publishing
    a percentage as dollars would be invention. What CAN be said honestly is that
    the fleet is Spot-eligible, that the usual range is 50-70%, and that someone
    must check the workload tolerates interruption.
    """
    facts = _context(rendered_files, params, rates)
    blob_has_compute = facts["has_compute"] or facts["has_autoscaling"]
    if not blob_has_compute:
        return []
    environment = str(facts["environment"] or "").lower()
    if not environment or environment == "prod":
        # Production is excluded on purpose: recommending Spot for a production
        # fleet without an interruption story is advice, not analysis.
        return []

    families = sorted({_split_instance(kind)[0] for kind in facts["types"] if _split_instance(kind)})
    label = ", ".join(families) if families else "EC2 fleet"
    detail = f" ({', '.join(facts['types'])}, {facts['count']} instance(s))" if families else ""
    return [
        _lever(
            LEVER_SPOT,
            "Run non-production compute on Spot",
            None,
            (
                f"Spot eligible for {label}{detail} because environment='{environment}' "
                "is not prod; typical 50-70% compute reduction - validate workload "
                "interrupt tolerance (mixed instances policy + capacity rebalancer)"
            ),
            "low",
        )
    ]


def nat_gateway_lever(
    rendered_files: Optional[Mapping[str, str]] = None,
    params: Optional[Mapping[str, Any]] = None,
    quotes: Optional[Iterable[Any]] = None,
    rates: Optional[RateSource] = None,
) -> List[Dict[str, Any]]:
    """Replace a NAT gateway with VPC endpoints where the traffic allows it.

    Numbers: a NAT gateway bills hourly AND per processed GB; an S3/DynamoDB
    gateway endpoint is free and a PrivateLink interface endpoint bills hourly.
    Saving = NAT hourly x 730 x gateways MINUS ``ASSUMED_INTERFACE_ENDPOINTS``
    endpoint hourly x 730, i.e. charged against two endpoints on purpose.
    """
    facts = _context(rendered_files, params, rates)
    if not facts["has_nat"]:
        return []
    region = str(facts["region"])
    table: RateSource = facts["rates"]
    blob = _joined_blob(facts["files"])
    gateways = max(1, sum(1 for kind in facts["resource_types"] if kind == NAT_MARKER))
    del blob

    nat_rate = rate_for(table, "AmazonVPC", region, "usage_type:NatGateway:Hrs")
    endpoint_rate = rate_for(table, "AmazonVPC", region, "usage_type:InterfaceEndpoint:Hrs")

    if nat_rate is None or endpoint_rate is None:
        return [
            _lever(
                LEVER_NAT_GATEWAY,
                "Swap NAT gateway traffic onto VPC endpoints",
                None,
                (
                    f"NAT gateway rate {'known' if nat_rate is not None else 'UNKNOWN'} and "
                    f"interface-endpoint rate {'known' if endpoint_rate is not None else 'UNKNOWN'} "
                    f"in {region}; the swap is standard practice but UNQUANTIFIED here - "
                    "gateway endpoints for S3/DynamoDB are free, interface endpoints bill hourly"
                ),
                "medium",
            )
        ]

    endpoints = ASSUMED_INTERFACE_ENDPOINTS
    gross = nat_rate * gateways
    net = gross - endpoint_rate * endpoints
    basis = (
        f"NAT gateway {_hourly(nat_rate)} x 730 = ${gross:,.2f}/mo for "
        f"{gateways} gateway(s) vs interface endpoint {_hourly(endpoint_rate)} "
        f"x 730 = ${endpoint_rate:,.2f}/mo each x {endpoints} endpoints (conservative) "
        f"=> {_money(net)}/mo; route S3/DynamoDB through the FREE gateway endpoints and "
        "keep private-subnet egress only where outbound truly is required"
    )
    return [
        _lever(
            LEVER_NAT_GATEWAY,
            "Swap NAT gateway traffic onto VPC endpoints",
            net,
            basis,
            "high" if net > 0 else "medium",
        )
    ]


def storage_class_lever(
    rendered_files: Optional[Mapping[str, str]] = None,
    params: Optional[Mapping[str, Any]] = None,
    quotes: Optional[Iterable[Any]] = None,
    rates: Optional[RateSource] = None,
) -> List[Dict[str, Any]]:
    """Advisory: lifecycle-transition cold buckets to Standard-IA.

    Volume is NOT invented. Without object counts and ages there is no honest
    dollar figure, so the lever states the mechanism and the thresholds a
    reviewer must check: Standard-IA charges a 30-DAY minimum storage duration
    and a 128 MiB minimum billable object, so churning short-lived or tiny
    objects can cost MORE than leaving them in Standard.
    """
    facts = _context(rendered_files, params, rates)
    if not facts["has_s3"]:
        return []
    environment = str(facts["environment"] or "").lower()
    if environment not in ("dev", "staging"):
        return []
    region = str(facts["region"])
    table: RateSource = facts["rates"]
    standard = rate_for(table, "AmazonS3", region, "storage_class:Standard")
    ia = rate_for(table, "AmazonS3", region, "storage_class:Standard_IA")

    rates_clause = ""
    if standard is not None and ia is not None:
        rates_clause = (
            f" Standard ${standard / ASSUMED_S3_GB_MONTHS:.4f}/GB-mo vs Standard-IA "
            f"${ia / ASSUMED_S3_GB_MONTHS:.4f}/GB-mo at the documented "
            f"{ASSUMED_S3_GB_MONTHS:.0f} GB-month assumption;"
        )
    return [
        _lever(
            LEVER_STORAGE_CLASS,
            "Lifecycle cold data in dev/staging buckets to Standard-IA",
            None,
            (
                f"S3 buckets rendered for environment='{environment}'.{rates_clause} savings "
                "left UNSPECIFIED because object volume and age are unknown; transition "
                "objects older than 30 days only - Standard-IA enforces a 30-day minimum "
                "storage duration and bills objects below 128 MiB as 128 MiB"
            ),
            "low",
        )
    ]


def rightsizing_lever(
    rendered_files: Optional[Mapping[str, str]] = None,
    params: Optional[Mapping[str, Any]] = None,
    quotes: Optional[Iterable[Any]] = None,
    rates: Optional[RateSource] = None,
) -> List[Dict[str, Any]]:
    """Advisory: dev fleets rarely need the size they were handed.

    Fires for ``environment == "dev"`` when the configured shape sits ABOVE the
    smallest rated size of its family. The concrete suggestion is one rung down
    the family ladder (the smallest rung the rate table actually knows), and a
    dollar figure is published ONLY when both shapes are priced - otherwise the
    lever says so and stops.
    """
    facts = _context(rendered_files, params, rates)
    if str(facts["environment"] or "").lower() != "dev":
        return []
    if not (facts["has_compute"] or facts["has_autoscaling"]):
        return []
    region = str(facts["region"])
    table: RateSource = facts["rates"]
    count = int(facts["count"])
    emitted: List[Dict[str, Any]] = []

    for instance_type in facts["types"]:
        parts = _split_instance(instance_type)
        if parts is None:
            continue
        family, size = parts
        if family not in SIZE_LADDER and size not in SIZE_LADDER:
            continue
        if size not in SIZE_LADDER:
            continue
        index = SIZE_LADDER.index(size)
        if index <= 0:
            continue  # already the bottom of the ladder

        rated_sizes = [
            rung
            for rung in SIZE_LADDER[:index]
            if rate_for(table, "AmazonEC2", region, f"instance_type:{family}.{rung}") is not None
        ]
        if not rated_sizes:
            continue
        smaller = rated_sizes[-1]  # nearest cheaper rung
        current = rate_for(table, "AmazonEC2", region, f"instance_type:{instance_type}")
        candidate = rate_for(table, "AmazonEC2", region, f"instance_type:{family}.{smaller}")
        floor = f"{family}.{rated_sizes[0]}"
        if current is None or candidate is None:
            emitted.append(
                _lever(
                    LEVER_RIGHTSIZE,
                    "Right-size the dev compute",
                    None,
                    (
                        f"{instance_type} sits above the smallest rated {family} size ({floor}); "
                        "candidate rate missing from the snapshot so the saving is UNQUANTIFIED"
                    ),
                    "medium",
                )
            )
            continue
        delta = (current - candidate) * count
        emitted.append(
            _lever(
                LEVER_RIGHTSIZE,
                "Right-size the dev compute",
                delta,
                (
                    f"environment='dev' running {instance_type} (${_hourly_number(current)}/hr) "
                    f"while {family}.{smaller} costs ${_hourly_number(candidate)}/hr -> "
                    f"{_delta_phrase(delta)}/mo at "
                    f"{count} instance(s); family floor is {floor} - measure peak CPU/RSS first, "
                    "dev lanes usually idle far below the provisioned shape"
                ),
                "high" if delta > 0 else "medium",
            )
        )
    return emitted


#: Registry, in evaluation order. Aggregation re-orders by value, not by this.
LEVER_FUNCTIONS: Tuple[Callable[..., List[Dict[str, Any]]], ...] = (
    graviton_lever,
    spot_lever,
    nat_gateway_lever,
    storage_class_lever,
    rightsizing_lever,
)


def _sort_key(lever: Mapping[str, Any]) -> Tuple[int, float, str]:
    """Value descending, unquantified levers last, then id ascending."""
    savings = lever.get("estimated_savings_usd_monthly")
    if savings is None:
        return (1, 0.0, str(lever.get("id") or ""))
    return (0, -float(savings), str(lever.get("id") or ""))


def aggregate_levers(
    rendered_files: Optional[Mapping[str, str]] = None,
    params: Optional[Mapping[str, Any]] = None,
    quotes: Optional[Iterable[Any]] = None,
    rates: Optional[RateSource] = None,
    limit: int = MAX_LEVERS,
) -> List[Dict[str, Any]]:
    """Every applicable lever for one option, biggest saving first.

    Sorted by ``(savings DESC, None LAST, id ASC)`` and capped at ``limit``
    (six). A lever that raises is logged and dropped - one broken heuristic must
    never take the whole cost panel with it.
    """
    collected: List[Dict[str, Any]] = []
    for function in LEVER_FUNCTIONS:
        try:
            produced = function(rendered_files, params, quotes, rates)
        except Exception as exc:  # noqa: BLE001 - isolation beats propagation
            logger.warning("lever %s failed: %s", getattr(function, "__name__", "?"), exc)
            continue
        for lever in produced or []:
            if isinstance(lever, Mapping):
                collected.append(dict(lever))
    collected.sort(key=_sort_key)
    try:
        ceiling = int(limit)
    except (TypeError, ValueError):
        ceiling = MAX_LEVERS
    if ceiling <= 0:
        return []
    return collected[:ceiling]


__all__ = [
    "ASSUMED_INTERFACE_ENDPOINTS",
    "ASSUMED_S3_GB_MONTHS",
    "DEFAULT_REGION",
    "FALLBACK_RATE_ROWS",
    "HOURS_PER_MONTH",
    "LEVER_FUNCTIONS",
    "LEVER_GRAVITON",
    "LEVER_IDS",
    "LEVER_NAT_GATEWAY",
    "LEVER_RIGHTSIZE",
    "LEVER_SPOT",
    "LEVER_STORAGE_CLASS",
    "MAX_LEVERS",
    "PRICING_ABSENT_NOTE",
    "REFERENCE_RATE_ROWS",
    "SIZE_LADDER",
    "SOURCE_FALLBACK",
    "SOURCE_REFERENCE",
    "SOURCE_SNAPSHOT",
    "X86_TO_GRAVITON",
    "aggregate_levers",
    "build_rate_table",
    "build_rate_table_with_provenance",
    "graviton_lever",
    "instance_inventory",
    "nat_gateway_lever",
    "rate_for",
    "rate_table_report",
    "rightsizing_lever",
    "spot_lever",
    "storage_class_lever",
]
