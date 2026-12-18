# SPDX-License-Identifier: MPL-2.0
"""F2.7 Layer-B RECORDER + ORCHESTRATOR - containment, idempotence, ledger labels.

The parser half is pure and lives in ``test_drift_cm_parsers.py``. This file
covers the HALF THAT TOUCHES A DATABASE, with a fake adapter shaped like the real
driver: positional tuples for reads, named-parameter dicts for writes, and an
optional fuse that blows on demand (same doubling style as
``test_drift_events_recording.py``). Four properties matter more than row
contents:

  * NOTHING IS LOST - a ``drift_detected`` verdict always produces at least one
    event, aggregated when the tool output could not be attributed;
  * NOTHING IS DUPLICATED - a redelivered Celery message is recognized by the
    ``cm_runs.id`` acting as ``scan_id`` and writes zero rows the second time;
  * THE LEDGER IS LABELLED - ``layer='b'`` and ``tool=<cm_type>``, which is what
    lets one ``drift_scans`` table serve both drift layers;
  * NOTHING PROPAGATES - a dead database degrades to a count, because the run
    already spent its wall clock talking to real machines.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_drift_cm_recording.py -q
"""

import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services.drift import cm_events  # noqa: E402
from services.drift.scheduler import (  # noqa: E402
    CLASSIFICATION_DRIFT_DETECTED,
    CLASSIFICATION_IN_SYNC,
)

NOW = datetime(2026, 3, 1, 12, 0, 0, tzinfo=timezone.utc)

#: A completed verify run exactly as ``execute_cm_run`` hands it over (the
#: ``_SELECT_RUN_SQL`` projection overlaid with the terminal fields).
RUN = {
    "id": "run-abcdef",
    "project_id": "proj-alpha",
    "binding_id": "bind-webfleet",
    "kind": "verify",
    "cm_type": "chef",
    "inventory": {"hosts": [{"hostname": "web01"}]},
    "config": {},
    "exit_code": 0,
    "log_tail": "",
    "started_at": NOW.isoformat(),
    "finished_at": NOW.isoformat(),
}

#: Chef why-run output: three announcements, all advisory.
WHY_RUN_LOG = """Running in why-run mode
* package[htop] action install would be updated
* file[/etc/motd] action create will be created
* user[deploy] action remove would be deleted
"""

#: Ansible check-mode tail. Used for the executor-seam tests because ansible's
#: look-argv program IS bundled in the pinned image (chef's ``inspec`` is not -
#: a disclosed gap in services.cm_runner.IMAGE_BUNDLED_PROGRAMS), so a chef
#: verify run is refused at pre-flight and never streams anything.
ANSIBLE_CHECK_TAIL = """changed: [web01]

--- before:/etc/ssh/sshd_config
+++ after:/etc/ssh/sshd_config
@@ -10,6 +10,7 @@
-PermitRootLogin yes
+PermitRootLogin no

PLAY RECAP *****
web01 : ok=3 changed=1 unreachable=0 failed=0
"""


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeCmAdapter:
    """Speaks the four statements this lane uses and nothing else.

    Unexpected SQL raises: a writer that sprouted a fifth query must fail loudly
    here rather than pass vacuously against a conveniently permissive double.
    """

    def __init__(
        self,
        *,
        existing: int = 0,
        fail: Optional[Exception] = None,
        fail_on: Optional[str] = None,
        fail_after: Optional[int] = None,
        snapshots: Optional[List[Dict[str, Any]]] = None,
        org_for_project: Optional[str] = "org-alpha",
    ) -> None:
        self.existing = existing
        self.fail = fail
        self.fail_on = fail_on
        self.fail_after = fail_after
        self.snapshots = list(snapshots or [])
        #: T1 mission D-1: ``projects.org_id`` emulation for the recorder's
        #: tenant-anchor lookup (migration 041).
        self.org_for_project = org_for_project
        self.writes: List[Dict[str, Any]] = []
        self.statements: List[str] = []

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        self.statements.append(statement)
        self.writes.append({"sql": statement, "params": dict(params)})
        if self.fail is not None:
            raise self.fail
        if self.fail_on is not None and statement.startswith(self.fail_on):
            if self.fail_after is None or len(self._matching(self.fail_on)) > self.fail_after:
                raise RuntimeError(f"database is on fire during: {statement}")
        if statement.startswith("SELECT org_id FROM projects WHERE id"):
            # The CM lane's tenant anchor: resolved from the run's project_id.
            org = self.org_for_project
            return [] if org is None else [(org,)]

        if statement.startswith("SELECT COUNT(*) FROM drift_events"):
            return [(self.existing,)]
        if statement.startswith("INSERT INTO drift_events"):
            return []
        if statement.startswith("INSERT INTO drift_scans"):
            return []
        if statement.startswith("INSERT INTO cm_fact_snapshots"):
            return []
        if statement.startswith("SELECT facts, captured_at FROM cm_fact_snapshots"):
            return [[json.dumps(row["facts"]), row.get("captured_at")] for row in self.snapshots]
        raise AssertionError(f"unexpected SQL: {statement}")

    def _matching(self, prefix: str) -> List[str]:
        return [statement for statement in self.statements if statement.startswith(prefix)]

    @property
    def events(self) -> List[Dict[str, Any]]:
        return [
            entry["params"]
            for entry in self.writes
            if entry["sql"].startswith("INSERT INTO drift_events")
        ]

    @property
    def scans(self) -> List[Dict[str, Any]]:
        return [
            entry["params"]
            for entry in self.writes
            if entry["sql"].startswith("INSERT INTO drift_scans")
        ]

    @property
    def snapshot_inserts(self) -> List[Dict[str, Any]]:
        return [
            entry["params"]
            for entry in self.writes
            if entry["sql"].startswith("INSERT INTO cm_fact_snapshots")
        ]


