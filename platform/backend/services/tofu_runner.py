# SPDX-License-Identifier: MPL-2.0
"""Argv-only OpenTofu execution service.

SECURITY POLICY (hard requirement, do not weaken):
    * OpenTofu is ALWAYS spawned through :func:`asyncio.create_subprocess_exec`
      with an explicit argument vector (an argv *list*).
    * Shells are NEVER involved anywhere in this module: no shell-execution
      keyword arguments, no ``sh``/``bash`` wrapper binary handed a command
      string, and no :mod:`subprocess` entry point that goes through a shell.
      User supplied material (session ids, paths, environment overrides) is
      therefore never interpreted by a command interpreter.
    * Session identifiers are validated against a strict allow-list pattern so
      they can never escape the configured workspace root (no path traversal).
    * Commands are restricted to a closed set (:data:`VALID_COMMANDS`) and every
      stage has a hard wall-clock timeout enforced with
      :func:`asyncio.wait_for`; runaway processes are killed.

TRANSPORT MODES (VFY-2.1):
    Two transports, one interface — controlled by ``TOFU_RUNNER_MODE`` env var:

    * ``inline`` (default): spawn tofu locally via subprocess (original behavior)
    * ``sidecar``: POST to a dedicated tofu-runner sidecar container over HTTP

    Both modes return identical :class:`StageResult` objects conforming to the
    §4.1 schema. The backend chooses its mode at construction time; the sidecar
    container itself always operates in inline mode internally.

Everything here is stdlib-only on purpose: the runner sits close to the sandbox
boundary and must stay dependency free.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional
from urllib.error import URLError
from urllib.request import Request, urlopen

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Module constants
# ---------------------------------------------------------------------------

#: Transport mode selector (inline=subprocess, sidecar=HTTP to runner container)
TransportMode = Literal["inline", "sidecar"]

#: Per-stage wall clock budgets (seconds). Overridable per call via ``timeout``.
STAGE_TIMEOUTS: Dict[str, float] = {
    "fmt": 30,
    "init": 300,
    "validate": 60,
    "plan": 300,
    "apply": 600,
    "destroy": 600,
    # F2.4/F7.1 Layer-A drift probe. Refresh-only still contacts EVERY remote
    # object it manages, so it inherits apply-sized patience rather than plan's:
    # a provider that is merely slow must not be scored as drifted.
    "drift_plan": 600,
}

#: Closed set of commands this runner is willing to execute.
VALID_COMMANDS = frozenset(STAGE_TIMEOUTS)

#: Tail truncation limit for stdout/stderr tails in StageResult.
TAIL_BYTES = 4096

#: Default sidecar HTTP endpoint (used when mode=sidecar).
SIDECAR_DEFAULT_URL = "http://iacgenie-tofu-runner:8080"

#: F2.1: optional hook ``session_id -> extra child env`` carrying the
#: state-bucket-scoped MinIO credentials; registering it ALSO makes
#: services.state_backend materialise the workspace's generated backend block.
#: F2.2 EXTENDS the same callback: the registered wrapper merges the OpenBao
#: pair (``BAO_TOKEN`` / ``BAO_ADDR``) on top of the MinIO trio so one hook
#: feeds both the S3 backend and the state-encryption block (see
#: :mod:`services.state_encryption`).
#: Installed by :func:`services.state_backend.install_runner_hook`, which wraps
#: the callback defensively THERE - this stdlib-only module neither imports nor
#: trusts the registrant. ``None`` (the default) means "no remote state", i.e.
#: exactly the pre-F2.1 behaviour.
CHILD_ENV_HOOK: Optional[Callable[[str], Optional[Dict[str, str]]]] = None

#: Strict allow-list for session identifiers (blocks path traversal & injection).
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")

#: Mapping used by ``tofu ... -json`` payload severity labels.
_SEVERITY_MAP = {"error": "error", "warn": "warning", "notice": "notice"}

_APPLY_COMPLETE_RE = re.compile(
    r"Apply complete!(.*?)Resources:\s*(\d+)\s+added,\s*(\d+)\s+changed,\s*"
    r"(\d+)\s+destroyed",
    re.DOTALL,
)
_DESTROY_COMPLETE_RE = re.compile(r"Destroy complete!(.*)", re.DOTALL)


# ---------------------------------------------------------------------------
# Result plumbing
# ---------------------------------------------------------------------------


@dataclass
class StageResult:
    """Structured outcome of a single OpenTofu stage invocation."""

    stage: str
    attempt: int
    exit_code: int
    ok: bool
    stdout_tail: str
    stderr_tail: str
    duration_ms: int
    diagnostics: List[Dict[str, Any]] = field(default_factory=list)
    artifacts: Dict[str, Any] = field(default_factory=dict)
    log_ref: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """Return a JSON friendly representation with a stable key set."""
        return {
            "stage": self.stage,
            "attempt": self.attempt,
            "exit_code": self.exit_code,
            "ok": self.ok,
            "stdout_tail": self.stdout_tail,
            "stderr_tail": self.stderr_tail,
            "duration_ms": self.duration_ms,
            "diagnostics": list(self.diagnostics),
            "artifacts": dict(self.artifacts),
            "log_ref": self.log_ref,
        }


def _make_diag(
    severity: str,
    message: str,
    file: Optional[str] = None,
    line: Optional[int] = None,
    column: Optional[int] = None,
    snippet: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a normalized diagnostic record."""
    return {
        "severity": severity,
        "message": message,
        "file": file,
        "line": line,
        "column": column,
        "snippet": snippet,
    }


