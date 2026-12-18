# SPDX-License-Identifier: MPL-2.0
"""Drift event API (EVOLUTION-PLAN F2.5) - the human end of the drift lane.

=========================================================================  ===========================
``POST /api/drift/scans``                                                    Queue a probe (manager).
``GET  /api/drift/scans``                                                     Scan history (org-scoped ledger).
``POST /api/drift/scans/cm``                                                 Queue a CM (Layer B) probe.
``POST /api/drift/shadow-infra/scan``                                         Queue a Layer-B shadow scan.
``GET  /api/drift/shadow-infra/history``                                      Past shadow scans (trend/debug).
``GET  /api/drift/events?...``                                               The drift inbox.
``GET  /api/drift/events/{event_id}``                                        One event in full.
``GET  /api/drift/events/{event_id}/diff``                                   Its attribute deltas.
``POST /api/drift/events/{event_id}/ack``                                    "Seen, working on it."
``POST /api/drift/events/{event_id}/snooze``                                 "Not for N hours."
``POST /api/drift/events/{event_id}/resolve``                                "Handled.", with a note.
``PATCH /api/drift/events/{event_id}``                                       Waive or dismiss.
``GET  /api/drift/events/summary``                                           Fleet counts for the filters.
``GET  /api/drift/workspaces``                                               Sandboxes the fleet has seen.
=========================================================================  ===========================

WHAT THIS ROUTER IS FOR
-----------------------
:mod:`services.drift.scheduler` answers *does this sandbox differ?* and
:mod:`services.drift.events` turns that verdict into per-resource rows. Those
rows are useless until somebody can SEE them and DECIDE about them. This module
is that surface: list, inspect, triage. It writes nothing but the triage columns
(``acknowledged_*``, ``snoozed_until``, ``resolved_*``) - detection stays owned by
the worker, and an endpoint that could invent findings would hollow out the
ledger it displays.

AN ACKNOWLEDGE IS NOT A FIX
---------------------------
Nothing here remediates anything. Closing an event records that a HUMAN looked;
repairing the infrastructure is the guarded remediation loop (F7.x), which cites
these very ids through ``remediation_proposals.drift_event_id``. Exposing a
"fix it" button from this router would be an unattended apply wearing a badge.

STORED VERSUS EFFECTIVE STATUS
-------------------------------
A snooze expires by ARITHMETIC, not by a janitor: ``status`` stays ``'snoozed'``
while ``snoozed_until`` ages past, and every response reports ``effective_status``
computed at read time (expired snooze => ``'open'``). Mutating the stored row on
read would make a GET impure and race the worker; reporting the derivation keeps
the ledger boring and the UI honest. Clients that ignore ``effective_status``
will show stale badges, which is why it is always present rather than conditional.

FILTERS ARE VALIDATED, NEVER INTERPOLATED
------------------------------------------
Every predicate comes from a whitelisted clause map and every VALUE travels as a
named-parameter binding; the only interpolated text is a column name this module
declares itself. Enumerated filters (``status``, ``severity``) reject unknown
members with a structured 422 instead of returning an empty list that reads as
"nothing drifted" when the truth is "you asked for a state that does not exist".

AUTHORIZATION AND ERRORS
------------------------
Mirrors :mod:`routers.remediation` oath for oath: no adapter => 503
``DATABASE_UNAVAILABLE``; mutations stamp WHO acted, taken from the token
payload the same way approvals stamps ``resolved_by``. Illegal transitions are
409s with the current status attached, never prose to be regex-ed.

TENANCY (T1 mission D-1)
------------------------
READS AND MUTATIONS ARE ORG-SCOPED. Every read carries the COALESCE tenancy
predicate ``COALESCE(t.org_id, projects.org_id-of-t.project_id) =
%(caller_org)s`` and every triage UPDATE guards with the SAME expression, so a
caller only ever sees (or triages) rows belonging to the organisation the
org-context middleware resolved from VERIFIED claims. A caller with no resolved
org binds NULL into that predicate, which compares false against everything:
zero rows, 404s on ids - fail-closed, with NO platform-admin bypass (an
untrusted role claim must not reopen the lane). Cross-tenant ids surface as
the existing structured 404 rather than an existence leak. Enforcement lives
in the predicate itself because RLS is inert on a superuser/BYPASSRLS role
(migrations 042/043 alone did not close this hole).
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from db.tenant_scope import lookup_org_for_project
from middleware.auth_middleware import verify_access_token
from middleware.org_context import current_org_id
# F8.4: ability floors (policy in services/permissions.py; endpoint map and
# exemptions in routers/abilities.py).
from routers.abilities import require_ability
from services.drift.events import (
    EVENT_STATUSES,
    SEVERITY_LEVELS,
    SOURCE_TOFU,
)
from services.drift.inbox import (
    CAUSAL_WINDOW_HOURS,
    build_component_groups,
    derive_causal_annotations,
)
from services.drift.scheduler import (
    SAFE_NAME_RE,
    STATUS_COMPLETED,
    STATUS_FAILED,
    _as_utc,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/drift", tags=["drift"])

#: F8.4 - the three SCAN triggers share ONE floor: an authenticated writer may
#: queue a probe, nobody lower may. Named so the decorator stays readable (and
#: so the floor is declared once instead of three times).
SCAN_GATE = [Depends(require_ability("drift:scan"))]


#: Queue the trigger endpoint publishes to. Reported back to the caller because
#: "accepted" is meaningless without knowing WHERE it landed - the ``drift``
#: queue is served by dedicated consumers (see celery_worker.DRIFT_TASK_QUEUE).
DRIFT_QUEUE = "drift"

#: Queue the CONFIGURATION-MANAGEMENT trigger publishes to (F2.7). Different on
#: purpose: a CM probe boots a runner image and talks to managed nodes, which is
#: the workload the ``cm`` lane exists for.
CM_DRIFT_QUEUE = "cm"

#: Lane the F2.9 Layer-B SHADOW scan rides. DELIBERATELY the same ``drift`` queue as
#: Layer A: both spend their wall-clock waiting on cloud APIs, so splitting them into
#: two lanes would buy isolation neither benefits from and cost a second consumer pool.
SHADOW_INFRA_QUEUE = DRIFT_QUEUE

#: Bounds on one shadow-scan REQUEST. Regions and types are multiplied by pagination,
#: so an unbounded list is a self-inflicted denial of service against the Config API;
#: excess is refused (422) rather than silently truncated, because a caller who asked
#: for twenty regions deserves to hear that they get twelve.
MAX_SHADOW_REGIONS = 12
MAX_SHADOW_RESOURCE_TYPES = 25

#: Listing bounds. Clamped rather than rejected: a dashboard paging through a
#: year of drift wants "as many as you have", not a 422.
DEFAULT_LIMIT = 50
MIN_LIMIT = 1
MAX_LIMIT = 200

#: Snooze window bounds. Fifteen minutes is the smallest span worth calling a
#: snooze (below it this is a poll interval); thirty days is longer than any
#: incident anybody intends to forget about.
MIN_SNOOZE_HOURS = 0.25
MAX_SNOOZE_HOURS = 720.0

#: Resolution notes are free text, not essays: bounded so one verbose operator
#: cannot bloat the ledger, generous enough to explain a decision.
MAX_NOTE_LENGTH = 2000

#: Terminal states - they refuse further transitions. Acceptance IS a closure:
#: the resolved_by/resolved_at/resolution_note columns record WHO accepted and
#: WHY, exactly as they record a resolution.
STATUS_RESOLVED = "resolved"
STATUS_ACCEPTED = "accepted"


# ---------------------------------------------------------------------------
# Adapter plumbing (lazy + duck-typed, exactly like routers.remediation)
# ---------------------------------------------------------------------------


def _current_adapter() -> Optional[Any]:
    """Live DB adapter, or ``None`` when this process has no database."""
    try:
        from app_factory import db_provider
    except Exception as exc:  # noqa: BLE001 - import-time failures are absence
        logger.debug("drift: app_factory/db_provider unavailable: %s", exc)
        return None

    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        return None
    if not any(hasattr(adapter, verb) for verb in ("execute_query", "execute_command")):
        return None
    return adapter


async def get_drift_adapter() -> Optional[Any]:
    """Injectable DB seam (override in tests so nothing touches a socket)."""
    return _current_adapter()


# ---------------------------------------------------------------------------
# Error helpers
# ---------------------------------------------------------------------------


def _rejected(message: str, code: str, extra: Optional[Dict[str, Any]] = None) -> HTTPException:
    """Structured 422 - the shape every consumer of this API already parses."""
    detail: Dict[str, Any] = {"error": "VALIDATION_ERROR", "message": message, "code": code}
    if extra:
        detail.update(extra)
    return HTTPException(status_code=422, detail=detail)


def _http(
    status_code: int,
    code: str,
    message: str,
    extra: Optional[Dict[str, Any]] = None,
) -> HTTPException:
    """Structured refusal. ``extra`` carries machine-readable context so clients
    never have to scrape prose out of a message."""
    detail: Dict[str, Any] = {"error": code, "message": message, "code": code}
    if extra:
        detail.update(extra)
    return HTTPException(status_code=status_code, detail=detail)


def _requires_database() -> HTTPException:
    """Rule 1: without a store there is nothing to display - and nothing to trust."""
    return _http(
        503,
        "DATABASE_UNAVAILABLE",
        "No database adapter is connected; drift events cannot be listed or triaged.",
    )


def _user_id(user: Optional[Dict[str, Any]]) -> str:
    """Who is acting, taken from the token the same way approvals reads it."""
    return str((user or {}).get("uid") or (user or {}).get("sub") or "")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Statement shapes (column-explicit so positional driver rows stay readable)
# ---------------------------------------------------------------------------

#: Every column of ``drift_events`` (migration 033), in DDL order. Selected
#: explicitly - never ``*`` - so adding a column to the table does not silently
#: widen the API contract, and a positional driver row can be mapped honestly.
_EVENT_COLUMNS: Tuple[str, ...] = (
    "id",
    "workspace_id",
    "project_id",
    "source",
    "scan_id",
    "resource_address",
    "action",
    "attribute_diff",
    "severity",
    "status",
    "detected_at",
    "created_at",
    "updated_at",
    "acknowledged_by",
    "acknowledged_at",
    "snoozed_until",
    "resolved_by",
    "resolved_at",
    "resolution_note",
    # Migration 038: FALSE for EVIDENCE (a tofu plan, a puppet noop, an ansible
    # diff measured against a live system), TRUE for SIMULATION (a chef why-run
    # announcement). Listed LAST because ALTER TABLE ... ADD COLUMN appends, and
    # positional driver rows are mapped by ordinal.
    "advisory_only",
    # Migration 058: when a WAIVER stops protecting its event (NULL = waiver
    # without expiry). Appended LAST for the same ordinal-honesty reason.
    "waiver_expires_at",
    # Migration 059 (card P4.1): the correlation keys this router finally READS
    # (card P4.2). NULL for every Layer A row and every pre-P4.1 row - a
    # MEANINGFUL state, not missing data. Appended LAST (DDL append order).
    "component_id",
    "target_refs",
)

_SELECT_EVENT_COLUMNS_SQL = "SELECT " + ", ".join(_EVENT_COLUMNS) + " FROM drift_events"

#: T1 mission D-1: the tenancy predicate for ``drift_events`` reads and triage
#: guards. COALESCE covers rows written between the 042 deploy and this fix
#: (stamped nothing, but carrying ``project_id``) and rows whose ``org_id`` is
#: NULL by design; the caller's org binds as ``%(caller_org)s`` and a NULL
#: caller org compares false against everything (fail-closed, zero rows). The
#: outer table is QUALIFIED inside the subquery because ``projects`` also owns
#: an ``org_id`` column and the innermost scope would otherwise win.
_EVENT_ORG_SCOPE = (
    "COALESCE(drift_events.org_id, (SELECT pj.org_id FROM projects pj "
    "WHERE pj.id = drift_events.project_id)) = %(caller_org)s"
)

_FIND_EVENT_SQL = _SELECT_EVENT_COLUMNS_SQL + " WHERE id = %(event_id)s AND " + _EVENT_ORG_SCOPE

_COUNT_EVENTS_SQL = "SELECT COUNT(*) FROM drift_events"

#: Card P4.2 - the causal-candidate fetch for the unified inbox. ONE extra
#: statement per list call, ONLY when at least one page item carries a non-empty
#: ``target_refs``: Layer A (``source = 'tofu'``) rows detected inside the
#: causality window over the caller's org (same fail-closed tenancy predicate
#: as every other read here). Per-PROJECT filtering happens in Python
#: (:mod:`services.drift.inbox`) because the set is already bounded by source
#: and time; a SQL-side ``project_id IN (...)`` narrowing is the documented
#: optimization path if a very busy fleet ever needs it.
_CAUSAL_CANDIDATE_COLUMNS: Tuple[str, ...] = (
    "id",
    "project_id",
    "resource_address",
    "detected_at",
)
_CAUSAL_CANDIDATES_SQL = (
    "SELECT id, project_id, resource_address, detected_at FROM drift_events "
    "WHERE source = %(infra_source)s AND detected_at >= %(causal_lo)s "
    "AND detected_at <= %(causal_hi)s AND " + _EVENT_ORG_SCOPE
)

#: Fleet-summary aggregates (kanban T3): the inbox header counts, computed over
#: the SAME filtered row set ``list_events`` pages through. NO ``AS`` alias on
#: the count column: the router reads these rows POSITIONALLY (see
#: :func:`_grouped_counts`) because a driver's COUNT label varies while the
#: statement's own ordinals do not.
_SUMMARY_SEVERITY_SQL = "SELECT severity, COUNT(*) FROM drift_events"
_SUMMARY_STATUS_SQL = "SELECT status, COUNT(*) FROM drift_events"

#: T1 mission D-1 tenancy for the PROPOSAL side of the summary, against
#: ``remediation_proposals`` (``org_id`` added by migration 042). Same COALESCE
#: shape as :data:`_EVENT_ORG_SCOPE`: stamped org first, project anchor second,
#: and a NULL caller org compares false against everything (fail-closed).
_PROPOSAL_ORG_SCOPE = (
    "COALESCE(remediation_proposals.org_id, (SELECT pj.org_id FROM projects pj "
    "WHERE pj.id = remediation_proposals.project_id)) = %(caller_org)s"
)

#: Proposals awaiting a human decision (the dashboard's "Needs me" chip):
#: ``drafted`` OR ``gated`` - both are pre-approval states in the F7.8 lifecycle.
_COUNT_AWAITING_APPROVAL_SQL = (
    "SELECT COUNT(*) FROM remediation_proposals WHERE status IN ('drafted', 'gated') AND "
    + _PROPOSAL_ORG_SCOPE
)

#: Fixes landed in the last seven days. ``updated_at`` is TIMESTAMPTZ since
#: migration 055 and the apply executor stamps it on the status flip
#: (services/remediation/apply_executor.py), so the window is server-clock true.
_COUNT_FIXES_APPLIED_WEEK_SQL = (
    "SELECT COUNT(*) FROM remediation_proposals WHERE status = 'applied' "
    "AND updated_at >= now() - INTERVAL '7 days' AND " + _PROPOSAL_ORG_SCOPE
)

#: Fleet workspace listing (kanban T3). The UNION body is assembled PER REQUEST
#: (its WHERE clauses carry the bound project filter and the tenant anchor), so
#: only the two outer wrappers are static here. Branch one aggregates
#: ``drift_events`` per sandbox; branch two offers NEVER-EVENTED sandboxes that
#: appear only in the scan ledger, as a scan target with zero events and NO
#: invented ``last_detected_at`` (a scan is not a detection).
_COUNT_WORKSPACES_SQL = "SELECT COUNT(*) FROM ({}) fleet"
_SELECT_WORKSPACES_SQL = (
    "SELECT workspace_id, event_count, last_detected_at FROM ({}) fleet "
    "ORDER BY last_detected_at DESC NULLS LAST, workspace_id ASC LIMIT %(limit)s"
)

#: Triage transitions. Each carries its own status guard so a concurrent worker
#: write cannot be overwritten blindly; the row is re-SELECTed afterwards and the
#: SERIALIZED state is whatever the database ended up holding.
_ACK_EVENT_SQL = (
    "UPDATE drift_events SET status = 'acknowledged', acknowledged_by = %(who)s, "
    "acknowledged_at = %(now)s, updated_at = %(now)s "
    "WHERE id = %(event_id)s AND status IN ('open', 'snoozed') AND " + _EVENT_ORG_SCOPE
)

_SNOOZE_EVENT_SQL = (
    "UPDATE drift_events SET status = 'snoozed', snoozed_until = %(until)s, "
    "updated_at = %(now)s WHERE id = %(event_id)s "
    "AND status IN ('open', 'acknowledged', 'snoozed') AND " + _EVENT_ORG_SCOPE
)

#: CM bindings, for the F2.7 on-demand probe. Read-only here: this router never
#: creates or modifies a binding, it only checks that the thing being probed
#: exists and is enabled before publishing work about it.
_FIND_CM_BINDING_SQL = (
    "SELECT id, project_id, cm_type, enabled FROM cm_bindings WHERE id = %(binding_id)s"
)

_LIST_ENABLED_CM_BINDINGS_SQL = (
    "SELECT id FROM cm_bindings WHERE project_id = %(project_id)s AND enabled = TRUE ORDER BY id"
)

_RESOLVE_EVENT_SQL = (
    "UPDATE drift_events SET status = 'resolved', resolved_by = %(who)s, "
    "resolved_at = %(now)s, resolution_note = %(note)s, updated_at = %(now)s "
    "WHERE id = %(event_id)s AND status NOT IN ('resolved', 'accepted') AND " + _EVENT_ORG_SCOPE
)

#: Acceptance closes an event as INTENTIONAL drift: the same resolved_* audit
#: columns carry who/when/why, and the guard admits only LIVE states - a
#: settled event (resolved OR accepted) is a 409 at the handler, never an
#: overwrite raced past by a concurrent writer.
_ACCEPT_EVENT_SQL = (
    "UPDATE drift_events SET status = 'accepted', resolved_by = %(who)s, "
    "resolved_at = %(now)s, resolution_note = %(note)s, updated_at = %(now)s "
    "WHERE id = %(event_id)s AND status IN ('open', 'acknowledged', 'snoozed') AND "
    + _EVENT_ORG_SCOPE
)

#: Waiver/dismiss reuse the resolved_* audit columns (WHO acted, WHEN, WHY =
#: justification) exactly like acceptance does. A waiver may be RE-SET from the
#: 'waived' state (extend or replace the expiry/justification); 'dismissed' is
#: terminal for further waive/dismiss acts - and does NOT block the pre-existing
#: resolve route, because a dismissed-then-handled event is a legitimate history.
_WAIVE_EVENT_SQL = (
    "UPDATE drift_events SET status = 'waived', resolved_by = %(who)s, "
    "resolved_at = %(now)s, resolution_note = %(note)s, "
    "waiver_expires_at = %(expiry)s, updated_at = %(now)s "
    "WHERE id = %(event_id)s AND status IN ('open', 'acknowledged', 'snoozed', 'waived') AND "
    + _EVENT_ORG_SCOPE
)

_DISMISS_EVENT_SQL = (
    "UPDATE drift_events SET status = 'dismissed', resolved_by = %(who)s, "
    "resolved_at = %(now)s, resolution_note = %(note)s, "
    "waiver_expires_at = NULL, updated_at = %(now)s "
    "WHERE id = %(event_id)s AND status IN ('open', 'acknowledged', 'snoozed', 'waived') AND "
    + _EVENT_ORG_SCOPE
)

#: Every column of ``shadow_infra_snapshots`` (migration 040), in DDL order.
#: Explicit for the same reason as :data:`_EVENT_COLUMNS`: adding a column must
#: not silently widen the API contract, and a positional driver row stays mappable.
_SNAPSHOT_COLUMNS: Tuple[str, ...] = (
    "id",
    "workspace_id",
    "project_id",
    "scan_started_at",
    "scan_finished_at",
    "total_resources",
    "matched_resources",
    "shadow_resources",
    "status",
    "error_detail",
    "created_at",
    "updated_at",
)

_SELECT_SNAPSHOTS_SQL = "SELECT " + ", ".join(_SNAPSHOT_COLUMNS) + " FROM shadow_infra_snapshots"

_COUNT_SNAPSHOTS_SQL = "SELECT COUNT(*) FROM shadow_infra_snapshots"

#: Same tenancy shape as :data:`_EVENT_ORG_SCOPE`, against the snapshot table.
_SNAPSHOT_ORG_SCOPE = (
    "COALESCE(shadow_infra_snapshots.org_id, (SELECT pj.org_id FROM projects pj "
    "WHERE pj.id = shadow_infra_snapshots.project_id)) = %(caller_org)s"
)

#: Every column of ``drift_scans`` this router EXPOSES, in 050's canonical
#: order minus ``org_id`` - the tenancy anchor stays internal, same treatment
#: as :data:`_EVENT_COLUMNS`. Explicit for the same reasons: no silent
#: contract widening, and positional driver rows map by ordinal honestly.
_SCAN_COLUMNS: Tuple[str, ...] = (
    "id",
    "workspace_id",
    "project_id",
    "layer",
    "tool",
    "status",
    "classification",
    "exit_code",
    "started_at",
    "finished_at",
)

_SELECT_SCAN_COLUMNS_SQL = "SELECT " + ", ".join(_SCAN_COLUMNS) + " FROM drift_scans"

_COUNT_SCANS_SQL = "SELECT COUNT(*) FROM drift_scans"

#: Same tenancy shape as :data:`_EVENT_ORG_SCOPE`, against the scan ledger.
_SCAN_ORG_SCOPE = (
    "COALESCE(drift_scans.org_id, (SELECT pj.org_id FROM projects pj "
    "WHERE pj.id = drift_scans.project_id)) = %(caller_org)s"
)

#: The ONLY statuses ever written to the ledger (scheduler._persist_scan is the
#: single writer for both Layer A and the CM lane). Migration 050 dropped the
#: status CHECK on purpose - the vocabulary stays closed HERE, at the API edge,
#: via _validate_enum, rather than in storage.
SCAN_STATUSES: Tuple[str, ...] = (STATUS_COMPLETED, STATUS_FAILED)


# ---------------------------------------------------------------------------
# Filter grammar (whitelist of COLUMN NAMES; values always bind as parameters)
# ---------------------------------------------------------------------------

#: Equality filters, filter-name -> column. Static map on purpose: the only
#: text this module interpolates into SQL is a key it declares here.
_EQUALITY_FILTERS: Dict[str, str] = {
    "workspace_id": "workspace_id",
    "project_id": "project_id",
    "source": "source",
    "severity": "severity",
}


# ---------------------------------------------------------------------------
# Row shaping (tolerant of every row type this platform meets)
# ---------------------------------------------------------------------------


def _map_row(row: Any, columns: Tuple[str, ...]) -> Dict[str, Any]:
    """One driver row onto ``columns``, whatever shape the driver returned.

    The tolerance ladder lives HERE once - the per-table mappers delegate to it
    with their own column lists. Accepted shapes, in order: dict; anything with
    a mapping-like ``_mapping`` (SQLAlchemy ``Row``); a callable ``keys()``
    (sqlite3 ``Row``-style); positional list/tuple; otherwise the blank record.
    A short positional row yields ``None`` cells rather than an IndexError.

    WHY the mapping branch accepts more than isinstance(mapping, dict): the
    live adapter returns SQLAlchemy Rows whose ``_mapping`` is a ``RowMapping``
    - NOT a dict subclass - so an isinstance(dict) gate misses it and the
    ladder falls through to a blank record (kanban T9: every inbox field
    rendered as its default). ANY mapping supporting ``.get`` reads the column
    BY NAME; same widening as db.tenant_scope.lookup_org_for_project (e815657).
    """
    blank = {column: None for column in columns}
    if row is None:
        return blank
    if isinstance(row, dict):
        return {column: row.get(column) for column in columns}
    mapping = getattr(row, "_mapping", None)
    if isinstance(mapping, dict) or callable(getattr(mapping, "get", None)):
        return {column: mapping.get(column) for column in columns}
    keys = getattr(row, "keys", None)
    if callable(keys):
        try:
            as_dict = {str(key): row[key] for key in keys()}
            return {column: as_dict.get(column) for column in columns}
        except Exception:  # noqa: BLE001 - fall through to positional handling
            pass
    if isinstance(row, (list, tuple)):
        return {
            column: (row[position] if position < len(row) else None)
            for position, column in enumerate(columns)
        }
    return blank


def _row_as_dict(row: Any) -> Dict[str, Any]:
    """Map one driver row onto :data:`_EVENT_COLUMNS`, whatever its shape.

    Same tolerance as :func:`routers.remediation._row_as_dict`: mappings,
    SQLAlchemy ``Row`` (``_mapping``), sqlite3 ``Row`` (``keys()``) and positional
    tuples. A short row yields ``None`` cells rather than an IndexError.
    """
    return _map_row(row, _EVENT_COLUMNS)


def _row_as_snapshot(row: Any) -> Dict[str, Any]:
    """Map one snapshot row onto :data:`_SNAPSHOT_COLUMNS`, whatever its shape.

    Third member of the per-table mappers in this module (events, CM bindings,
    snapshots): each table gets the column list IT selects, because a shared
    mapper would have to guess which ordinals meant what.
    """
    return _map_row(row, _SNAPSHOT_COLUMNS)


def _snapshot_view(row: Any) -> Dict[str, Any]:
    """One snapshot as the API returns it, with counters CAST to ints.

    ``None`` survives as ``None``: a scan that died mid-pagination genuinely does
    not know its totals, and coercing that to ``0`` would draw a trend line
    claiming the estate emptied out.
    """
    record = _row_as_snapshot(row)
    return {
        "id": str(record.get("id") or ""),
        "workspace_id": str(record.get("workspace_id") or ""),
        "project_id": record.get("project_id"),
        "scan_started_at": _iso(record.get("scan_started_at")),
        "scan_finished_at": _iso(record.get("scan_finished_at")),
        "total_resources": _optional_int(record.get("total_resources")),
        "matched_resources": _optional_int(record.get("matched_resources")),
        "shadow_resources": _optional_int(record.get("shadow_resources")),
        "status": str(record.get("status") or ""),
        "error_detail": record.get("error_detail"),
        "created_at": _iso(record.get("created_at")),
        "updated_at": _iso(record.get("updated_at")),
    }


def _row_as_scan(row: Any) -> Dict[str, Any]:
    """Map one scan-ledger row onto :data:`_SCAN_COLUMNS`, whatever its shape."""
    return _map_row(row, _SCAN_COLUMNS)


def _scan_view(row: Any) -> Dict[str, Any]:
    """One ledger row as the API returns it: datetimes ISO, counters optional.

    ``None`` survives as ``None`` everywhere it is MEANINGFUL - a scan still
    running has no ``finished_at``, and a crash before exit carries no code;
    inventing zeros there would draw trend lines that never happened.
    """
    record = _row_as_scan(row)
    return {
        "id": str(record.get("id") or ""),
        "workspace_id": str(record.get("workspace_id") or ""),
        "project_id": record.get("project_id"),
        "layer": record.get("layer"),
        "tool": record.get("tool"),
        "status": record.get("status"),
        "classification": record.get("classification"),
        "exit_code": _optional_int(record.get("exit_code")),
        "started_at": _iso(record.get("started_at")),
        "finished_at": _iso(record.get("finished_at")),
    }


#: Columns of the CM-binding lookup, in the order the statements select them.
_BINDING_COLUMNS: Tuple[str, ...] = ("id", "project_id", "cm_type", "enabled")


def _row_as_binding(row: Any) -> Dict[str, Any]:
    """Map one ``cm_bindings`` row onto :data:`_BINDING_COLUMNS`, any shape.

    Positional fallback matters: a driver that returns tuples for a named-column
    SELECT still has to be readable, and guessing an order would be worse than
    reading the statement's own column list.
    """
    return _map_row(row, _BINDING_COLUMNS)


def _iso(value: Any) -> Optional[str]:
    """Timestamp -> ISO string, via the scheduler's coercion (naive == UTC)."""
    coerced = _as_utc(value)
    return coerced.isoformat() if coerced is not None else None


