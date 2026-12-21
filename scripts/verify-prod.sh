#!/bin/bash
# =============================================================================
# verify-prod.sh — Post-deploy verification for the IaCGenie production stack
#
# Runs a sequence of tagged checks (CONTAINER, PORT, BACKEND, FRONTEND,
# KEYCLOAK, OPENBAO, LOGIN, CLEANLINESS, and optional PUBLIC) against a
# locally running deployment. Exits 0 only if every check passes; exits 1
# on the first failure, printing a diagnostic hint.
#
# Usage:
#   scripts/verify-prod.sh            # local checks only
#   scripts/verify-prod.sh --public   # additionally probe public endpoints
#
# LOGIN check reads credentials from environment variables:
#   SEED_USER_EMAIL, SEED_USER_PASSWORD
# (never pass secrets as command-line arguments).
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

COMPOSE_DIR="$REPO_ROOT/infra/docker-compose"
BASE_COMPOSE="$COMPOSE_DIR/docker-compose.base.yml"
PROD_OVERRIDE="$COMPOSE_DIR/environments/prod/docker-compose.override.yml"
PROD_ENV_FILE="$COMPOSE_DIR/environments/prod/.env"

BACKEND_URL="http://127.0.0.1:3003/api/health"
FRONTEND_URL="http://127.0.0.1:3002/"
KEYCLOAK_URL="http://127.0.0.1:8083/realms/master"
OPENBAO_SEAL_URL="http://127.0.0.1:8200/v1/sys/seal-status"
LOGIN_URL="http://127.0.0.1:3002/api/auth/login"
PUBLIC_APP_URL="https://app.iacgenie.com"
PUBLIC_OIDC_URL="https://auth.iacgenie.com/realms/iacgenie/.well-known/openid-configuration"

ONE_SHOT_SERVICES="workspace-init|minio-client"

# -----------------------------------------------------------------------------
# Colors (only when stdout is a TTY and terminal supports colors)
# -----------------------------------------------------------------------------
if [[ -t 1 ]] && command -v tput >/dev/null 2>&1 && [[ "$(tput colors 2>/dev/null || echo 0)" -ge 8 ]]; then
    RED="$(tput setaf 1)"; GREEN="$(tput setaf 2)"; BOLD="$(tput bold)"; RESET="$(tput sgr0)"
else
    RED=""; GREEN=""; BOLD=""; RESET=""
fi

pass() {
    printf '%s[PASS]%s %s\n' "$GREEN" "$RESET" "$1"
}

fail() {
    local tag="$1" msg="$2" hint="${3:-}"
    printf '\n%s[FAIL]%s %s: %s\n' "$RED" "$RESET" "$tag" "$msg" >&2
    if [[ -n "$hint" ]]; then
        printf '  %shint:%s %s\n' "$BOLD" "$RESET" "$hint" >&2
    fi
    exit 1
}

usage() {
    cat <<USAGE
Usage: $(basename "$0") [--public]

  (no flag)     Run local verification checks (CONTAINER..CLEANLINESS)
  --public      Additionally verify public endpoints (PUBLIC check)
USAGE
}

# -----------------------------------------------------------------------------
# Arg parsing
# -----------------------------------------------------------------------------
RUN_PUBLIC=false
for arg in "$@"; do
    case "$arg" in
        --public) RUN_PUBLIC=true ;;
        -h|--help) usage; exit 0 ;;
        *) printf 'Unknown argument: %s\n' "$arg" >&2; usage >&2; exit 2 ;;
    esac
done

# -----------------------------------------------------------------------------
# Check 1 CONTAINER — docker compose health of every service
# -----------------------------------------------------------------------------
check_container() {
    local compose_cmd json norm line name state health exit_code found_any
    command -v docker >/dev/null 2>&1 || fail CONTAINER "docker not found in PATH" "install docker and ensure it is running"
    command -v jq >/dev/null 2>&1 || fail CONTAINER "jq not found in PATH (required to parse 'docker compose ps --format json')" "install jq"

    compose_cmd=(docker compose)
    if [[ -f "$BASE_COMPOSE" ]]; then
        compose_cmd+=(-f "$BASE_COMPOSE")
    fi
    if [[ -f "$PROD_OVERRIDE" ]]; then
        compose_cmd+=(-f "$PROD_OVERRIDE")
    fi
    if [[ -f "$PROD_ENV_FILE" ]]; then
        compose_cmd+=(--env-file "$PROD_ENV_FILE")
    fi
    compose_cmd+=(ps --format json)

    json="$(cd "$COMPOSE_DIR" 2>/dev/null && "${compose_cmd[@]}" 2>/dev/null || true)"

    # Normalize: older compose emits a JSON array, newer emits NDJSON lines.
    norm="$(printf '%s\n' "$json" | jq -c '(if type=="array" then .[] else . end)' 2>/dev/null || true)"

    if [[ -z "$norm" ]]; then
        fail CONTAINER "no container status returned by 'docker compose ps'" \
            "is the stack up? run: docker compose -f infra/docker-compose/docker-compose.base.yml up -d"
    fi

    found_any=false
    while IFS= read -r line; do
        [[ -z "$line" ]] && continue
        found_any=true
        name="$(printf '%s' "$line" | jq -r '.Service // .Name // "unknown"')"
        state="$(printf '%s' "$line" | jq -r '.State // ""')"
        health="$(printf '%s' "$line" | jq -r '.Health // ""')"
        exit_code="$(printf '%s' "$line" | jq -r '.ExitCode // -1')"

        if [[ "$health" == "healthy" ]]; then
            continue
        fi
        # One-shot services are allowed to be exited-0 instead of healthy.
        if [[ "$state" == "exited" && "$exit_code" == "0" && "$name" =~ ^($ONE_SHOT_SERVICES) ]]; then
            continue
        fi
        fail CONTAINER "service '$name' is not healthy (state=${state:-unknown} health=${health:-none} exit=${exit_code})" \
            "check docker logs ${name}; then inspect: docker compose ps"
    done <<< "$norm"

    [[ "$found_any" == "true" ]] || fail CONTAINER "no services found in compose output" \
        "check docker compose ps manually"

    pass "CONTAINER: all services healthy (one-shots workspace-init/minio-client exited-0)"
}

