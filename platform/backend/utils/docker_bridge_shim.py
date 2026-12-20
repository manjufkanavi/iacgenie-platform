#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""Docker CLI shim: translates a subset of ``docker`` argv into CM-bridge RPC.

The backend container runs non-root WITHOUT a docker CLI, but the CM sandbox
(services/cm_runner.py, services/cm_sim_profiles.py) drives docker through an
argv vector. Rather than fork the runner, :func:`services.cm_runner.docker_binary`
points ``DOCKER_BIN`` at THIS script whenever no local docker CLI exists and a
bridge is configured. The shim presents a faithful-enough ``docker`` face for
exactly the commands the sandbox issues:

    docker image inspect IMAGE                       -> op=inspect  (exit code)
    docker run -d --name N --label k=v IMAGE CMD...  -> op=run      (detach)
    docker run --rm [-e KEY] -v WS:/workspace IMAGE CMD...
                                                     -> op=run      (workspace mount)
    docker ps [-aq] [--filter K=V] [--format FMT]  -> op=ps
        (no --format: ids one/line; --format: {{.ID}}/{{.Names}}/
         {{.Image}}/{{.Status}} substitution; -a/--all -> bridge all=true)
    docker rm -f ID [ID...]                          -> op=rm       (one/line out)
    docker exec [-u USER] NAME CMD...                -> op=exec     (converge-in-node)

Everything is argv-only and stateless: the shim never interprets a shell string,
never reads secrets, and forwards only what the bridge allowlist permits.
Bridge endpoint + optional token come from CM_BRIDGE_URL / CM_BRIDGE_TOKEN.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request

BRIDGE_URL = os.getenv("CM_BRIDGE_URL", "http://iacgenie_cm_bridge:8090").rstrip("/")
BRIDGE_TOKEN = os.getenv("CM_BRIDGE_TOKEN", "")
TIMEOUT = int(os.getenv("CM_BRIDGE_TIMEOUT", "600"))


def _rpc(payload: dict) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        BRIDGE_URL + "/exec",
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    if BRIDGE_TOKEN:
        req.add_header("X-Bridge-Token", BRIDGE_TOKEN)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _parse_run(argv: list) -> dict:
    """Parse the docker-run flag shapes the sandbox emits into a bridge request."""
    detach = False
    name = ""
    labels: dict = {}
    workspace = ""
    env_keys: list = []
    network = ""
    positional: list = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "-d":
            detach = True
        elif tok == "--rm":
            detach = detach  # --rm is the non-detach default; nothing to record
        elif tok == "--name" and i + 1 < len(argv):
            name = argv[i + 1]; i += 1
        elif tok == "--label" and i + 1 < len(argv):
            kv = argv[i + 1]
            if "=" in kv:
                k, v = kv.split("=", 1)
                labels[k] = v
            i += 1
        elif tok == "-v" and i + 1 < len(argv):
            src = argv[i + 1].split(":", 1)[0]
            if src.startswith("/"):
                workspace = src
            i += 1
        elif tok == "-w":
            i += 1  # working dir: the bridge always sets -w /workspace
        elif tok == "-e" and i + 1 < len(argv):
            env_keys.append(argv[i + 1].split("=", 1)[0]); i += 1
        elif tok == "--network" and i + 1 < len(argv):
            network = argv[i + 1]; i += 1
        else:
            positional.append(tok)
        i += 1

    image = positional[0] if positional else ""
    cmd_argv = positional[1:]
    return {
        "op": "run",
        "image": image,
        "argv": cmd_argv,
        "detach": detach,
        "name": name,
        "labels": labels,
        "workspace": workspace,
        "env_keys": env_keys,
        "network": network,
    }


