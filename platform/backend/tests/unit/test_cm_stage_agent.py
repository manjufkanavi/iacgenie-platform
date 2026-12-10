# SPDX-License-Identifier: MPL-2.0
"""F1.3 CONFIGURE / VERIFY stages - agent, service and bridge, without docker.

Three seams are doubled, in the spirit of ``tests/unit/test_cm_api.py``:

  * the DATABASE - :class:`FakeCmAdapter` understands exactly the five statements
    :mod:`services.cm_stages` emits and keeps rows in dicts, recording every
    statement IN ORDER (which is how "the queued row is written before the run
    executes" is proven rather than assumed);
  * the CONTAINER RUNTIME - ``cm_runner.execute_cm_run`` is replaced by a
    coroutine that records ``(run_id, kind)``, fires the runner's own events
    through ``on_event`` and settles the run row;
  * the REDIS BUS - a list-appending broadcaster stands in for
    ``EventBroadcastService``, so the frames can be asserted for the right
    SESSION id.

Covered: entry gating, binding ensure/idempotence, inventory refresh from
tfstate, the optional Gitea leg, queued-before-execution ordering, the
converge->VERIFY / verify->COMPLETE transitions, failure->ESCALATE with
transient-vs-fatal classification, the timeout envelope and the WS bridge.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_cm_stage_agent.py -q
"""

import asyncio
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from agents import cm_stage_agent  # noqa: E402
from agents.cm_stage_agent import CmStageAgent  # noqa: E402
from models.error_classes import ErrorClass  # noqa: E402
from models.iac_state import IaCState  # noqa: E402
from models.pipeline_phases import PipelinePhase  # noqa: E402
from services import cm_inventory  # noqa: E402
from services import cm_runner  # noqa: E402
from services import cm_stages  # noqa: E402
from services import gitea_client  # noqa: E402

PROJECT = "proj-cm-1"
SESSION = "sess-cm-1"
NOW = datetime(2026, 12, 1, 12, 0, 0)

TFSTATE = {
    "version": 4,
    "outputs": {
        "web_instances": {
            "value": [
                {"id": "i-1", "public_ip": "52.0.0.1", "tags": {"Name": "web-1", "Role": "web"}}
            ]
        }
    },
}


# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class FakeCmAdapter:
    """The five statements ``services.cm_stages`` speaks, nothing more."""

    def __init__(self) -> None:
        self.bindings: Dict[str, Dict[str, Any]] = {}
        self.runs: Dict[str, Dict[str, Any]] = {}
        self.statements: List[str] = []
        self.clock = NOW

    # -- driver surface -----------------------------------------------------
    def _tick(self) -> datetime:
        self.clock += timedelta(minutes=1)
        return self.clock

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    async def execute_command(self, sql: str, params: Optional[Dict[str, Any]] = None):
        return self._handle(sql, params or {})

    def note(self, text: str) -> None:
        """External observers (the fake runner) interleaved into the timeline."""
        self.statements.append(text)

    def _handle(self, sql: str, params: Dict[str, Any]) -> List[Any]:
        statement = " ".join(sql.split())
        self.statements.append(statement)

        if statement.startswith("SELECT id, project_id, name, cm_type"):
            match = next(
                (
                    binding
                    for binding in self.bindings.values()
                    if binding["project_id"] == params["project_id"]
                    and binding["name"] == params["name"]
                ),
                None,
            )
            return [match] if match else []

        if statement.startswith("INSERT INTO cm_bindings"):
            row = {
                "id": params["id"],
                "project_id": params["project_id"],
                "name": params["name"],
                "cm_type": params["cm_type"],
                "inventory": json.loads(params["inventory"]),
                "config": json.loads(params["config"]),
                "secret_ref": params["secret_ref"],
                "enabled": params["enabled"],
                "created_by": params["created_by"],
                "created_at": self._tick(),
                "updated_at": self._tick(),
            }
            self.bindings[row["id"]] = row
            return [dict(row)]

        if statement.startswith("UPDATE cm_bindings SET inventory"):
            binding = self.bindings.get(params["binding_id"])
            if binding is not None:
                binding["inventory"] = json.loads(params["inventory"])
                binding["config"] = json.loads(params["config"])
                binding["updated_at"] = self._tick()
            return []

        if statement.startswith("INSERT INTO cm_runs"):
            row = {
                "id": params["id"],
                "project_id": params["project_id"],
                "binding_id": params["binding_id"],
                "kind": params["kind"],
                "status": params["status"],
                "image": None,
                "exit_code": None,
                "summary": None,
                "celery_task_id": params["celery_task_id"],
                "error": None,
                "created_by": params["created_by"],
                "started_at": None,
                "finished_at": None,
                "created_at": self._tick(),
            }
            self.runs[row["id"]] = row
            return [dict(row)]

        if statement.startswith("SELECT id, project_id, binding_id, kind, status"):
            run = self.runs.get(params["run_id"])
            return [dict(run)] if run else []

        raise AssertionError(f"unexpected statement: {statement[:90]}")


