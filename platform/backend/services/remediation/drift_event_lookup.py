# SPDX-License-Identifier: MPL-2.0
"""Shared loader for the drift_events row a remediation proposal was born from.

Three consumers need the SAME view of one drift event - the drafting task
(``celery_worker._remediation_draft``), the apply executor
(:mod:`services.remediation.apply_executor`) and the proposal rollback route
(:mod:`routers.remediation`) - and all three must agree on WHICH columns exist
and on what a missing/vanished row means. That contract lives here so the three
callers cannot drift apart.

WHY A DEDICATED MODULE INSTEAD OF context_assembler
---------------------------------------------------
The assembler's contract is "caller supplies the event": its sections never
fabricate, and assembly stays read-only. Teaching it to also FETCH the trigger
would turn a pure shaping module into a data-access module, and the name would
collide conceptually with :mod:`services.drift.events` (the drift normalizer).
A standalone loader keeps each module's oath intact.

NEVER RAISES INTO THE CALLER
-----------------------------
``load_drift_event`` returns ``None`` both when the row is genuinely absent and
when the query itself faulted (fresh database without migration 034 applied,
driver error, hostile adapter). Policy belongs to the CALLERS - drafting
degrades to a labelled stub, applying refuses fail-closed - but no caller ever
has to wrap this function in a try/except just to survive a missing table. The
warning log distinguishes "event vanished" from "database down" by cause.

HOUSE STYLE
-----------
Explicit column list (never ``SELECT *``), named-parameter bindings, tolerant
row mapping cloned from :func:`context_assembler._row_as_dict` (mappings,
SQLAlchemy ``_mapping``, sqlite3 ``keys()``, positional tuples).
``advisory_only`` is deliberately NOT selected: it is a CM-evidence flag the
remediation lane has no use for.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

#: The explicit projection for one drift event (migration 034 shape, minus
#: ``advisory_only``). Fixed order so a POSITIONAL driver row maps honestly.
DRIFT_EVENT_COLUMNS = (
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
)

_FIND_DRIFT_EVENT_SQL = (
    "SELECT " + ", ".join(DRIFT_EVENT_COLUMNS) + " FROM drift_events"
    " WHERE id = %(drift_event_id)s"
)


def _rows(result: Any) -> List[Any]:
    """Normalize whatever the driver returned into a list of rows."""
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


def _row_as_dict(row: Any, columns: Sequence[str]) -> Dict[str, Any]:
    """Map one driver row onto ``columns``, whatever shape arrived.

    Tolerant clone of :func:`context_assembler._row_as_dict`: cursors hand back
    tuples, SQLAlchemy hands back ``Row`` (``_mapping``), sqlite3 hands back
    ``Row`` (``keys()``) and test doubles hand back dicts. A short row yields
    ``None`` cells rather than an IndexError.
    """
    if row is None:
        return {column: None for column in columns}
    if isinstance(row, Mapping):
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
    return {column: None for column in columns}


async def load_drift_event(
    adapter: Any, drift_event_id: Any
) -> Optional[Dict[str, Any]]:
    """One drift event by id, or ``None`` - MISSING AND UNREACHABLE BOTH LOOK ALIKE.

    Returns ``None`` when the row does not exist OR when the query faulted for
    any reason (table absent on a fresh database, driver error, hostile
    adapter). The fault cause is logged at WARNING so an operator can tell "the
    event vanished" from "the database is down"; callers decide what a ``None``
    means for THEIR policy and this function never raises upward.
    """
    ident = str(drift_event_id or "").strip()
    if not ident:
        return None
    try:
        runner = getattr(adapter, "execute_query", None) or getattr(
            adapter, "execute_command", None
        )
        if runner is None:
            logger.warning(
                "drift event lookup for %s skipped: adapter exposes no query verb",
                ident,
            )
            return None
        result = runner(_FIND_DRIFT_EVENT_SQL, {"drift_event_id": ident})
        if hasattr(result, "__await__"):
            result = await result
    except Exception as exc:  # noqa: BLE001 - absence is an answer; faults are disclosed
        logger.warning("drift event lookup for %s faulted: %s", ident, exc)
        return None
    rows = _rows(result)
    if not rows:
        logger.info("drift event %s not found", ident)
        return None
    return _row_as_dict(rows[0], DRIFT_EVENT_COLUMNS)
