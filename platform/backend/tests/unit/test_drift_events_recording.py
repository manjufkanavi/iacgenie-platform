# SPDX-License-Identifier: MPL-2.0
"""F2.5 drift-event RECORDER - containment, idempotence and the two hooks.

The parser half is pure and lives in ``test_drift_events_parser.py``. This file
covers the HALF THAT TOUCHES A DATABASE, and it does so with a fake adapter
shaped like the real driver: POSITIONAL tuples for reads, named-parameter dicts
for writes, and an optional fuse that blows on demand. Three properties matter
more than the row contents:

  * NOTHING IS LOST - a ``drift_detected`` verdict always produces at least one
    event, aggregated when the plan text could not be attributed;
  * NOTHING IS DUPLICATED - a retried scan is recognized by its ``scan_id`` and
    writes zero rows the second time;
  * NOTHING PROPAGATES - a dead database degrades to ``0``, because the probe
    already spent six minutes proving the drift and wrote its ledger row.

The scheduler-side additions (``plan_capture`` / ``normalizer``) are tested here
too, against the SAME doubles ``test_drift_scheduler.py`` uses, since they are
the seam the Celery worker drives.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_drift_events_recording.py -q
"""

import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services.drift import events, scheduler  # noqa: E402

NOW = datetime(2026, 3, 1, 12, 0, 0, tzinfo=timezone.utc)

#: A scan summary exactly as ``scan_one_workspace`` returns it post-F2.5.
SCAN = {
    "workspace_id": "ws-alpha",
    "project_id": "proj-alpha",
    "status": "completed",
    "classification": "drift_detected",
    "exit_code": 2,
    "persisted": True,
    "scan_id": "scan-abcdef",
    "started_at": NOW.isoformat(),
    "finished_at": NOW.isoformat(),
}

#: Two attributable resources, one with deltas.
PLAN_TWO_RESOURCES = """
  # aws_instance.web will be updated in-place
  ~ instance_type: "t3.small" => "t3.medium"
  ~ ami:           "ami-old" => "ami-new"
  # aws_s3_bucket.logs will be destroyed
"""


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeEventAdapter:
    """Speaks ``drift_events`` SQL and nothing else.

    Records every statement so a test can prove WHICH branch ran, and honours an
    ``existing`` count to exercise the dedupe guard. Unexpected SQL raises: a
    writer that sprouted a third query must fail loudly here rather than pass
    vacuously against a conveniently permissive double.
    """

    def __init__(self, *, existing: int = 0, fail: Optional[Exception] = None) -> None:
        self.existing = existing
        self.fail = fail
        self.rows: List[Dict[str, Any]] = []
        self.statements: List[str] = []
        self.params: List[Dict[str, Any]] = []

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        self.statements.append(statement)
        self.params.append(dict(params))
        if self.fail is not None:
            raise self.fail
        if statement.startswith("SELECT COUNT(*) FROM drift_events"):
            return [(self.existing,)]
        if statement.startswith("INSERT INTO drift_events"):
            self.rows.append(dict(params))
            return []
        raise AssertionError(f"unexpected SQL: {statement}")

    @property
    def inserted(self) -> List[Dict[str, Any]]:
        """Every ``drift_events`` INSERT payload, in write order."""
        return [
            params
            for statement, params in zip(self.statements, self.params)
            if statement.startswith("INSERT INTO drift_events")
        ]


class ScanAwareAdapter(FakeEventAdapter):
    """Absorbs the ``drift_scans`` ledger INSERT as well as the event writes.

    Needed by the end-to-end seam test only: the scheduler persists its verdict
    through the SAME adapter before invoking the normalizer, and a probe whose
    ledger write failed never reaches normalization at all.
    """

    def __init__(self) -> None:
        super().__init__()
        self.scans: List[Dict[str, Any]] = []

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        if statement.startswith("INSERT INTO drift_scans"):
            self.scans.append(dict(params))
            return []
        if statement.startswith("SELECT org_id FROM projects"):
            # T1 mission D-1: the scheduler's tenant-anchor probe (migration 041).
            return [("org-alpha",)]
        return super()._handle(sql, params)


class ExplodingAdapter:
    """Raises on EVERY call - the database is not merely empty, it is angry."""

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        raise RuntimeError('relation "drift_events" does not exist')

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        raise RuntimeError('relation "drift_events" does not exist')


