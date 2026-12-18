# SPDX-License-Identifier: MPL-2.0
"""The reusable CM verify trigger - kanban t_54fb6ffc.

``services.cm_drift.run_cm_verify_for_project`` is the ONE entry point that
turns "verify this project" into a queued ``cm_runs`` row plus a Celery
dispatch. Two callers share it: the drift scheduler's Layer B lane and any
manual/ops trigger. This suite pins its contract with doubles only - no
database, no broker, no docker:

  * HAPPY PATH - first enabled binding found => audit-first INSERT (kind
    'verify', mechanism NULL, ``created_by`` stamp), dispatch, best-effort
    task-id bookkeeping, ``{'status': 'queued', ...}``.
  * NO BINDING => ``{'status': 'skipped', 'reason': 'no_binding'}`` and NOT
    one write: a verify run cannot exist without a binding row.
  * TOOL GATE => ``cm_tool`` NULL/'none'/''/unknown => skipped
    (``no_cm_tool``); a caller-supplied ``cm_tool`` skips the projects
    round-trip entirely (the scheduler's eligibility query already ran it).
  * BROKER OUTAGE => the queued row STANDS (audit-first ordering) and the
    outcome degrades to ``dispatch_failed`` - never an exception, never a
    silent loss.
  * CLI-AVAILABILITY IS NOT THE TRIGGER'S BUSINESS: a project whose tool's
    binary is missing from the runner image still enqueues happily; the
    FAILED-with-``cli_unavailable:*`` row is produced at RUNTIME by
    ``execute_cm_run``'s pre-flight (covered in test_cm_api.py /
    test_cm_runner.py - reused, not reinvented).
  * NORMALIZATION WIRING: a COMPLETED verify run - including one stamped
    ``created_by='drift-scheduler'`` by the shared trigger - is handed to
    ``services.drift.cm_events.normalize_completed_verify_run`` through
    ``execute_cm_run``'s existing hook, so verdicts always land in
    ``drift_events``. Proven here with a monkeypatched spy.
  * SCHEDULER DELEGATION: ``schedule_layer_b_scans`` hands due projects to
    the shared entry point (stamping ``drift-scheduler``, passing the
    eligibility query's ``cm_tool`` through) instead of carrying its own
    copy of the enqueue logic.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_cm_drift_trigger.py -q
"""

import asyncio
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services import cm_drift  # noqa: E402
from services.drift import scheduler  # noqa: E402


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeTriggerAdapter:
    """Routes the trigger's statements and records every write.

    Rows are POSITIONAL tuples (what a psycopg cursor really returns) so the
    row-mapping code is exercised rather than bypassed. Unexpected SQL raises:
    a trigger that grew another query must not pass this suite by accident.
    """

    def __init__(
        self,
        *,
        cm_tool: Any = "ansible",
        project_row_missing: bool = False,
        bindings: Optional[List[tuple]] = None,
        insert_error: Optional[Exception] = None,
    ) -> None:
        # What "SELECT cm_tool FROM projects ..." answers. A MISSING project
        # row (project_row_missing) answers with zero rows - absence is
        # information, never an exception.
        self.cm_tool = cm_tool
        self.project_row_missing = project_row_missing
        # Rows for "SELECT id FROM cm_bindings ..."; absent => no binding.
        self.bindings = bindings if bindings is not None else [("bind-1",)]
        self.insert_error = insert_error
        self.queries: List[str] = []
        self.writes: List[Dict[str, Any]] = []

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        self.queries.append(statement)
        if statement.startswith("SELECT cm_tool FROM projects"):
            if self.project_row_missing:
                return []
            return [(self.cm_tool,)]
        if statement.startswith("SELECT id FROM cm_bindings"):
            return list(self.bindings)
        if statement.startswith("INSERT INTO cm_runs"):
            if self.insert_error is not None:
                raise self.insert_error
            self.writes.append({"sql": statement, "params": dict(params)})
            return []
        if statement.startswith("UPDATE cm_runs"):
            self.writes.append({"sql": statement, "params": dict(params)})
            return []
        raise AssertionError(f"unexpected SQL reached the fake adapter: {statement}")


class RecordingDispatch:
    """Stands in for the Celery seam; optionally blows up like a dead broker."""

    def __init__(self, *, fail: Optional[Exception] = None) -> None:
        self.seen: List[str] = []
        self.fail = fail

    def __call__(self, run_id: str) -> str:
        self.seen.append(run_id)
        if self.fail is not None:
            raise self.fail
        return f"celery-task-{run_id}"


