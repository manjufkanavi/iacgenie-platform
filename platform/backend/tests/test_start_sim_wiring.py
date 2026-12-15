# SPDX-License-Identifier: MPL-2.0
"""ST-4: deployment-mode → sim_target wiring at the start paths.

No database, no Redis, no orchestrator, no LLM. The workflow router's seams
(session_manager, WorkflowOrchestrator, AgentExecutor, global_broadcast,
db_provider) are neutralised with monkeypatch/sys.modules; the adapter double
records create/update_generation_job so the persisted sim intent is pinned
exactly. Pattern cloned from tests/test_sim_policy_endpoint.py.

Run with::

    cd platform/backend && .venv/bin/python -m pytest tests/test_start_sim_wiring.py -q
"""

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))  # platform/backend

import routers.workflow as wf_mod  # noqa: E402
from middleware.auth_middleware import verify_access_token  # noqa: E402
from services import sim_policy as spm  # noqa: E402
from services import sim_profiles as sp  # noqa: E402

USER = {"uid": "uid-alice", "email": "alice@example.com", "role": "user"}
BUILD_ID = "st4-build-1"


# ---------------------------------------------------------------------------
# doubles
# ---------------------------------------------------------------------------


class FakeAdapter:
    """Generation-job store + project-read double; every call is recorded."""

    def __init__(self, job_row=None, update_result=True, project_rows=None, query_exc=None):
        self.job_row = job_row
        self.update_result = update_result
        #: Rows ``execute_query`` hands back for the projects.deployment_mode read.
        self.project_rows = [] if project_rows is None else project_rows
        #: When set, execute_query raises (e.g. column missing pre-migration 051).
        self.query_exc = query_exc
        self.created = []
        self.updates = []
        self.queries = []

    async def create_generation_job(self, job_data, job_id=None):
        jid = job_id or job_data.get("id")
        self.created.append({"job_id": jid, "job_data": job_data})
        return jid

    async def get_generation_job(self, job_id):
        return self.job_row if self.job_row is not None else {"id": job_id}

    async def update_generation_job(self, job_id, updates):
        self.updates.append({"job_id": job_id, "updates": updates})
        return self.update_result

    async def execute_query(self, sql, params=None):
        self.queries.append({"sql": sql, "params": params})
        if self.query_exc is not None:
            raise self.query_exc
        return self.project_rows

    @property
    def last_update(self):
        return self.updates[-1]["updates"] if self.updates else None


class StubSessionManager:
    def __init__(self):
        self.create_session = AsyncMock(
            return_value=SimpleNamespace(to_dict=lambda: {"id": BUILD_ID, "status": "CREATED"})
        )


class StubOrchestrator:
    def __init__(self, *a, **k):
        pass

    async def run(self, *a, **k):
        return {"status": "stubbed"}