def _decoded_diff(value: Any) -> Optional[List[Any]]:
    """Parse the ``attribute_diff`` JSON column into a list, or ``None``.

    ``None`` is MEANINGFUL, not a parse failure: it is the aggregate event's
    "attributed, not detailed". Corrupt JSON also degrades to ``None`` (logged)
    rather than 500-ing an inbox over one bad cell.
    """
    if value in (None, "", b"", bytearray()):
        return None
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (TypeError, ValueError):
            logger.warning("drift event attribute_diff cell is not parsable")
            return None
        return decoded if isinstance(decoded, list) else None
    return None


def _decoded_target_refs(value: Any) -> Optional[Dict[str, Any]]:
    """Parse the ``target_refs`` JSON column into a dict, or ``None``.

    Same tolerance as :func:`_decoded_diff`: ``None`` is MEANINGFUL (no
    correlation was derivable - migration 059's honesty rule), TEXT/bytes cells
    are JSON-decoded, and a corrupt cell degrades to ``None`` with a warning
    rather than 500-ing an inbox over one bad cell. A decoded non-dict (a JSON
    array, say) also degrades to ``None``: the canonical shape is the
    ``{base_address: [host identities]}`` object.
    """
    if value in (None, "", b"", bytearray()):
        return None
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (TypeError, ValueError):
            logger.warning("drift event target_refs cell is not parsable")
            return None
        return decoded if isinstance(decoded, dict) else None
    return None