class RecordingBroadcaster:
    """Collects ``WorkflowEvent``s instead of publishing them."""

    def __init__(self) -> None:
        self.events: List[Any] = []

    def broadcast(self, event: Any) -> int:
        self.events.append(event)
        return 1

    def types(self) -> List[str]:
        """Wire-level event names (``EventType`` is a str enum: use .value)."""
        names: List[str] = []
        for event in self.events:
            kind = getattr(event, "event_type", event)
            names.append(str(getattr(kind, "value", kind)))
        return names

    def sessions(self) -> List[str]:
        return [getattr(event, "session_id", "") for event in self.events]


class FakeRunner:
    """Stand-in for ``cm_runner.execute_cm_run``."""

    def __init__(self, adapter: FakeCmAdapter, *, status: str, error: Optional[str] = None,
                 delay: float = 0.0) -> None:
        self.adapter = adapter
        self.status = status
        self.error = error
        self.delay = delay
        self.invocations: List[Dict[str, Any]] = []

    async def __call__(self, run_id: str, *, on_event: Any = None) -> Dict[str, Any]:
        self.invocations.append({"run_id": run_id, "on_event": on_event})
        # Timeline marker: everything the SERVICE wrote before this moment is
        # already in adapter.statements.
        self.adapter.note(f"<execute {run_id}>")
        if self.delay:
            await asyncio.sleep(self.delay)
        row = self.adapter.runs.get(run_id)
        if row is not None:
            row["status"] = self.status
            row["exit_code"] = 0 if self.status == cm_runner.STATUS_SUCCEEDED else 2
            row["error"] = self.error
        if on_event is not None:
            on_event(cm_runner.EVENT_LOG, {"channel": "stdout", "line": "PLAY [all]"})
            if self.status == cm_runner.STATUS_SUCCEEDED:
                on_event(
                    cm_runner.EVENT_COMPLETE,
                    {"run_id": run_id, "exit_code": 0, "duration_ms": 12},
                )
            else:
                on_event(
                    cm_runner.EVENT_FAILED,
                    {"run_id": run_id, "exit_code": 2, "error": self.error or "exit_2"},
                )
        return {
            "run_id": run_id,
            "status": self.status,
            "exit_code": 0 if self.status == cm_runner.STATUS_SUCCEEDED else 2,
        }


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_state(**overrides: Any) -> IaCState:
    data: Dict[str, Any] = {
        "user_request": "stand up a web tier",
        "session_id": SESSION,
        "project_id": PROJECT,
        "cm_tool": "ansible",
    }
    data.update(overrides)
    return IaCState(**data)


def applied_workspace(tmp_path: Path) -> Path:
    (tmp_path / cm_inventory.TFSTATE_FILENAME).write_text(json.dumps(TFSTATE), encoding="utf-8")
    return tmp_path


async def run_agent(
    kind: str,
    adapter: FakeCmAdapter,
    *,
    state: Optional[IaCState] = None,
    broadcaster: Optional[RecordingBroadcaster] = None,
    work_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    agent = CmStageAgent(kind, broadcaster=broadcaster)
    adopted = await agent.initialize(state or make_state(work_dir=str(work_dir) if work_dir else None))
    assert adopted, "test precondition: the agent must accept this state"
    try:
        return await agent.execute()
    finally:
        await agent.cleanup()


@pytest.fixture
def adapter(monkeypatch: pytest.MonkeyPatch) -> FakeCmAdapter:
    fake = FakeCmAdapter()
    monkeypatch.setattr(cm_stages, "current_adapter", lambda: fake)
    return fake


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch, adapter: FakeCmAdapter) -> FakeRunner:
    """Install a succeeding runner; individual tests retune it."""
    fake = FakeRunner(adapter, status=cm_runner.STATUS_SUCCEEDED)
    monkeypatch.setattr(cm_runner, "execute_cm_run", fake)
    return fake


