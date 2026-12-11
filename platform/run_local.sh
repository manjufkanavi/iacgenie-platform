#!/bin/bash
# =============================================================================
# run_local.sh — Run IaCGenie Platform locally (dev stack on Mac/Linux)
# =============================================================================
# Usage: ./run_local.sh [up|down|restart|logs|ps|verify|seed]
#
# Thin wrapper around the canonical compose files:
#   infra/docker-compose/docker-compose.base.yml
#   infra/docker-compose/environments/dev/docker-compose.override.yml
#   infra/docker-compose/environments/dev/.env   (created from .env.example)
#
# Core services on localhost:
#   PostgreSQL  127.0.0.1:5432
#   Redis       127.0.0.1:6379
#   MinIO       127.0.0.1:9000/9001 (API/console)
#   Keycloak    127.0.0.1:8083
#   Gitea       127.0.0.1:3000
#   IaCGenie   127.0.0.1:3002 (frontend) / :3003 (backend API)
#   Celery worker  (no published ports; consumes Redis queues generations +
#                  pipeline_phases; shares workspace/plugin-cache volumes)
#   Floci AWS emulator  127.0.0.1:4566 (dev profile; simulated-apply substrate)
#   Diagrammer  127.0.0.1:6002 (next-ai-draw-io sidecar + splash-proxy;
#               dev profile; image built on first up if missing)
# =============================================================================

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
COMPOSE_DIR="$REPO_ROOT/infra/docker-compose"
BASE_FILE="$COMPOSE_DIR/docker-compose.base.yml"
OVERRIDE_FILE="$COMPOSE_DIR/environments/dev/docker-compose.override.yml"
ENV_FILE="$COMPOSE_DIR/environments/dev/.env"
SEED_SCRIPT="$REPO_ROOT/scripts/seed-dev-data.sh"
DEV_CONFIG_TEMPLATES="$COMPOSE_DIR/configs/dev"

GREEN='\033[0;32m'
YELLOW='\033[1;33m'
RED='\033[0;31m'
NC='\033[0m'

info()  { echo -e "${GREEN}[INFO]${NC}  $*"; }
warn()  { echo -e "${YELLOW}[WARN]${NC}  $*"; }
error() { echo -e "${RED}[ERROR]${NC} $*" >&2; }

# -----------------------------------------------------------------------------
# Preflight
# -----------------------------------------------------------------------------
compose() {
    docker compose \
        -f "$BASE_FILE" \
        -f "$OVERRIDE_FILE" \
        --env-file "$ENV_FILE" \
        "$@"
}

ensure_env_file() {
    if [[ ! -f "$ENV_FILE" ]]; then
        info "No dev env file found at $ENV_FILE"
        cp "$COMPOSE_DIR/environments/dev/.env.example" "$ENV_FILE"
        chmod 600 "$ENV_FILE"
        warn "Created $ENV_FILE from template — review it before running the stack."
    fi
}

ensure_docker() {
    if ! docker info >/dev/null 2>&1; then
        error "Docker daemon is not reachable. Start Docker (OrbStack/Docker Desktop) and retry."
        exit 1
    fi
}

# -----------------------------------------------------------------------------
# Config provisioning (idempotent)
# Several services bind-mount config FILES from ${IACGENIE_CONFIG_DIR}. If the
# host path is missing, Docker auto-creates a *directory* and the container
# fails to start ("not a directory" mount error), aborting the whole `up`.
# Seed dev-friendly defaults from infra/docker-compose/configs/dev/ instead.
# -----------------------------------------------------------------------------
resolve_cfg_dir() {
    # IACGENIE_CONFIG_DIR from the env file (fallback: repo-relative default)
    local dir
    dir="$(grep -E '^IACGENIE_CONFIG_DIR=' "$ENV_FILE" 2>/dev/null | tail -n1 | cut -d= -f2-)"
    echo "${dir:-$HOME/.iacgenie/dev/config}"
}

resolve_secrets_dir() {
    local dir
    dir="$(grep -E '^IACGENIE_SECRETS_DIR=' "$ENV_FILE" 2>/dev/null | tail -n1 | cut -d= -f2-)"
    echo "${dir:-$HOME/.iacgenie/dev/secrets}"
}