class FakeRunner:
    """Stand-in for :class:`~services.tofu_runner.TofuRunner`."""

    def __init__(self, *, exit_code: Any = 2, stdout_tail: str = "") -> None:
        self.exit_code = exit_code
        self.stdout_tail = stdout_tail
        self.calls: List[tuple] = []

    async def run(self, session_id: str, command: str, **kwargs: Any) -> Any:
        self.calls.append((session_id, command))
        return SimpleNamespace(exit_code=self.exit_code, stdout_tail=self.stdout_tail)


class FakeScanDb:
    """Captures the ledger INSERT (same double as ``test_drift_scheduler``).

    T1 mission D-1: also answers the scheduler's tenant-anchor lookup
    (``projects.org_id``) via ``execute_query``, kept out of ``inserts``.
    """

    def __init__(self, *, org_for_project: Optional[str] = "org-alpha") -> None:
        self.inserts: List[Dict[str, Any]] = []
        self.org_for_project = org_for_project

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        self.inserts.append({"sql": " ".join(sql.split()), "params": dict(params or {})})
        return []

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        statement = " ".join(sql.split())
        if statement.startswith("SELECT org_id FROM projects"):
            org = self.org_for_project
            return [] if org is None else [(org,)]
        raise AssertionError(f"unexpected SQL: {statement}")


def _scan(**overrides: Any) -> Dict[str, Any]:
    scan = dict(SCAN)
    scan.update(overrides)
    return scan


def record(adapter: Any, *, plan: Optional[str], **overrides: Any) -> int:
    """Drive :func:`record_events_for_scan` with a mutated scan summary."""
    return asyncio.run(
        events.record_events_for_scan(db=adapter, scan=_scan(**overrides), plan_output=plan)
    )


# ---------------------------------------------------------------------------
# Attribution path
# ---------------------------------------------------------------------------


def test_parsed_plan_writes_one_row_per_resource():
    adapter = FakeEventAdapter()

    written = record(adapter, plan=PLAN_TWO_RESOURCES)

    assert written == 2
    assert len(adapter.inserted) == 2
    web, bucket = adapter.inserted
    assert web["resource_address"] == "aws_instance.web"
    assert web["action"] == "update"
    assert web["severity"] == "medium"
    assert bucket["resource_address"] == "aws_s3_bucket.logs"
    assert bucket["action"] == "delete"
    assert bucket["severity"] == "high"


def test_every_row_carries_the_lineage_and_vocabulary_the_reader_needs():
    """scan_id / source / status / timestamps are what make a row navigable."""
    adapter = FakeEventAdapter()

    record(adapter, plan=PLAN_TWO_RESOURCES)

    for params in adapter.inserted:
        assert params["scan_id"] == "scan-abcdef"
        assert params["workspace_id"] == "ws-alpha"
        assert params["project_id"] == "proj-alpha"
        assert params["source"] == "tofu"
        assert params["status"] == "open"
        assert params["created_at"] == params["updated_at"]
        assert len(str(params["id"])) == 32  # uuid4().hex, matching 023's VARCHAR ids
        assert int(params["id"], 16) >= 0


def test_event_rows_inherit_the_scan_summary_org_stamp():
    """T1 mission D-1: the recorder reads ``org_id`` OFF THE SCAN SUMMARY (the
    scheduler resolved it once) - one resolution per scan, no extra queries."""
    adapter = FakeEventAdapter()

    record(adapter, plan=PLAN_TWO_RESOURCES, org_id="org-alpha")

    assert adapter.inserted, "sanity"
    for params in adapter.inserted:
        assert params["org_id"] == "org-alpha"
    assert not any(
        statement.startswith("SELECT org_id FROM projects") for statement in adapter.statements
    ), "the recorder must NOT re-resolve the anchor per event"


def test_unattributed_scan_writes_unattributed_events():
    """No org on the summary => NULL on the rows (fail-open write, hidden read)."""
    adapter = FakeEventAdapter()

    record(adapter, plan=PLAN_TWO_RESOURCES, org_id=None)

    assert adapter.inserted
    assert all(params["org_id"] is None for params in adapter.inserted)


