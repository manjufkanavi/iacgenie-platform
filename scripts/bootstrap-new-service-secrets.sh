#!/bin/bash
# =============================================================================
# bootstrap-new-service-secrets.sh
# Generate a secret, store it in OpenBao FIRST, then export to GitHub.
# Per SECRET-MANAGEMENT-POLICY.md: OpenBao is the single source of truth.
#
# Usage:
#   ./scripts/bootstrap-new-service-secrets.sh <service> <field> [type]
#
# Arguments:
#   service  — service name (e.g. postgres, keycloak, newservice)
#   field    — field name (e.g. password, api_key)
#   type     — secret type: password (default) | hex | fernet
#
# Examples:
#   ./scripts/bootstrap-new-service-secrets.sh newservice api_key
#   ./scripts/bootstrap-new-service-secrets.sh backend signing_key hex
#   ./scripts/bootstrap-new-service-secrets.sh app encryption_key fernet
#
# Requirements:
#   - Run ON THE VM (needs OpenBao access at 127.0.0.1:8200 + ~/.bash_profile)
#   - gh CLI for the GitHub export step
# =============================================================================

set -euo pipefail

if [ $# -lt 2 ]; then
    echo "Usage: $0 <service> <field> [password|hex|fernet]" >&2
    exit 1
fi
SERVICE="$1"
FIELD="$2"
TYPE="${3:-password}"

export BAO_ADDR="${BAO_ADDR:-http://127.0.0.1:8200}"
# shellcheck disable=SC1090
source ~/.bash_profile 2>/dev/null || true

# Resolve the OpenBao credential from the environment (exported by the profile)
if [ -z "$BAO_TOKEN" ]; then
    export BAO_TOKEN="$OPENBAO_ROOT_TOKEN"
fi
if [ -z "$BAO_TOKEN" ]; then
    echo "ERROR: no OpenBao credential in environment — source ~/.bash_profile first" >&2
    exit 1
fi

# 1. Generate a value from the system entropy source, based on type
case "$TYPE" in
    password)
        VAL="$(head -c 24 /dev/urandom | base64 | tr -d '\n')"
        ;;
    hex)
        VAL="$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')"
        ;;
    fernet)
        VAL="$(head -c 32 /dev/urandom | base64 | tr '+/' '-_' | tr -d '=' | tr -d '\n')"
        ;;
    *)
        echo "ERROR: unknown type '$TYPE' (use password|hex|fernet)" >&2
        exit 1
        ;;
esac

# 2. Store in OpenBao FIRST (single source of truth)
KV_PATH="secret/${SERVICE}/${FIELD}"
bao kv put "$KV_PATH" value="$VAL" > /dev/null
echo "✓ Stored in OpenBao: $KV_PATH"

# Verify round-trip
STORED="$(bao kv get -field=value "$KV_PATH")"
if [ "$STORED" = "$VAL" ]; then
    echo "✓ Round-trip verification passed"
else
    echo "✗ VERIFICATION FAILED — value not stored correctly" >&2
    exit 1
fi

# 3. Export instructions (never echo the value itself)
GH_NAME="$(echo "${SERVICE}_${FIELD}" | tr '[:lower:]' '[:upper:]')"
EXPORT_CMD="bao kv get -field=value $KV_PATH | gh secret set $GH_NAME --repo manjufkanavi/iacgenie-platform"
echo ""
echo "Next step — export to GitHub repo secrets (machine with gh auth):"
printf '  %s\n' "$EXPORT_CMD"
