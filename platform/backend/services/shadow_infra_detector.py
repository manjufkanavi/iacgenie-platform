# SPDX-License-Identifier: MPL-2.0
"""Layer-B shadow-infrastructure detection: AWS Config inventory vs tofu state (F2.9).

WHAT THIS MODULE OWNS
---------------------
Every other detector in this repository compares something against something it
already KNOWS ABOUT: Layer A replans a workspace and diffs the answer (:mod:`services.drift.scheduler`),
Layer B-CM verifies a node against its manifest (:mod:`services.drift.cm_events`).
None of them can answer the question an operator eventually asks out loud -
*"what is running in my account that nobody declared?"*

Shadow infrastructure is invisible to a plan by construction: ``tofu plan`` only
speaks about resources in STATE, so a console-created security group produces no
drift, no event and no alert - ever. This module closes that hole by PULLING the
AWS Config inventory and correlating it against ``state_addresses`` (migration
036), then promoting every unmatched resource into the SAME ledger the other
producers write: ``drift_events`` (migration 034) with ``source = 'aws_config'``.

PUSH ALREADY EXISTS - THIS IS THE OTHER HALF
--------------------------------------------
:mod:`services.aws_config_relay` ingests Config events PUSHED from a
customer-account Lambda (F7.2). That feed fires on CHANGE, so a resource created
six months ago and never touched since never appears in it. A complete baseline
needs a PULL. The two are complementary, not redundant: push is real-time
alerts, pull is the comprehensive audit - and both write the same table.

FOUR RULES THIS MODULE REFUSES TO BREAK
---------------------------------------
1. NO CREDENTIALS IS AN EMPTY RESULT, NOT A TRACEBACK. Shadow detection is an
   OPTIONAL feature (``monitoring_schedules.layers_enabled.layer_b`` defaults
   OFF, migration 021). A deployment that never granted Config permissions must
   get ``shadow_count == 0`` and a warning, never a 500 from a beat task.
2. UNKNOWABLE STATE WITHHOLD FINDINGS. When ``state_addresses`` cannot be read,
   :func:`_load_state_cloud_ids` returns ``None`` and NOTHING is reported as
   shadow. Guessing the other way - treating "I could not look up your state" as
   "your entire estate is undeclared" - would bury an operator under thousands of
   high-severity events on the first night and permanently discredit the inbox.
   Contrast the LEGITIMATE empty table (brand-new sandbox): the query SUCCEEDED
   with zero rows, so everything really is shadow, and that is reported.
3. THE PLATFORM WRITES NOTHING INTO AWS. Read-only verbs only
   (``config:ListDiscoveredResources``); no tag writes, no recorder toggles, no
   remediation. Detecting shadow infrastructure is not a licence to mutate the
   account that owns it.
4. ABSENCE IS INFORMATION, SO SNAPSHOTS ACCUMULATE. Every pull appends a
   ``shadow_infra_snapshots`` row (migration 040) - including failed ones. A scan
   that vanishes without a trace is indistinguishable from a scan that never ran,
   and "when did we last look?" is the first question this feature must answer.

WHY RESULTS LIVE IN MEMORY BETWEEN THE TWO HALVES
-------------------------------------------------
:func:`discover_shadow_resources` and :func:`reconcile_shadow_findings` are
called back-to-back by one worker task (see ``celery_worker.shadow_infra_detect``).
Persisting every discovered resource just to re-read it milliseconds later would
inflate the database with configuration blobs nobody queries, so discoveries are
held in a bounded in-process buffer (:data:`_DISCOVERY_BUFFER`) keyed by
``snapshot_id``. The DURABLE artefact is the snapshot row plus the promoted
events; a worker restarted mid-flight loses only the ability to reconcile that
one scan, and the next pull reproduces it.

OUT OF SCOPE
------------
Cross-account aggregators, per-project STS assumption (the credential ladder is
described in ``platform/docs/SHADOW-INFRA.md``) and any automatic cleanup of what
is found. Tag-based fuzzy correlation beyond exact id/ARN matching is likewise
deferred: a heuristic that guesses an identity is how a legitimate resource ends
up deleted by a remediation loop pointed at the wrong object.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from services.drift.events import (
    DEFAULT_SEVERITY,
    _INSERT_EVENT_SQL,
    _event_params,
)
from services.drift.scheduler import SAFE_NAME_RE, _as_utc, _execute_write
from services.state_addresses import _adapter, _query, _row_as_dict, _rows_of

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

#: Producer label for the rows this module promotes. Mirrors the comment in
#: :mod:`services.drift.events` that predicted exactly this arrival: one table,
#: several producers, which is what the ``source`` column was created for.
SOURCE_AWS_CONFIG = "aws_config"

#: Rank assigned to every shadow finding. HIGH, not critical: an undeclared
#: resource is a governance failure with no proven impact, and burning the top
#: rank on it would desensitise operators to replacements and deletions that
#: genuinely hurt. ``critical`` stays reserved for destruction.
SHADOW_SEVERITY = "high"

#: Snapshot lifecycle, mirroring the DDL comment in migration 040.
SNAPSHOT_RUNNING = "running"
SNAPSHOT_COMPLETED = "completed"
SNAPSHOT_FAILED = "failed"

#: Region consulted when the caller names none.
DEFAULT_REGION = "us-east-1"

#: Types swept by default: the four resource families where an undeclared object
#: is both COMMON (console clicks, break-fix experiments) and EXPENSIVE (public
#: buckets, world-open security groups, long-lived IAM users). Deliberately a
#: short list - widening it is a policy decision, not a code change.
DEFAULT_RESOURCE_TYPES: Tuple[str, ...] = (
    "AWS::EC2::Instance",
    "AWS::IAM::User",
    "AWS::EC2::SecurityGroup",
    "AWS::S3::Bucket",
)

#: Environment knobs (documented in ``platform/backend/.env.example``).
ENV_REGION = "AWS_DEFAULT_REGION"
ENV_MAX_RESULTS_PER_PAGE = "SHADOW_INFRA_MAX_RESULTS_PER_PAGE"
ENV_TIMEOUT_SECONDS = "SHADOW_INFRA_TIMEOUT_SECONDS"

DEFAULT_MAX_RESULTS_PER_PAGE = 500
MIN_MAX_RESULTS_PER_PAGE = 1
MAX_MAX_RESULTS_PER_PAGE = 1000

#: Whole-scan budget. A Config pull is a courtesy to a shared API, not a bulk
#: export job; exceeding the deadline abandons pagination with what it has.
DEFAULT_TIMEOUT_SECONDS = 300.0
MIN_TIMEOUT_SECONDS = 5.0
MAX_TIMEOUT_SECONDS = 3600.0

#: Hard ceilings. Pagination is unbounded in principle and the estate can be ten
#: thousand resources deep; without these a fat account turns one beat task into
#: an OOM. Truncation is DISCLOSED in the result rather than hidden.
MAX_INVENTORY_RESOURCES = 5000
MAX_PAGES_PER_TYPE = 40

#: How many parsed resources one discovery keeps for reconciliation.
MAX_BUFFERED_RESOURCES = 5000

#: Snapshots retained in the in-process buffer (newest wins). Thirty comfortably
#: covers a worker draining a backlog without pinning megabytes indefinitely.
DISCOVERY_BUFFER_SIZE = 32

#: Substrings that mark a configuration field as SECRET-BEARING. Anything whose
#: lower-cased name contains one is DROPPED from the sanitized subset: the drift
#: inbox renders ``attribute_diff`` verbatim, and a private key pasted into a
#: tag-like field would otherwise be published to everybody with inbox access.
_SENSITIVE_FIELD_FRAGMENTS: Tuple[str, ...] = (
    "password",
    "passwd",
    "secret",
    "token",
    "apikey",
    "api_key",
    "privatekey",
    "private_key",
    "credential",
    "accesskey",
    "access_key",
    "certificate",
    "certblob",
    "sshkey",
    "ssh_public_key_material",
    "keystore",
)

#: Scalar configuration fields kept per resource (bounding the payload).
MAX_CONFIGURATION_FIELDS = 12

#: Longest string value copied into the sanitized subset.
MAX_CONFIGURATION_VALUE_LENGTH = 200

#: Attempts spent on a throttled Config page before giving up on that type.
THROTTLE_ATTEMPTS = 3

#: First backoff pause in seconds; doubled per attempt (1s, 2s, 4s).
THROTTLE_BACKOFF_SECONDS = 1.0

#: Maximum backoff pause, so one stubborn type cannot stall a whole scan.
THROTTLE_BACKOFF_CAP_SECONDS = 8.0

#: Error substrings that mean "slow down" rather than "stop asking".
_THROTTLE_MARKERS: Tuple[str, ...] = (
    "throttl",
    "ratelimit",
    "rate exceeded",
    "too many requests",
    "requestthrottled",
    "slowdown",
)

#: Names tried, in order, when reading an identifier out of a Config payload.
#: AWS has shipped three spellings across ListDiscoveredResources,
#: BatchGetResourceConfigurationItems and hand-written fixtures; accepting all
#: three costs nothing and rejects nothing real.
_RESOURCE_ID_KEYS: Tuple[str, ...] = ("resourceId", "resource_id", "ResourceId", "id")
_RESOURCE_TYPE_KEYS: Tuple[str, ...] = ("resourceType", "resource_type", "ResourceType")
_RESOURCE_ARN_KEYS: Tuple[str, ...] = ("arn", "Arn", "resourceArn", "resource_arn")
_CREATION_TIME_KEYS: Tuple[str, ...] = (
    "resourceCreationTime",
    "creationTime",
    "creation_time",
    "createdTime",
)
_TAG_KEYS: Tuple[str, ...] = ("tags", "Tags")

#: Wrapper keys Config nests the interesting payload under, outermost first.
_WRAPPER_KEYS: Tuple[str, ...] = (
    "additionalAttributes",
    "additional_attributes",
    "configuration",
    "Configuration",
    "configurationItem",
)


# ---------------------------------------------------------------------------
# Statement shapes (named placeholders; column-explicit for positional rows)
# ---------------------------------------------------------------------------

#: Identity columns of ``state_addresses`` (migration 036). Read-only here: this
#: feature never writes the dictionary it correlates against.
_STATE_IDENTITIES_SQL = (
    "SELECT cloud_id, arn FROM state_addresses WHERE workspace_id = %(workspace_id)s"
)

#: Append-only snapshot row. ``ON CONFLICT (id)`` keeps the INSERT-before-the-API
#: / UPDATE-after-it dance to ONE statement shape: the counters stay COALESCEd so
#: a completing scan can never blank a figure an earlier write already knew.
#: ``org_id`` (T1 mission D-1, migration 042) is resolved once per scan from the
#: attribution project's ``projects.org_id`` and INSERTED only - it is immutable
#: per snapshot, so the ON CONFLICT guard deliberately does NOT touch it.
_UPSERT_SNAPSHOT_SQL = (
    "INSERT INTO shadow_infra_snapshots (id, workspace_id, project_id, "
    "scan_started_at, scan_finished_at, total_resources, matched_resources, "
    "shadow_resources, status, error_detail, created_at, updated_at, org_id) "
    "VALUES (%(id)s, %(workspace_id)s, %(project_id)s, %(scan_started_at)s, "
    "%(scan_finished_at)s, %(total_resources)s, %(matched_resources)s, "
    "%(shadow_resources)s, %(status)s, %(error_detail)s, %(created_at)s, "
    "%(updated_at)s, %(org_id)s) "
    "ON CONFLICT (id) DO UPDATE SET "
    "scan_finished_at = EXCLUDED.scan_finished_at, "
    "total_resources = COALESCE(EXCLUDED.total_resources, shadow_infra_snapshots.total_resources), "
    "matched_resources = COALESCE(EXCLUDED.matched_resources, shadow_infra_snapshots.matched_resources), "
    "shadow_resources = COALESCE(EXCLUDED.shadow_resources, shadow_infra_snapshots.shadow_resources), "
    "status = EXCLUDED.status, "
    "error_detail = EXCLUDED.error_detail, "
    "updated_at = EXCLUDED.updated_at"
)

#: Lineage guard, mirroring ``services.drift.events._already_normalized``: a
#: reconciled snapshot must not promote the same findings twice.
_COUNT_EVENTS_FOR_SNAPSHOT_SQL = (
    "SELECT COUNT(*) FROM drift_events WHERE scan_id = %(snapshot_id)s"
)

#: Cross-scan dedupe: is this resource STILL an unresolved shadow finding? The
#: resource id travels inside ``attribute_diff`` (there is no terraform address
#: to key on), so the probe matches the quoted identifier. Wildcards are escaped
#: by :func:`_escape_like` before interpolation into the PATTERN (the value
#: itself is still bound by name).
_COUNT_SHADOW_DUPLICATES_SQL = (
    "SELECT COUNT(*) FROM drift_events "
    "WHERE workspace_id = %(workspace_id)s AND source = %(source)s "
    "AND status <> 'resolved' AND attribute_diff LIKE %(needle)s ESCAPE '\\'"
)


# ---------------------------------------------------------------------------
# Adapter-independent bookkeeping
# ---------------------------------------------------------------------------

#: ``snapshot_id`` -> discovery record, oldest first. Plain dict preserves
#: insertion order in every supported interpreter; eviction is FIFO because the
#: oldest snapshot is also the one least likely to still be reconciling.
_DISCOVERY_BUFFER: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()


def _reset_discovery_buffer() -> None:
    """Empty the in-process buffer (test seam; also handy after a big replay)."""
    _DISCOVERY_BUFFER.clear()


def _buffer_discovery(snapshot_id: str, record: Mapping[str, Any]) -> None:
    """Remember one discovery, evicting the oldest once the buffer is full."""
    if not snapshot_id:
        return
    _DISCOVERY_BUFFER[snapshot_id] = dict(record)
    _DISCOVERY_BUFFER.move_to_end(snapshot_id)
    while len(_DISCOVERY_BUFFER) > DISCOVERY_BUFFER_SIZE:
        _DISCOVERY_BUFFER.popitem(last=False)


def _peek_discovery(snapshot_id: str) -> Optional[Dict[str, Any]]:
    """The buffered discovery for ``snapshot_id``, or ``None``.

    PEEK, not pop: reconciliation is idempotent by design and may legitimately
    run twice over one snapshot (a retried task, an operator pressing the button
    again). Dropping the entry on first read would turn the second call into a
    silent no-op that looks identical to "nothing was shadow".
    """
    record = _DISCOVERY_BUFFER.get(str(snapshot_id or ""))
    return dict(record) if isinstance(record, Mapping) else None


# ---------------------------------------------------------------------------
# PURE helpers (no I/O - unit-tested with dict/string constants only)
# ---------------------------------------------------------------------------


def _clean_text(value: Any) -> str:
    """Trim to a string; containers stringify to ``""`` rather than leaking repr."""
    if value is None or isinstance(value, (dict, list, tuple, set, Mapping)):
        return ""
    return str(value).strip()


def _first_text(source: Mapping[str, Any], keys: Sequence[str]) -> str:
    """First non-blank value among ``keys`` (else ``""``).

    Blank-inclusive-by-accident is the trap avoided here: a payload carrying
    ``"arn": ""`` would otherwise mint an identity that LOOKS real forever.
    """
    for key in keys:
        text = _clean_text(source.get(key))
        if text:
            return text
    return ""


def _unwrap_config_item(item: Mapping[str, Any]) -> Mapping[str, Any]:
    """Dig through Config's wrapper keys to the level carrying the identifiers.

    ``ListDiscoveredResources`` hands back flat ``IdentifiedResourceInfo`` dicts,
    ``BatchGetResourceConfigurationItems`` nests under ``configurationItem``, and
    a timeline response buries the payload in ``additionalAttributes``. Rather
    than teaching callers which envelope arrived, peel wrappers until a level
    actually carries a resource id - and stop peeling when nothing new appears,
    so a pathological nesting cannot spin.
    """
    current: Mapping[str, Any] = item
    for _ in range(len(_WRAPPER_KEYS) + 2):
        if _first_text(current, _RESOURCE_ID_KEYS):
            return current
        nxt: Optional[Mapping[str, Any]] = None
        for key in _WRAPPER_KEYS:
            candidate = current.get(key)
            if isinstance(candidate, Mapping):
                nxt = candidate
                break
        if nxt is None or nxt is current:
            break
        current = nxt
    return current


def _normalize_resource_type(value: Any) -> str:
    """Canonical Config resource type (``AWS::EC2::Instance``) or ``""``.

    Whitespace is collapsed and trimming applied; the SEGMENTS are left alone.
    Rewriting ``AWS::EC2::Instance`` into some prettier local spelling would
    invent a vocabulary of its own, and every later comparison - including the
    one an operator runs against the AWS console - would miss.
    """
    text = _clean_text(value)
    return " ".join(text.split()) if text else ""


def _parse_tags(value: Any) -> Dict[str, str]:
    """Tags from either AWS spelling into one flat ``{key: value}`` mapping.

    Config serialises tags BOTH ways depending on the verb: a JSON object
    (``{"Name": "web"}``) and a list of ``{"Key": .., "Value": ..}`` pairs.
    Non-string values are stringified - a tag value is a label, and dropping
    ``Count: 3`` because it is an integer would lose evidence.
    """
    tags: Dict[str, str] = {}
    if isinstance(value, Mapping):
        for key, raw in value.items():
            name = _clean_text(key)
            if name:
                tags[name] = _clean_text(raw)
        return tags
    if isinstance(value, (list, tuple)):
        for entry in value:
            if not isinstance(entry, Mapping):
                continue
            name = _first_text(entry, ("Key", "key", "Name", "name"))
            if not name:
                continue
            raw = entry.get("Value", entry.get("value"))
            tags[name] = _clean_text("" if raw is None else raw)
    return tags


def _collect_tags(body: Mapping[str, Any]) -> Dict[str, str]:
    """Tags wherever this particular payload chose to put them."""
    for key in _TAG_KEYS:
        tags = _parse_tags(body.get(key))
        if tags:
            return tags
    return {}


def parse_aws_config_resource(item: Any) -> Dict[str, Any]:
    """Extract the comparable fields from ONE raw Config payload (PURE).

    Tolerant BY DESIGN: ``None``, a string, a list and a half-populated dict all
    yield a record with empty fields rather than an exception, because a
    partially-understood inventory item still deserves a row (and an absent
    resource id is simply SKIPPED upstream - it identifies nothing).

    Returns:
        ``{"resource_id", "resource_type", "arn", "tags", "creation_time"}``
        where the strings are ``""`` and ``tags`` is ``{}`` when undisclosed.
    """
    record = item if isinstance(item, Mapping) else {}
    body = _unwrap_config_item(record)
    return {
        "resource_id": _first_text(body, _RESOURCE_ID_KEYS),
        "resource_type": _normalize_resource_type(_first_text(body, _RESOURCE_TYPE_KEYS)),
        "arn": _first_text(body, _RESOURCE_ARN_KEYS),
        "tags": _collect_tags(body),
        "creation_time": _first_text(body, _CREATION_TIME_KEYS),
    }


def _is_sensitive(field: str) -> bool:
    """Does this field name suggest it carries a secret?"""
    lowered = str(field or "").lower().replace("-", "_")
    return any(fragment in lowered for fragment in _SENSITIVE_FIELD_FRAGMENTS)


def sanitize_configuration(configuration: Any) -> Dict[str, Any]:
    """Smallest honest subset of a Config configuration blob (PURE).

    Scalars only, secret-bearing names dropped, long strings truncated, field
    count capped. The point is diagnostic usefulness inside the drift inbox: an
    operator investigating a shadow instance wants to see its type and AMI, not
    forty kilobytes of block-device mappings - and certainly not a certificate
    that happens to ride along in a tag.
    """
    if not isinstance(configuration, Mapping):
        return {}
    sanitized: Dict[str, Any] = {}
    for key, value in configuration.items():
        name = _clean_text(key)
        if not name or _is_sensitive(name):
            continue
        if isinstance(value, (dict, list, tuple, set, Mapping)):
            continue
        if isinstance(value, bool) or isinstance(value, (int, float)):
            sanitized[name] = value
            continue
        text = _clean_text(value)
        if not text:
            continue
        sanitized[name] = (
            text if len(text) <= MAX_CONFIGURATION_VALUE_LENGTH
            else text[:MAX_CONFIGURATION_VALUE_LENGTH] + "…"
        )
        if len(sanitized) >= MAX_CONFIGURATION_FIELDS:
            break
    return sanitized


def _configuration_blob(resource: Mapping[str, Any]) -> Mapping[str, Any]:
    """Whichever key of a RAW payload holds the configuration body."""
    for key in ("configuration", "Configuration", "configurationItem"):
        candidate = resource.get(key)
        if isinstance(candidate, Mapping):
            nested = candidate.get("configuration")
            if isinstance(nested, Mapping):
                return nested
            return candidate
    return {}


def _normalize_resource_identifier(config_item: Mapping[str, Any]) -> str:
    """Stable comparison key for one parsed resource (PURE).

    Strategy, in priority order:

    1. the ARN, lower-cased - the strongest identity AWS publishes, and the one
       ``state_addresses.arn`` stores verbatim;
    2. otherwise ``"<resource_id>|<resource_type>"``, lower-cased. A bare id CAN
       collide across services (``default`` exists in more than one place), so
       the type is part of the composite whenever no ARN is available.

    LOWER-CASING IS SYMMETRIC: :func:`_load_state_cloud_ids` folds the stored
    values the same way, so a state that recorded ``i-0ABC`` still correlates
    with Config's ``i-0abc``. Comparing one side folded and the other unfolded
    would silently halve the match rate.

    The composite never matches a stored identity - it exists so one resource is
    recognised as ONE resource across pagination, retries and dedupe probes.
    """
    arn = _clean_text(config_item.get("arn")).lower()
    if arn:
        return arn
    resource_id = _clean_text(config_item.get("resource_id"))
    resource_type = _clean_text(config_item.get("resource_type"))
    if resource_id and resource_type:
        return f"{resource_id.lower()}|{resource_type.lower()}"
    return resource_id.lower()


def _identity_candidates(config_item: Mapping[str, Any]) -> Set[str]:
    """EVERY identifier this resource could plausibly be known by.

    A state file records whichever identity the provider exposed - sometimes the
    bare id (``i-0abc123``), sometimes the ARN. Testing all of them is what keeps
    a legitimately-managed resource out of the shadow report; testing only one
    would flag half the estate.
    """
    candidates: Set[str] = set()
    arn = _clean_text(config_item.get("arn")).lower()
    if arn:
        candidates.add(arn)
    resource_id = _clean_text(config_item.get("resource_id")).lower()
    if resource_id:
        candidates.add(resource_id)
        resource_type = _clean_text(config_item.get("resource_type")).lower()
        if resource_type:
            candidates.add(f"{resource_id}|{resource_type}")
    return candidates


def partition_against_state(
    resources: Sequence[Mapping[str, Any]],
    known_identities: Iterable[str],
) -> Tuple[List[Mapping[str, Any]], List[Mapping[str, Any]]]:
    """Split parsed resources into ``(matched, shadow)`` (PURE).

    ``known_identities`` are the FOLDED values from ``state_addresses``. An
    empty corpus means "nothing is declared" - every resource is shadow, which
    is the truthful reading of a sandbox that has never been refreshed. Callers
    that could not READ the corpus at all must withhold instead; see
    :func:`_load_state_cloud_ids`.
    """
    known = {str(identity).strip().lower() for identity in known_identities if str(identity or "")}
    matched: List[Mapping[str, Any]] = []
    shadow: List[Mapping[str, Any]] = []
    for resource in resources:
        if not isinstance(resource, Mapping):
            continue
        if known and _identity_candidates(resource) & known:
            matched.append(resource)
        else:
            shadow.append(resource)
    return matched, shadow


def _shadow_attribute_entries(
    resource: Mapping[str, Any],
    *,
    aws_region: str,
    identifier: str,
) -> List[Dict[str, Any]]:
    """Evidence rows describing one shadow resource (``attribute_diff`` payload).

    Shaped like the delta triples :func:`services.drift.events.parse_plan_diff`
    produces, so the existing inbox diff renderer displays a shadow finding
    without a special case. ``before`` is NULL throughout: there is no declared
    counterpart to compare against, and fabricating an empty-string "previous
    value" would imply the resource USED to exist in state.
    """
    entries: List[Dict[str, Any]] = [
        {"attribute": "shadow_identifier", "before": None, "after": identifier},
        {
            "attribute": "shadow_resource_type",
            "before": None,
            "after": _clean_text(resource.get("resource_type")),
        },
        {"attribute": "shadow_aws_region", "before": None, "after": aws_region},
    ]
    arn = _clean_text(resource.get("arn"))
    if arn:
        entries.append({"attribute": "shadow_arn", "before": None, "after": arn})
    tags = resource.get("tags")
    if isinstance(tags, Mapping) and tags:
        entries.append(
            {
                "attribute": "shadow_tags",
                "before": None,
                "after": json.dumps(dict(tags), sort_keys=True, default=str),
            }
        )
    creation = _clean_text(resource.get("creation_time"))
    if creation:
        entries.append({"attribute": "shadow_creation_time", "before": None, "after": creation})
    return entries


def _escape_like(term: str) -> str:
    """Escape LIKE wildcards (``%`` and ``_``) inside a bound pattern."""
    return str(term).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _shadow_view(
    resource: Mapping[str, Any],
    *,
    aws_region: str,
    configuration: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """One shadow resource as the API/response shape promises it."""
    return {
        "resource_id": _clean_text(resource.get("resource_id")),
        "resource_type": _clean_text(resource.get("resource_type")),
        "aws_region": aws_region,
        "arn": _clean_text(resource.get("arn")) or None,
        "tags": dict(resource.get("tags") or {}),
        "configuration": dict(configuration or {}),
    }


# ---------------------------------------------------------------------------
# Tunables resolved from the environment (read per call, never cached)
# ---------------------------------------------------------------------------


def _int_setting(name: str, fallback: int, *, minimum: int, maximum: int) -> int:
    """Bounded integer env var; junk falls back rather than exploding a scan."""
    try:
        requested = int(str(os.environ.get(name) or "").strip())
    except (TypeError, ValueError):
        return fallback
    return max(minimum, min(requested, maximum))


def _seconds_setting(name: str, fallback: float, *, minimum: float, maximum: float) -> float:
    """Bounded float env var with the same junk tolerance."""
    try:
        requested = float(str(os.environ.get(name) or "").strip())
    except (TypeError, ValueError):
        return fallback
    if requested <= 0.0:
        return fallback
    return max(minimum, min(requested, maximum))


def max_results_per_page() -> int:
    """Page size for ``list_discovered_resources`` (conservative by default)."""
    return _int_setting(
        ENV_MAX_RESULTS_PER_PAGE,
        DEFAULT_MAX_RESULTS_PER_PAGE,
        minimum=MIN_MAX_RESULTS_PER_PAGE,
        maximum=MAX_MAX_RESULTS_PER_PAGE,
    )


def scan_timeout_seconds() -> float:
    """Whole-scan budget in seconds."""
    return _seconds_setting(
        ENV_TIMEOUT_SECONDS,
        DEFAULT_TIMEOUT_SECONDS,
        minimum=MIN_TIMEOUT_SECONDS,
        maximum=MAX_TIMEOUT_SECONDS,
    )


def default_region() -> str:
    """Home region: the caller's choice, else ``AWS_DEFAULT_REGION``, else us-east-1."""
    return _clean_text(os.environ.get(ENV_REGION)) or DEFAULT_REGION


