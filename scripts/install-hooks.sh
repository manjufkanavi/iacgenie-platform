#!/usr/bin/env bash
#
# Install scripts/gitea-push-hook.sh as .git/hooks/pre-push (executable).
# Idempotent: safe to re-run; overwrites any existing pre-push hook with the current version.
#
set -euo pipefail

REPO_ROOT="$(git rev-parse --show-toplevel)"
SRC="$REPO_ROOT/scripts/gitea-push-hook.sh"
DEST="$REPO_ROOT/.git/hooks/pre-push"

if [ ! -f "$SRC" ]; then
    echo "ERROR: $SRC not found" >&2
    exit 1
fi

install -m 0755 "$SRC" "$DEST"
echo "Installed $SRC -> $DEST (executable)"
ls -l "$DEST"