@pytest.fixture
def wf_env(tmp_path, monkeypatch):
    """Authenticated workflow-router client + recording adapter + stubbed seams."""

    def _make(*, sim_enabled=True, update_result=True, project_rows=None, query_exc=None):
        monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
        if sim_enabled:
            monkeypatch.setenv(sp.SIM_ENABLED_ENV, "true")
        else:
            monkeypatch.delenv(sp.SIM_ENABLED_ENV, raising=False)

        adapter = FakeAdapter(
            update_result=update_result, project_rows=project_rows, query_exc=query_exc
        )
        # The handler reaches db_provider two ways: `from app_factory import
        # db_provider` (create_generation_job, top-level methods) and the shared
        # core's lazy `from db.db_provider import db_provider` (.adapter). Patch
        # BOTH namespaces with one double exposing both shapes.
        provider = SimpleNamespace(
            adapter=adapter,
            create_generation_job=adapter.create_generation_job,
            get_model_config=AsyncMock(return_value=None),
            list_model_configs=AsyncMock(return_value=[]),
        )
        import app_factory
        import db.db_provider as dp_mod

        monkeypatch.setattr(app_factory, "db_provider", provider)
        monkeypatch.setattr(dp_mod, "db_provider", provider)
        monkeypatch.setattr(wf_mod, "session_manager", StubSessionManager())
        monkeypatch.setattr(wf_mod, "WorkflowOrchestrator", StubOrchestrator)
        monkeypatch.setattr(wf_mod, "write_session_owner_meta", lambda *a, **k: None)
        monkeypatch.setattr(
            wf_mod, "resolve_checkpoint_postgres_url", lambda: "postgresql://stub/db"
        )
        monkeypatch.setattr(wf_mod, "get_user_id", lambda u: u.get("uid", "uid-alice"))
        # Handler does `from main import global_broadcast` lazily; stub the module.
        monkeypatch.setitem(
            sys.modules, "main", SimpleNamespace(global_broadcast=None)
        )
        # Handler does `from modules.agent_executor.main import AgentExecutor` lazily.
        monkeypatch.setitem(
            sys.modules,
            "modules.agent_executor.main",
            SimpleNamespace(AgentExecutor=lambda: None),
        )
        # slowapi keeps an in-memory window per client IP; a fresh budget per
        # test keeps the 10/minute ceiling from tripping across the suite.
        wf_mod.limiter.reset()

        app = FastAPI()
        app.include_router(wf_mod.router)
        app.dependency_overrides[verify_access_token] = lambda: dict(USER)
        return SimpleNamespace(
            client=TestClient(app), adapter=adapter, tmp_path=tmp_path
        )

    return _make


def _start(env, project_id=None, **meta):
    body = {"prompt": "s3 demo bucket", "build_id": BUILD_ID}
    if project_id:
        body["project_id"] = project_id
    if meta:
        body["metadata"] = meta
    return env.client.post("/api/workflow/start", json=body)


# ---------------------------------------------------------------------------
# shared core: resolve_start_target
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mode,expected",
    [
        ("localstack", "floci"),
        ("LOCALSTACK ", "floci"),
        ("aws", "none"),
        ("offline", "none"),
        (None, "none"),
        ("", "none"),
    ],
)
def test_resolve_start_target_mapping(mode, expected, monkeypatch):
    monkeypatch.setenv(sp.SIM_ENABLED_ENV, "true")
    assert spm.resolve_start_target(mode) == expected


def test_resolve_start_target_rejects_unknown_mode(monkeypatch):
    monkeypatch.setenv(sp.SIM_ENABLED_ENV, "true")
    with pytest.raises(spm.SimPolicyValidationError) as ei:
        spm.resolve_start_target("gcp")
    assert ei.value.code == "UNSUPPORTED_DEPLOYMENT_MODE"
    assert ei.value.detail["supported_modes"] == ["aws", "localstack", "offline"]


def test_resolve_start_target_localstack_requires_sim_switch(monkeypatch):
    monkeypatch.delenv(sp.SIM_ENABLED_ENV, raising=False)
    with pytest.raises(spm.SimPolicyValidationError) as ei:
        spm.resolve_start_target("localstack")
    assert ei.value.code == "SIMULATION_NOT_ENABLED"
    assert ei.value.detail["required_env"] == sp.SIM_ENABLED_ENV


# ---------------------------------------------------------------------------
# shared core: write_sim_policy invariants
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_write_sim_policy_none_clears_profile(monkeypatch):
    adapter = FakeAdapter()
    import db.db_provider as dp

    monkeypatch.setattr(dp, "db_provider", SimpleNamespace(adapter=adapter))
    out = await spm.write_sim_policy("s1", "none", "transform")
    assert out == {"sim_target": "none", "sim_profile_id": None}
    assert adapter.last_update == {"sim_target": "none", "sim_profile_id": None}


@pytest.mark.asyncio
async def test_write_sim_policy_validates_before_touching_db(monkeypatch):
    adapter = FakeAdapter()
    import db.db_provider as dp

    monkeypatch.setattr(dp, "db_provider", SimpleNamespace(adapter=adapter))
    with pytest.raises(spm.SimPolicyValidationError):
        await spm.write_sim_policy("s1", "aws")
    assert adapter.updates == []