class ExplodingAdapter:
    """Raises on EVERY call - the database is not merely empty, it is angry."""

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        raise RuntimeError('relation "drift_events" does not exist')

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        raise RuntimeError('relation "drift_events" does not exist')


def record(adapter: Any, **overrides: Any) -> int:
    """Drive :func:`record_events_for_cm_run` with sensible defaults."""
    kwargs: Dict[str, Any] = {
        "db": adapter,
        "run": {**RUN, **overrides.pop("run_overrides", {})},
        "classification": CLASSIFICATION_DRIFT_DETECTED,
        "entries": cm_events.classify_chef(WHY_RUN_LOG)[1],
        "source": cm_events.SOURCE_CHEF,
    }
    kwargs.update(overrides)
    return asyncio.run(cm_events.record_events_for_cm_run(**kwargs))


def normalize(adapter: Any, **overrides: Any) -> Dict[str, Any]:
    return asyncio.run(
        cm_events.normalize_completed_verify_run(db=adapter, run_row={**RUN, **overrides})
    )


# ---------------------------------------------------------------------------
# Event rows
# ---------------------------------------------------------------------------


def test_one_row_per_attributed_entry_with_the_cm_lineage():
    adapter = FakeCmAdapter()

    written = record(adapter)

    assert written == 3
    assert len(adapter.events) == 3
    for params in adapter.events:
        assert params["workspace_id"] == "bind-webfleet"  # the binding IS the target set
        assert params["project_id"] == "proj-alpha"
        assert params["scan_id"] == "run-abcdef"  # the run is the idempotence key
        assert params["source"] == "chef"
        assert params["status"] == "open"
        assert params["created_at"] == params["updated_at"]
        assert len(str(params["id"])) == 32  # uuid4().hex, matching 023's VARCHAR ids


def test_cm_events_are_stamped_with_the_projects_org():
    """T1 mission D-1: the CM recorder resolves the tenant anchor from the run's
    project (``projects.org_id``) - ONE lookup per run, stamped on every row."""
    adapter = FakeCmAdapter(org_for_project="org-alpha")

    record(adapter)

    assert adapter.events, "sanity"
    for params in adapter.events:
        assert params["org_id"] == "org-alpha"
    lookups = [s for s in adapter.statements if s.startswith("SELECT org_id FROM projects")]
    assert len(lookups) == 1, "one resolution per run, never per event"


def test_unresolvable_cm_project_writes_an_unattributed_row():
    """Fail-open write, hidden read: NULL org still lands the ledger row."""
    adapter = FakeCmAdapter(org_for_project=None)

    record(adapter)

    assert adapter.events
    assert all(params["org_id"] is None for params in adapter.events)


