# SPDX-License-Identifier: MPL-2.0
"""Unit + integration tests for services.tofu_runner (argv-only OpenTofu runner).

Mock based tests patch ``asyncio.create_subprocess_exec`` so no real binary is
needed; the integration class exercises the real ``tofu`` CLI when available.
"""

import asyncio
import json
import os
import pathlib
import shutil
from contextlib import contextmanager
from unittest import mock

import pytest

from services.tofu_runner import (
    STAGE_TIMEOUTS,
    TAIL_BYTES,
    VALID_COMMANDS,
    StageResult,
    TofuRunner,
)

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "tofu"
TOFU = os.environ.get("TOFU_BIN") or shutil.which("tofu")
HAVE_TOFU = bool(TOFU)


# ---------------------------------------------------------------------------
# helpers / doubles
# ---------------------------------------------------------------------------


class FakeProc:
    """Minimal stand-in for ``asyncio.subprocess.Process``."""

    def __init__(
        self, out: bytes = b"", err: bytes = b"", rc: int = 0, hang: bool = False
    ):
        self._out = out
        self._err = err
        self._rc = rc
        self._hang = hang
        self.returncode = None
        self.killed = False
        self.communicate_calls = 0

    async def communicate(self):
        self.communicate_calls += 1
        if self._hang:
            raise asyncio.TimeoutError()
        self.returncode = self._rc
        return (self._out, self._err)

    def kill(self):
        self.killed = True

    async def wait(self):
        return self._rc


def _make_factory(responses):
    """Return ``(factory, holder)``; factory hands out canned FakeProcs in order."""
    holder = []
    counter = {"index": 0}

    async def factory(*argv, **kwargs):
        index = counter["index"]
        counter["index"] += 1
        if responses:
            proc = responses[index] if index < len(responses) else responses[-1]
        else:  # pragma: no cover - defensive default
            proc = FakeProc()
        holder.append(proc)
        return proc

    return factory, holder


@contextmanager
def _fake_spawn(responses):
    factory, holder = _make_factory(list(responses))
    with mock.patch.object(asyncio, "create_subprocess_exec", new=factory):
        yield holder


def _runner(tmp_path) -> TofuRunner:
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    return TofuRunner(workspace_root=str(ws))


def _mk_session(runner_ws: str, session_id: str) -> str:
    path = pathlib.Path(runner_ws) / session_id
    path.mkdir(parents=True, exist_ok=True)
    return str(path)


VALIDATE_OK_JSON = json.dumps(
    {
        "format_version": "1.0",
        "valid": True,
        "error_count": 0,
        "warning_count": 0,
        "diagnostics": [],
    }
)


# ---------------------------------------------------------------------------
# mocked tests
# ---------------------------------------------------------------------------