@pytest.mark.asyncio
async def test_write_sim_policy_missing_row(monkeypatch):
    class NoRow(FakeAdapter):
        async def get_generation_job(self, job_id):
            return None

    import db.db_provider as dp

    monkeypatch.setattr(dp, "db_provider", SimpleNamespace(adapter=NoRow()))
    with pytest.raises(spm.SimPolicyRowMissing):
        await spm.write_sim_policy("s1", "floci")


# ---------------------------------------------------------------------------
# shared core: resolve_project_deployment_mode (ST-3 layer, migration 051)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_project_mode_reads_stored_value(monkeypatch):
    adapter = FakeAdapter(project_rows=[{"deployment_mode": "localstack"}])
    import db.db_provider as dp

    monkeypatch.setattr(dp, "db_provider", SimpleNamespace(adapter=adapter))
    assert await spm.resolve_project_deployment_mode("proj-1") == "localstack"
    assert adapter.queries[0]["params"] == {"project_id": "proj-1"}


@pytest.mark.asyncio
async def test_resolve_project_mode_tolerates_positional_rows(monkeypatch):
    adapter = FakeAdapter(project_rows=[("offline",)])
    import db.db_provider as dp

    monkeypatch.setattr(dp, "db_provider", SimpleNamespace(adapter=adapter))
    assert await spm.resolve_project_deployment_mode("proj-1") == "offline"


@pytest.mark.asyncio
async def test_resolve_project_mode_missing_column_degrades_to_none(monkeypatch):
    adapter = FakeAdapter(query_exc=RuntimeError('column "deployment_mode" does not exist'))
    import db.db_provider as dp

    monkeypatch.setattr(dp, "db_provider", SimpleNamespace(adapter=adapter))
    assert await spm.resolve_project_deployment_mode("proj-1") is None


@pytest.mark.asyncio
async def test_resolve_project_mode_no_adapter_degrades_to_none(monkeypatch):
    import db.db_provider as dp

    monkeypatch.setattr(dp, "db_provider", SimpleNamespace(adapter=None))
    assert await spm.resolve_project_deployment_mode("proj-1") is None


@pytest.mark.asyncio
async def test_resolve_project_mode_unknown_project_degrades_to_none(monkeypatch):
    adapter = FakeAdapter(project_rows=[])
    import db.db_provider as dp

    monkeypatch.setattr(dp, "db_provider", SimpleNamespace(adapter=adapter))
    assert await spm.resolve_project_deployment_mode("nope") is None


# ---------------------------------------------------------------------------
# workflow start router integration (the UI path)
# ---------------------------------------------------------------------------


def test_workflow_start_localstack_writes_floci_intent(wf_env):
    env = wf_env(sim_enabled=True)
    resp = _start(env, deploymentMode="localstack")
    assert resp.status_code == 200, resp.text
    assert env.adapter.created[0]["job_id"] == BUILD_ID
    assert env.adapter.last_update == {
        "sim_target": "floci",
        "sim_profile_id": None,
    }


def test_workflow_start_aws_writes_none_intent(wf_env):
    env = wf_env(sim_enabled=True)
    resp = _start(env, deploymentMode="aws")
    assert resp.status_code == 200, resp.text
    assert env.adapter.last_update == {"sim_target": "none", "sim_profile_id": None}


def test_workflow_start_offline_writes_none_intent(wf_env):
    env = wf_env(sim_enabled=True)
    resp = _start(env, deploymentMode="offline")
    assert resp.status_code == 200, resp.text
    assert env.adapter.last_update == {"sim_target": "none", "sim_profile_id": None}


def test_workflow_start_without_mode_defaults_none(wf_env):
    env = wf_env(sim_enabled=True)
    resp = _start(env)  # no metadata at all
    assert resp.status_code == 200, resp.text
    assert env.adapter.last_update == {"sim_target": "none", "sim_profile_id": None}