def _trigger(adapter: Any, dispatch: Any, **kwargs: Any) -> Dict[str, Any]:
    return asyncio.run(
        cm_drift.run_cm_verify_for_project(
            kwargs.pop("project_id", "proj-a"),
            adapter=adapter,
            dispatch=dispatch,
            **kwargs,
        )
    )


# ---------------------------------------------------------------------------
# 1. Happy path
# ---------------------------------------------------------------------------


def test_happy_path_enqueues_an_ordinary_verify_run():
    """Binding found => audit-first INSERT, dispatch, task-id bookkeeping."""
    adapter = FakeTriggerAdapter(bindings=[("bind-1",)])
    dispatch = RecordingDispatch()

    outcome = _trigger(adapter, dispatch)

    assert outcome["status"] == "queued"
    assert outcome["project_id"] == "proj-a"
    assert outcome["binding_id"] == "bind-1"
    assert outcome["celery_task_id"] == f"celery-task-{outcome['run_id']}"
    assert dispatch.seen == [outcome["run_id"]]
    # Audit row FIRST, ordinary verify vocabulary, NULL mechanism, and the
    # caller's provenance stamp (default for a bare trigger).
    inserts = [w for w in adapter.writes if w["sql"].startswith("INSERT INTO cm_runs")]
    assert len(inserts) == 1
    assert "'verify'" in inserts[0]["sql"]
    assert "NULL" in inserts[0]["sql"]  # mechanism stays NULL
    params = inserts[0]["params"]
    assert params["project_id"] == "proj-a"
    assert params["binding_id"] == "bind-1"
    assert params["created_by"] == cm_drift.DEFAULT_CREATED_BY
    # Best-effort task-id bookkeeping FOLLOWED the dispatch.
    updates = [w for w in adapter.writes if w["sql"].startswith("UPDATE cm_runs")]
    assert len(updates) == 1
    assert updates[0]["params"]["celery_task_id"] == f"celery-task-{outcome['run_id']}"
    assert updates[0]["params"]["run_id"] == outcome["run_id"]


def test_created_by_stamp_is_attributable():
    """Callers that know their actor pass it; the row says WHO asked."""
    adapter = FakeTriggerAdapter()
    outcome = _trigger(adapter, RecordingDispatch(), created_by="ops-console")

    inserts = [w for w in adapter.writes if w["sql"].startswith("INSERT INTO cm_runs")]
    assert inserts[0]["params"]["created_by"] == "ops-console"
    assert outcome["status"] == "queued"


def test_supplied_cm_tool_skips_the_projects_lookup():
    """The scheduler's eligibility query already vouched for the tool."""
    adapter = FakeTriggerAdapter(cm_tool="puppet")
    outcome = _trigger(adapter, RecordingDispatch(), cm_tool="  Ansible ")

    assert outcome["status"] == "queued"
    # No projects round-trip: the supplied tool won, case/space tolerated.
    assert not any("FROM projects" in q for q in adapter.queries)
    assert any("FROM cm_bindings" in q for q in adapter.queries)


def test_run_ids_are_unique_per_trigger():
    adapter = FakeTriggerAdapter()
    dispatch = RecordingDispatch()
    first = _trigger(adapter, dispatch)
    second = _trigger(adapter, dispatch)

    assert first["run_id"] != second["run_id"]
    assert len(dispatch.seen) == 2


# ---------------------------------------------------------------------------
# 2. Edge cases the card spec demands
# ---------------------------------------------------------------------------


def test_no_binding_skips_without_writing_anything():
    """cm_runs.binding_id is NOT NULL => no binding means no run, full stop."""
    adapter = FakeTriggerAdapter(bindings=[])
    dispatch = RecordingDispatch()

    outcome = _trigger(adapter, dispatch)

    assert outcome == {
        "status": "skipped",
        "reason": "no_binding",
        "project_id": "proj-a",
    }
    assert adapter.writes == []
    assert dispatch.seen == []


