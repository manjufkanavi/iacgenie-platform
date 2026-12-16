# SPDX-License-Identifier: MPL-2.0
"""Drift-lane self-observability (audit gap D-3 / kanban t_481ba1eb).

WHY DB-DERIVED METRICS INSTEAD OF CALL-SITE COUNTERS
----------------------------------------------------
The drift lane runs ENTIRELY inside Celery worker processes; the API process
that serves ``/api/metrics`` never executes a scan, delivery or proposal, so
in-process counters incremented at call sites would always read zero on the
only endpoint Prometheus scrapes. The durable truth instead lives in the
Postgres ledgers (``drift_scans``, ``drift_alert_deliveries``,
``remediation_proposals`` - migrations 021/023/039). This module periodically
re-reads those ledgers and folds them into the default prometheus REGISTRY,
which ``routers/metrics.py`` already renders at ``/api/metrics``. Registering
the families here is sufficient - no router change is required (same doctrine
as the VFY-4.2 block in ``utils/metrics.py``).

FAMILIES (all served through the public /api/metrics endpoint)
--------------------------------------------------------------
* ``drift_scans_total``                      - Counter, by classification.
* ``drift_scan_last_completed_timestamp_seconds`` - Gauge, beat-staleness signal.
* ``drift_alert_deliveries_total``           - Counter, by channel + status.
* ``drift_remediation_proposals``            - Gauge snapshot, all 7 statuses
  0-filled so funnel series never go stale between refreshes.

DELTA-SYNCED COUNTERS ARE HIGH-WATER MARKS
------------------------------------------
Prometheus Counters cannot decrease. Each refresh compares the DB tally with
the previously exposed value (``_LAST_SEEN``) and increments only the positive
delta. If the DB ever shrinks (a manual truncate - impossible through app code
today; retention cleanup touches state snapshots only), we log a warning and
RE-BASELINE without decrementing: the exposed value stalls above DB truth
rather than violating counter monotonicity.

CONTAINMENT IS THE CONTRACT
---------------------------
``refresh_drift_metrics()`` never raises: each of the four queries has its OWN
try/except, so a missing table (audit D-4 - drift tables exist only via Alembic
migrations, sqlite/dev adapters will miss them) skips exactly one family and
records an error in the returned summary. The refresher loop swallows likewise.
Instrumentation must never take the API down.
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from prometheus_client import Counter, Gauge

logger = logging.getLogger(__name__)

#: Refresh cadence. Scrape interval is 15s (monitoring prometheus.yml.j2), so
#: worst-case staleness of 30s stays well under every alert threshold.
DRIFT_METRICS_POLL_SECONDS = 30

#: Proposal lifecycle vocabulary - mirrors the migration-023 CHECK constraint
#: and PROPOSAL_STATUSES in routers/remediation.py:84-92. All seven are emitted
#: every refresh (0-filled) so no funnel series ever goes stale.
PROPOSAL_STATUS_VOCABULARY = (
    "drafted",
    "gated",
    "rejected",
    "approved",
    "applied",
    "rolled_back",
    "expired",
)

#: Label value for NULL/missing dimensions - an unattributed row is still a
#: fact about the ledger and must not vanish from the exposition.
UNKNOWN_LABEL = "unknown"

# ---------------------------------------------------------------------------
# Metric families (auto-register in the default REGISTRY on import)
# ---------------------------------------------------------------------------

DRIFT_SCANS_TOTAL = Counter(
    "drift_scans_total",
    "Cumulative persisted drift scan verdicts by classification (DB-derived, 30s refresh; high-water mark)",
    ["classification"],  # in_sync | drift_detected | failed | unknown(NULL)
)

DRIFT_SCAN_LAST_COMPLETED_TIMESTAMP_SECONDS = Gauge(
    "drift_scan_last_completed_timestamp_seconds",
    "Unix epoch seconds of the newest persisted drift scan verdict (beat-staleness signal; absent until the first row exists)",
)

DRIFT_ALERT_DELIVERIES_TOTAL = Counter(
    "drift_alert_deliveries_total",
    "Cumulative drift alert delivery receipts by channel and status (DB-derived, 30s refresh; high-water mark)",
    ["channel", "status"],  # channel: bell|email|webhook|slack|teams; status: sent|failed|skipped
)

DRIFT_REMEDIATION_PROPOSALS = Gauge(
    "drift_remediation_proposals",
    "Current remediation proposal funnel snapshot by status (0-filled across the full vocabulary)",
    ["status"],  # drafted | gated | rejected | approved | applied | rolled_back | expired
)

# ---------------------------------------------------------------------------
# SQL (named-parameter style constants; GROUP BY shapes keep rows tiny)
# ---------------------------------------------------------------------------

_SQL_SCANS_BY_CLASSIFICATION = (
    "SELECT classification, COUNT(*) FROM drift_scans GROUP BY classification"
)
_SQL_LAST_COMPLETED = "SELECT MAX(finished_at) FROM drift_scans"
_SQL_DELIVERIES_BY_CHANNEL_STATUS = (
    "SELECT channel, status, COUNT(*) FROM drift_alert_deliveries "
    "GROUP BY channel, status"
)
_SQL_PROPOSALS_BY_STATUS = (
    "SELECT status, COUNT(*) FROM remediation_proposals GROUP BY status"
)

# ---------------------------------------------------------------------------
# Helpers (service-owned duck-typed copies; importing router internals would
# be the wrong dependency direction - see routers/drift.py _query/_rows)
# ---------------------------------------------------------------------------


def _current_adapter() -> Optional[Any]:
    """Live DB adapter, or ``None`` when this process has no database."""
    try:
        from app_factory import db_provider
    except Exception as exc:  # noqa: BLE001 - import-time failures are absence
        logger.debug("drift metrics: app_factory/db_provider unavailable: %s", exc)
        return None

    adapter = getattr(db_provider, "adapter", None)
    if adapter is None:
        return None
    if not any(hasattr(adapter, verb) for verb in ("execute_query", "execute_command")):
        return None
    return adapter


async def _read_rows(adapter: Any, sql: str) -> List[Any]:
    """Run one read query and normalise the result to a plain list of rows."""
    runner = getattr(adapter, "execute_query", None) or getattr(adapter, "execute_command", None)
    if runner is None:
        raise RuntimeError("adapter exposes neither execute_query nor execute_command")
    result = runner(sql)
    if hasattr(result, "__await__"):
        result = await result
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


def _cell(row: Any, key: str, index: int) -> Any:
    """Read one column from a dict-shaped OR sequence-shaped row."""
    if isinstance(row, dict):
        return row.get(key)
    try:
        return row[index]
    except (IndexError, KeyError, TypeError):
        return None


def _label(value: Any) -> str:
    """NULL/blank dimension -> ``unknown``; anything else is used verbatim."""
    text = str(value).strip() if value is not None else ""
    return text or UNKNOWN_LABEL


def _epoch(dt: Any) -> Optional[float]:
    """Datetime -> Unix epoch seconds. Naive values are ASSUMED UTC.

    The ledger columns are TIMESTAMP-without-tz while the writer passes aware
    UTC (scheduler.py); assuming UTC for naive rows keeps the query portable
    (no Postgres-only EXTRACT(EPOCH ...)) and the gauge correct for both.
    """
    if dt is None:
        return None
    if not isinstance(dt, datetime):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


#: Last exposed DB tally per (metric name, sorted label items). Delta-sync
#: state; keys survive across refreshes within the process lifetime.
_LAST_SEEN: Dict[Tuple[str, Tuple[Tuple[str, str], ...]], float] = {}


def _sync_counter(counter: Any, name: str, labels: Dict[str, str], target: float) -> None:
    """Fold a DB tally into a Counter via positive deltas only.

    Counters cannot decrease; on shrink we warn and re-baseline WITHOUT
    decrementing, making the exposed value a high-water mark (documented in
    the HELP text). ``name`` is the EXPOSED family name - prometheus_client
    strips the ``_total`` suffix from ``counter._name``, so the caller states
    it to keep the high-water keys readable and stable.
    """
    key = (name, tuple(sorted(labels.items())))
    last = _LAST_SEEN.get(key, 0.0)
    if target >= last:
        delta = target - last
        if delta > 0:
            counter.labels(**labels).inc(delta)
    else:
        logger.warning(
            "drift metrics: %s%s DB tally shrank %s -> %s; re-baselining "
            "(counter stays at its high-water mark)",
            name,
            labels,
            last,
            target,
        )
    _LAST_SEEN[key] = target


# ---------------------------------------------------------------------------
# Refresh
# ---------------------------------------------------------------------------


async def refresh_drift_metrics() -> Dict[str, Any]:
    """Re-read the drift ledgers and fold them into the metric families.

    NEVER raises: every query is contained so one missing table (audit D-4)
    degrades exactly one family. Returns a summary dict
    ``{"scans": n, "deliveries": n, "proposals": n, "errors": [...]}`` for
    callers/tests.
    """
    summary: Dict[str, Any] = {"scans": 0, "deliveries": 0, "proposals": 0, "errors": []}

    adapter = _current_adapter()
    if adapter is None:
        logger.debug("drift metrics: no DB adapter - refresh skipped")
        return summary

    # Family 1+2a: cumulative scan verdicts per classification.
    try:
        rows = await _read_rows(adapter, _SQL_SCANS_BY_CLASSIFICATION)
        for row in rows:
            count = int(_cell(row, "count", 1) or 0)
            _sync_counter(
                DRIFT_SCANS_TOTAL,
                "drift_scans_total",
                {"classification": _label(_cell(row, "classification", 0))},
                float(count),
            )
            summary["scans"] += count
    except Exception as exc:  # noqa: BLE001 - containment is the contract
        summary["errors"].append(f"scans: {exc}")
        logger.debug("drift metrics: scans query failed: %s", exc)

    # Family 2b: newest persisted verdict -> epoch gauge. Series stays ABSENT
    # until the first row exists (no false DriftBeatStale on fresh installs).
    try:
        rows = await _read_rows(adapter, _SQL_LAST_COMPLETED)
        if rows:
            newest = _cell(rows[0], "max_finished_at", 0)
            epoch = _epoch(newest)
            if epoch is not None:
                DRIFT_SCAN_LAST_COMPLETED_TIMESTAMP_SECONDS.set(epoch)
    except Exception as exc:  # noqa: BLE001
        summary["errors"].append(f"last_completed: {exc}")
        logger.debug("drift metrics: last-completed query failed: %s", exc)

    # Family 3: cumulative delivery receipts per channel + status.
    try:
        rows = await _read_rows(adapter, _SQL_DELIVERIES_BY_CHANNEL_STATUS)
        for row in rows:
            count = int(_cell(row, "count", 2) or 0)
            _sync_counter(
                DRIFT_ALERT_DELIVERIES_TOTAL,
                "drift_alert_deliveries_total",
                {
                    "channel": _label(_cell(row, "channel", 0)),
                    "status": _label(_cell(row, "status", 1)),
                },
                float(count),
            )
            summary["deliveries"] += count
    except Exception as exc:  # noqa: BLE001
        summary["errors"].append(f"deliveries: {exc}")
        logger.debug("drift metrics: deliveries query failed: %s", exc)

    # Family 4: funnel snapshot. Vocabulary is 0-filled FIRST so unobserved
    # statuses render as explicit zeros rather than vanishing series.
    try:
        counts: Dict[str, int] = {status: 0 for status in PROPOSAL_STATUS_VOCABULARY}
        rows = await _read_rows(adapter, _SQL_PROPOSALS_BY_STATUS)
        for row in rows:
            status = _label(_cell(row, "status", 0))
            counts[status] = counts.get(status, 0) + int(_cell(row, "count", 1) or 0)
        for status, count in counts.items():
            DRIFT_REMEDIATION_PROPOSALS.labels(status=status).set(count)
        summary["proposals"] = sum(counts.values())
    except Exception as exc:  # noqa: BLE001
        summary["errors"].append(f"proposals: {exc}")
        logger.debug("drift metrics: proposals query failed: %s", exc)

    return summary


async def run_drift_metrics_refresher() -> None:
    """Background loop: refresh forever, never letting one bad cycle die.

    Mirrors the garbage-collector idiom in main.py: the body runs BEFORE the
    first sleep so families are populated within ~1s of boot, and any
    unexpected escape from :func:`refresh_drift_metrics` is logged, not fatal.
    CancelledError always propagates so lifespan shutdown can reap the task.
    """
    while True:
        try:
            await refresh_drift_metrics()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - belt-and-braces containment
            logger.warning("drift metrics refresher cycle failed: %s", exc)
        await asyncio.sleep(DRIFT_METRICS_POLL_SECONDS)
