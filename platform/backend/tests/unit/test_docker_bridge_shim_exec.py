# SPDX-License-Identifier: MPL-2.0
"""Unit tests for the ``docker exec`` translation of utils/docker_bridge_shim.py.

The shim presents a faithful-enough docker CLI face for the CM sandbox; the
converge-in-node topology (card t_a24f8311) added one more command:
``docker exec [-u USER] NAME CMD...`` -> ``{"op": "exec", ...}`` RPC. These
tests monkeypatch the shim's ``_rpc`` seam and drive :func:`main` through
``sys.argv`` - stdlib-only module, no network, no docker - asserting the RPC
PAYLOAD and the exit-code/output routing contract that cm_runner.sandbox_exec
depends on.
"""

import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from utils import docker_bridge_shim as shim


def _run_shim(monkeypatch: pytest.MonkeyPatch, argv: list[str], rpc_result: dict):
    payloads: list[dict] = []

    def fake_rpc(payload):
        payloads.append(payload)
        return dict(rpc_result)

    monkeypatch.setattr(shim, "_rpc", fake_rpc)
    monkeypatch.setattr(sys, "argv", ["docker-bridge-shim"] + argv)
    return shim.main(), payloads


def test_exec_translates_flags_and_payload(monkeypatch, capsys) -> None:
    rc, payloads = _run_shim(
        monkeypatch,
        ["exec", "-u", "root", "node-1", "nginx", "-v"],
        {"exit_code": 0, "timed_out": False, "output_tail": "nginx version: 1.25"},
    )
    assert rc == 0
    assert payloads == [{
        "op": "exec", "name": "node-1", "argv": ["nginx", "-v"], "user": "root",
    }]
    captured = capsys.readouterr()
    assert "nginx version" in captured.out  # success tail goes to STDOUT


def test_exec_failure_tail_goes_to_stderr(monkeypatch, capsys) -> None:
    rc, _payloads = _run_shim(
        monkeypatch,
        ["exec", "node-1", "false"],
        {"exit_code": 1, "timed_out": False, "output_tail": "boom"},
    )
    assert rc == 1
    captured = capsys.readouterr()
    assert "boom" in captured.err
    assert captured.out == ""


def test_exec_glued_user_flag(monkeypatch) -> None:
    rc, payloads = _run_shim(
        monkeypatch,
        ["exec", "-uroot", "node-1", "true"],
        {"exit_code": 0, "timed_out": False, "output_tail": ""},
    )
    assert rc == 0
    assert payloads[0]["user"] == "root"


def test_exec_without_user_omits_key(monkeypatch) -> None:
    rc, payloads = _run_shim(
        monkeypatch,
        ["exec", "node-1", "true"],
        {"exit_code": 0, "timed_out": False, "output_tail": ""},
    )
    assert rc == 0
    assert "user" not in payloads[0]
    assert payloads[0]["argv"] == ["true"]


def test_exec_timeout_returns_124(monkeypatch, capsys) -> None:
    rc, _payloads = _run_shim(
        monkeypatch,
        ["exec", "node-1", "sleep", "999"],
        {"exit_code": None, "timed_out": True, "output_tail": "bridge: command timed out"},
    )
    assert rc == 124
    assert "timed out" in capsys.readouterr().err


def test_exec_missing_name_returns_2(monkeypatch, capsys) -> None:
    rc, payloads = _run_shim(monkeypatch, ["exec"], {"exit_code": 0})
    assert rc == 2
    assert payloads == []  # refused locally, no RPC fired
    assert "requires a container name" in capsys.readouterr().err


def test_exec_rpc_failure_returns_125(monkeypatch, capsys) -> None:
    def exploding_rpc(payload):
        raise OSError("bridge unreachable")

    monkeypatch.setattr(shim, "_rpc", exploding_rpc)
    monkeypatch.setattr(sys, "argv", ["docker-bridge-shim", "exec", "node-1", "true"])
    assert shim.main() == 125
    assert "bridge unreachable" in capsys.readouterr().err