# ---------------------------------------------------------------------------
# Construction and entry gating (defense in depth)
# ---------------------------------------------------------------------------


def test_unknown_kinds_are_refused_at_construction() -> None:
    with pytest.raises(ValueError):
        CmStageAgent("teleport")


async def test_initialize_requires_a_project(adapter: FakeCmAdapter) -> None:
    agent = CmStageAgent("converge")
    assert await agent.initialize(make_state(project_id=None)) is False
    assert agent.state is not None  # state adopted even when declined


async def test_initialize_declines_when_cm_is_not_elected(adapter: FakeCmAdapter) -> None:
    agent = CmStageAgent("verify")
    assert await agent.initialize(make_state(cm_tool="none")) is False
    assert await agent.initialize(make_state(cm_tool="")) is False


async def test_initialize_accepts_a_supported_tool(adapter: FakeCmAdapter) -> None:
    assert await CmStageAgent("converge").initialize(make_state()) is True
    assert await CmStageAgent("verify").initialize(make_state(cm_tool="puppet")) is True


async def test_execute_without_a_database_escalates_as_retryable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cm_stages, "current_adapter", lambda: None)
    result = await run_agent("converge", FakeCmAdapter())
    assert result["success"] is False
    assert result["error_class"] == ErrorClass.RETRYABLE
    assert result["next_phase"] == PipelinePhase.ESCALATE


# ---------------------------------------------------------------------------
# Happy paths
# ---------------------------------------------------------------------------


async def test_converge_advances_to_verify(
    adapter: FakeCmAdapter, runner: FakeRunner, tmp_path: Path
) -> None:
    workspace = applied_workspace(tmp_path)
    state = make_state(work_dir=str(workspace))
    broadcaster = RecordingBroadcaster()
    agent = CmStageAgent("converge", broadcaster=broadcaster)
    assert await agent.initialize(state) is True
    result = await agent.execute()

    assert result["success"] is True
    assert result["next_phase"] == PipelinePhase.VERIFY
    assert result["result"]["exit_code"] == 0
    assert result["result"]["run_id"] == runner.invocations[0]["run_id"]
    # The binding id is stashed on the state so a resumed run reuses it.
    assert state.cm_binding_id in adapter.bindings
    # Outcome lands in the transcript that get_phase_history() reads.
    transitions = [message.get("phase_transition") for message in state.messages]
    assert PipelinePhase.VERIFY in transitions


async def test_verify_completes_the_pipeline(
    adapter: FakeCmAdapter, runner: FakeRunner, tmp_path: Path
) -> None:
    workspace = applied_workspace(tmp_path)
    result = await run_agent(
        "verify", adapter, state=make_state(work_dir=str(workspace))
    )
    assert result["success"] is True
    assert result["next_phase"] == PipelinePhase.COMPLETE
    assert runner.invocations[0]["run_id"] in adapter.runs
    assert adapter.runs[runner.invocations[0]["run_id"]]["kind"] == "verify"


async def test_the_queued_row_exists_before_the_run_executes(
    adapter: FakeCmAdapter, runner: FakeRunner, tmp_path: Path
) -> None:
    workspace = applied_workspace(tmp_path)
    await run_agent("converge", adapter, state=make_state(work_dir=str(workspace)))

    timeline = adapter.statements
    insert_at = next(i for i, sql in enumerate(timeline) if sql.startswith("INSERT INTO cm_runs"))
    execute_at = next(i for i, entry in enumerate(timeline) if entry.startswith("<execute "))
    assert insert_at < execute_at, "cm_runs must be persisted before execution begins"

    inserted = adapter.runs[runner.invocations[0]["run_id"]]
    assert inserted["celery_task_id"] is None, "an inline run was never brokered"


