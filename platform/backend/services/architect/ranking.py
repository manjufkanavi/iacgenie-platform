# SPDX-License-Identifier: MPL-2.0
"""Cost ranking and lever annotation for architect options (EVOLUTION-PLAN F3.4).

WHAT THIS MODULE DOES
---------------------
``propose()`` hands back a list of priced options in FIT order. A reviewer does
not compare architectures by semantic affinity - they compare them by MONEY, and
then ask "what would make this cheaper?". This module answers both questions:

* :func:`rank_options` re-orders DEEP-COPIES of the options by real monthly cost
  (unknown prices sink to the BOTTOM, flagged), numbers them ``rank`` 1..n,
  projects twelve months of spend (``est_annual_usd``) and pins the badges that
  describe WHY an option is interesting.
* :func:`enrich_option` hangs the computed saving levers
  (:mod:`services.pricing.levers`) off one option.

DOCTRINE
--------
* INPUT IS SACRED. Nothing here mutates the caller's dictionaries or lists; the
  proposal the agent already persisted must not shift underneath it.
* COST RANKING FAILS CLOSED. An option with no price is NOT free and NOT
  expensive - it is unpriced, so it goes last wearing
  ``cost_rank_note="unpriced - fail-closed"`` rather than smuggling a zero into
  the ordering (the same refusal :mod:`services.pricing.resolver` applies).
* BADGES ARE AN EXPLICIT TABLE. Which badge a variant earns is DATA
  (:data:`VARIANT_BADGES`), decided offline and reviewed, never inferred from a
  substring hunt at request time. :data:`RESILIENCE_SIGNALS` documents the
  vocabulary the table was built from and is checked against it by the tests.
* DETERMINISTIC. Identical inputs produce identical ordering and identical
  badge lists, byte for byte - the property the whole F3 chain rests on.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from services.pricing.levers import aggregate_levers

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Badge vocabulary
# ---------------------------------------------------------------------------

BADGE_CHEAPEST: str = "cheapest"
BADGE_MOST_RESILIENT: str = "most-resilient"
BADGE_LOWEST_OPS: str = "lowest-ops"
BADGE_FASTEST_DELIVERY: str = "fastest-delivery"
BADGE_BEST_MATCH: str = "best-match"

#: Note stamped on every option the pricer could not price. Em dash included:
#: it is user-facing text and it reads correctly in the UI.
COST_RANK_NOTE_UNPRICED: str = "unpriced — fail-closed"

#: Multiplier turning a monthly figure into the annual one shown beside it.
ANNUAL_MULTIPLIER: float = 12.0

#: Decimal places for projected annual spend (matches NUMERIC(12, 4)).
ANNUAL_PLACES: int = 4

#: Vocabulary the badge table below was derived from: a signal word appearing in
#: a variant key or title implies the badge named by its entry. Kept as DATA so
#: a reviewer can audit the mapping without reading code, and so the unit tests
#: can prove :data:`VARIANT_BADGES` agrees with it.
RESILIENCE_SIGNALS: Dict[str, Tuple[str, ...]] = {
    BADGE_MOST_RESILIENT: ("fargate", "aurora", "multi-az", "multiaz", "lambda"),
    BADGE_LOWEST_OPS: ("dynamodb", "lambda", "serverless"),
    BADGE_FASTEST_DELIVERY: ("lambda-apigw", "cloudfront"),
}

#: variant_key -> badges it earns, IN DISPLAY ORDER. Explicit and exhaustive for
#: the shipped catalog; an unknown variant simply earns nothing here (it may
#: still earn ``cheapest`` from the cost ordering, or ``best-match`` upstream).
VARIANT_BADGES: Dict[str, Tuple[str, ...]] = {
    "ecs-fargate": (BADGE_MOST_RESILIENT,),
    "ec2-asg": (),
    "lambda-apigw": (BADGE_MOST_RESILIENT, BADGE_LOWEST_OPS, BADGE_FASTEST_DELIVERY),
    "rds-postgres": (),
    "aurora-serverless-v2": (BADGE_MOST_RESILIENT, BADGE_LOWEST_OPS),
    "dynamodb": (BADGE_LOWEST_OPS,),
    "s3-glue-athena": (BADGE_LOWEST_OPS,),
    "emr-serverless": (BADGE_LOWEST_OPS,),
    "redshift-serverless": (BADGE_LOWEST_OPS,),
}

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _clone_option(option: Mapping[str, Any]) -> Dict[str, Any]:
    """Structural copy, containers duplicated one level deep.

    ``copy.deepcopy`` would clone megabytes of rendered HCL per option for no
    benefit: ranking touches the scalar fields, ``badges`` and the top-level
    collections, never the strings inside ``files``.
    """
    cloned: Dict[str, Any] = {}
    for key, value in option.items():
        if isinstance(value, dict):
            cloned[key] = dict(value)
        elif isinstance(value, list):
            cloned[key] = list(value)
        elif isinstance(value, set):
            cloned[key] = set(value)
        else:
            cloned[key] = value
    return cloned


def _monthly(option: Mapping[str, Any]) -> Optional[float]:
    """Coerced monthly cost, or ``None`` when the option is genuinely unpriced."""
    value = option.get("est_monthly_usd")
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _annual(monthly: Optional[float]) -> Optional[float]:
    if monthly is None:
        return None
    return round(float(monthly) * ANNUAL_MULTIPLIER, ANNUAL_PLACES)


def _text(value: Any) -> str:
    return str(value or "")


def _append_unique(badges: List[str], incoming: Sequence[str]) -> List[str]:
    """Append without duplicating, preserving first-seen order."""
    for badge in incoming:
        text = _text(badge)
        if text and text not in badges:
            badges.append(text)
    return badges


def _sort_key(option: Mapping[str, Any]) -> Tuple[int, float, str, str]:
    """Known costs ascending FIRST, unpriced LAST, then slug, then variant key."""
    monthly = _monthly(option)
    return (
        1 if monthly is None else 0,
        monthly if monthly is not None else 0.0,
        _text(option.get("recipe_slug")),
        _text(option.get("variant_key")),
    )


def _first_known_position(clones: Sequence[Mapping[str, Any]]) -> Optional[int]:
    """Index of the cheapest KNOWN-cost option (``None`` when nobody is priced)."""
    for index, option in enumerate(clones):
        if _monthly(option) is not None:
            return index
    return None


def variant_signals(variant_key: str, title: str = "") -> Tuple[str, ...]:
    """Badges implied by the SIGNAL VOCABULARY for one variant.

    Diagnostic aid: :data:`VARIANT_BADGES` is curated FROM this vocabulary, and
    the unit tests enforce both directions (nothing invented, nothing forgotten)
    so the explicit table stays honest as the catalog grows.
    """
    haystack = f"{_text(variant_key)} {_text(title)}".lower()
    earned: List[str] = []
    for badge, signals in RESILIENCE_SIGNALS.items():
        if any(signal in haystack for signal in signals):
            earned.append(badge)
    return tuple(earned)


# ---------------------------------------------------------------------------
# Ranking
# ---------------------------------------------------------------------------


def rank_options(options: Optional[Sequence[Mapping[str, Any]]]) -> List[Dict[str, Any]]:
    """Re-order COPIES of ``options`` by real cost and decorate them.

    Args:
        options: Prepared options (``est_monthly_usd``, ``recipe_slug``,
            ``variant_key``, ``badges``...). Never modified.

    Returns:
        A new list, cheapest known cost first, unpriced options last, each entry
        carrying ``rank`` (1-based), ``est_annual_usd`` (monthly x 12, rounded
        to 4 dp, ``None`` when unpriced), ``annual_multiplier_applied``,
        ``badges`` (variant badges + ``cheapest`` where earned) and, for the
        unpriced ones, ``cost_rank_note``.
    """
    clones = [_clone_option(option) for option in (options or [])]
    clones.sort(key=_sort_key)

    cheapest_position = _first_known_position(clones)
    priced_count = sum(1 for option in clones if _monthly(option) is not None)
    # A single priced option is not a competition: nobody wins "cheapest".
    crown_cheapest = priced_count >= 2 and cheapest_position is not None

    ranked: List[Dict[str, Any]] = []
    for index, option in enumerate(clones):
        monthly = _monthly(option)
        badges: List[str] = []
        _append_unique(badges, option.get("badges") or [])
        _append_unique(badges, VARIANT_BADGES.get(_text(option.get("variant_key")), ()))
        if crown_cheapest and index == cheapest_position:
            # Exactly ONE option wears "cheapest", and it is the first KNOWN cost.
            badges.insert(0, BADGE_CHEAPEST)
        option["badges"] = badges
        if monthly is None:
            option["cost_rank_note"] = COST_RANK_NOTE_UNPRICED
        else:
            option.pop("cost_rank_note", None)
        option["rank"] = index + 1
        option["est_annual_usd"] = _annual(monthly)
        option["annual_multiplier_applied"] = True
        ranked.append(option)
    return ranked


def enrich_option(
    option: Optional[Mapping[str, Any]],
    rates: Any = None,
) -> Dict[str, Any]:
    """Attach the computed saving levers to ONE option (a copy is returned).

    Renders nothing and queries nothing: the levers are derived from the option's
    own rendered files and normalized parameters against ``rates`` (built by
    :func:`services.pricing.levers.build_rate_table` when omitted). An option
    persisted WITHOUT its artifacts therefore yields ``[]`` plus an explanatory
    ``levers_note`` - absence of evidence is reported, never papered over with a
    generic tip.
    """
    enriched = _clone_option(option or {})
    files = enriched.get("files")
    params = enriched.get("params")

    if not isinstance(files, Mapping) or not files:
        enriched["levers"] = []
        enriched["levers_note"] = (
            "rendered artifacts unavailable for this option - levers need the "
            "infrastructure text to inspect"
        )
        return enriched

    try:
        normalized = params if isinstance(params, Mapping) else {}
        enriched["levers"] = aggregate_levers(files, normalized, None, rates)
        enriched.pop("levers_note", None)
    except Exception as exc:  # noqa: BLE001 - a lever crash is not a lost proposal
        logger.warning("lever aggregation failed for %s: %s", enriched.get("id"), exc)
        enriched["levers"] = []
        enriched["levers_error"] = str(exc)
    return enriched


def rank_and_enrich(
    options: Optional[Sequence[Mapping[str, Any]]],
    rates: Any = None,
) -> List[Dict[str, Any]]:
    """Rank, then annotate. NEVER raises: degradation is data, not an exception.

    Used by :meth:`services.architect.agent.ArchitectAgent.propose`, where a
    costing nicety must not be capable of killing a proposal. On failure the
    options come back in their ORIGINAL order with ``ranking_error`` recorded.
    """
    originals = list(options or [])
    try:
        ranked = rank_options(originals)
    except Exception as exc:  # noqa: BLE001
        logger.warning("cost ranking failed (%s); keeping fit order", exc)
        ranked = [_clone_option(option) for option in originals]
        for index, option in enumerate(ranked):
            option.setdefault("rank", index + 1)
            option["annual_multiplier_applied"] = False
            option["ranking_error"] = str(exc)

    for option in ranked:
        try:
            decorated = enrich_option(option, rates)
        except Exception as exc:  # noqa: BLE001
            option["levers"] = []
            option["levers_error"] = str(exc)
            continue
        option.update(decorated)
    return ranked


__all__ = [
    "ANNUAL_MULTIPLIER",
    "ANNUAL_PLACES",
    "BADGE_BEST_MATCH",
    "BADGE_CHEAPEST",
    "BADGE_FASTEST_DELIVERY",
    "BADGE_LOWEST_OPS",
    "BADGE_MOST_RESILIENT",
    "COST_RANK_NOTE_UNPRICED",
    "RESILIENCE_SIGNALS",
    "VARIANT_BADGES",
    "enrich_option",
    "rank_and_enrich",
    "rank_options",
    "variant_signals",
]
