# SPDX-License-Identifier: MPL-2.0
"""Docker-exec bridge for the IaCGenie CM deployment sandbox.

The backend container runs non-root WITHOUT a docker CLI, but the CM sandbox
(services/cm_runner.py) must launch throwaway node containers and run pinned
CM runner images against them. This sidecar is the thin RPC bridge: the
backend POSTs an argv vector + workspace path; the bridge executes docker on
its behalf over the mounted host socket and streams merged output back.

Contract (mirrors the tofu-runner sidecar hardening):
  * argv-only: the request carries a LIST of strings, never a shell string.
    Operations:
      - {"op": "run", "image": ..., "argv": [...], "workspace": ...,
         "labels": {...}, "name": ..., "detach": bool, "command": [...]}
        -> docker run [--rm|-d --name ...] [-v ws:/workspace] image command
      - {"op": "rm", "names": [...]}  -> docker rm -f each name
      - {"op": "ps", "filters": [...], "all": bool}
        -> docker ps [-a] --filter ... --format json-ish
      - {"op": "exec", "name": ..., "argv": [...], "user": ...}
        -> docker exec [-u USER] NAME argv... (argv-only; the target MUST carry
        the iacgenie-session label - exec into arbitrary containers is refused;
        ``user`` is limited to the EXEC_USERS allowlist)
  * workspace confinement: every -v source must live under
    BRIDGE_WORKSPACE_ROOT (/workspace/sandboxes).
  * image allowlist: BRIDGE_ALLOWED_IMAGES (comma-separated).
  * optional shared secret: when BRIDGE_TOKEN is set, requests must carry
    X-Bridge-Token equal to it.
  * output capped at 256 KiB, same as cm_runner.OUTPUT_CAP_BYTES.

Endpoints:
  POST /exec   -> {exit_code, timed_out, output_tail}
  GET  /health -> {status: ok}
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("cm-bridge")

ALLOWED_IMAGES = {i.strip() for i in os.getenv("BRIDGE_ALLOWED_IMAGES", "").split(",") if i.strip()}
WORKSPACE_ROOT = os.path.realpath(os.getenv("BRIDGE_WORKSPACE_ROOT", "/workspace/sandboxes"))
TOKEN = os.getenv("BRIDGE_TOKEN", "")
PORT = int(os.getenv("BRIDGE_PORT", "8090"))
OUTPUT_CAP = 256 * 1024
RUN_TIMEOUT = 600

#: exec target user allowlist: converge inside a sandbox node needs root for
#: package installs; anything else is refused (tight allowlist, not a regex zoo).
EXEC_USERS = frozenset({"root", "0"})

#: The backend writes sandboxes into ITS /workspace/sandboxes, which is the
#: ``iacgenie_workspaces`` Docker volume. The daemon resolves ``-v`` sources in
#: the HOST namespace, so a container-side path like
#: /workspace/sandboxes/cm/sandbox/X must be translated to the volume's host
#: mountpoint (<mountpoint>/cm/sandbox/X) before it reaches ``docker run``.
WORKSPACE_VOLUME = os.getenv("BRIDGE_WORKSPACE_VOLUME", "iacgenie_workspaces")
CONTAINER_WORKSPACE_PREFIX = os.getenv("BRIDGE_CONTAINER_WORKSPACE_PREFIX", "/workspace/sandboxes")


def _resolve_mountpoint() -> str:
    """Host-side mountpoint of the shared workspace volume ('' if unresolvable)."""
    try:
        proc = subprocess.run(  # noqa: S603
            ["docker", "volume", "inspect", WORKSPACE_VOLUME, "--format", "{{.Mountpoint}}"],
            capture_output=True, text=True, timeout=15,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:  # noqa: BLE001 - fall back to no translation
        pass
    return ""


MOUNT_POINT = _resolve_mountpoint()


def _host_workspace_path(workspace: str) -> str:
    """Translate a container-side workspace path to the daemon-visible path."""
    if not MOUNT_POINT:
        return workspace
    ws = str(workspace)
    if ws == CONTAINER_WORKSPACE_PREFIX:
        return MOUNT_POINT
    if ws.startswith(CONTAINER_WORKSPACE_PREFIX + "/"):
        return MOUNT_POINT + ws[len(CONTAINER_WORKSPACE_PREFIX):]
    return ws


def _confined(path: str) -> bool:
    try:
        return os.path.realpath(path).startswith(WORKSPACE_ROOT + os.sep) or os.path.realpath(path) == WORKSPACE_ROOT
    except Exception:
        return False


def _image_allowed(image: str) -> bool:
    if not ALLOWED_IMAGES:
        return True  # unset allowlist = permissive (dev convenience)
    return image in ALLOWED_IMAGES


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):  # noqa: A002 - base-class signature
        logger.debug("%s - %s", self.address_string(), format % args)

    def _send(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        if not TOKEN:
            return True
        return self.headers.get("X-Bridge-Token", "") == TOKEN

    def do_GET(self):  # noqa: N802
        if self.path == "/health":
            self._send(200, {"status": "ok"})
            return
        self._send(404, {"error": "not_found"})

    def do_POST(self):  # noqa: N802
        if self.path != "/exec":
            self._send(404, {"error": "not_found"})
            return
        if not self._authorized():
            self._send(401, {"error": "unauthorized"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length) or b"{}")
        except Exception as exc:
            self._send(400, {"error": f"bad_json: {exc}"})
            return

        op = str(req.get("op", ""))
        try:
            if op == "run":
                result = self._op_run(req)
            elif op == "rm":
                result = self._op_rm(req)
            elif op == "ps":
                result = self._op_ps(req)
            elif op == "inspect":
                result = self._op_inspect(req)
            elif op == "exec":
                result = self._op_exec(req)
            else:
                self._send(400, {"error": f"unknown_op: {op}"})
                return
            self._send(200, result)
        except Exception as exc:  # noqa: BLE001
            logger.exception("op %s failed", op)
            self._send(500, {"error": str(exc)})

    # --- operations ---------------------------------------------------------

    def _op_run(self, req: dict) -> dict:
        image = str(req.get("image", ""))
        if not _image_allowed(image):
            return {"exit_code": 125, "timed_out": False,
                    "output_tail": f"image not in bridge allowlist: {image}"}
        workspace = str(req.get("workspace", ""))
        if workspace and not _confined(workspace):
            return {"exit_code": 125, "timed_out": False,
                    "output_tail": f"workspace outside confinement root: {workspace}"}
        argv = [str(x) for x in req.get("argv", [])]
        if not argv:
            return {"exit_code": 125, "timed_out": False, "output_tail": "empty argv"}

        command = ["docker", "run"]
        detach = bool(req.get("detach"))
        if detach:
            command += ["-d"]
            name = str(req.get("name", "")).strip()
            if name:
                command += ["--name", name]
            for key, value in (req.get("labels") or {}).items():
                command += ["--label", f"{key}={value}"]
        else:
            command += ["--rm"]
        # Bare -e KEY forwarding (cm_runner never puts secret VALUES in argv).
        for env_key in req.get("env_keys") or []:
            env_key = str(env_key).strip()
            if env_key:
                command += ["-e", env_key]
        if workspace:
            host_ws = _host_workspace_path(workspace)
            command += ["-v", f"{host_ws}:/workspace", "-w", "/workspace"]
        # Air-gap doctrine: sandbox nodes converge from the image's OFFLINE
        # apt-cache and must never reach the network. ``network: "none"`` in
        # the request makes the node genuinely air-gapped (the runtime images
        # are built for exactly this; a reachable net would let a converge
        # paper over a missing cache entry instead of failing honestly).
        if str(req.get("network", "")).strip() == "none":
            command += ["--network", "none"]
        command.append(image)
        command += argv

        logger.info("run: %s", " ".join(command[:8]) + (" ..." if len(command) > 8 else ""))
        return self._spawn(command, req.get("timeout_seconds", RUN_TIMEOUT))

    def _op_rm(self, req: dict) -> dict:
        removed: list = []
        for name in req.get("names", []):
            name = str(name).strip()
            if not name or any(c in name for c in " \n\t"):
                continue
            proc = subprocess.run(["docker", "rm", "-f", name],  # noqa: S603
                                  capture_output=True, text=True, timeout=30)
            if proc.returncode == 0:
                removed.append(name)
        return {"removed": removed}

    def _op_inspect(self, req: dict) -> dict:
        image = str(req.get("image", "")).strip()
        if not image or any(c in image for c in " \n\t"):
            return {"exit_code": 1}
        proc = subprocess.run(["docker", "image", "inspect", image],  # noqa: S603
                              capture_output=True, text=True, timeout=30)
        return {"exit_code": proc.returncode}

    def _op_exec(self, req: dict) -> dict:
        """Run ``docker exec [-u USER] NAME argv...`` inside an existing node.

        The converge-in-node topology (card t_a24f8311) drives converge/verify
        INSIDE the sandbox node container instead of reaching it over a
        connection plugin. Fail closed at every step: unsafe names, empty
        argv, non-allowlisted users and targets WITHOUT the platform session
        label are all refusals, never a silent exec into someone else's box.
        """
        name = str(req.get("name", "")).strip()
        if not name or any(c in name for c in " \n\t"):
            return {"exit_code": 125, "timed_out": False,
                    "output_tail": f"invalid container name: {req.get('name')!r}"}
        argv = [str(x) for x in req.get("argv", [])]
        if not argv:
            return {"exit_code": 125, "timed_out": False, "output_tail": "empty argv"}
        user = str(req.get("user", "") or "").strip()
        if user and user not in EXEC_USERS:
            return {"exit_code": 125, "timed_out": False,
                    "output_tail": (
                        f"exec user not allowed: {user!r}; "
                        f"allowed users: {', '.join(sorted(EXEC_USERS))}"
                    )}
        # FAIL-CLOSED TARGET GATE: only containers this platform spawned (and
        # therefore labelled) may be exec'd into. The label vocabulary lives
        # in services/cm_sim_profiles.SESSION_LABEL - keep the literal in sync.
        probe = [
            "docker", "inspect",
            "--format", '{{index .Config.Labels "iacgenie-session"}}',
            name,
        ]
        labelled = False
        try:
            proc = subprocess.run(probe,  # noqa: S603
                                  capture_output=True, text=True, timeout=30)
            labelled = proc.returncode == 0 and bool((proc.stdout or "").strip())
        except Exception:  # noqa: BLE001 - a probe fault is a refusal, not a crash
            labelled = False
        if not labelled:
            return {"exit_code": 125, "timed_out": False,
                    "output_tail": (
                        f"refusing to exec into '{name}': not an iacgenie "
                        "sandbox container (missing iacgenie-session label)"
                    )}

        command = ["docker", "exec"]
        if user:
            command += ["-u", user]
        command.append(name)
        command += argv
        logger.info("exec: %s", " ".join(command[:8]) + (" ..." if len(command) > 8 else ""))
        return self._spawn(command, req.get("timeout_seconds", RUN_TIMEOUT))

    def _op_ps(self, req: dict) -> dict:
        command = ["docker", "ps"]
        if bool(req.get("all")):
            # -a: include EXITED containers so a crash-leaked node is still
            # enumerable (and removable) - teardown honesty over cosmetics.
            command.append("-a")
        command += ["--format", "{{json .}}"]
        for flt in req.get("filters", []):
            command += ["--filter", str(flt)]
        proc = subprocess.run(command, capture_output=True, text=True, timeout=30)  # noqa: S603
        rows = []
        for line in (proc.stdout or "").splitlines():
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
        return {"containers": rows}

    def _spawn(self, command: list, timeout: int) -> dict:
        try:
            proc = subprocess.run(command, capture_output=True, text=True,  # noqa: S603
                                  timeout=int(timeout))
            out = (proc.stdout or "") + (proc.stderr or "")
            if len(out) > OUTPUT_CAP:
                out = out[-OUTPUT_CAP:]
            return {"exit_code": proc.returncode, "timed_out": False, "output_tail": out}
        except subprocess.TimeoutExpired:
            return {"exit_code": None, "timed_out": True, "output_tail": "bridge: command timed out"}


def main() -> None:
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    logger.info("cm-bridge listening on :%d (allowlist=%d images, workspace_root=%s)",
                PORT, len(ALLOWED_IMAGES), WORKSPACE_ROOT)
    server.serve_forever()


if __name__ == "__main__":
    main()