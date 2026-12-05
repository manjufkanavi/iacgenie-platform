#!/usr/bin/env bash
# =============================================================================
# inv.sh — environment-aware inventory selector for iacgenie ansible runs
# =============================================================================
# Usage:
#   scripts/inv.sh dev   -> prints "inventory/dev.ini"
#   scripts/inv.sh prod  -> prints "inventory/prod.ini"
#
# Can be used as:  ansible-playbook -i "$(scripts/inv.sh prod)" site.yml
# =============================================================================
set -euo pipefail

env_target="${1:-}"
case "${env_target}" in
  dev)
    echo "inventory/dev.ini"
    ;;
  prod)
    echo "inventory/prod.ini"
    ;;
  *)
    echo "usage: $(basename "$0") <dev|prod>" >&2
    exit 2
    ;;
esac