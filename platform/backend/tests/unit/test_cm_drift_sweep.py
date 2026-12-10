# SPDX-License-Identifier: MPL-2.0
"""F2.7 CM drift WIRING - the sweep must be published, routed and CADENCE-AWARE.

``test_drift_cm_parsers.py`` proves the adapters READ tool output and
``test_drift_cm_recording.py`` proves they WRITE it correctly. Neither proves the
lane is ever TRIGGERED, or that its work lands where a worker listens - and a
mis-wired beat and a working beat produce identical call graphs, so the only
observable difference is the configuration (same lesson F2.4 codified in
``test_drift_beat_routing.py``).

Contracts covered, all static or doubled (no broker, no database):

  1. PUBLICATION - ``cm-drift-sweep`` exists on a ``*/10`` crontab carrying its
     lease, and registering it evicted NEITHER of the two legacy beats;
  2. ROUTING - both new tasks resolve to the ``cm`` queue through the app's own
     router, leaving the ``drift`` and pipeline lanes untouched;
  3. CADENCE - due-arithmetic derives from the LEDGER plus a per-binding
     ``drift_interval_hours``, never from a stored deadline;
  4. RESTRAINT - the master switch silences the sweep, ghosts are skipped, and
     no fault escapes to the beat.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_cm_drift_sweep.py -q
"""

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import celery_worker  # noqa: E402
from celery.schedules import crontab  # noqa: E402
from celery_worker import celery_app  # noqa: E402

NOW = datetime(2026, 3, 1, 12, 0, 0, tzinfo=timezone.utc)