async def test_binding_is_created_once_and_reused(
    adapter: FakeCmAdapter, runner: FakeRunner, tmp_path: Path
) -> None:
    workspace = applied_workspace(tmp_path)
    state = make_state(work_dir=str(workspace))

    await run_agent("converge", adapter, state=state)
    first_binding = state.cm_binding_id
    await run_agent("verify", adapter, state=state)

    inserts = [sql for sql in adapter.statements if sql.startswith("INSERT INTO cm_bindings")]
    assert len(inserts) == 1, "two stages of one project must share one binding"
    assert state.cm_binding_id == first_binding
    assert len(adapter.bindings) == 1


async def test_inventory_from_tfstate_is_written_before_launch(
    adapter: FakeCmAdapter, runner: FakeRunner, tmp_path: Path
) -> None:
    workspace = applied_workspace(tmp_path)
    await run_agent("converge", adapter, state=make_state(work_dir=str(workspace)))

    binding = next(iter(adapter.bindings.values()))
    hosts = binding["inventory"]["hosts"]
    assert [host["hostname"] for host in hosts] == ["web-1"]
    assert hosts[0]["address"] == "52.0.0.1"

    timeline = adapter.statements
    update_at = next(i for i, sql in enumerate(timeline) if sql.startswith("UPDATE cm_bindings"))
    insert_run_at = next(i for i, sql in enumerate(timeline) if sql.startswith("INSERT INTO cm_runs"))
    assert update_at < insert_run_at, "the runner must see the fresh inventory"


async def test_missing_state_yields_an_empty_but_successful_stage(
    adapter: FakeCmAdapter, runner: FakeRunner, tmp_path: Path
) -> None:
    """No tfstate (nothing applied here) is not a reason to fail the stage."""
    result = await run_agent("converge", adapter, state=make_state(work_dir=str(tmp_path)))
    assert result["success"] is True
    binding = next(iter(adapter.bindings.values()))
    assert binding["inventory"]["hosts"] == []


# ---------------------------------------------------------------------------
# Failure paths
# ---------------------------------------------------------------------------


async def test_failed_run_escalates_as_fatal(
    monkeypatch: pytest.MonkeyPatch, adapter: FakeCmAdapter
) -> None:
    monkeypatch.setattr(
        cm_runner, "execute_cm_run", FakeRunner(adapter, status=cm_runner.STATUS_FAILED, error="exit_2")
    )
    state = make_state()
    result = await run_agent("converge", adapter, state=state)

    assert result["success"] is False
    assert result["error_class"] == ErrorClass.FATAL
    assert result["next_phase"] == PipelinePhase.ESCALATE
    assert "exit_2" in result["error"]
    assert state.last_error is None  # the ENGINE stamps that, not the agent
    transitions = [message.get("phase_transition") for message in state.messages]
    assert PipelinePhase.ESCALATE in transitions


async def test_substrate_failures_are_classified_retryable(
    monkeypatch: pytest.MonkeyPatch, adapter: FakeCmAdapter
) -> None:
    monkeypatch.setattr(
        cm_runner,
        "execute_cm_run",
        FakeRunner(adapter, status=cm_runner.STATUS_FAILED, error="runtime_unavailable"),
    )
    result = await run_agent("verify", adapter)
    assert result["error_class"] == ErrorClass.RETRYABLE
    assert result["next_phase"] == PipelinePhase.ESCALATE


async def test_a_crashing_runner_escalates(
    monkeypatch: pytest.MonkeyPatch, adapter: FakeCmAdapter
) -> None:
    async def exploding(run_id: str, *, on_event: Any = None) -> Dict[str, Any]:
        raise RuntimeError("boom")

    monkeypatch.setattr(cm_runner, "execute_cm_run", exploding)
    result = await run_agent("converge", adapter)
    assert result["success"] is False
    assert result["error_class"] == ErrorClass.FATAL
    assert result["next_phase"] == PipelinePhase.ESCALATE