def _event_view(row: Any, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """One event as the API returns it, INCLUDING its effective status."""
    record = _row_as_dict(row)
    view: Dict[str, Any] = {
        "id": str(record.get("id") or ""),
        "workspace_id": str(record.get("workspace_id") or ""),
        "project_id": record.get("project_id"),
        "source": str(record.get("source") or SOURCE_TOFU),
        "scan_id": record.get("scan_id"),
        "resource_address": record.get("resource_address"),
        "action": record.get("action"),
        "attribute_diff": _decoded_diff(record.get("attribute_diff")),
        "severity": str(record.get("severity") or "medium"),
        "status": str(record.get("status") or "open"),
        "detected_at": _iso(record.get("detected_at")),
        "created_at": _iso(record.get("created_at")),
        "updated_at": _iso(record.get("updated_at")),
        "acknowledged_by": record.get("acknowledged_by"),
        "acknowledged_at": _iso(record.get("acknowledged_at")),
        "snoozed_until": _iso(record.get("snoozed_until")),
        "resolved_by": record.get("resolved_by"),
        "resolved_at": _iso(record.get("resolved_at")),
        "resolution_note": record.get("resolution_note"),
        # Cast, never trusted: a pre-038 row (or a driver handing back the
        # string "0") must read as FALSE rather than as truthy nonsense.
        "advisory_only": bool(record.get("advisory_only")),
        # Migration 058: waiver expiry, None = waived without expiry.
        "waiver_expires_at": _iso(record.get("waiver_expires_at")),
        # Migration 059 (read side, card P4.2): always present, NULL-meaningful.
        # NOTE: ``causal_annotation`` is deliberately NOT here - it is a LIST
        # enrichment derived from candidate queries (see list_events); detail
        # and triage responses stay annotation-free.
        "component_id": (str(record.get("component_id")) if record.get("component_id") else None),
        "target_refs": _decoded_target_refs(record.get("target_refs")),
    }
    view["effective_status"] = _effective_status(view, now or _utc_now())
    return view


def _effective_status(event: Dict[str, Any], now: datetime) -> str:
    """Stored status corrected for elapsed snooze time (stored row untouched).

    A snooze that has run out is, operationally, an open event again. Deriving
    that at READ time means no cron is required to revive it and no write races
    the worker - the expiry is a fact about the clock, not an action anybody took.
    """
    stored = str(event.get("status") or "")
    if stored == "waived":
        # A waiver expires by ARITHMETIC exactly like a snooze does (migration
        # 058): NULL expiry is a deliberate indefinite mute; an elapsed expiry
        # resurfaces the event as open at READ time, stored row untouched.
        expiry = _as_utc(event.get("waiver_expires_at"))
        if expiry is None:
            return stored
        aware_now = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        return "open" if aware_now >= expiry else stored
    if stored != "snoozed":
        return stored or "open"
    until = _as_utc(event.get("snoozed_until"))
    if until is None:
        # Snoozed with no expiry recorded: treat as still snoozed rather than
        # resurrecting it on a guess - an unanswered snooze is a deliberate mute.
        return stored
    aware_now = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
    return "open" if aware_now >= until else stored


# ---------------------------------------------------------------------------
# Data-access helpers
# ---------------------------------------------------------------------------


async def _query(adapter: Any, sql: str, params: Dict[str, Any], *, write: bool = False) -> Any:
    runner = getattr(adapter, "execute_query", None) or getattr(adapter, "execute_command", None)
    if write:
        runner = getattr(adapter, "execute_command", None) or getattr(adapter, "execute_query", None)
    if runner is None:
        raise RuntimeError("adapter exposes neither execute_query nor execute_command")
    result = runner(sql, params)
    if hasattr(result, "__await__"):
        result = await result
    return result


def _rows(result: Any) -> List[Any]:
    if result is None:
        return []
    if isinstance(result, (list, tuple)):
        return list(result)
    fetch_all = getattr(result, "fetchall", None)
    if callable(fetch_all):
        try:
            return list(fetch_all())
        except TypeError:
            return []
    return [result]


def _clamp_limit(value: Any) -> int:
    """Clamp a requested page size into ``MIN_LIMIT..MAX_LIMIT`` (never 422)."""
    try:
        requested = int(value)
    except (TypeError, ValueError):
        return DEFAULT_LIMIT
    return max(MIN_LIMIT, min(requested, MAX_LIMIT))


def _coerce_offset(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _expand_multi(values: Any) -> List[str]:
    """Flatten a repeated query parameter OR a comma-separated one into tokens."""
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    tokens: List[str] = []
    for value in values or []:
        for chunk in str(value).split(","):
            stripped = chunk.strip()
            if stripped:
                tokens.append(stripped)
    return tokens


def _int_cell(value: Any) -> int:
    """Int coercion that treats junk as zero rather than raising."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _optional_int(value: Any) -> Optional[int]:
    """Int coercion that PRESERVES the unknown as ``None`` (never zeroes it)."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _scalar_count(rows: List[Any]) -> int:
    """Read a ``COUNT(*)`` result out of whatever shape the driver returned.

    WHY the extra branches: the live adapter hands back SQLAlchemy ``Row``
    objects, which are neither dict nor list/tuple; ``int(Row)`` raises, so
    the old ladder silently reported total=0 on a page that carried rows
    (kanban T9). A one-cell result is read POSITIONALLY here - unlike the row
    mappers there is no column name to trust: the COUNT(*) label varies by
    driver ("count", "COUNT", "count(*)"). ``Row`` is a Sequence in 2.0.36:
    indexable and iterable over its values.
    """
    if not rows:
        return 0
    row = rows[0]
    if isinstance(row, dict):
        return _int_cell(next(iter(row.values()), 0))
    if isinstance(row, (list, tuple)):
        return _int_cell(row[0] if row else 0)
    try:
        return _int_cell(row[0])
    except (TypeError, IndexError, KeyError):
        pass
    try:
        return _int_cell(next(iter(row)))
    except (TypeError, StopIteration):
        pass
    return _int_cell(row)


def _grouped_counts(rows: List[Any]) -> Dict[str, int]:
    """Read ``(<grouping label>, COUNT(*))`` pairs out of GROUP BY results.

    POSITIONAL-first for the same reason as :func:`_scalar_count`: the COUNT
    column's LABEL varies by driver, but the statement's own ORDINALS do not -
    cell 0 is the grouping value, cell 1 the count. A dict row is read by
    insertion order (drivers hand columns back in SELECT order); a SQLAlchemy
    ``Row`` is a Sequence and iterates its values. Junk cells degrade to 0
    rather than raising - a summary is a dashboard aid, not a ledger.
    """
    counts: Dict[str, int] = {}
    for row in rows:
        if isinstance(row, dict):
            values = list(row.values())
        else:
            try:
                values = list(row)
            except TypeError:
                values = [row]
        if not values:
            continue
        label = str(values[0]).strip()
        if label:
            counts[label] = _int_cell(values[1] if len(values) > 1 else 0)
    return counts


def _escape_like(term: str) -> str:
    """Escape LIKE wildcards so a search for ``100%`` finds literal percent.

    Without this, an operator searching for a tag containing ``%`` or ``_`` gets
    every row instead of the one they typed - a bug that reads as "everything
    drifted".
    """
    return str(term).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _validate_enum(token: str, vocabulary: Tuple[str, ...], code: str) -> str:
    """Reject an enum filter outside the closed vocabulary (structured 422)."""
    if token in vocabulary:
        return token
    raise _rejected(
        f"Unknown '{token}'. Known values: {', '.join(vocabulary)}.",
        code,
        {"value": token, "known_values": list(vocabulary)},
    )


def _build_where(
    filters: Dict[str, Any], caller_org: Optional[str] = None
) -> Tuple[str, Dict[str, Any]]:
    """Translate validated filters into ``(WHERE-clause, bound-params)``.

    Clause FRAGMENTS come from :data:`_EQUALITY_FILTERS` or from literals this
    module owns; every USER VALUE is bound by name. Nothing the caller typed is
    concatenated into SQL, which is what makes the dynamic assembly safe.

    ``caller_org`` is PREPENDED as the tenancy clause (T1 mission D-1) and is
    ALWAYS bound - a ``None`` caller org binds NULL, and ``COALESCE(...) =
    NULL`` compares false against every row: a tenant-less caller reads ZERO
    rows rather than everybody's, which is the fail-closed posture the lane
    adopted instead of a role-claim bypass.
    """
    clauses: List[str] = [_EVENT_ORG_SCOPE]
    params: Dict[str, Any] = {"caller_org": caller_org}

    for name, column in _EQUALITY_FILTERS.items():
        value = str(filters.get(name) or "").strip()
        if not value:
            continue
        clauses.append(f"{column} = %({name})s")
        params[name] = value

    statuses = _expand_multi(filters.get("status"))
    if statuses:
        validated = [
            _validate_enum(token, tuple(EVENT_STATUSES), "INVALID_STATUS") for token in statuses
        ]
        placeholders = ", ".join(f"%(status_{position})s" for position in range(len(validated)))
        clauses.append(f"status IN ({placeholders})")
        for position, token in enumerate(validated):
            params[f"status_{position}"] = token

    severities = _expand_multi(filters.get("severity"))
    if severities:
        validated = [
            _validate_enum(token, tuple(SEVERITY_LEVELS), "INVALID_SEVERITY") for token in severities
        ]
        placeholders = ", ".join(
            f"%(severity_{position})s" for position in range(len(validated))
        )
        clauses.append(f"severity IN ({placeholders})")
        for position, token in enumerate(validated):
            params[f"severity_{position}"] = token

    address = str(filters.get("resource_address") or "").strip()
    if address:
        clauses.append("resource_address ILIKE %(address_pattern)s ESCAPE '\\'")
        params["address_pattern"] = f"%{_escape_like(address)}%"

    for name, comparator in (("since", ">="), ("until", "<=")):
        raw = str(filters.get(name) or "").strip()
        if not raw:
            continue
        moment = _as_utc(raw)
        if moment is None:
            raise _rejected(
                f"'{raw}' is not an ISO-8601 timestamp.",
                "INVALID_TIMESTAMP",
                {"filter": name, "value": raw},
            )
        clauses.append(f"detected_at {comparator} %({name})s")
        params[name] = moment

    # The tenancy clause is always present, so the WHERE header is unconditional.
    return f" WHERE {' AND '.join(clauses)}", params


def _build_scan_where(
    filters: Dict[str, Any], caller_org: Optional[str] = None
) -> Tuple[str, Dict[str, Any]]:
    """Translate validated scan filters into ``(WHERE-clause, bound-params)``.

    DELIBERATELY parallel to :func:`_build_where` rather than a generalisation
    of it: that helper is drift_events-specific (severity / detected_at /
    EVENT_STATUSES) and pinned by existing tests, and forcing one function to
    serve two ledgers would couple their vocabularies. The DISCIPLINE is
    identical - clause fragments are literals this module owns, every USER
    VALUE binds by name, nothing typed is concatenated.

    ``caller_org`` is PREPENDED and ALWAYS bound (T1 mission D-1): a NULL
    caller org compares false against everything, so a tenant-less caller
    reads ZERO scan rows instead of everybody's.
    """
    clauses: List[str] = [_SCAN_ORG_SCOPE]
    params: Dict[str, Any] = {"caller_org": caller_org}

    workspace = str(filters.get("workspace_id") or "").strip()
    if workspace:
        # Same grammar the TRIGGER enforces: a filter value that could never
        # have been stored is refused here, not answered with an empty page.
        if not SAFE_NAME_RE.fullmatch(workspace):
            raise _rejected(
                f"'{workspace}' is not a usable workspace id.",
                "UNSAFE_WORKSPACE_ID",
                {"workspace_id": workspace},
            )
        clauses.append("workspace_id = %(workspace_id)s")
        params["workspace_id"] = workspace

    project = str(filters.get("project_id") or "").strip()
    if project:
        clauses.append("project_id = %(project_id)s")
        params["project_id"] = project

    statuses = _expand_multi(filters.get("status"))
    if statuses:
        validated = [
            _validate_enum(token, SCAN_STATUSES, "INVALID_SCAN_STATUS") for token in statuses
        ]
        placeholders = ", ".join(
            f"%(scan_status_{position})s" for position in range(len(validated))
        )
        clauses.append(f"status IN ({placeholders})")
        for position, token in enumerate(validated):
            params[f"scan_status_{position}"] = token

    # The tenancy clause is always present, so the WHERE header is unconditional.
    return f" WHERE {' AND '.join(clauses)}", params


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class TriggerScanRequest(BaseModel):
    """Ask the fleet to go and look.

    Exactly one of ``workspace_id`` or ``all`` must be truthy: a scan with no
    subject is not a request, it is a wasted six-minute provider round trip.
    """

    workspace_id: Optional[str] = Field(
        default=None, description="Sandbox to probe. Must satisfy the scheduler's name grammar."
    )
    project_id: Optional[str] = Field(
        default=None, description="Optional project the sandbox belongs to (labels the scan)."
    )
    all: Optional[bool] = Field(
        default=None, description="Truthy: sweep EVERY due workspace instead of one."
    )


class TriggerCmScanRequest(BaseModel):
    """Ask the configuration-management fleet to go and look (F2.7).

    Targets are mutually inclusive rather than exclusive: ``all`` sweeps every
    enabled binding, ``binding_id`` probes exactly one, ``project_id`` probes
    every enabled binding of one project. Supplying several composes them, which
    is what an operator refreshing one project's fleet after a change expects.
    """

    binding_id: Optional[str] = Field(
        default=None, description="Single CM binding to probe (must exist and be enabled)."
    )
    project_id: Optional[str] = Field(
        default=None, description="Probe every enabled binding belonging to this project."
    )
    all: bool = Field(
        default=False, description="Truthy: sweep EVERY enabled binding instead of selecting."
    )


class SnoozeEventRequest(BaseModel):
    """Mute one event for a bounded stretch of hours."""

    hours: float = Field(..., description=f"Snooze length in hours ({MIN_SNOOZE_HOURS}-{MAX_SNOOZE_HOURS:.0f}).")


class ResolveEventRequest(BaseModel):
    """Close one event, optionally explaining why."""

    note: Optional[str] = Field(
        default=None, description=f"Free-text justification (<= {MAX_NOTE_LENGTH} characters)."
    )


class DriftEventActionRequest(BaseModel):
    """Waive or dismiss one finding (kanban 4.2)."""

    status: str = Field(..., description="Exactly 'waived' or 'dismissed'.")
    waiver_expiry: Optional[str] = Field(
        default=None, description="ISO-8601 expiry for a waiver; ignored for dismissals."
    )
    justification: Optional[str] = Field(
        default=None, description=f"Free text (<= {MAX_NOTE_LENGTH} characters)."
    )


def _default_shadow_regions() -> List[str]:
    """Single-element default pulled from the service (imported lazily).

    Lazy on purpose: mounting this router must not drag the AWS-facing service -
    and everything it imports - into process start for a value used by ONE field.
    """
    from services.shadow_infra_detector import DEFAULT_REGION

    return [DEFAULT_REGION]


def _default_shadow_resource_types() -> List[str]:
    """The default quartet of Config types worth sweeping (see the service)."""
    from services.shadow_infra_detector import DEFAULT_RESOURCE_TYPES

    return list(DEFAULT_RESOURCE_TYPES)


class ShadowInfraScanRequest(BaseModel):
    """Ask the fleet to go and look for UNDECLARED infrastructure (F2.9).

    ``workspace_id`` is mandatory and singular: shadow detection correlates one
    sandbox's declared state against one account's inventory, and a scan with no
    subject would report the whole estate as shadow.
    """

    workspace_id: str = Field(..., description="Sandbox to scan. Must satisfy the name grammar.")
    project_id: Optional[str] = Field(
        default=None, description="Optional project the sandbox belongs to (labels the scan)."
    )
    regions: Optional[List[str]] = Field(
        default_factory=_default_shadow_regions,
        description=f"AWS regions to pull (<= {MAX_SHADOW_REGIONS}). Empty = the default region.",
    )
    resource_types: Optional[List[str]] = Field(
        default_factory=_default_shadow_resource_types,
        description=(
            f"Config resource types to sweep (<= {MAX_SHADOW_RESOURCE_TYPES}). "
            "Empty = the default quartet."
        ),
    )


# ---------------------------------------------------------------------------
# Triage guards (shared by the three mutation routes)
# ---------------------------------------------------------------------------


def _require_ident(event_id: str) -> str:
    """Non-empty id or a structured 404 (an empty path segment is not a lookup)."""
    ident = str(event_id or "").strip()
    if not ident:
        raise _http(404, "DRIFT_EVENT_NOT_FOUND", "A drift event id is required.")
    return ident


def _refuse_if_resolved(event_id: str, record: Dict[str, Any]) -> None:
    """409 on a terminal state, carrying the status the caller missed."""
    stored = str(record.get("status") or "")
    if stored not in (STATUS_RESOLVED, STATUS_ACCEPTED):
        return
    raise _http(
        409,
        "DRIFT_EVENT_ALREADY_RESOLVED",
        f"Drift event '{event_id}' is already '{stored}'.",
        {"event_id": event_id, "current_status": stored},
    )


# ---------------------------------------------------------------------------
# Shared lookup (four routes need "this event, or a structured 404")
# ---------------------------------------------------------------------------


async def _load_event(
    adapter: Any, event_id: str, caller_org: Optional[str] = None
) -> Dict[str, Any]:
    """Fetch one row WITHIN THE CALLER'S ORG, or raise a structured 404.

    A cross-tenant id surfaces as the same 404 as a nonexistent one: an event
    that exists belongs to somebody else, and confirming otherwise would leak
    existence across the tenant boundary.
    """
    rows = _rows(
        await _query(adapter, _FIND_EVENT_SQL, {"event_id": event_id, "caller_org": caller_org})
    )
    if not rows:
        raise _http(404, "DRIFT_EVENT_NOT_FOUND", f"No drift event with id '{event_id}'.")
    return _row_as_dict(rows[0])


async def _transition(
    adapter: Any,
    *,
    event_id: str,
    sql: str,
    params: Dict[str, Any],
    action: str,
    who: str,
    caller_org: Optional[str] = None,
) -> Dict[str, Any]:
    """Run a guarded UPDATE, then re-SELECT and serialize what actually landed.

    The re-select is not ceremony: the UPDATE's status guard may have lost a
    race, and answering with the REQUESTED state would let the API describe a
    transition that never happened.
    """
    # The tenancy binding rides ALONGSIDE every guard: a caller_org the row does
    # not belong to makes the UPDATE match zero rows (defense in depth behind
    # the _load_event 404 above).
    guarded = {**params, "caller_org": caller_org}
    try:
        await _query(adapter, sql, guarded, write=True)
    except Exception as exc:  # noqa: BLE001 - a dead store is a 500, not a traceback
        logger.error("failed to %s drift event %s: %s", action, event_id, exc)
        raise _http(500, "DRIFT_UPDATE_FAILED", f"Could not {action} the drift event.") from exc

    stored = _rows(
        await _query(
            adapter, _FIND_EVENT_SQL, {"event_id": event_id, "caller_org": caller_org}
        )
    )
    view = _event_view(stored[0] if stored else None)
    logger.info("drift event %s -> %s by %s", event_id, view.get("status") or "?", who or "anonymous")
    return view


# ---------------------------------------------------------------------------
# Tenant guards for the SCAN triggers (T1 mission D-1)
# ---------------------------------------------------------------------------


async def _refuse_cross_org_project(
    adapter: Optional[Any],
    project_id: str,
    caller_org: Optional[str],
    *,
    route: str,
) -> None:
    """403 ``PROJECT_ORG_MISMATCH`` when a labelled project belongs to ANOTHER org.

    The trigger verbs stay DB-optional by design (publishing needs no store), so
    with no adapter the probe is SKIPPED with a warning rather than demanded: a
    mislabelled row is an attribution problem the worker's own stamping and the
    read-side COALESCE already contain, not a reason to refuse the probe. A
    project whose org cannot be resolved (unknown id, unclaimed sandbox) also
    passes here - the worker will stamp NULL and org readers will not see it.
    """
    if not project_id:
        return
    if adapter is None:
        logger.warning(
            "%s cannot verify project '%s' against the caller org: no database adapter",
            route,
            project_id,
        )
        return
    project_org = await lookup_org_for_project(adapter, project_id)
    if project_org is None:
        logger.warning(
            "%s: project '%s' has no resolvable org; scan will be written unattributed",
            route,
            project_id,
        )
        return
    if project_org != caller_org:
        raise _http(
            403,
            "PROJECT_ORG_MISMATCH",
            f"Project '{project_id}' does not belong to your organisation.",
            {"project_id": project_id},
        )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post("/scans", status_code=202, dependencies=SCAN_GATE)
async def trigger_scan(
    request: Request,
    body: TriggerScanRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_drift_adapter),
) -> Dict[str, Any]:
    """Publish a drift probe and answer 202 with where it went.

    202, never 201: the promise is "somebody will look", not "here is the
    result". Six minutes of provider calls do not fit inside a request, and the
    verdict lands in the ledger asynchronously.

    Deliberately NEEDS NO DATABASE. Publishing to the queue is all this verb
    does; the worker owns the adapter that writes. Demanding a store here would
    make a DB-less control plane unable to ask for a scan it is perfectly able
    to receive.

    The tasks are imported LAZILY: mounting this router must not require a
    broker at import time (same habit :mod:`routers.remediation` follows).
    """
    workspace_id = str(body.workspace_id or "").strip()
    project_id = str(body.project_id or "").strip()
    sweep_all = bool(body.all)

    # T1 mission D-1: a caller may not LABEL work with another org's project.
    # Compute consumption stays ability-gated (Risks #6); this only stops
    # mislabelled rows. DB-less control planes skip the probe (warn-logged).
    await _refuse_cross_org_project(
        adapter, project_id, current_org_id(request), route="POST /scans"
    )

    if workspace_id and not SAFE_NAME_RE.fullmatch(workspace_id):
        # The scheduler refuses unsafe names too; refusing HERE means the caller
        # hears about it immediately instead of via a silently-skipped task.
        raise _rejected(
            f"'{workspace_id}' is not a usable workspace id.",
            "UNSAFE_WORKSPACE_ID",
            {"workspace_id": workspace_id},
        )
    if not workspace_id and not sweep_all:
        raise _rejected(
            "Provide 'workspace_id' to probe one sandbox, or 'all': true to sweep.",
            "SCAN_TARGET_REQUIRED",
        )

    try:
        from celery_worker import drift_scan_all, drift_scan_workspace

        enqueued = 0
        if workspace_id:
            drift_scan_workspace.delay({"workspace_id": workspace_id, "project_id": project_id})
            enqueued += 1
        if sweep_all:
            drift_scan_all.delay()
            enqueued += 1
    except Exception as exc:  # noqa: BLE001 - a dead broker is a 503, not a lie
        logger.error("drift scan could not be queued: %s", exc)
        raise _http(
            503,
            "DRIFT_ENQUEUE_FAILED",
            "The drift scan was NOT queued (broker unreachable: "
            f"{type(exc).__name__}). Nothing was scheduled.",
            {"queue": DRIFT_QUEUE},
        ) from exc

    logger.info(
        "drift scan%s queued by %s (workspace=%s sweep=%s)",
        "" if enqueued == 1 else "s",
        _user_id(user) or "anonymous",
        workspace_id or "-",
        sweep_all,
    )
    return {"enqueued": enqueued, "queue": DRIFT_QUEUE}


@router.post("/scans/cm", status_code=202, dependencies=SCAN_GATE)
async def trigger_cm_scan(
    request: Request,
    body: TriggerCmScanRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_drift_adapter),
) -> Dict[str, Any]:
    """Queue configuration-management drift probes (F2.7, Layer B).

    202 for the same reason ``POST /scans`` is: the promise is "somebody will
    verify", and a CM run boots a container and talks to managed nodes.

    Unlike ``POST /scans`` this verb NEEDS a database - bindings live in it, so
    "does this target exist and is it enabled?" cannot be answered from the
    broker. Answering 202 for a binding that was deleted last Tuesday would be
    a polite lie, so the lookup happens first and refusals are structured.

    Tasks are imported LAZILY (same habit as :func:`trigger_scan`): mounting this
    router must not require a broker at import time.
    """
    if adapter is None:
        raise _requires_database()

    binding_id = str(body.binding_id or "").strip()
    project_id = str(body.project_id or "").strip()
    sweep_all = bool(body.all)
    # T1 mission D-1: tenancy for the CM lane is proven through
    # ``projects.org_id`` of the binding's project - NOT ``cm_bindings.org_id``,
    # whose INSERTs omit the column today (routers/cm.py), so it is unreliable.
    caller_org = current_org_id(request)

    if binding_id and not SAFE_NAME_RE.fullmatch(binding_id):
        raise _rejected(
            f"'{binding_id}' is not a usable binding id.",
            "UNSAFE_BINDING_ID",
            {"binding_id": binding_id},
        )
    if not binding_id and not project_id and not sweep_all:
        raise _rejected(
            "Provide 'binding_id', 'project_id', or 'all': true to sweep every binding.",
            "SCAN_TARGET_REQUIRED",
        )

    enqueued = 0
    try:
        from celery_worker import cm_drift_probe_binding, cm_drift_sweep_all

        if binding_id:
            rows = _rows(await _query(adapter, _FIND_CM_BINDING_SQL, {"binding_id": binding_id}))
            if not rows:
                raise _http(
                    404,
                    "CM_BINDING_NOT_FOUND",
                    f"No CM binding with id '{binding_id}'.",
                    {"binding_id": binding_id},
                )
            record = _row_as_binding(rows[0])
            if not record.get("enabled"):
                # Probing a binding an operator DISABLED would resurrect exactly
                # the work they switched off - the loudest betrayal of a setting.
                raise _rejected(
                    f"CM binding '{binding_id}' is disabled.",
                    "CM_BINDING_DISABLED",
                    {"binding_id": binding_id},
                )
            # Cross-tenant bindings surface as the SAME 404 as unknown ones:
            # confirming existence would leak another org's inventory. A
            # tenant-less caller (org None) fails closed here too - no bypass.
            binding_project = str(record.get("project_id") or "").strip()
            binding_org = (
                await lookup_org_for_project(adapter, binding_project)
                if binding_project
                else None
            )
            if not caller_org or binding_org != caller_org:
                raise _http(
                    404,
                    "CM_BINDING_NOT_FOUND",
                    f"No CM binding with id '{binding_id}'.",
                    {"binding_id": binding_id},
                )
            cm_drift_probe_binding.delay(binding_id)
            enqueued += 1

        if project_id:
            project_org = await lookup_org_for_project(adapter, project_id)
            if project_org is not None and project_org != caller_org:
                # A resolvable, foreign project: same structured 404 as a
                # missing binding (no existence leak). Unresolvable projects
                # fall through to the binding listing below, which finds
                # nothing for them anyway.
                raise _http(
                    404,
                    "CM_BINDING_NOT_FOUND",
                    f"No CM binding visible for project '{project_id}'.",
                    {"project_id": project_id},
                )
            rows = _rows(
                await _query(adapter, _LIST_ENABLED_CM_BINDINGS_SQL, {"project_id": project_id})
            )
            if not rows:
                raise _rejected(
                    f"No enabled CM bindings for project '{project_id}'.",
                    "CM_NO_ENABLED_BINDINGS",
                    {"project_id": project_id},
                )
            for row in rows:
                target = _row_as_binding(row)
                candidate = str(target.get("id") or "").strip()
                if candidate:
                    cm_drift_probe_binding.delay(candidate)
                    enqueued += 1

        if sweep_all:
            cm_drift_sweep_all.delay()
            enqueued += 1
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - a dead broker is a 503, not a lie
        logger.error("cm drift scan could not be queued: %s", exc)
        raise _http(
            503,
            "CM_DRIFT_ENQUEUE_FAILED",
            "The CM drift scan was NOT queued (broker unreachable: "
            f"{type(exc).__name__}). Nothing was scheduled.",
            {"queue": CM_DRIFT_QUEUE},
        ) from exc

    logger.info(
        "cm drift scan%s queued by %s (binding=%s project=%s sweep=%s)",
        "" if enqueued == 1 else "s",
        _user_id(user) or "anonymous",
        binding_id or "-",
        project_id or "-",
        sweep_all,
    )
    return {"enqueued": enqueued, "queue": CM_DRIFT_QUEUE}


