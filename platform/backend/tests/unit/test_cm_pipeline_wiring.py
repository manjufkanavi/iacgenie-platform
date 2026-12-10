# SPDX-License-Identifier: MPL-2.0
"""F1.3 wiring - the CONFIGURE/VERIFY phases hooked into the real machinery.

These are GLUE tests: each asserts that a piece F1.3 added is actually reachable
from the piece that must consume it, which is where regressions hide (a renamed
enum member, an unregistered handler, a router that forgets to validate).

Covered:
  * both phase enums gained ``configure`` / ``verify`` (the Celery worker validates
    against the DUPLICATE enum in ``models.domain.pipeline_models``);
  * ``AgenticPipeline`` registers a handler for both phases;
  * ``start_pipeline`` carries ``project_id`` / ``cm_tool`` onto the state;
  * ``ApplyAgent`` routes to CONFIGURE iff ``cm_tool != 'none'``, else COMPLETE;
  * ``IaCState`` defaults keep pre-F1.3 checkpoints restorable;
  * migration 019 chains onto 017 (018 drift deferred to F2.4) and spells the CHECK the crud validator promises;
  * ``routers.crud`` answers 422 ``UNSUPPORTED_CM_TOOL`` and persists valid values;
  * ``routers.pipeline`` resolves the election and refuses an unsupportable one;
  * ``RedisClient.subscribe_to_job`` exists and relays (the latent bug that made
    the WebSocket deliver nothing but ``session_info``);
  * ``cm_runner.prepare_workspace`` honours inline ``playbook_content``.

Run with::

    cd platform/backend && python3 -m pytest tests/unit/test_cm_pipeline_wiring.py -q
"""

import json
import sys
import types
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))


def _stub_agent_executor() -> None:
    """Keep OTel-broken import chains out of these glue tests.

    ``modules.agent_executor.observability`` imports an OpenTelemetry SDK/API
    pairing that is inconsistent on this interpreter - the very fault that makes
    ``tests/unit/test_approve_skip_clarify_wiring.py`` fail to collect. It is
    stubbed at the LEAF only: the package keeps its real ``__path__``, so every
    other submodule (``models``, ``utils``, ...) still imports for real, and
    ``modules.workflow_engine`` (which the Redis tests need) stays usable.
    """
    if "modules.agent_executor.observability" in sys.modules:
        return

    package = types.ModuleType("modules.agent_executor")
    package.__path__ = [str(BACKEND_ROOT / "modules" / "agent_executor")]  # type: ignore[attr-defined]
    observability = types.ModuleType("modules.agent_executor.observability")

    def trace(*_args: Any, **_kwargs: Any) -> Any:
        def decorate(function: Any) -> Any:
            return function

        return decorate

    observability.trace = trace  # type: ignore[attr-defined]
    sys.modules["modules.agent_executor"] = package
    sys.modules["modules.agent_executor.observability"] = observability


_stub_agent_executor()

from agents.apply_agent import ApplyAgent  # noqa: E402
from agents.cm_stage_agent import CmStageAgent  # noqa: E402
from middleware.validation import ProjectCreate, ProjectUpdate  # noqa: E402
from models.domain import pipeline_models as domain_models  # noqa: E402
from models.iac_state import IaCState  # noqa: E402
from models.pipeline_phases import PipelinePhase  # noqa: E402
from pipeline.pipeline_engine import AgenticPipeline  # noqa: E402
from services import cm_runner  # noqa: E402
from services import cm_stages  # noqa: E402


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("member,value", [("CONFIGURE", "configure"), ("VERIFY", "verify")])
def test_agentic_enum_has_the_new_phases(member: str, value: str) -> None:
    assert getattr(PipelinePhase, member).value == value


@pytest.mark.parametrize("member,value", [("CONFIGURE", "configure"), ("VERIFY", "verify")])
def test_domain_enum_has_the_same_phases(member: str, value: str) -> None:
    """Celery validates phase strings against THIS duplicate enum."""
    assert getattr(domain_models.PipelinePhase, member).value == value


