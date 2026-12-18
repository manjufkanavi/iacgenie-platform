# SPDX-License-Identifier: MPL-2.0
"""Integration tests for the CM deployment-sandbox endpoints (card t_59680610).

FastAPI TestClient over routers.cm with every external seam mocked:
resolve_policy, apply_guard, spawn/render/run_stream/teardown in cm_runner and
cm_sim_profiles. No docker, no database, no network - the endpoints are proven
against their CONTRACT (status codes, watermark fields, report shape), which is
exactly what the frontend consumes.

Auth/adapter wiring follows tests/unit/test_projects_cm_sandbox_drift.py.
"""

import sys
import types
from pathlib import Path
from typing import Any, Dict, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

import routers.cm as cm_mod  # noqa: E402
from middleware.auth_middleware import verify_token  # noqa: E402
from services import cm_runner, cm_sim_profiles  # noqa: E402

ALICE = {"uid": "uid-alice", "role": "admin", "email": "alice@example.com"}


class FakeAdapter:
    """In-memory stand-in: bindings list + run insert/update bookkeeping."""

    def __init__(self) -> None:
        self.bindings: list = [
            {
                "id": "b1",
                "project_id": "p1",
                "name": "nginx-binding",
                "cm_type": "ansible",
                "inventory": {},
                "config": {"playbook_content": "---\n- hosts: all\n"},
                "secret_ref": None,
                "enabled": True,
                "repo_url": None,
                "repo_branch": None,
                "repo_subdir": None,
                "inventory_mode": None,
                "created_by": "uid-alice",
                "created_at": None,
                "updated_at": None,
            }
        ]
        self.runs: list = []
        self.finish_calls: list = []

    async def execute_query(self, sql: str, params: Dict[str, Any] = None):
        if "FROM cm_bindings" in sql:
            return [b for b in self.bindings if b["enabled"]]
        if "FROM cm_runs" in sql:
            return self.runs[-1:] if self.runs else []
        return []

    async def execute_command(self, sql: str, params: Dict[str, Any] = None):
        if "INSERT INTO cm_runs" in sql:
            run = {"id": params["id"], "project_id": params["project_id"],
                   "binding_id": params["binding_id"], "kind": params["kind"],
                   "mechanism": params.get("mechanism"), "status": params["status"],
                   "image": None, "exit_code": None, "summary": {},
                   "celery_task_id": None, "error": None, "created_by": params["created_by"],
                   "started_at": None, "finished_at": None, "created_at": None}
            self.runs.append(run)
            return [run]
        if "UPDATE cm_runs" in sql:
            self.finish_calls.append(dict(params))
            for run in self.runs:
                if run["id"] == params.get("run_id"):
                    run.update({k: v for k, v in params.items() if k != "run_id"})
            return []
        return []


def make_policy(**overrides) -> cm_sim_profiles.CmSimPolicy:
    base = dict(project_id="p1", cm_tool="ansible", enabled=True,
                profile="container-native", node_count=2, image=None)
    base.update(overrides)
    return cm_sim_profiles.CmSimPolicy(**base)


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch):
    adapter = FakeAdapter()

    async def fake_verify_access_token(request):
        return dict(ALICE)

    app = FastAPI()
    # Patch the adapter seam BEFORE include_router: FastAPI snapshots Depends()
    # defaults at router-inclusion time, so monkeypatching cm_mod.get_cm_adapter
    # afterwards would not reach the endpoint signatures.
    import db.db_provider as db_provider_mod

    monkeypatch.setattr(db_provider_mod, "db_provider", types.SimpleNamespace(adapter=adapter))
    app.include_router(cm_mod.router)
    app.dependency_overrides[verify_token] = lambda: dict(ALICE)
    monkeypatch.setattr(cm_mod, "verify_access_token", fake_verify_access_token)

    # --- seam: simulation policy -------------------------------------------
    state = {"policy": make_policy(), "refuse": False}

    async def fake_resolve_policy(project_id):
        if state["policy"] is None:
            raise ValueError("no policy")
        return state["policy"]

    def fake_apply_guard(session_id, policy, operation):
        if state["refuse"]:
            raise cm_sim_profiles.SimPolicyRefused("profile refuses converge")

    monkeypatch.setattr(cm_sim_profiles, "resolve_policy", fake_resolve_policy)
    monkeypatch.setattr(cm_sim_profiles, "apply_guard", fake_apply_guard)

    # --- seam: runner -------------------------------------------------------
    spawned = {"names": ["iacgenie-sandbox-p1-x-0", "iacgenie-sandbox-p1-x-1"]}
    streams = {"converge": {"exit_code": 0, "timed_out": False, "output_tail": "ok: [host]"},
               "verify": {"exit_code": 0, "timed_out": False, "output_tail": "changed=0"}}
    calls = {"spawn": [], "render": [], "stream": [], "teardown": []}

    def fake_spawn(session_id, policy):
        calls["spawn"].append((session_id, policy))
        return list(spawned["names"])

    def fake_render(session_id, policy, project_id=None, playbooks=None):
        calls["render"].append({"session": session_id, "playbooks": playbooks})
        return Path("/tmp/iacgenie-test-workspace")

    def fake_run_stream(image, argv, cwd, env=None, timeout_seconds=300, on_line=None):
        stage = "verify" if "--check" in argv or "show" in argv or "noop" in argv else "converge"
        calls["stream"].append({"image": image, "argv": list(argv), "stage": stage})
        return dict(streams[stage])

    async def fake_teardown(session_id):
        calls["teardown"].append(session_id)
        return len(spawned["names"])

    monkeypatch.setattr(cm_runner, "spawn_node_containers", fake_spawn)
    monkeypatch.setattr(cm_runner, "render_sandbox_workspace", fake_render)
    monkeypatch.setattr(cm_runner, "run_stream", fake_run_stream)
    monkeypatch.setattr(cm_runner, "teardown_sandbox_nodes", fake_teardown)
    monkeypatch.setattr(cm_runner, "docker_binary", lambda: None)  # no docker in tests

    http = TestClient(app, raise_server_exceptions=False)
    return http, adapter, state, calls, streams


