#!/bin/bash
# Provision the gitea role + database in postgres if missing (idempotent).
# Reads credentials from the dev .env so they stay in sync with compose.
#
# Why this exists: postgres only runs its init scripts against an EMPTY data
# directory. Roles/databases added to the compose stack AFTER the first init
# (e.g. gitea) therefore never get created automatically, and the service then
# fails with "password authentication failed" / "database does not exist".
# This script creates them on demand and is safe to re-run.
set -uo pipefail
REPO_ROOT="$(cd "$(dirname "$0")/.." && pwd)"
ENV_FILE="$REPO_ROOT/infra/docker-compose/environments/dev/.env"

getvar() { grep -E "^$1=" "$ENV_FILE" 2>/dev/null | tail -n1 | cut -d= -f2-; }

GITEA_DB="$(getvar GITEA_DB)";            GITEA_DB="${GITEA_DB:-gitea}"
GITEA_DB_USER="$(getvar GITEA_DB_USER)";  GITEA_DB_USER="${GITEA_DB_USER:-gitea}"
GITEA_DB_PASSWORD="$(getvar GITEA_DB_PASSWORD)"
PG_SUPER="$(getvar POSTGRES_USER)";       PG_SUPER="${PG_SUPER:-iacgenie}"

if [[ -z "$GITEA_DB_PASSWORD" ]]; then
    echo "[provision] GITEA_DB_PASSWORD not set in .env; skipping gitea DB provisioning."
    exit 0
fi

PG_CID="$(docker ps -q --filter name=^iacgenie_postgres$ | head -n1)"
if [[ -z "$PG_CID" ]]; then
    echo "[provision] postgres container not running; skipping."
    exit 0
fi

# Sanity-check identifiers/values so embedding them in SQL is safe.
if [[ ! "$GITEA_DB_USER" =~ ^[A-Za-z_][A-Za-z0-9_$]*$ || ! "$GITEA_DB" =~ ^[A-Za-z_][A-Za-z0-9_$]*$ ]]; then
    echo "[provision] WARN: unsafe identifier in GITEA_DB_USER/GITEA_DB; skipping." >&2
    exit 0
fi
# Escape single quotes in the password for SQL string literal context.
ESC_PW="${GITEA_DB_PASSWORD//\'/\'\'}"

# Quoted heredoc => no bash expansion; we substitute the validated values with
# parameter-expansion-free sed afterwards is overkill, so instead build via a
# quoted heredoc placeholder then replace with printf-safe values.
ROLE_TEMPLATE=$(cat <<'EOSQL'
DO $do$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '__USER__') THEN
    CREATE ROLE __USER__ WITH LOGIN PASSWORD '__PASS__';
  ELSE
    ALTER ROLE __USER__ WITH LOGIN PASSWORD '__PASS__';
  END IF;
END
$do$;
EOSQL
)
ROLE_SQL="${ROLE_TEMPLATE//$'\n'/$'\n'}"
ROLE_SQL="${ROLE_SQL//__USER__/$GITEA_DB_USER}"
ROLE_SQL="${ROLE_SQL//__PASS__/$ESC_PW}"

if ! docker exec -i "$PG_CID" psql -U "$PG_SUPER" -v ON_ERROR_STOP=1 -qtAX >/dev/null 2>&1 <<< "$ROLE_SQL"; then
    echo "[provision] WARN: could not ensure role '${GITEA_DB_USER}' (is postgres healthy?)"
else
    echo "[provision] ensured role '${GITEA_DB_USER}'"
fi

# Database: CREATE DATABASE cannot run inside a transaction/DO block.
db_exists="$(docker exec -i "$PG_CID" psql -U "$PG_SUPER" -qtAX -c "SELECT 1 FROM pg_database WHERE datname='${GITEA_DB}'" 2>/dev/null || true)"
if [[ "$db_exists" != "1" ]]; then
    if docker exec "$PG_CID" psql -U "$PG_SUPER" -qc "CREATE DATABASE ${GITEA_DB} OWNER ${GITEA_DB_USER};" >/dev/null 2>&1; then
        echo "[provision] created database '${GITEA_DB}'"
    else
        echo "[provision] WARN: could not create database '${GITEA_DB}'"
    fi
else
    echo "[provision] database '${GITEA_DB}' already present"
fi

exit 0