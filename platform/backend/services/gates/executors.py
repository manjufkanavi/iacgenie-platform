# SPDX-License-Identifier: MPL-2.0
"""Command execution backends for the G1/G2 gate engine (EVOLUTION-PLAN F7.4).

Two interchangeable backends behind one tiny contract (:meth:`CommandRunner.run`):

* :class:`ContainerRunner` — ``docker run`` against a PINNED runner image,
  argv-only, exactly the invocation contract :mod:`services.cm_runner`
  documents (no shell, ever; hard wall-clock kill of the process group).
  Extra read-only mounts carry the policies bundle so the gate can judge
  against a directory the service itself may never write.
* :class:`LocalRunner` — direct argv spawn on the controller host, used only
  when docker is unavailable AND the tool binary exists on PATH (development
  machines; production controllers stay containerised).

Neither backend interprets strings: every element handed to it is a data
slot. Workspace paths, policy paths and tool argv are never concatenated into
a command line.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

logger = logging.getLogger(__name__)

#: Cap retained output tails (bytes) — audits need context, not megabytes.
OUTPUT_TAIL_BYTES = 8_000


@dataclass
class Mount:
    """A host→container bind mount for :class:`ContainerRunner`."""

    host: Path
    container: str
    read_only: bool = True

    def docker_arg(self) -> str:
        suffix = ":ro" if self.read_only else ""
        return f"{self.host}:{self.container}{suffix}"


@dataclass
class CommandOutcome:
    """Normalised result of one spawned command.

    ``error`` is set when the command could not be SPAWNED or killed on
    timeout (environmental failure). A non-zero ``exit_code`` with ``error``
    None means the tool ran and disagreed — a verdict input, not a crash.
    """

    argv: List[str]
    exit_code: Optional[int]
    stdout: str = ""
    stderr: str = ""
    duration_ms: int = 0
    timed_out: bool = False
    error: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.error is None and not self.timed_out and self.exit_code == 0

    def merged_tail(self, limit: int = OUTPUT_TAIL_BYTES) -> str:
        blob = (self.stdout or "") + ("\n" if self.stdout and self.stderr else "") + (self.stderr or "")
        return blob[-limit:]


class ExecutorUnavailable(RuntimeError):
    """Raised when NEITHER backend can run the requested command."""


def _terminate_group(process: "subprocess.Popen[Any]") -> None:
    """Kill the whole process group spawned by ``start_new_session=True``."""
    import signal

    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            process.kill()
        except ProcessLookupError:
            pass


def _spawn(
    argv: Sequence[str],
    *,
    timeout_s: float,
    cwd: Optional[Path],
    env: Optional[Mapping[str, str]],
) -> CommandOutcome:
    """Run an argv vector to completion under a hard wall clock. Shared by
    both backends; keeps the kill-group/tail semantics identical."""
    started = time.monotonic()
    try:
        process = subprocess.Popen(  # noqa: S603 - argv list, no shell
            list(argv),
            cwd=str(cwd) if cwd else None,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            env=dict(env) if env else None,
            start_new_session=True,
        )
    except OSError as exc:
        return CommandOutcome(argv=list(argv), exit_code=None, error=f"spawn failed: {exc}")

    timed_out = False
    try:
        stdout, stderr = process.communicate(timeout=max(1.0, timeout_s))
    except subprocess.TimeoutExpired:
        timed_out = True
        _terminate_group(process)
        try:
            stdout, stderr = process.communicate(timeout=10)
        except subprocess.TimeoutExpired:  # pragma: no cover - pathological
            stdout, stderr = "", ""
    duration_ms = int((time.monotonic() - started) * 1000)
    return CommandOutcome(
        argv=list(argv),
        exit_code=process.returncode,
        stdout=stdout or "",
        stderr=stderr or "",
        duration_ms=duration_ms,
        timed_out=timed_out,
        error=("wall-clock timeout" if timed_out else None),
    )


class ContainerRunner:
    """``docker run`` backend against a pinned runner image.

    Mirrors :func:`services.cm_runner.run_stream`'s invocation contract:
    ``[docker, run, --rm, -v ..., -w /workspace, <image>, *argv]`` with a
    hard timer. Additional mounts (the read-only policies bundle, a temp
    directory for synthesised targets) ride along as ``Mount`` entries.
    """

    #: Cached ``docker info`` success — probed once per process, re-probed
    #: after a failure so a restarted Docker socket recovers without reboot.
    _docker_ok: Optional[bool] = None

    def __init__(
        self,
        image: str,
        *,
        mounts: Sequence[Mount] = (),
        workdir: str = "/workspace",
        extra_env: Optional[Mapping[str, str]] = None,
        network: Optional[str] = None,
    ) -> None:
        self.image = image
        self.mounts: List[Mount] = list(mounts)
        self.workdir = workdir
        self.extra_env: Dict[str, str] = dict(extra_env or {})
        self.network = network

    @staticmethod
    def docker_binary() -> Optional[str]:
        return shutil.which(os.getenv("DOCKER_BIN", "docker"))

    @classmethod
    def available(cls) -> bool:
        binary = cls.docker_binary()
        if binary is None:
            cls._docker_ok = False
            return False
        if cls._docker_ok is None:
            probe = _spawn([binary, "info", "--format", "{{.ServerVersion}}"], timeout_s=15, cwd=None, env=None)
            cls._docker_ok = probe.ok
            if not probe.ok:
                logger.warning("docker daemon not reachable: %s", (probe.stderr or probe.error or "").strip()[:200])
        return bool(cls._docker_ok)

    @classmethod
    def reset_availability_cache(cls) -> None:
        cls._docker_ok = None

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout_s: float = 300,
        cwd: Optional[Path] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> CommandOutcome:
        binary = self.docker_binary()
        if binary is None:
            raise ExecutorUnavailable("docker CLI not found on PATH (set DOCKER_BIN)")
        if not self.available():
            raise ExecutorUnavailable("docker daemon not reachable")

        command: List[str] = [binary, "run", "--rm", "--name", f"iacgenie-gate-{uuid.uuid4().hex[:12]}"]
        if self.network:
            command.extend(["--network", self.network])
        for mount in self.mounts:
            command.extend(["-v", mount.docker_arg()])
        command.extend(["-w", self.workdir])
        merged_env: Dict[str, str] = {}
        for key in ("http_proxy", "https_proxy", "HTTPS_PROXY", "NO_PROXY", "no_proxy"):
            value = os.environ.get(key)
            if value:
                merged_env[key] = value
        merged_env.update(self.extra_env)
        if env:
            merged_env.update({key: str(value) for key, value in env.items()})
        if merged_env:
            for key, value in merged_env.items():
                command.extend(["-e", f"{key}={value}"])
        command.append(self.image)
        command.extend(str(slot) for slot in argv)

        outcome = _spawn(command, timeout_s=timeout_s, cwd=cwd, env=None)
        if outcome.error and "spawn failed" in outcome.error:
            raise ExecutorUnavailable(outcome.error)
        if not self.available():
            # Daemon died mid-run; invalidate the cache so the next caller re-probes.
            ContainerRunner._docker_ok = False
        return outcome


class LocalRunner:
    """Direct-argv backend on the controller host (development fallback).

    Only constructed when the requested binary actually exists on PATH —
    :meth:`can_run` enforces that — so a missing tool degrades to an honest
    SKIP verdict upstream instead of a confusing 127 here.
    """

    def __init__(self, *, env: Optional[Mapping[str, str]] = None) -> None:
        self.extra_env: Dict[str, str] = dict(env or {})

    @staticmethod
    def can_run(binary: str) -> bool:
        return shutil.which(binary) is not None

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout_s: float = 300,
        cwd: Optional[Path] = None,
        env: Optional[Mapping[str, str]] = None,
    ) -> CommandOutcome:
        merged: Optional[Dict[str, str]] = None
        if self.extra_env or env:
            merged = dict(os.environ)
            merged.update(self.extra_env)
            if env:
                merged.update({key: str(value) for key, value in env.items()})
        return _spawn(argv, timeout_s=timeout_s, cwd=cwd, env=merged)