# --- deploy -------------------------------------------------------------------

def test_deploy_happy_path_returns_202_with_watermark(client) -> None:
    http, adapter, _state, calls, _streams = client
    resp = http.post("/api/cm/p1/sandbox/deploy", json={"node_count": 2})
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["sim"] is True
    assert "SIMULATED" in body["watermark"]
    assert body["session_id"].startswith("sandbox-p1-")
    assert body["containers"] == ["iacgenie-sandbox-p1-x-0", "iacgenie-sandbox-p1-x-1"]
    assert body["converge"]["exit_code"] == 0
    assert body["verify"]["exit_code"] == 0
    assert body["report"]["profile"] == "container-native"
    assert body["report"]["fidelity"] == "high"
    assert body["run_id"]
    # both stages ran against the rendered workspace
    stages = [c["stage"] for c in calls["stream"]]
    assert "converge" in stages and "verify" in stages
    # binding playbook content was forwarded to the renderer
    assert calls["render"][0]["playbooks"]["ansible"]["site.yml"] == "---\n- hosts: all\n"


def test_deploy_refused_when_policy_disabled(client) -> None:
    http, _adapter, state, _calls, _streams = client
    state["policy"] = make_policy(enabled=False)
    resp = http.post("/api/cm/p1/sandbox/deploy", json={})
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "SANDBOX_DISABLED"


def test_deploy_refused_by_guard_for_non_mutating_profile(client) -> None:
    http, _adapter, state, _calls, _streams = client
    state["refuse"] = True
    resp = http.post("/api/cm/p1/sandbox/deploy", json={})
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "SIM_POLICY_REFUSED"


def test_deploy_invalid_node_count_rejected(client) -> None:
    http, _adapter, _state, _calls, _streams = client
    resp = http.post("/api/cm/p1/sandbox/deploy", json={"node_count": 99})
    assert resp.status_code == 422


def test_deploy_no_playbook_conflict(client, monkeypatch) -> None:
    http, adapter, _state, _calls, _streams = client
    # strip the inline playbook from the binding AND send none in the body
    adapter.bindings[0]["config"] = {}
    resp = http.post("/api/cm/p1/sandbox/deploy", json={})
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "NO_PLAYBOOK"


def test_deploy_explicit_playbooks_win(client) -> None:
    http, _adapter, _state, calls, _streams = client
    resp = http.post("/api/cm/p1/sandbox/deploy",
                     json={"playbooks": {"site.yml": "- hosts: sandbox"}})
    assert resp.status_code == 202
    assert calls["render"][0]["playbooks"]["ansible"]["site.yml"] == "- hosts: sandbox"


# --- status ---------------------------------------------------------------------

def test_status_returns_policy_and_empty_containers_without_docker(client) -> None:
    http, _adapter, _state, _calls, _streams = client
    resp = http.get("/api/cm/p1/sandbox/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["policy"]["enabled"] is True
    assert body["policy"]["profile"] == "container-native"
    assert body["containers"] == []  # docker_binary mocked to None
    assert body["sim"] is True


# --- teardown --------------------------------------------------------------------

def test_teardown_by_session_returns_removed_count(client) -> None:
    http, _adapter, _state, calls, _streams = client
    resp = http.delete("/api/cm/p1/sandbox", params={"session_id": "sandbox-p1-abc"})
    assert resp.status_code == 200
    assert resp.json()["removed"] == 2
    assert calls["teardown"] == ["sandbox-p1-abc"]


def test_teardown_all_sessions_sweeps_by_prefix(client) -> None:
    http, _adapter, _state, _calls, _streams = client
    # docker_binary is None -> sweep degrades gracefully to zero removed
    resp = http.delete("/api/cm/p1/sandbox")
    assert resp.status_code == 200
    assert resp.json()["removed"] == 0


# --- logs -------------------------------------------------------------------------

def test_logs_returns_tail_for_persisted_run(client) -> None:
    http, adapter, _state, _calls, _streams = client
    deploy = http.post("/api/cm/p1/sandbox/deploy", json={})
    run_id = deploy.json()["run_id"]
    resp = http.get(f"/api/cm/p1/sandbox/logs/{run_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["run_id"] == run_id
    assert body["sim"] is True


def test_logs_unknown_run_is_404(client) -> None:
    http, _adapter, _state, _calls, _streams = client
    resp = http.get("/api/cm/p1/sandbox/logs/nope")
    assert resp.status_code == 404