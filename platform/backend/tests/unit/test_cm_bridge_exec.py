# SPDX-License-Identifier: MPL-2.0
"""Unit tests for the ``exec`` op of the CM bridge sidecar (card t_a24f8311).

The converge-in-node topology drives converge/verify INSIDE an already-spawned
sandbox node via ``docker exec``. This module loads infra/runner-images/cm-
bridge/bridge_server.py BY PATH (it is a sidecar script, not a package module)
and exercises ``Handler._op_exec`` against a subprocess double: no docker, no
network, no sockets - the assertions are about the COMMAND WE WOULD HAVE BUILT
and the refusals we make BEFORE building it (the same doctrine the rest of the
CM sandbox tests follow).

Covered:
  * valid request -> ["docker", "exec", NAME, ...argv] (with "-u root" when a
    user is given) after a successful iacgenie-session label inspect;
  * unsafe names, empty argv, disallowed users -> exit_code 125 refusals;
  * unlabelled containers (inspect fails OR label empty) -> 125 refusal naming
    the missing label;
  * timeout_seconds forwarded to _spawn.
"""

import importlib.util
import sys
from pathlib import Path
from unittest import mock

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
REPO_ROOT = BACKEND_ROOT.parents[1]
BRIDGE_SERVER = REPO_ROOT / "infra" / "runner-images" / "cm-bridge" / "bridge_server.py"


def _load_bridge_module():
    spec = importlib.util.spec_from_file_location("cm_bridge_server_under_test", BRIDGE_SERVER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def bridge():
    module = _load_bridge_module()
    assert BRIDGE_SERVER.is_file(), f"bridge server not found at {BRIDGE_SERVER}"
    return module


class _FakeCompleted:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _handler(bridge):
    """A Handler instance WITHOUT going through BaseHTTPRequestHandler.__init__
    (no socket, no request line) - _op_exec only needs _spawn + subprocess."""
    return bridge.Handler.__new__(bridge.Handler)


def _labelled_run(calls: list[list[str]], label_stdout: str = "sandbox-sess-1"):
    """Double for module subprocess.run: the FIRST call is the label probe."""
    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        if argv[:2] == ["docker", "inspect"]:
            return _FakeCompleted(returncode=0, stdout=label_stdout)
        return _FakeCompleted(returncode=0, stdout="")
    return fake_run


def test_op_exec_builds_argv_after_label_gate(bridge):
    calls: list[list[str]] = []
    handler = _handler(bridge)
    with mock.patch.object(bridge, "subprocess") as fake_sub:
        fake_sub.run.side_effect = _labelled_run(calls)
        fake_sub.TimeoutExpired = __import__("subprocess").TimeoutExpired
        result = handler._op_exec({"name": "node-1", "argv": ["ansible-playbook", "-i", "inventory.ini"]})

    assert result["exit_code"] == 0
    assert result["timed_out"] is False
    # first call: fail-closed label probe; second: the exec itself
    assert calls[0][:2] == ["docker", "inspect"]
    assert calls[1] == ["docker", "exec", "node-1", "ansible-playbook", "-i", "inventory.ini"]


def test_op_exec_inserts_user_flag_for_root(bridge):
    calls: list[list[str]] = []
    handler = _handler(bridge)
    with mock.patch.object(bridge, "subprocess") as fake_sub:
        fake_sub.run.side_effect = _labelled_run(calls)
        fake_sub.TimeoutExpired = __import__("subprocess").TimeoutExpired
        handler._op_exec({"name": "node-1", "argv": ["true"], "user": "root"})

    assert calls[1][:5] == ["docker", "exec", "-u", "root", "node-1"]


def test_op_exec_rejects_whitespace_name(bridge):
    handler = _handler(bridge)
    result = handler._op_exec({"name": "node one", "argv": ["true"]})
    assert result["exit_code"] == 125
    assert "invalid container name" in result["output_tail"]


def test_op_exec_rejects_empty_argv(bridge):
    handler = _handler(bridge)
    result = handler._op_exec({"name": "node-1", "argv": []})
    assert result["exit_code"] == 125
    assert result["output_tail"] == "empty argv"


def test_op_exec_rejects_disallowed_user(bridge):
    handler = _handler(bridge)
    result = handler._op_exec({"name": "node-1", "argv": ["true"], "user": "nobody"})
    assert result["exit_code"] == 125
    assert "not allowed" in result["output_tail"]


def test_op_exec_refuses_unlabelled_container_on_inspect_failure(bridge):
    calls: list[list[str]] = []
    handler = _handler(bridge)
    with mock.patch.object(bridge, "subprocess") as fake_sub:
        fake_sub.run.side_effect = lambda argv, **kw: (calls.append(list(argv)),
                                                       _FakeCompleted(returncode=1))[1]
        fake_sub.TimeoutExpired = __import__("subprocess").TimeoutExpired
        result = handler._op_exec({"name": "someone-elses-box", "argv": ["true"]})

    assert result["exit_code"] == 125
    assert "iacgenie-session" in result["output_tail"]
    assert len(calls) == 1  # refused BEFORE any exec was built


def test_op_exec_refuses_container_with_empty_label(bridge):
    handler = _handler(bridge)
    with mock.patch.object(bridge, "subprocess") as fake_sub:
        fake_sub.run.side_effect = _labelled_run([], label_stdout="   ")
        fake_sub.TimeoutExpired = __import__("subprocess").TimeoutExpired
        result = handler._op_exec({"name": "node-1", "argv": ["true"]})

    assert result["exit_code"] == 125
    assert "iacgenie-session" in result["output_tail"]


def test_op_exec_forwards_timeout_to_spawn(bridge, monkeypatch):
    seen: list[tuple] = []
    handler = _handler(bridge)

    def fake_spawn(self, command, timeout):
        seen.append((command, timeout))
        return {"exit_code": 0, "timed_out": False, "output_tail": ""}

    monkeypatch.setattr(bridge.Handler, "_spawn", fake_spawn)
    with mock.patch.object(bridge, "subprocess") as fake_sub:
        fake_sub.run.side_effect = _labelled_run([])
        fake_sub.TimeoutExpired = __import__("subprocess").TimeoutExpired
        handler._op_exec({"name": "node-1", "argv": ["true"], "timeout_seconds": 42})

    assert seen == [(["docker", "exec", "node-1", "true"], 42)]
