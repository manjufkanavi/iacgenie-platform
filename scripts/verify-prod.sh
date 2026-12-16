#!/bin/bash
# =============================================================================
# verify-prod.sh — IaCGenie Platform production verification script
# Used by: prod-platform.yml Stage 9, CI/CD workflows, manual validation
# =============================================================================

set -euo pipefail

# Colors if available
if command -v tput >/dev/null 2>&1 && [ -t 1 ]; then
    RED=$(tput setaf 1)
    GREEN=$(tput setaf 2)
    YELLOW=$(tput setaf 3)
    RESET=$(tput sgr0)
else
    RED='' GREEN='' YELLOW='' RESET=''
fi

PASS_COUNT=0
FAIL_COUNT=0

pass() {
    echo "${GREEN}[PASS]${RESET} $1"
    ((PASS_COUNT++))
}

fail() {
    echo "${RED}[FAIL]${RESET} $1"
    echo "       Hint: $2"
    ((FAIL_COUNT++))
}

# Parse args
PUBLIC_CHECK=false
for arg in "$@"; do
    case $arg in
        --public) PUBLIC_CHECK=true ;;
    esac
done

echo "=========================================="
echo "IaCGenie Platform Production Verification"
echo "=========================================="
echo ""

# -----------------------------------------------------------------------------
# Check 1: CONTAINER health
# -----------------------------------------------------------------------------
echo "Check 1: Container health status..."
COMPOSE_PROJECT="${COMPOSE_PROJECT:-iacgenie}"

if docker compose ps --format json 2>/dev/null | jq -e '.[] | select(.Health != "healthy" and .State != "exited")' >/dev/null 2>&1; then
    UNHEALTHY=$(docker compose ps --format json 2>/dev/null | jq -r '.[] | select(.Health != "healthy" and .State != "exited") | .Name' | tr '\n' ', ')
    fail "CONTAINER" "Unhealthy containers: ${UNHEALTHY%,}. Check 'docker logs <container>' for errors."
else
    pass "CONTAINER — all services healthy or one-shots exited cleanly"
fi

# -----------------------------------------------------------------------------
# Check 2: PORT availability
# -----------------------------------------------------------------------------
echo "Check 2: Port availability..."
PORTS=(5432 6379 6432 9000 8200 8083 3000 3002 3003)
OPEN_PORTS=""
CLOSED_PORTS=""

for port in "${PORTS[@]}"; do
    if nc -z 127.0.0.1 "$port" 2>/dev/null; then
        OPEN_PORTS="$OPEN_PORTS $port"
    else
        CLOSED_PORTS="$CLOSED_PORTS $port"
    fi
done

if [ -n "$CLOSED_PORTS" ]; then
    fail "PORT" "Closed ports:${CLOSED_PORTS}. Expected open:${OPEN_PORTS}"
else
    pass "PORT — all expected ports open:${OPEN_PORTS}"
fi

# -----------------------------------------------------------------------------
# Check 3: BACKEND API health
# -----------------------------------------------------------------------------
echo "Check 3: Backend API health endpoint..."
if curl -fsS http://127.0.0.1:3003/api/health >/dev/null 2>&1; then
    pass "BACKEND — /api/health returned 200"
else
    fail "BACKEND" "Backend not responding on :3003/api/health. Check 'docker logs iacgenie_backend'."
fi