def normalize_resource_types(resource_types: Optional[Sequence[Any]]) -> List[str]:
    """Caller's type list, trimmed and de-duplicated, or the default quartet.

    An EMPTY list means "you did not tell me", not "scan nothing" - the router
    and the worker both forward absent/blank selections this way, and silently
    scanning zero types would answer "no shadow infrastructure" for an account
    that was never examined.
    """
    cleaned: List[str] = []
    for value in resource_types or ():
        text = _clean_text(value)
        if text and text not in cleaned:
            cleaned.append(text)
    return cleaned or list(DEFAULT_RESOURCE_TYPES)


# ---------------------------------------------------------------------------
# AWS Config access (boto3 imported LAZILY - see services/cloud_adapters/aws.py)
# ---------------------------------------------------------------------------


def _get_aws_client(region: str) -> Optional[Any]:
    """A Config client for ``region``, or ``None`` when AWS is unreachable.

    Importing boto3 INSIDE this function is deliberate: module import must stay
    cheap and must succeed on machines without the SDK (the unit suite runs
    without network and without credentials). Every failure - missing package,
    malformed region, no credentials chain - degrades to ``None`` plus a warning,
    which is the whole of rule 1 above.
    """
    try:
        import boto3  # noqa: PLC0415 - lazy by contract (see module docstring)

        return boto3.client("config", region_name=region)
    except Exception as exc:  # noqa: BLE001 - any SDK fault means "no inventory"
        logger.warning("AWS Config client unavailable for %s: %s", region, exc)
        return None