# -----------------------------------------------------------------------------
# Check 2 PORT — TCP listeners for every platform port
# -----------------------------------------------------------------------------
check_ports() {
    local entry port svc
    local port_checks=(
        "5432:postgres"
        "6379:redis"
        "6432:pgbouncer"
        "9000:minio"
        "8200:openbao"
        "8083:keycloak"
        "3000:gitea"
        "3002:frontend"
        "3003:backend"
    )
    command -v nc >/dev/null 2>&1 || fail PORT "nc (netcat) not found in PATH" "install netcat or use an alternative port probe"

    for entry in "${port_checks[@]}"; do
        port="${entry%%:*}"
        svc="${entry##*:}"
        if ! nc -z -w 2 127.0.0.1 "$port" >/dev/null 2>&1; then
            fail PORT "port $port ($svc) is not accepting connections on 127.0.0.1" \
                "check docker logs iacgenie_${svc}; verify published ports with: docker compose ps"
        fi
    done
    pass "PORT: all 9 platform ports reachable (5432,6379,6432,9000,8200,8083,3000,3002,3003)"
}

# -----------------------------------------------------------------------------
# Check 3 BACKEND — /api/health returns 200
# -----------------------------------------------------------------------------
check_backend() {
    command -v curl >/dev/null 2>&1 || fail BACKEND "curl not found in PATH" "install curl"
    local code
    code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "$BACKEND_URL" || true)"
    [[ "$code" == "200" ]] || fail BACKEND "$BACKEND_URL returned HTTP ${code:-no response} (expected 200)" \
        "check docker logs iacgenie_backend"
    pass "BACKEND: $BACKEND_URL -> 200"
}

# -----------------------------------------------------------------------------
# Check 4 FRONTEND — serves HTML (200 + <html / <!DOCTYPE)
# -----------------------------------------------------------------------------
check_frontend() {
    local body
    body="$(curl -fsS --max-time 10 "$FRONTEND_URL" 2>/dev/null || true)"
    if [[ -z "$body" ]]; then
        fail FRONTEND "$FRONTEND_URL did not return a response" "check docker logs iacgenie_frontend; check nginx/vite serving"
    fi
    if ! grep -qiE '<html|<!doctype' <<< "$body"; then
        fail FRONTEND "$FRONTEND_URL returned 200 but body does not look like HTML" \
            "check docker logs iacgenie_frontend; verify frontend build artifacts"
    fi
    pass "FRONTEND: $FRONTEND_URL -> 200 HTML"
}

# -----------------------------------------------------------------------------
# Check 5 KEYCLOAK — master realm reachable
# -----------------------------------------------------------------------------
check_keycloak() {
    local code
    code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 "$KEYCLOAK_URL" || true)"
    [[ "$code" == "200" ]] || fail KEYCLOAK "$KEYCLOAK_URL returned HTTP ${code:-no response} (expected 200)" \
        "check docker logs iacgenie_keycloak"
    pass "KEYCLOAK: $KEYCLOAK_URL -> 200"
}

# -----------------------------------------------------------------------------
# Check 6 OPENBAO — vault unsealed (sealed == false)
# -----------------------------------------------------------------------------
check_openbao() {
    command -v jq >/dev/null 2>&1 || fail OPENBAO "jq not found in PATH (required to parse seal-status)" "install jq"
    local raw sealed
    raw="$(curl -fsS --max-time 10 "$OPENBAO_SEAL_URL" 2>/dev/null || true)"
    if [[ -z "$raw" ]]; then
        fail OPENBAO "$OPENBAO_SEAL_URL did not return a response" "check docker logs iacgenie_openbao"
    fi
    sealed="$(printf '%s' "$raw" | jq -e '.sealed==false' 2>/dev/null || true)"
    [[ "$sealed" == "true" ]] || fail OPENBAO "OpenBao reports sealed!=false (seal-status: $(printf '%s' "$raw" | head -c 200))" \
        "unseal OpenBao: docker exec iacgenie_openbao bao operator unseal (or run playbook stage openbao-unseal)"
    pass "OPENBAO: $OPENBAO_SEAL_URL -> sealed=false"
}