def test_phase_order_puts_cm_after_apply() -> None:
    order = [phase.value for phase in PipelinePhase]
    assert order.index("configure") > order.index("apply")
    assert order.index("verify") > order.index("configure")


# ---------------------------------------------------------------------------
# Engine registration + state plumbing
# ---------------------------------------------------------------------------


def _bare_pipeline() -> AgenticPipeline:
    """An AgenticPipeline without touching a state repository."""
    pipeline = AgenticPipeline.__new__(AgenticPipeline)
    pipeline.state = None
    pipeline.current_agent = None
    pipeline.running = False
    return pipeline


def test_handler_map_registers_both_cm_phases() -> None:
    handlers = AgenticPipeline._initialize_phase_handlers(_bare_pipeline())
    assert isinstance(handlers[PipelinePhase.CONFIGURE]() , CmStageAgent)
    assert handlers[PipelinePhase.CONFIGURE]().kind == "converge"
    assert handlers[PipelinePhase.VERIFY]().kind == "verify"


async def test_start_pipeline_carries_the_cm_election(monkeypatch: pytest.MonkeyPatch) -> None:
    pipeline = AgenticPipeline.__new__(AgenticPipeline)
    pipeline.current_agent = None
    pipeline.running = False

    class NullRepository:
        def save_state(self, state: IaCState) -> bool:
            return True

        def load_state(self, session_id: str) -> Optional[IaCState]:
            return None

    pipeline.state_repository = NullRepository()  # type: ignore[assignment]

    seen: Dict[str, Any] = {}

    async def capture() -> Dict[str, Any]:
        assert pipeline.state is not None
        seen["project_id"] = pipeline.state.project_id
        seen["cm_tool"] = pipeline.state.cm_tool
        seen["session_id"] = pipeline.state.session_id
        return {"success": True, "result": {}}

    monkeypatch.setattr(pipeline, "_execute_current_phase", capture)

    result = await pipeline.start_pipeline(
        "ship a web tier",
        "sess-1",
        project_id="proj-9",
        cm_tool="ansible",
    )
    assert result["success"] is True
    assert seen == {"project_id": "proj-9", "cm_tool": "ansible", "session_id": "sess-1"}


async def test_start_pipeline_defaults_to_opt_out(monkeypatch: pytest.MonkeyPatch) -> None:
    pipeline = AgenticPipeline.__new__(AgenticPipeline)
    pipeline.current_agent = None
    pipeline.running = False

    class NullRepository:
        def save_state(self, state: IaCState) -> bool:
            return True

    pipeline.state_repository = NullRepository()  # type: ignore[assignment]
    captured: List[IaCState] = []

    async def capture() -> Dict[str, Any]:
        assert pipeline.state is not None
        captured.append(pipeline.state)
        return {"success": True, "result": {}}

    monkeypatch.setattr(pipeline, "_execute_current_phase", capture)
    await pipeline.start_pipeline("ship a web tier")
    assert captured[0].cm_tool == "none"
    assert captured[0].project_id is None


def test_legacy_checkpoint_restores_without_cm_fields() -> None:
    legacy = {
        "session_id": "old",
        "user_request": "written before F1.3",
        "current_phase": "apply",
    }
    state = IaCState.restore_from_checkpoint(legacy)
    assert state.cm_tool == "none"
    assert state.project_id is None
    assert state.cm_binding_id is None


# ---------------------------------------------------------------------------
# ApplyAgent routing
# ---------------------------------------------------------------------------


def _apply_agent(cm_tool: str, tmp_path: Path) -> ApplyAgent:
    """An ApplyAgent pointed at a workspace that really holds a saved plan."""
    (tmp_path / "tfplan").write_text("saved plan", encoding="utf-8")
    agent = ApplyAgent()
    agent.state = IaCState(
        user_request="deploy",
        session_id="sess-route",
        project_id="proj-route",
        cm_tool=cm_tool,
        work_dir=str(tmp_path),
    )
    agent.workspace_dir = str(tmp_path)
    agent.approved_plan_hash = "hash"
    return agent