def _looks_like_throttle(exc: BaseException) -> bool:
    """Is this the sort of failure that replying slower actually fixes?"""
    name = type(exc).__name__.lower()
    text = f"{name}: {exc}".lower()
    return any(marker in text for marker in _THROTTLE_MARKERS)


def _list_page(
    client: Any,
    resource_type: str,
    next_token: str,
    limit: int,
) -> Tuple[List[Dict[str, Any]], str]:
    """ONE synchronous ``list_discovered_resources`` page (runs in a thread).

    Split out from the coroutine so the blocking SDK call never stalls the event
    loop, and so a test can substitute it without standing up a fake client.
    """
    params: Dict[str, Any] = {"resourceType": resource_type, "limit": limit}
    if next_token:
        params["nextToken"] = next_token
    response = client.list_discovered_resources(**params) or {}
    identifiers = response.get("resourceIdentifiers")
    if identifiers is None:
        identifiers = response.get("ResourceIdentifiers") or []
    rows = [entry for entry in identifiers if isinstance(entry, Mapping)]
    token = _clean_text(response.get("NextToken") or response.get("nextToken"))
    return rows, token


async def _fetch_aws_config_inventory(
    *,
    region: str,
    resource_types: Sequence[str],
    max_results: int = DEFAULT_MAX_RESULTS_PER_PAGE,
) -> List[Dict[str, Any]]:
    """Paginated Config inventory for ``resource_types`` in ``region`` (RAW items).

    Never raises. Three containment layers, in the order they bite:

    * no client (SDK absent, bad region, no credentials) -> ``[]``;
    * a THROTTLED page -> up to :data:`THROTTLE_ATTEMPTS` tries with doubling
      pauses, then that TYPE is abandoned with a warning while the others carry
      on (losing one type is better than losing the scan);
    * any other API fault -> the same abandonment, logged.

    Results are capped by :data:`MAX_INVENTORY_RESOURCES` and
    :data:`MAX_PAGES_PER_TYPE`; truncation is logged loudly because a partial
    inventory silently understates the shadow count.
    """
    client = _get_aws_client(region)
    if client is None:
        return []

    page_size = max(MIN_MAX_RESULTS_PER_PAGE, int(max_results or DEFAULT_MAX_RESULTS_PER_PAGE))
    deadline = time.monotonic() + scan_timeout_seconds()
    collected: List[Dict[str, Any]] = []

    for resource_type in resource_types:
        wanted = _clean_text(resource_type)
        if not wanted:
            continue
        next_token = ""
        pages = 0
        while pages < MAX_PAGES_PER_TYPE and len(collected) < MAX_INVENTORY_RESOURCES:
            if time.monotonic() > deadline:
                logger.warning(
                    "shadow scan hit its %.0fs budget mid-pagination for %s in %s; "
                    "continuing with %s resource(s)",
                    scan_timeout_seconds(),
                    wanted,
                    region,
                    len(collected),
                )
                return collected

            rows, token = await _call_page(client, wanted, next_token, page_size)
            collected.extend(rows)
            pages += 1
            if not token:
                break
            next_token = token

        if len(collected) >= MAX_INVENTORY_RESOURCES:
            logger.warning(
                "shadow scan capped at %s resource(s); the inventory is larger",
                MAX_INVENTORY_RESOURCES,
            )
            break

    return collected