async def test_an_overlong_run_is_cut_off(
    monkeypatch: pytest.MonkeyPatch, adapter: FakeCmAdapter
) -> None:
    monkeypatch.setattr(cm_runner, "timeout_for_kind", lambda kind: 0)
    monkeypatch.setattr(cm_stage_agent, "EXECUTION_GRACE_SECONDS", 0)
    monkeypatch.setattr(
        cm_runner,
        "execute_cm_run",
        FakeRunner(adapter, status=cm_runner.STATUS_SUCCEEDED, delay=0.2),
    )
    result = await run_agent("converge", adapter)
    assert result["success"] is False
    assert result["error_class"] == ErrorClass.RETRYABLE
    assert "budget" in result["error"]


async def test_handle_error_classifies_substrates_as_retryable() -> None:
    agent = CmStageAgent("converge")
    verdict = await agent.handle_error(cm_runner.CmRuntimeError("no docker"))
    assert verdict["error_class"] == ErrorClass.RETRYABLE
    assert verdict["can_retry"] is True

    verdict = await agent.handle_error(cm_stages.CmStageRejected("bad kind"))
    assert verdict["error_class"] == ErrorClass.FATAL
    assert verdict["can_retry"] is False


# ---------------------------------------------------------------------------
# The whole optional branch, walked by the real engine
# ---------------------------------------------------------------------------


async def test_engine_walks_apply_configure_verify_complete(
    monkeypatch: pytest.MonkeyPatch, adapter: FakeCmAdapter, tmp_path: Path
) -> None:
    """APPLY -> CONFIGURE -> VERIFY -> COMPLETE, through AgenticPipeline itself.

    Only the two irreducibles are doubled here: the container runtime and the
    ApplyAgent's interaction with the ``tofu`` binary. Phase routing, the handler
    map, the state plumbing and the cm services are the REAL code.
    """
    from agents.apply_agent import ApplyAgent
    from pipeline.pipeline_engine import AgenticPipeline

    workspace = applied_workspace(tmp_path)
    (tmp_path / "tfplan").write_text("saved plan", encoding="utf-8")

    monkeypatch.setattr(ApplyAgent, "_is_plan_approved", lambda self: True)

    async def no_drift(self: ApplyAgent) -> bool:
        return True

    async def applied(self: ApplyAgent) -> Dict[str, Any]:
        return {"success": True, "output": "Apply complete! 3 added, 0 changed."}

    monkeypatch.setattr(ApplyAgent, "_check_for_drift", no_drift)
    monkeypatch.setattr(ApplyAgent, "_execute_apply", applied)
    monkeypatch.setattr(
        cm_runner, "execute_cm_run", FakeRunner(adapter, status=cm_runner.STATUS_SUCCEEDED)
    )
    broadcaster = RecordingBroadcaster()
    monkeypatch.setattr(cm_stage_agent, "_resolve_broadcaster", lambda: broadcaster)

    class NullRepository:
        def save_state(self, state: IaCState) -> bool:
            return True

    pipeline = AgenticPipeline.__new__(AgenticPipeline)
    pipeline.state_repository = NullRepository()  # type: ignore[assignment]
    pipeline.current_agent = None
    pipeline.running = False
    pipeline.phase_handlers = AgenticPipeline._initialize_phase_handlers(pipeline)
    pipeline.state = make_state(
        work_dir=str(workspace), current_phase=PipelinePhase.APPLY
    )

    result = await pipeline._execute_current_phase()

    assert result["success"] is True
    assert pipeline.state.current_phase == PipelinePhase.COMPLETE
    # One converge then one verify, in that order, against ONE binding.
    ordered = sorted(adapter.runs.values(), key=lambda row: row["created_at"])
    assert [row["kind"] for row in ordered] == ["converge", "verify"]
    assert len(adapter.bindings) == 1
    assert all(row["status"] == cm_runner.STATUS_SUCCEEDED for row in adapter.runs.values())
    # The transcript the UI reads shows the optional branch was taken.
    visited = [message["phase_transition"] for message in pipeline.state.messages]
    assert PipelinePhase.VERIFY in visited
    assert set(broadcaster.sessions()) == {SESSION}


async def test_engine_escalates_when_a_stage_run_fails(
    monkeypatch: pytest.MonkeyPatch, adapter: FakeCmAdapter
) -> None:
    monkeypatch.setattr(
        cm_runner,
        "execute_cm_run",
        FakeRunner(adapter, status=cm_runner.STATUS_FAILED, error="exit_3"),
    )
    result = await run_agent("converge", adapter)
    assert result["success"] is False
    assert result["next_phase"] == PipelinePhase.ESCALATE


