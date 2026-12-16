#!/usr/bin/env bash
#
# Pre-push hook for iacgenie-platform: dual-remote sync
#   - GitHub (origin) is PRIMARY: git's native push handles it (its failure fails the push).
#   - Gitea (gitea.iacgenie.com) is the CI MIRROR: the hook mirrors the SAME refspecs to it,
#     warn-only (never fails the push).
#
# Install:
#   bash scripts/install-hooks.sh
#   (installs this script as .git/hooks/pre-push, executable; idempotent)
#
# Behavior:
#   - Checks if gitea.iacgenie.com is reachable (HTTP 2xx-4xx counts as UP; timeout via GITEA_TIMEOUT).
#   - If UP: mirrors the pushed refspecs to the NON-trigger remote (warn-only).
#     The hook NEVER pushes to the trigger remote — git's own push does that; doing it here
#     would race the native push's ref lock ("cannot lock ref ... is at X but expected Y").
#   - If DOWN: skips mirroring and prints a warning (the native push proceeds normally).
#     There is NO auto-backfill for this repo: re-sync manually when Gitea recovers
#     (git push gitea <branch>).
#   - Refspecs come from git's pre-push stdin (<local_ref> <remote_ref> lines); falls back
#     to the current branch if stdin is empty/unreadable (tag/detached pushes exit 0 earlier).
#
# CAVEAT: This hook does NOT propagate force-push semantics beyond the forwarded refspecs.
#         Avoid force-push on main. If a force-push is unavoidable, re-sync gitea manually.
#
# Auth: remote URLs are plain https:// (NO token in URLs or files). Credentials come
#       from the git credential helper (osxkeychain on macOS).
#
# Recursion guard: GIT_DUAL_SYNC=1 is set for the internal mirror push so this hook exits 0 immediately.
#
# Env knobs:
#   GITEA_REMOTE   (default: gitea)
#   GITEA_BASE_URL (default: https://gitea.iacgenie.com)
#   GITEA_TIMEOUT  (default: 5 seconds connect timeout)
#

set -euo pipefail

GITEA_REMOTE="${GITEA_REMOTE:-gitea}"
GITEA_BASE_URL="${GITEA_BASE_URL:-https://gitea.iacgenie.com}"
GITEA_TIMEOUT="${GITEA_TIMEOUT:-5}"

# Prevent recursive hook execution
if [ -n "${GIT_DUAL_SYNC:-}" ]; then
    exit 0
fi

# Colors
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

# The trigger remote is the first argument passed by git
TRIGGER_REMOTE="${1:-}"
CURRENT_BRANCH="$(git symbolic-ref --short HEAD 2>/dev/null || echo "")"

# If no branch, skip (likely a tag push or detached HEAD)
if [ -z "$CURRENT_BRANCH" ]; then
    exit 0
fi

echo ""
echo "--- Gitea Dual-Remote Sync ---"

# Function to check if Gitea is reachable (any HTTP response 2xx-4xx counts as UP)
check_gitea() {
    local status_code
    status_code=$(curl -s -o /dev/null -w "%{http_code}" --connect-timeout "$GITEA_TIMEOUT" --max-time "$((GITEA_TIMEOUT * 2))" "$GITEA_BASE_URL" 2>/dev/null || echo "000")

    if [[ "$status_code" -ge 200 && "$status_code" -lt 500 ]]; then
        return 0  # Up
    else
        return 1  # Down
    fi
}

# Internal push function: sets env var to prevent recursion.
# Forwards ALL arguments through so caller flags (e.g. --no-verify) actually apply.
push_internal() {
    GIT_DUAL_SYNC=1 git push "$@"
}

# Collect refspecs from git's pre-push stdin. Real format is FOUR whitespace-separated
# fields per line: "<local_ref> <local_sha> <remote_ref> <remote_sha>" (tab-separated).
# Reading only 2 fields would capture the local SHA as the remote ref (bug fixed 2026-12-16).
# bash 3.2-safe (macOS): avoid bare empty-array expansion under set -u.
REFSPECS=""
while read -r LOCAL_REF LOCAL_SHA REMOTE_REF REMOTE_SHA; do
    if [ -n "${REMOTE_REF:-}" ]; then
        if [ -z "$REFSPECS" ]; then
            REFSPECS="$LOCAL_REF:$REMOTE_REF"
        else
            REFSPECS="$REFSPECS $LOCAL_REF:$REMOTE_REF"
        fi
    fi
done
if [ -z "$REFSPECS" ]; then
    REFSPECS="$CURRENT_BRANCH"
fi

# Mirror target: the remote that is NOT the trigger remote.
if [ -z "$TRIGGER_REMOTE" ] || [ "$TRIGGER_REMOTE" = "$GITEA_REMOTE" ]; then
    MIRROR="origin"
else
    MIRROR="$GITEA_REMOTE"
fi

if check_gitea; then
    echo -e "${GREEN}✓${NC} Gitea ($GITEA_BASE_URL) is UP"
    echo "Mirroring [$REFSPECS] -> $MIRROR..."
    # shellcheck disable=SC2086
    if push_internal "$MIRROR" $REFSPECS --no-verify 2>&1; then
        echo -e "${GREEN}✓${NC} Mirrored to $MIRROR"
    else
        echo "Mirror push failed — retrying in 2s..."
        sleep 2
        # shellcheck disable=SC2086
        if push_internal "$MIRROR" $REFSPECS --no-verify 2>&1; then
            echo -e "${GREEN}✓${NC} Mirrored to $MIRROR (retry)"
        else
            echo -e "${RED}✗${NC} Failed to mirror to $MIRROR after retry (non-blocking)"
        fi
    fi
else
    echo -e "${YELLOW}⚠${NC} Gitea ($GITEA_BASE_URL) is DOWN — skipping mirror sync"
    echo -e "${YELLOW}⚠${NC} No auto-backfill for this repo - re-sync manually when Gitea recovers (git push $MIRROR $CURRENT_BRANCH)"
fi

echo "--- Sync Complete ---"
echo ""

exit 0