def test_detected_at_is_the_runs_finish_time_not_the_normlalizers_clock():
    adapter = FakeCmAdapter()

    record(adapter)

    for params in adapter.events:
        assert params["detected_at"] == NOW


def test_advisory_flag_passes_straight_through_to_the_column():
    """Why-run predictions are labelled SIMULATION, measurements are not."""
    adapter = FakeCmAdapter()

    record(adapter)

    assert all(params["advisory_only"] is True for params in adapter.events)

    ansible_run = {**RUN, "cm_type": "ansible", "log_tail": ""}
    puppet_entries = cm_events.classify_puppet(
        "File[/etc/motd]: content changed 'a' to 'b'\n"
    )[1]
    other = FakeCmAdapter()
    record(other, entries=puppet_entries, source=cm_events.SOURCE_PUPPET)
    assert all(params["advisory_only"] is False for params in other.events)
    assert other.events[0]["source"] == "puppet"
    assert ansible_run["cm_type"] == "ansible"


def test_unparsable_but_recorded_verdict_writes_the_aggregate_floor():
    adapter = FakeCmAdapter()

    written = record(adapter, entries=[], classification=CLASSIFICATION_DRIFT_DETECTED)

    assert written == 1
    event = adapter.events[0]
    assert event["resource_address"] is None
    assert event["action"] is None
    assert event["attribute_diff"] is None
    assert event["severity"] == "medium"  # neutral: louder than routine, never dismissed
    assert event["advisory_only"] is False  # an unexplained finding gets the benefit


def test_an_in_sync_verdict_writes_nothing():
    adapter = FakeCmAdapter()

    assert record(adapter, classification=CLASSIFICATION_IN_SYNC) == 0
    assert adapter.events == []


def test_second_call_for_the_same_run_is_a_no_op():
    """Celery redelivers; events are immutable facts about ONE observation."""
    adapter = FakeCmAdapter(existing=1)

    assert record(adapter) == 0
    assert adapter.events == []


def test_unsafe_binding_id_is_refused_before_any_write():
    adapter = FakeCmAdapter()

    assert record(adapter, run_overrides={"binding_id": "../../etc/passwd"}) == 0
    assert adapter.events == []

    blank = FakeCmAdapter()
    assert record(blank, run_overrides={"binding_id": "  "}) == 0
    assert blank.events == []


def test_missing_database_degrades_to_zero():
    assert record(None) == 0


def test_database_fault_midway_returns_the_partial_count():
    """The verdict outranks its bookkeeping: report what landed, raise nothing."""
    adapter = FakeCmAdapter(fail_on="INSERT INTO drift_events", fail_after=1)

    written = record(adapter)

    assert written == 1
    attempts = [
        statement
        for statement in adapter.statements
        if statement.startswith("INSERT INTO drift_events")
    ]
    assert len(attempts) == 2  # the SECOND insert is the one that blew up


def test_entirely_dead_database_returns_zero_without_raising():
    assert record(ExplodingAdapter()) == 0


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


def test_orchestrator_ledgers_layer_b_with_the_tools_own_name():
    adapter = FakeCmAdapter()

    outcome = normalize(adapter, log_tail=WHY_RUN_LOG)

    assert outcome["classification"] == CLASSIFICATION_DRIFT_DETECTED
    assert outcome["events_written"] == 3
    assert outcome["ledger"] is True
    ledger = adapter.scans[0]
    assert ledger["layer"] == "b"
    assert ledger["tool"] == "chef"
    assert ledger["workspace_id"] == "bind-webfleet"
    assert ledger["project_id"] == "proj-alpha"
    assert ledger["classification"] == CLASSIFICATION_DRIFT_DETECTED
    assert ledger["exit_code"] == 0
    assert ledger["id"] == "run-abcdef"


def test_orchestrator_skips_unknown_cm_types_without_touching_the_store():
    adapter = FakeCmAdapter()

    outcome = normalize(adapter, cm_type="saltstack")

    assert outcome == {"classification": "", "events_written": 0, "ledger": False}
    assert adapter.writes == []


