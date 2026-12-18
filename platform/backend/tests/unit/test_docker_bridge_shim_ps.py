# SPDX-License-Identifier: MPL-2.0
"""Unit tests for the ``docker ps`` translation of utils/docker_bridge_shim.py.

The sandbox lifecycle endpoints (status / teardown sweep, card t_a24f8311
follow-up) enumerate nodes with ``docker ps -a --filter ... --format
'{{.Names}}\\t{{.Image}}\\t{{.Status}}'``. The bridge returns full JSON rows;
the shim must substitute the platform's placeholder subset faithfully (and
keep the historical ids-only face when no --format is given), because an
exact session-label filter can never match deploy's RANDOM session suffix.
Same monkeypatched-_rpc / sys.argv idiom as test_docker_bridge_shim_exec.py.
"""

import sys
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]  # platform/backend
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from utils import docker_bridge_shim as shim

ROW = {
    "ID": "03ff668fbc65deadbeef",
    "Names": "iacgenie-sandbox-sandbox-p1-aabbccdd-0",
    "Image": "iacgenie-runner-cm-ansible:1.0.0",
    "Status": "Up 3 minutes",
}


def _run_shim(monkeypatch: pytest.MonkeyPatch, argv: list, rpc_result: dict):
    payloads: list = []

    def fake_rpc(payload):
        payloads.append(payload)
        return dict(rpc_result)

    monkeypatch.setattr(shim, "_rpc", fake_rpc)
    monkeypatch.setattr(sys, "argv", ["docker-bridge-shim"] + argv)
    return shim.main(), payloads


def test_ps_legacy_mode_prints_ids_only(monkeypatch, capsys) -> None:
    rc, payloads = _run_shim(
        monkeypatch,
        ["ps", "--filter", "label=iacgenie-role=node"],
        {"containers": [ROW]},
    )
    assert rc == 0
    assert payloads == [{"op": "ps", "filters": ["label=iacgenie-role=node"], "all": False}]
    assert capsys.readouterr().out.strip() == "03ff668fbc65"  # id[:12], historical face


def test_ps_format_substitutes_platform_placeholders(monkeypatch, capsys) -> None:
    rc, payloads = _run_shim(
        monkeypatch,
        ["ps", "-a", "--filter", "label=iacgenie-role=node",
         "--format", "{{.Names}}\t{{.Image}}\t{{.Status}}"],
        {"containers": [ROW]},
    )
    assert rc == 0
    assert payloads[0]["all"] is True  # -a reaches the bridge
    assert payloads[0]["filters"] == ["label=iacgenie-role=node"]
    line = capsys.readouterr().out.strip()
    assert line == "\t".join([ROW["Names"], ROW["Image"], ROW["Status"]])


def test_ps_format_unknown_placeholder_passes_through(monkeypatch, capsys) -> None:
    _run_shim(
        monkeypatch,
        ["ps", "--format", "{{.Names}}|{{.Nope}}"],
        {"containers": [ROW]},
    )
    out = capsys.readouterr().out
    assert ROW["Names"] in out
    assert "{{.Nope}}" in out  # verbatim pass-through, never a crash


def test_ps_without_all_flag_sends_false(monkeypatch) -> None:
    _rc, payloads = _run_shim(
        monkeypatch,
        ["ps", "--filter", "label=iacgenie-role=node", "--format", "{{.Names}}"],
        {"containers": [ROW]},
    )
    assert payloads[0]["all"] is False


def test_ps_rpc_failure_returns_1(monkeypatch, capsys) -> None:
    def exploding_rpc(payload):
        raise OSError("bridge unreachable")

    monkeypatch.setattr(shim, "_rpc", exploding_rpc)
    monkeypatch.setattr(sys, "argv", ["docker-bridge-shim", "ps"])
    assert shim.main() == 1
    assert "bridge unreachable" in capsys.readouterr().err