async def test_run_success_schema(tmp_path):
    runner = _runner(tmp_path)
    _mk_session(runner.workspace_root, "sess-ok")

    with _fake_spawn([FakeProc(rc=0, out=b"Success! The configuration is valid.")]):
        result = await runner.run("sess-ok", "validate")

    assert isinstance(result, StageResult)
    assert result.ok is True
    assert result.exit_code == 0
    assert result.stage == "validate"
    assert result.attempt == 1
    assert set(result.to_dict().keys()) == {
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
    assert result.duration_ms >= 0
    assert result.diagnostics == []
    assert "Success! The configuration is valid." in result.stdout_tail


async def test_stderr_mapped_to_diagnostics_when_exit_nonzero(tmp_path):
    runner = _runner(tmp_path)
    _mk_session(runner.workspace_root, "sess-fmt-bad")

    with _fake_spawn([FakeProc(rc=1, err=b"Error: Boom happened\nsecond bad line\n")]):
        result = await runner.run("sess-fmt-bad", "fmt")

    assert result.ok is False
    assert result.exit_code == 1
    assert len(result.diagnostics) == 2
    assert result.diagnostics[0]["message"] == "Error: Boom happened"
    assert result.diagnostics[1]["message"] == "second bad line"
    assert all(d["severity"] == "error" for d in result.diagnostics)


async def test_validate_json_diagnostics_parsed(tmp_path):
    runner = _runner(tmp_path)
    _mk_session(runner.workspace_root, "sess-validate-json")

    payload = {
        "format_version": "1.0",
        "valid": False,
        "error_count": 1,
        "warning_count": 0,
        "diagnostics": [
            {
                "severity": "error",
                "summary": "Reference to undeclared input variable",
                "detail": "...",
                "range": {
                    "filename": "main.tf",
                    "start": {"line": 2, "column": 11, "byte": 25},
                    "end": {"line": 2, "column": 38, "byte": 52},
                },
                "snippet": {
                    "context": 'output "bad"',
                    "code": "  value = var.undefined_variable_here",
                    "start_line": 2,
                    "highlight_start_offset": 10,
                    "highlight_end_offset": 37,
                    "values": [],
                },
            }
        ],
    }

    with _fake_spawn([FakeProc(rc=1, out=json.dumps(payload).encode())]):
        result = await runner.run("sess-validate-json", "validate")

    assert result.ok is False
    assert len(result.diagnostics) == 1
    diag = result.diagnostics[0]
    assert diag["severity"] == "error"
    assert diag["message"] == "Reference to undeclared input variable"
    assert diag["file"] == "main.tf"
    assert diag["line"] == 2
    assert diag["column"] == 11
    assert diag["snippet"] == "  value = var.undefined_variable_here"
    assert diag == {
        "severity": "error",
        "message": "Reference to undeclared input variable",
        "file": "main.tf",
        "line": 2,
        "column": 11,
        "snippet": "  value = var.undefined_variable_here",
    }


async def test_tails_truncated_to_4kb(tmp_path):
    runner = _runner(tmp_path)
    _mk_session(runner.workspace_root, "sess-big-output")

    with _fake_spawn([FakeProc(rc=0, out=b"A" * 10000, err=b"B" * 5000)]):
        result = await runner.run("sess-big-output", "validate")

    assert len(result.stdout_tail) == TAIL_BYTES
    assert result.stdout_tail.endswith("A")
    assert len(result.stderr_tail) <= TAIL_BYTES
    assert result.stderr_tail.endswith("B")


async def test_timeout_kills_process(tmp_path):
    runner = _runner(tmp_path)
    _mk_session(runner.workspace_root, "sess-hang")

    with _fake_spawn([FakeProc(hang=True)]) as procs:
        result = await runner.run("sess-hang", "validate", timeout=0.05)

    assert len(procs) == 1
    assert procs[0].killed is True
    assert result.ok is False
    assert result.exit_code == -1
    assert any("timed out" in d["message"] for d in result.diagnostics)


async def test_missing_workspace_dir_returns_error_result(tmp_path):
    runner = _runner(tmp_path)

    result = await runner.run("never-created", "validate")

    assert result.ok is False
    assert result.exit_code == -1
    assert result.stage == "validate"
    assert "workspace directory does not exist" in result.diagnostics[0]["message"]


async def test_invalid_inputs_raise_value_error(tmp_path):
    runner = _runner(tmp_path)
    _mk_session(runner.workspace_root, "sess-inputs")

    with pytest.raises(ValueError):
        await runner.run("sess-inputs", "bogus")
    with pytest.raises(ValueError):
        await runner.run("../escape", "validate")
    with pytest.raises(ValueError):
        await runner.run("has space", "validate")

    assert set(VALID_COMMANDS) == set(STAGE_TIMEOUTS)


class _TrackingProc(FakeProc):
    """FakeProc variant that shares a live-concurrency counter across instances."""

    counter: dict = {"current": 0, "peak": 0}
    delay: float = 0.05

    async def communicate(self):
        self.communicate_calls += 1
        cls = type(self)
        cls.counter["current"] += 1
        cls.counter["peak"] = max(cls.counter["peak"], cls.counter["current"])
        try:
            await asyncio.sleep(self.delay)
        finally:
            cls.counter["current"] -= 1
        self.returncode = self._rc
        return (self._out, self._err)


async def test_per_session_serialization(tmp_path):
    runner = _runner(tmp_path)
    _mk_session(runner.workspace_root, "sess-serial")

    _TrackingProc.counter = {"current": 0, "peak": 0}

    with _fake_spawn([_TrackingProc(out=VALIDATE_OK_JSON.encode())]):
        results = await asyncio.gather(
            runner.run("sess-serial", "validate"),
            runner.run("sess-serial", "validate", attempt=2),
        )

    assert all(r.ok for r in results)
    assert sorted(r.attempt for r in results) == [1, 2]
    assert _TrackingProc.counter["peak"] == 1
    assert _TrackingProc.counter["current"] == 0


async def test_global_semaphore_bounds_concurrency(tmp_path):
    runner = TofuRunner(workspace_root=str(tmp_path / "ws-sem"), max_concurrency=2)
    pathlib.Path(runner.workspace_root).mkdir(parents=True, exist_ok=True)

    sessions = [f"sess-{i}" for i in range(6)]
    for sid in sessions:
        _mk_session(runner.workspace_root, sid)

    _TrackingProc.counter = {"current": 0, "peak": 0}

    with _fake_spawn([_TrackingProc(out=VALIDATE_OK_JSON.encode())]):
        results = await asyncio.gather(
            *(runner.run(sid, "validate") for sid in sessions)
        )

    assert len(results) == 6
    assert all(r.ok for r in results)
    assert _TrackingProc.counter["peak"] <= 2
    assert _TrackingProc.counter["current"] == 0


# ---------------------------------------------------------------------------
# real binary integration tests
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not HAVE_TOFU, reason="OpenTofu (tofu) binary not available")
@pytest.mark.integration
class TestRealTofuStages:
    """End-to-end runs against the real OpenTofu CLI (offline safe configs)."""

    def _prepare(self, tmp_path, session_id: str, fixture_name: str) -> TofuRunner:
        ws = tmp_path / f"ws-{session_id}"
        sess = ws / session_id
        sess.mkdir(parents=True, exist_ok=True)
        shutil.copy(str(FIXTURES / fixture_name / "main.tf"), str(sess / "main.tf"))
        return TofuRunner(workspace_root=str(ws), tofu_bin=TOFU)

    async def test_real_fmt_and_validate_ok(self, tmp_path):
        runner = self._prepare(tmp_path, "sess-real-valid", "valid")

        fmt_res = await runner.run("sess-real-valid", "fmt")
        assert fmt_res.ok is True, fmt_res.stderr_tail

        init_res = await runner.run("sess-real-valid", "init")
        assert init_res.ok is True, init_res.stderr_tail

        val_res = await runner.run("sess-real-valid", "validate")
        assert val_res.ok is True, val_res.stderr_tail
        assert val_res.diagnostics == []

    async def test_real_broken_validate_diagnostics(self, tmp_path):
        runner = self._prepare(tmp_path, "sess-real-broken", "broken")

        res = await runner.run("sess-real-broken", "validate")

        assert res.ok is False
        assert res.exit_code != 0
        assert len(res.diagnostics) >= 1
        first = res.diagnostics[0]
        assert first["file"] == "main.tf"
        assert isinstance(first["line"], int)
        assert first["line"] >= 1
        lowered = first["message"].lower()
        assert (
            "undeclared" in lowered
            or "reference to undeclared input variable" in lowered
        )
