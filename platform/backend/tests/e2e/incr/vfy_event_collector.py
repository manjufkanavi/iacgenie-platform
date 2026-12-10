#!/usr/bin/env python3
# SPDX-License-Identifier: MPL-2.0
"""VFY-1.6 E2E — in-container Redis event collector.

Runs INSIDE the backend container (needs the `redis` package + REDIS_URL).
Subscribes to workflow events and appends JSON lines to an output file.

Usage: python3 vfy_event_collector.py <pattern|channel> <outfile> <ttl_seconds>
Example: python3 vfy_event_collector.py 'workflow:*' /tmp/vfy16_events.jsonl 600

Each line: {"channel": ..., "data": <parsed json or raw str>, "received_at": ...}
Exits cleanly after ttl_seconds.
"""
import json
import logging
import sys
import time

# Running as `python3 /tmp/<script>.py` puts /tmp on sys.path[0]; the app
# packages live in /app (container WORKDIR). Mirror what stdin-exec gives us.
if "/app" not in sys.path:
    sys.path.insert(0, "/app")
# The app's log format interpolates %(session_id)s; our ad-hoc records lack it
# and logging would dump "--- Logging error ---" tracebacks everywhere.
logging.raiseExceptions = False


def main() -> int:
    if len(sys.argv) != 4:
        print("usage: vfy_event_collector.py <pattern|channel> <outfile> <ttl>", file=sys.stderr)
        return 2
    target, outfile, ttl = sys.argv[1], sys.argv[2], float(sys.argv[3])
    deadline = time.time() + ttl

    from modules.workflow_engine.config import WorkflowConfig
    from modules.workflow_engine.redis_client import RedisClient

    cfg = WorkflowConfig.from_env()
    rc = RedisClient(config=cfg)
    rc.connect()
    client = rc._client  # redis.Redis(decode_responses=True)

    pubsub = client.pubsub(ignore_subscribe_messages=True)
    if "*" in target:
        pubsub.psubscribe(target)
    else:
        pubsub.subscribe(target)

    with open(outfile, "a", encoding="utf-8") as fh:
        while time.time() < deadline:
            try:
                msg = pubsub.get_message(timeout=0.5)
            except Exception as exc:  # pragma: no cover - defensive
                fh.write(json.dumps({"error": repr(exc)}) + "\n")
                fh.flush()
                time.sleep(0.5)
                continue
            if not msg:
                continue
            chan = msg.get("channel")
            data = msg.get("data")
            parsed = data
            if isinstance(data, str):
                try:
                    parsed = json.loads(data)
                except (json.JSONDecodeError, ValueError):
                    parsed = data
            fh.write(
                json.dumps(
                    {"channel": chan, "data": parsed, "received_at": time.time()}
                )
                + "\n"
            )
            fh.flush()
    try:
        pubsub.close()
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())