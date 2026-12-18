# SPDX-License-Identifier: MPL-2.0
"""Integration tests for the CM deployment-sandbox endpoints (card t_59680610).

FastAPI TestClient over routers.cm with every external seam mocked:
resolve_policy, apply_guard, spawn/render/exec/teardown in cm_runner and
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
                profile="container-native", node_count=1, image=None)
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
    # converge-in-node: ONE throwaway node (card t_a24f8311), converge+verify
    # exec INSIDE it via cm_runner.sandbox_exec. Sandbox verify RE-RUNS the
    # converge command (idempotent proof), so stages are told apart by CALL
    # ORDER (first exec = converge, second = verify), not by argv content.
    spawned = {"names": ["iacgenie-sandbox-p1-x-0"]}
    streams = {"converge": {"exit_code": 0, "timed_out": False, "output_tail": "ok: [host]"},
               "verify": {"exit_code": 0, "timed_out": False, "output_tail": "changed=0"}}
    calls = {"spawn": [], "render": [], "exec": [], "teardown": []}

    def fake_spawn(session_id, policy, workspace=None):
        calls["spawn"].append({"session": session_id, "policy": policy, "workspace": workspace})
        return list(spawned["names"])

    def fake_render(session_id, policy, project_id=None, playbooks=None):
        calls["render"].append({"session": session_id, "playbooks": playbooks})
        return Path("/tmp/iacgenie-test-workspace")

    def fake_sandbox_exec(container_name, argv, timeout_seconds=300, user=None):
        stage = "converge" if len(calls["exec"]) == 0 else "verify"
        calls["exec"].append({
            "container": container_name, "argv": list(argv), "stage": stage,
            "timeout_seconds": timeout_seconds, "user": user,
        })
        return dict(streams[stage])

    async def fake_teardown(session_id):
        calls["teardown"].append(session_id)
        return len(spawned["names"])

    monkeypatch.setattr(cm_runner, "spawn_node_containers", fake_spawn)
    monkeypatch.setattr(cm_runner, "render_sandbox_workspace", fake_render)
    monkeypatch.setattr(cm_runner, "sandbox_exec", fake_sandbox_exec)
    monkeypatch.setattr(cm_runner, "teardown_sandbox_nodes", fake_teardown)
    monkeypatch.setattr(cm_runner, "docker_binary", lambda: None)  # no docker in tests

    http = TestClient(app, raise_server_exceptions=False)
    return http, adapter, state, calls, streams


# --- deploy -------------------------------------------------------------------

def test_deploy_happy_path_returns_202_with_watermark(client) -> None:
    http, adapter, _state, calls, _streams = client
    resp = http.post("/api/cm/p1/sandbox/deploy", json={})
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["sim"] is True
    assert "SIMULATED" in body["watermark"]
    assert body["session_id"].startswith("sandbox-p1-")
    assert body["containers"] == ["iacgenie-sandbox-p1-x-0"]  # single-node topology
    assert body["topology"] == "converge-in-node"
    assert body["node"] == "iacgenie-sandbox-p1-x-0"
    assert body["converge"]["exit_code"] == 0
    assert body["verify"]["exit_code"] == 0
    assert body["report"]["profile"] == "container-native"
    assert body["report"]["fidelity"] == "high"
    assert body["run_id"]
    # both stages exec'd INSIDE the one node container, as root
    node = body["containers"][0]
    assert [(c["stage"], c["container"], c["user"]) for c in calls["exec"]] == [
        ("converge", node, "root"), ("verify", node, "root"),
    ]
    # the node was spawned with the rendered workspace mounted
    assert calls["spawn"][0]["workspace"] == Path("/tmp/iacgenie-test-workspace")
    # binding playbook content was forwarded to the renderer
    assert calls["render"][0]["playbooks"]["ansible"]["site.yml"] == "---\n- hosts: all\n"


def test_deploy_chef_tool_converges_in_node(client) -> None:
    # Converge-in-node wires ALL THREE tools locally (card t_a24f8311); chef is
    # no longer refused - it converges recipe.rb inside its sandbox node.
    http, _adapter, state, calls, _streams = client
    state["policy"] = make_policy(cm_tool="chef")
    resp = http.post("/api/cm/p1/sandbox/deploy", json={})
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["sim"] is True
    # chef converge runs recipe.rb (chef-apply) as root inside the one node
    assert any(c["argv"][:2] == ["chef-apply", "recipe.rb"] for c in calls["exec"])
    assert all(c["user"] == "root" for c in calls["exec"])


def test_deploy_unknown_tool_refused_topology_not_wired(client) -> None:
    http, _adapter, state, _calls, _streams = client
    state["policy"] = make_policy(cm_tool="cfengine")
    resp = http.post("/api/cm/p1/sandbox/deploy", json={})
    assert resp.status_code == 501
    assert resp.json()["detail"]["code"] == "TOPOLOGY_NOT_WIRED"


def test_deploy_multi_node_refused_single_node_topology(client) -> None:
    http, _adapter, _state, _calls, _streams = client
    resp = http.post("/api/cm/p1/sandbox/deploy", json={"node_count": 2})
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "SINGLE_NODE_TOPOLOGY"


def test_deploy_custom_image_refused_pinned_node_image(client) -> None:
    http, _adapter, _state, _calls, _streams = client
    resp = http.post("/api/cm/p1/sandbox/deploy", json={"image": "ubuntu:24.04"})
    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "PINNED_NODE_IMAGE"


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


def test_deploy_no_playbook_falls_back_to_default_manifest(client, monkeypatch) -> None:
    http, adapter, _state, calls, _streams = client
    # strip the inline playbook from the binding AND send none in the body ->
    # the tool's DEFAULT sandbox nginx manifest must be used (never a 409 for
    # a supported tool; the sandbox always has something honest to converge).
    adapter.bindings[0]["config"] = {}
    resp = http.post("/api/cm/p1/sandbox/deploy", json={})
    assert resp.status_code == 202, resp.text
    rendered = calls["render"][0]["playbooks"]["ansible"]
    assert "site.yml" in rendered
    assert "nginx" in rendered["site.yml"]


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
    assert resp.json()["removed"] == 1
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
    # The deployed tails must SURVIVE persistence - the first live E2E proved
    # an endpoint can answer 200 with an empty tail when its SELECT list omits
    # the column (the FakeAdapter hides that; the contract pin below cannot).
    assert "ok: [host]" in body["log_tail"]
    assert "changed=0" in body["log_tail"]


def test_get_run_sql_selects_log_tail() -> None:
    """Contract pin: sandbox_logs reads log_tail via row_to_dict - if
    _GET_RUN_SQL stops selecting the column, every response silently degrades
    to an empty tail (real bug behind the first live E2E of card t_a24f8311)."""
    assert "log_tail" in cm_mod._GET_RUN_SQL  # noqa: SLF001


def test_logs_unknown_run_is_404(client) -> None:
    http, _adapter, _state, _calls, _streams = client
    resp = http.get("/api/cm/p1/sandbox/logs/nope")
    assert resp.status_code == 404


# --- node enumeration (status / teardown sweep) --------------------------------
# Deploy mints a RANDOM session suffix per call (sandbox-<pid>-<hex8>), so an
# exact iacgenie-session label filter can never match - status and the
# teardown sweep enumerate role-labelled nodes and match the project's NAME
# pattern client-side (card t_a24f8311 follow-up fix).

_MATCHING_ROW = "iacgenie-sandbox-sandbox-p1-aabbccdd-0\timg:1\tUp 2 seconds"
_OTHER_PROJECT_ROW = "iacgenie-sandbox-sandbox-p2-aabbccdd-0\timg:2\tUp 1 second"
_BAD_SUFFIX_ROW = "iacgenie-sandbox-sandbox-p1-zzzzzzzz-0\timg:3\tUp"
_FOREIGN_ROW = "some-other-container\timg:4\tUp"


def _fake_docker_run(stdout_lines: list, removed: list):
    """subprocess.run double: 'ps' returns the rows, 'rm -f' records names."""

    def fake_run(command, **kwargs):
        args = [str(c) for c in command]
        if len(args) >= 2 and args[1] == "ps":
            assert "-a" in args, "enumeration must include exited nodes"
            return types.SimpleNamespace(stdout="\n".join(stdout_lines) + "\n", returncode=0)
        if len(args) >= 3 and args[1] == "rm":
            removed.extend(a for a in args[2:] if not a.startswith("-"))
            return types.SimpleNamespace(stdout="", returncode=0)
        raise AssertionError(f"unexpected docker argv: {args}")

    return fake_run


def test_status_lists_only_this_project_nodes(client, monkeypatch) -> None:
    http, _adapter, _state, _calls, _streams = client
    monkeypatch.setattr(cm_runner, "docker_binary", lambda: "/fake/docker")
    monkeypatch.setattr(
        "subprocess.run",
        _fake_docker_run([_MATCHING_ROW, _OTHER_PROJECT_ROW, _BAD_SUFFIX_ROW, _FOREIGN_ROW], []),
    )
    resp = http.get("/api/cm/p1/sandbox/status")
    assert resp.status_code == 200
    containers = resp.json()["containers"]
    assert containers == [{
        "name": "iacgenie-sandbox-sandbox-p1-aabbccdd-0",
        "image": "img:1",
        "status": "Up 2 seconds",
    }]


def test_teardown_sweep_removes_only_this_project_nodes(client, monkeypatch) -> None:
    http, _adapter, _state, _calls, _streams = client
    removed: list = []
    monkeypatch.setattr(cm_runner, "docker_binary", lambda: "/fake/docker")
    monkeypatch.setattr(
        "subprocess.run",
        _fake_docker_run([_MATCHING_ROW, _OTHER_PROJECT_ROW, _BAD_SUFFIX_ROW, _FOREIGN_ROW], removed),
    )
    resp = http.delete("/api/cm/p1/sandbox")
    assert resp.status_code == 200
    assert resp.json()["removed"] == 1
    assert removed == ["iacgenie-sandbox-sandbox-p1-aabbccdd-0"]


def test_node_name_pattern_is_exact_and_injection_safe() -> None:
    pattern = cm_mod._sandbox_node_name_pattern("p1")  # noqa: SLF001 - contract under test
    assert pattern.match("iacgenie-sandbox-sandbox-p1-aabbccdd-0")
    assert pattern.match("iacgenie-sandbox-sandbox-p1-deadbeef-9")
    # other projects, wrong suffix shapes, and regex-metachar pids never leak
    assert not pattern.match("iacgenie-sandbox-sandbox-p2-aabbccdd-0")
    assert not pattern.match("iacgenie-sandbox-sandbox-p1-aabbccdd")  # no index
    assert not pattern.match("iacgenie-sandbox-sandbox-p1-AABBCCDD-0")  # non-lowercase hex
    assert not pattern.match("iacgenie-sandbox-sandbox-p11-aabbccdd-0")  # pid prefix collision
    evil = cm_mod._sandbox_node_name_pattern(".*")  # noqa: SLF001
    assert evil.match("iacgenie-sandbox-sandbox-.*-aabbccdd-0")  # literal dots only
    assert not evil.match("iacgenie-sandbox-sandbox-Xaabbccdd-0")