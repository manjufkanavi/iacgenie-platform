#!/usr/bin/env bash
# =============================================================================
# seed-dev-data.sh — Seed the local dev stack with dummy data
# =============================================================================
# Usage: ./scripts/seed-dev-data.sh
#
# What it does (requires the dev stack to be running: ./platform/run_local.sh up):
#   1. PostgreSQL  — inserts dummy users into the iacgenie DB
#   2. MinIO       — creates the dev bucket (idempotent) and uploads sample
#                    artifacts under the iacgenie bucket
#   3. Keycloak    — creates the "iacgenie" realm + iacgenie-platform client
#
# All credentials are read from infra/docker-compose/environments/dev/.env
#
# NOTE: dummy passwords below are for local development only.
# =============================================================================

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMPOSE_DIR="$REPO_ROOT/infra/docker-compose"
ENV_FILE="$COMPOSE_DIR/environments/dev/.env"

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

info()  { echo -e "${GREEN}[INFO]${NC}  $*"; }
warn()  { echo -e "${YELLOW}[WARN]${NC}  $*"; }
error() { echo -e "${RED}[ERROR]${NC} $*" >&2; }

if [[ ! -f "$ENV_FILE" ]]; then
    error "Missing env file: $ENV_FILE (copy .env.example first)"
    exit 1
fi

# shellcheck disable=SC1090,SC2154
set -a; source "$ENV_FILE"; set +a

POSTGRES_HOST=127.0.0.1
POSTGRES_PORT="${POSTGRES_PORT:-5432}"
POSTGRES_USER="${POSTGRES_USER:?missing POSTGRES_USER in .env}"
POSTGRES_PASSWORD="${POSTGRES_PASSWORD:?missing POSTGRES_PASSWORD in .env}"
POSTGRES_DB="${POSTGRES_DB:-iacgenie}"

MINIO_HOST=127.0.0.1
MINIO_API_PORT="${MINIO_API_PORT:-9000}"
MINIO_ROOT_USER="${MINIO_ROOT_USER:?missing MINIO_ROOT_USER in .env}"
MINIO_ROOT_PASSWORD="${MINIO_ROOT_PASSWORD:?missing MINIO_ROOT_PASSWORD in .env}"
MINIO_BUCKET="${MINIO_BUCKET:-iacgenie}"

KEYCLOAK_HOST=127.0.0.1
KEYCLOAK_PORT="${KEYCLOAK_PORT:-8083}"
KEYCLOAK_ADMIN_USER="${KEYCLOAK_ADMIN_USER:-admin}"
KEYCLOAK_ADMIN_PASSWORD="${KEYCLOAK_ADMIN_PASSWORD:?missing KEYCLOAK_ADMIN_PASSWORD in .env}"
KEYCLOAK_REALM="${KEYCLOAK_REALM:-iacgenie}"
KEYCLOAK_CLIENT_ID="${KEYCLOAK_CLIENT_ID:-iacgenie-platform}"

# -----------------------------------------------------------------------------
# 0. Preflight — probe service ports on the host
# -----------------------------------------------------------------------------
info "Checking that the dev stack is running..."
probe() {
    (exec 3<>"/dev/tcp/$1/$2") 2>/dev/null && exec 3>&- 3<&-
}
for pair in "postgres:$POSTGRES_PORT" "minio:$MINIO_API_PORT" "keycloak:$KEYCLOAK_PORT"; do
    host="${pair%%:*}"; port="${pair##*:}"
    if ! probe "$host" "$port"; then
        error "$host is not reachable on 127.0.0.1:$port. Start the stack first: ./platform/run_local.sh up"
        exit 1
    fi
done
info "Dev stack is running."

psql_exec() {
    PGPASSWORD="$POSTGRES_PASSWORD" psql \
        -h "$POSTGRES_HOST" -p "$POSTGRES_PORT" \
        -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
        -v ON_ERROR_STOP=1 "$@"
}

# -----------------------------------------------------------------------------
# 1. PostgreSQL — dummy users
# -----------------------------------------------------------------------------
info "Seeding ${POSTGRES_DB} with dummy users..."

# bcrypt cost-12 hash of 'password' (dev-only throwaway; never reuse in prod).
# VFY-1.6: previous constant was not a valid bcrypt('password') hash (login
# failed with INVALID_CREDENTIALS); regenerated + verified with bcrypt.checkpw.
DUMMY_PASS_HASH='$2b$12$t17OdmeqwfhnLiBZ8B66UuGU9N/ZgQnYkYKpc8GyFzy30icPKUioC'

psql_exec <<SQL
-- Dummy users for local development
-- VFY-1.6: column is `name` in the current schema (was `display_name` — INSERT
-- failed with UndefinedColumnError on re-seed).
INSERT INTO users (id, email, name, password_hash, role, is_active, email_verified, created_at, updated_at)
VALUES
    ('d9a3f8e1-1111-4444-8888-000000000001', 'alice@example.com', 'Alice Admin',   '${DUMMY_PASS_HASH}', 'admin',  TRUE,  TRUE,  NOW(), NOW()),
    ('d9a3f8e1-2222-4444-8888-000000000002', 'bob@example.com',   'Bob Developer', '${DUMMY_PASS_HASH}', 'user',   TRUE,  TRUE,  NOW(), NOW()),
    ('d9a3f8e1-3333-4444-8888-000000000003', 'carol@example.com', 'Carol Tester',  '${DUMMY_PASS_HASH}', 'viewer', TRUE,  FALSE, NOW(), NOW())