async def _call_page(
    client: Any,
    resource_type: str,
    next_token: str,
    page_size: int,
) -> Tuple[List[Dict[str, Any]], str]:
    """One page, retried with exponential backoff when AWS says "slower"."""
    attempt = 0
    while True:
        try:
            return await asyncio.to_thread(_list_page, client, resource_type, next_token, page_size)
        except Exception as exc:  # noqa: BLE001 - a bad page must not kill the scan
            attempt += 1
            if attempt >= THROTTLE_ATTEMPTS or not _looks_like_throttle(exc):
                logger.warning(
                    "AWS Config page for %s failed (attempt %s/%s): %s",
                    resource_type,
                    attempt,
                    THROTTLE_ATTEMPTS,
                    exc,
                )
                return [], ""
            pause = min(
                THROTTLE_BACKOFF_CAP_SECONDS,
                THROTTLE_BACKOFF_SECONDS * (2 ** (attempt - 1)),
            )
            logger.info(
                "AWS Config throttled on %s; pausing %.1fs before retry", resource_type, pause
            )
            await asyncio.sleep(pause)


async def _load_state_cloud_ids(adapter: Any, workspace_id: str) -> Optional[Set[str]]:
    """Folded identities declared for ``workspace_id``, or ``None`` if unknowable.

    ``None`` is the load-bearing distinction (rule 2): the table is unreadable -
    unmigrated, unreachable, or a driver that threw - and NO correlation can be
    attempted. Returning an empty set instead would declare the whole estate
    undeclared; raising would take down a scan that could still have reported
    something. Silence, disclosed in the snapshot's ``error_detail``, is the only
    defensible third option.
    """
    if adapter is None:
        return None
    try:
        rows = _rows_of(
            await _query(adapter, _STATE_IDENTITIES_SQL, {"workspace_id": workspace_id})
        )
    except Exception as exc:  # noqa: BLE001 - unreadable state withholds findings
        logger.warning(
            "shadow scan could not read state_addresses for %s: %s", workspace_id, exc
        )
        return None

    identities: Set[str] = set()
    for row in rows:
        record = _row_as_dict(row, ("cloud_id", "arn"))
        for column in ("cloud_id", "arn"):
            value = _clean_text(record.get(column)).lower()
            if value:
                identities.add(value)
    return identities