@pytest.mark.parametrize(
    "approved,drift,succeeds",
    [(True, False, True)],
)
async def test_apply_routes_to_configure_when_a_tool_is_elected(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    approved: bool,
    drift: bool,
    succeeds: bool,
) -> None:
    agent = _apply_agent("ansible", tmp_path)

    async def yes() -> bool:
        """Instance-attribute patch: no implicit ``self``, so no parameters."""
        return True

    async def ok_apply() -> Dict[str, Any]:
        return {"success": True, "output": "Apply complete!"}

    monkeypatch.setattr(agent, "_is_plan_approved", lambda: approved)
    monkeypatch.setattr(agent, "_check_for_drift", yes)
    monkeypatch.setattr(agent, "_execute_apply", ok_apply)

    result = await agent.execute()
    assert result["success"] is True
    assert result["next_phase"] == PipelinePhase.CONFIGURE


async def test_apply_finishes_when_cm_is_not_elected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    agent = _apply_agent("none", tmp_path)

    async def yes() -> bool:
        """Instance-attribute patch: no implicit ``self``, so no parameters."""
        return True

    async def ok_apply() -> Dict[str, Any]:
        return {"success": True, "output": "Apply complete!"}

    monkeypatch.setattr(agent, "_is_plan_approved", lambda: True)
    monkeypatch.setattr(agent, "_check_for_drift", yes)
    monkeypatch.setattr(agent, "_execute_apply", ok_apply)

    result = await agent.execute()
    assert result["success"] is True
    assert result["next_phase"] == PipelinePhase.COMPLETE


# ---------------------------------------------------------------------------
# Migration 019
# ---------------------------------------------------------------------------