@router.get("/scans")
async def list_scans(
    request: Request,
    workspace_id: Optional[str] = Query(default=None, description="Restrict to one sandbox."),
    project_id: Optional[str] = Query(default=None, description="Restrict to one project."),
    status: Optional[List[str]] = Query(default=None, description="Repeatable/comma list of states."),
    limit: int = Query(default=DEFAULT_LIMIT, description=f"Page size (clamped 1..{MAX_LIMIT})."),
    offset: int = Query(default=0, description="Rows to skip before paging."),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_drift_adapter),
) -> Dict[str, Any]:
    """Scan history: filtered, paginated, newest probe first.

    The raw LEDGER read path behind the frontend trends view - what the
    schedulers REPORTED, not yet normalized into events. ``total`` reflects the
    FILTERS, not the page (house convention, same as ``list_events``), so a
    client can paginate without a second counting query of its own.

    Authz is ``verify_access_token`` + the org-scope predicate ONLY, with NO
    ability gate: GET routes are ability-exempt by the documented house rule
    (see routers/abilities.py exemptions register), and reading history is not
    the ``drift:scan`` action - gating this on it would deny trend charts to
    every member who may not queue probes.
    """
    if adapter is None:
        raise _requires_database()

    where, params = _build_scan_where(
        {"workspace_id": workspace_id, "project_id": project_id, "status": status},
        caller_org=current_org_id(request),
    )
    params["limit"] = _clamp_limit(limit)
    params["offset"] = _coerce_offset(offset)

    try:
        total_rows = _rows(await _query(adapter, f"{_COUNT_SCANS_SQL}{where}", dict(params)))
        rows = _rows(
            await _query(
                adapter,
                f"{_SELECT_SCAN_COLUMNS_SQL}{where} "
                "ORDER BY started_at DESC, id LIMIT %(limit)s OFFSET %(offset)s",
                params,
            )
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - a missing table is not a 500 to hide
        logger.error("failed to list drift scans: %s", exc)
        raise _http(500, "SCAN_HISTORY_QUERY_FAILED", "Could not read scan history.") from exc

    return {"items": [_scan_view(row) for row in rows], "total": _scalar_count(total_rows)}


@router.post("/shadow-infra/scan", status_code=202, dependencies=SCAN_GATE)
async def trigger_shadow_scan(
    request: Request,
    body: ShadowInfraScanRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_drift_adapter),
) -> Dict[str, Any]:
    """Queue a Layer-B shadow-infrastructure scan (F2.9).

    202 for the same reason ``POST /scans`` is: the promise is "somebody will
    pull the inventory", and a paginated Config walk over a large estate does
    not fit inside a request.

    Like ``POST /scans`` this verb NEEDS NO DATABASE - publishing is all it does,
    and the worker owns the adapter that writes the snapshot row. The injected
    ``adapter`` exists for symmetry with the other triggers (and so tests can
    supply one); demanding a store here would make a DB-less control plane unable
    to ask for a scan it is perfectly able to receive.

    ``snapshot_id`` is minted HERE and forwarded to the worker, which is why the
    response can quote the id the scan will actually report under: an accepted
    request you cannot follow is not much of an acceptance.

    Tasks are imported LAZILY (same habit as :func:`trigger_scan`): mounting this
    router must not require a broker at import time.
    """
    # T1 mission D-1: same project-labelling guard as POST /scans. The adapter
    # stays OPTIONAL (published work needs no store); without one the probe is
    # skipped with a warning rather than refused.
    await _refuse_cross_org_project(
        adapter,
        str(body.project_id or "").strip(),
        current_org_id(request),
        route="POST /shadow-infra/scan",
    )

    workspace_id = str(body.workspace_id or "").strip()
    if not workspace_id:
        raise _rejected(
            "Provide 'workspace_id': shadow detection correlates ONE sandbox's state.",
            "SCAN_TARGET_REQUIRED",
        )
    if not SAFE_NAME_RE.fullmatch(workspace_id):
        raise _rejected(
            f"'{workspace_id}' is not a usable workspace id.",
            "UNSAFE_WORKSPACE_ID",
            {"workspace_id": workspace_id},
        )

    regions = _expand_multi(body.regions)
    if not regions:
        regions = _default_shadow_regions()
    if len(regions) > MAX_SHADOW_REGIONS:
        raise _rejected(
            f"At most {MAX_SHADOW_REGIONS} regions per scan.",
            "TOO_MANY_SHADOW_REGIONS",
            {"requested": len(regions), "max_regions": MAX_SHADOW_REGIONS},
        )

    resource_types = _expand_multi(body.resource_types)
    if not resource_types:
        resource_types = _default_shadow_resource_types()
    if len(resource_types) > MAX_SHADOW_RESOURCE_TYPES:
        raise _rejected(
            f"At most {MAX_SHADOW_RESOURCE_TYPES} resource types per scan.",
            "TOO_MANY_SHADOW_RESOURCE_TYPES",
            {"requested": len(resource_types), "max_types": MAX_SHADOW_RESOURCE_TYPES},
        )

    snapshot_id = uuid.uuid4().hex
    payload: Dict[str, Any] = {
        "workspace_id": workspace_id,
        "project_id": str(body.project_id or "").strip() or None,
        "regions": regions,
        "resource_types": resource_types,
        "snapshot_id": snapshot_id,
    }

    try:
        from celery_worker import shadow_infra_detect

        shadow_infra_detect.delay(payload)
    except Exception as exc:  # noqa: BLE001 - a dead broker is a 503, not a lie
        logger.error("shadow infra scan could not be queued: %s", exc)
        raise _http(
            503,
            "SHADOW_INFRA_ENQUEUE_FAILED",
            "The shadow infrastructure scan was NOT queued (broker unreachable: "
            f"{type(exc).__name__}). Nothing was scheduled.",
            {"queue": SHADOW_INFRA_QUEUE},
        ) from exc

    logger.info(
        "shadow infra scan %s queued by %s (workspace=%s regions=%s)",
        snapshot_id,
        _user_id(user) or "anonymous",
        workspace_id,
        ",".join(regions),
    )
    return {"queued": True, "snapshot_id": snapshot_id, "queue": SHADOW_INFRA_QUEUE}


