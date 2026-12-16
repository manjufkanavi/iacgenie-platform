#!/usr/bin/env bash
#
# Pre-push hook for iacgenie-platform: dual-remote sync
#   - GitHub (origin) is PRIMARY: a push failure to origin fails the whole push (exit 1).
#   - Gitea (gitea.iacgenie.com) is the CI MIRROR: failures are warn-only (never fail the push).
#
# Install:
#   bash scripts/install-hooks.sh
#   (installs this script as .git/hooks/pre-push, executable; idempotent)
#
# Behavior:
#   - Checks if gitea.iacgenie.com is reachable (HTTP 2xx-4xx counts as UP; timeout via GITEA_TIMEOUT).
#   - If UP: pushes current branch to the trigger remote (blocking) and to Gitea (warn-only).
#   - If DOWN: pushes only to the trigger remote/origin and prints a warning.
#     There is NO auto-backfill for this repo: re-sync manually when Gitea recovers
#     (git push gitea <branch>).
#
# CAVEAT: This hook does NOT propagate force-pushes (it pushes non-force).
#         Avoid force-push on main. If a force-push is unavoidable, re-sync gitea manually.
#
# Auth: remote URLs are plain https:// (NO token in URLs or files). Credentials come
#       from the git credential helper (osxkeychain on macOS).
#
# Recursion guard: GIT_DUAL_SYNC=1 is set for all internal pushes so this hook exits 0 immediately.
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

# The trigger_remote is the first argument passed by git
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

# If Gitea is reachable, push to both remotes
if check_gitea; then
    echo -e "${GREEN}✓${NC} Gitea ($GITEA_BASE_URL) is UP"

    # Determine trigger remote
    if [ -z "$TRIGGER_REMOTE" ]; then
        TRIGGER_REMOTE="origin"
    fi

    # Push to the trigger remote first (blocking: failure fails the whole push)
    echo "Pushing to $TRIGGER_REMOTE..."
    if push_internal "$TRIGGER_REMOTE" "$CURRENT_BRANCH" 2>&1; then
        echo -e "${GREEN}✓${NC} Pushed to $TRIGGER_REMOTE"
    else
        echo -e "${RED}✗${NC} Failed to push to $TRIGGER_REMOTE"
        exit 1
    fi

    # Push to the OTHER remote using --no-verify + env var to prevent recursion (warn-only)
    if [ "$TRIGGER_REMOTE" != "$GITEA_REMOTE" ]; then
        echo "Pushing to $GITEA_REMOTE..."
        if push_internal "$GITEA_REMOTE" "$CURRENT_BRANCH" --no-verify 2>&1; then
            echo -e "${GREEN}✓${NC} Pushed to $GITEA_REMOTE"
        else
            echo -e "${RED}✗${NC} Failed to push to $GITEA_REMOTE (non-blocking)"
        fi
    else
        # Trigger was gitea, push to origin
        echo "Pushing to origin..."
        if push_internal "origin" "$CURRENT_BRANCH" --no-verify 2>&1; then
            echo -e "${GREEN}✓${NC} Pushed to origin"
        else
            echo -e "${RED}✗${NC} Failed to push to origin (non-blocking)"
        fi
    fi
else
    echo -e "${YELLOW}⚠${NC} Gitea ($GITEA_BASE_URL) is DOWN — pushing to GitHub only"
    echo -e "${YELLOW}⚠${NC} No auto-backfill for this repo - re-sync manually when Gitea recovers (git push gitea $CURRENT_BRANCH)"
    echo ""

    # When Gitea is down, always push to origin (never fail because Gitea is down)
    TARGET="$TRIGGER_REMOTE"
    if [ "$TARGET" = "$GITEA_REMOTE" ]; then
        TARGET="origin"
    fi
    if [ -z "$TARGET" ]; then
        TARGET="origin"
    fi

    echo "Pushing to $TARGET..."
    if push_internal "$TARGET" "$CURRENT_BRANCH" 2>&1; then
        echo -e "${GREEN}✓${NC} Pushed to $TARGET ($CURRENT_BRANCH)"
    else
        echo -e "${RED}✗${NC} Failed to push to $TARGET"
        exit 1
    fi
fi

echo "--- Sync Complete ---"
echo ""

exit 0