def main() -> int:
    args = sys.argv[1:]
    if not args:
        print("docker-bridge-shim: empty invocation", file=sys.stderr)
        return 2

    sub = args[0]

    # docker image inspect IMAGE  -> exit code mirrors presence
    if sub == "image" and len(args) >= 3 and args[1] == "inspect":
        try:
            result = _rpc({"op": "inspect", "image": args[2]})
            return int(result.get("exit_code", 1))
        except Exception as exc:  # noqa: BLE001
            print(f"docker-bridge-shim: inspect failed: {exc}", file=sys.stderr)
            return 1

    # docker run ...
    if sub == "run":
        try:
            result = _rpc(_parse_run(args[1:]))
        except Exception as exc:  # noqa: BLE001
            print(f"docker-bridge-shim: run failed: {exc}", file=sys.stderr)
            return 125
        tail = str(result.get("output_tail", ""))
        if result.get("timed_out"):
            print(tail, file=sys.stderr)
            return 124
        if tail:
            stream = sys.stdout if int(result.get("exit_code", 1)) == 0 else sys.stderr
            stream.write(tail)
        return int(result.get("exit_code", 1))

    # docker ps [-a] [--filter K=V]... [--format FMT]
    #   no --format   -> container ids, one per line (the historical face)
    #   --format FMT  -> faithful substitution for the placeholder subset the
    #                    platform emits: {{.ID}}, {{.Names}}, {{.Image}},
    #                    {{.Status}}; unknown placeholders pass through
    #                    verbatim. Label maps are NOT substituted (docker's
    #                    JSON serialises them as an ambiguous comma-joined
    #                    string - callers match on NAMES instead).
    if sub == "ps":
        filters = [args[i + 1] for i, t in enumerate(args) if t == "--filter" and i + 1 < len(args)]
        show_all = any(t in ("-a", "--all") for t in args[1:])
        fmt = ""
        for i, t in enumerate(args):
            if t == "--format" and i + 1 < len(args):
                fmt = args[i + 1]
                break
        try:
            result = _rpc({"op": "ps", "filters": filters, "all": show_all})
        except Exception as exc:  # noqa: BLE001
            print(f"docker-bridge-shim: ps failed: {exc}", file=sys.stderr)
            return 1
        for row in result.get("containers", []):
            cid = str(row.get("ID", "") or row.get("Id", ""))
            if not fmt:
                if cid:
                    print(cid[:12])
                continue
            line = fmt
            line = line.replace("{{.ID}}", cid)
            line = line.replace("{{.Names}}", str(row.get("Names", "")))
            line = line.replace("{{.Image}}", str(row.get("Image", "")))
            line = line.replace("{{.Status}}", str(row.get("Status", "")))
            print(line)
        return 0

    # docker rm [-f] NAME|ID...  -> one line per removed container
    if sub == "rm":
        names = [a for a in args[1:] if not a.startswith("-")]
        try:
            result = _rpc({"op": "rm", "names": names})
        except Exception as exc:  # noqa: BLE001
            print(f"docker-bridge-shim: rm failed: {exc}", file=sys.stderr)
            return 1
        for name in result.get("removed", []):
            print(name)
        return 0

    # docker exec [-u USER] NAME CMD...  -> op=exec (converge-in-node topology)
    if sub == "exec":
        user = ""
        positional: list = []
        rest = args[1:]
        i = 0
        while i < len(rest):
            tok = rest[i]
            if tok == "-u" and i + 1 < len(rest):
                user = rest[i + 1]; i += 1
            elif tok.startswith("-u") and len(tok) > 2:
                user = tok[2:]  # glued -uUSER form
            else:
                positional.append(tok)
            i += 1
        name = positional[0] if positional else ""
        if not name:
            print("docker-bridge-shim: exec requires a container name", file=sys.stderr)
            return 2
        argv = positional[1:]
        payload = {"op": "exec", "name": name, "argv": argv}
        if user:
            payload["user"] = user
        try:
            result = _rpc(payload)
        except Exception as exc:  # noqa: BLE001
            print(f"docker-bridge-shim: exec failed: {exc}", file=sys.stderr)
            return 125
        tail = str(result.get("output_tail", ""))
        if result.get("timed_out"):
            print(tail, file=sys.stderr)
            return 124
        if tail:
            stream = sys.stdout if int(result.get("exit_code", 1)) == 0 else sys.stderr
            stream.write(tail)
        return int(result.get("exit_code", 1))

    print(f"docker-bridge-shim: unsupported subcommand '{sub}'", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())