# SPDX-License-Identifier: MPL-2.0
"""Unified drift inbox - grouping + causal annotation (card P4.2).

P4.1 (migration 059) started WRITING ``drift_events.component_id`` and
``drift_events.target_refs`` on Layer B (CM) events. This module is the READ
side of that contract, and it is deliberately PURE: no I/O, no SQL, no LLM.
The router fetches rows and candidate infra events; everything here turns
those lists into deterministic metadata.

WHAT THIS MODULE DECIDES
------------------------
1. **Causal annotation** - a Layer B config event E gets an
   ``infra_caused_config_drift`` annotation iff a Layer A (``source='tofu'``)
   event I exists with the SAME ``project_id`` whose ``resource_address``
   matches one of E's ``target_refs`` keys (exact match, or a bracketed
   instance of the base key), detected within ``[E.detected_at - 24h,
   E.detected_at]`` on the PROBE'S CLOCK. When several candidates match, the
   LATEST ``detected_at`` wins (most recent cause), tie-broken by the
   lexicographically greatest id - fully deterministic and independent of
   JSONB key order (JSONB does not preserve insertion order).

   WHY ``detected_at`` AND NOT ``created_at``: repo doctrine makes
   ``detected_at`` the probe's observation time (both recorders copy it from
   the scan/run ``finished_at``) while ``created_at`` is the normalizer's
   wall clock that skews under Celery redelivery. The inbox itself sorts and
   filters by ``detected_at``; the causality window rides the same clock.

2. **Component grouping** - page items are bucketed by
   ``(project_id, component_id)`` (component ids are per-project spec
   concepts and the fleet endpoint can span projects). Each group carries an
   INFRASTRUCTURE lane (Layer A events whose address matches the group's
   target_refs keys, first matching group wins) and a CONFIGURATION lane
   (the correlated events themselves). Lane order preserves the advisory
   ranking: ``(advisory_only ASC, detected_at DESC, id ASC)``.

HONESTY RULES CARRIED FROM THE ROUTER
-------------------------------------
- Every function here is TOLERANT OF JUNK CELLS and never raises: an
  unparsable timestamp, a NULL address or a non-dict ``target_refs`` simply
  yields "no annotation" / "ungrouped". Enrichment must never sink the inbox.
- Annotation is pure METADATA: it never removes, reorders or mutates the
  underlying events, and grouping proceeds regardless of the candidate query.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from functools import cmp_to_key
from typing import Any, Dict, List, Optional

from services.drift.events import SOURCE_TOFU

logger = logging.getLogger(__name__)

#: Causality window on the probe's clock (named constant, NOT env-configurable
#: in v1 - ops may want 48h/7d later; a settings knob is a follow-up, not this
#: card). CLOSED interval: a candidate exactly 24h old still counts.
CAUSAL_WINDOW_HOURS = 24

#: Machine-readable kind of the annotation (frontend keys nothing off prose).
CAUSAL_ANNOTATION_KIND = "infra_caused_config_drift"

#: Human label carried verbatim into the payload and the UI tooltip.
CAUSAL_ANNOTATION_LABEL = "Config drift caused by infra drift"


def _parse_moment(value: Any) -> Optional[datetime]:
    """Tolerant timestamp coercion: datetime, ISO string (Z or offset), naive==UTC.

    Anything else - None, empty string, garbage - is ``None``. Callers treat
    ``None`` as "skip this row", never as "crash".
    """
    if value is None:
        return None
    moment = value
    if isinstance(moment, str):
        text = moment.strip()
        if not text:
            return None
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(moment, datetime):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def infra_address_matches(base_key: Any, address: Any) -> bool:
    """Does a Layer A ``resource_address`` belong to a ``target_refs`` key?

    Exact match, OR a bracketed instance of the base key: ``target_refs`` keys
    are bracket-stripped BASE addresses (migration 059), so
    ``aws_instance.web[0]`` matches key ``aws_instance.web``. Module-prefixed
    selectors match only when declared identically - NO substring/suffix
    heuristics (a false-positive "caused by infra" claim is worse than a miss).
    Junk inputs on either side are ``False``, never an exception.
    """
    key = str(base_key or "").strip()
    addr = str(address or "").strip()
    if not key or not addr:
        return False
    if addr == key:
        return True
    return addr.startswith(key + "[")


def derive_causal_annotations(
    views: List[Dict[str, Any]],
    candidates: List[Dict[str, Any]],
) -> Dict[str, Optional[Dict[str, Any]]]:
    """Map annotatable event ids to their annotation dict (or ``None``).

    ``views`` are shaped event views carrying ``target_refs``; ``candidates``
    are Layer A rows (``id``, ``project_id``, ``resource_address``,
    ``detected_at``; optionally ``source`` - when the key is ABSENT the
    caller's own source filter already applied, e.g. the router's SQL
    ``source = 'tofu'`` predicate; an EXPLICIT wrong source is skipped).
    Returned entries exist for every view with usable ``target_refs`` and
    ``detected_at``; a view with no matching candidate maps to ``None``.
    Views without correlation keys get NO entry (callers default to None).
    """
    annotations: Dict[str, Optional[Dict[str, Any]]] = {}
    try:
        normalized: List[Dict[str, Any]] = []
        for candidate in candidates or []:
            if not isinstance(candidate, dict):
                continue
            source = candidate.get("source")
            # Absent source key = the candidate set was already source-filtered
            # upstream (SQL); an explicit non-tofu source is a contradiction.
            if source is not None and str(source) != SOURCE_TOFU:
                continue
            moment = _parse_moment(candidate.get("detected_at"))
            address = candidate.get("resource_address")
            candidate_id = str(candidate.get("id") or "")
            if moment is None or not address or not candidate_id:
                continue
            normalized.append(
                {
                    "id": candidate_id,
                    "project_id": candidate.get("project_id"),
                    "address": str(address),
                    "detected_at": moment,
                }
            )

        for view in views or []:
            if not isinstance(view, dict):
                continue
            event_id = str(view.get("id") or "")
            if not event_id:
                continue
            refs = view.get("target_refs")
            detected = _parse_moment(view.get("detected_at"))
            project = view.get("project_id")
            if not isinstance(refs, dict) or not refs or detected is None:
                continue
            if not project:
                # Cross-project causality would be fiction; no anchor, no claim.
                annotations[event_id] = None
                continue
            lower = detected - timedelta(hours=CAUSAL_WINDOW_HOURS)
            winner: Optional[Dict[str, Any]] = None
            winner_ref = ""
            for candidate in normalized:
                if str(candidate["project_id"] or "") != str(project):
                    continue
                if not (lower <= candidate["detected_at"] <= detected):
                    continue
                matched_keys = sorted(
                    key for key in refs if infra_address_matches(key, candidate["address"])
                )
                if not matched_keys:
                    continue
                # Latest detection wins; ties break on the greatest id - the
                # same ordering the inbox itself uses, so the choice is stable.
                if winner is None or (candidate["detected_at"], candidate["id"]) > (
                    winner["detected_at"],
                    winner["id"],
                ):
                    winner = candidate
                    winner_ref = matched_keys[0]
            if winner is None:
                annotations[event_id] = None
                continue
            annotations[event_id] = {
                "kind": CAUSAL_ANNOTATION_KIND,
                "label": CAUSAL_ANNOTATION_LABEL,
                "target_ref": winner_ref,
                "infra_event_id": winner["id"],
                "infra_resource_address": winner["address"],
                "infra_detected_at": winner["detected_at"].isoformat(),
                "window_hours": CAUSAL_WINDOW_HOURS,
            }
    except Exception as exc:  # noqa: BLE001 - enrichment never sinks the inbox
        logger.warning("causal annotation derivation degraded: %s", exc)
    return annotations


def _lane_compare(left: Dict[str, Any], right: Dict[str, Any]) -> int:
    """Advisory ranking preserved inside lanes: proven ABOVE advisory, then
    newest first, then id ascending. Deterministic even with junk timestamps."""
    left_advisory = bool(left.get("advisory_only"))
    right_advisory = bool(right.get("advisory_only"))
    if left_advisory != right_advisory:
        return 1 if left_advisory else -1
    left_time = _parse_moment(left.get("detected_at"))
    right_time = _parse_moment(right.get("detected_at"))
    if left_time != right_time:
        if left_time is None:
            return 1  # undated rows sink to the bottom of the lane
        if right_time is None:
            return -1
        return -1 if left_time > right_time else 1
    left_id = str(left.get("id") or "")
    right_id = str(right.get("id") or "")
    if left_id < right_id:
        return -1
    return 1 if left_id > right_id else 0


def build_component_groups(
    views: List[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Group shaped event views by ``(project_id, component_id)``.

    Returns ``{"groups": [...], "ungrouped_event_ids": [...]}`` or ``None``
    when NO item carries a ``component_id`` (legacy pages keep the byte-exact
    ``{items, total}`` envelope). Group ORDER is the first appearance of the
    component in ``items`` (items are detected_at DESC), so the grouping is
    deterministic. Lane classification is by component_id PRESENCE, not by
    source: an infra event joins a group's infrastructure lane only when its
    address matches a target_refs key of that group's config events; an infra
    event matching several groups joins the FIRST matching group (no
    duplication). Everything unmatched lands in ``ungrouped_event_ids``, in
    items order.
    """
    try:
        ordered: List[Dict[str, Any]] = [v for v in views or [] if isinstance(v, dict)]
        groups: "Dict[tuple, Dict[str, Any]]" = {}
        for view in ordered:
            component = view.get("component_id")
            project = view.get("project_id")
            if not component or not project:
                continue
            key = (str(project), str(component))
            if key not in groups:
                groups[key] = {
                    "component_id": str(component),
                    "project_id": str(project),
                    "event_count": 0,
                    "infra_events": [],
                    "config_events": [],
                }
        if not groups:
            return None

        placed_ids: set = set()
        for view in ordered:
            event_id = str(view.get("id") or "")
            component = view.get("component_id")
            project = view.get("project_id")
            if not component or not project:
                continue
            group = groups.get((str(project), str(component)))
            if group is None:
                continue
            group["config_events"].append(view)
            placed_ids.add(event_id)

        # Union of the group's target_refs keys, collected once per group.
        group_keys: Dict[tuple, List[str]] = {}
        for key, group in groups.items():
            keys: List[str] = []
            for view in group["config_events"]:
                refs = view.get("target_refs")
                if not isinstance(refs, dict):
                    continue
                for ref in refs:
                    name = str(ref or "").strip()
                    if name and name not in keys:
                        keys.append(name)
            group_keys[key] = keys

        for view in ordered:
            event_id = str(view.get("id") or "")
            if event_id in placed_ids or view.get("component_id"):
                continue
            if str(view.get("source") or "") != SOURCE_TOFU:
                continue
            address = view.get("resource_address")
            if not address:
                continue
            for key, group in groups.items():
                if any(infra_address_matches(k, address) for k in group_keys[key]):
                    group["infra_events"].append(view)
                    placed_ids.add(event_id)
                    break  # FIRST matching group wins - no duplication

        for group in groups.values():
            group["infra_events"].sort(key=cmp_to_key(_lane_compare))
            group["config_events"].sort(key=cmp_to_key(_lane_compare))
            group["event_count"] = len(group["infra_events"]) + len(group["config_events"])

        ungrouped = [
            str(view.get("id") or "")
            for view in ordered
            if str(view.get("id") or "") not in placed_ids and view.get("id")
        ]
        return {"groups": list(groups.values()), "ungrouped_event_ids": ungrouped}
    except Exception as exc:  # noqa: BLE001 - grouping degrades to "no groups"
        logger.warning("component grouping degraded: %s", exc)
        return None