@pytest.mark.parametrize("tool", ["none", "", "   ", None, "saltstack", "TOFU"])
def test_unrunnable_cm_tool_skips(tool: Any):
    """NULL/'none'/''/unknown tools are a no-op, not an error."""
    adapter = FakeTriggerAdapter(cm_tool=tool)
    dispatch = RecordingDispatch()

    outcome = _trigger(adapter, dispatch)

    assert outcome["status"] == "skipped"
    assert outcome["reason"] == "no_cm_tool"
    assert adapter.writes == []
    assert dispatch.seen == []


def test_missing_project_row_skips_as_no_cm_tool():
    """A ghost project id answers zero rows => skipped, never a crash."""
    adapter = FakeTriggerAdapter(project_row_missing=True)

    outcome = _trigger(adapter, RecordingDispatch())

    assert outcome["status"] == "skipped"
    assert outcome["reason"] == "no_cm_tool"
    assert adapter.writes == []


def test_blank_project_id_is_refused_before_any_io():
    adapter = FakeTriggerAdapter()
    dispatch = RecordingDispatch()

    outcome = _trigger(adapter, dispatch, project_id="   ")

    assert outcome == {
        "status": "skipped",
        "reason": "project_id_required",
        "project_id": "",
    }
    assert adapter.queries == []
    assert dispatch.seen == []


def test_no_database_adapter_degrades_to_skipped(monkeypatch: pytest.MonkeyPatch):
    """This process has no store => an honest skip, not a traceback."""
    monkeypatch.setattr(cm_drift, "_resolve_adapter", lambda: None)

    outcome = asyncio.run(
        cm_drift.run_cm_verify_for_project("proj-a", dispatch=RecordingDispatch())
    )

    assert outcome["status"] == "skipped"
    assert outcome["reason"] == "no_database_adapter"


def test_broker_outage_keeps_the_queued_row_and_degrades():
    """Audit-first ordering: the row STANDS; the outcome says dispatch_failed."""
    adapter = FakeTriggerAdapter()
    dispatch = RecordingDispatch(fail=ConnectionError("broker unreachable"))

    outcome = _trigger(adapter, dispatch)

    assert outcome["status"] == "dispatch_failed"
    assert "broker unreachable" in outcome["error"]
    # The INSERT happened BEFORE the dispatch attempt and is not rolled back;
    # the task-id bookkeeping never ran (there is no task id to record).
    inserts = [w for w in adapter.writes if w["sql"].startswith("INSERT INTO cm_runs")]
    assert len(inserts) == 1
    assert inserts[0]["params"]["id"] == outcome["run_id"]
    assert not any(w["sql"].startswith("UPDATE cm_runs") for w in adapter.writes)


def test_store_write_failure_degrades_to_error_without_dispatching():
    adapter = FakeTriggerAdapter(insert_error=RuntimeError("store refused"))
    dispatch = RecordingDispatch()

    outcome = _trigger(adapter, dispatch)

    assert outcome["status"] == "error"
    assert "store refused" in outcome["error"]
    assert dispatch.seen == []


def test_task_id_bookkeeping_failure_never_undoes_the_dispatch():
    """Losing traceability costs a debug line, not the run."""

    class UpdateBlowsUp(FakeTriggerAdapter):
        def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
            if " ".join(sql.split()).startswith("UPDATE cm_runs"):
                raise RuntimeError("update refused")
            return super()._handle(sql, params)

    adapter = UpdateBlowsUp()
    dispatch = RecordingDispatch()

    outcome = _trigger(adapter, dispatch)

    assert outcome["status"] == "queued"
    assert dispatch.seen == [outcome["run_id"]]


def test_chef_project_enqueues_despite_the_known_cli_gap():
    """CLI availability is a RUNTIME fact owned by execute_cm_run's pre-flight.

    Chef's ``inspec`` is not bundled in the pinned image (a disclosed gap in
    services.cm_runner.IMAGE_BUNDLED_PROGRAMS); the trigger must NOT second-
    guess that and refuse - the FAILED ``cli_unavailable:inspec`` row is the
    runtime machinery's job (reused, not reinvented).
    """
    adapter = FakeTriggerAdapter(cm_tool="chef", bindings=[("bind-chef",)])

    outcome = _trigger(adapter, RecordingDispatch())

    assert outcome["status"] == "queued"
    assert outcome["binding_id"] == "bind-chef"


def test_sync_bridge_returns_the_same_contract():
    """Ops scripts get the dict without hand-rolling asyncio.run."""
    adapter = FakeTriggerAdapter()

    outcome = cm_drift.run_cm_verify_for_project_sync(
        "proj-a", adapter=adapter, dispatch=RecordingDispatch()
    )

    assert outcome["status"] == "queued"
    assert outcome["project_id"] == "proj-a"


