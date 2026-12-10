#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""VFY-1.6 E2E — in-container orchestrator verify/repair walker.

Runs INSIDE the backend container against the LIVE stack components:
  * real TofuRunner (real `tofu` binary, shared /workspace/sandboxes volume)
  * real EventBroadcastService -> real Redis publish on workflow:<session_id>
  * real production node closures from WorkflowOrchestrator
      - _make_stage_node("validating", VERIFY_SEQUENCE, allow_repair=True)
      - _make_repair_node()
  * STUBBED coder agent (the only fake): deterministic repair output so the
    scenario is reproducible. The LLM repair path itself is exercised by the
    live generation run (scenario S2) and pinned by pytest
    tests/test_orchestrator_verify_loop.py.

Modes:
  pos — stub returns the FIXED main.tf  => validate fails once, repair #1,
        validate green, route_hint=advance.
  neg — stub returns the SAME broken main.tf (degenerate "unfixable" error)
        => identical-di diagnostics trip => status HUMAN_REVIEW.

Usage:
  python3 vfy_driver_walk.py --session-id SID --mode pos \
      --broken-file /tmp/vfy16_broken_main.tf --fixed-file /tmp/vfy16_fixed_main.tf \
      [--walk-timeout 300]

Result JSON is printed between <<<VFY16_DRIVER_BEGIN>>> / <<<VFY16_DRIVER_END>>>
markers on stdout (logs go to stderr and are ignored by the parser).
"""
import argparse
import asyncio
import hashlib
import json
import logging
import sys
import threading
import time

# `python3 /tmp/vfy_driver_walk.py` => sys.path[0]=/tmp; app packages live in /app.
if "/app" not in sys.path:
    sys.path.insert(0, "/app")
logging.disable(logging.INFO)  # keep stdout/stderr clean for the parser
logging.raiseExceptions = False  # app log format wants %(session_id)s; mute those dumps

BEGIN = "<<<VFY16_DRIVER_BEGIN>>>"
END = "<<<VFY16_DRIVER_END>>>"
MAX_WALK_STEPS = 12


class StubCoder:
    """Deterministic stand-in for AgentExecutor (CODER) during repair."""

    def __init__(self, files):
        self._files = files
        self.calls = []

    async def run_agent_task(self, *args, **kwargs):
        ctx = kwargs.get("context") or {}
        self.calls.append({"iteration": kwargs.get("iteration"), "repair": ctx.get("repair")})
        return {"success": True, "status": "completed", "result": {"files": self._files}}


def collect_events(stop_evt, channel, out_list):
    """Subscribe to workflow:<channel> in a thread; append parsed events."""
    try:
        from modules.workflow_engine.config import WorkflowConfig
        from modules.workflow_engine.redis_client import RedisClient

        cfg = WorkflowConfig.from_env()
        rc = RedisClient(config=cfg)
        rc.connect()
        pubsub = rc._client.pubsub(ignore_subscribe_messages=True)
        pubsub.subscribe(channel)
        while not stop_evt.is_set():
            msg = pubsub.get_message(timeout=0.25)
            if not msg:
                continue
            data = msg.get("data")
            if isinstance(data, str):
                try:
                    data = json.loads(data)
                except (json.JSONDecodeError, ValueError):
                    pass
            out_list.append({"channel": msg.get("channel"), "data": data, "t": round(time.time(), 3)})
        pubsub.close()
    except Exception as exc:  # pragma: no cover
        out_list.append({"collector_error": repr(exc)})


async def walk(session_id, mode, broken_content, fixed_content, walk_timeout):
    import os
    from pathlib import Path

    # Guarantee the workspace dir exists BEFORE the first stage spawn:
    # TofuRunner spawns with cwd=<root>/<sid>; a missing dir yields exit -1
    # spawn errors that waste a repair attempt (seen in VFY-1.6 dry-run).
    ws0 = Path(os.environ.get("WORKSPACE_ROOT", "/workspace/sandboxes")) / session_id
    ws0.mkdir(parents=True, exist_ok=True)

    from modules.workflow_engine.orchestrator import (
        WorkflowOrchestrator,
        VERIFY_SEQUENCE,
    )
    from modules.workflow_engine.event_broadcast import EventBroadcastService
    from modules.workflow_engine.redis_client import RedisClient
    from modules.workflow_engine.config import WorkflowConfig
    from services.tofu_runner import TofuRunner

    # --- real collaborators -------------------------------------------------
    cfg = WorkflowConfig.from_env()
    rc = RedisClient(config=cfg)
    rc.connect()
    broadcast = EventBroadcastService(redis_client=rc)

    stub_files = (
        [{"name": "main.tf", "content": fixed_content, "language": "hcl"}]
        if mode == "pos"
        else [{"name": "main.tf", "content": broken_content, "language": "hcl"}]
    )
    stub = StubCoder(stub_files)
    orch = WorkflowOrchestrator(
        event_broadcast=broadcast, agent_executor=stub, tofu_runner=TofuRunner()
    )

    validating_node = orch._make_stage_node("validating", VERIFY_SEQUENCE, True)
    repair_node = orch._make_repair_node()

    # --- event collection ---------------------------------------------------
    events = []
    stop_evt = threading.Event()
    thr = threading.Thread(
        target=collect_events, args=(stop_evt, f"workflow:{session_id}", events), daemon=True
    )
    thr.start()
    time.sleep(0.4)  # let the subscription land before nodes publish

    # --- initial state (mirrors tests/test_orchestrator_verify_loop.py) -----
    state = {
        "messages": [],
        "id": session_id,
        "prompt": "VFY-1.6 E2E forced-repair scenario",
        "status": "CODING",
        "current_iteration": 0,
        "max_iterations": 5,
        "retry_count": 0,
        "generated_code": "",
        "metadata": {},
        "stage_attempts": {},
        "diagnostic_hashes": {},
        "stage_cursor": {},
        "validation_results": {},
        "repair_count": 0,
        "repair_request": {},
    }

    trace = []
    steps = 0
    hint = ""
    t0 = time.time()
    try:
        while steps < MAX_WALK_STEPS and (time.time() - t0) < walk_timeout:
            steps += 1
            upd = await asyncio.wait_for(validating_node(state), timeout=walk_timeout)
            state.update(upd)
            hint = upd.get("route_hint", "")
            trace.append({
                "step": steps, "node": "validating", "hint": hint,
                "status": state.get("status"),
                "stage_attempts": dict(state.get("stage_attempts") or {}),
                "cursor": dict(state.get("stage_cursor") or {}),
            })
            if hint == "repair":
                steps += 1
                rup = await asyncio.wait_for(repair_node(state), timeout=walk_timeout)
                state.update(rup)
                trace.append({
                    "step": steps, "node": "repair",
                    "hint": rup.get("route_hint", ""),
                    "status": state.get("status"),
                    "repair_count": state.get("repair_count"),
                    "stub_calls": len(stub.calls),
                })
                continue  # loop back into validating (cursor resumes failed stage)
            if hint in ("advance", "human_review", "fail"):
                break
            if hint == "rerun":
                continue  # transient infra rerun: same node, cursor stage
            break  # unknown hint — stop and report what happened
    except asyncio.TimeoutError:
        trace.append({"error": "walk timeout"})
    finally:
        stop_evt.set()
        thr.join(timeout=5)

    # --- post-walk evidence --------------------------------------------------
    import os
    from pathlib import Path

    ws = Path(os.environ.get("WORKSPACE_ROOT", "/workspace/sandboxes")) / session_id
    files_on_disk = {}
    if ws.is_dir():
        for p in sorted(ws.rglob("*")):
            if p.is_file() and not p.name.startswith(".") and ".terraform" not in p.parts:
                rel = str(p.relative_to(ws))
                txt = p.read_text(encoding="utf-8", errors="replace")
                files_on_disk[rel] = {
                    "bytes": len(txt),
                    "sha256_12": hashlib.sha256(txt.encode()).hexdigest()[:12],
                }

    vr = state.get("validation_results") or {}
    return {
        "mode": mode,
        "session_id": session_id,
        "final_status": state.get("status"),
        "escalation_reason": state.get("escalation_reason"),
        "repair_count": state.get("repair_count"),
        "stage_attempts": state.get("stage_attempts"),
        "stub_calls": stub.calls,
        "steps": steps,
        "elapsed_s": round(time.time() - t0, 1),
        "trace": trace,
        "events": events,
        "event_types": [ (e.get("data") or {}).get("type") for e in events if isinstance(e.get("data"), dict) ],
        "validation_results": {
            k: {"ok": v.get("ok"), "exit_code": v.get("exit_code"),
                "diagnostics_count": len(v.get("diagnostics") or []),
                "stderr_tail": (v.get("stderr_tail") or "")[-400:]}
            for k, v in vr.items() if isinstance(v, dict)
        },
        "files_on_disk": files_on_disk,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--session-id", required=True)
    ap.add_argument("--mode", choices=("pos", "neg"), required=True)
    ap.add_argument("--broken-file", required=True)
    ap.add_argument("--fixed-file", required=True)
    ap.add_argument("--walk-timeout", type=float, default=300.0)
    args = ap.parse_args()

    broken = open(args.broken_file, encoding="utf-8").read()
    fixed = open(args.fixed_file, encoding="utf-8").read()

    result = {"fatal": None}
    try:
        result = asyncio.run(
            walk(args.session_id, args.mode, broken, fixed, args.walk_timeout)
        )
    except Exception as exc:  # pragma: no cover
        import traceback

        result = {"fatal": repr(exc), "tb": traceback.format_exc()[-2000:]}

    print(BEGIN)
    print(json.dumps(result, default=str))
    print(END)

    # VFY-4.2: dump the observability families this walk instrumented. The
    # walker runs the REAL orchestrator nodes in this short-lived process, so
    # its prometheus registry dies with the process — dumping here leaves
    # citable evidence (repair_loops_total, tofu_stage_duration_seconds, …)
    # in the acceptance log. Bucket lines are skipped to keep it terse; a
    # failed dump must never affect the walk verdict.
    try:
        from prometheus_client import REGISTRY, generate_latest

        body = generate_latest(REGISTRY).decode("utf-8")
        families = (
            "tofu_stage_duration_seconds",
            "repair_loops_total",
            "sim_apply_total",
            "sim_destroy_total",
        )
        print("<<<VFY42_METRICS_BEGIN>>>")
        for line in body.splitlines():
            if line.startswith("#"):
                print(line)
                continue
            if any(line.startswith(f) for f in families) and "_bucket" not in line:
                print(line)
        print("<<<VFY42_METRICS_END>>>")
    except Exception as exc:  # pragma: no cover - dump is best effort
        print(f"!!! VFY42 metrics dump failed: {exc!r}")

    return 0 if not result.get("fatal") else 2


if __name__ == "__main__":
    sys.exit(main())