def _text(data: Optional[bytes]) -> str:
    """Decode raw subprocess bytes losslessly enough for display purposes."""
    return (data or b"").decode("utf-8", errors="replace")


def _tail(data: Optional[bytes]) -> str:
    """Decode the last :data:`TAIL_BYTES` bytes of ``data``."""
    return (data or b"")[-TAIL_BYTES:].decode("utf-8", errors="replace")


def _stderr_diagnostics(text: str, limit: int = 50) -> List[Dict[str, Any]]:
    """Fallback mapping: turn non-empty stderr lines into error diagnostics."""
    return [
        _make_diag("error", ln.rstrip())
        for ln in (text or "").splitlines()
        if ln.strip()
    ][:limit]


def _as_int(value: Any) -> Optional[int]:
    """Best effort int coercion (JSON payloads occasionally carry strings)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except (TypeError, ValueError):
            return None
    return None


def _map_json_diagnostic(raw: Any) -> Optional[Dict[str, Any]]:
    """Map one entry of a ``tofu -json`` ``diagnostics`` array."""
    if not isinstance(raw, dict):
        return None
    severity = _SEVERITY_MAP.get(str(raw.get("severity")), "error")
    rng = raw.get("range") or {}
    if not isinstance(rng, dict):
        rng = {}
    start = rng.get("start") or {}
    if not isinstance(start, dict):
        start = {}
    snippet_obj = raw.get("snippet") or {}
    if not isinstance(snippet_obj, dict):
        snippet_obj = {}
    return _make_diag(
        severity,
        str(raw.get("summary", "") or ""),
        file=rng.get("filename"),
        line=_as_int(start.get("line")),
        column=_as_int(start.get("column")),
        snippet=snippet_obj.get("code") or None,
    )


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


class TofuRunner:
    """Execute OpenTofu stages for isolated per-session sandboxes.

    Concurrency model: a global :class:`asyncio.Semaphore` bounds how many
    children run at once, while a per-session :class:`asyncio.Lock` serializes
    stages belonging to the same sandbox (the session lock is always taken
    *inside* the global semaphore).
    """

    def __init__(
        self,
        workspace_root: Optional[str] = None,
        tofu_bin: Optional[str] = None,
        max_concurrency: int = 4,
        log_root: Optional[str] = None,
        extra_env: Optional[Dict[str, str]] = None,
        mode: Optional[TransportMode] = None,
        sidecar_url: Optional[str] = None,
    ) -> None:
        """Initialize the runner.

        Args:
            workspace_root: Root directory containing session sandboxes.
            tofu_bin: Path to tofu binary (inline mode only).
            max_concurrency: Maximum concurrent stage executions.
            log_root: Directory for audit logs.
            extra_env: Additional environment variables for tofu subprocesses.
            mode: Transport mode ("inline" or "sidecar"); defaults to TOFU_RUNNER_MODE env or "inline".
            sidecar_url: HTTP URL of the sidecar container (sidecar mode only); defaults to SIDECAR_DEFAULT_URL.
        """
        self.workspace_root = (
            workspace_root or os.environ.get("WORKSPACE_ROOT") or "/workspace/sandboxes"
        )
        self.tofu_bin = tofu_bin or os.environ.get("TOFU_BIN") or "tofu"
        self.log_root = log_root or os.path.join(self.workspace_root, "_logs")
        self.extra_env: Dict[str, str] = dict(extra_env or {})
        
        # Resolve transport mode: explicit arg > env var > default inline
        env_mode = os.environ.get("TOFU_RUNNER_MODE", "").strip().lower()
        if mode is not None:
            self.mode: TransportMode = mode
        elif env_mode in ("inline", "sidecar"):
            self.mode = env_mode  # type: ignore[assignment]
        else:
            self.mode = "inline"
        
        # Sidecar URL (only meaningful when mode=="sidecar")
        self.sidecar_url = (
            sidecar_url
            or os.environ.get("TOFU_SIDECAR_URL")
            or SIDECAR_DEFAULT_URL
        )
        
        try:
            self.max_concurrency = max(1, int(max_concurrency))
        except (TypeError, ValueError):
            self.max_concurrency = 4
        
        # Created lazily inside run(): binding a Semaphore outside of a running
        # loop is deprecated/unsafe on older interpreters.
        self._sem: Optional[asyncio.Semaphore] = None
        self._locks: Dict[str, asyncio.Lock] = {}
        
        logger.info(
            "TofuRunner initialized: mode=%s workspace_root=%s%s",
            self.mode,
            self.workspace_root,
            f" sidecar_url={self.sidecar_url}" if self.mode == "sidecar" else "",
        )

    # -- internals ---------------------------------------------------------

    def _session_lock(self, session_id: str) -> asyncio.Lock:
        """Get-or-create the mutex guarding one sandbox directory."""
        lock = self._locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[session_id] = lock
        return lock

    def _ensure_sem(self) -> asyncio.Semaphore:
        if self._sem is None:
            self._sem = asyncio.Semaphore(self.max_concurrency)
        return self._sem

    def _sidecar_post_blocking(self, url: str, payload: bytes, timeout_s: float) -> bytes:
        """Blocking HTTP POST to the sidecar (call via asyncio.to_thread)."""
        headers = {"Content-Type": "application/json"}
        token = os.environ.get("TOFU_SIDECAR_TOKEN", "").strip()
        if token:
            headers["X-Sidecar-Token"] = token
        req = Request(url, data=payload, headers=headers)
        with urlopen(req, timeout=timeout_s) as resp:
            if resp.status != 200:
                raise RuntimeError(
                    f"Sidecar returned HTTP {resp.status}: "
                    f"{resp.read().decode(errors='replace')}"
                )
            return resp.read()

    async def _run_via_sidecar(
        self,
        session_id: str,
        command: str,
        attempt: int,
    ) -> StageResult:
        """Delegate stage execution to the sidecar container via HTTP POST.

        Posts to <sidecar_url>/run with JSON body {session_id, command,
        attempt}. The blocking socket work runs on a worker thread so the
        event loop stays responsive for the whole stage duration. Raises
        RuntimeError on connection failure or non-2xx responses.
        """
        url = f"{self.sidecar_url.rstrip('/')}/run"
        payload = json.dumps(
            {"session_id": session_id, "command": command, "attempt": attempt}
        ).encode("utf-8")

        try:
            body_bytes = await asyncio.to_thread(
                self._sidecar_post_blocking,
                url,
                payload,
                float(STAGE_TIMEOUTS[command]),
            )
        except URLError as exc:
            raise RuntimeError(f"Cannot reach tofu runner sidecar at {url}: {exc}") from exc

        try:
            data = json.loads(body_bytes.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise RuntimeError(f"Sidecar returned invalid JSON: {exc}") from exc

        if not isinstance(data, dict):
            raise RuntimeError(f"Sidecar returned unexpected type: {type(data).__name__}")

        # Deserialize into StageResult (tolerate missing fields gracefully)
        return StageResult(
            stage=data.get("stage", command),
            attempt=data.get("attempt", attempt),
            exit_code=int(data.get("exit_code", -1)),
            ok=bool(data.get("ok", False)),
            stdout_tail=str(data.get("stdout_tail", "")),
            stderr_tail=str(data.get("stderr_tail", "")),
            duration_ms=int(data.get("duration_ms", 0)),
            diagnostics=list(data.get("diagnostics", [])),
            artifacts=dict(data.get("artifacts", {})),
            log_ref=data.get("log_ref"),
        )

    def _build_argv(self, command: str, cwd: Path) -> List[str]:
        """Assemble the argv vector for ``command`` (never a shell string)."""
        bin_arg = self.tofu_bin
        if command == "fmt":
            return [bin_arg, "fmt", "-recursive"]
        if command == "init":
            argv = [bin_arg, "init", "-input=false", "-no-color"]
            # F2.1: when services/state_backend.py materialised a generated S3
            # backend block in this sandbox, ADOPT the local state into the
            # remote backend silently. ``-reconfigure`` stops tofu from asking
            # about a backend change versus a stale
            # ``.terraform/terraform.tfstate``; ``-force-copy`` suppresses the
            # local->remote copy prompt that would otherwise stall forever
            # under ``-input=false``. The filename literal is DUPLICATED on
            # purpose (this module stays stdlib/import-light): it mirrors
            # ``services.state_backend.GEN_BACKEND_FILENAME``.
            if (cwd / "iacgenie_backend.gen.tf").exists():
                argv += ["-reconfigure", "-force-copy"]
            return argv
        if command == "validate":
            return [bin_arg, "validate", "-json", "-no-color"]
        if command == "plan":
            return [bin_arg, "plan", "-input=false", "-no-color", "-out=tfplan"]
        if command == "apply":
            argv = [bin_arg, "apply", "-auto-approve", "-input=false", "-no-color"]
            if (cwd / "tfplan").exists():
                argv.append("tfplan")
            return argv
        if command == "drift_plan":
            # F2.4/F7.1 Layer-A drift probe: refresh-only, never mutates state;
            # exit code 2 means "changes present" (-detailed-exitcode).
            return [bin_arg, "plan", "-refresh-only", "-detailed-exitcode", "-input=false", "-no-color"]
        # destroy (validated upstream, so this is the only remaining option)
        return [bin_arg, "destroy", "-auto-approve", "-input=false", "-no-color"]

    #: Exact-match environment variables considered safe to hand to a tofu
    #: child process (VFY-4.1 secret-exposure fix). Everything ELSE in the
    #: backend's environment — JWT_SECRET, POSTGRES_PASSWORD, DATABASE_URL,
    #: MINIO_SECRET_KEY, REDIS_PASSWORD, OpenBao-injected values — is
    #: STRIPPED. Rationale: a malicious configuration can execute arbitrary
    #: programs during plan/apply via ``data "external"``, and any inherited
    #: secret would ride back out through plan output, logs or artifacts.
    _SAFE_CHILD_ENV_EXACT = frozenset(
        {
            "PATH",
            "HOME",
            "USER",
            "LOGNAME",
            "SHELL",
            "TERM",
            "LANG",
            "TZ",
            "HOSTNAME",
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "NO_PROXY",
            "http_proxy",
            "https_proxy",
            "no_proxy",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
            "REQUESTS_CA_BUNDLE",
            "CURL_CA_BUNDLE",
            "TMPDIR",
            "TEMP",
            "TMP",
            "TF_PLUGIN_CACHE_DIR",
            "TF_IN_AUTOMATION",
            "CHECKPOINT_DISABLE",
        }
    )

    #: Prefixes considered safe (OpenTofu knobs and locale).
    #:
    #: F2.1 NOTE: the allow-list itself is UNTOUCHED. The single sanctioned way
    #: additional variables reach a child is :data:`CHILD_ENV_HOOK`, which
    #: injects ONLY state-bucket-scoped credentials (AWS_ACCESS_KEY_ID /
    #: AWS_SECRET_ACCESS_KEY / AWS_REGION) for the generated S3 backend - per
    #: sandbox, by design, and never straight from the ambient environment.
    _SAFE_CHILD_ENV_PREFIXES = ("TF_", "LC_")

    def _child_env(
        self,
        extra_env: Optional[Dict[str, str]],
        session_id: Optional[str] = None,
    ) -> Dict[str, str]:
        """Build the tofu child environment from an ALLOW-LIST (VFY-4.1).

        Args:
            extra_env: Caller-supplied overrides (merged LAST, always winning).
            session_id: Sandbox the child runs in; forwarded to
                :data:`CHILD_ENV_HOOK` so that hook can materialise this
                workspace's remote-state wiring. ``None`` skips the hook.

        Explicit ``extra_env`` (simulation overrides such as the floci
        endpoint) is merged LAST and always wins — callers pass only values
        they intend the child to see. A hook that RAISES is logged and ignored:
        losing remote state degrades a stage, breaking the stage would not.
        """
        env = {
            key: val
            for key, val in os.environ.items()
            if key in self._SAFE_CHILD_ENV_EXACT
            or key.startswith(self._SAFE_CHILD_ENV_PREFIXES)
        }
        env.setdefault("TF_IN_AUTOMATION", "1")
        env["CHECKPOINT_DISABLE"] = "1"
        if session_id and CHILD_ENV_HOOK is not None:
            try:
                hooked = CHILD_ENV_HOOK(session_id) or {}
                env.update(hooked)
            except Exception:  # noqa: BLE001 - the stage outranks the wiring
                logger.warning(
                    "state backend hook failed for session=%s",
                    session_id,
                    exc_info=True,
                )
        env.update(self.extra_env or {})
        env.update(extra_env or {})
        return env

    def _spawn(self, argv: List[str], cwd: Path, env: Dict[str, str]) -> Any:
        """Spawn a child process argv-only (see module policy)."""
        logger.debug("spawning tofu argv=%r cwd=%s", argv, str(cwd))
        return asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(cwd),
            env=env,
        )

    def _persist_log(
        self,
        session_id: str,
        command: str,
        attempt: int,
        stdout_text: str,
        stderr_text: str,
    ) -> Optional[str]:
        """Best effort audit trail; never breaks the caller."""
        try:
            log_dir = Path(self.log_root) / session_id
            log_dir.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime("%Y%m%d-%H%M%S")
            path = log_dir / f"{stamp}-{command}-a{attempt}.log"
            path.write_text(
                f"{stdout_text}\n--stderr--\n{stderr_text}",
                encoding="utf-8",
                errors="replace",
            )
            return str(path)
        except OSError as exc:  # pragma: no cover - depends on filesystem state
            logger.warning(
                "unable to persist tofu log for session=%s command=%s: %s",
                session_id,
                command,
                exc,
            )
            return None

    @staticmethod
    def _exit_code_of(proc: Any) -> int:
        """Resolve the numeric exit code of a (possibly faked) process object."""
        code = getattr(proc, "returncode", None)
        if isinstance(code, int) and not isinstance(code, bool):
            return code
        alt = getattr(proc, "rc", None)
        if isinstance(alt, int) and not isinstance(alt, bool):
            return alt
        if getattr(proc, "killed", False):
            return -9
        return 0

    # -- public API --------------------------------------------------------

    async def run(
        self,
        session_id: str,
        command: str,
        attempt: int = 1,
        timeout: Optional[float] = None,
        extra_env: Optional[Dict[str, str]] = None,
    ) -> StageResult:
        """VFY-4.2 metrics wrapper around :meth:`_run_impl`.

        Records ``tofu_stage_duration_seconds{stage,outcome}`` for every stage
        execution that produced a :class:`StageResult` (inline or sidecar
        transport alike). Hostile-input ``ValueError``s raised before any
        execution are deliberately NOT counted. Recording is best-effort: a
        metrics failure must never break a stage run.
        """
        started = time.monotonic()
        result = await self._run_impl(
            session_id, command, attempt=attempt, timeout=timeout, extra_env=extra_env
        )
        duration = time.monotonic() - started
        try:
            from utils.metrics import record_tofu_stage

            record_tofu_stage(
                result.stage or command, self._metric_outcome(result), duration
            )
        except Exception:  # pragma: no cover - metrics must never bite
            logger.debug("tofu stage metric recording failed", exc_info=True)
        return result

    @staticmethod
    def _metric_outcome(result: "StageResult") -> str:
        """Classify a stage result into the ``outcome`` metric label."""
        if result.ok:
            return "success"
        blob = " ".join(
            str(d.get("message", "")) for d in (result.diagnostics or [])
        ).lower()
        if "timed out" in blob:
            return "timeout"
        return "error"

    async def _run_impl(
        self,
        session_id: str,
        command: str,
        attempt: int = 1,
        timeout: Optional[float] = None,
        extra_env: Optional[Dict[str, str]] = None,
    ) -> StageResult:
        """Run one OpenTofu stage inside ``session_id``'s workspace directory.

        Dispatches to either inline subprocess execution or sidecar HTTP depending
        on the runner's configured transport mode (``self.mode``).
        """
        started = time.monotonic()

        def elapsed_ms() -> int:
            return int((time.monotonic() - started) * 1000)

        def failure(
            message: str, *, tail_out: str = "", tail_err: str = ""
        ) -> StageResult:
            logger.warning(
                "tofu %s failed for session=%s: %s", command, session_id, message
            )
            return StageResult(
                stage=command,
                attempt=attempt,
                exit_code=-1,
                ok=False,
                stdout_tail=tail_out,
                stderr_tail=tail_err,
                duration_ms=elapsed_ms(),
                diagnostics=[_make_diag("error", message)],
                artifacts={},
                log_ref=None,
            )

        # (a) closed command set
        if command not in VALID_COMMANDS:
            raise ValueError(f"unsupported tofu command: {command!r}")

        # (b) strict session id sanitisation (no traversal, no metacharacters)
        sid = session_id if isinstance(session_id, str) else ""
        if not _SESSION_ID_RE.fullmatch(sid):
            raise ValueError(f"invalid session id: {session_id!r}")

        # VFY-2.1: dispatch to sidecar if mode=="sidecar"
        if self.mode == "sidecar":
            try:
                result = await self._run_via_sidecar(sid, command, attempt)
                # Ensure duration reflects total time including HTTP overhead
                result.duration_ms = elapsed_ms()
                return result
            except RuntimeError as exc:
                # Connection/protocol failure → degrade to inline as fallback?
                # For now, propagate as a failure (no automatic fallback).
                return failure(f"Sidecar transport failed: {exc}")

        # INLINE MODE BELOW (original implementation)
        # (c) workspace existence guard
        cwd = Path(self.workspace_root) / sid
        if not cwd.is_dir():
            return failure(f"workspace directory does not exist: {cwd}")

        # F2.1 ORDER MATTERS: the child env is built FIRST because the
        # state-backend hook materialises this sandbox's generated backend block
        # as a side effect - ``_build_argv`` inspects that very file to decide
        # whether ``init`` needs ``-reconfigure -force-copy``. Building argv
        # first would miss the flags on exactly the transition run that needs
        # them (local state -> remote backend).
        env = self._child_env(extra_env, sid)
        argv = self._build_argv(command, cwd)

        sem = self._ensure_sem()
        async with sem:
            async with self._session_lock(sid):
                # (g) spawn argv-only
                try:
                    proc = await self._spawn(argv, cwd, env)
                except FileNotFoundError:
                    return failure(f"tofu binary not found: {self.tofu_bin}")
                except OSError as exc:
                    return failure(f"failed to launch tofu binary: {exc}")

                # (h) bounded execution
                eff_timeout = (
                    float(timeout)
                    if timeout is not None
                    else float(STAGE_TIMEOUTS[command])
                )
                try:
                    stdout_raw, stderr_raw = await asyncio.wait_for(
                        proc.communicate(), timeout=eff_timeout
                    )
                except asyncio.TimeoutError:
                    try:
                        proc.kill()
                    except Exception:  # pragma: no cover - defensive
                        logger.debug(
                            "kill raised for session=%s command=%s", sid, command
                        )
                    try:
                        await proc.wait()
                    except Exception:  # pragma: no cover - defensive
                        logger.debug("wait raised after kill for session=%s", sid)
                    return failure(f"{command} timed out after {eff_timeout}s")

                # (i) decode
                stdout_text = _text(stdout_raw)
                stderr_text = _text(stderr_raw)
                exit_code = self._exit_code_of(proc)
                ok = exit_code == 0

                # (j) stage specific diagnostics / artifacts
                diagnostics: List[Dict[str, Any]] = []
                artifacts: Dict[str, Any] = {}

                if command == "validate":
                    diagnostics = self._validate_diagnostics(
                        stdout_text, stderr_text, exit_code
                    )
                elif command == "plan":
                    if exit_code != 0:
                        diagnostics = _stderr_diagnostics(stderr_text)
                    else:
                        artifacts = await self._plan_artifacts(
                            argv, cwd, env, eff_timeout
                        )
                elif command == "apply":
                    if ok:
                        artifacts = self._apply_artifacts(stdout_text)
                    else:
                        diagnostics = _stderr_diagnostics(stderr_text)
                elif command == "destroy":
                    if ok:
                        artifacts = self._destroy_artifacts(stdout_text)
                    else:
                        diagnostics = _stderr_diagnostics(stderr_text)
                else:  # fmt / init
                    if not ok:
                        diagnostics = _stderr_diagnostics(stderr_text)

                # (k) best effort audit log
                log_ref = self._persist_log(
                    sid, command, attempt, stdout_text, stderr_text
                )

                if not ok:
                    logger.warning(
                        "tofu %s exited %s for session=%s: %s",
                        command,
                        exit_code,
                        sid,
                        stderr_text[:500].strip(),
                    )

                return StageResult(
                    stage=command,
                    attempt=attempt,
                    exit_code=exit_code,
                    ok=ok,
                    stdout_tail=_tail(stdout_raw),
                    stderr_tail=_tail(stderr_raw),
                    duration_ms=elapsed_ms(),
                    diagnostics=diagnostics,
                    artifacts=artifacts,
                    log_ref=log_ref,
                )

    # -- stage helpers -----------------------------------------------------

    @staticmethod
    def _validate_diagnostics(
        stdout_text: str, stderr_text: str, exit_code: int
    ) -> List[Dict[str, Any]]:
        """Parse ``tofu validate -json`` output, falling back to stderr.

        ``tofu validate -json`` emits NDJSON: one JSON object per line, with
        diagnostics attached to the FINAL line (``{"valid": ..., ...}``). A
        single ``json.loads`` over the whole stream therefore fails on any
        real run, and the stderr fallback is EMPTY under ``-json`` (errors go
        to stdout) — which left the repair loop with zero diagnostics and an
        immediate 'identical diagnostics' escalation. Parse every line and
        keep the diagnostics of the last object that carries them.
        """
        collected: List[Dict[str, Any]] = []
        parsed_any = False
        for line in (stdout_text or "").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except (ValueError, TypeError):
                continue
            if not isinstance(obj, dict):
                continue
            parsed_any = True
            raw_items = obj.get("diagnostics")
            if isinstance(raw_items, list):
                collected = [
                    diag
                    for diag in (_map_json_diagnostic(item) for item in raw_items)
                    if diag is not None
                ]
        if parsed_any:
            return collected

        if exit_code != 0:
            diags = _stderr_diagnostics(stderr_text)
            if not diags:
                # Plugin crashes / fatal tofu errors sometimes land on STDOUT
                # as plain text (not JSON) while stderr stays empty — treat
                # non-empty stdout lines as the diagnostic source so the
                # repair loop is never blind.
                stdout_lines = [
                    ln.strip()
                    for ln in (stdout_text or "").splitlines()
                    if ln.strip() and not ln.lstrip().startswith("{")
                ]
                if stdout_lines:
                    diags = _stderr_diagnostics("\n".join(stdout_lines))
            return diags
        return []

    async def _plan_artifacts(
        self,
        argv: List[str],
        cwd: Path,
        env: Dict[str, str],
        eff_timeout: float,
    ) -> Dict[str, Any]:
        """Inspect the saved plan file; never raises."""
        tfplan_path = str(cwd / "tfplan")
        artifacts: Dict[str, Any] = {"tfplan": tfplan_path}
        show_argv = [argv[0], "show", "-json", "tfplan"]
        try:
            proc = await self._spawn(show_argv, cwd, env)
            stdout_raw, _stderr_raw = await asyncio.wait_for(
                proc.communicate(), timeout=min(60.0, float(eff_timeout))
            )
            data = json.loads(_text(stdout_raw))
        except Exception as exc:  # noqa: BLE001 - artifact extraction is optional
            logger.debug("tofu show -json unavailable (%s)", exc)
            return artifacts

        if not isinstance(data, dict):
            return artifacts

        changes = data.get("resource_changes") or []
        if not isinstance(changes, list):
            changes = []

        def _count(action) -> int:
            # ``action`` may be a single word or a tuple of synonymous words:
            # OpenTofu emits "create" for additions where legacy Terraform
            # emitted "add" — both spellings must count.
            if isinstance(action, str):
                action = (action,)
            total = 0
            for change in changes:
                if not isinstance(change, dict):
                    continue
                meta = change.get("change") or {}
                if not isinstance(meta, dict):
                    continue
                actions = meta.get("actions") or []
                if not isinstance(actions, list):
                    continue
                if any(word in actions for word in action):
                    total += 1
            return total

        artifacts["planned_add"] = _count(("add", "create"))
        artifacts["planned_change"] = _count("update")
        artifacts["planned_destroy"] = _count("delete")
        return artifacts

    async def show_plan_json(self, session_id: str) -> "Optional[Dict[str, Any]]":
        """Run ``tofu show -json tfplan`` in the session sandbox and return the decoded plan.

        Returns None (never raises for environmental gaps) when: transport mode is sidecar,
        the workspace/tfplan is missing, the binary cannot spawn, the call times out (<=60s),
        or stdout is not a JSON object. Raises ValueError ONLY for an invalid session id
        (same _SESSION_ID_RE rule as run()). argv-only per module security policy.
        """
        sid = session_id if isinstance(session_id, str) else ""
        if not _SESSION_ID_RE.fullmatch(sid):
            raise ValueError(f"invalid session id: {session_id!r}")

        if self.mode == "sidecar":
            logger.info(
                "tofu show -json unavailable in sidecar transport (session=%s)", sid
            )
            return None

        cwd = Path(self.workspace_root) / sid
        if not cwd.is_dir() or not (cwd / "tfplan").is_file():
            logger.debug(
                "tofu show -json skipped for session=%s: no workspace/tfplan", sid
            )
            return None

        argv = [self.tofu_bin, "show", "-json", "tfplan"]
        env = self._child_env(None, sid)
        try:
            proc = await self._spawn(argv, cwd, env)
            stdout_raw, _stderr_raw = await asyncio.wait_for(
                proc.communicate(),
                timeout=min(60.0, float(STAGE_TIMEOUTS["plan"])),
            )
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:  # pragma: no cover - defensive
                logger.debug("kill raised for show -json session=%s", sid)
            try:
                await proc.wait()
            except Exception:  # pragma: no cover - defensive
                logger.debug("wait raised after kill for show -json session=%s", sid)
            logger.warning("tofu show -json timed out for session=%s", sid)
            return None
        except (FileNotFoundError, OSError) as exc:
            logger.warning(
                "cannot spawn tofu for show -json (session=%s): %s", sid, exc
            )
            return None
        except Exception as exc:  # noqa: BLE001 - inspection is strictly optional
            logger.debug("tofu show -json failed for session=%s: %s", sid, exc)
            return None

        try:
            data = json.loads(_text(stdout_raw))
        except (ValueError, TypeError) as exc:
            logger.debug("tofu show -json output unparsable for session=%s: %s", sid, exc)
            return None
        if not isinstance(data, dict):
            logger.debug("tofu show -json returned a non-object for session=%s", sid)
            return None
        return data

    @staticmethod
    def _apply_artifacts(stdout_text: str) -> Dict[str, Any]:
        """Extract the ``Apply complete!`` summary line, if present."""
        match = _APPLY_COMPLETE_RE.search(stdout_text or "")
        if not match:
            return {}
        added, changed, destroyed = match.group(2), match.group(3), match.group(4)
        return {
            "added": int(added),
            "changed": int(changed),
            "destroyed": int(destroyed),
            "summary": match.group(0).strip(),
        }

    @staticmethod
    def _destroy_artifacts(stdout_text: str) -> Dict[str, Any]:
        """Extract the ``Destroy complete!`` summary line, if present."""
        match = _DESTROY_COMPLETE_RE.search(stdout_text or "")
        if not match:
            return {}
        return {"summary": match.group(0).strip()}
