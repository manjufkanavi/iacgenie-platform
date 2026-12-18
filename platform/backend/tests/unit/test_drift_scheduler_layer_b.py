# SPDX-License-Identifier: MPL-2.0
"""Layer B (CM drift) enablement in the drift scheduler - kanban t_e3af9830.

The lane is gated TWICE and both gates are tested here:

  * FLEET-WIDE: the ``IACGENIE_DRIFT_LAYER_B`` master kill switch. Explicitly
    falsy => the sweep is a no-op that touches NOTHING (not even a query);
    unset or truthy => enabled (drift detection is the product's premise).
  * PER PROJECT: ``projects.cm_drift_enabled`` (migration 057) plus a real
    ``cm_tool``. The eligibility SELECT is the only place that decision is
    made, so the fake adapter answers it with canned rows shaped like the
    real cursor output (positional tuples).

Cadence is LEDGER-DERIVED, never stored: a project is due when
``now >= last Layer-B scan + cm_drift_interval_minutes`` (never-probed => due
immediately). Due projects become ordinary queued ``verify`` runs stamped
``created_by='drift-scheduler'`` with ``mechanism`` NULL - asserted on the
recorded INSERT params.

PRE-MIGRATION DATABASES degrade quietly: a failing eligibility query (columns
absent because 057 was never applied) logs ONCE and yields the zero summary -
the same discipline ``routers/pipeline._resolve_project_cm_tool`` applies.

No database, no broker, no network: the adapter and the Celery dispatch are
doubles. Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_drift_scheduler_layer_b.py -q
"""

import asyncio
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services.drift import scheduler  # noqa: E402