def test_attribute_diff_round_trips_through_json():
    adapter = FakeEventAdapter()

    record(adapter, plan=PLAN_TWO_RESOURCES)

    web = adapter.inserted[0]
    decoded = json.loads(web["attribute_diff"])
    assert decoded == [
        {"attribute": "instance_type", "before": "t3.small", "after": "t3.medium"},
        {"attribute": "ami", "before": "ami-old", "after": "ami-new"},
    ]
    # A resource with NO deltas stores NULL, not "[]" - an empty array would
    # claim "compared, nothing changed" about something that plainly changed.
    assert adapter.inserted[1]["attribute_diff"] is None


def test_ids_are_unique_within_one_batch():
    adapter = FakeEventAdapter()

    record(adapter, plan=PLAN_TWO_RESOURCES)

    ids = [params["id"] for params in adapter.inserted]
    assert len(set(ids)) == len(ids)


def test_detected_at_is_the_PROBE_FINISH_TIME_not_the_insert_time():
    """A late normalizer must not age findings that already happened."""
    adapter = FakeEventAdapter()

    record(adapter, plan=PLAN_TWO_RESOURCES, finished_at="2026-01-02T03:04:05+00:00")

    detected = adapter.inserted[0]["detected_at"]
    assert detected.year == 2026 and detected.month == 1 and detected.day == 2
    assert detected.hour, 3 and detected.minute == 4


def test_naive_finished_timestamps_are_assumed_utc():
    adapter = FakeEventAdapter()

    record(adapter, plan=PLAN_TWO_RESOURCES, finished_at="2026-01-02T03:04:05")

    assert adapter.inserted[0]["detected_at"].tzinfo is not None


# ---------------------------------------------------------------------------
# The aggregate floor
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "plan",
    [None, "", "   ", "Error: Failed to load state", "totally unrelated words"],
)
def test_unparsable_output_still_records_ONE_aggregate_event(plan: Optional[str]):
    """Silence would equate 'could not attribute' with 'nothing drifted'."""
    adapter = FakeEventAdapter()

    written = record(adapter, plan=plan)

    assert written == 1
    row = adapter.inserted[0]
    assert row["resource_address"] is None
    assert row["action"] is None
    assert row["attribute_diff"] is None
    assert row["severity"] == "medium"
    assert row["scan_id"] == "scan-abcdef"


def test_aggregate_event_is_used_even_when_the_plan_is_half_readable():
    """Partial scrapes yield the resources they DID recognise - no fallback."""
    adapter = FakeEventAdapter()

    written = record(adapter, plan="  # aws_instance.web will be created\nnoise\n")

    assert written == 1
    assert adapter.inserted[0]["resource_address"] == "aws_instance.web"
    assert adapter.inserted[0]["severity"] == "low"


# ---------------------------------------------------------------------------
# Verdicts that owe nobody an explanation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"classification": "in_sync"},
        {"classification": "failed"},
        {"classification": None},
        {"status": "failed"},
        {"status": "invalid"},
    ],
)
def test_only_completed_drift_detected_scans_are_normalized(overrides: Dict[str, Any]):
    adapter = FakeEventAdapter()

    assert record(adapter, plan=PLAN_TWO_RESOURCES, **overrides) == 0
    assert adapter.statements == [], "no SQL at all may be issued for a non-verdict"


def test_unsafe_workspace_id_is_refused_before_any_io():
    """Same traversal defence the scheduler applies to sandbox names."""
    adapter = FakeEventAdapter()

    assert record(adapter, plan=PLAN_TWO_RESOURCES, workspace_id="../../etc/passwd") == 0
    assert record(adapter, plan=PLAN_TWO_RESOURCES, workspace_id="") == 0
    assert adapter.statements == []


def test_missing_adapter_is_a_quiet_no_op():
    assert (
        asyncio.run(
            events.record_events_for_scan(db=None, scan=_scan(), plan_output=PLAN_TWO_RESOURCES)
        )
        == 0
    )


def test_empty_scan_mapping_writes_nothing():
    adapter = FakeEventAdapter()

    assert asyncio.run(events.record_events_for_scan(db=adapter, scan={}, plan_output=None)) == 0


# ---------------------------------------------------------------------------
# Idempotence
# ---------------------------------------------------------------------------