# Build-if-missing for the diagrammer sidecar image (RUNBOOK: `up` reuses
# existing tags and never rebuilds — we only build when the tag is absent).
# Gated: only when starting the whole stack or the sidecar itself, so a
# subset `up postgres` never triggers a multi-minute npm build.
ensure_diagrammer_image() {
    local want=1 a img
    if (( $# > 0 )); then
        want=0
        for a in "$@"; do
            [[ "$a" == "iacgenie-diagrammer" || "$a" == "iacgenie-splash-proxy" ]] && want=1
        done
    fi
    (( want )) || return 0
    img="$(grep -E '^DIAGRAMMER_IMAGE=' "$ENV_FILE" 2>/dev/null | tail -n1 | cut -d= -f2- || true)"
    img="${img:-iacgenie-diagrammer:t1}"
    if docker image inspect "$img" >/dev/null 2>&1; then
        info "Diagrammer image $img present — reusing (never rebuild on up)."
        return 0
    fi
    info "Diagrammer image $img missing — building from infra/docker-compose/build/diagrammer ..."
    info "  (needs internet: GitHub archive of the pinned fork + draw.war ~50 MB)"
    if ! compose build iacgenie-diagrammer; then
        error "Diagrammer image build failed (internet required)."
        error "Stack will not include the diagrammer until this succeeds."
        exit 1
    fi
    docker image inspect "$img" --format 'Built diagrammer image: {{.Os}}/{{.Architecture}}' || true
}

# seed_one <dest-file> <template-file>: copy template only if dest missing.
# Also repairs the Docker-auto-created-directory mistake.
seed_one() {
    local dest="$1" template="$2"
    [[ -f "$template" ]] || { warn "Template missing, cannot seed $dest"; return 0; }
    if [[ -d "$dest" ]]; then
        # Docker created a directory where a file mount was expected — repair.
        rmdir "$dest" 2>/dev/null || rm -rf "$dest"
        warn "Removed stray directory at $dest (was blocking file mount)"
    fi
    if [[ ! -f "$dest" ]]; then
        mkdir -p "$(dirname "$dest")"
        cp "$template" "$dest"
        info "Seeded $(basename "$dest")"
    fi
}

ensure_configs() {
    local CFG_DIR SEC_DIR
    CFG_DIR="$(resolve_cfg_dir)"
    SEC_DIR="$(resolve_secrets_dir)"
    info "Ensuring dev config files under $CFG_DIR ..."

    # File mounts required by CORE services (must exist as files, not dirs).
    # OpenBao dev config (binds 0.0.0.0 so peers can reach it) + the injector
    # service-map JSONs used by the backend/lightserp entrypoint wrapper.
    seed_one "$CFG_DIR/openbao/openbao-dev.hcl"            "$DEV_CONFIG_TEMPLATES/openbao-dev.hcl"
    seed_one "$CFG_DIR/openbao/iacgenie-backend.json"      "$REPO_ROOT/infra/ansible/roles/openbao/files/configs/iacgenie-backend.json"

    # Directory mounts (just need to exist)
    mkdir -p "$CFG_DIR/keycloak" "$CFG_DIR/gitea"

    # Ensure the three core secrets files exist (keycloak admin/db, jwt).
    # Generated deterministically for local dev if absent — NEVER for prod.
    local sec_file
    for sec_file in keycloak_admin_password keycloak_db_password iacgenie_jwt_secret; do
        if [[ ! -f "$SEC_DIR/$sec_file.txt" ]]; then
            mkdir -p "$SEC_DIR"
            # deterministic-per-name local dev secret (not cryptographically strong)
            python3 -c "import hashlib,sys; print('dev_'+hashlib.sha256(sys.argv[1].encode()).hexdigest()[:24])" "$sec_file" > "$SEC_DIR/$sec_file.txt"
            chmod 600 "$SEC_DIR/$sec_file.txt"
            info "Generated local dev secret: $sec_file.txt"
        fi
    done

    # Export host uid/gid so the dev override can run services (e.g. openbao)
    # as the host user — bind-mounted dirs are owned by us and macOS forbids
    # chown-ing them to another uid without root.
    export HOST_UID="$(id -u)" HOST_GID="$(id -g)"
}

# -----------------------------------------------------------------------------
# Commands
# -----------------------------------------------------------------------------

# Initialize + auto-unseal OpenBao for local dev (idempotent).
# A fresh OpenBao starts "Initialized: false / Sealed: true" and its healthcheck
# fails until it is initialised and unsealed. We do a single-share Shamir init
# (threshold=1) purely for dev convenience and persist the unseal key + root
# token under ${IACGENIE_DATA_DIR}/openbao-init/ so restarts stay unsealed.
ensure_openbao_init() {
    local DATA_DIR
    DATA_DIR="$(grep -E '^IACGENIE_DATA_DIR=' "$ENV_FILE" 2>/dev/null | tail -n1 | cut -d= -f2-)"
    DATA_DIR="${DATA_DIR:-$HOME/.iacgenie/dev/data}"
    local INIT_DIR="$DATA_DIR/openbao-init"
    local CID
    CID="$(compose ps -q openbao 2>/dev/null | head -n1)"
    [[ -z "$CID" ]] && { warn "openbao container not running; skipping init."; return 0; }

    # Wait for the OpenBao API to accept requests (up to ~30s). Use the HTTP
    # seal-status endpoint: unlike `bao status`/`bao operator status` (which
    # exit non-zero while sealed/uninitialised), this responds 200 whenever the
    # API is merely up — giving a true readiness signal.
    local i ready=0
    for i in $(seq 1 30); do
        if docker exec "$CID" sh -c 'wget -q -O- http://127.0.0.1:8200/v1/sys/seal-status >/dev/null 2>&1 || curl -sf http://127.0.0.1:8200/v1/sys/seal-status >/dev/null 2>&1'; then
            ready=1; break
        fi
        sleep 1
    done
    if [[ "$ready" -ne 1 ]]; then
        warn "OpenBao API not ready in time; skipping init/unseal this run."; return 0
    fi
    # Give the storage backend a moment to settle after init detection.
    sleep 2

    local initialized sealed
    # NB: `bao status` exits non-zero while sealed/uninitialised, which under
    # `set -o pipefail` would poison a naive pipeline. Parse the value with a
    # single awk and swallow the exit code explicitly.
    initialized="$(docker exec "$CID" bao status 2>/dev/null | awk '/^Initialized/{print $2; exit}' | tr -d '[:space:]'; true)"
    if [[ "$initialized" != "true" ]]; then
        info "Initializing OpenBao (dev, single-share Shamir)..."
        mkdir -p "$INIT_DIR"
        local init_json
        init_json="$(docker exec "$CID" bao operator init -key-shares=1 -key-threshold=1 -format=json 2>/dev/null || true)"
        if [[ -z "$init_json" ]]; then
            warn "OpenBao init failed (see: $0 logs openbao)."; return 0
        fi
        echo "$init_json" > "$INIT_DIR/init.json"
        chmod 600 "$INIT_DIR/init.json"
        local unseal_key root_token
        unseal_key="$(echo "$init_json" | python3 -c 'import json,sys; print(json.load(sys.stdin)["unseal_keys_b64"][0])')"
        root_token="$(echo "$init_json" | python3 -c 'import json,sys; print(json.load(sys.stdin)["root_token"])')"
        echo "$unseal_key" > "$INIT_DIR/unseal.key"; chmod 600 "$INIT_DIR/unseal.key"
        echo "$root_token" > "$INIT_DIR/root.token"; chmod 600 "$INIT_DIR/root.token"
        info "OpenBao initialized; keys saved to $INIT_DIR"
    fi

    # Unseal if sealed
    sealed="$(docker exec "$CID" bao status 2>/dev/null | awk '/^Sealed/{print $2; exit}' | tr -d '[:space:]'; true)"
    if [[ "$sealed" == "true" ]]; then
        local key_file="$INIT_DIR/unseal.key"
        if [[ -f "$key_file" ]]; then
            info "Unsealing OpenBao..."
            docker exec "$CID" bao operator unseal "$(cat "$key_file")" >/dev/null 2>&1 || true
        else
            warn "OpenBao is sealed but no unseal key found at $key_file"
        fi
    fi
}

cmd_up() {
    ensure_env_file
    ensure_configs
    ensure_diagrammer_image "$@"
    info "Starting IaCGenie platform stack (dev)..."
    compose up -d "$@"
    sleep 3
    ensure_openbao_init
    # Ensure per-service postgres roles/databases exist (gitea, etc.). Postgres
    # only runs init scripts on an EMPTY data dir, so roles added to the compose
    # after first init wouldn't exist otherwise.
    ensure_dev_databases
    compose ps
    info "Logs: $0 logs   |   Stop: $0 down"
}

# Delegate to scripts/provision-dev-dbs.sh (idempotent) if present.
ensure_dev_databases() {
    local script="$REPO_ROOT/scripts/provision-dev-dbs.sh"
    if [[ -x "$script" ]]; then
        "$script" || warn "Dev database provisioning reported issues (see output above)."
    fi
}

cmd_down() {
    info "Stopping IaCGenie platform stack (dev)..."
    compose down "$@"
    info "Note: data volumes are preserved. To wipe: docker compose ... down -v"
}

cmd_restart() {
    ensure_env_file
    info "Restarting IaCGenie platform stack (dev)..."
    compose restart "$@"
}

cmd_logs() {
    local args=()
    if [[ "${2:-}" == "-f" || "${2:-}" == "--follow" ]]; then
        args=("${@:2}")
        shift || true
    fi
    compose logs "${1:-}" "${args[@]}"
}

cmd_ps() {
    compose ps "$@"
}

cmd_verify() {
    local all_healthy=true
    info "Verifying IaCGenie platform stack..."

    # 1. Docker itself
    if ! docker info >/dev/null 2>&1; then
        error "Docker daemon is not reachable."
        exit 1
    fi

    # 2. Config resolution
    if ! compose config >/dev/null 2>&1; then
        error "Compose configuration failed. Check the selected environment files."
        exit 1
    fi

    # 3. Core services reachable from the host
    local failed=()
    local endpoints=(
        "postgres:5432"
        "redis:6379"
        "pgbouncer:6432"
        "minio:9000"
        "openbao:8200"
        "keycloak:8083"
        "gitea:3000"
        "iacgenie-frontend:3002"
        "iacgenie-backend:3003"
        "iacgenie-floci:4566"
        "diagrammer:6002"
    )

    for svc in postgres redis pgbouncer minio openbao keycloak gitea iacgenie-backend iacgenie-celery-worker iacgenie-frontend iacgenie-floci iacgenie-diagrammer iacgenie-splash-proxy; do
        local status
        status="$(compose ps --status running -q "$svc" 2>/dev/null || true)"
        if [[ -z "$status" ]]; then
            failed+=("$svc(not running)")
        fi
    done

    for endpoint in "${endpoints[@]}"; do
        local host_port="${endpoint%%:*}"
        local port="${endpoint##*:}"
        if ! nc -z 127.0.0.1 "$port" >/dev/null 2>&1; then
            failed+=("$host_port:$port(unreachable)")
        fi
    done

    # Diagrammer HTTP probe: / answers 307 -> /en (200 after follow); accept either.
    local dcode
    dcode="$(curl -s -o /dev/null -m 5 -w '%{http_code}' http://127.0.0.1:6002/ 2>/dev/null || echo 000)"
    if [[ "$dcode" != "200" && "$dcode" != "307" ]]; then
        failed+=("diagrammer-http:$dcode")
    fi

    if (( ${#failed[@]} )); then
        warn " unhealthy/local reachability checks failed:"
        printf '   - %s\n' "${failed[@]}"
        all_healthy=false
    fi

    # 4. Per-service healthcheck (container status)
    local names
    names="$(compose ps --services 2>/dev/null)"
    while IFS= read -r service; do
        local health
        health="$(compose ps --filter "name=.*${service}.*" --format '{{.Health}}' 2>/dev/null | head -n1 || true)"
        if [[ -n "$health" && "$health" != "healthy" && "$health" != "健康" ]]; then
            warn "  service ${service} is not healthy (status: ${health:-none}"
            all_healthy=false
        fi
    done < <(echo "$names")

    $all_healthy && info "All services are healthy/local-reachable." || {
        warn "Some services failed health checks. Run '$0 logs <service>' to debug."
        exit 1
    }
}

cmd_seed() {
    if [[ ! -x "$SEED_SCRIPT" ]]; then
        error "Seed script not found or not executable: $SEED_SCRIPT"
        exit 1
    fi
    "$SEED_SCRIPT" "$@"
}

usage() {
    cat <<EOF
Usage: $0 <command> [args]

Commands:
  up [service...]     Start the stack (or subset of services; builds the diagrammer image on first up if missing)
  down [service...]   Stop services (keeps volumes)
  restart [service...] Restart services
  logs [service...]   View logs (or -f to follow)
  ps                 Show service status
  verify             Health-check the stack (containers + localhost ports)
  seed               Seed dev data: dummy users (Postgres), sample
                   artifacts (MinIO), and the Keycloak dev realm

Env file: ${ENV_FILE}
EOF
}

main() {
    local cmd="${1:-help}"
    case "$cmd" in
        up)        shift || true; ensure_docker; cmd_up "$@" ;;
        down)      shift || true; ensure_docker; cmd_down "$@" ;;
        restart)   shift || true; ensure_docker; cmd_restart "$@" ;;
        logs)      shift || true; ensure_docker; cmd_logs "$@" ;;
        ps)        cmd_ps ;;
        verify)    ensure_docker; cmd_verify ;;
        seed)      shift || true; cmd_seed "$@" ;;
        help|usage) usage ;;
        *) usage; exit 1 ;;
    esac
}

main "$@"