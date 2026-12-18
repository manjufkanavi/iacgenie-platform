# SPDX-License-Identifier: MPL-2.0
"""Unit tests for the sandbox lifecycle in services.cm_runner (kanban t_a4c75c79).

Docker is NOT available here and must never be started: every spawn/teardown
path is exercised against doubles for ``subprocess.run`` / the docker binary
discovery, so the assertions are about the COMMAND WE WOULD HAVE BUILT and the
FILES WE WOULD HAVE WRITTEN - exactly the doctrine tests/unit/test_cm_runner.py
establishes for the binding runner.

Covered:
  * ``spawn_node_containers``: argv shape (--name, --label pairs, image,
    ``sleep infinity``), name-conflict surfacing, missing-docker refusal;
  * ``render_sandbox_workspace``: per-tool inventory filename + parseable
    content (ini/json/yaml), optional playbook materialisation, unsafe-id
    rejection;
  * ``teardown_sandbox_nodes``: delegation to cm_sim_profiles.teardown_targets
    and fault-swallowing;
  * ``sandbox_argv``: the shared converge/verify table vectors per tool.

Run with::

    cd platform/backend && python3 -m pytest tests/test_cm_runner_sandbox.py -q
"""

import json
import sys
from pathlib import Path
from typing import Any, List
from unittest import mock

import pytest
import yaml

BACKEND_ROOT = Path(__file__).resolve().parents[1]  # platform/backend
sys.path.insert(0, str(BACKEND_ROOT))

from services import cm_runner  # noqa: E402
from services import cm_sim_profiles  # noqa: E402
from services.cm_runner import (  # noqa: E402
    CmBindingRejected,
    CmRuntimeError,
    render_sandbox_workspace,
    sandbox_argv,
    spawn_node_containers,
    teardown_sandbox_nodes,
)

FAKE_DOCKER = "/fake/bin/docker"
SESSION_ID = "sess-abc123"


def _policy(tool: str = "ansible", count: int = 2, **kwargs: Any) -> cm_sim_profiles.CmSimPolicy:
    return cm_sim_profiles.CmSimPolicy(
        project_id="proj-1",
        cm_tool=tool,
        enabled=True,
        profile="container-native",
        node_count=count,
        image=kwargs.pop("image", None),
        **kwargs,
    )


class _FakeCompleted:
    """Stand-in for ``subprocess.CompletedProcess``."""

    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


# ---------------------------------------------------------------------------
# spawn_node_containers
# ---------------------------------------------------------------------------