def test_a_retried_scan_writes_nothing_second_time():
    """Events are immutable facts; a redelivered task must not triple them."""
    adapter = FakeEventAdapter(existing=2)

    assert record(adapter, plan=PLAN_TWO_RESOURCES) == 0
    assert adapter.inserted == []
    assert any("SELECT COUNT(*) FROM drift_events" in sql for sql in adapter.statements)


def test_dedupe_guard_binds_the_scan_id_as_a_parameter():
    adapter = FakeEventAdapter(existing=1)

    record(adapter, plan=PLAN_TWO_RESOURCES)

    guard = [
        params
        for statement, params in zip(adapter.statements, adapter.params)
        if statement.startswith("SELECT COUNT(*)")
    ][0]
    assert guard == {"scan_id": "scan-abcdef"}


def test_a_scan_without_an_id_skips_the_guard_but_still_records():
    """No id means nothing to correlate; the verdict still deserves a row."""
    adapter = FakeEventAdapter()

    assert record(adapter, plan=PLAN_TWO_RESOURCES, scan_id="") == 2
    assert not any("SELECT COUNT(*)" in sql for sql in adapter.statements)
    assert adapter.inserted[0]["scan_id"] is None


# ---------------------------------------------------------------------------
# Containment
# ---------------------------------------------------------------------------


def test_a_dead_database_returns_zero_instead_of_raising():
    adapter = ExplodingAdapter()

    assert record(adapter, plan=PLAN_TWO_RESOURCES) == 0


def test_partial_writes_report_how_many_actually_landed():
    """Fail midway: the rows that exist stay, and the count tells the truth."""

    class HalfBroken(FakeEventAdapter):
        """Dies after the dedupe probe and ONE insert - connection reset."""

        def __init__(self) -> None:
            super().__init__()
            self.calls = 0

        async def _guarded(self, sql: str, params: Optional[Dict[str, Any]]):
            self.calls += 1
            if self.calls > 2:
                raise RuntimeError("connection reset")
            return super()._handle(sql, params or {})

        async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
            return await self._guarded(sql, params)

        async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
            return await self._guarded(sql, params)

    adapter = HalfBroken()

    assert record(adapter, plan=PLAN_TWO_RESOURCES) == 1
    assert len(adapter.rows) == 1


def test_statement_shapes_target_the_migration_table():
    """Guard against a rename drifting away from migration 033."""
    assert "FROM drift_events" in events._COUNT_EVENTS_FOR_SCAN_SQL
    assert "INTO drift_events" in events._INSERT_EVENT_SQL


# ---------------------------------------------------------------------------
# Scheduler hooks: plan_capture + normalizer (F2.5 additions)
# ---------------------------------------------------------------------------


def _sandbox(tmp_path: Path, name: str = "ws-alpha") -> Path:
    root = tmp_path / "sandboxes"
    (root / name).mkdir(parents=True, exist_ok=True)
    return root