def test_migration_chains_onto_017() -> None:
    import importlib.util

    path = BACKEND_ROOT / "migrations" / "versions" / "019_projects_cm_tool.py"
    spec = importlib.util.spec_from_file_location("migration_019", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # type: ignore[union-attr]

    assert module.revision == "019"
    # Chains onto 017: the drift migration (018) is deferred to F2.4, so 019
    # deliberately skips the gap rather than depend on unlanded work.
    assert module.down_revision == "017"
    source = path.read_text(encoding="utf-8")
    assert "ADD COLUMN IF NOT EXISTS cm_tool" in source
    assert "projects_cmToolAllowed" in source
    for tool in ("'none'", "'ansible'", "'chef'", "'puppet'"):
        assert tool in source


# ---------------------------------------------------------------------------
# routers.crud - the project surface
# ---------------------------------------------------------------------------


class FakeCrudDb:
    """Persists projects in memory and remembers what it was asked to write."""

    def __init__(self) -> None:
        self.projects: Dict[str, Dict[str, Any]] = {"proj-1": {"id": "proj-1", "name": "web"}}
        self.writes: List[Dict[str, Any]] = []

    async def get_project(self, user_id: str, project_id: str) -> Optional[Dict[str, Any]]:
        return self.projects.get(project_id)

    async def list_team_members(self, user_id: str, project_id: str) -> List[Dict[str, Any]]:
        return [{"user_id": user_id, "role": "owner", "email": "owner@example.com"}]

    async def list_projects(self, user_id: str) -> List[Dict[str, Any]]:
        return list(self.projects.values())

    async def create_project(self, user_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        self.writes.append(dict(payload))
        row = {"id": "proj-new", **payload}
        self.projects[row["id"]] = row
        return row

    async def update_project(
        self, user_id: str, project_id: str, payload: Dict[str, Any]
    ) -> Dict[str, Any]:
        self.writes.append(dict(payload))
        self.projects[project_id].update(payload)
        return dict(self.projects[project_id])


@pytest.fixture
def crud_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    import routers.crud as crud
    from middleware.auth_middleware import verify_token

    db = FakeCrudDb()
    app = FastAPI()
    app.include_router(crud.projects_router)
    app.dependency_overrides[crud.get_db] = lambda: db
    app.dependency_overrides[crud.get_current_user_id] = lambda: "uid-owner"
    # F8.4: these routes now also carry an ability floor (project:create /
    # project:update), which resolves the caller through `verify_token`. Stub
    # that seam too - the fixture is about CM-tool validation, not authZ.
    app.dependency_overrides[verify_token] = lambda: {"uid": "uid-owner", "role": "admin"}
    monkeypatch.setattr(crud, "db_provider", types.SimpleNamespace(adapter=db))
    return TestClient(app)


def test_project_payload_models_accept_the_four_tools() -> None:
    assert ProjectCreate(name="x", cm_tool="ansible").cm_tool == "ansible"
    assert ProjectUpdate(cm_tool="puppet").cm_tool == "puppet"
    with pytest.raises(Exception):
        ProjectUpdate(cm_tool="cfengine")


def test_create_validates_cm_tool(crud_client: TestClient) -> None:
    response = crud_client.post(
        "/api/projects/", json={"name": "fresh", "cloud": "aws", "cm_tool": "chef"}
    )
    assert response.status_code == 200, response.text
    assert response.json()["cm_tool"] == "chef"

    rejected = crud_client.post(
        "/api/projects/", json={"name": "oops", "cm_tool": "bogus"}
    )
    assert rejected.status_code == 422
    assert rejected.json()["detail"]["code"] == "UNSUPPORTED_CM_TOOL"


def test_partial_update_validates_cm_tool(crud_client: TestClient) -> None:
    ok = crud_client.put("/api/projects/proj-1", json={"cm_tool": "ansible"})
    assert ok.status_code == 200, ok.text
    assert ok.json()["cm_tool"] == "ansible"

    bad = crud_client.put("/api/projects/proj-1", json={"cm_tool": "bogus"})
    assert bad.status_code == 422
    assert bad.json()["detail"]["code"] == "UNSUPPORTED_CM_TOOL"


def test_reads_always_advertise_a_cm_tool(crud_client: TestClient) -> None:
    listing = crud_client.get("/api/projects/")
    assert listing.status_code == 200
    assert all("cm_tool" in project for project in listing.json()["projects"])

    single = crud_client.get("/api/projects/proj-1")
    assert single.json()["cm_tool"] == "none"


# ---------------------------------------------------------------------------
# routers.pipeline - election resolution at /start
# ---------------------------------------------------------------------------


class FakePipelineDb:
    def __init__(self, row: Any) -> None:
        self.row = row
        self.queries: List[str] = []

    async def execute_query(self, sql: str, params: Optional[Dict[str, Any]] = None) -> Any:
        self.queries.append(" ".join(sql.split()))
        if isinstance(self.row, Exception):
            raise self.row
        return self.row


@pytest.fixture
def pipeline_router(monkeypatch: pytest.MonkeyPatch):
    import routers.pipeline as rp

    return rp


@pytest.mark.parametrize(
    "row,expected",
    [
        ([("ansible",)], "ansible"),
        ([{"cm_tool": "puppet"}], "puppet"),
        ([()], "none"),
        ([], "none"),
        ([("NONE",)], "none"),
        (RuntimeError("column cm_tool does not exist"), "none"),
    ],
)
async def test_resolve_project_cm_tool(
    pipeline_router: Any, monkeypatch: pytest.MonkeyPatch, row: Any, expected: str
) -> None:
    db = FakePipelineDb(row)
    monkeypatch.setattr(pipeline_router, "_current_adapter", lambda: db)
    assert await pipeline_router._resolve_project_cm_tool("proj-1") == expected


async def test_resolve_project_cm_tool_rejects_an_unexecutable_choice(
    pipeline_router: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import HTTPException

    monkeypatch.setattr(pipeline_router, "_current_adapter", lambda: FakePipelineDb([("cfengine",)]))
    with pytest.raises(HTTPException) as excinfo:
        await pipeline_router._resolve_project_cm_tool("proj-1")
    assert excinfo.value.status_code == 422
    assert excinfo.value.detail["code"] == "UNSUPPORTED_CM_TOOL"


async def test_resolve_project_cm_tool_without_a_database(
    pipeline_router: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pipeline_router, "_current_adapter", lambda: None)
    assert await pipeline_router._resolve_project_cm_tool("proj-1") == "none"


def test_start_request_accepts_a_project_id(pipeline_router: Any) -> None:
    assert "project_id" in pipeline_router.StartPipelineRequest.model_fields


# ---------------------------------------------------------------------------
# Redis relay (the latent AttributeError that muted the WebSocket)
# ---------------------------------------------------------------------------


class ScriptExhausted(Exception):
    """Raised once the scripted frames are gone.

    The relay polls forever in production (that is what a live tail is), so the
    double must END the script rather than return ``None`` endlessly - otherwise
    the test would spin instead of finishing. ``subscribe_to_job`` treats any
    transport fault as "stop relaying", which is exactly the behaviour under test.
    """


class FakePubSub:
    def __init__(self, payloads: List[Optional[str]]) -> None:
        self.payloads = list(payloads)
        self.subscribed: List[str] = []
        self.closed = False

    async def subscribe(self, channel: str) -> None:
        self.subscribed.append(channel)

    async def get_message(self, *, ignore_subscribe_messages: bool = True, timeout: float = 0.0):
        if not self.payloads:
            raise ScriptExhausted("scripted frames consumed")
        payload = self.payloads.pop(0)
        if payload is None:
            # A genuine idle poll: the loop keeps going, so hand back another
            # chance to drain before the script runs out.
            if not self.payloads:
                raise ScriptExhausted("scripted frames consumed")
            return None
        return {"type": "message", "channel": "workflow:sess-1", "data": payload}

    def close(self) -> None:
        self.closed = True


class FakeAsyncRedisModule(types.ModuleType):
    def __init__(self, pubsub: FakePubSub) -> None:
        super().__init__("redis.asyncio")
        self._pubsub = pubsub
        self.urls: List[str] = []

    def from_url(self, url: str, **kwargs: Any) -> Any:
        self.urls.append(url)
        return types.SimpleNamespace(pubsub=lambda: self._pubsub, close=lambda: None)


def install_fake_redis(
    monkeypatch: pytest.MonkeyPatch, payloads: List[Optional[str]]
) -> FakeAsyncRedisModule:
    """Swap ``redis.asyncio`` for a double feeding one scripted frame list."""
    pubsub = FakePubSub(payloads)
    module = FakeAsyncRedisModule(pubsub)
    package = types.ModuleType("redis")
    package.asyncio = module  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "redis", package)
    monkeypatch.setitem(sys.modules, "redis.asyncio", module)
    return module


@pytest.fixture
def fake_redis(monkeypatch: pytest.MonkeyPatch) -> FakeAsyncRedisModule:
    return install_fake_redis(
        monkeypatch,
        [json.dumps({"type": "log_entry", "session_id": "sess-1", "data": {}})],
    )


async def test_subscribe_to_job_relays_workflow_frames(fake_redis: Any) -> None:
    from modules.workflow_engine.config import WorkflowEngineConfig
    from modules.workflow_engine.redis_client import RedisClient

    client = RedisClient(config=WorkflowEngineConfig(redis_url="redis://unused"))
    client._connected = True  # skips the internal connect

    frames = [frame async for frame in client.subscribe_to_job("sess-1")]

    assert frames == [{"type": "log_entry", "session_id": "sess-1", "data": {}}]
    assert fake_redis.urls == ["redis://unused"]


async def test_subscribe_to_job_ends_cleanly_without_redis(monkeypatch: pytest.MonkeyPatch) -> None:
    from modules.workflow_engine.config import WorkflowEngineConfig
    from modules.workflow_engine.redis_client import RedisClient

    def refuse() -> None:
        raise RuntimeError("connection refused")

    client = RedisClient(config=WorkflowEngineConfig(redis_url="redis://unused"))
    monkeypatch.setattr(client, "connect", refuse)

    frames = [frame async for frame in client.subscribe_to_job("sess-1")]
    assert frames == [], "an unreachable bus ends the relay instead of raising"


async def test_subscribe_to_job_wraps_and_skips_odd_payloads(monkeypatch: pytest.MonkeyPatch) -> None:
    from modules.workflow_engine.config import WorkflowEngineConfig
    from modules.workflow_engine.redis_client import RedisClient

    install_fake_redis(monkeypatch, ["[1, 2]", "not json", '{"type":"heartbeat"}', None])

    client = RedisClient(config=WorkflowEngineConfig(redis_url="redis://unused"))
    client._connected = True

    frames = [frame async for frame in client.subscribe_to_job("sess-1")]
    assert frames == [
        {"type": "message", "data": [1, 2]},
        {"type": "heartbeat"},
    ]


def test_channel_prefix_matches_the_publisher() -> None:
    from modules.workflow_engine.event_broadcast import EventBroadcastService
    from modules.workflow_engine.redis_client import RedisClient

    assert RedisClient.CHANNEL_PREFIX == EventBroadcastService.CHANNEL_PREFIX


# ---------------------------------------------------------------------------
# cm_runner seam: inline playbook content
# ---------------------------------------------------------------------------


def test_prepare_workspace_writes_inline_playbook_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CM_WORKSPACE_ROOT", str(tmp_path))
    workspace = cm_runner.prepare_workspace(
        "proj-seam",
        {
            "id": "bind-seam",
            "cm_type": "ansible",
            "inventory": {"hosts": [{"hostname": "web-1", "address": "10.0.0.5"}]},
            "config": {"playbook_content": "- hosts: all\n  command: uptime\n"},
        },
    )
    assert (workspace / "site.yml").read_text(encoding="utf-8") == (
        "- hosts: all\n  command: uptime\n"
    )


def test_pointer_still_wins_when_no_inline_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CM_WORKSPACE_ROOT", str(tmp_path))
    workspace = cm_runner.prepare_workspace(
        "proj-seam",
        {
            "id": "bind-pointer",
            "cm_type": "ansible",
            "inventory": {},
            "config": {"playbook": "inventory.ini"},
        },
    )
    assert (workspace / "site.yml").read_text(encoding="utf-8") == (
        workspace / "inventory.ini"
    ).read_text(encoding="utf-8")


def test_traversal_guard_is_untouched(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CM_WORKSPACE_ROOT", str(tmp_path))
    with pytest.raises(cm_runner.CmBindingRejected):
        cm_runner.prepare_workspace(
            "proj-seam",
            {
                "id": "bind-evil",
                "cm_type": "ansible",
                "inventory": {},
                "config": {"playbook": "../../etc/passwd"},
            },
        )


# ---------------------------------------------------------------------------
# Shared service surface (the LangGraph-ready seam)
# ---------------------------------------------------------------------------


def test_stage_vocabulary_matches_the_runner() -> None:
    assert cm_stages.LAUNCHABLE_KINDS == (cm_stages.KIND_CONVERGE, cm_stages.KIND_VERIFY)
    assert cm_stages.STAGE_BY_KIND["converge"] == "configure"
    assert cm_stages.STAGE_BY_KIND["verify"] == "verify"
    assert set(cm_runner.SUPPORTED_CM_TYPES) >= {"ansible", "chef", "puppet"}


def test_timeout_budgets_come_from_the_runner() -> None:
    assert cm_runner.timeout_for_kind("converge") == cm_runner.TIMEOUT_DEFAULTS_BY_KIND["converge"]
    assert cm_runner.timeout_for_kind("verify") == cm_runner.TIMEOUT_DEFAULTS_BY_KIND["verify"]


def test_agent_constructs_for_each_launchable_kind() -> None:
    assert CmStageAgent("converge").stage == cm_stages.STAGE_CONFIGURE
    assert CmStageAgent("VERIFY").stage == cm_stages.STAGE_VERIFY