NOW = datetime(2026, 3, 1, 12, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeLayerBAdapter:
    """Routes the sweep's five statements and records every write.

    Rows are POSITIONAL tuples (the shape a psycopg cursor really returns) so
    the row-mapping code is exercised rather than bypassed. Unexpected SQL
    raises: a scheduler that grew a sixth query must not pass this suite by
    accident.
    """

    def __init__(
        self,
        *,
        projects: Optional[List[tuple]] = None,
        projects_error: Optional[Exception] = None,
        last_scans: Optional[Dict[str, Any]] = None,
        bindings: Optional[Dict[str, List[tuple]]] = None,
        scan_error_projects: Optional[set] = None,
    ) -> None:
        self.projects = projects if projects is not None else []
        self.projects_error = projects_error
        # project_id -> last Layer-B started_at (None => never probed; the key
        # being ABSENT means the MAX() query returns a NULL row, same thing).
        self.last_scans = last_scans if last_scans is not None else {}
        # project_id -> binding rows; absent => no enabled binding.
        self.bindings = bindings if bindings is not None else {}
        # projects whose per-project ledger read blows up (isolation test).
        self.scan_error_projects = scan_error_projects or set()
        self.queries: List[str] = []
        self.writes: List[Dict[str, Any]] = []

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        self.queries.append(statement)
        if statement.startswith("SELECT id, cm_tool"):
            if self.projects_error is not None:
                raise self.projects_error
            return list(self.projects)
        if statement.startswith("SELECT MAX(started_at)"):
            project_id = str(params.get("project_id") or "")
            if project_id in self.scan_error_projects:
                raise RuntimeError(f"ledger read failed for {project_id}")
            stamp = self.last_scans.get(project_id)
            return [(stamp,)]
        if statement.startswith("SELECT id FROM cm_bindings"):
            project_id = str(params.get("project_id") or "")
            return list(self.bindings.get(project_id, []))
        if statement.startswith("INSERT INTO cm_runs"):
            self.writes.append({"sql": statement, "params": dict(params)})
            return []
        if statement.startswith("UPDATE cm_runs"):
            self.writes.append({"sql": statement, "params": dict(params)})
            return []
        raise AssertionError(f"unexpected SQL reached the fake adapter: {statement}")


@pytest.fixture
def dispatched(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """Replace the Celery dispatch with a recorder; return the run-id log."""
    seen: List[str] = []

    def fake_dispatch(run_id: str) -> str:
        seen.append(run_id)
        return f"celery-task-{run_id}"

    monkeypatch.setattr(scheduler, "_dispatch_cm_verify", fake_dispatch)
    # The log-once latch is module state; reset it so each test sees a fresh
    # first-warning (and so ordering between tests cannot matter).
    monkeypatch.setattr(scheduler, "_layer_b_schema_warned", False)
    monkeypatch.delenv(scheduler.LAYER_B_MASTER_ENV, raising=False)
    return seen


def _sweep(adapter: Any, now: Optional[datetime] = NOW) -> Dict[str, Any]:
    return asyncio.run(scheduler.schedule_layer_b_scans(adapter, now=now))


ELIGIBLE = [("proj-a", "ansible", 1440)]


# ---------------------------------------------------------------------------
# 1. Master kill switch (fleet-wide gate)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["false", "FALSE", "0", "no", "off", " false "])
def test_kill_switch_off_disables_layer_b_entirely(
    monkeypatch: pytest.MonkeyPatch, dispatched: List[str], value: str
):
    """Explicitly falsy => the sweep is a no-op that touches NOTHING."""
    monkeypatch.setenv(scheduler.LAYER_B_MASTER_ENV, value)
    adapter = FakeLayerBAdapter(projects=ELIGIBLE, bindings={"proj-a": [("bind-1",)]})

    summary = _sweep(adapter)

    assert summary == {"scanned": 0, "enqueued": 0, "skipped": 0, "details": []}
    # Not even the eligibility query ran: the lane is off BEFORE any I/O.
    assert adapter.queries == []
    assert adapter.writes == []
    assert dispatched == []


@pytest.mark.parametrize("value", ["true", "1", "yes", "on", "whatever"])
def test_kill_switch_truthy_or_nonsense_leaves_layer_b_on(
    monkeypatch: pytest.MonkeyPatch, dispatched: List[str], value: str
):
    """Only the documented falsy spellings switch the lane off."""
    monkeypatch.setenv(scheduler.LAYER_B_MASTER_ENV, value)
    adapter = FakeLayerBAdapter(projects=[], bindings={})

    summary = _sweep(adapter)

    # The lane ran: the eligibility query was issued (zero projects back).
    assert any("FROM projects" in q for q in adapter.queries)
    assert summary["scanned"] == 0


def test_kill_switch_unset_defaults_to_on(dispatched: List[str]):
    """Unset => enabled: drift detection is the product's premise."""
    assert scheduler.layer_b_master_enabled() is True
    adapter = FakeLayerBAdapter(projects=ELIGIBLE, bindings={"proj-a": [("bind-1",)]})

    summary = _sweep(adapter)

    assert summary["enqueued"] == 1


def test_default_layers_snapshot_follows_the_kill_switch(
    monkeypatch: pytest.MonkeyPatch,
):
    """``_as_mapping``'s fallback tracks the env at CALL time, not import time."""
    monkeypatch.delenv(scheduler.LAYER_B_MASTER_ENV, raising=False)
    assert scheduler._default_layers()["layer_b"] is True
    monkeypatch.setenv(scheduler.LAYER_B_MASTER_ENV, "false")
    assert scheduler._default_layers()["layer_b"] is False
    # The corrupt-cell fallback path agrees with the live helper.
    assert scheduler._as_mapping(None)["layer_b"] is False


# ---------------------------------------------------------------------------
# 2. Pre-migration degradation (missing 057 columns)
# ---------------------------------------------------------------------------


def test_missing_columns_log_once_and_yield_zero_summary(
    dispatched: List[str], caplog: pytest.LogCaptureFixture
):
    """A pre-057 database degrades quietly instead of spamming the beat."""
    adapter = FakeLayerBAdapter(
        projects_error=RuntimeError('column "cm_drift_enabled" does not exist')
    )

    with caplog.at_level(logging.WARNING, logger="services.drift.scheduler"):
        first = _sweep(adapter)
        second = _sweep(adapter)

    assert first == {"scanned": 0, "enqueued": 0, "skipped": 0, "details": []}
    assert second == first
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1, "the pre-migration warning must fire exactly once"
    assert "057" in warnings[0].getMessage()
    assert adapter.writes == []
    assert dispatched == []


# ---------------------------------------------------------------------------
# 3. Eligibility + cadence gating (per-project gates)
# ---------------------------------------------------------------------------


def test_never_probed_project_is_due_and_enqueues_a_verify_run(dispatched: List[str]):
    """No ledger history => due immediately => ordinary queued verify run."""
    adapter = FakeLayerBAdapter(
        projects=[("proj-a", "ANSIBLE", None)],  # junk interval => 1440 default
        bindings={"proj-a": [("bind-1",)]},
    )

    summary = _sweep(adapter)

    assert summary["scanned"] == 1
    assert summary["enqueued"] == 1
    assert summary["skipped"] == 0
    assert len(dispatched) == 1
    # Audit row FIRST (same ordering as routers/cm._launch_run): the INSERT
    # carries the system-actor stamp and a NULL mechanism.
    inserts = [w for w in adapter.writes if w["sql"].startswith("INSERT INTO cm_runs")]
    assert len(inserts) == 1
    params = inserts[0]["params"]
    assert params["created_by"] == scheduler.LAYER_B_RUN_ACTOR == "drift-scheduler"
    assert params["project_id"] == "proj-a"
    assert params["binding_id"] == "bind-1"
    assert "'verify'" in inserts[0]["sql"]
    assert "NULL" in inserts[0]["sql"]  # mechanism stays NULL
    # Best-effort task-id bookkeeping followed the dispatch.
    updates = [w for w in adapter.writes if w["sql"].startswith("UPDATE cm_runs")]
    assert len(updates) == 1
    assert updates[0]["params"]["celery_task_id"] == f"celery-task-{dispatched[0]}"


def test_recently_scanned_project_is_not_due(dispatched: List[str]):
    """Elapsed < interval => skipped as not-due, nothing written or sent."""
    adapter = FakeLayerBAdapter(
        projects=[("proj-a", "ansible", 1440)],
        last_scans={"proj-a": NOW - timedelta(minutes=60)},
        bindings={"proj-a": [("bind-1",)]},
    )

    summary = _sweep(adapter)

    assert summary["scanned"] == 1
    assert summary["enqueued"] == 0
    assert summary["skipped"] == 1
    detail = summary["details"][0]
    assert detail["status"] == "not-due"
    assert detail["next_due"] == (NOW - timedelta(minutes=60) + timedelta(minutes=1440)).isoformat()
    assert adapter.writes == []
    assert dispatched == []


@pytest.mark.parametrize(
    "elapsed_minutes,expected_status",
    [
        (59, "not-due"),  # one minute short => still waiting
        (60, "enqueued"),  # EXACTLY the interval => due (>= semantics)
        (61, "enqueued"),
    ],
)
def test_interval_boundary_is_inclusive(
    dispatched: List[str], elapsed_minutes: int, expected_status: str
):
    """Due means ``elapsed >= cm_drift_interval_minutes`` - the boundary fires."""
    adapter = FakeLayerBAdapter(
        projects=[("proj-a", "chef", 60)],
        last_scans={"proj-a": NOW - timedelta(minutes=elapsed_minutes)},
        bindings={"proj-a": [("bind-1",)]},
    )

    summary = _sweep(adapter)

    assert summary["details"][0]["status"] == expected_status
    assert summary["enqueued"] == (1 if expected_status == "enqueued" else 0)


def test_no_binding_project_is_skipped_counted_not_crashed(dispatched: List[str]):
    """A due project with no enabled binding is UNSCHEDULABLE, not an error."""
    adapter = FakeLayerBAdapter(
        projects=[("proj-a", "puppet", 1440)],
        bindings={},  # no enabled binding for proj-a
    )

    summary = _sweep(adapter)

    assert summary["scanned"] == 1
    assert summary["enqueued"] == 0
    assert summary["skipped"] == 1
    assert summary["details"][0]["status"] == "no-binding"
    assert adapter.writes == []
    assert dispatched == []


def test_dispatch_failure_keeps_the_audit_row_and_counts_as_skipped(
    monkeypatch: pytest.MonkeyPatch,
):
    """Broker down => the queued row STANDS (audit-first) and the tick retries."""
    seen: List[str] = []

    def broken_dispatch(run_id: str) -> str:
        seen.append(run_id)
        raise ConnectionError("broker unreachable")

    monkeypatch.setattr(scheduler, "_dispatch_cm_verify", broken_dispatch)
    monkeypatch.setattr(scheduler, "_layer_b_schema_warned", False)
    monkeypatch.delenv(scheduler.LAYER_B_MASTER_ENV, raising=False)
    adapter = FakeLayerBAdapter(
        projects=ELIGIBLE, bindings={"proj-a": [("bind-1",)]}
    )

    summary = _sweep(adapter)

    assert summary["enqueued"] == 0
    assert summary["skipped"] == 1
    assert summary["details"][0]["status"] == "dispatch-failed"
    # The INSERT happened BEFORE the dispatch attempt and is not rolled back.
    assert any(w["sql"].startswith("INSERT INTO cm_runs") for w in adapter.writes)
    assert not any(w["sql"].startswith("UPDATE cm_runs") for w in adapter.writes)


def test_one_sick_project_does_not_sink_the_sweep(dispatched: List[str]):
    """Per-project isolation: an errored project is detailed, the rest proceed."""
    adapter = FakeLayerBAdapter(
        projects=[("proj-bad", "ansible", 1440), ("proj-good", "ansible", 1440)],
        bindings={"proj-bad": [("bind-b",)], "proj-good": [("bind-g",)]},
        scan_error_projects={"proj-bad"},
    )

    summary = _sweep(adapter)

    assert summary["scanned"] == 2
    assert summary["enqueued"] == 1
    assert summary["skipped"] == 1
    by_id = {d["project_id"]: d for d in summary["details"]}
    assert by_id["proj-bad"]["status"] == "error"
    assert "ledger read failed" in by_id["proj-bad"]["error"]
    assert by_id["proj-good"]["status"] == "enqueued"


def test_mixed_fleet_counts(dispatched: List[str]):
    """due+bound => enqueued; not-due => skipped; no-binding => skipped."""
    adapter = FakeLayerBAdapter(
        projects=[
            ("proj-due", "ansible", 1440),
            ("proj-fresh", "chef", 1440),
            ("proj-nobind", "puppet", 1440),
        ],
        last_scans={"proj-fresh": NOW - timedelta(minutes=10)},
        bindings={"proj-due": [("bind-1",)], "proj-fresh": [("bind-2",)]},
    )

    summary = _sweep(adapter)

    assert summary == {
        "scanned": 3,
        "enqueued": 1,
        "skipped": 2,
        "details": summary["details"],
    }
    statuses = {d["project_id"]: d["status"] for d in summary["details"]}
    assert statuses == {
        "proj-due": "enqueued",
        "proj-fresh": "not-due",
        "proj-nobind": "no-binding",
    }
    assert len(dispatched) == 1


# ---------------------------------------------------------------------------
# 4. Summary shape + adapter-less degradation
# ---------------------------------------------------------------------------


def test_summary_shape_is_stable(dispatched: List[str]):
    """The contract callers log against: four keys, details per project."""
    adapter = FakeLayerBAdapter(
        projects=ELIGIBLE, bindings={"proj-a": [("bind-1",)]}
    )

    summary = _sweep(adapter)

    assert set(summary) == {"scanned", "enqueued", "skipped", "details"}
    assert isinstance(summary["details"], list)
    detail = summary["details"][0]
    assert set(detail) >= {"project_id", "cm_tool", "status"}
    assert detail["cm_tool"] == "ansible"  # lowercased by the mapper
    assert summary["scanned"] == summary["enqueued"] + sum(
        1 for d in summary["details"] if d["status"] != "enqueued"
    )


def test_none_adapter_yields_zero_summary_without_raising(dispatched: List[str]):
    """No database => the zero summary, same as the kill-switch path."""
    summary = _sweep(None)

    assert summary == {"scanned": 0, "enqueued": 0, "skipped": 0, "details": []}
    assert dispatched == []