# ---------------------------------------------------------------------------
# Persistence (contained: every fault is logged, never raised)
# ---------------------------------------------------------------------------


def _snapshot_stats(stats: Optional[Mapping[str, Any]]) -> Dict[str, Optional[int]]:
    """Counter triple cast to ``int``-or-``None`` (NULL means "never learned")."""
    record = stats or {}
    shaped: Dict[str, Optional[int]] = {}
    for key in ("total_resources", "matched_resources", "shadow_resources"):
        value = record.get(key)
        try:
            shaped[key] = int(value) if value is not None else None
        except (TypeError, ValueError):
            shaped[key] = None
    return shaped


async def _save_snapshot_record(
    adapter: Any,
    *,
    snapshot_id: str,
    workspace_id: str,
    project_id: Optional[str] = None,
    stats: Optional[Mapping[str, Any]] = None,
    status: str = SNAPSHOT_RUNNING,
    error: Optional[str] = None,
    started_at: Optional[datetime] = None,
    finished_at: Optional[datetime] = None,
    org_id: Optional[str] = None,
) -> None:
    """Upsert the audit row for one scan. Swallows every database fault.

    Called TWICE per scan (once ``running`` before the first API call, once with
    the outcome), which is why the statement is an upsert rather than an insert:
    a scan that crashes between the two leaves a ``running`` row rather than
    disappearing without trace.
    """
    if adapter is None or not snapshot_id:
        return
    counters = _snapshot_stats(stats)
    now = datetime.now(timezone.utc)
    params: Dict[str, Any] = {
        "id": snapshot_id,
        "workspace_id": workspace_id,
        "project_id": str(project_id).strip() if project_id else None,
        "scan_started_at": started_at or now,
        "scan_finished_at": finished_at,
        "total_resources": counters["total_resources"],
        "matched_resources": counters["matched_resources"],
        "shadow_resources": counters["shadow_resources"],
        "status": status or SNAPSHOT_RUNNING,
        "error_detail": str(error)[:2000] if error else None,
        "created_at": now,
        "updated_at": now,
        "org_id": org_id or None,
    }
    try:
        await _execute_write(adapter, _UPSERT_SNAPSHOT_SQL, params)
    except Exception as exc:  # noqa: BLE001 - bookkeeping outranked by the scan
        logger.warning("shadow snapshot %s could not be persisted: %s", snapshot_id, exc)