@router.get("/shadow-infra/history")
async def list_shadow_scan_history(
    request: Request,
    workspace_id: Optional[str] = Query(default=None, description="Restrict to one sandbox."),
    limit: int = Query(default=DEFAULT_LIMIT, description=f"Page size (clamped 1..{MAX_LIMIT})."),
    offset: int = Query(default=0, description="Rows to skip before paging."),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_drift_adapter),
) -> Dict[str, Any]:
    """Past Layer-B scans, newest first - the trend line and the debugging aid.

    ``total`` reflects the FILTERS, not the page, so a client can paginate
    without a second counting query. Failed and abandoned (``running``) scans are
    returned too: a scan that vanished is exactly the kind of row this endpoint
    exists to reveal.
    """
    if adapter is None:
        raise _requires_database()

    # Tenancy first (T1 mission D-1): always bound, NULL caller org => zero rows.
    clauses: List[str] = [_SNAPSHOT_ORG_SCOPE]
    params: Dict[str, Any] = {"caller_org": current_org_id(request)}
    scoped = str(workspace_id or "").strip()
    if scoped:
        if not SAFE_NAME_RE.fullmatch(scoped):
            raise _rejected(
                f"'{scoped}' is not a usable workspace id.",
                "UNSAFE_WORKSPACE_ID",
                {"workspace_id": scoped},
            )
        clauses.append("workspace_id = %(workspace_id)s")
        params["workspace_id"] = scoped

    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    params["limit"] = _clamp_limit(limit)
    params["offset"] = _coerce_offset(offset)

    try:
        total_rows = _rows(await _query(adapter, f"{_COUNT_SNAPSHOTS_SQL}{where}", dict(params)))
        rows = _rows(
            await _query(
                adapter,
                f"{_SELECT_SNAPSHOTS_SQL}{where} "
                "ORDER BY scan_started_at DESC, id LIMIT %(limit)s OFFSET %(offset)s",
                params,
            )
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - a missing table is not a 500 to hide
        logger.error("failed to list shadow snapshots: %s", exc)
        raise _http(
            500,
            "SHADOW_HISTORY_QUERY_FAILED",
            "Could not read shadow scan history.",
        ) from exc

    return {"snapshots": [_snapshot_view(row) for row in rows], "total": _scalar_count(total_rows)}


@router.get("/events")
async def list_events(
    request: Request,
    workspace_id: Optional[str] = Query(default=None, description="Restrict to one sandbox."),
    project_id: Optional[str] = Query(default=None, description="Restrict to one project."),
    source: Optional[str] = Query(default=None, description="Producer, e.g. 'tofu'."),
    severity: Optional[str] = Query(default=None, description="Repeatable/comma list of ranks."),
    status: Optional[List[str]] = Query(default=None, description="Repeatable/comma list of states."),
    resource_address: Optional[str] = Query(default=None, description="Substring match on the address."),
    since: Optional[str] = Query(default=None, description="ISO-8601 lower bound on detected_at."),
    until: Optional[str] = Query(default=None, description="ISO-8601 upper bound on detected_at."),
    limit: int = Query(default=DEFAULT_LIMIT, description=f"Page size (clamped 1..{MAX_LIMIT})."),
    offset: int = Query(default=0, description="Rows to skip before paging."),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_drift_adapter),
) -> Dict[str, Any]:
    """The drift inbox: filtered, paginated, newest detection first.

    ``total`` reflects the FILTERS, not the page, so a client can paginate
    without a second counting query of its own. An unreadable store is a 500 with
    a code - a missing table is a deployment problem to surface, not an empty
    inbox to disguise.
    """
    if adapter is None:
        raise _requires_database()

    caller_org = current_org_id(request)
    where, params = _build_where(
        {
            "workspace_id": workspace_id,
            "project_id": project_id,
            "source": source,
            "severity": severity,
            "status": _expand_multi(status),
            "resource_address": resource_address,
            "since": since,
            "until": until,
        },
        caller_org=caller_org,
    )
    params["limit"] = _clamp_limit(limit)
    params["offset"] = _coerce_offset(offset)

    try:
        total_rows = _rows(await _query(adapter, f"{_COUNT_EVENTS_SQL}{where}", dict(params)))
        rows = _rows(
            await _query(
                adapter,
                f"{_SELECT_EVENT_COLUMNS_SQL}{where} "
                "ORDER BY detected_at DESC, id LIMIT %(limit)s OFFSET %(offset)s",
                params,
            )
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - a missing table is not a 500 to hide
        logger.error("failed to list drift events: %s", exc)
        raise _http(500, "DRIFT_QUERY_FAILED", "Could not read drift events.") from exc

    now = _utc_now()
    views = [_event_view(row, now=now) for row in rows]
    await _attach_causal_annotations(views, adapter, caller_org)
    payload: Dict[str, Any] = {"items": views, "total": _scalar_count(total_rows)}
    # Card P4.2: the grouped envelope appears ONLY when at least one page item
    # carries a component_id; legacy pages keep the byte-exact {items, total}.
    grouped = build_component_groups(views)
    if grouped is not None:
        payload.update(grouped)
    return payload


async def _attach_causal_annotations(
    views: List[Dict[str, Any]], adapter: Any, caller_org: Optional[str]
) -> None:
    """LIST-only enrichment: stamp ``causal_annotation`` on every view (None default).

    The key is ALWAYS present on list items (house style: additive keys ship
    unconditionally rather than conditionally). One candidate query runs, and
    only when at least one view carries non-empty ``target_refs``; ANY failure
    of that query degrades to all-None annotations with a warning - enrichment
    must never sink the inbox ("bookkeeping never sinks the probe").
    """
    annotatable = [
        view
        for view in views
        if isinstance(view.get("target_refs"), dict) and view.get("target_refs")
    ]
    annotations: Dict[str, Optional[Dict[str, Any]]] = {}
    if annotatable:
        try:
            moments = [
                moment
                for moment in (_as_utc(view.get("detected_at")) for view in annotatable)
                if moment is not None
            ]
            if moments:
                lower = min(moments) - timedelta(hours=CAUSAL_WINDOW_HOURS)
                upper = max(moments)
                candidate_rows = _rows(
                    await _query(
                        adapter,
                        _CAUSAL_CANDIDATES_SQL,
                        {
                            "infra_source": SOURCE_TOFU,
                            "causal_lo": lower,
                            "causal_hi": upper,
                            "caller_org": caller_org,
                        },
                    )
                )
                candidates = [_map_row(row, _CAUSAL_CANDIDATE_COLUMNS) for row in candidate_rows]
                annotations = derive_causal_annotations(annotatable, candidates)
        except Exception as exc:  # noqa: BLE001 - a degraded annotation is not a failed inbox
            logger.warning("causal annotation enrichment degraded: %s", exc)
            annotations = {}
    for view in views:
        view["causal_annotation"] = annotations.get(str(view.get("id") or ""))


@router.get("/events/summary")
async def summarize_events(
    request: Request,
    workspace_id: Optional[str] = Query(default=None, description="Restrict to one sandbox."),
    project_id: Optional[str] = Query(default=None, description="Restrict to one project."),
    source: Optional[str] = Query(default=None, description="Producer, e.g. 'tofu'."),
    severity: Optional[str] = Query(default=None, description="Repeatable/comma list of ranks."),
    status: Optional[List[str]] = Query(default=None, description="Repeatable/comma list of states."),
    resource_address: Optional[str] = Query(default=None, description="Substring match on the address."),
    since: Optional[str] = Query(default=None, description="ISO-8601 lower bound on detected_at."),
    until: Optional[str] = Query(default=None, description="ISO-8601 upper bound on detected_at."),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_drift_adapter),
) -> Dict[str, Any]:
    """Fleet counts for the filtered inbox - the header the page does NOT page.

    REGISTERED BEFORE ``/events/{event_id}`` ON PURPOSE: FastAPI matches routes
    in registration order, so a later static path would be captured by the
    dynamic one and answered as an unknown-event 404.

    Every count is computed SERVER-SIDE over ALL filtered rows (COUNT / GROUP
    BY), never over a loaded page - there is no page here to undercount. The
    filter grammar, validation and tenancy are IDENTICAL to ``list_events``
    (same :func:`_build_where`, same fail-closed NULL-org posture); only the
    projection differs. The two proposal counters are scoped by project + org
    (proposals carry no workspace/severity axis), and both count maps 0-fill the
    closed vocabularies so the payload's keys never shift under the consumer.
    """
    if adapter is None:
        raise _requires_database()

    caller_org = current_org_id(request)
    where, params = _build_where(
        {
            "workspace_id": workspace_id,
            "project_id": project_id,
            "source": source,
            "severity": severity,
            "status": _expand_multi(status),
            "resource_address": resource_address,
            "since": since,
            "until": until,
        },
        caller_org=caller_org,
    )

    # The proposal counters reference ONLY the tenant anchor and (when the
    # caller narrowed by project) that project - proposals carry no other
    # filter axis. Bind EXACTLY those: the live adapter rewrites %(name)s into
    # SQLAlchemy text() named binds (db/adapters/postgres_adapter.py:3774-3778),
    # and each statement should receive precisely the parameters it references.
    proposal_params: Dict[str, Any] = {"caller_org": caller_org}
    proposal_scope = ""
    project_filter = str(project_id or "").strip()
    if project_filter:
        proposal_scope = " AND project_id = %(project_id)s"
        proposal_params["project_id"] = project_filter

    try:
        total_rows = _rows(await _query(adapter, f"{_COUNT_EVENTS_SQL}{where}", dict(params)))
        severity_rows = _rows(
            await _query(adapter, f"{_SUMMARY_SEVERITY_SQL}{where} GROUP BY severity", dict(params))
        )
        status_rows = _rows(
            await _query(adapter, f"{_SUMMARY_STATUS_SQL}{where} GROUP BY status", dict(params))
        )
        awaiting_rows = _rows(
            await _query(
                adapter, f"{_COUNT_AWAITING_APPROVAL_SQL}{proposal_scope}", dict(proposal_params)
            )
        )
        fixes_rows = _rows(
            await _query(
                adapter, f"{_COUNT_FIXES_APPLIED_WEEK_SQL}{proposal_scope}", dict(proposal_params)
            )
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - a missing table is not a 500 to hide
        logger.error("failed to summarize drift events: %s", exc)
        raise _http(
            500, "DRIFT_SUMMARY_QUERY_FAILED", "Could not compute drift summary counts."
        ) from exc

    severity_counts = _grouped_counts(severity_rows)
    status_counts = _grouped_counts(status_rows)
    return {
        "total": _scalar_count(total_rows),
        # Loudest rank first (the heat strip reads left-to-right); every rank
        # present even at zero so the consumer never guards a missing key.
        "severity_counts": {
            level: severity_counts.get(level, 0) for level in SEVERITY_LEVELS[::-1]
        },
        "status_counts": {state: status_counts.get(state, 0) for state in EVENT_STATUSES},
        "awaiting_approval_count": _scalar_count(awaiting_rows),
        "fixes_applied_this_week": _scalar_count(fixes_rows),
    }


@router.get("/workspaces")
async def list_workspaces(
    request: Request,
    project_id: Optional[str] = Query(default=None, description="Restrict to one project."),
    limit: int = Query(default=DEFAULT_LIMIT, description=f"Page size (clamped 1..{MAX_LIMIT})."),
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_drift_adapter),
) -> Dict[str, Any]:
    """Every sandbox the fleet has SEEN - evented or merely probed.

    The workspace picker's source of truth: a sandbox that only ever appears in
    the scan ledger is still a legitimate scan TARGET, so the scan side joins
    the event side (zero events, NO invented ``last_detected_at`` - a scan is
    not a detection). Both sides carry the tenant anchor and the optional
    project narrowing; ``total`` counts the FULL filtered set, not the page
    (house doctrine, same as ``list_events`` / ``list_scans``).
    """
    if adapter is None:
        raise _requires_database()

    caller_org = current_org_id(request)
    event_clauses: List[str] = [_EVENT_ORG_SCOPE]
    scan_clauses: List[str] = [_SCAN_ORG_SCOPE]
    params: Dict[str, Any] = {"caller_org": caller_org}
    project_filter = str(project_id or "").strip()
    if project_filter:
        event_clauses.append("project_id = %(project_id)s")
        scan_clauses.append("project_id = %(project_id)s")
        params["project_id"] = project_filter
    event_where = " WHERE " + " AND ".join(event_clauses)
    scan_where = " WHERE " + " AND ".join(scan_clauses)

    # Branch two excludes any sandbox the event side already reports, so the
    # UNION yields exactly one row per workspace (NOT EXISTS is NULL-safe,
    # unlike NOT IN). The inner correlation names the OUTER table explicitly;
    # unqualified ``project_id`` inside each branch resolves to that branch's
    # own table (innermost scope wins), exactly as the COALESCE subqueries rely
    # on at :270-271.
    union_sql = (
        "SELECT workspace_id, COUNT(*) AS event_count, MAX(detected_at) AS last_detected_at "
        f"FROM drift_events{event_where} GROUP BY workspace_id "
        "UNION ALL "
        "SELECT drift_scans.workspace_id, 0, NULL "
        f"FROM drift_scans{scan_where} "
        "AND drift_scans.workspace_id NOT EXISTS ("
        "SELECT 1 FROM drift_events"
        f"{event_where} AND drift_events.workspace_id = drift_scans.workspace_id"
        ")"
    )

    try:
        # COUNT first, while ``params`` still carries ONLY what the union
        # references (caller_org + optional project_id); ``limit`` is bound onto
        # the page query alone, immediately below.
        total_rows = _rows(
            await _query(adapter, _COUNT_WORKSPACES_SQL.format(union_sql), dict(params))
        )
        params["limit"] = _clamp_limit(limit)
        rows = _rows(await _query(adapter, _SELECT_WORKSPACES_SQL.format(union_sql), params))
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - a missing table is not a 500 to hide
        logger.error("failed to list drift workspaces: %s", exc)
        raise _http(500, "WORKSPACES_QUERY_FAILED", "Could not read drift workspaces.") from exc

    items: List[Dict[str, Any]] = []
    for row in rows:
        record = _map_row(row, ("workspace_id", "event_count", "last_detected_at"))
        items.append(
            {
                "workspace_id": str(record.get("workspace_id") or ""),
                "event_count": _int_cell(record.get("event_count")),
                "last_detected_at": _iso(record.get("last_detected_at")),
            }
        )
    return {"items": items, "total": _scalar_count(total_rows)}


