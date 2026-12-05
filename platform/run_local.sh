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
# =============================================================================

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
COMPOSE_DIR="$REPO_ROOT/infra/docker-compose"
BASE_FILE="$COMPOSE_DIR/docker-compose.base.yml"
OVERRIDE_FILE="$COMPOSE_DIR/environments/dev/docker-compose.override.yml"
ENV_FILE="$COMPOSE_DIR/environments/dev/.env"
SEED_SCRIPT="$REPO_ROOT/scripts/seed-dev-data.sh"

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
# Commands
# -----------------------------------------------------------------------------
cmd_up() {
    ensure_env_file
    info "Starting IaCGenie platform stack (dev)..."
    compose up -d "$@"
    sleep 3
    compose ps
    info "Logs: $0 logs   |   Stop: $0 down"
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
        "minio:9000"
        "keycloak:8083"
        "gitea:3000"
        "iacgenie-frontend:3002"
        "iacgenie-backend:3003"
    )

    for svc in postgres redis minio keycloak gitea; do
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
  up [service...]     Start the stack (or subset of services)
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