# -----------------------------------------------------------------------------
# Check 4: FRONTEND HTML
# -----------------------------------------------------------------------------
echo "Check 4: Frontend HTML response..."
FRONTEND_RESPONSE=$(curl -fsS http://127.0.0.1:3002/ 2>/dev/null || echo "")
if echo "$FRONTEND_RESPONSE" | grep -qE '(<html|<!DOCTYPE)'; then
    pass "FRONTEND — returned valid HTML"
else
    fail "FRONTEND" "Frontend on :3002 did not return HTML. Check 'docker logs iacgenie_frontend'."
fi

# -----------------------------------------------------------------------------
# Check 5: KEYCLOAK realm
# -----------------------------------------------------------------------------
echo "Check 5: Keycloak realm availability..."
if curl -fsS http://127.0.0.1:8083/realms/master >/dev/null 2>&1; then
    pass "KEYCLOAK — /realms/master returned 200"
else
    fail "KEYCLOAK" "Keycloak not responding on :8083/realms/master. Check 'docker logs iacgenie_keycloak'."
fi

# -----------------------------------------------------------------------------
# Check 6: OPENBAO unsealed
# -----------------------------------------------------------------------------
echo "Check 6: OpenBao seal status..."
SEAL_STATUS=$(curl -fsS http://127.0.0.1:8200/v1/sys/seal-status 2>/dev/null || echo '{}')
if echo "$SEAL_STATUS" | jq -e '.sealed == false' >/dev/null 2>&1; then
    pass "OPENBAO — unsealed (sealed=false)"
else
    SEALED=$(echo "$SEAL_STATUS" | jq -r '.sealed // "unknown"')
    fail "OPENBAO" "OpenBao is sealed=${SEALED}. Run unseal procedure with keys from GitHub secrets."
fi

# -----------------------------------------------------------------------------
# Check 7: LOGIN (seeded user)
# -----------------------------------------------------------------------------
echo "Check 7: Seeded user login..."
if [ -z "${SEED_USER_EMAIL:-}" ] || [ -z "${SEED_USER_PASSWORD:-}" ]; then
    fail "LOGIN" "SEED_USER_EMAIL or SEED_USER_PASSWORD not set in environment. Export them before running this check."
else
    # Disable xtrace to avoid logging credentials
    set +x
    LOGIN_RESPONSE=$(curl -fsS -X POST http://127.0.0.1:3002/api/auth/login \
        -H 'Content-Type: application/json' \
        -d "{\"email\":\"${SEED_USER_EMAIL}\",\"password\":\"${SEED_USER_PASSWORD}\"}" 2>/dev/null || echo '')
    
    if echo "$LOGIN_RESPONSE" | grep -q '"token"'; then
        pass "LOGIN — seeded user authenticated successfully (token received)"
    else
        fail "LOGIN" "Login failed for ${SEED_USER_EMAIL}. Response: ${LOGIN_RESPONSE:0:200}. Rate limit: 5 attempts/5min per IP+email."
    fi
    set -x
fi

# -----------------------------------------------------------------------------
# Check 8: CLEANLINESS (no foreign services)
# -----------------------------------------------------------------------------
echo "Check 8: Foreign service cleanliness..."
FOREIGN_PATTERNS="lightserp|resume|n8n|clamav|crowdsec|searxng|nsqd|pagezen|ollama|grafana|prometheus|loki"
RUNNING_CONTAINERS=$(docker ps --format '{{.Names}}' 2>/dev/null || echo '')
FOUND_FOREIGN=$(echo "$RUNNING_CONTAINERS" | grep -iE "$FOREIGN_PATTERNS" || true)

if [ -n "$FOUND_FOREIGN" ]; then
    fail "CLEANLINESS" "Foreign services detected: $(echo "$FOUND_FOREIGN" | tr '\n' ', '). These should have been stopped by T6 cleanup."
else
    pass "CLEANLINESS — no foreign services running"
fi

# -----------------------------------------------------------------------------
# Optional Check 9: PUBLIC endpoints (only with --public flag)
# -----------------------------------------------------------------------------
if [ "$PUBLIC_CHECK" = true ]; then
    echo "Check 9: Public endpoint accessibility..."
    
    APP_CODE=$(curl -fsS -o /dev/null -w '%{http_code}' https://app.iacgenie.com 2>/dev/null || echo '000')
    AUTH_CODE=$(curl -fsS -o /dev/null -w '%{http_code}' https://auth.iacgenie.com/realms/iacgenie/.well-known/openid-configuration 2>/dev/null || echo '000')
    
    if [ "$APP_CODE" = "200" ] && [ "$AUTH_CODE" = "200" ]; then
        pass "PUBLIC — app.iacgenie.com (${APP_CODE}) + auth.iacgenie.com (${AUTH_CODE}) both accessible"
    else
        fail "PUBLIC" "Public endpoints failed: app=${APP_CODE}, auth=${AUTH_CODE}. Check DNS/tunnel/nginx configuration."
    fi
fi

# -----------------------------------------------------------------------------
# Summary
# -----------------------------------------------------------------------------
echo ""
echo "=========================================="
echo "Verification Summary"
echo "=========================================="
echo "Passed: ${GREEN}${PASS_COUNT}${RESET}"
echo "Failed: ${RED}${FAIL_COUNT}${RESET}"
echo ""

if [ "$FAIL_COUNT" -eq 0 ]; then
    echo "${GREEN}ALL CHECKS PASSED${RESET}"
    exit 0
else
    echo "${RED}VERIFICATION FAILED${RESET} — ${FAIL_COUNT} check(s) failed"
    exit 1
fi