@router.get("/events/{event_id}")
async def get_event(
    request: Request,
    event_id: str,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_drift_adapter),
) -> Dict[str, Any]:
    """One event in full, including its decoded attribute diff."""
    if adapter is None:
        raise _requires_database()
    ident = _require_ident(event_id)

    record = await _load_event(adapter, ident, current_org_id(request))
    return _event_view(record, now=_utc_now())


@router.get("/events/{event_id}/diff")
async def get_event_diff(
    request: Request,
    event_id: str,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_drift_adapter),
) -> Dict[str, Any]:
    """Just the deltas - the payload a remediation drafter actually consumes.

    ``parsed`` distinguishes the two honest kinds of null: ``False`` means the
    scan produced an AGGREGATE event (something differed, attribution failed),
    and the client should re-run a scan rather than conclude "no changes".
    """
    if adapter is None:
        raise _requires_database()
    ident = _require_ident(event_id)

    record = await _load_event(adapter, ident, current_org_id(request))
    diff = _decoded_diff(record.get("attribute_diff"))
    return {
        "event_id": str(record.get("id") or ident),
        "resource_address": record.get("resource_address"),
        "action": record.get("action"),
        "severity": str(record.get("severity") or "medium"),
        "attribute_diff": diff,
        "parsed": diff is not None,
    }


