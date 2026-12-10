# SPDX-License-Identifier: MPL-2.0
"""Interface tests for the TofuRunner sidecar transport (VFY-2.1 acceptance).

Points ``mode="sidecar"`` at a stub HTTP server and asserts:

* the §4.1 StageResult contract round-trips identically to inline mode,
* the POST payload is ``{session_id, command, attempt}`` against ``/run``,
* sidecar mode never touches the local workspace filesystem,
* transport/protocol failures degrade to a failed StageResult (never raise).
"""

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from services.tofu_runner import StageResult, TofuRunner

#: Exact §4.1 key set (docs/TOFU_VERIFY_LOOP_PLAN.md §4.1 / StageResult.to_dict).
SCHEMA_41_KEYS = {
    "stage",
    "attempt",
    "exit_code",
    "ok",
    "stdout_tail",
    "stderr_tail",
    "duration_ms",
    "diagnostics",
    "artifacts",
    "log_ref",
}

CANONICAL_RESULT = {
    "stage": "validate",
    "attempt": 2,
    "exit_code": 0,
    "ok": True,
    "stdout_tail": "Success! The configuration is valid.",
    "stderr_tail": "",
    "duration_ms": 123,
    "diagnostics": [],
    "artifacts": {},
    "log_ref": "sandboxes/s1/_logs/validate-2.log",
}


class _StubHandler(BaseHTTPRequestHandler):
    """Records POST /run bodies and replies with a configurable response."""

    server_version = "SidecarStub/1.0"

    def log_message(self, format, *args):  # noqa: A002 - match base signature
        """Silence stderr chatter during tests."""

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        self.server.received.append((self.path, body))
        responder = getattr(self.server, "responder", None)
        if responder is not None:
            status, payload = responder(self.path, raw)
        else:
            status, payload = 200, CANONICAL_RESULT
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class _StubServer(ThreadingHTTPServer):
    """Stub sidecar server with typed bookkeeping attributes."""

    received: list
    responder: object


@pytest.fixture()
def stub_sidecar():
    """Threaded stub sidecar on an ephemeral 127.0.0.1 port."""
    server = _StubServer(("127.0.0.1", 0), _StubHandler)
    server.received = []
    server.responder = None
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def _url(server) -> str:
    host, port = server.server_address
    return f"http://{host}:{port}"


def _closed_url() -> str:
    """URL of a port nothing listens on (bind then release)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}"


# ---------------------------------------------------------------------------
# happy path
# ---------------------------------------------------------------------------


async def test_sidecar_roundtrip_matches_schema_41(stub_sidecar):
    runner = TofuRunner(mode="sidecar", sidecar_url=_url(stub_sidecar))
    result = await runner.run("s1", "validate", attempt=2)

    assert isinstance(result, StageResult)
    dumped = result.to_dict()
    assert set(dumped.keys()) == SCHEMA_41_KEYS
    assert dumped["stage"] == "validate"
    assert dumped["attempt"] == 2
    assert dumped["exit_code"] == 0
    assert dumped["ok"] is True
    assert dumped["stdout_tail"] == CANONICAL_RESULT["stdout_tail"]
    assert dumped["diagnostics"] == []
    assert isinstance(dumped["duration_ms"], int) and dumped["duration_ms"] >= 0


async def test_sidecar_posts_expected_payload(stub_sidecar):
    runner = TofuRunner(mode="sidecar", sidecar_url=_url(stub_sidecar))
    await runner.run("ghost-session", "fmt", attempt=1)

    assert len(stub_sidecar.received) == 1
    path, body = stub_sidecar.received[0]
    assert path == "/run"
    assert body == {"session_id": "ghost-session", "command": "fmt", "attempt": 1}


async def test_sidecar_does_not_require_local_workspace(stub_sidecar, tmp_path):
    """Sidecar mode executes remotely; a missing local dir must not matter."""
    runner = TofuRunner(
        workspace_root=str(tmp_path / "nowhere"),
        mode="sidecar",
        sidecar_url=_url(stub_sidecar),
    )
    result = await runner.run("no-such-dir", "validate", attempt=1)
    assert result.ok is True  # served by the stub, not the filesystem


# ---------------------------------------------------------------------------
# failure degradation (run() must return a failed StageResult, never raise)
# ---------------------------------------------------------------------------


async def test_sidecar_http_500_degrades_to_failure(stub_sidecar):
    stub_sidecar.responder = lambda path, raw: (500, {"error": "boom"})
    runner = TofuRunner(mode="sidecar", sidecar_url=_url(stub_sidecar))
    result = await runner.run("s1", "validate", attempt=1)

    assert result.ok is False
    assert result.exit_code == -1
    assert result.diagnostics and "Sidecar transport failed" in result.diagnostics[0]["message"]


async def test_sidecar_unreachable_degrades_to_failure():
    runner = TofuRunner(mode="sidecar", sidecar_url=_closed_url())
    result = await runner.run("s1", "fmt", attempt=1)

    assert result.ok is False
    assert result.exit_code == -1
    assert result.diagnostics and "Sidecar transport failed" in result.diagnostics[0]["message"]


async def test_sidecar_bad_protocol_payload_degrades_to_failure(stub_sidecar):
    stub_sidecar.responder = lambda path, raw: (200, [1, 2, 3])  # not a dict
    runner = TofuRunner(mode="sidecar", sidecar_url=_url(stub_sidecar))
    result = await runner.run("s1", "validate", attempt=1)

    assert result.ok is False
    assert result.diagnostics and "Sidecar transport failed" in result.diagnostics[0]["message"]


# ---------------------------------------------------------------------------
# mode resolution
# ---------------------------------------------------------------------------


def test_mode_defaults_to_inline(monkeypatch):
    monkeypatch.delenv("TOFU_RUNNER_MODE", raising=False)
    assert TofuRunner().mode == "inline"


def test_mode_from_env(monkeypatch):
    monkeypatch.setenv("TOFU_RUNNER_MODE", "sidecar")
    assert TofuRunner().mode == "sidecar"


def test_explicit_mode_overrides_env(monkeypatch):
    monkeypatch.setenv("TOFU_RUNNER_MODE", "sidecar")
    assert TofuRunner(mode="inline").mode == "inline"


def test_sidecar_url_precedence(monkeypatch):
    monkeypatch.setenv("TOFU_SIDECAR_URL", "http://env-host:1234")
    assert TofuRunner(mode="sidecar").sidecar_url == "http://env-host:1234"
    assert (
        TofuRunner(mode="sidecar", sidecar_url="http://arg-host:9999").sidecar_url
        == "http://arg-host:9999"
    )