# SPDX-License-Identifier: MPL-2.0
"""Turning a drift VERDICT into drift EVENTS (EVOLUTION-PLAN F2.5).

Migration 021 promised this division of labour in writing: ``drift_scans`` keeps
what the runner REPORTED (one flat row per probe, exit code and all), and F2.5
owns what it MEANT. This module is that translation layer, and it splits along
the same seam as :mod:`services.drift.scheduler` - PURE parsing that any test can
exercise with a string const, and PERSISTENCE that must never break a probe.

PUBLIC SURFACE
==============

======================================================  ==============================
:func:`parse_plan_diff`                                 Plan TEXT -> resources+deltas.
:func:`severity_for_action`                             Action+volume -> rank label.
:coroutine:`record_events_for_scan`                     Write one scan's events.
======================================================  ==============================

THE ONE INVARIANT WORTH GUARDING: RECORDING NEVER LOSES A VERDICT
------------------------------------------------------------------
A scan that came back ``drift_detected`` KNOWS something differs. If the plan
text is truncated, garbled, or from a provider whose output this parser does not
recognise, the honest response is not silence - it is ONE AGGREGATE EVENT with a
NULL ``resource_address``. Silence would make "we could not attribute it"
indistinguishable from "nothing drifted", which is the single most expensive
confusion a monitoring system can offer. Aggregation is the floor; attribution
is the bonus.

SECOND INVARIANT: IDEMPOTENCE IS CHEAPER THAN CLEVERNESS
---------------------------------------------------------
Scans are RETRIED (broker redelivery, a crashed worker, an operator pressing the
button twice). Events are immutable FACTS about one observation, so the writer
refuses to write a second batch for a ``scan_id`` it has already normalized.
Without that guard a flaky worker would triple every finding and make severity
counts meaningless.

THIRD INVARIANT: NOTHING HERE MAY RAISE
----------------------------------------
Same doctrine as the scheduler: the probe already spent six minutes contacting
every remote object it manages and wrote its verdict to the ledger. Losing the
NORMALIZATION must not retroactively invalidate the observation, so every DB
fault is logged and swallowed, and the count written is returned instead.

WHAT IS DELIBERATELY NOT DONE
------------------------------
* No type inference on diff values. Plans print ``"80"`` for one attribute and
  ``80`` for another depending on the schema; coercing would fabricate precision
  the tool never offered. Strings in, strings stored.
* No JSON-plan machinery. Parsing ``tofu show -json`` is the proper long-term
  answer to text scraping, but it needs a new runner command and a state round
  trip; the ``attribute_diff`` column already accepts that payload shape when it
  arrives (follow-up ticket, see the migration docstring).
* No cross-source intelligence. ``source`` exists so other producers can
  contribute rows; F2.7 exercised that promise by wiring configuration
  management in (:mod:`services.drift.cm_events` writes ``chef`` / ``puppet`` /
  ``ansible`` rows through the SAME ``_event_params``/``_INSERT_EVENT_SQL``
  pair, flagged ``advisory_only`` when the tool merely simulated). Layer A
  stays the ``tofu`` producer and is unaffected by any of it. Card P4.1 adds
  the ``component_id`` / ``target_refs`` correlation columns (migration 059)
  that Layer B now populates; READING them downstream (the unified,
  component-grouped inbox) is P4.2 and deliberately not done here.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Mapping, Optional, Sequence

from services.drift.scheduler import (
    CLASSIFICATION_DRIFT_DETECTED,
    SAFE_NAME_RE,
    STATUS_COMPLETED,
    _as_utc,
    _execute_write,
    _row_mapper,
    _rows,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Vocabulary (mirrored by migration 033 and routers/drift.py)
# ---------------------------------------------------------------------------

#: Producer label for THIS module's rows. Since F2.7 the column also carries
#: ``chef`` / ``puppet`` / ``ansible`` (written by
#: :mod:`services.drift.cm_events`) - one table, several producers, which is
#: exactly what the column was created for.
SOURCE_TOFU = "tofu"

#: Ranked attention labels, LOWEST FIRST. Order matters: the volume bump walks
#: this tuple, so "one notch hotter" is definitional rather than hardcoded.
SEVERITY_LEVELS: Sequence[str] = ("low", "medium", "high", "critical")

#: Operator-triage states, in lifecycle order. Mirrors the router's transition
#: guards and the frontend badge colours. ``accepted`` is a TERMINAL closure
#: sibling of ``resolved``: the drift was intentional, and the judgement is
#: recorded in the resolved_* audit columns rather than fixed. ``waived`` mutes
#: an event (optionally until ``waiver_expires_at``) and ``dismissed`` throws it
#: away - both reuse the resolved_* audit columns like ``accepted`` does, and
#: neither needs a schema CHECK: ``status`` has carried no constraint since 034.
EVENT_STATUSES: Sequence[str] = (
    "open",
    "acknowledged",
    "snoozed",
    "resolved",
    "accepted",
    "waived",
    "dismissed",
)

#: Neutral rank for an event whose action is unknown or absent (the aggregate
#: fallback). Medium is the honest middle: louder than routine, quieter than
#: destructive, and - unlike 'low' - never dismissed unread.
DEFAULT_SEVERITY = "medium"

#: How many attributes moving at once counts as "more than a tweak". Ten is the
#: point where a diff stops being a typo fix and starts being a redesign; the
#: threshold bumps ONE notch rather than jumping to critical, because volume
#: alone does not prove impact.
LARGE_CHANGE_THRESHOLD = 10

#: Base rank per action. Destruction outranks modification outranks creation
#: because reversibility, not frequency, is what makes drift urgent.
BASE_SEVERITY_BY_ACTION: Dict[str, str] = {
    "replace": "critical",
    "delete": "high",
    "update": "medium",
    "create": "low",
}

#: OpenTofu/Terraform plan verbs -> the compact action vocabulary stored in
#: ``drift_events.action``. Keys are the EXACT phrases the CLI prints.
ACTION_BY_PLAN_VERB: Dict[str, str] = {
    "created": "create",
    "updated in-place": "update",
    "destroyed": "delete",
    "replaced": "replace",
    # Refresh-only "changed outside of OpenTofu" phrasings (plan -refresh-only):
    "deleted": "delete",
    "removed": "delete",
    "changed": "update",
}


# ---------------------------------------------------------------------------
# Plan-output grammars (best-effort TEXT scraping - see module docstring)
# ---------------------------------------------------------------------------

#: ``  # aws_instance.web will be updated in-place`` - one per resource block.
#:
#: Two deliberate relaxations over a textbook grammar, both paid for by real
#: output: addresses carry BRACKETED INDICES (``aws_subnet.public["a"]``,
#: ``aws_instance.web[0]``), so the address is read as "whatever non-space run
#: precedes ``will be``" instead of a word-character class; and a replacement is
#: announced as ``must be replaced``, not ``will be replaced``. Missing either
#: would silently drop exactly the most destructive findings. Indentation is
#: OPTIONAL (``[ \t]*``) because the runner hands back a STRIPPED tail: the
#: first surviving line arrives flush-left, and demanding two leading spaces
#: there would discard the very first resource of every plan.
_RESOURCE_HEADER_RE = re.compile(
    r"^[ \t]*# (?P<address>\S.*?) (?:"
    r"(?:will|must) be (?P<verb>created|updated in-place|destroyed|replaced)"
    r"|has been (?P<verb_past>deleted|removed)"
    r"|has (?P<verb_drift>changed)"
    r")\s*$"
)

#: ``  ~ instance_type: "t3.small" => "t3.medium"`` - one per changed attribute.
#: Padding after the tilde and colon varies between releases, and attribute
#: names may carry an index; the value split is GREEDY so a value that itself
#: contains ``=>`` still lands whole on the left-hand side.
_ATTRIBUTE_RE = re.compile(
    r"^[ \t]*~\s+(?P<attribute>[\w.-]+(?:\[[^\]]*\])?):\s*"
    r"(?P<before>.*)\s+=>\s+(?P<after>.*)$"
)

#: Refresh-only "Objects have changed outside of OpenTofu" deltas use a
#: DIFFERENT shape from the full-plan ``~ attr: before => after``: a marker
#: (``-`` removed / ``+`` added / ``~`` changed), an ``=`` separator and a thin
#: ``->`` arrow, e.g. ``- billing_mode = "PAY_PER_REQUEST" -> null``. The drift
#: probe runs ``plan -refresh-only``, so THIS is the shape external drift
#: actually arrives in; missing it dropped every attribute delta.
_ATTRIBUTE_DRIFT_RE = re.compile(
    r"^[ \t]*[-+~]\s+(?P<attribute>[\w.-]+(?:\[[^\]]*\])?)\s*=\s*"
    r"(?P<before>.*)\s*->\s*(?P<after>.*)$"
)

#: Quotes the CLI wraps scalars in. Stripped for readability, never interpreted.
_QUOTES = ('"', "'", "`")


# ---------------------------------------------------------------------------
# Statement shapes (named placeholders; column-explicit for positional rows)
# ---------------------------------------------------------------------------

_COUNT_EVENTS_FOR_SCAN_SQL = (
    "SELECT COUNT(*) FROM drift_events WHERE scan_id = %(scan_id)s"
)

#: ``org_id`` (T1 mission D-1, migration 042) rides the SAME tenant anchor as
#: ``project_id`` and is resolved ONCE upstream by the scheduler/CM recorder via
#: :func:`db.tenant_scope.lookup_org_for_project` - this module never queries
#: for it, so normalization adds no round trip. NULL stays NULL: an unattributed
#: row is invisible to org readers by design (fail-closed on reads).
# Card P4.1 appended ``component_id`` + ``target_refs`` (migration 059): the
# Layer-B correlation keys. ``%(target_refs)s::jsonb`` mirrors the JSONB named-
# param precedent in ``cm_stages._INSERT_BINDING_SQL`` (a NULL param binds as
# NULL::jsonb). Both default to NULL at every call site that predates the card.
_INSERT_EVENT_SQL = (
    "INSERT INTO drift_events (id, workspace_id, project_id, source, scan_id, "
    "resource_address, action, attribute_diff, severity, status, detected_at, "
    "created_at, updated_at, advisory_only, org_id, component_id, target_refs) "
    "VALUES (%(id)s, %(workspace_id)s, "
    "%(project_id)s, %(source)s, %(scan_id)s, %(resource_address)s, %(action)s, "
    "%(attribute_diff)s, %(severity)s, %(status)s, %(detected_at)s, "
    "%(created_at)s, %(updated_at)s, %(advisory_only)s, %(org_id)s, "
    "%(component_id)s, %(target_refs)s::jsonb)"
)


# ---------------------------------------------------------------------------
# PURE parsing (no I/O - unit-tested with string constants only)
# ---------------------------------------------------------------------------


def _clean_scalar(text: str) -> str:
    """Strip padding and wrapping quotes; KEEP the value a string.

    Type inference is deliberately absent: ``"80"`` and ``80`` are both plausible
    renderings of the same port number, and rewriting either would assert
    knowledge the plan output does not carry.
    """
    cleaned = str(text or "").strip()
    while len(cleaned) >= 2 and cleaned[0] in _QUOTES and cleaned[-1] == cleaned[0]:
        cleaned = cleaned[1:-1].strip()
    return cleaned


def parse_plan_diff(plan_output: Optional[str]) -> List[Dict[str, Any]]:
    """Harvest ``(resource, action, attribute deltas)`` from plan TEXT.

    Best effort BY DESIGN. OpenTofu's human-readable plan is not a contract:
    indentation shifts between versions, providers annotate freely, and the
    runner only retains a truncated tail (``StageResult.stdout_tail``). So this
    recognises the two shapes that carry meaning and ignores everything else:

    * ``# <address> will be created|updated in-place|destroyed|replaced`` opens
      a resource block and fixes its action;
    * ``~ <attribute>: <before> => <after>`` inside that block is one delta.

    Returns ``[]`` for ``None``, empty or wholly unparsable input - the CALLER
    decides what "nothing attributable" means (here: one aggregate event). Never
    raises: a scraper that crashes takes the whole drift lane down with it.
    """
    if not plan_output or not isinstance(plan_output, str):
        return []

    entries: List[Dict[str, Any]] = []
    current: Optional[Dict[str, Any]] = None
    try:
        for line in plan_output.splitlines():
            header = _RESOURCE_HEADER_RE.match(line)
            if header is not None:
                verb = (
                    header.group("verb")
                    or header.group("verb_past")
                    or header.group("verb_drift")
                )
                current = {
                    "resource_address": header.group("address").strip(),
                    "action": ACTION_BY_PLAN_VERB.get(verb),
                    "changes": [],
                }
                entries.append(current)
                continue
            if current is None:
                continue  # preamble/footer chatter belongs to no resource
            attribute = _ATTRIBUTE_RE.match(line) or _ATTRIBUTE_DRIFT_RE.match(line)
            if attribute is not None:
                current["changes"].append(
                    {
                        "attribute": attribute.group("attribute").strip(),
                        "before": _clean_scalar(attribute.group("before")),
                        "after": _clean_scalar(attribute.group("after")),
                    }
                )
    except Exception as exc:  # noqa: BLE001 - a scraper degrades, it does not crash
        logger.debug("parse_plan_diff abandoned mid-scan: %s", exc)

    # Drop blocks whose address went missing (cannot happen with the regex above,
    # but an entry nobody can navigate to is not an event).
    return [entry for entry in entries if entry.get("resource_address")]


def _raise_one_notch(severity: str) -> str:
    """Move one step up :data:`SEVERITY_LEVELS`, stopping at ``critical``."""
    try:
        index = SEVERITY_LEVELS.index(severity)
    except ValueError:
        return DEFAULT_SEVERITY
    return SEVERITY_LEVELS[min(index + 1, len(SEVERITY_LEVELS) - 1)]


def severity_for_action(action: Optional[str], change_count: int = 0) -> str:
    """Rank an event by KIND first, VOLUME second (heuristic, documented as such).

    ``replace`` destroys and recreates, so it is critical; ``delete`` is
    irreversible from the platform's side, so high; ``update`` is the everyday
    case, medium; ``create`` is additive, low. Unknown actions land on medium -
    the aggregate fallback must not be dismissible by default.

    Volume then bumps ONE notch when ten or more attributes moved: a hundred
    fields changing is a different kind of news than one, but volume alone does
    not prove blast radius, so it escalates modestly and caps at ``critical``.
    Callers wanting determinism can pin the value themselves; nothing downstream
    treats this label as a measurement.
    """
    base = BASE_SEVERITY_BY_ACTION.get(str(action or "").strip().lower(), DEFAULT_SEVERITY)
    try:
        count = int(change_count)
    except (TypeError, ValueError):
        count = 0
    if count >= LARGE_CHANGE_THRESHOLD:
        return _raise_one_notch(base)
    return base


# ---------------------------------------------------------------------------
# Persistence (contained: every fault is logged, never raised)
# ---------------------------------------------------------------------------


async def _read(adapter: Any, sql: str, params: Dict[str, Any]) -> List[Any]:
    """Run a READ through whichever verb the adapter exposes (may raise)."""
    runner = getattr(adapter, "execute_query", None) or getattr(adapter, "execute_command", None)
    if runner is None:
        raise RuntimeError("adapter exposes neither execute_query nor execute_command")
    result = runner(sql, params)
    if hasattr(result, "__await__"):
        result = await result
    return _rows(result)


def _extract_count(row: Any) -> int:
    """Read a ``COUNT(*)`` cell out of whatever shape the driver returned."""
    if row is None:
        return 0
    value: Any = row
    if isinstance(row, Mapping):
        value = row.get("count")
        if value is None:
            value = next(iter(row.values()), None)
    elif isinstance(row, (list, tuple)):
        value = row[0] if row else None
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


async def _already_normalized(db: Any, scan_id: Optional[str]) -> bool:
    """True when this scan's events are already in the table.

    The dedupe guard. Scans are retried routinely and events are immutable
    facts, so a second batch for the same ``scan_id`` would inflate every count
    an operator reads. A scan with no id cannot be deduplicated - the caller
    simply proceeds (better duplicated-than-lost is NOT the trade here; without
    an id there is nothing to correlate, and the ledger row is the correlation).
    """
    if not scan_id:
        return False
    rows = await _read(db, _COUNT_EVENTS_FOR_SCAN_SQL, {"scan_id": scan_id})
    mapper = _row_mapper(("count",))
    return _extract_count(mapper(rows[0]) if rows else None) > 0


def _event_params(
    *,
    workspace_id: str,
    project_id: Optional[str],
    scan_id: Optional[str],
    detected_at: datetime,
    created_at: datetime,
    resource_address: Optional[str],
    action: Optional[str],
    changes: Sequence[Mapping[str, Any]],
    severity: Optional[str] = None,
    source: str = SOURCE_TOFU,
    advisory_only: bool = False,
    org_id: Optional[str] = None,
    component_id: Optional[str] = None,
    target_refs: Optional[Any] = None,
) -> Dict[str, Any]:
    """Assemble ONE ``drift_events`` insert payload.

    ``attribute_diff`` serialises to JSON only when there ARE deltas: an empty
    array would advertise "compared, nothing changed" about a resource that
    demonstrably did change, whereas NULL says "attributed, not detailed".

    Both knobs default to the Layer-A posture so every pre-F2.7 call site stays
    byte-for-byte identical: ``source`` is ``tofu`` and ``advisory_only`` is
    FALSE (a plan output is EVIDENCE, not a simulation). Configuration-
    management producers (:mod:`services.drift.cm_events`) pass the other half
    of each vocabulary.

    Card P4.1 correlation keys follow the same posture: ``component_id`` /
    ``target_refs`` default to NULL so every pre-P4.1 call site stays byte-for-
    byte identical; only the Layer-B recorder passes them (from the binding's
    inventory snapshot), and ``target_refs`` serialises to JSON only when
    present - NULL says "not derivable", exactly like an absent
    ``attribute_diff``.
    """
    return {
        "id": uuid.uuid4().hex,
        "workspace_id": workspace_id,
        "project_id": project_id or None,
        "source": source or SOURCE_TOFU,
        "scan_id": scan_id or None,
        "resource_address": resource_address,
        "action": action,
        "attribute_diff": json.dumps(list(changes)) if changes else None,
        "severity": severity
        or severity_for_action(action, len(changes)),
        "status": "open",
        "detected_at": detected_at,
        "created_at": created_at,
        "updated_at": created_at,
        "advisory_only": bool(advisory_only),
        "org_id": org_id or None,
        # P4.1 correlation (migration 059): NULL unless the caller derived it.
        "component_id": component_id or None,
        "target_refs": json.dumps(target_refs) if target_refs else None,
    }


async def record_events_for_scan(
    *,
    db: Any,
    scan: Mapping[str, Any],
    plan_output: Optional[str],
) -> int:
    """Normalize ONE persisted scan into ``drift_events``; returns rows written.

    ``scan`` is the summary dict :func:`~services.drift.scheduler.scan_one_workspace`
    returns, enriched with ``scan_id`` and ``finished_at``. Only a COMPLETED
    ``drift_detected`` verdict qualifies: an ``in_sync`` probe found nothing to
    explain, and a ``failed`` probe found nothing trustworthy to explain.

    Writes one row PER ATTRIBUTED RESOURCE, or - when the plan text yielded
    nothing - exactly ONE aggregate event, because a recorded verdict must never
    evaporate for lack of punctuation. Idempotent per ``scan_id``. Swallows every
    database fault and reports how many rows actually landed: the observation in
    ``drift_scans`` already happened, and losing its annotation is not a reason
    to fail the probe that produced it.
    """
    record: Dict[str, Any] = dict(scan or {})
    classification = str(record.get("classification") or "")
    status = str(record.get("status") or "")
    if classification != CLASSIFICATION_DRIFT_DETECTED or status != STATUS_COMPLETED:
        logger.debug(
            "no drift events for scan %s: classification=%s status=%s",
            record.get("scan_id"),
            classification or "?",
            status or "?",
        )
        return 0

    workspace_id = str(record.get("workspace_id") or "").strip()
    if not workspace_id or not SAFE_NAME_RE.fullmatch(workspace_id):
        # Same traversal defence the scheduler applies: an event row naming a
        # sandbox nobody vetted would poison every per-workspace read downstream.
        logger.warning("drift events refused unsafe workspace_id %r", workspace_id)
        return 0

    if db is None:
        logger.debug("drift events for %s not recorded: no database adapter", workspace_id)
        return 0

    scan_id = str(record.get("scan_id") or "").strip() or None
    # DETECTION TIME IS THE PROBE'S, not ours: a normalizer running late (or on a
    # retry) must not age findings that already occurred.
    detected_at = _as_utc(record.get("finished_at")) or datetime.now(timezone.utc)
    created_at = datetime.now(timezone.utc)
    project_id = str(record.get("project_id") or "").strip() or None
    # T1 mission D-1: the scan summary already resolved the tenant anchor
    # (``projects.org_id``); reuse it rather than querying again per event.
    org_id = str(record.get("org_id") or "").strip() or None

    written = 0
    try:
        if await _already_normalized(db, scan_id):
            logger.info("drift events for scan %s already recorded; skipping", scan_id)
            return 0

        entries = parse_plan_diff(plan_output)
        if entries:
            payloads = [
                _event_params(
                    workspace_id=workspace_id,
                    project_id=project_id,
                    scan_id=scan_id,
                    detected_at=detected_at,
                    created_at=created_at,
                    resource_address=entry.get("resource_address"),
                    action=entry.get("action"),
                    changes=entry.get("changes") or (),
                    org_id=org_id,
                )
                for entry in entries
            ]
        else:
            # The aggregate floor: SOMETHING differed (the runner said so with
            # exit code 2), we simply could not attribute it. Severity stays the
            # neutral medium rather than inheriting a guessed action.
            payloads = [
                _event_params(
                    workspace_id=workspace_id,
                    project_id=project_id,
                    scan_id=scan_id,
                    detected_at=detected_at,
                    created_at=created_at,
                    resource_address=None,
                    action=None,
                    changes=(),
                    severity=DEFAULT_SEVERITY,
                    org_id=org_id,
                )
            ]

        for params in payloads:
            await _execute_write(db, _INSERT_EVENT_SQL, params)
            written += 1
    except Exception as exc:  # noqa: BLE001 - the verdict outranks its bookkeeping
        logger.warning(
            "drift events for %s (scan %s) stopped after %s row(s): %s",
            workspace_id,
            scan_id,
            written,
            exc,
        )
        return written

    logger.info(
        "recorded %s drift event(s) for %s (scan %s)%s",
        written,
        workspace_id,
        scan_id,
        "" if entries else " [aggregate]",
    )
    return written