@router.post(
    "/events/{event_id}/ack",
    dependencies=[Depends(require_ability("drift:acknowledge"))],
)
async def acknowledge_event(
    request: Request,
    event_id: str,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_drift_adapter),
) -> Dict[str, Any]:
    """Mark an event seen (``open``/``snoozed`` -> ``acknowledged``).

    Acknowledgement is the cheapest triage act there is and stays available from
    a snooze: deciding to look at something overrides deciding to look later.
    Resolving is the only refusal (409) - reopening a settled case through the
    back door would erode the audit trail.
    """
    if adapter is None:
        raise _requires_database()
    ident = _require_ident(event_id)
    caller_org = current_org_id(request)
    record = await _load_event(adapter, ident, caller_org)
    _refuse_if_resolved(ident, record)

    who = _user_id(user)
    return await _transition(
        adapter,
        event_id=ident,
        sql=_ACK_EVENT_SQL,
        params={"event_id": ident, "who": who, "now": _utc_now()},
        action="acknowledge",
        who=who,
        caller_org=caller_org,
    )


@router.post(
    "/events/{event_id}/snooze",
    dependencies=[Depends(require_ability("drift:snooze"))],
)
async def snooze_event(
    request: Request,
    event_id: str,
    body: SnoozeEventRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_drift_adapter),
) -> Dict[str, Any]:
    """Mute an event until ``now + hours`` (``resolved`` => 409).

    Bounds are enforced rather than clamped: a snooze of zero seconds is a
    no-op dressed as an action, and a thousand-year snooze is deletion with
    extra steps.
    """
    if adapter is None:
        raise _requires_database()
    ident = _require_ident(event_id)

    try:
        hours = float(body.hours)
    except (TypeError, ValueError):
        raise _rejected("'hours' must be a number.", "INVALID_SNOOZE_HOURS") from None
    if not (MIN_SNOOZE_HOURS <= hours <= MAX_SNOOZE_HOURS):
        raise _rejected(
            f"'hours' must be between {MIN_SNOOZE_HOURS} and {MAX_SNOOZE_HOURS:g}.",
            "INVALID_SNOOZE_HOURS",
            {"hours": hours, "min_hours": MIN_SNOOZE_HOURS, "max_hours": MAX_SNOOZE_HOURS},
        )

    caller_org = current_org_id(request)
    record = await _load_event(adapter, ident, caller_org)
    _refuse_if_resolved(ident, record)

    now = _utc_now()
    who = _user_id(user)
    return await _transition(
        adapter,
        event_id=ident,
        sql=_SNOOZE_EVENT_SQL,
        params={"event_id": ident, "until": now + timedelta(hours=hours), "now": now},
        action="snooze",
        who=who,
        caller_org=caller_org,
    )