def test_workflow_start_localstack_sim_disabled_is_explicit_error(wf_env):
    env = wf_env(sim_enabled=False)
    resp = _start(env, deploymentMode="localstack")
    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert detail["code"] == "SIMULATION_NOT_ENABLED"
    assert detail["required_env"] == sp.SIM_ENABLED_ENV
    # Fail-fast: nothing was persisted.
    assert env.adapter.created == []
    assert env.adapter.updates == []


def test_workflow_start_unknown_mode_is_explicit_error(wf_env):
    env = wf_env(sim_enabled=True)
    resp = _start(env, deploymentMode="gcp")
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["code"] == "UNSUPPORTED_DEPLOYMENT_MODE"
    assert env.adapter.created == []


def test_workflow_start_floci_persist_failure_refuses_start(wf_env):
    env = wf_env(sim_enabled=True, update_result=False)
    resp = _start(env, deploymentMode="localstack")
    assert resp.status_code == 500, resp.text
    assert resp.json()["detail"]["code"] == "SIM_POLICY_PERSIST_FAILED"


def test_workflow_start_none_persist_failure_is_benign(wf_env):
    # 'none' is the column default: a declined write degrades to a warning,
    # the start still succeeds (matches the create-block tolerance, R7).
    env = wf_env(sim_enabled=True, update_result=False)
    resp = _start(env, deploymentMode="aws")
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# project-resolution priority (supervisor decision: project ▸ request ▸ 'aws')
# ---------------------------------------------------------------------------


def test_project_mode_wins_over_request_localstack(wf_env):
    env = wf_env(
        sim_enabled=True, project_rows=[{"deployment_mode": "localstack"}]
    )
    resp = _start(env, project_id="proj-1", deploymentMode="aws")
    assert resp.status_code == 200, resp.text
    assert env.adapter.last_update == {
        "sim_target": "floci",
        "sim_profile_id": None,
    }


def test_project_mode_wins_over_request_aws_beats_requested_localstack(wf_env):
    env = wf_env(sim_enabled=True, project_rows=[{"deployment_mode": "aws"}])
    resp = _start(env, project_id="proj-1", deploymentMode="localstack")
    assert resp.status_code == 200, resp.text
    assert env.adapter.last_update == {"sim_target": "none", "sim_profile_id": None}


def test_missing_project_row_falls_back_to_request_mode(wf_env):
    env = wf_env(sim_enabled=True, project_rows=[])  # project not found
    resp = _start(env, project_id="ghost", deploymentMode="localstack")
    assert resp.status_code == 200, resp.text
    assert env.adapter.last_update == {
        "sim_target": "floci",
        "sim_profile_id": None,
    }


def test_missing_column_falls_back_to_request_mode(wf_env):
    # Pre-migration database (ST-3 absent): tolerate and use the request mode.
    env = wf_env(
        sim_enabled=True,
        query_exc=RuntimeError('column "deployment_mode" does not exist'),
    )
    resp = _start(env, project_id="proj-1", deploymentMode="localstack")
    assert resp.status_code == 200, resp.text
    assert env.adapter.last_update == {
        "sim_target": "floci",
        "sim_profile_id": None,
    }


def test_metadata_project_id_is_consulted_too(wf_env):
    env = wf_env(
        sim_enabled=True, project_rows=[{"deployment_mode": "localstack"}]
    )
    # project_id supplied via metadata instead of the top-level field
    resp2 = env.client.post(
        "/api/workflow/start",
        json={
            "prompt": "s3 demo bucket",
            "build_id": "st4-build-meta-proj",
            "metadata": {"deploymentMode": "aws", "project_id": "proj-meta"},
        },
    )
    assert resp2.status_code == 200, resp2.text
    assert env.adapter.last_update == {
        "sim_target": "floci",
        "sim_profile_id": None,
    }
    assert env.adapter.queries[-1]["params"] == {"project_id": "proj-meta"}