def test_orchestrator_still_ledgers_when_the_event_writes_die():
    """The ledger is memory; the events are the product. Memory survives."""
    adapter = FakeCmAdapter(fail_on="INSERT INTO drift_events")

    outcome = normalize(adapter)

    assert outcome["ledger"] is True
    assert outcome["events_written"] == 0
    assert len(adapter.scans) == 1


def test_orchestrator_records_a_failed_classification_as_ledger_only():
    """A verify that errored out is a fact about the probe, not about drift."""
    adapter = FakeCmAdapter()
    unreachable_recap = "PLAY RECAP *****\nweb01 : ok=1 changed=0 unreachable=2 failed=0\n"
    classification, entries = cm_events.classify_ansible(unreachable_recap)

    outcome = asyncio.run(
        cm_events.normalize_completed_verify_run(
            db=adapter,
            run_row={**RUN, "cm_type": "ansible", "log_tail": unreachable_recap},
            facts=None,
        )
    )
    assert classification == "failed"
    assert entries == []
    assert outcome["classification"] == "failed"
    assert outcome["events_written"] == 0
    assert adapter.scans[0]["classification"] == "failed"


def test_orchestrator_never_raises_even_with_a_hostile_store():
    outcome = asyncio.run(
        cm_events.normalize_completed_verify_run(db=ExplodingAdapter(), run_row=dict(RUN))
    )

    assert outcome["classification"] == CLASSIFICATION_DRIFT_DETECTED
    assert outcome["events_written"] == 0
    assert outcome["ledger"] is False


# ---------------------------------------------------------------------------
# The cm_runner hook (F2.7 seam: verify runs only)
# ---------------------------------------------------------------------------


class RunHarnessAdapter:
    """Answers the run SELECT and records everything else."""

    def __init__(self, row: Dict[str, Any]) -> None:
        self.row = row
        self.statements: List[str] = []

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql)

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql)

    def _handle(self, sql: str) -> List[Any]:
        statement = " ".join(sql.split())
        self.statements.append(statement)
        if "FROM cm_runs r JOIN cm_bindings" in statement:
            return [dict(self.row)]
        return []