# ---------------------------------------------------------------------------
# Gitea leg
# ---------------------------------------------------------------------------


async def test_remote_playbook_content_is_stashed_on_the_binding(
    adapter: FakeCmAdapter,
    runner: FakeRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    binding_seed = {"source_repo": "acme/web", "source_branch": "main", "playbook_path": "site.yml"}
    original = cm_stages.ensure_binding

    async def seeded(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        binding = await original(*args, **kwargs)
        binding["config"] = dict(binding_seed)
        return binding

    monkeypatch.setattr(cm_stages, "ensure_binding", seeded)
    monkeypatch.setattr(gitea_client, "configured", lambda: True)

    fetched: List[Any] = []

    async def fake_fetch(repo: str, branch: str, path: str) -> str:
        fetched.append((repo, branch, path))
        return "- hosts: all\n"

    monkeypatch.setattr(gitea_client, "fetch_raw", fake_fetch)

    await run_agent("converge", adapter)
    assert fetched == [("acme/web", "main", "site.yml")]
    binding = next(iter(adapter.bindings.values()))
    assert binding["config"]["playbook_content"] == "- hosts: all\n"


async def test_unconfigured_gitea_is_skipped_quietly(
    adapter: FakeCmAdapter,
    runner: FakeRunner,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    original = cm_stages.ensure_binding

    async def seeded(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        binding = await original(*args, **kwargs)
        binding["config"] = {"source_repo": "acme/web", "source_branch": "main", "playbook_path": "site.yml"}
        return binding

    monkeypatch.setattr(cm_stages, "ensure_binding", seeded)
    monkeypatch.setattr(gitea_client, "configured", lambda: False)

    async def forbidden(*_: Any, **__: Any) -> str:  # pragma: no cover - must not run
        raise AssertionError("fetch_raw must not be called when unconfigured")

    monkeypatch.setattr(gitea_client, "fetch_raw", forbidden)

    with caplog.at_level("INFO"):
        result = await run_agent("converge", adapter)
    assert result["success"] is True
    assert "gitea not configured" in caplog.text


async def test_gitea_miss_keeps_the_local_playbook_semantics(
    adapter: FakeCmAdapter,
    runner: FakeRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = cm_stages.ensure_binding

    async def seeded(*args: Any, **kwargs: Any) -> Dict[str, Any]:
        binding = await original(*args, **kwargs)
        binding["config"] = {"source_repo": "acme/web", "source_branch": "main", "playbook_path": "site.yml"}
        return binding

    monkeypatch.setattr(cm_stages, "ensure_binding", seeded)
    monkeypatch.setattr(gitea_client, "configured", lambda: True)

    async def missing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(gitea_client, "fetch_raw", missing)

    result = await run_agent("converge", adapter)
    assert result["success"] is True
    binding = next(iter(adapter.bindings.values()))
    assert "playbook_content" not in binding["config"]


# ---------------------------------------------------------------------------
# WebSocket bridge
# ---------------------------------------------------------------------------


async def test_bridge_frames_carry_the_pipeline_session(
    adapter: FakeCmAdapter, runner: FakeRunner, tmp_path: Path
) -> None:
    workspace = applied_workspace(tmp_path)
    broadcaster = RecordingBroadcaster()
    await run_agent(
        "converge", adapter, state=make_state(work_dir=str(workspace)), broadcaster=broadcaster
    )

    assert broadcaster.sessions(), "the bridge should have published something"
    assert set(broadcaster.sessions()) == {SESSION}, "frames must ride the PIPELINE channel"

    types = broadcaster.types()
    assert "stage_started" in types
    assert "log_entry" in types
    assert "stage_finished" in types
    assert "session_complete" in types

    started = types.index("stage_started")
    logged = types.index("log_entry")
    finished = types.index("stage_finished")
    assert started < logged < finished

    log_frame = next(
        event
        for event in broadcaster.events
        if getattr(event.event_type, "value", event.event_type) == "log_entry"
    )
    assert log_frame.data["channel"] == "stdout"
    assert log_frame.data["line"] == "PLAY [all]"
    assert log_frame.data["stage"] == cm_stages.STAGE_CONFIGURE


async def test_failed_run_publishes_session_failed(
    monkeypatch: pytest.MonkeyPatch, adapter: FakeCmAdapter
) -> None:
    monkeypatch.setattr(
        cm_runner,
        "execute_cm_run",
        FakeRunner(adapter, status=cm_runner.STATUS_FAILED, error="exit_7"),
    )
    broadcaster = RecordingBroadcaster()
    await run_agent("verify", adapter, broadcaster=broadcaster)

    types = broadcaster.types()
    assert "session_failed" in types
    assert "session_complete" not in types
    failed = next(
        event
        for event in broadcaster.events
        if getattr(event.event_type, "value", event.event_type) == "session_failed"
    )
    assert failed.data["error"] == "exit_7"
    assert failed.data["stage"] == cm_stages.STAGE_VERIFY


async def test_bridge_degrades_when_the_bus_is_down(
    adapter: FakeCmAdapter, runner: FakeRunner
) -> None:
    class BrokenBus:
        def broadcast(self, event: Any) -> int:
            raise RuntimeError("redis exploded")

    result = await run_agent("converge", adapter, broadcaster=BrokenBus())
    assert result["success"] is True, "an observer outage must not fail a healthy stage"


async def test_make_session_bridge_is_callable_with_runner_events() -> None:
    broadcaster = RecordingBroadcaster()
    bridge = cm_stages.make_session_bridge(broadcaster, SESSION, stage=cm_stages.STAGE_VERIFY)
    bridge(cm_runner.EVENT_LOG, {"channel": "stderr", "line": "warn"})
    bridge("some_future_event", {"whatever": True})
    bridge(cm_runner.EVENT_COMPLETE, {"run_id": "r1", "exit_code": 0, "duration_ms": 5})

    types = broadcaster.types()
    assert "stage_started" in types and "log_entry" in types and "session_complete" in types
    assert "unknown" not in "".join(types)
    assert all(frame.session_id == SESSION for frame in broadcaster.events)


# ---------------------------------------------------------------------------
# F1.5 - the binding row gained four repository columns (migration 024)
# ---------------------------------------------------------------------------


def test_binding_columns_track_the_router_projection() -> None:
    """Both readers of ``cm_bindings`` must agree on the projection, exactly."""
    from routers import cm as cm_router

    assert cm_stages.BINDING_COLUMNS == cm_router._BINDING_COLUMNS  # noqa: SLF001


def test_binding_view_maps_a_positional_row_of_the_new_width() -> None:
    row = tuple(
        {
            "id": "bind-1",
            "project_id": "proj-1",
            "name": cm_stages.PIPELINE_BINDING_NAME,
            "cm_type": "ansible",
            "inventory": '{"hosts": []}',
            "config": "{}",
            "secret_ref": "kv/iacgenie/prod",
            "enabled": True,
            "repo_url": "https://gitea.internal/ops/web-stack.git",
            "repo_branch": "main",
            "repo_subdir": "ansible",
            "inventory_mode": "manual",
            "created_by": "uid-owner",
            "created_at": NOW,
            "updated_at": NOW,
        }.get(column)
        for column in cm_stages.BINDING_COLUMNS
    )

    view = cm_stages.binding_view(row)

    assert view["repo_url"] == "https://gitea.internal/ops/web-stack.git"
    assert view["repo_branch"] == "main"
    assert view["repo_subdir"] == "ansible"
    assert view["inventory_mode"] == "manual"
    # Secret VALUES are never represented anywhere - only the KV path.
    assert view["secret_ref"] == "kv/iacgenie/prod"


def test_binding_view_degrades_a_pre_024_row_to_documented_defaults() -> None:
    """A shorter row (older database / older double) reports absence, not a crash."""
    short = ("bind-1", "proj-1", "pipeline", "ansible", "{}", "{}", None, True)

    view = cm_stages.binding_view(short)

    assert view["repo_url"] is None
    assert view["repo_branch"] is None
    assert view["repo_subdir"] is None
    assert view["inventory_mode"] == cm_runner.DEFAULT_INVENTORY_MODE