# ---------------------------------------------------------------------------
# 3. Normalization wiring: completed verify runs ALWAYS reach drift_events
# ---------------------------------------------------------------------------

#: Ansible check-mode tail with a visible change - the observation a verify
#: run exists to make (same fixture shape as test_drift_cm_recording.py).
ANSIBLE_CHECK_TAIL = """changed: [web01]

--- before:/etc/ssh/sshd_config
+++ after:/etc/ssh/sshd_config
@@ -10,6 +10,7 @@
-PermitRootLogin yes
+PermitRootLogin no

PLAY RECAP *****"""


class RunHarnessAdapter:
    """Answers the run SELECT with a canned row; records everything else."""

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


def _scheduler_stamped_run_row() -> Dict[str, Any]:
    """The row shape the SHARED TRIGGER leaves behind, as _SELECT_RUN_SQL
    would hand it back: kind 'verify', stamped 'drift-scheduler'."""
    return {
        "id": "run-sched-1",
        "project_id": "proj-alpha",
        "binding_id": "bind-webfleet",
        "kind": "verify",
        "status": "running",
        "image": "iacgenie-runner-cm-ansible:1",
        "argv": None,
        "exit_code": None,
        "summary": None,
        "error": None,
        "created_by": scheduler.LAYER_B_RUN_ACTOR,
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


def test_completed_scheduler_verify_run_is_normalized_into_drift_events(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """The wiring proof: a scheduler-stamped verify run, completed through
    ``execute_cm_run``, is handed to ``normalize_completed_verify_run`` -
    so scheduler-triggered verdicts land in ``drift_events`` exactly like
    button-pushed ones. Spy only; no database, no docker."""
    from services import cm_runner
    from services.drift import cm_events as drift_cm

    calls: List[Dict[str, Any]] = []

    async def spy(**kwargs: Any) -> Any:
        calls.append(kwargs)
        return {"classification": "", "events_written": 0, "ledger": False}

    def fake_stream(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        # run_stream is dispatched through asyncio.to_thread: it must be SYNC.
        return {"exit_code": 0, "output_tail": ANSIBLE_CHECK_TAIL, "timed_out": False}

    monkeypatch.setattr(drift_cm, "normalize_completed_verify_run", spy)
    monkeypatch.setattr(cm_runner, "resolve_image", lambda cm_type: "iacgenie-runner:1")
    monkeypatch.setattr(cm_runner, "prepare_workspace", lambda project_id, binding: tmp_path)
    monkeypatch.setattr(cm_runner, "run_stream", fake_stream)
    adapter = RunHarnessAdapter(_scheduler_stamped_run_row())
    monkeypatch.setattr(cm_runner, "_adapter", lambda: adapter)

    summary = asyncio.run(cm_runner.execute_cm_run("run-sched-1"))

    assert summary["status"] == "succeeded"
    assert len(calls) == 1, "a completed verify run MUST reach the normalizer"
    run_row = calls[0]["run_row"]
    # The SAME terminal fields that were persisted ride along. NOTE: the
    # runner's run SELECT does not project ``created_by`` (provenance lives on
    # the row itself, asserted in the trigger tests above) - the normalizer
    # keys off kind/cm_type/binding, which is what matters for drift_events.
    assert run_row["id"] == "run-sched-1"
    assert run_row["kind"] == "verify"
    assert run_row["cm_type"] == "ansible"
    assert run_row["binding_id"] == "bind-webfleet"
    assert run_row["status"] == "succeeded"
    assert run_row["exit_code"] == 0
    assert run_row["log_tail"] == ANSIBLE_CHECK_TAIL
    assert calls[0]["db"] is adapter


def test_trigger_insert_shape_matches_what_the_runner_selects_back():
    """Contract glue: the trigger's INSERT columns are a subset of the run
    row ``execute_cm_run`` reads, so a trigger-created run is indistinguishable
    from any other verify run downstream (normalization included)."""
    adapter = FakeTriggerAdapter()
    outcome = _trigger(adapter, RecordingDispatch())

    inserts = [w for w in adapter.writes if w["sql"].startswith("INSERT INTO cm_runs")]
    inserted_columns = {
        name.strip()
        for name in inserts[0]["sql"]
        .split("(", 1)[1]
        .split(")", 1)[0]
        .split(",")
    }
    # Columns the runner's _SELECT_RUN_SQL projects (the ones the trigger owns).
    runner_reads = {"id", "project_id", "binding_id", "kind", "status", "created_by"}
    assert inserted_columns <= runner_reads | {"mechanism", "celery_task_id"}
    assert {"id", "project_id", "binding_id", "kind", "created_by"} <= inserted_columns
    assert outcome["run_id"] == inserts[0]["params"]["id"]


# ---------------------------------------------------------------------------
# 4. Scheduler delegation: the sweep hands due projects to the shared trigger
# ---------------------------------------------------------------------------


class SweepAdapter(FakeTriggerAdapter):
    """Adds the sweep's two scheduling queries on top of the trigger's."""

    def __init__(self, *, projects: List[tuple], **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.projects = projects

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        if statement.startswith("SELECT id, cm_tool"):
            return list(self.projects)
        if statement.startswith("SELECT MAX(started_at)"):
            return [(None,)]  # never probed => due immediately
        return super()._handle(sql, params)


def test_scheduler_delegates_due_projects_to_the_shared_trigger(
    monkeypatch: pytest.MonkeyPatch,
):
    """``schedule_layer_b_scans`` calls the ONE entry point - stamped
    ``drift-scheduler``, with the eligibility query's ``cm_tool`` passed
    through - instead of carrying its own enqueue copy."""
    calls: List[Dict[str, Any]] = []
    real = cm_drift.run_cm_verify_for_project

    async def recording_trigger(project_id: Any, **kwargs: Any) -> Dict[str, Any]:
        calls.append({"project_id": project_id, **kwargs})
        return await real(project_id, **kwargs)

    monkeypatch.setattr(cm_drift, "run_cm_verify_for_project", recording_trigger)
    dispatched: List[str] = []

    def fake_dispatch(run_id: str) -> str:
        dispatched.append(run_id)
        return f"celery-task-{run_id}"

    monkeypatch.setattr(scheduler, "_dispatch_cm_verify", fake_dispatch)
    monkeypatch.delenv(scheduler.LAYER_B_MASTER_ENV, raising=False)
    adapter = SweepAdapter(
        projects=[("proj-a", "ansible", 1440)],
        bindings=[("bind-1",)],
    )

    summary = asyncio.run(scheduler.schedule_layer_b_scans(adapter))

    assert summary["scanned"] == 1
    assert summary["enqueued"] == 1
    assert summary["details"][0]["status"] == "enqueued"
    assert len(calls) == 1
    assert calls[0]["project_id"] == "proj-a"
    # Provenance + the vouched tool ride through; the dispatch seam is the
    # scheduler's own (so ITS tests keep intercepting there).
    assert calls[0]["created_by"] == "drift-scheduler"
    assert calls[0]["cm_tool"] == "ansible"
    assert calls[0]["dispatch"] is scheduler._dispatch_cm_verify
    assert dispatched and summary["details"][0]["run_id"] == dispatched[0]
    # The row was written through the SHARED trigger's statements only.
    assert any(w["sql"].startswith("INSERT INTO cm_runs") for w in adapter.writes)
    inserts = [w for w in adapter.writes if w["sql"].startswith("INSERT INTO cm_runs")]
    assert inserts[0]["params"]["created_by"] == "drift-scheduler"


def test_scheduler_no_binding_detail_survives_the_delegation(
    monkeypatch: pytest.MonkeyPatch,
):
    """A due project whose binding vanished between ticks still degrades to
    the ``no-binding`` detail through the shared trigger's skip."""
    monkeypatch.delenv(scheduler.LAYER_B_MASTER_ENV, raising=False)
    dispatched: List[str] = []
    monkeypatch.setattr(
        scheduler, "_dispatch_cm_verify", lambda run_id: dispatched.append(run_id) or ""
    )
    adapter = SweepAdapter(
        projects=[("proj-a", "ansible", 1440)],
        bindings=[],  # binding deleted between ticks
    )

    summary = asyncio.run(scheduler.schedule_layer_b_scans(adapter))

    assert summary["enqueued"] == 0
    assert summary["skipped"] == 1
    assert summary["details"][0]["status"] == "no-binding"
    assert adapter.writes == []
    assert dispatched == []