def test_spawn_builds_correct_docker_argv():
    policy = _policy("ansible", count=2)
    calls: List[List[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        assert kwargs.get("shell", False) is False  # argv-only invariant
        return _FakeCompleted(returncode=0, stdout="containerid\n")

    with mock.patch.object(cm_runner, "docker_binary", return_value=FAKE_DOCKER), \
            mock.patch.object(cm_runner.subprocess, "run", side_effect=fake_run):
        names = spawn_node_containers(SESSION_ID, policy)

    assert names == [
        f"{cm_sim_profiles.TARGET_NAME_PREFIX}{SESSION_ID}-0",
        f"{cm_sim_profiles.TARGET_NAME_PREFIX}{SESSION_ID}-1",
    ]
    # call 0 is the fail-before-partial-spawn image preflight; calls 1-2 are runs
    assert calls[0] == [FAKE_DOCKER, "image", "inspect", "ubuntu:24.04"]
    assert len(calls) == 3
    for offset, argv in enumerate(calls[1:]):
        name = names[offset]
        assert argv == [
            FAKE_DOCKER,
            "run",
            "-d",
            "--name", name,
            "--label", f"iacgenie-session={SESSION_ID}",
            "--label", "iacgenie-role=node",
            "ubuntu:24.04",  # DEFAULT_IMAGE_BY_TOOL['ansible']
            "sleep",
            "infinity",
        ]


def test_spawn_mounts_workspace_when_given():
    policy = _policy("ansible", count=1)
    calls: List[List[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        return _FakeCompleted(returncode=0)

    with mock.patch.object(cm_runner, "docker_binary", return_value=FAKE_DOCKER), \
            mock.patch.object(cm_runner.subprocess, "run", side_effect=fake_run):
        spawn_node_containers(SESSION_ID, policy, workspace=Path("/ws/x"))

    run_argv = calls[-1]
    image_index = run_argv.index("ubuntu:24.04")
    # mount flags sit between the labels and the image
    assert run_argv[image_index - 4:image_index] == [
        "-v", "/ws/x:/workspace", "-w", "/workspace",
    ]


def test_spawn_without_workspace_omits_mount_flags():
    policy = _policy("ansible", count=1)
    calls: List[List[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        return _FakeCompleted(returncode=0)

    with mock.patch.object(cm_runner, "docker_binary", return_value=FAKE_DOCKER), \
            mock.patch.object(cm_runner.subprocess, "run", side_effect=fake_run):
        spawn_node_containers(SESSION_ID, policy)

    run_argv = calls[-1]
    assert "-v" not in run_argv and "-w" not in run_argv


def test_spawn_preflights_image_before_any_run():
    policy = _policy("ansible", count=2)
    order: List[str] = []

    def fake_run(argv, **kwargs):
        order.append(argv[1] if argv[1] != "image" else "image-inspect")
        return _FakeCompleted(returncode=0)

    with mock.patch.object(cm_runner, "docker_binary", return_value=FAKE_DOCKER), \
            mock.patch.object(cm_runner.subprocess, "run", side_effect=fake_run):
        spawn_node_containers(SESSION_ID, policy)

    assert order[0] == "image-inspect"
    assert order.count("run") == 2  # every run happens strictly after the probe


def test_spawn_preflight_failure_raises_before_spawning():
    policy = _policy("ansible", count=2)
    calls: List[List[str]] = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        if argv[1] == "image":
            return _FakeCompleted(returncode=1, stderr="No such image")
        return _FakeCompleted(returncode=0)

    with mock.patch.object(cm_runner, "docker_binary", return_value=FAKE_DOCKER), \
            mock.patch.object(cm_runner.subprocess, "run", side_effect=fake_run):
        with pytest.raises(CmRuntimeError, match="not available locally"):
            spawn_node_containers(SESSION_ID, policy)

    assert len(calls) == 1  # refused BEFORE any container creation


def test_spawn_uses_policy_image_when_set():
    policy = _policy("chef", count=1, image="chef/chef:19.0")
    seen: List[List[str]] = []

    def fake_run(argv, **kwargs):
        seen.append(list(argv))
        return _FakeCompleted(returncode=0)

    with mock.patch.object(cm_runner, "docker_binary", return_value=FAKE_DOCKER), \
            mock.patch.object(cm_runner.subprocess, "run", side_effect=fake_run):
        spawn_node_containers(SESSION_ID, policy)

    # the run call is the LAST call (seen[0] is the image preflight probe);
    # image slot sits right after the last --label pair, before 'sleep'
    assert "chef/chef:19.0" in seen[-1]
    assert seen[-1][-2:] == ["sleep", "infinity"]


def test_spawn_raises_when_docker_missing():
    with mock.patch.object(cm_runner, "docker_binary", return_value=None):
        with pytest.raises(CmRuntimeError, match="docker CLI not found"):
            spawn_node_containers(SESSION_ID, _policy())


def test_spawn_surfaces_docker_failure_as_runtime_error():
    def fake_run(argv, **kwargs):
        if argv[1] == "image":
            return _FakeCompleted(returncode=0)  # preflight passes
        return _FakeCompleted(
            returncode=125,
            stderr=(
                'docker: Error response from daemon: Conflict. The container name '
                f'"{argv[argv.index("--name") + 1]}" is already in use'
            ),
        )

    with mock.patch.object(cm_runner, "docker_binary", return_value=FAKE_DOCKER), \
            mock.patch.object(cm_runner.subprocess, "run", side_effect=fake_run):
        with pytest.raises(CmRuntimeError) as excinfo:
            spawn_node_containers(SESSION_ID, _policy(count=1))

    message = str(excinfo.value)
    conflict_name = f"{cm_sim_profiles.TARGET_NAME_PREFIX}{SESSION_ID}-0"
    assert conflict_name in message
    assert "ALREADY EXISTS" in message  # clear conflict diagnosis, not silent reuse


def test_spawn_surfaces_generic_docker_failure():
    def fake_run(argv, **kwargs):
        if argv[1] == "image":
            return _FakeCompleted(returncode=0)  # preflight passes
        return _FakeCompleted(returncode=1, stderr="Cannot connect to the Docker daemon")

    with mock.patch.object(cm_runner, "docker_binary", return_value=FAKE_DOCKER), \
            mock.patch.object(cm_runner.subprocess, "run", side_effect=fake_run):
        with pytest.raises(CmRuntimeError, match="failed to start"):
            spawn_node_containers(SESSION_ID, _policy(count=1))


# ---------------------------------------------------------------------------
# render_sandbox_workspace
# ---------------------------------------------------------------------------


def test_render_sandbox_workspace_ansible_ini(tmp_path, monkeypatch):
    monkeypatch.setenv("CM_WORKSPACE_ROOT", str(tmp_path / "wsroot"))
    workspace = render_sandbox_workspace(SESSION_ID, _policy("ansible", count=2))

    assert workspace == tmp_path / "wsroot" / "sandbox" / SESSION_ID
    inventory = workspace / "inventory.ini"
    assert inventory.is_file()

    # Ansible INI with inline host vars is not configparser-shaped; parse the
    # [managed] group the way ansible itself reads it: one host per line.
    lines = inventory.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "[managed]"
    hosts = {}
    for line in lines[1:]:
        if not line.strip():
            continue
        tokens = line.split()
        hosts[tokens[0]] = tokens[1:]
    expected_names = [
        f"{cm_sim_profiles.TARGET_NAME_PREFIX}{SESSION_ID}-{i}" for i in range(2)
    ]
    assert sorted(hosts) == sorted(expected_names)
    for name in expected_names:
        assert hosts[name] == ["ansible_connection=local"]


def test_render_sandbox_workspace_chef_attributes_json(tmp_path, monkeypatch):
    monkeypatch.setenv("CM_WORKSPACE_ROOT", str(tmp_path / "wsroot"))
    workspace = render_sandbox_workspace(SESSION_ID, _policy("chef", count=2))

    attributes = workspace / "attributes.json"
    assert attributes.is_file()
    payload = json.loads(attributes.read_text(encoding="utf-8"))
    node_names = [node["name"] for node in payload["iacgenie"]["nodes"]]
    assert node_names == [
        f"{cm_sim_profiles.TARGET_NAME_PREFIX}{SESSION_ID}-{i}" for i in range(2)
    ]
    assert payload["iacgenie"]["cm_tool"] == "chef"


def test_render_sandbox_workspace_puppet_inventory_yaml(tmp_path, monkeypatch):
    monkeypatch.setenv("CM_WORKSPACE_ROOT", str(tmp_path / "wsroot"))
    workspace = render_sandbox_workspace(SESSION_ID, _policy("puppet", count=2))

    inventory = workspace / "inventory.yaml"
    assert inventory.is_file()
    payload = yaml.safe_load(inventory.read_text(encoding="utf-8"))
    uris = {node["name"]: node["uri"] for node in payload["nodes"]}
    assert uris == {
        f"{cm_sim_profiles.TARGET_NAME_PREFIX}{SESSION_ID}-0": "localhost:2200",
        f"{cm_sim_profiles.TARGET_NAME_PREFIX}{SESSION_ID}-1": "localhost:2201",
    }
    group = payload["groups"][0]
    assert group["name"] == cm_sim_profiles.PUPPET_GROUP
    assert group["config"]["transport"] == "ssh"


def test_render_sandbox_workspace_writes_provided_playbooks(tmp_path, monkeypatch):
    monkeypatch.setenv("CM_WORKSPACE_ROOT", str(tmp_path / "wsroot"))
    site_yml = "- hosts: all\n  tasks: []\n"
    workspace = render_sandbox_workspace(
        SESSION_ID,
        _policy("ansible", count=1),
        playbooks={"ansible": {"site.yml": site_yml}},
    )
    assert (workspace / "site.yml").read_text(encoding="utf-8") == site_yml

    # Entries for OTHER tools are ignored - one workspace, one tool.
    workspace2 = render_sandbox_workspace(
        "sess-other",
        _policy("ansible", count=1),
        playbooks={"chef": {"default.rb": "log 'hi'"}},
    )
    assert not (workspace2 / "default.rb").exists()


def test_render_sandbox_workspace_no_playbooks_writes_no_code_files(tmp_path, monkeypatch):
    monkeypatch.setenv("CM_WORKSPACE_ROOT", str(tmp_path / "wsroot"))
    workspace = render_sandbox_workspace(SESSION_ID, _policy("ansible", count=1))
    written = sorted(p.name for p in workspace.iterdir())
    assert written == ["inventory.ini"]  # code files stay the caller's job


def test_render_sandbox_workspace_is_runner_writable(tmp_path, monkeypatch):
    # kanban t_82e140a3: backend renders as uid 999 (appuser), the runner
    # image executes as uid 1001 (runner). ansible creates $HOME/.ansible/tmp
    # INSIDE the mounted workspace; without the sticky world-writable grant
    # that dies with [Errno 13] Permission denied before the play starts.
    monkeypatch.setenv("CM_WORKSPACE_ROOT", str(tmp_path / "wsroot"))
    workspace = render_sandbox_workspace(SESSION_ID, _policy("ansible", count=1))

    mode = workspace.stat().st_mode
    assert mode & 0o777 == 0o777, "workspace root must be writable by any uid"
    assert mode & 0o1000, "sticky bit: runner must not delete rendered content"
    # Rendered files stay owner-write only: readable by the runner, not mutable.
    assert (workspace / "inventory.ini").stat().st_mode & 0o022 == 0


def test_render_sandbox_workspace_rejects_unsafe_session_id(tmp_path, monkeypatch):
    monkeypatch.setenv("CM_WORKSPACE_ROOT", str(tmp_path / "wsroot"))
    with pytest.raises(CmBindingRejected):
        render_sandbox_workspace("../escape", _policy("ansible", count=1))


def test_render_sandbox_workspace_rejects_unsafe_playbook_filename(tmp_path, monkeypatch):
    monkeypatch.setenv("CM_WORKSPACE_ROOT", str(tmp_path / "wsroot"))
    with pytest.raises(CmBindingRejected):
        render_sandbox_workspace(
            SESSION_ID,
            _policy("ansible", count=1),
            playbooks={"ansible": {"../evil.yml": "x"}},
        )


# ---------------------------------------------------------------------------
# teardown_sandbox_nodes
# ---------------------------------------------------------------------------


async def test_teardown_delegates_to_cm_sim_profiles(monkeypatch):
    seen: List[str] = []

    async def fake_teardown(session_id):
        seen.append(session_id)
        return 3

    monkeypatch.setattr(cm_sim_profiles, "teardown_targets", fake_teardown)
    removed = await teardown_sandbox_nodes(SESSION_ID)
    assert removed == 3
    assert seen == [SESSION_ID]


async def test_teardown_swallows_faults(monkeypatch):
    async def exploding_teardown(session_id):
        raise RuntimeError("docker daemon on fire")

    monkeypatch.setattr(cm_sim_profiles, "teardown_targets", exploding_teardown)
    assert await teardown_sandbox_nodes(SESSION_ID) == 0  # logged, never raised


# ---------------------------------------------------------------------------
# sandbox_argv
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tool", ["ansible", "chef", "puppet"])
def test_sandbox_argv_converge_matches_table(tool):
    assert sandbox_argv(tool, "converge") == list(cm_runner._SANDBOX_CONVERGE_ARGV[tool])


@pytest.mark.parametrize("tool", ["ansible", "chef", "puppet"])
def test_sandbox_argv_verify_matches_table(tool):
    # Sandbox verify re-runs the converge command (idempotent proof) - the
    # honest substitute for a native noop (chef has none; ansible --check is
    # untrustworthy offline for cache-installed packages).
    assert sandbox_argv(tool, "verify") == list(cm_runner._SANDBOX_VERIFY_ARGV[tool])


def test_sandbox_argv_puppet_verify_is_local_apply():
    assert sandbox_argv("puppet", "verify") == ["puppet", "apply", "--detailed-exitcodes", "site.pp"]


def test_sandbox_argv_dry_run_and_preview_alias_verify_vectors():
    for mode in ("dry-run", "preview"):
        assert sandbox_argv("ansible", mode) == list(cm_runner._SANDBOX_VERIFY_ARGV["ansible"])


def test_sandbox_argv_rejects_unknown_tool_and_mode():
    with pytest.raises(ValueError):
        sandbox_argv("cfengine", "converge")
    with pytest.raises(ValueError):
        sandbox_argv("ansible", "explode")


# ---------------------------------------------------------------------------
# sandbox_exec (converge-in-node, card t_a24f8311)
# ---------------------------------------------------------------------------


def _exec_run_double(calls: List[List[str]], completed: "_FakeCompleted"):
    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        assert kwargs.get("shell", False) is False  # argv-only invariant
        return completed

    return fake_run


def test_sandbox_exec_builds_argv_with_user():
    calls: List[List[str]] = []
    with mock.patch.object(cm_runner, "docker_binary", return_value=FAKE_DOCKER), \
            mock.patch.object(cm_runner.subprocess, "run",
                              side_effect=_exec_run_double(calls, _FakeCompleted())):
        result = cm_runner.sandbox_exec(
            "iacgenie-sandbox-sess-0", ["ansible-playbook", "-i", "inventory.ini"],
            300, "root",
        )

    assert calls == [[FAKE_DOCKER, "exec", "-u", "root",
                      "iacgenie-sandbox-sess-0", "ansible-playbook", "-i", "inventory.ini"]]
    assert result == {"exit_code": 0, "timed_out": False, "output_tail": ""}


def test_sandbox_exec_builds_argv_without_user():
    calls: List[List[str]] = []
    with mock.patch.object(cm_runner, "docker_binary", return_value=FAKE_DOCKER), \
            mock.patch.object(cm_runner.subprocess, "run",
                              side_effect=_exec_run_double(calls, _FakeCompleted())):
        cm_runner.sandbox_exec("node-1", ["true"])

    assert calls == [[FAKE_DOCKER, "exec", "node-1", "true"]]


def test_sandbox_exec_rejects_unsafe_container_name():
    with mock.patch.object(cm_runner, "docker_binary", return_value=FAKE_DOCKER):
        with pytest.raises(CmBindingRejected, match="unsafe container name"):
            cm_runner.sandbox_exec("node one; rm -rf /", ["true"])
        with pytest.raises(CmBindingRejected, match="unsafe container name"):
            cm_runner.sandbox_exec("", ["true"])


def test_sandbox_exec_rejects_disallowed_user():
    with mock.patch.object(cm_runner, "docker_binary", return_value=FAKE_DOCKER):
        with pytest.raises(CmBindingRejected, match="exec user not allowed"):
            cm_runner.sandbox_exec("node-1", ["true"], 300, "nobody")


def test_sandbox_exec_raises_when_docker_missing():
    with mock.patch.object(cm_runner, "docker_binary", return_value=None):
        with pytest.raises(CmRuntimeError, match="sandbox exec cannot start"):
            cm_runner.sandbox_exec("node-1", ["true"])


def test_sandbox_exec_surfaces_nonzero_exit_code():
    completed = _FakeCompleted(returncode=3, stdout="", stderr="fatal: play broke")
    with mock.patch.object(cm_runner, "docker_binary", return_value=FAKE_DOCKER), \
            mock.patch.object(cm_runner.subprocess, "run",
                              side_effect=_exec_run_double([], completed)):
        result = cm_runner.sandbox_exec("node-1", ["ansible-playbook"])

    assert result["exit_code"] == 3
    assert result["timed_out"] is False
    assert result["output_tail"] == "fatal: play broke"


def test_sandbox_exec_timeout_is_honest_not_fatal():
    def fake_run(argv, **kwargs):
        raise cm_runner.subprocess.TimeoutExpired(cmd=argv, timeout=1)

    with mock.patch.object(cm_runner, "docker_binary", return_value=FAKE_DOCKER), \
            mock.patch.object(cm_runner.subprocess, "run", side_effect=fake_run):
        result = cm_runner.sandbox_exec("node-1", ["sleep", "999"], 5)

    assert result["timed_out"] is True
    assert result["exit_code"] is None
    assert "timed out after 5s" in result["output_tail"]


def test_sandbox_exec_caps_output_to_tail(monkeypatch):
    big = "x" * (cm_runner.OUTPUT_CAP_BYTES + 1024)
    completed = _FakeCompleted(returncode=0, stdout=big)
    with mock.patch.object(cm_runner, "docker_binary", return_value=FAKE_DOCKER), \
            mock.patch.object(cm_runner.subprocess, "run",
                              side_effect=_exec_run_double([], completed)):
        result = cm_runner.sandbox_exec("node-1", ["noisy"])

    tail = result["output_tail"]
    assert len(tail.encode("utf-8")) <= cm_runner.OUTPUT_CAP_BYTES
    assert tail.endswith("x")  # kept the TAIL, not the head