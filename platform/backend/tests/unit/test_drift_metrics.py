# SPDX-License-Identifier: MPL-2.0
"""Drift-lane DB-derived metrics regression tests (audit D-3 / kanban t_481ba1eb).

Offline by design: a FakeDriftMetricsAdapter dispatches on SQL substrings
against canned ledger rows - no database, no Celery, no network. Label values
are prefixed ``ut_`` where they must stay isolated from other suites sharing
the process-wide default REGISTRY; deltas are asserted RELATIVE to a captured
baseline so cross-test accumulation can never produce a false pass.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import pytest
from prometheus_client import REGISTRY, generate_latest

from services.drift import metrics as dm


# ---------------------------------------------------------------------------
# exposition helpers (same idiom as test_vfy42_observability.py)
# ---------------------------------------------------------------------------


def _exposition() -> str:
    """Render the default registry exactly like the /api/metrics endpoint."""
    return generate_latest(REGISTRY).decode("utf-8")


def _series(metric: str) -> List[Tuple[Dict[str, str], float]]:
    """Return ``[(labels, value)]`` for every rendered sample of ``metric``."""
    out: List[Tuple[Dict[str, str], float]] = []
    for line in _exposition().splitlines():
        if not line or line.startswith("#"):
            continue
        head, _, value = line.partition(" ")
        if head.endswith("}"):
            name, _, blob = head.partition("{")
            labels = {
                kv.split("=", 1)[0]: kv.split("=", 1)[1].strip('"')
                for kv in blob[:-1].split(",")
            }
        else:
            name, labels = head, {}
        if name == metric:
            out.append((labels, float(value)))
    return out


def _sample(metric: str, **want: str) -> float:
    """Value of one rendered sample; an absent sample reads as ``0.0``."""
    for labels, value in _series(metric):
        if all(labels.get(key) == val for key, val in want.items()):
            return value
    return 0.0


# ---------------------------------------------------------------------------
# fake adapter
# ---------------------------------------------------------------------------

_UNSET = object()


class FakeDriftMetricsAdapter:
    """Just enough async execute_query for the four drift-ledger queries.

    Dispatches on SQL substrings against canned row lists; ``fail_families``
    makes a named query raise (missing-table simulation, audit D-4) and
    ``none_families`` makes it return None (empty-result shape variant).
    """

    def __init__(
        self,
        *,
        scans: Optional[List[tuple]] = None,
        last_completed: Any = _UNSET,
        deliveries: Optional[List[tuple]] = None,
        proposals: Optional[List[tuple]] = None,
        fail_families: Tuple[str, ...] = (),
        none_families: Tuple[str, ...] = (),
    ) -> None:
        self.scans = list(scans or [])
        self.last_completed = last_completed
        self.deliveries = list(deliveries or [])
        self.proposals = list(proposals or [])
        self.fail_families = set(fail_families)
        self.none_families = set(none_families)

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        if "MAX(finished_at)" in sql:
            family = "last_completed"
            if "last_completed" in self.fail_families:
                raise RuntimeError('relation "drift_scans" does not exist')
            if "last_completed" in self.none_families:
                return None
            return [(self.last_completed,)]
        if "FROM drift_scans" in sql and "GROUP BY classification" in sql:
            if "scans" in self.fail_families:
                raise RuntimeError('relation "drift_scans" does not exist')
            if "scans" in self.none_families:
                return None
            return list(self.scans)
        if "FROM drift_alert_deliveries" in sql:
            if "deliveries" in self.fail_families:
                raise RuntimeError('relation "drift_alert_deliveries" does not exist')
            if "deliveries" in self.none_families:
                return None
            return list(self.deliveries)
        if "FROM remediation_proposals" in sql:
            if "proposals" in self.fail_families:
                raise RuntimeError('relation "remediation_proposals" does not exist')
            if "proposals" in self.none_families:
                return None
            return list(self.proposals)
        raise AssertionError(f"unexpected SQL reached the fake: {sql}")


@pytest.fixture(autouse=True)
def _isolate_delta_state(monkeypatch):
    """Fresh delta-sync baseline per test + a controllable adapter seam.

    ``_LAST_SEEN`` is process-global state; leaking it between tests would
    make absolute assertions lie. The adapter is injected at the SAME seam
    refresh uses in production (app_factory.db_provider.adapter).
    """
    import app_factory

    dm._LAST_SEEN.clear()
    yield
    dm._LAST_SEEN.clear()
    monkeypatch.setattr(app_factory.db_provider, "adapter", None, raising=False)


def _install_adapter(monkeypatch, adapter: Any) -> None:
    import app_factory

    monkeypatch.setattr(app_factory.db_provider, "adapter", adapter, raising=False)


# ---------------------------------------------------------------------------
# 1. registration
# ---------------------------------------------------------------------------


def test_all_four_families_registered():
    exposition = _exposition()
    for family in (
        "drift_scans_total",
        "drift_scan_last_completed_timestamp_seconds",
        "drift_alert_deliveries_total",
        "drift_remediation_proposals",
    ):
        advertised = [
            line
            for line in exposition.splitlines()
            if line.startswith(f"# HELP {family} ") or line.startswith(f"# TYPE {family} ")
        ]
        assert advertised, f"{family} is not registered in the default REGISTRY"


# ---------------------------------------------------------------------------
# 2. counter delta-sync
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_counter_delta_sync(monkeypatch):
    _install_adapter(
        monkeypatch,
        FakeDriftMetricsAdapter(
            scans=[("in_sync", 3), ("drift_detected", 2), ("failed", 1)],
            deliveries=[("webhook", "sent", 4)],
        ),
    )
    summary = await dm.refresh_drift_metrics()
    assert summary["errors"] == []
    assert summary["scans"] == 6
    assert summary["deliveries"] == 4
    assert _sample("drift_scans_total", classification="in_sync") == 3.0
    assert _sample("drift_scans_total", classification="drift_detected") == 2.0

    # Second refresh, unchanged data -> NO double counting.
    await dm.refresh_drift_metrics()
    assert _sample("drift_scans_total", classification="in_sync") == 3.0
    assert _sample("drift_alert_deliveries_total", channel="webhook", status="sent") == 4.0

    # Ledger grows by 2 -> exposed value increments by the exact delta.
    adapter = FakeDriftMetricsAdapter(
        scans=[("in_sync", 5), ("drift_detected", 2), ("failed", 1)],
        deliveries=[("webhook", "sent", 4)],
    )
    _install_adapter(monkeypatch, adapter)
    await dm.refresh_drift_metrics()
    assert _sample("drift_scans_total", classification="in_sync") == 5.0


# ---------------------------------------------------------------------------
# 3. shrink re-baseline (counters cannot go down)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shrink_rebaselines_without_decrementing(monkeypatch, caplog):
    label = {"classification": "ut_shrink"}

    def adapter_with(count: int) -> FakeDriftMetricsAdapter:
        return FakeDriftMetricsAdapter(scans=[("ut_shrink", count)])

    _install_adapter(monkeypatch, adapter_with(5))
    await dm.refresh_drift_metrics()
    assert _sample("drift_scans_total", **label) == 5.0

    # Ledger shrinks (manual-truncate scenario): exposed value must NOT drop.
    with caplog.at_level(logging.WARNING):
        _install_adapter(monkeypatch, adapter_with(2))
        await dm.refresh_drift_metrics()
    assert _sample("drift_scans_total", **label) == 5.0, "counter decreased!"
    assert any("shrank" in rec.getMessage() for rec in caplog.records), (
        "no warning logged on shrink"
    )
    key = ("drift_scans_total", (("classification", "ut_shrink"),))
    assert dm._LAST_SEEN[key] == 2.0, "_LAST_SEEN not re-baselined"

    # After re-baseline, growth is measured from the shrunken truth.
    _install_adapter(monkeypatch, adapter_with(4))
    await dm.refresh_drift_metrics()
    assert _sample("drift_scans_total", **label) == 7.0


# ---------------------------------------------------------------------------
# 4. NULL -> unknown label normalization
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_null_dimensions_normalize_to_unknown(monkeypatch):
    _install_adapter(
        monkeypatch,
        FakeDriftMetricsAdapter(
            scans=[(None, 2)],
            deliveries=[(None, None, 3)],
        ),
    )
    await dm.refresh_drift_metrics()
    assert _sample("drift_scans_total", classification="unknown") == 2.0
    assert _sample("drift_alert_deliveries_total", channel="unknown", status="unknown") == 3.0


# ---------------------------------------------------------------------------
# 5. last-completed epoch conversion
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_last_completed_epoch_conversion(monkeypatch):
    naive = datetime(2024, 5, 1, 12, 0, 0)  # assumed UTC
    expected = naive.replace(tzinfo=timezone.utc).timestamp()

    _install_adapter(monkeypatch, FakeDriftMetricsAdapter(last_completed=naive))
    await dm.refresh_drift_metrics()
    assert _sample("drift_scan_last_completed_timestamp_seconds") == pytest.approx(expected)

    # MAX over an empty ledger -> None -> gauge untouched (stays unset/0).
    _install_adapter(monkeypatch, FakeDriftMetricsAdapter(last_completed=None))
    await dm.refresh_drift_metrics()
    assert _sample("drift_scan_last_completed_timestamp_seconds") == pytest.approx(expected)

    # Aware datetime converted directly.
    aware = datetime(2024, 5, 1, 12, 0, 0, tzinfo=timezone(timedelta(hours=2)))
    _install_adapter(monkeypatch, FakeDriftMetricsAdapter(last_completed=aware))
    await dm.refresh_drift_metrics()
    assert _sample("drift_scan_last_completed_timestamp_seconds") == pytest.approx(
        aware.timestamp()
    )


# ---------------------------------------------------------------------------
# 6. proposals snapshot: 7-status vocabulary, 0-filled
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_proposals_snapshot_zero_filled(monkeypatch):
    _install_adapter(
        monkeypatch,
        FakeDriftMetricsAdapter(proposals=[("approved", 2), ("drafted", 1)]),
    )
    summary = await dm.refresh_drift_metrics()
    assert summary["errors"] == []
    assert summary["proposals"] == 3

    observed = {
        labels["status"]: value for labels, value in _series("drift_remediation_proposals")
    }
    assert observed  # series exist at all
    assert set(observed) == set(dm.PROPOSAL_STATUS_VOCABULARY), (
        "every vocabulary status must render each refresh"
    )
    assert observed["approved"] == 2.0
    assert observed["drafted"] == 1.0
    for status in dm.PROPOSAL_STATUS_VOCABULARY:
        if status not in ("approved", "drafted"):
            assert observed[status] == 0.0, f"{status} should be 0-filled"


# ---------------------------------------------------------------------------
# 7. per-query containment (missing table skips ONE family only)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_per_query_containment(monkeypatch):
    _install_adapter(
        monkeypatch,
        FakeDriftMetricsAdapter(
            fail_families=("scans", "last_completed", "deliveries"),
            proposals=[("gated", 3)],
        ),
    )
    summary = await dm.refresh_drift_metrics()  # must NOT raise
    assert len(summary["errors"]) == 3
    assert any(err.startswith("scans:") for err in summary["errors"])
    assert any(err.startswith("last_completed:") for err in summary["errors"])
    assert any(err.startswith("deliveries:") for err in summary["errors"])
    # The healthy family still refreshed.
    assert summary["proposals"] == 3
    assert _sample("drift_remediation_proposals", status="gated") == 3.0


# ---------------------------------------------------------------------------
# 8. no adapter -> graceful no-op
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_adapter_is_noop(monkeypatch):
    import app_factory

    monkeypatch.setattr(app_factory.db_provider, "adapter", None, raising=False)
    summary = await dm.refresh_drift_metrics()  # must NOT raise
    assert summary == {"scans": 0, "deliveries": 0, "proposals": 0, "errors": []}


# ---------------------------------------------------------------------------
# 9. refresher loop resilience
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_refresher_loop_swallows_failures(monkeypatch):
    calls = {"n": 0}

    async def exploding_refresh() -> Dict[str, Any]:
        calls["n"] += 1
        raise RuntimeError("ledger on fire")

    monkeypatch.setattr(dm, "refresh_drift_metrics", exploding_refresh)
    # Shrink the cadence for the test only; the loop reads the module global
    # each iteration, so several failing cycles fit inside the sleep window.
    monkeypatch.setattr(dm, "DRIFT_METRICS_POLL_SECONDS", 0.01)

    task = asyncio.create_task(dm.run_drift_metrics_refresher())
    try:
        # Let a couple of cycles run: the raising refresh must NOT kill the loop.
        await asyncio.sleep(0.05)
        assert calls["n"] >= 2, "loop died on the first failing cycle"
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
