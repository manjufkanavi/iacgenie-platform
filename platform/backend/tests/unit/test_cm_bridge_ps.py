# SPDX-License-Identifier: MPL-2.0
"""Unit tests for the ``ps`` op of the CM bridge sidecar (card t_a24f8311
follow-up: status/teardown node enumeration).

Teardown honesty requires enumerating EXITED nodes too (a crash-leaked node
must stay removable), so ``_op_ps`` grew an ``all`` flag -> ``docker ps -a``.
Same by-path loading + subprocess-double doctrine as test_cm_bridge_exec.py.
"""

import importlib.util
import json
import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
REPO_ROOT = BACKEND_ROOT.parents[1]
BRIDGE_SERVER = REPO_ROOT / "infra" / "runner-images" / "cm-bridge" / "bridge_server.py"


def _load_bridge_module():
    spec = importlib.util.spec_from_file_location("cm_bridge_ps_under_test", BRIDGE_SERVER)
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
    return bridge.Handler.__new__(bridge.Handler)


def test_op_ps_all_flag_adds_dash_a(bridge, monkeypatch) -> None:
    captured: list = []

    def fake_run(command, **kwargs):
        captured.append([str(c) for c in command])
        row = {"ID": "abc123", "Names": "n", "Image": "i", "Status": "Exited (0)"}
        return _FakeCompleted(0, json.dumps(row) + "\n", "")

    monkeypatch.setattr(bridge.subprocess, "run", fake_run)
    result = _handler(bridge)._op_ps(
        {"op": "ps", "filters": ["label=iacgenie-role=node"], "all": True}
    )
    assert captured == [[
        "docker", "ps", "-a", "--format", "{{json .}}",
        "--filter", "label=iacgenie-role=node",
    ]]
    assert result["containers"][0]["Names"] == "n"


def test_op_ps_without_all_omits_dash_a(bridge, monkeypatch) -> None:
    captured: list = []

    def fake_run(command, **kwargs):
        captured.append([str(c) for c in command])
        return _FakeCompleted(0, "", "")

    monkeypatch.setattr(bridge.subprocess, "run", fake_run)
    _handler(bridge)._op_ps({"op": "ps", "filters": []})
    assert captured == [["docker", "ps", "--format", "{{json .}}"]]