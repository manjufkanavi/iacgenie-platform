# SPDX-License-Identifier: MPL-2.0
"""Marketplace-publish seam for the recipe gallery (P5.6) - EE CANDIDATE.

MARKETPLACE PUBLISHING IS ENTERPRISE. The core gallery ends at the moderated
row: approve a recipe and it appears in the gallery, full stop. Pushing an
approved recipe OUT to an external marketplace (paid listings, partner
stores, cross-install distribution) is tracked as a promotion candidate in
``ee/README.md`` (§3 candidate backlog) and deliberately has NO core
implementation here.

What lives in core is the SEAM, and only the seam:

* :class:`RecipePublishSink` - the protocol an EE module would implement;
* :func:`set_publish_sink` / :func:`clear_publish_sink` - registration, meant
  to be called from EE bootstrap code (``ee/`` imports core, never the
  reverse - see the dependency-direction invariant in ``ee/README.md`` §2);
* :func:`notify_approved` - the single call site the moderation flow uses.

With no sink registered (every Community installation) :func:`notify_approved`
is a logged no-op: the core never phones home, never fails because an
enterprise capability is absent, and never pretends a publish happened.

Entitlement (F9.4 grants carrying the marketplace feature) is checked by the
EE registrant INSIDE its sink, not here - core stays ignorant of licences.
"""

from __future__ import annotations

import logging
from typing import Any, Mapping, Optional, Protocol, runtime_checkable

logger = logging.getLogger(__name__)


@runtime_checkable
class RecipePublishSink(Protocol):
    """Destination for APPROVED gallery recipes (implemented in ``ee/``).

    Implementations receive the fully-hydrated recipe row (dict) exactly as
    the gallery stores it. ``publish`` must be idempotent per recipe id -
    re-approvals and retries are ordinary events - and must RAISE on failure
    so the caller can surface it; swallowing errors here would let a listing
    silently vanish.
    """

    def publish(self, recipe: Mapping[str, Any]) -> None:  # pragma: no cover - protocol
        ...


_registered_sink: Optional[RecipePublishSink] = None


def set_publish_sink(sink: RecipePublishSink) -> None:
    """Register the EE marketplace sink (called from EE bootstrap only)."""
    global _registered_sink
    _registered_sink = sink
    logger.info("recipe marketplace publish sink registered: %s", type(sink).__name__)


def clear_publish_sink() -> None:
    """Drop the registered sink (tests, EE teardown)."""
    global _registered_sink
    _registered_sink = None


def get_publish_sink() -> Optional[RecipePublishSink]:
    """The registered sink, or ``None`` on a Community installation."""
    return _registered_sink


def notify_approved(recipe: Mapping[str, Any]) -> bool:
    """Announce an approved recipe to the marketplace sink, if any.

    Returns ``True`` when a sink accepted the announcement. Failures are
    LOGGED, never raised: the moderation decision that triggered this call
    already succeeded, and a flaky external storefront must not roll back a
    moderator's verdict - reconciliation is the sink's job (idempotent
    publish).
    """
    sink = _registered_sink
    if sink is None:
        # Community edition: the gallery is the product. Nothing to announce.
        logger.debug(
            "recipe %s approved; marketplace publishing unavailable (EE candidate)",
            recipe.get("id"),
        )
        return False
    try:
        sink.publish(dict(recipe))
    except Exception:  # noqa: BLE001 - a storefront outage is not a 500 here
        logger.exception(
            "marketplace publish failed for recipe %s (verdict stands)",
            recipe.get("id"),
        )
        return False
    return True
