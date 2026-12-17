# SPDX-License-Identifier: MPL-2.0
"""F2.4/F7.1 drift scheduler - pure maths, temp-filesystem enumeration, fake runner.

No docker, no network, no database: the scheduler is deliberately built out of
three separable halves and each is tested in isolation.

  * PURE MATHS (``stagger_window_seconds`` / ``calculate_stagger_delay``) -
    asserted numerically, because these numbers are what keeps a fleet from
    discovering its drift all at the same second;
  * ENUMERATION - a fake ADAPTER serving canned rows shaped exactly like the real
    SQL output (positional tuples, JSON columns as TEXT) over a ``tmp_path``
    sandbox tree, so the due/not-due arithmetic is checked against a filesystem
    an operator could inspect;
  * PROBING - a fake runner returning ``exit_code`` objects stands in for
    OpenTofu, and a fake db that RAISES proves a lost ledger row is survivable.

Every entry point is also tested for the property the Celery beat depends on:
it degrades instead of raising.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_drift_scheduler.py -q
"""

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services.drift import scheduler  # noqa: E402

NOW = datetime(2026, 3, 1, 12, 0, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeDriftAdapter:
    """Answers the scheduler's two SELECTs and nothing else.

    Rows are POSITIONAL tuples with JSON columns kept as TEXT - the shape a
    psycopg cursor really returns - so the row-mapping and JSON-tolerance code
    are exercised rather than bypassed. Unexpected SQL raises: a scheduler that
    grew a third query must not pass this suite by accident.
    """

    def __init__(
        self,
        *,
        schedules: Optional[List[tuple]] = None,
        ledger: Optional[List[tuple]] = None,
        fail_schedules: Optional[Exception] = None,
        fail_ledger: Optional[Exception] = None,
    ) -> None:
        self.schedules = schedules if schedules is not None else []
        self.ledger = ledger if ledger is not None else []
        self.fail_schedules = fail_schedules
        self.fail_ledger = fail_ledger
        self.queries: List[str] = []

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        statement = " ".join(sql.split())
        self.queries.append(statement)
        if statement.startswith("SELECT project_id, cadence_hours"):
            if self.fail_schedules is not None:
                raise self.fail_schedules
            return list(self.schedules)
        if statement.startswith("SELECT workspace_id, MAX(started_at)"):
            if self.fail_ledger is not None:
                raise self.fail_ledger
            return list(self.ledger)
        raise AssertionError(f"unexpected SQL: {statement}")


class FakeRunner:
    """Stand-in for :class:`~services.tofu_runner.TofuRunner`."""

    def __init__(self, exit_code: Any = 0, raises: Optional[Exception] = None) -> None:
        self.exit_code = exit_code
        self.raises = raises
        self.calls: List[tuple] = []

    async def run(self, session_id: str, command: str, **kwargs: Any) -> Any:
        self.calls.append((session_id, command))
        if self.raises is not None:
            raise self.raises
        return SimpleNamespace(exit_code=self.exit_code)


class FakeScanDb:
    """Captures the ledger INSERT; optionally explodes while doing so.

    T1 mission D-1: also answers the tenant-anchor lookup (``projects.org_id``)
    via ``execute_query`` - kept OUT of ``inserts`` so the ledger assertions
    stay about the ledger row, and pinned here so a scheduler that sprouted
    another write fails loudly instead of passing vacuously.
    """

    def __init__(
        self, fail: Optional[Exception] = None, *, org_for_project: Optional[str] = "org-alpha"
    ) -> None:
        self.fail = fail
        self.inserts: List[Dict[str, Any]] = []
        #: project_id -> org_id emulation of ``projects.org_id`` (migration 041).
        self.org_for_project = org_for_project
        self.org_lookups: List[Dict[str, Any]] = []

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        statement = " ".join(sql.split())
        self.org_lookups.append({"sql": statement, "params": dict(params or {})})
        if statement.startswith("SELECT org_id FROM projects"):
            org = self.org_for_project
            return [] if org is None else [(org,)]
        raise AssertionError(f"unexpected SQL: {statement}")

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        statement = " ".join(sql.split())
        self.inserts.append({"sql": statement, "params": dict(params or {})})
        if self.fail is not None:
            raise self.fail
        return []


# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------


def _touch_workspace(root: Path, name: str, *, terraform: bool = True, project_id: Any = None) -> Path:
    """Create one sandbox directory, optionally claiming a project."""
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    if terraform:
        (directory / "main.tf").write_text('# probe target\n', encoding="utf-8")
    else:
        (directory / "notes.md").write_text("no infrastructure here\n", encoding="utf-8")
    if project_id is not None:
        (directory / "iacgenie.json").write_text(json.dumps({"project_id": project_id}), encoding="utf-8")
    return directory


def _schedule_row(
    project_id: str,
    *,
    cadence_hours: int = 24,
    jitter_minutes: int = 0,
    layers: Any = '{"layer_a": true, "layer_b": false, "cm": false}',
    enabled: bool = True,
) -> tuple:
    return (project_id, cadence_hours, jitter_minutes, layers, enabled)


@pytest.fixture()
def sandbox_tree(tmp_path: Path) -> Path:
    """A workspace root covering every branch the enumerator must respect."""
    root = tmp_path / "sandboxes"
    root.mkdir()
    _touch_workspace(root, "alpha-1", project_id="proj-alpha")   # scheduled, stale
    _touch_workspace(root, "beta-2")                             # unmapped, recently scanned
    _touch_workspace(root, "gamma-3", project_id="proj-off")     # schedule DISABLED
    _touch_workspace(root, "delta-4", project_id="proj-no-layer")  # Layer A OFF
    _touch_workspace(root, "epsilon-5", terraform=False)         # no *.tf => not a sandbox
    _touch_workspace(root, "theta-7", project_id="proj-theta")   # never scanned
    _touch_workspace(root, "zeta-6", project_id="proj-zeta")     # scheduled, stale
    _touch_workspace(root, "-bad-name")                          # fails the name grammar
    _touch_workspace(root, ".hidden-dir")                        # ditto
    (root / "plain-file.txt").write_text("not a directory\n", encoding="utf-8")
    return root


def _full_adapter() -> FakeDriftAdapter:
    return FakeDriftAdapter(
        schedules=[
            _schedule_row("proj-alpha", cadence_hours=1, jitter_minutes=0),
            _schedule_row("proj-off", cadence_hours=1, jitter_minutes=0, enabled=False),
            _schedule_row(
                "proj-no-layer",
                cadence_hours=1,
                jitter_minutes=0,
                layers='{"layer_a": false, "layer_b": true, "cm": false}',
            ),
            # JSON column already decoded by the driver - both shapes must work.
            _schedule_row("proj-theta", cadence_hours=24, jitter_minutes=0, layers={"layer_a": True}),
            _schedule_row("proj-zeta", cadence_hours=24, jitter_minutes=0),
        ],
        ledger=[
            ("alpha-1", NOW - timedelta(hours=2)),
            ("beta-2", NOW - timedelta(hours=1)),
            ("zeta-6", NOW - timedelta(hours=25)),
        ],
    )


# ---------------------------------------------------------------------------
# Pure: stagger window
# ---------------------------------------------------------------------------


def test_empty_interval_list_has_no_spread():
    assert scheduler.stagger_window_seconds([]) == 0.0


def test_daily_cadence_is_clamped_down_to_the_ceiling():
    """24h of spread would outlive the sweep period; the clamp wins."""
    assert scheduler.stagger_window_seconds([24.0]) == scheduler.MAX_STAGGER_WINDOW_SECONDS
    assert scheduler.MAX_STAGGER_WINDOW_SECONDS == 1800.0


def test_fast_cadence_is_clamped_up_to_the_floor():
    """Half an hour is already the ceiling; a five-minute cadence hits the floor."""
    assert scheduler.stagger_window_seconds([0.5]) == scheduler.MAX_STAGGER_WINDOW_SECONDS
    assert scheduler.stagger_window_seconds([0.01]) == scheduler.MIN_STAGGER_WINDOW_SECONDS
    assert scheduler.MIN_STAGGER_WINDOW_SECONDS == 60.0


def test_window_tracks_the_shORTEST_positive_cadence():
    assert scheduler.stagger_window_seconds([168.0, 0.25, 24.0]) == 900.0  # 0.25h = 15min


def test_non_positive_and_nonsense_intervals_are_ignored():
    """A malformed schedule row must not collapse the whole sweep onto t=0."""
    assert scheduler.stagger_window_seconds([0.0, -5.0]) == 0.0
    assert scheduler.stagger_window_seconds(["banana", None]) == 0.0
    assert scheduler.stagger_window_seconds([float("nan"), float("inf")]) == 0.0
    assert scheduler.stagger_window_seconds([0.0, 0.25]) == 900.0


def test_declared_constants_match_the_contract():
    assert scheduler.DEFAULT_CADENCE_HOURS == 24.0
    assert scheduler.DEFAULT_JITTER_MINUTES == 30
    assert scheduler.DEFAULT_WORKSPACE_ROOT == "/workspace/sandboxes"


# ---------------------------------------------------------------------------
# Pure: stagger delay
# ---------------------------------------------------------------------------


def test_delays_are_monotonic_and_bound_by_the_window():
    delays = [
        scheduler.calculate_stagger_delay("", index=i, count=5, window_seconds=600.0)
        for i in range(5)
    ]

    assert delays == [0.0, 120.0, 240.0, 360.0, 480.0]
    assert delays == sorted(delays)
    assert max(delays) < 600.0


def test_first_scan_starts_immediately_and_negative_indices_never_go_backwards():
    assert scheduler.calculate_stagger_delay("", index=0, count=10, window_seconds=900.0) == 0.0
    assert scheduler.calculate_stagger_delay("", index=-3, count=10, window_seconds=900.0) == 0.0


def test_single_member_batch_divides_by_one_not_zero():
    assert scheduler.calculate_stagger_delay("", index=0, count=0, window_seconds=300.0) == 0.0
    assert scheduler.calculate_stagger_delay("", index=1, count=0, window_seconds=300.0) == 300.0


def test_next_scan_after_is_accepted_but_does_not_move_the_delay():
    """Forward-compatible parameter: today it is documentation, not behaviour."""
    far_future = (NOW + timedelta(days=7)).isoformat()
    assert scheduler.calculate_stagger_delay(
        far_future, index=2, count=4, window_seconds=800.0
    ) == scheduler.calculate_stagger_delay("", index=2, count=4, window_seconds=800.0)


def test_bad_window_inputs_yield_no_delay():
    assert scheduler.calculate_stagger_delay("", index=3, count=4, window_seconds=float("nan")) == 0.0
    assert scheduler.calculate_stagger_delay("", index=3, count=4, window_seconds=-100.0) == 0.0


# ---------------------------------------------------------------------------
# Enumeration
# ---------------------------------------------------------------------------


def test_no_adapter_means_nothing_is_scheduled():
    assert scheduler.enumerate_due_workspaces(None, NOW) == []


def test_missing_workspace_root_is_survivable(tmp_path: Path):
    adapter = FakeDriftAdapter()

    assert scheduler.enumerate_due_workspaces(adapter, NOW, str(tmp_path / "nowhere")) == []


def test_enumeration_splits_due_from_recently_scanned(sandbox_tree: Path):
    due = scheduler.enumerate_due_workspaces(_full_adapter(), NOW, str(sandbox_tree))

    assert [entry["workspace_id"] for entry in due] == ["alpha-1", "theta-7", "zeta-6"]
    by_id = {entry["workspace_id"]: entry for entry in due}

    # Scheduled project: 1h cadence, zero jitter, scanned 2h ago => overdue.
    assert by_id["alpha-1"]["project_id"] == "proj-alpha"
    assert by_id["alpha-1"]["interval_hours"] == 1.0
    assert by_id["alpha-1"]["next_scan_after"] == (NOW - timedelta(hours=1)).isoformat()

    # Never scanned => due at once, and there is no deadline to quote.
    assert by_id["theta-7"]["project_id"] == "proj-theta"
    assert by_id["theta-7"]["interval_hours"] == 24.0
    assert by_id["theta-7"]["next_scan_after"] == ""

    # Unmapped project falls back to the DEFAULT cadence and is NOT due after 1h.
    assert "beta-2" not in by_id
    # Disabled schedule and Layer-A-off schedule are invisible to the sweep.
    assert "gamma-3" not in by_id
    assert "delta-4" not in by_id
    # Directories without *.tf, and names failing the grammar, are never sandboxes.
    assert "epsilon-5" not in by_id
    assert "-bad-name" not in by_id
    assert ".hidden-dir" not in by_id


def test_every_entry_carries_exactly_the_contract_keys(sandbox_tree: Path):
    for entry in scheduler.enumerate_due_workspaces(_full_adapter(), NOW, str(sandbox_tree)):
        assert set(entry) == {"workspace_id", "project_id", "interval_hours", "next_scan_after"}
        assert isinstance(entry["interval_hours"], float)
        assert isinstance(entry["next_scan_after"], str)


def test_unparsable_layers_cell_assumes_the_default_posture(sandbox_tree: Path):
    """Corrupt JSON must not blind the sweep - Layer A is the default anyway."""
    adapter = FakeDriftAdapter(
        schedules=[_schedule_row("proj-alpha", cadence_hours=1, layers="{not json")],
        ledger=[],
    )

    due = scheduler.enumerate_due_workspaces(adapter, NOW, str(sandbox_tree))

    assert "alpha-1" in {entry["workspace_id"] for entry in due}


def test_unreadable_schedule_table_silences_the_sweep(sandbox_tree: Path):
    """Opt-out information we cannot read means we must not guess and scan."""
    adapter = FakeDriftAdapter(fail_schedules=RuntimeError('relation "monitoring_schedules" does not exist'))

    assert scheduler.enumerate_due_workspaces(adapter, NOW, str(sandbox_tree)) == []


def test_lost_ledger_rescans_everything_rather_than_nothing(sandbox_tree: Path):
    """History is a nicety; a missing history table must not stop monitoring."""
    adapter = FakeDriftAdapter(
        schedules=[_schedule_row("proj-beta", cadence_hours=24)],
        fail_ledger=RuntimeError('relation "drift_scans" does not exist'),
    )

    due = scheduler.enumerate_due_workspaces(adapter, NOW, str(sandbox_tree))

    assert "beta-2" in {entry["workspace_id"] for entry in due}
    assert all(entry["next_scan_after"] == "" for entry in due)


def test_naive_ledger_timestamps_are_read_as_utc(tmp_path: Path):
    """Containers are UTC, laptops are not; a naive stamp must not shift a schedule."""
    root = tmp_path / "sandboxes"
    _touch_workspace(root, "alpha-1", project_id="proj-alpha")
    naive_last = (NOW - timedelta(hours=2)).replace(tzinfo=None)
    adapter = FakeDriftAdapter(
        schedules=[_schedule_row("proj-alpha", cadence_hours=1)],
        ledger=[("alpha-1", naive_last)],
    )

    due = scheduler.enumerate_due_workspaces(adapter, NOW, str(root))

    assert due == [
        {
            "workspace_id": "alpha-1",
            "project_id": "proj-alpha",
            "interval_hours": 1.0,
            "next_scan_after": (NOW - timedelta(hours=1)).isoformat(),
        }
    ]


def test_workspace_root_falls_back_to_the_environment(monkeypatch: pytest.MonkeyPatch, sandbox_tree: Path):
    monkeypatch.setenv("WORKSPACE_ROOT", str(sandbox_tree))

    due = scheduler.enumerate_due_workspaces(_full_adapter(), NOW)

    assert "alpha-1" in {entry["workspace_id"] for entry in due}


def test_jitter_is_deterministic_per_workspace():
    first = scheduler._deterministic_jitter_minutes("alpha-1", 30)
    assert first == scheduler._deterministic_jitter_minutes("alpha-1", 30)
    assert 0 <= first <= 30
    assert scheduler._deterministic_jitter_minutes("alpha-1", 0) == 0


def test_jitter_can_defer_a_boundary_scan(sandbox_tree: Path):
    """Exactly-at-cadence is NOT due once the workspace's own jitter is added."""
    jitter = scheduler._deterministic_jitter_minutes("beta-2", scheduler.DEFAULT_JITTER_MINUTES)
    adapter = FakeDriftAdapter(
        schedules=[],
        ledger=[("beta-2", NOW - timedelta(hours=int(scheduler.DEFAULT_CADENCE_HOURS)))],
    )

    due = scheduler.enumerate_due_workspaces(adapter, NOW, str(sandbox_tree))

    assert "beta-2" not in {entry["workspace_id"] for entry in due}
    assert jitter >= 0


def test_garbage_manifest_does_not_hide_a_workspace(tmp_path: Path):
    root = tmp_path / "sandboxes"
    _touch_workspace(root, "broken-1")
    (root / "broken-1" / "iacgenie.json").write_text("{oops", encoding="utf-8")

    due = scheduler.enumerate_due_workspaces(FakeDriftAdapter(), NOW, str(root))

    assert due == [{"workspace_id": "broken-1", "project_id": "", "interval_hours": 24.0, "next_scan_after": ""}]


# ---------------------------------------------------------------------------
# One probe
# ---------------------------------------------------------------------------


#: Sentinel so a test can pass ``db=None`` explicitly without hitting the default.
_USE_DEFAULT_DB = object()


def _probe(
    workspace_id: str,
    *,
    exit_code: Any = 0,
    db: Any = _USE_DEFAULT_DB,
    normalizer: Any = None,
):
    # ``normalizer`` is threaded through (kanban T10): the dispatch-coupling
    # cases below drive the scan->notify gate, which only opens when a
    # normalizer produced rows. Default None keeps every pre-existing probe
    # byte-identical (no notifier path was ever wired for them).
    return asyncio.run(
        scheduler.scan_one_workspace(
            workspace_id=workspace_id,
            project_id="proj-alpha",
            runner=FakeRunner(exit_code=exit_code),
            db=FakeScanDb() if db is _USE_DEFAULT_DB else db,
            now=NOW,
            normalizer=normalizer,
        )
    )


def test_exit_zero_is_in_sync(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    _touch_workspace(tmp_path, "alpha-1")
    db = FakeScanDb()

    summary = _probe("alpha-1", exit_code=0, db=db)

    assert summary["status"] == "completed"
    assert summary["classification"] == "in_sync"
    assert summary["exit_code"] == 0
    assert summary["persisted"] is True
    assert summary["project_id"] == "proj-alpha"
    assert summary["started_at"] == NOW.isoformat()
    assert summary["finished_at"]

    insert = db.inserts[0]["params"]
    assert db.inserts[0]["sql"].startswith("INSERT INTO drift_scans")
    assert insert["layer"] == "a"
    assert insert["tool"] == "tofu"
    assert insert["status"] == "completed"
    assert insert["classification"] == "in_sync"
    assert len(insert["id"]) == 32


def test_the_scan_row_is_stamped_with_the_projects_org(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """T1 mission D-1: the worker resolves the tenant anchor from ``projects``
    (never from the caller) and stamps it onto the ledger row + summary."""
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    _touch_workspace(tmp_path, "alpha-1")
    db = FakeScanDb(org_for_project="org-alpha")

    summary = _probe("alpha-1", exit_code=2, db=db)

    assert summary["org_id"] == "org-alpha"
    assert db.inserts[0]["sql"].startswith("INSERT INTO drift_scans")
    assert db.inserts[0]["params"]["org_id"] == "org-alpha"
    assert any(
        lookup["sql"].startswith("SELECT org_id FROM projects") for lookup in db.org_lookups
    ), "the anchor came from the projects table, not the payload"


def test_unresolvable_project_still_persists_an_unattributed_row(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """Fail-open on the WRITE side is deliberate: losing a ledger row is worse
    than an unattributed one (reads hide it)."""
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    _touch_workspace(tmp_path, "alpha-1")
    db = FakeScanDb(org_for_project=None)

    summary = _probe("alpha-1", exit_code=2, db=db)

    assert summary["status"] == "completed"
    assert summary["persisted"] is True
    assert summary["org_id"] is None
    assert db.inserts[0]["params"]["org_id"] is None


def test_exit_two_is_drift_not_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """``-detailed-exitcode`` uses 2 for "changes present" - a FINDING, not an error."""
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    _touch_workspace(tmp_path, "alpha-1")

    summary = _probe("alpha-1", exit_code=2)

    assert summary["status"] == "completed"
    assert summary["classification"] == "drift_detected"
    assert summary["exit_code"] == 2


@pytest.mark.parametrize("exit_code", [1, -1, 3])
def test_other_exit_codes_are_failed_probes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, exit_code: int):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    _touch_workspace(tmp_path, "alpha-1")

    summary = _probe("alpha-1", exit_code=exit_code)

    assert summary["status"] == "completed"
    assert summary["classification"] == "failed"
    assert summary["exit_code"] == exit_code


def test_lost_ledger_row_keeps_the_verdict(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Bookkeeping failure must not discard the observation it was recording."""
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    _touch_workspace(tmp_path, "alpha-1")

    summary = _probe("alpha-1", exit_code=2, db=FakeScanDb(RuntimeError("deadlock detected")))

    assert summary["status"] == "completed"
    assert summary["classification"] == "drift_detected"
    assert summary["persisted"] is False


def test_missing_database_only_costs_persistence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    _touch_workspace(tmp_path, "alpha-1")

    summary = _probe("alpha-1", db=None)

    assert summary["status"] == "completed"
    assert summary["persisted"] is False


def test_crashing_runner_is_a_contained_failure(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    _touch_workspace(tmp_path, "alpha-1")

    summary = asyncio.run(
        scheduler.scan_one_workspace(
            workspace_id="alpha-1",
            project_id="",
            runner=FakeRunner(raises=FileNotFoundError("tofu binary not found")),
            db=FakeScanDb(),
            now=NOW,
        )
    )

    assert summary["status"] == "failed"
    assert "tofu binary not found" in summary["error"]
    assert summary["persisted"] is False


@pytest.mark.parametrize(
    "workspace_id", ["../../etc", "", "has space", "; rm -rf /", "../evil", ".", "a/b"]
)
def test_unsafe_workspace_ids_are_refused_before_any_io(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, workspace_id: str
):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    db = FakeScanDb()

    summary = _probe(workspace_id, db=db)

    assert summary["status"] == "invalid"
    assert summary["error"] == "unsafe workspace_id"
    assert summary["persisted"] is False
    assert db.inserts == []


def test_missing_directory_is_reported_not_raised(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))

    summary = _probe("ghost-9")

    assert summary["status"] == "missing_workspace"
    assert summary["persisted"] is False


def test_symlink_escape_is_refused(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """A sandbox that points elsewhere is not this platform's sandbox."""
    root = tmp_path / "sandboxes"
    outside = tmp_path / "outside"
    _touch_workspace(outside, "real")
    root.mkdir(parents=True, exist_ok=True)
    try:
        (root / "linked").symlink_to(outside / "real")
    except OSError:  # pragma: no cover - platforms without symlinks
        pytest.skip("symlinks unavailable")
    monkeypatch.setenv("WORKSPACE_ROOT", str(root))

    summary = _probe("linked")

    assert summary["status"] == "missing_workspace"


def test_probe_passes_the_refresh_only_command_to_the_runner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """The contract with the runner: one command name, one session id."""
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    _touch_workspace(tmp_path, "alpha-1")
    runner = FakeRunner(exit_code=0)

    asyncio.run(
        scheduler.scan_one_workspace(
            workspace_id="alpha-1",
            project_id="proj-alpha",
            runner=runner,
            db=FakeScanDb(),
            now=NOW,
        )
    )

    assert runner.calls == [("alpha-1", "drift_plan")]


def test_statement_shapes_reference_the_migration_tables():
    """Guard against a rename drifting away from migration 020."""
    assert "FROM monitoring_schedules" in scheduler._LIST_SCHEDULES_SQL
    assert "FROM drift_scans" in scheduler._LAST_SCANS_SQL
    assert "INTO drift_scans" in scheduler._INSERT_SCAN_SQL


# ---------------------------------------------------------------------------
# Ten-minute floor regression (kanban T3 / migration 052): the scheduler was
# already float-safe; these fences keep it that way while the DB CHECK moved.
# ---------------------------------------------------------------------------


def test_ten_minute_cadence_sets_a_600_second_stagger_window():
    """1/6 h = 600 s sits inside the 60..1800 clamp: no clamping, exact value."""
    assert scheduler.stagger_window_seconds([1 / 6, 24.0]) == 600.0


def test_fractional_cadence_makes_a_workspace_due_after_ten_minutes_plus_jitter(
    tmp_path: Path,
):
    """A 1/6 h schedule turns due exactly at last + 10 min (zero-jitter row)."""
    root = tmp_path / "sandboxes"
    root.mkdir()
    _touch_workspace(root, "fast-1", project_id="proj-fast")
    adapter = FakeDriftAdapter(
        schedules=[_schedule_row("proj-fast", cadence_hours=1 / 6, jitter_minutes=0)],
        ledger=[("fast-1", NOW - timedelta(minutes=11))],
    )

    due = scheduler.enumerate_due_workspaces(adapter, NOW, str(root))

    assert [entry["workspace_id"] for entry in due] == ["fast-1"]
    assert due[0]["interval_hours"] == pytest.approx(1 / 6)
    # The deadline quoted back is last + 10 minutes, to the second.
    assert due[0]["next_scan_after"] == (NOW - timedelta(minutes=1)).isoformat()


def test_fractional_cadence_does_not_turn_due_before_ten_minutes(tmp_path: Path):
    """The mirror fence: 9 minutes old is NOT due on a 10-minute cadence."""
    root = tmp_path / "sandboxes"
    root.mkdir()
    _touch_workspace(root, "fast-1", project_id="proj-fast")
    adapter = FakeDriftAdapter(
        schedules=[_schedule_row("proj-fast", cadence_hours=1 / 6, jitter_minutes=0)],
        ledger=[("fast-1", NOW - timedelta(minutes=9))],
    )

    assert scheduler.enumerate_due_workspaces(adapter, NOW, str(root)) == []


def test_jitter_widens_the_effective_interval_for_fast_cadences(tmp_path: Path):
    """Jitter ADDS to the cadence (scheduler adds minutes on top of hours), so a
    10-minute cadence with 5 minutes of jitter is not due until 15 minutes in.
    Documented risk #1 of kanban T3, pinned here so the arithmetic cannot drift.
    """
    root = tmp_path / "sandboxes"
    root.mkdir()
    _touch_workspace(root, "fast-1", project_id="proj-fast")
    # The per-workspace jitter offset is hash-derived (stable across restarts),
    # so the test DERIVES it instead of assuming the cap.
    jitter = scheduler._deterministic_jitter_minutes("fast-1", 5)
    effective = timedelta(minutes=10) + timedelta(minutes=jitter)
    adapter = FakeDriftAdapter(
        schedules=[_schedule_row("proj-fast", cadence_hours=1 / 6, jitter_minutes=5)],
        ledger=[("fast-1", NOW - effective + timedelta(seconds=1))],
    )

    # One second short of last + cadence + jitter => still waiting.
    assert scheduler.enumerate_due_workspaces(adapter, NOW, str(root)) == []
    adapter.ledger = [("fast-1", NOW - effective - timedelta(seconds=1))]
    assert [
        e["workspace_id"] for e in scheduler.enumerate_due_workspaces(adapter, NOW, str(root))
    ] == ["fast-1"]


# ---------------------------------------------------------------------------
# Dispatch coupling: scan -> events -> notifier (kanban T10, mission item 5a)
# ---------------------------------------------------------------------------

# The scheduler imports the notifier functions LOCALLY at call time
# (``scheduler.py`` inside the ``if produced:`` block), so module-attribute
# patching on ``services.drift.notifier`` is what the probe actually calls.
# With both patched, no unexpected-SQL assertions can fire from the notifier.


def _wire_notifier(
    monkeypatch: pytest.MonkeyPatch,
    *,
    dispatched: Optional[List[Dict[str, Any]]] = None,
    events: Optional[List[Dict[str, Any]]] = None,
    dispatch_raises: Optional[Exception] = None,
) -> List[Dict[str, Any]]:
    """Patch the notifier pair with recorders; return the fetch-call log."""
    from services.drift import notifier as drift_notifier

    fetched: List[Any] = []
    sentinel = events if events is not None else [{"id": "evt-a"}, {"id": "evt-b"}]

    async def fake_dispatch(db: Any, **kwargs: Any) -> Dict[str, Any]:
        if dispatched is not None:
            dispatched.append(kwargs)
        if dispatch_raises is not None:
            raise dispatch_raises
        return {"dispatched": True, "reason": None}

    async def fake_fetch(db: Any, scan_id: Any) -> List[Dict[str, Any]]:
        fetched.append(scan_id)
        return list(sentinel)

    monkeypatch.setattr(drift_notifier, "dispatch_drift_alerts", fake_dispatch)
    monkeypatch.setattr(drift_notifier, "fetch_events_for_scan", fake_fetch)
    return fetched


def test_exit_two_persisted_with_events_dispatches_the_notifier(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """The gate's happy path: drift + persisted ledger + produced rows -> alarm."""
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    _touch_workspace(tmp_path, "alpha-1")
    calls: List[Dict[str, Any]] = []
    fetched = _wire_notifier(monkeypatch, dispatched=calls)

    summary = _probe(
        "alpha-1", exit_code=2, normalizer=lambda **kwargs: 2
    )

    assert summary["classification"] == "drift_detected"
    assert len(calls) == 1, "the notifier fires exactly once per producing scan"
    assert calls[0]["workspace_id"] == "alpha-1"
    assert calls[0]["project_id"] == "proj-alpha"
    assert calls[0]["events"] == [{"id": "evt-a"}, {"id": "evt-b"}], (
        "events come from fetch_events_for_scan, not from the normalizer's int"
    )
    assert fetched, "fetch ran before dispatch"


def test_omitted_normalizer_never_alerts_even_on_drift(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """No recorder wired => nothing to talk about => no alarm (refresh-only probes)."""
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    _touch_workspace(tmp_path, "alpha-1")
    calls: List[Dict[str, Any]] = []
    _wire_notifier(monkeypatch, dispatched=calls)

    summary = _probe("alpha-1", exit_code=2)  # normalizer defaults to None

    assert summary["classification"] == "drift_detected"
    assert calls == []


def test_failed_persistence_never_alerts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """Events pointing at a scan that did not land are worse than no events."""
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    _touch_workspace(tmp_path, "alpha-1")
    calls: List[Dict[str, Any]] = []
    _wire_notifier(monkeypatch, dispatched=calls)

    summary = _probe(
        "alpha-1",
        exit_code=2,
        db=FakeScanDb(fail=RuntimeError("boom")),
        normalizer=lambda **kwargs: 2,
    )

    assert summary["persisted"] is False
    assert calls == [], "an untraceable alarm must never leave the building"


def test_in_sync_scan_never_alerts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Exit 0 is the healthy path: no verdict to announce."""
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    _touch_workspace(tmp_path, "alpha-1")
    calls: List[Dict[str, Any]] = []
    _wire_notifier(monkeypatch, dispatched=calls)

    summary = _probe(
        "alpha-1", exit_code=0, normalizer=lambda **kwargs: 2
    )

    assert summary["classification"] == "in_sync"
    assert calls == []


def test_zero_produced_events_never_alerts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """The normalizer wrote nothing => there are no events to narrate."""
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    _touch_workspace(tmp_path, "alpha-1")
    calls: List[Dict[str, Any]] = []
    _wire_notifier(monkeypatch, dispatched=calls)

    summary = _probe(
        "alpha-1", exit_code=2, normalizer=lambda **kwargs: 0
    )

    assert summary["classification"] == "drift_detected"
    assert calls == [], "produced==0 is falsy: the gate stays shut"


def test_a_raising_notifier_cannot_fail_the_probe(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """Containment guard (scheduler.py): the verdict outranks its alarm."""
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    _touch_workspace(tmp_path, "alpha-1")
    _wire_notifier(monkeypatch, dispatch_raises=RuntimeError("smtp down"))

    summary = _probe(
        "alpha-1", exit_code=2, normalizer=lambda **kwargs: 2
    )

    assert summary["status"] == "completed"
    assert summary["classification"] == "drift_detected"


def test_row_mapper_reads_sqlalchemy_row_shape():
    """T14 (kanban t_c9685858): hardening — the widened gate maps Rows by name."""
    from _row_shape_fakes import _Row

    read_row = scheduler._row_mapper(("project_id", "cadence_hours", "enabled"))
    record = read_row(_Row({"project_id": "proj-1", "cadence_hours": 6, "enabled": True}))
    assert record == {"project_id": "proj-1", "cadence_hours": 6, "enabled": True}