SWEEP_ENTRY = "cm-drift-sweep"
SWEEP_TASK = "celery_worker.cm_drift_sweep_all"
PROBE_TASK = "celery_worker.cm_drift_probe_binding"


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeCmSweepDb:
    """Answers the sweep's three queries and records every write."""

    def __init__(
        self,
        *,
        bindings: Optional[List[Dict[str, Any]]] = None,
        last_probes: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.bindings = bindings if bindings is not None else []
        self.last_probes = last_probes if last_probes is not None else {}
        self.queries: List[str] = []
        self.writes: List[Dict[str, Any]] = []

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        self.queries.append(statement)
        if statement.startswith("INSERT INTO cm_runs"):
            self.writes.append({"sql": statement, "params": dict(params)})
            return []
        if statement.startswith("SELECT MAX(finished_at)"):
            stamp = self.last_probes.get(str(params.get("binding_id")))
            return [[stamp]]
        if "FROM cm_bindings WHERE id =" in statement:
            for binding in self.bindings:
                if binding.get("id") == params.get("binding_id"):
                    return [[binding["id"], binding.get("project_id"), binding.get("cm_type"), binding.get("config")]]
            return []
        if "FROM cm_bindings WHERE enabled" in statement:
            return [
                [row["id"], row.get("project_id"), row.get("cm_type"), row.get("config")]
                for row in self.bindings
            ]
        raise AssertionError(f"unexpected SQL: {statement}")


class RecordingVerify:
    """Stand-in for the ``cm_verify`` Celery task."""

    def __init__(self) -> None:
        self.dispatched: List[str] = []

    def delay(self, run_id: str) -> None:
        self.dispatched.append(run_id)


@pytest.fixture
def swept(monkeypatch):
    """Pin the adapter + the dispatched task so nothing touches a socket."""
    db = FakeCmSweepDb()
    verify = RecordingVerify()
    monkeypatch.setattr(celery_worker, "_get_optional_adapter", lambda: db)
    monkeypatch.setattr(celery_worker, "cm_verify", verify)
    return db, verify


# ---------------------------------------------------------------------------
# Publication and routing
# ---------------------------------------------------------------------------


def test_cm_sweep_beat_is_published_with_its_lease():
    entry = celery_app.conf.beat_schedule[SWEEP_ENTRY]

    assert entry["task"] == SWEEP_TASK
    assert entry["schedule"] == crontab(minute=celery_worker.CM_DRIFT_SWEEP_MINUTES)
    assert celery_worker.CM_DRIFT_SWEEP_MINUTES == "*/10"
    assert entry["options"]["expires"] == celery_worker.CM_DRIFT_SWEEP_LEASE_SECONDS


def test_registering_the_cm_sweep_evicted_no_other_workstream():
    """MERGE, not assign: a plain second assignment would unregister the fleet."""
    schedule = celery_app.conf.beat_schedule

    assert "drift-scan-all" in schedule, "Layer A's sweep disappeared"
    assert "state-retention-cleanup" in schedule, "the retention sweep disappeared"
    assert schedule["drift-scan-all"]["task"] == "celery_worker.drift_scan_all"


def _resolved_queue(task_name: str) -> str:
    """Asked of the app's OWN router, so a misspelled route key fails here."""
    route = celery_app.amqp.router.route({"task": task_name}, task_name)
    return str(getattr(route.get("queue"), "name", "") or "")


def test_both_cm_tasks_route_to_the_cm_queue():
    assert _resolved_queue(SWEEP_TASK) == "cm"
    assert _resolved_queue(PROBE_TASK) == "cm"


def test_existing_lanes_kept_their_queues():
    assert _resolved_queue("celery_worker.drift_scan_all") == "drift"
    assert _resolved_queue("celery_worker.drift_scan_workspace") == "drift"
    assert _resolved_queue("celery_worker.cm_converge") == "cm"
    assert _resolved_queue("celery_worker.cm_verify") == "cm"


def test_registered_task_names_exist():
    """A beat entry naming a task that was never registered fires into the void."""
    assert SWEEP_TASK in celery_app.tasks
    assert PROBE_TASK in celery_app.tasks


# ---------------------------------------------------------------------------
# Cadence arithmetic (pure)
# ---------------------------------------------------------------------------


def test_a_binding_that_was_never_probed_is_immediately_due():
    is_due, next_due = celery_worker.cm_drift_is_due({"id": "bind-a"}, None, NOW)

    assert is_due is True
    assert next_due == ""


def test_a_recently_probed_binding_is_not_due_yet():
    binding = {"id": "bind-a", "config": {"drift_interval_hours": 24}}

    is_due, next_due = celery_worker.cm_drift_is_due(binding, NOW - timedelta(minutes=5), NOW)

    assert is_due is False
    assert next_due  # an ISO deadline the operator can read


def test_per_binding_interval_overrides_the_fleet_default():
    """A binding asking for HOURLY checks must not wait a day."""
    hourly = {"id": "bind-b", "config": {"drift_interval_hours": 1}}
    daily = {"id": "bind-c", "config": {}}
    two_hours_ago = NOW - timedelta(hours=2)

    assert celery_worker.cm_drift_is_due(hourly, two_hours_ago, NOW)[0] is True
    assert celery_worker.cm_drift_is_due(daily, two_hours_ago, NOW)[0] is False


def test_interval_resolution_refuses_noise_and_falls_back():
    default = celery_worker.CM_DRIFT_DEFAULT_INTERVAL_HOURS

    assert celery_worker.cm_drift_interval_hours({"config": {"drift_interval_hours": 6}}) == 6.0
    assert celery_worker.cm_drift_interval_hours({"config": '{"drift_interval_hours": 12}'}) == 12.0
    assert celery_worker.cm_drift_interval_hours({"config": {"drift_interval_hours": "soon"}}) == default
    assert celery_worker.cm_drift_interval_hours({"config": {"drift_interval_hours": -3}}) == default
    assert celery_worker.cm_drift_interval_hours({"config": None}) == default
    assert celery_worker.cm_drift_interval_hours({}) == default


def test_master_switch_defaults_on_and_honours_explicit_falsy_spellings(monkeypatch):
    monkeypatch.delenv(celery_worker.CM_DRIFT_ENABLED_ENV, raising=False)
    assert celery_worker.cm_drift_enabled() is True

    for spelling in ("0", "false", "FALSE", "no", "off"):
        monkeypatch.setenv(celery_worker.CM_DRIFT_ENABLED_ENV, spelling)
        assert celery_worker.cm_drift_enabled() is False

    monkeypatch.setenv(celery_worker.CM_DRIFT_ENABLED_ENV, "true")
    assert celery_worker.cm_drift_enabled() is True


def test_default_interval_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv(celery_worker.CM_DRIFT_INTERVAL_ENV, "6")
    assert celery_worker.cm_drift_default_interval_hours() == 6.0

    monkeypatch.setenv(celery_worker.CM_DRIFT_INTERVAL_ENV, "banana")
    assert celery_worker.cm_drift_default_interval_hours() == celery_worker.CM_DRIFT_DEFAULT_INTERVAL_HOURS


# ---------------------------------------------------------------------------
# Sweep behaviour
# ---------------------------------------------------------------------------


def test_disabled_lane_enqueues_nothing_at_all(monkeypatch, swept):
    db, verify = swept
    monkeypatch.setenv(celery_worker.CM_DRIFT_ENABLED_ENV, "false")

    assert celery_worker.cm_drift_sweep_all() == {"skipped": "disabled"}
    assert db.queries == []
    assert verify.dispatched == []


def test_sweep_probes_only_what_is_due(monkeypatch, swept):
    db, verify = swept
    monkeypatch.delenv(celery_worker.CM_DRIFT_ENABLED_ENV, raising=False)
    db.bindings = [
        {"id": "bind-stale", "project_id": "proj-a", "cm_type": "puppet", "config": {}},
        {"id": "bind-fresh", "project_id": "proj-a", "cm_type": "ansible", "config": {}},
    ]
    # The sweep anchors at the WALL CLOCK, not at a fixture instant: "ten
    # minutes ago" has to be expressed relative to now to mean anything.
    db.last_probes = {"bind-fresh": datetime.now(timezone.utc) - timedelta(minutes=10)}

    summary = celery_worker.cm_drift_sweep_all()

    assert summary["bindings"] == 2
    assert summary["due"] == 1
    assert summary["enqueued"] == 1
    assert summary["results"]["bind-stale"]["enqueued"] is True
    assert summary["results"]["bind-fresh"]["enqueued"] is False
    assert len(verify.dispatched) == 1
    assert db.writes[0]["params"]["binding_id"] == "bind-stale"


def test_queued_run_row_is_auditable_and_dispatched(swept):
    db, verify = swept

    run = celery_worker._enqueue_cm_probe(db, {"id": "bind-a", "project_id": "proj-a"})

    assert run is not None
    assert run["kind"] == "verify"
    assert run["status"] == "queued"
    params = db.writes[0]["params"]
    assert params["binding_id"] == "bind-a"
    assert params["project_id"] == "proj-a"
    assert "'verify'" in db.writes[0]["sql"]
    assert "'queued'" in db.writes[0]["sql"]
    assert "'cm-drift'" in db.writes[0]["sql"]  # WHO asked is part of the audit
    assert verify.dispatched == [run["id"]]


def test_enqueue_shortfall_does_not_raise(swept):
    """A dead store degrades the sweep; it does not empty it with a traceback."""
    db, verify = swept
    db.execute_command = _always_fail  # type: ignore[method-assign]

    assert celery_worker._enqueue_cm_probe(db, {"id": "bind-a"}) is None
    assert verify.dispatched == []


async def _always_fail(sql: str, params: Optional[Dict[str, Any]] = None):
    raise RuntimeError("database is unreachable")


def test_ghost_binding_is_skipped_instead_of_retried_forever(monkeypatch, swept):
    db, verify = swept
    db.bindings = []

    outcome = celery_worker.cm_drift_probe_binding("bind-that-vanished")

    assert outcome["status"] == "skipped"
    assert outcome["reason"] == "binding_not_found"
    assert verify.dispatched == []


def test_probe_requires_an_id_and_honours_an_enabled_binding(monkeypatch, swept):
    db, verify = swept
    db.bindings = [{"id": "bind-live", "project_id": "proj-a", "cm_type": "chef", "config": {}}]

    assert celery_worker.cm_drift_probe_binding("")["status"] == "skipped"

    outcome = celery_worker.cm_drift_probe_binding("bind-live")
    assert outcome["status"] == "queued"
    assert outcome["binding_id"] == "bind-live"
    assert len(verify.dispatched) == 1


def test_sweep_survives_a_database_that_angrily_refuses(monkeypatch):
    def boom() -> Any:
        raise RuntimeError("no route to host")

    monkeypatch.setattr(celery_worker, "_get_optional_adapter", boom)

    summary = celery_worker.cm_drift_sweep_all()

    assert summary["bindings"] == 0
    assert summary["error"]


def test_probe_survives_a_lookup_fault(monkeypatch):
    def boom(_: Any, __: str, ___: Optional[Dict[str, Any]] = None) -> List[Any]:
        raise RuntimeError("no route to host")

    monkeypatch.setattr(celery_worker, "_get_optional_adapter", lambda: object())
    monkeypatch.setattr(celery_worker, "_cm_drift_read", boom)

    outcome = celery_worker.cm_drift_probe_binding("bind-a")

    assert outcome["status"] == "skipped"
    assert outcome["reason"] == "lookup_failed"