# -----------------------------------------------------------------------------
# Check 7 LOGIN — single seeded-user login attempt (rate limit: 5/5min)
# Credentials come ONLY from env vars; tracing disabled before reading them.
# -----------------------------------------------------------------------------
check_login() {
    set +x
    local email password resp code body
    email="${SEED_USER_EMAIL:-}"
    password="${SEED_USER_PASSWORD:-}"
    if [[ -z "$email" || -z "$password" ]]; then
        fail LOGIN "SEED_USER_EMAIL and/or SEED_USER_PASSWORD not set in environment" \
            "export SEED_USER_EMAIL=<admin email> and SEED_USER_PASSWORD=<admin password> then re-run (secrets must never appear in argv)"
    fi

    # SINGLE attempt only — backend rate-limits 5 logins / 5 min per IP+email.
    # Capture status code AND body in this one request; never retry.
    # (Body goes to a temp file: multi-line JSON breaks naive suffix splitting.)
    local body_file
    body_file="$(mktemp)"
    code="$(curl -s --max-time 15 -o "$body_file" -w '%{http_code}' -X POST "$LOGIN_URL" \
        -H 'Content-Type: application/json' \
        -d "{\"email\":\"$email\",\"password\":\"$password\"}" || true)"
    body="$(cat "$body_file")"
    rm -f "$body_file"

    if [[ "$code" != "200" ]]; then
        fail LOGIN "POST $LOGIN_URL returned HTTP ${code:-no response} (expected 200)" \
            "check docker logs iacgenie_backend; verify seeded admin user exists in keycloak + users table"
    fi
    if [[ "$body" != *'"token"'* ]]; then
        fail LOGIN "POST $LOGIN_URL returned 200 but response body does not contain \"token\"" \
            "inspect backend auth handler; ensure JWT signing secret is configured in OpenBao"
    fi
    pass "LOGIN: POST $LOGIN_URL -> 200 with token in response body"
}

# -----------------------------------------------------------------------------
# Check 8 CLEANLINESS — no legacy/unrelated containers running
# -----------------------------------------------------------------------------
check_cleanliness() {
    local running bad
    command -v docker >/dev/null 2>&1 || fail CLEANLINESS "docker not found in PATH" "install docker"
    running="$(docker ps --format '{{.Names}}' 2>/dev/null || true)"
    if [[ -z "$running" ]]; then
        fail CLEANLINESS "'docker ps' returned nothing (is docker running?)" \
            "check that the docker daemon is up: docker info"
    fi
    # NOTE: this blocklist originally also covered lightserp, resume, clamav,
    # crowdsec, searxng, nsqd, grafana, prometheus and loki. Those are no longer
    # "legacy/unrelated": on the current unified single-VM architecture they are
    # intentional platform components — cloudflared exposes them as iacgenie.com
    # subdomains (search./clamav./crowdsec./resume./pagegen.), the CONTAINER check
    # above requires them healthy (they are part of the compose model), and
    # grafana/prometheus/loki/promtail are the monitoring stack. Keeping them here
    # made CLEANLINESS contradict CONTAINER so verification could never pass.
    # Only genuinely non-running legacy stacks remain guarded.
    for bad in n8n pagezen ollama; do
        if grep -qi -- "$bad" <<< "$running"; then
            fail CLEANLINESS "unexpected container running: *${bad}*" \
                "stop it: docker stop <container>; remove it from the compose profile if unwanted"
        fi
    done
    pass "CLEANLINESS: none of the forbidden legacy stacks (n8n, pagezen, ollama) are running"
}

# -----------------------------------------------------------------------------
# Check 9 PUBLIC (optional, --public) — public app + OIDC discovery
# -----------------------------------------------------------------------------
check_public() {
    local code
    code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 "$PUBLIC_APP_URL" || true)"
    [[ "$code" == "200" ]] || fail PUBLIC "$PUBLIC_APP_URL returned HTTP ${code:-no response} (expected 200)" \
        "check cloudflared tunnel + docker logs iacgenie_frontend"
    code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 15 "$PUBLIC_OIDC_URL" || true)"
    [[ "$code" == "200" ]] || fail PUBLIC "$PUBLIC_OIDC_URL returned HTTP ${code:-no response} (expected 200)" \
        "check cloudflared tunnel + docker logs iacgenie_keycloak"
    pass "PUBLIC: $PUBLIC_APP_URL and OIDC discovery endpoint -> 200"
}

# -----------------------------------------------------------------------------
# Main
# -----------------------------------------------------------------------------
main() {
    printf '%s=== IaCGenie prod verification ===%s\n' "$BOLD" "$RESET"
    check_container
    check_ports
    check_backend
    check_frontend
    check_keycloak
    check_openbao
    check_login
    check_cleanliness
    if [[ "$RUN_PUBLIC" == "true" ]]; then
        check_public
    fi
    printf '\n%sALL CHECKS PASSED%s\n' "$GREEN$BOLD" "$RESET"
    exit 0
}

main "$@"