@pytest.fixture()
def hooked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Drive ``execute_cm_run`` against doubles; record what it normalizes."""
    from services import cm_runner
    from services.drift import cm_events as drift_cm

    calls: List[Dict[str, Any]] = []

    def spy(**kwargs: Any) -> Any:
        calls.append(kwargs)

    def fake_stream(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        # run_stream is dispatched through asyncio.to_thread: it must be SYNC.
        return {"exit_code": 0, "output_tail": ANSIBLE_CHECK_TAIL, "timed_out": False}

    monkeypatch.setattr(drift_cm, "normalize_completed_verify_run", spy)
    monkeypatch.setattr(cm_runner, "resolve_image", lambda cm_type: "iacgenie-runner:1")
    monkeypatch.setattr(cm_runner, "prepare_workspace", lambda project_id, binding: tmp_path)
    monkeypatch.setattr(cm_runner, "run_stream", fake_stream)
    return calls, monkeypatch


def _run_row(**overrides: Any) -> Dict[str, Any]:
    row = {
        "id": "run-hook",
        "project_id": "proj-alpha",
        "binding_id": "bind-webfleet",
        "kind": "verify",
        "status": "queued",
        "image": None,
        "argv": None,
        "exit_code": None,
        "summary": None,
        "error": None,
        "created_by": None,
        "started_at": None,
        "finished_at": None,
        "created_at": None,
        "cm_type": "ansible",
        "enabled": True,
        "inventory": {},
        "config": {},
        "secret_ref": "",
        "repo_url": None,
        "repo_branch": None,
        "repo_subdir": None,
        "inventory_mode": "static",
    }
    row.update(overrides)
    return row


def _drive(monkeypatch: pytest.MonkeyPatch, adapter: Any, **overrides: Any) -> Dict[str, Any]:
    from services import cm_runner

    monkeypatch.setattr(cm_runner, "_adapter", lambda: adapter)
    return asyncio.run(cm_runner.execute_cm_run(str(overrides.pop("run_id", "run-hook"))))


def test_completed_verify_run_is_handed_to_the_drift_adapters(hooked, monkeypatch):
    calls, _ = hooked
    adapter = RunHarnessAdapter(_run_row())

    summary = _drive(monkeypatch, adapter)

    assert summary["status"] == "succeeded"
    assert len(calls) == 1
    run_row = calls[0]["run_row"]
    assert run_row["binding_id"] == "bind-webfleet"
    assert run_row["cm_type"] == "ansible"
    assert run_row["log_tail"] == ANSIBLE_CHECK_TAIL  # the SAME tail persisted
    assert run_row["status"] == "succeeded"
    assert run_row["exit_code"] == 0
    assert run_row["finished_at"] is not None
    assert calls[0]["db"] is adapter


def test_a_non_zero_verify_exit_still_carries_its_observation(hooked, monkeypatch):
    """Exit 2 is a FINDING for a checker, not a reason to discard the output."""
    calls, mp = hooked
    from services import cm_runner

    def dirty_stream(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        return {"exit_code": 2, "output_tail": ANSIBLE_CHECK_TAIL, "timed_out": False}

    mp.setattr(cm_runner, "run_stream", dirty_stream)

    summary = _drive(mp, RunHarnessAdapter(_run_row()))

    assert summary["status"] == "failed"
    assert len(calls) == 1
    assert calls[0]["run_row"]["status"] == "failed"


@pytest.mark.parametrize("kind", ["converge", "dry-run", "preview"])
def test_mutating_and_simulating_kinds_are_left_alone(hooked, monkeypatch, kind):
    """Converge mutates; only verify produces the check-mode output we read."""
    calls, _ = hooked

    _drive(monkeypatch, RunHarnessAdapter(_run_row(kind=kind)), kind=kind)

    assert calls == []


def test_pre_flight_rejections_produce_no_ledger_row(hooked, monkeypatch):
    """A run that never contacted the fleet observed nothing about it."""
    calls, mp = hooked

    summary = _drive(mp, RunHarnessAdapter(_run_row(enabled=False)))

    assert summary["status"] == "failed"
    assert summary.get("error") == "binding_disabled"
    assert calls == []


def test_a_hostile_normalizer_can_never_sink_the_run(hooked, monkeypatch):
    calls, mp = hooked
    from services.drift import cm_events as drift_cm

    def explode(**kwargs: Any) -> None:
        raise RuntimeError("normalization exploded")

    mp.setattr(drift_cm, "normalize_completed_verify_run", explode)

    summary = _drive(mp, RunHarnessAdapter(_run_row()))

    assert summary["status"] == "succeeded"
    assert calls == []


def test_streamed_failure_errors_are_the_only_ones_worth_ledgering():
    from services import cm_runner

    assert cm_runner._is_streamed_failure("exit_2") is True
    assert cm_runner._is_streamed_failure("timeout") is True
    for preflight in ("binding_disabled", "cli_unavailable:inspec", "secret_unresolved", "runtime_unavailable"):
        assert cm_runner._is_streamed_failure(preflight) is False
    assert cm_runner._is_streamed_failure(None) is False


# ---------------------------------------------------------------------------
# Fact tracking (opt-in)
# ---------------------------------------------------------------------------


def test_fact_tracking_is_off_unless_the_binding_asks_for_it():
    assert cm_events.fact_tracking_enabled({"config": {}}) is False
    assert cm_events.fact_tracking_enabled({"config": {"fact_tracking": {"enabled": False}}}) is False
    assert cm_events.fact_tracking_enabled({"config": {"fact_tracking": {"enabled": True}}}) is True
    assert cm_events.fact_tracking_enabled({"config": "{\"fact_tracking\": true}"}) is True
    assert cm_events.fact_tracking_enabled({}) is False


def test_enabled_tracking_folds_the_delta_in_and_remembers_today():
    adapter = FakeCmAdapter(
        snapshots=[{"facts": {"packages": {"openssl": "3.0.2"}}, "captured_at": NOW}]
    )
    binding = {
        **RUN,
        "cm_type": "puppet",
        "config": {"fact_tracking": {"enabled": True}},
        "log_tail": "File[/etc/motd]: content changed 'a' to 'b'\n",
    }

    outcome = asyncio.run(
        cm_events.normalize_completed_verify_run(
            db=adapter, run_row=binding, facts={"packages": {"openssl": "3.2.1"}}
        )
    )

    # one noop finding + one fact delta
    assert outcome["events_written"] == 2
    fact_events = [event for event in adapter.events if event["resource_address"]]
    assert any(str(event["resource_address"]).startswith("fact:") for event in fact_events)
    assert len(adapter.snapshot_inserts) == 1
    stored = adapter.snapshot_inserts[0]
    assert json.loads(stored["facts"]) == {"packages": {"openssl": "3.2.1"}}
    assert stored["binding_id"] == "bind-webfleet"


def test_first_ever_capture_establishes_a_baseline_and_reports_no_fact_drift():
    """Diffing against an IMAGINARY empty history would file every fact as new."""
    adapter = FakeCmAdapter(snapshots=[])

    outcome = asyncio.run(
        cm_events.normalize_completed_verify_run(
            db=adapter,
            run_row={
                **RUN,
                "cm_type": "puppet",
                "config": {"fact_tracking": {"enabled": True}},
                "log_tail": "File[/etc/motd]: content changed 'a' to 'b'\n",
            },
            facts={"kernel": "Linux", "packages": {"openssl": "3.2.1"}},
        )
    )

    # exactly the ONE noop finding: no phantom "every fact was just created" rows
    assert outcome["events_written"] == 1
    assert [event["resource_address"] for event in adapter.events] == ["File[/etc/motd]"]
    assert len(adapter.snapshot_inserts) == 1


def test_maybe_track_facts_refuses_unsafe_ids_and_empty_payloads():
    adapter = FakeCmAdapter()

    assert asyncio.run(cm_events.maybe_track_facts(db=adapter, binding={"id": "../evil"}, facts={"a": 1})) == 0
    assert asyncio.run(cm_events.maybe_track_facts(db=adapter, binding={"id": "bind-a"}, facts={})) == 0
    assert asyncio.run(cm_events.maybe_track_facts(db=None, binding={"id": "bind-a"}, facts={"a": 1})) == 0
    assert adapter.snapshot_inserts == []

    assert asyncio.run(cm_events.maybe_track_facts(db=adapter, binding={"id": "bind-a"}, facts={"a": 1})) == 1
    assert len(adapter.snapshot_inserts) == 1


def test_latest_fact_snapshot_decodes_the_stored_document():
    adapter = FakeCmAdapter(
        snapshots=[{"facts": {"kernel": "Linux"}, "captured_at": NOW.isoformat()}]
    )

    snapshot = asyncio.run(cm_events.latest_fact_snapshot(db=adapter, binding_id="bind-webfleet"))

    assert snapshot is not None
    assert snapshot["facts"] == {"kernel": "Linux"}
    assert snapshot["captured_at"] == NOW


def test_latest_fact_snapshot_answers_none_for_absence_and_faults():
    assert asyncio.run(cm_events.latest_fact_snapshot(db=FakeCmAdapter(), binding_id="bind-a")) is None
    assert asyncio.run(cm_events.latest_fact_snapshot(db=FakeCmAdapter(), binding_id="")) is None
    assert asyncio.run(cm_events.latest_fact_snapshot(db=ExplodingAdapter(), binding_id="bind-a")) is None


def test_puppetdb_fetch_is_opt_in_and_never_raises(monkeypatch):
    monkeypatch.delenv("PUPPETDB_URL", raising=False)
    assert asyncio.run(cm_events.fetch_puppetdb_facts(certnames=["web01"])) is None

    monkeypatch.setenv("PUPPETDB_URL", "http://puppetdb.invalid:8080")
    # Unreachable host: the fault collapses to None rather than escaping.
    assert asyncio.run(cm_events.fetch_puppetdb_facts(certnames=["web01"])) is None
    assert asyncio.run(cm_events.fetch_puppetdb_facts(certnames=[])) is None


@pytest.mark.parametrize("bad", ["", None, "   "])
def test_recorder_treats_blank_sources_defensively(bad):
    """``source`` is NOT NULL: a blank label must not cost us the finding."""
    adapter = FakeCmAdapter()

    written = record(adapter, entries=[], source=bad)  # type: ignore[arg-type]

    assert written == 1
    assert adapter.events[0]["source"] == cm_events.UNKNOWN_SOURCE_FALLBACK


# ---------------------------------------------------------------------------
# Card P4.1: correlation propagation (component_id + target_refs, migration 059)
# ---------------------------------------------------------------------------

#: A binding inventory carrying the CONFIGURE-time correlation snapshot exactly
#: as ``run_cm_stage`` step 2 persists it into ``cm_bindings.inventory``.
CORRELATED_INVENTORY = {
    "hosts": [{"hostname": "web01"}],
    "correlation": {
        "component_id": "webcfg",
        "target_refs": {"aws_instance.web": ["52.10.0.10", "web-2.example.com"]},
    },
}


def test_correlated_run_stamps_every_event_with_the_snapshot():
    """The per-entry payloads all carry the run's correlation - ONE derivation
    from the joined binding inventory, zero new queries."""
    adapter = FakeCmAdapter()

    written = record(adapter, run_overrides={"inventory": CORRELATED_INVENTORY})

    assert written == 3
    for params in adapter.events:
        assert params["component_id"] == "webcfg"
        assert json.loads(params["target_refs"]) == {
            "aws_instance.web": ["52.10.0.10", "web-2.example.com"]
        }


def test_the_aggregate_floor_event_also_carries_the_correlation():
    """Granularity is per-RUN: even the unattributed aggregate event gets the
    same keys - it describes the SAME managed target set."""
    adapter = FakeCmAdapter()

    written = record(
        adapter, entries=[], run_overrides={"inventory": CORRELATED_INVENTORY}
    )

    assert written == 1
    params = adapter.events[0]
    assert params["resource_address"] is None  # still the aggregate floor
    assert params["component_id"] == "webcfg"
    assert json.loads(params["target_refs"]) == {
        "aws_instance.web": ["52.10.0.10", "web-2.example.com"]
    }


def test_legacy_run_without_a_snapshot_writes_null_correlation():
    """The default RUN fixture has no ``correlation`` key: legacy/single-tool
    runs stay byte-for-byte unaffected (NULL/NULL)."""
    adapter = FakeCmAdapter()

    record(adapter)

    assert adapter.events
    for params in adapter.events:
        assert params["component_id"] is None
        assert params["target_refs"] is None


@pytest.mark.parametrize(
    "refs",
    [
        [],  # a LIST is not the canonical object shape
        {},  # empty dict = nothing derivable
        "aws_instance.web",  # a string is not a mapping
        None,  # absent value
    ],
)
def test_malformed_target_refs_degrade_to_null_never_invented(refs):
    """Strict canonicalization: only a well-formed non-empty dict lands; every
    malformed variant stores NULL (honesty rule, constraint 5)."""
    adapter = FakeCmAdapter()

    record(
        adapter,
        run_overrides={
            "inventory": {"correlation": {"component_id": "webcfg", "target_refs": refs}}
        },
    )

    assert adapter.events
    for params in adapter.events:
        assert params["target_refs"] is None


def test_blank_component_id_stays_null_but_valid_refs_survive():
    """The two keys are independent: a blank id NULLs alone, never poisons refs."""
    adapter = FakeCmAdapter()

    record(
        adapter,
        run_overrides={
            "inventory": {
                "correlation": {
                    "component_id": "   ",
                    "target_refs": {"aws_instance.web": ["52.10.0.10"]},
                }
            }
        },
    )

    for params in adapter.events:
        assert params["component_id"] is None
        assert json.loads(params["target_refs"]) == {"aws_instance.web": ["52.10.0.10"]}


@pytest.mark.parametrize(
    "inventory",
    [{}, {"correlation": None}, {"correlation": "not-a-mapping"}, {"correlation": 7}],
)
def test_missing_or_junk_snapshots_write_null_correlation(inventory):
    adapter = FakeCmAdapter()

    record(adapter, run_overrides={"inventory": inventory})

    assert adapter.events
    for params in adapter.events:
        assert params["component_id"] is None
        assert params["target_refs"] is None


def test_no_new_sql_statements_are_introduced_by_correlation():
    """Persistence rides the EXISTING statements: the correlated run issues the
    same statement mix as the legacy one (zero new SQL, zero new queries)."""
    plain = FakeCmAdapter()
    record(plain)
    correlated = FakeCmAdapter()
    record(correlated, run_overrides={"inventory": CORRELATED_INVENTORY})

    assert plain.statements == correlated.statements