ON CONFLICT (email) DO NOTHING;
SQL

user_count="$(psql_exec -tAc 'SELECT COUNT(*) FROM users' 2>/dev/null || echo '?')"
info "Users in ${POSTGRES_DB}: ${user_count}"

# -----------------------------------------------------------------------------
# 2. MinIO — sample artifacts
# -----------------------------------------------------------------------------
info "Uploading sample artifacts to MinIO..."

docker run --rm \
    --network iacgenie_iacgenie-backend \
    --env MINIO_ROOT_USER="${MINIO_ROOT_USER}" \
    --env MINIO_ROOT_PASSWORD="${MINIO_ROOT_PASSWORD}" \
    --env MINIO_HOST="${MINIO_HOST}" \
    --env MINIO_API_PORT="${MINIO_API_PORT}" \
    --env MINIO_BUCKET="${MINIO_BUCKET}" \
    --entrypoint sh \
    "${MINIO_CLIENT_IMAGE:-minio/mc:latest}" \
    -c "
        set -e
        mc alias set local http://\${MINIO_HOST}:\${MINIO_API_PORT} \"\${MINIO_ROOT_USER}\" \"\${MINIO_ROOT_PASSWORD}\"
        mc mb --ignore-existing \"local/\${MINIO_BUCKET}\"
        echo 'seed artifact' > /tmp/hello.txt
        mc pipe \"local/\${MINIO_BUCKET}\"/hello.txt < /tmp/hello.txt
        echo 'iacgenie seed content' > /tmp/seed.md
        mc pipe \"local/\${MINIO_BUCKET}\"/seed.md < /tmp/seed.md
        mc ls \"local/\${MINIO_BUCKET}\"
    " || warn "MinIO upload step failed (is MinIO healthy?)"

info "MinIO bucket '${MINIO_BUCKET}' seeding complete."

# -----------------------------------------------------------------------------
# 3. Keycloak — dev realm + client
# -----------------------------------------------------------------------------
info "Initializing Keycloak realm '${KEYCLOAK_REALM}'..."

kc_api() {
    local method="$1" path="$2" body="${3:-}"
    local args=(-s -X "$method" \
        -H "Authorization: Bearer $KC_TOKEN" \
        -H "Content-Type: application/json")
    if [[ -n "$body" ]]; then
        args+=(-d "$body")
    fi
    curl "${args[@]}" "http://${KEYCLOAK_HOST}:${KEYCLOAK_PORT}${path}"
}

KC_TOKEN="$(curl -s -f \
    -d "grant_type=password&username=${KEYCLOAK_ADMIN_USER}&password=${KEYCLOAK_ADMIN_PASSWORD}" \
    "http://${KEYCLOAK_HOST}:${KEYCLOAK_PORT}/realms/master/protocol/openid-connect/token" \
    | sed -n 's/.*"access_token":"\([^"]*\)".*/\1/p' || true)"

if [[ -z "$KC_TOKEN" ]]; then
    warn "Could not obtain a Keycloak admin token — skipping realm import."
else
    # Create the realm (409 = already exists, that's fine)
    if kc_api POST "/admin/realms" \
        '{"realm":"'"${KEYCLOAK_REALM}"'","enabled":true,"displayName":"IaCGenie (dev)"}' \
        | grep -q "already exists"; then
        info "Realm '${KEYCLOAK_REALM}' already exists."
    fi

    # Ensure the platform client exists
    if ! kc_api GET "/admin/realms/${KEYCLOAK_REALM}/clients?clientId=${KEYCLOAK_CLIENT_ID}" \
        | grep -q '"clientId"'; then
        kc_api POST "/admin/realms/${KEYCLOAK_REALM}/clients" \
            '{"clientId":"'"${KEYCLOAK_CLIENT_ID}"'","enabled":true,"publicClient":false,"directAccessGrantsEnabled":true}' \
            >/dev/null || warn "Failed to create client '${KEYCLOAK_CLIENT_ID}'."
    fi

    # Ensure the dummy users exist in the realm
    for email in alice@example.com bob@example.com carol@example.com; do
        kc_api POST "/admin/realms/${KEYCLOAK_REALM}/users" \
            '{"username":"'"${email%%@*}"'","email":"'"${email}"'","enabled":true,"emailVerified":true,"firstName":"Dev","lastName":"User","credentials":[{"type":"password","value":"password","temporary":false}]}' \
            >/dev/null 2>&1 || true
    done

    info "Realm '${KEYCLOAK_REALM}' ready. Admin console: http://${KEYCLOAK_HOST}:${KEYCLOAK_PORT}/admin/"
fi

echo
info "Seeding complete."