def test_defaults_are_byte_identical_to_pre_f25_behaviour(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """Passing neither hook changes nothing about the existing contract."""
    monkeypatch.setenv("WORKSPACE_ROOT", str(_sandbox(tmp_path)))
    db = FakeScanDb()

    summary = asyncio.run(
        scheduler.scan_one_workspace(
            workspace_id="ws-alpha",
            project_id="proj-alpha",
            runner=FakeRunner(exit_code=2, stdout_tail=PLAN_TWO_RESOURCES),
            db=db,
            now=NOW,
        )
    )

    assert summary["classification"] == "drift_detected"
    assert summary["persisted"] is True
    assert summary["scan_id"]
    assert len(summary["scan_id"]) == 32
    assert "error" not in summary


def test_the_ledger_row_and_the_summary_share_one_scan_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """Events hang off the id the summary names - they must be the same id."""
    monkeypatch.setenv("WORKSPACE_ROOT", str(_sandbox(tmp_path)))
    db = FakeScanDb()

    summary = asyncio.run(
        scheduler.scan_one_workspace(
            workspace_id="ws-alpha",
            project_id="proj-alpha",
            runner=FakeRunner(exit_code=2),
            db=db,
            now=NOW,
        )
    )

    assert db.inserts[0]["params"]["id"] == summary["scan_id"]


def test_plan_capture_collects_the_runner_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("WORKSPACE_ROOT", str(_sandbox(tmp_path)))
    capture: List[str] = []

    asyncio.run(
        scheduler.scan_one_workspace(
            workspace_id="ws-alpha",
            project_id="proj-alpha",
            runner=FakeRunner(exit_code=2, stdout_tail=PLAN_TWO_RESOURCES),
            db=FakeScanDb(),
            now=NOW,
            plan_capture=capture,
        )
    )

    assert capture == [PLAN_TWO_RESOURCES.strip()]


def test_plan_capture_stays_empty_when_the_runner_offered_no_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("WORKSPACE_ROOT", str(_sandbox(tmp_path)))
    capture: List[str] = []

    asyncio.run(
        scheduler.scan_one_workspace(
            workspace_id="ws-alpha",
            project_id=None,
            runner=FakeRunner(exit_code=0),
            db=FakeScanDb(),
            now=NOW,
            plan_capture=capture,
        )
    )

    assert capture == []


def test_normalizer_fires_once_with_the_scan_and_the_plan_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("WORKSPACE_ROOT", str(_sandbox(tmp_path)))
    seen: List[Dict[str, Any]] = []

    async def normalizer(**kwargs: Any) -> int:
        seen.append(kwargs)
        return 2

    summary = asyncio.run(
        scheduler.scan_one_workspace(
            workspace_id="ws-alpha",
            project_id="proj-alpha",
            runner=FakeRunner(exit_code=2, stdout_tail=PLAN_TWO_RESOURCES),
            db=FakeScanDb(),
            now=NOW,
            plan_capture=[],
            normalizer=normalizer,
        )
    )

    assert len(seen) == 1
    call = seen[0]
    assert call["scan"]["scan_id"] == summary["scan_id"]
    assert call["scan"]["classification"] == "drift_detected"
    assert call["plan_output"] == PLAN_TWO_RESOURCES.strip()
    # EXACTLY the keywords :func:`record_events_for_scan` declares: a renamed
    # hook argument would surface here rather than as a TypeError in production.
    assert set(call) == {"db", "scan", "plan_output"}
    assert call["db"] is not None


def test_normalizer_is_passed_the_real_recorder_signature(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """End-to-end seam: the worker's hook must satisfy the service's keywords."""
    monkeypatch.setenv("WORKSPACE_ROOT", str(_sandbox(tmp_path)))
    adapter = ScanAwareAdapter()

    async def normalizer(**kwargs: Any) -> int:
        return await events.record_events_for_scan(**kwargs)

    summary = asyncio.run(
        scheduler.scan_one_workspace(
            workspace_id="ws-alpha",
            project_id="proj-alpha",
            runner=FakeRunner(exit_code=2, stdout_tail=PLAN_TWO_RESOURCES),
            db=adapter,
            now=NOW,
            plan_capture=[],
            normalizer=normalizer,
        )
    )

    # The events cite the scan the ledger actually wrote - one id, two places.
    assert adapter.scans[0]["id"] == summary["scan_id"]
    assert len(adapter.inserted) == 2
    assert {params["scan_id"] for params in adapter.inserted} == {summary["scan_id"]}


def test_normalizer_crash_does_not_fail_the_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """Doctrine 2: a bookkeeping explosion must not bury a verified finding."""
    monkeypatch.setenv("WORKSPACE_ROOT", str(_sandbox(tmp_path)))

    def boom(**kwargs: Any) -> None:
        raise RuntimeError("normalizer exploded")

    summary = asyncio.run(
        scheduler.scan_one_workspace(
            workspace_id="ws-alpha",
            project_id=None,
            runner=FakeRunner(exit_code=2),
            db=FakeScanDb(),
            now=NOW,
            normalizer=boom,
        )
    )

    assert summary["classification"] == "drift_detected"
    assert summary["persisted"] is True


def test_normalizer_is_silent_for_in_sync_and_failed_probes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    monkeypatch.setenv("WORKSPACE_ROOT", str(_sandbox(tmp_path)))
    fired: List[int] = []

    async def normalizer(**kwargs: Any) -> int:
        fired.append(1)
        return 0

    for exit_code in (0, 1):
        asyncio.run(
            scheduler.scan_one_workspace(
                workspace_id="ws-alpha",
                project_id=None,
                runner=FakeRunner(exit_code=exit_code),
                db=FakeScanDb(),
                now=NOW,
                normalizer=normalizer,
            )
        )

    assert fired == []


def test_normalizer_is_skipped_when_the_ledger_row_did_not_land(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """Events pointing at a scan that was never written are worse than none."""
    monkeypatch.setenv("WORKSPACE_ROOT", str(_sandbox(tmp_path)))
    fired: List[int] = []

    async def normalizer(**kwargs: Any) -> int:
        fired.append(1)
        return 0

    class BrokenLedger:
        async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
            raise RuntimeError("ledger unreachable")

    summary = asyncio.run(
        scheduler.scan_one_workspace(
            workspace_id="ws-alpha",
            project_id=None,
            runner=FakeRunner(exit_code=2),
            db=BrokenLedger(),
            now=NOW,
            normalizer=normalizer,
        )
    )

    assert summary["persisted"] is False
    assert fired == []


def test_the_celery_task_supplies_both_hooks_and_the_normalizer_delegates(
    monkeypatch: pytest.MonkeyPatch,
):
    """The worker is the glue: probe -> ledger -> normalizer -> recorder.

    Proven without a broker or a database by swapping the three seams the task
    owns (runner, adapter, probe) and asserting what it PASSED. A dropped
    ``normalizer=`` here would ship a silently un-normalized drift lane - the
    exact defect F2.5 exists to close - while every other test stayed green.
    """
    import celery_worker

    seen: Dict[str, Any] = {}

    async def fake_probe(**kwargs: Any) -> Dict[str, Any]:
        seen.update(kwargs)
        return {"status": "completed", "classification": "drift_detected", "scan_id": "scan-x"}

    async def fake_recorder(**kwargs: Any) -> int:
        seen.setdefault("recorded", []).append(kwargs)
        return 3

    monkeypatch.setattr(scheduler, "scan_one_workspace", fake_probe)
    monkeypatch.setattr(events, "record_events_for_scan", fake_recorder)
    monkeypatch.setattr(celery_worker, "_get_drift_runner", lambda: object())
    monkeypatch.setattr(celery_worker, "_get_optional_adapter", lambda: None)

    summary = celery_worker.drift_scan_workspace({"workspace_id": "ws-alpha"})

    assert summary["classification"] == "drift_detected"
    assert isinstance(seen["plan_capture"], list) and seen["plan_capture"] == []
    assert callable(seen["normalizer"])

    produced = asyncio.run(
        seen["normalizer"](db=None, scan={"scan_id": "scan-x"}, plan_output="plan text")
    )
    assert produced == 3
    assert seen["recorded"] == [
        {"db": None, "scan": {"scan_id": "scan-x"}, "plan_output": "plan text"}
    ]


def test_the_worker_hook_is_defined_next_to_the_tasks_it_serves():
    """Named function, local import, delegating signature - all three matter."""
    import inspect

    import celery_worker

    source = inspect.getsource(celery_worker._persist_drift_events)

    assert "from services.drift.events import record_events_for_scan" in source
    assert "record_events_for_scan(**kwargs)" in source


def test_public_safe_name_alias_points_at_the_private_grammar():
    """One source of truth for the traversal defence (router + service)."""
    assert scheduler.SAFE_NAME_RE is scheduler._SAFE_NAME_RE
    assert events.SAFE_NAME_RE is scheduler.SAFE_NAME_RE


# ---------------------------------------------------------------------------
# Card P4.1: Layer A stays uncorrelated (migration 059 columns exist, NULL here)
# ---------------------------------------------------------------------------


def test_layer_a_events_carry_no_correlation():
    """P4.1 scope is Layer-B propagation only: every tofu-lane event must read
    ``component_id IS NULL`` / ``target_refs IS NULL`` - byte-identical legacy."""
    adapter = FakeEventAdapter()

    written = record(adapter, plan=PLAN_TWO_RESOURCES)

    assert written == 2
    for params in adapter.inserted:
        assert params["component_id"] is None
        assert params["target_refs"] is None


def test_layer_a_aggregate_event_also_carries_no_correlation():
    adapter = FakeEventAdapter()

    written = record(adapter, plan="gibberish ## not a plan")

    assert written == 1
    assert adapter.inserted[0]["component_id"] is None
    assert adapter.inserted[0]["target_refs"] is None