@router.post(
    "/events/{event_id}/resolve",
    dependencies=[Depends(require_ability("drift:resolve"))],
)
async def resolve_event(
    request: Request,
    event_id: str,
    body: ResolveEventRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_drift_adapter),
) -> Dict[str, Any]:
    """Close an event from ANY non-resolved state, keeping who and why.

    Re-resolving an already-resolved event is a 409 rather than an overwrite:
    the first resolution is the record of a human judgement, and quietly
    replacing it - especially its note - would make the audit trail editable by
    whoever clicked last.
    """
    if adapter is None:
        raise _requires_database()
    ident = _require_ident(event_id)

    note = body.note
    if note is not None:
        note = str(note)
        if len(note) > MAX_NOTE_LENGTH:
            raise _rejected(
                f"'note' must be at most {MAX_NOTE_LENGTH} characters.",
                "NOTE_TOO_LONG",
                {"length": len(note), "max_length": MAX_NOTE_LENGTH},
            )

    caller_org = current_org_id(request)
    record = await _load_event(adapter, ident, caller_org)
    _refuse_if_resolved(ident, record)

    who = _user_id(user)
    return await _transition(
        adapter,
        event_id=ident,
        sql=_RESOLVE_EVENT_SQL,
        params={"event_id": ident, "who": who, "note": note, "now": _utc_now()},
        action="resolve",
        who=who,
        caller_org=caller_org,
    )


@router.post(
    "/events/{event_id}/accept",
    dependencies=[Depends(require_ability("drift:resolve"))],
)
async def accept_event(
    request: Request,
    event_id: str,
    body: ResolveEventRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_drift_adapter),
) -> Dict[str, Any]:
    """Record drift as INTENTIONAL, closing it with the resolve audit trail.

    Acceptance is a closure, not an edit: the resolved_* columns carry who
    accepted and why, and every other triage route treats an accepted event
    exactly like a resolved one (409). Same ability floor as resolve - the
    judgement being recorded is identical in weight.
    """
    if adapter is None:
        raise _requires_database()
    ident = _require_ident(event_id)

    note = body.note
    if note is not None:
        note = str(note)
        if len(note) > MAX_NOTE_LENGTH:
            raise _rejected(
                f"'note' must be at most {MAX_NOTE_LENGTH} characters.",
                "NOTE_TOO_LONG",
                {"length": len(note), "max_length": MAX_NOTE_LENGTH},
            )

    caller_org = current_org_id(request)
    record = await _load_event(adapter, ident, caller_org)
    _refuse_if_resolved(ident, record)

    who = _user_id(user)
    return await _transition(
        adapter,
        event_id=ident,
        sql=_ACCEPT_EVENT_SQL,
        params={"event_id": ident, "who": who, "note": note, "now": _utc_now()},
        action="accept",
        who=who,
        caller_org=caller_org,
    )


@router.patch(
    "/events/{event_id}",
    dependencies=[Depends(require_ability("drift:resolve"))],
)
async def act_on_event(
    request: Request,
    event_id: str,
    body: DriftEventActionRequest,
    user: Dict[str, Any] = Depends(verify_access_token),
    adapter: Optional[Any] = Depends(get_drift_adapter),
) -> Dict[str, Any]:
    """Waive or dismiss one finding (kanban 4.2).

    A waiver mutes the event, optionally until ``waiver_expiry`` (NULL = an
    indefinite mute that never resurfaces); an expired waiver resurfaces as
    ``open`` by read-time arithmetic, same doctrine as the snooze branch.
    Dismissal is terminal for further waive/dismiss acts but deliberately does
    NOT block the pre-existing resolve route - a dismissed-then-handled event is
    legitimate history. ``waiver_expiry`` is IGNORED for dismissals (the SQL
    nulls the column): a dismissal has no clock to expire against.
    """
    if adapter is None:
        raise _requires_database()
    ident = _require_ident(event_id)

    token = str(body.status or "").strip()
    if token not in ("waived", "dismissed"):
        raise _rejected(
            f"'{token}' is not a drift event action.",
            "INVALID_EVENT_STATUS",
            {"value": token, "known_values": ["waived", "dismissed"]},
        )

    justification = body.justification
    if justification is not None:
        justification = str(justification)
        if len(justification) > MAX_NOTE_LENGTH:
            raise _rejected(
                f"'justification' must be at most {MAX_NOTE_LENGTH} characters.",
                "NOTE_TOO_LONG",
                {"length": len(justification), "max_length": MAX_NOTE_LENGTH},
            )

    caller_org = current_org_id(request)
    record = await _load_event(adapter, ident, caller_org)
    _refuse_if_resolved(ident, record)
    if str(record.get("status") or "") == "dismissed":
        # Terminal for THIS pair of verbs: re-opening a dismissal silently would
        # make 'dismissed' mean nothing more than 'muted'. Resolve remains open.
        raise _http(
            409,
            "DRIFT_EVENT_ALREADY_DISMISSED",
            f"Drift event '{ident}' is already 'dismissed'.",
            {"event_id": ident, "current_status": "dismissed"},
        )

    expiry: Optional[datetime] = None
    if token == "waived":
        raw = str(body.waiver_expiry or "").strip()
        if raw:
            moment = _as_utc(raw)
            if moment is None:
                raise _rejected(
                    f"'{raw}' is not an ISO-8601 timestamp.",
                    "INVALID_WAIVER_EXPIRY",
                    {"waiver_expiry": raw},
                )
            if moment <= _utc_now():
                raise _rejected(
                    "Waiver expiry must be in the future - an already-expired "
                    "waiver protects nothing.",
                    "WAIVER_EXPIRY_IN_PAST",
                    {"waiver_expiry": moment.isoformat()},
                )
            expiry = moment

    who = _user_id(user)
    # Best-effort audit trail: the DECISION is recorded even if the store
    # hiccups later, so the entry is written BEFORE the UPDATE.
    try:
        from services.audit import log_admin_action

        log_admin_action(
            actor=who,
            org_id=caller_org,
            action=f"drift.event.{token}",
            resource_type="drift_event",
            resource_id=ident,
            details={
                "event_id": ident,
                "project_id": record.get("project_id"),
                "status": token,
                "justification": justification,
                "waiver_expiry": expiry.isoformat() if expiry else None,
                "previous_status": record.get("status"),
            },
        )
    except Exception:  # noqa: BLE001 - the audit sink must never sink the mutation
        logger.warning("drift audit entry for %s %s failed to record", token, ident)

    return await _transition(
        adapter,
        event_id=ident,
        sql=_WAIVE_EVENT_SQL if token == "waived" else _DISMISS_EVENT_SQL,
        params={
            "event_id": ident,
            "who": who,
            "note": justification,
            "now": _utc_now(),
            "expiry": expiry,
        },
        action=token,
        who=who,
        caller_org=caller_org,
    )