async def _already_reconciled(adapter: Any, snapshot_id: str) -> bool:
    """Has this snapshot already promoted its findings? (lineage guard).

    Mirrors :func:`services.drift.events._already_normalized`: events are
    immutable facts and a scan is routinely retried, so filing the same findings
    twice would inflate every count an operator reads. A probe that FAILS errs
    toward writing - losing a genuine finding is worse than risking a duplicate
    an operator can dismiss.
    """
    if adapter is None or not snapshot_id:
        return False
    try:
        rows = _rows_of(
            await _query(
                adapter, _COUNT_EVENTS_FOR_SNAPSHOT_SQL, {"snapshot_id": snapshot_id}
            )
        )
    except Exception as exc:  # noqa: BLE001 - an unreadable ledger errs toward writing
        logger.warning("shadow dedupe probe for %s failed: %s", snapshot_id, exc)
        return False
    return _scalar_count(rows) > 0


async def _still_open_elsewhere(adapter: Any, workspace_id: str, identifier: str) -> bool:
    """Is this resource ALREADY an unresolved shadow finding from another scan?

    Without this, a weekly scan would re-file every standing shadow resource and
    the inbox would drown in duplicates of things operators have already seen.
    ``resolved`` events do NOT suppress a re-appearance: infrastructure that came
    back after being dealt with is news.
    """
    if adapter is None or not identifier:
        return False
    needle = f"%\"{_escape_like(identifier)}\"%"
    try:
        rows = _rows_of(
            await _query(
                adapter,
                _COUNT_SHADOW_DUPLICATES_SQL,
                {"workspace_id": workspace_id, "source": SOURCE_AWS_CONFIG, "needle": needle},
            )
        )
    except Exception as exc:  # noqa: BLE001 - a failed probe must not lose the finding
        logger.warning("shadow duplicate probe for %s failed: %s", identifier, exc)
        return False
    return _scalar_count(rows) > 0


def _scalar_count(rows: Sequence[Any]) -> int:
    """Read a ``COUNT(*)`` out of whatever shape the driver returned."""
    if not rows:
        return 0
    row = rows[0]
    if isinstance(row, Mapping):
        value = next(iter(row.values()), 0)
    elif isinstance(row, (list, tuple)):
        value = row[0] if row else 0
    else:
        value = row
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


async def _persist_shadow_event(
    adapter: Any,
    *,
    workspace_id: str,
    project_id: Optional[str],
    resource_data: Mapping[str, Any],
    detected_at: datetime,
    scan_id: Optional[str] = None,
    aws_region: str = "",
    org_id: Optional[str] = None,
) -> Optional[str]:
    """Promote ONE shadow resource into ``drift_events``; id or ``None``.

    ``resource_address`` stays NULL on purpose - there IS no terraform address,
    and inventing one (``aws_unknown.<id>``) would create a phantom address that
    F2.6 correlation, the remediation drafter and every operator filter would
    then have to defend against. The identity lives in ``attribute_diff`` instead,
    where the inbox already renders it.

    Returns the new event id, or ``None`` when the write could not happen.
    """
    if adapter is None:
        return None
    identifier = _normalize_resource_identifier(resource_data)
    params = _event_params(
        workspace_id=workspace_id,
        project_id=project_id,
        scan_id=scan_id,
        detected_at=detected_at,
        created_at=detected_at,
        resource_address=None,
        action=None,
        changes=_shadow_attribute_entries(
            resource_data, aws_region=aws_region, identifier=identifier
        ),
        severity=SHADOW_SEVERITY,
        source=SOURCE_AWS_CONFIG,
        org_id=org_id,
    )
    try:
        await _execute_write(adapter, _INSERT_EVENT_SQL, params)
    except Exception as exc:  # noqa: BLE001 - one bad row must not stop the batch
        logger.warning("shadow event for %s could not be written: %s", identifier, exc)
        return None
    return str(params.get("id") or "") or None


