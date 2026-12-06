#!/bin/sh
# OpenBao Secret Injector — Docker entrypoint wrapper (best-effort, POSIX sh)
# Usage: inject-secrets.sh <service-name> -- <command> [args...]
#
# Behavior:
#   1. If /etc/openbao-config/<service>.json is missing, OpenBao is not
#      reachable, or no suitable interpreter (python3/python) exists, log a
#      warning and exec the command with the existing environment variables
#      (local-dev friendly — never bricks the app).
#   2. Otherwise hand off to openbao_injector.py (AppRole auth + KV v2
#      injection), which itself falls back to env vars when auth fails.
#
# Written in POSIX sh (no bash-isms) so it also works in slim/node images.

set -e

SERVICE_NAME="${1:?Usage: inject-secrets.sh <service-name> -- <command>}"
shift

CONFIG_PATH="/etc/openbao-config/${SERVICE_NAME}.json"

# Collect everything after the "--" separator into CMD_ARGS.
CMD_ARGS=""
FOUND_SEP=0
for arg in "$@"; do
  if [ "$arg" = "--" ]; then
    FOUND_SEP=1
    continue
  fi
  if [ "$FOUND_SEP" -eq 1 ]; then
    CMD_ARGS="$CMD_ARGS $arg"
  fi
done

# Pick an interpreter for the injector (python preferred).
INTERPRETER=""
if command -v python3 >/dev/null 2>&1; then
  INTERPRETER="python3"
elif command -v python >/dev/null 2>&1; then
  INTERPRETER="python"
fi

if [ ! -f "$CONFIG_PATH" ]; then
  echo "[inject-secrets] WARN: config $CONFIG_PATH not found — starting with existing env vars (no OpenBao injection)." >&2
  exec $CMD_ARGS
fi

if [ -z "$INTERPRETER" ]; then
  echo "[inject-secrets] WARN: no python interpreter available — starting with existing env vars." >&2
  exec $CMD_ARGS
fi

# Resolve OpenBao address from the service config (best effort).
PROBE_ADDR="$("$INTERPRETER" -c "
import json
try:
    cfg = json.load(open('${CONFIG_PATH}'))
    print(cfg.get('openbao_addr', 'http://127.0.0.1:8200'))
except Exception:
    print('http://127.0.0.1:8200')
" 2>/dev/null)"
PROBE_ADDR="${PROBE_ADDR:-http://127.0.0.1:8200}"

PROBE_HOST="${PROBE_ADDR#http://}"
PROBE_HOST="${PROBE_HOST%%/*}"
PROBE_PORT="${PROBE_HOST##*:}"
if [ "$PROBE_PORT" = "$PROBE_HOST" ]; then PROBE_PORT=8200; fi
PROBE_HOST="${PROBE_HOST%%:*}"

# Probe OpenBao reachability via a socket connect (portable, no /dev/tcp).
if ! "$INTERPRETER" -c "
import socket, sys
s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
s.settimeout(3)
try:
    s.connect(('${PROBE_HOST}', int('${PROBE_PORT}')))
except Exception:
    sys.exit(1)
finally:
    s.close()
" 2>/dev/null; then
  echo "[inject-secrets] WARN: OpenBao (${PROBE_ADDR}) unreachable — starting with existing env vars (no injection)." >&2
  exec $CMD_ARGS
fi

# AppRole credential dir (may fail under restricted caps — non-fatal).
mkdir -p /var/run/approle 2>/dev/null || true

exec "$INTERPRETER" /usr/local/bin/openbao_injector.py "$SERVICE_NAME" --$CMD_ARGS