# ---------------------------------------------------------------------------
# Public surface
# ---------------------------------------------------------------------------


def _empty_result(
    *,
    workspace_id: str,
    project_id: Optional[str],
    region: str,
    snapshot_id: str = "",
    status: str = SNAPSHOT_COMPLETED,
    error: Optional[str] = None,
    total_found: int = 0,
    matched: int = 0,
    shadow_count: int = 0,
    resources: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Uniform result shape - every exit path answers with the same keys."""
    return {
        "snapshot_id": snapshot_id,
        "workspace_id": workspace_id,
        "project_id": project_id or None,
        "region": region,
        "status": status,
        "error": error,
        "total_found": int(total_found),
        "matched": int(matched),
        "shadow_count": int(shadow_count),
        "shadow_resources": list(resources or []),
    }


async def discover_shadow_resources(
    *,
    workspace_id: str,
    project_id: Optional[str] = None,
    region: Optional[str] = None,
    resource_types: Optional[List[str]] = None,
    snapshot_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Pull the AWS Config inventory and correlate it against tofu state.

    Args:
        workspace_id: Sandbox whose ``state_addresses`` rows are the declaration.
        project_id: Optional attribution stamped on the snapshot and events.
        region: Region to consult; defaults to ``AWS_DEFAULT_REGION``/us-east-1.
        resource_types: Config types to sweep; defaults to
            :data:`DEFAULT_RESOURCE_TYPES` (an empty list means "unset").
        snapshot_id: Caller-supplied correlation id. The REST trigger mints one
            so its 202 can quote the id the scan WILL use; omit it and one is
            generated here.

    Returns:
        ``{"snapshot_id", "total_found", "matched", "shadow_count",
        "shadow_resources": [{"resource_id", "resource_type", "aws_region",
        "tags", "configuration"}], ...}`` plus ``workspace_id``/``project_id``/
        ``region``/``status``/``error`` for callers that need to narrate the run.

    Never raises for environmental causes: no credentials, a throttled paginator,
    an unmigrated database and an unreadable state table all produce a result
    with ``status`` and ``error`` filled in rather than a traceback.
    """
    workspace = _clean_text(workspace_id)
    chosen_region = _clean_text(region) or default_region()
    wanted_types = normalize_resource_types(resource_types)
    attribution = _clean_text(project_id) or None
    ident = _clean_text(snapshot_id) or uuid.uuid4().hex

    if not workspace or not SAFE_NAME_RE.fullmatch(workspace):
        # Same traversal defence the scheduler and the events normalizer apply:
        # a snapshot row naming a sandbox nobody vetted poisons every read.
        logger.warning("shadow scan refused unsafe workspace_id %r", workspace_id)
        return _empty_result(
            workspace_id=workspace,
            project_id=attribution,
            region=chosen_region,
            snapshot_id=ident,
            status="refused",
            error="unsafe_workspace_id",
        )

    adapter = _adapter()
    # T1 mission D-1: the tenant anchor is resolved ONCE per scan from the
    # attribution project (``projects.org_id``); every snapshot write for this
    # scan carries the same value. Unresolvable => NULL (unattributed).
    from db.tenant_scope import lookup_org_for_project

    org_id = await lookup_org_for_project(adapter, attribution) if attribution else None
    started_at = datetime.now(timezone.utc)
    await _save_snapshot_record(
        adapter,
        snapshot_id=ident,
        workspace_id=workspace,
        project_id=attribution,
        status=SNAPSHOT_RUNNING,
        started_at=started_at,
        org_id=org_id,
    )

    try:
        raw_items = await _fetch_aws_config_inventory(
            region=chosen_region,
            resource_types=wanted_types,
            max_results=max_results_per_page(),
        )
    except Exception as exc:  # noqa: BLE001 - belt and braces; _fetch degrades
        logger.warning("shadow inventory pull failed for %s: %s", workspace, exc)
        await _save_snapshot_record(
            adapter,
            snapshot_id=ident,
            workspace_id=workspace,
            project_id=attribution,
            status=SNAPSHOT_FAILED,
            error=f"inventory_pull_failed: {type(exc).__name__}",
            started_at=started_at,
            finished_at=datetime.now(timezone.utc),
            org_id=org_id,
        )
        return _empty_result(
            workspace_id=workspace,
            project_id=attribution,
            region=chosen_region,
            snapshot_id=ident,
            status=SNAPSHOT_FAILED,
            error=f"inventory_pull_failed: {type(exc).__name__}",
        )

    # Parsed and RAW travel together from here on: the sanitized configuration
    # subset is built for the SURVIVORS only, because holding a blob per
    # discovered resource would pin megabytes for data correlation discards.
    records = [
        (parse_aws_config_resource(item), item)
        for item in raw_items
        if isinstance(item, Mapping)
    ]
    # An item with no id identifies nothing: keeping it would file an event whose
    # only distinguishing feature is the absence of one.
    identifiable = [
        (entry, raw) for entry, raw in records if _clean_text(entry.get("resource_id"))
    ]
    total_found = len(identifiable)
    raw_by_identity: Dict[str, Mapping[str, Any]] = {}
    for entry, raw in identifiable:
        key = _normalize_resource_identifier(entry)
        if key and key not in raw_by_identity:
            raw_by_identity[key] = raw

    known = await _load_state_cloud_ids(adapter, workspace)
    if known is None:
        # Rule 2: correlation is impossible, so NOTHING is claimed - not even
        # "zero shadow resources", which would read as a clean bill of health.
        error = "state_correlation_unavailable"
        await _save_snapshot_record(
            adapter,
            snapshot_id=ident,
            workspace_id=workspace,
            project_id=attribution,
            stats={"total_resources": total_found},
            status=SNAPSHOT_COMPLETED,
            error=error,
            started_at=started_at,
            finished_at=datetime.now(timezone.utc),
            org_id=org_id,
        )
        return _empty_result(
            workspace_id=workspace,
            project_id=attribution,
            region=chosen_region,
            snapshot_id=ident,
            error=error,
            total_found=total_found,
        )

    matched, shadow = partition_against_state(
        [entry for entry, _raw in identifiable], known
    )
    shadow = shadow[:MAX_BUFFERED_RESOURCES]

    _buffer_discovery(
        ident,
        {
            "snapshot_id": ident,
            "workspace_id": workspace,
            "project_id": attribution,
            "region": chosen_region,
            "resource_types": list(wanted_types),
            "started_at": started_at,
            "detected_at": datetime.now(timezone.utc),
            "total_found": total_found,
            "matched": len(matched),
            "resources": [entry for entry, _raw in identifiable[:MAX_BUFFERED_RESOURCES]],
        },
    )

    views = []
    for resource in shadow:
        raw = raw_by_identity.get(_normalize_resource_identifier(resource)) or {}
        views.append(
            _shadow_view(
                resource,
                aws_region=chosen_region,
                configuration=sanitize_configuration(_configuration_blob(raw)),
            )
        )

    await _save_snapshot_record(
        adapter,
        snapshot_id=ident,
        workspace_id=workspace,
        project_id=attribution,
        stats={
            "total_resources": total_found,
            "matched_resources": len(matched),
            "shadow_resources": len(shadow),
        },
        status=SNAPSHOT_COMPLETED,
        started_at=started_at,
        finished_at=datetime.now(timezone.utc),
        org_id=org_id,
    )

    logger.info(
        "shadow scan %s: %s resource(s) in %s, %s declared, %s shadow",
        ident,
        total_found,
        chosen_region,
        len(matched),
        len(shadow),
    )
    result = _empty_result(
        workspace_id=workspace,
        project_id=attribution,
        region=chosen_region,
        snapshot_id=ident,
        total_found=total_found,
        matched=len(matched),
        shadow_count=len(shadow),
        resources=views,
    )
    result["resource_types"] = list(wanted_types)
    return result


async def reconcile_shadow_findings(
    *,
    snapshot_id: str,
    workspace_id: str,
    persist_events: bool = True,
) -> Dict[str, Any]:
    """Correlate one discovery against state and file the survivors as events.

    Re-reads ``state_addresses`` rather than trusting the discovery's split: the
    two halves run minutes apart at worst, and a resource adopted into state in
    between must not be reported as shadow.

    Args:
        snapshot_id: Returned by :func:`discover_shadow_resources`.
        workspace_id: Sandbox to correlate against (must match the discovery).
        persist_events: ``False`` rehearses the reconciliation and reports what
            WOULD be filed - the dry-run an operator wants before trusting a
            detector that is about to write hundreds of rows.

    Returns:
        ``{"events_written", "skipped_duplicates", "candidates", "status"}``.
    """
    workspace = _clean_text(workspace_id)
    ident = _clean_text(snapshot_id)

    if not workspace or not SAFE_NAME_RE.fullmatch(workspace):
        logger.warning("shadow reconcile refused unsafe workspace_id %r", workspace_id)
        return _reconcile_summary(
            events_written=0, skipped_duplicates=0, candidates=0, status="refused"
        )
    if not ident:
        return _reconcile_summary(
            events_written=0, skipped_duplicates=0, candidates=0, status="missing_snapshot_id"
        )

    discovery = _peek_discovery(ident)
    if discovery is None:
        # Not fatal: the worker may have restarted between the two halves. Say so
        # plainly rather than reporting a reassuring zero.
        logger.warning("shadow reconcile for %s: discovery is not buffered", ident)
        return _reconcile_summary(
            events_written=0, skipped_duplicates=0, candidates=0, status="discovery_expired"
        )
    if _clean_text(discovery.get("workspace_id")) != workspace:
        logger.warning(
            "shadow reconcile for %s refused: buffered workspace %r != %r",
            ident,
            discovery.get("workspace_id"),
            workspace,
        )
        return _reconcile_summary(
            events_written=0, skipped_duplicates=0, candidates=0, status="workspace_mismatch"
        )

    adapter = _adapter()
    if persist_events and await _already_reconciled(adapter, ident):
        logger.info("shadow findings for %s already recorded; skipping", ident)
        return _reconcile_summary(
            events_written=0, skipped_duplicates=0, candidates=0, status="already_reconciled"
        )

    known = await _load_state_cloud_ids(adapter, workspace)
    if known is None:
        return _reconcile_summary(
            events_written=0,
            skipped_duplicates=0,
            candidates=0,
            status="state_correlation_unavailable",
        )

    resources = [
        entry for entry in (discovery.get("resources") or []) if isinstance(entry, Mapping)
    ]
    _, shadow = partition_against_state(resources, known)
    detected_at = _as_utc(discovery.get("detected_at")) or datetime.now(timezone.utc)
    attribution = _clean_text(discovery.get("project_id")) or None
    region = _clean_text(discovery.get("region"))
    # T1 mission D-1: stamp the tenant anchor onto the promoted events too -
    # ONE resolution per reconcile, same resolver as the snapshot writes.
    from db.tenant_scope import lookup_org_for_project

    org_id = await lookup_org_for_project(adapter, attribution) if attribution else None

    written = 0
    duplicates = 0
    for resource in shadow[:MAX_BUFFERED_RESOURCES]:
        identifier = _normalize_resource_identifier(resource)
        if await _still_open_elsewhere(adapter, workspace, identifier):
            duplicates += 1
            continue
        if not persist_events:
            written += 1
            continue
        event_id = await _persist_shadow_event(
            adapter,
            workspace_id=workspace,
            project_id=attribution,
            resource_data=resource,
            detected_at=detected_at,
            scan_id=ident,
            aws_region=region,
            org_id=org_id,
        )
        if event_id:
            written += 1

    logger.info(
        "shadow reconcile %s: %s event(s) written, %s duplicate(s) skipped%s",
        ident,
        written,
        duplicates,
        "" if persist_events else " [dry-run]",
    )
    return _reconcile_summary(
        events_written=written,
        skipped_duplicates=duplicates,
        candidates=len(shadow),
        status="completed",
    )


def _reconcile_summary(
    *,
    events_written: int,
    skipped_duplicates: int,
    candidates: int,
    status: str,
) -> Dict[str, Any]:
    """Uniform reconcile shape (same discipline as :func:`_empty_result`)."""
    return {
        "events_written": int(events_written),
        "skipped_duplicates": int(skipped_duplicates),
        "candidates": int(candidates),
        "status": status,
    }


__all__ = [
    "DEFAULT_REGION",
    "DEFAULT_RESOURCE_TYPES",
    "DEFAULT_SEVERITY",
    "SHADOW_SEVERITY",
    "SNAPSHOT_COMPLETED",
    "SNAPSHOT_FAILED",
    "SNAPSHOT_RUNNING",
    "SOURCE_AWS_CONFIG",
    "default_region",
    "discover_shadow_resources",
    "max_results_per_page",
    "normalize_resource_types",
    "partition_against_state",
    "parse_aws_config_resource",
    "reconcile_shadow_findings",
    "sanitize_configuration",
]
