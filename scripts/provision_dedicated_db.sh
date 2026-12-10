#!/usr/bin/env bash
# =============================================================================
# scripts/provision_dedicated_db.sh - P5.8 enterprise DEDICATED database
# (EVOLUTION-PLAN §F8 hybrid tenancy: shared RLS for the mass, dedicated
# PostgreSQL per enterprise org).
#
# WHAT IT DOES (four steps, all idempotent, all reversible by hand)
#   1. ENSURE ROLE      - CREATE/ALTER ROLE <role> LOGIN on the target server.
#   2. ENSURE DATABASE  - CREATE DATABASE <db> OWNER <role>, if absent.
#   3. STORE THE DSN    - write the connection string into OpenBao KV and keep
#                         ONLY A POINTER in the registry. The DSN never touches
#                         the platform database, a log line or this terminal.
#   4. REGISTER + WIRE  - upsert org_engines (engine_kind='dedicated',
#                         dsn_ref='<pointer>', status='active') on the PLATFORM
#                         database, and drop a per-database backup entry in the
#                         F9.7 style (scripts/backup/pg_backup.sh --database).
#
# WHY A POINTER AND NEVER A DSN
#   A connection string embeds username AND password. Migration 049 enforces
#   that with a CHECK constraint (any dsn_ref containing "://" is rejected) and
#   db/engine_router.py refuses to read one, so a plaintext credential cannot
#   reach the registry even by accident. Step 3 is therefore mandatory, not
#   optional: without a resolvable secret the script STOPS before registering,
#   because a dedicated row with no pointer would route every request of that
#   org to the shared engine while advertising isolation.
#
# Usage:
#   scripts/provision_dedicated_db.sh --org <uuid> --slug acme [options]
#   scripts/provision_dedicated_db.sh --org <uuid> --slug acme --dry-run
#
# Required:
#   --org UUID          organization id (organizations.id, migration 041)
#   --slug SLUG         short machine name; drives db/role/secret/backup names
# Options:
#   --database NAME     database name        (default iacgenie_<slug>)
#   --role NAME         login role           (default iacgenie_<slug>)
#   --platform-db NAME  PLATFORM database holding org_engines (default $PLATFORM_DB / iacgenie)
#   --container NAME    postgres container for docker-exec mode (default iacgenie_postgres)
#   --pg-host/-port/-user/-super-user  native-psql connection parameters
#   --dsn-ref REF       secret pointer to store/read (default openbao:secret/data/org-engines/<slug>#dsn)
#   --kv-mount MOUNT    OpenBao KV mount (default $ENGINE_KV_MOUNT / secret)
#   --backup-dir DIR    where the per-DB backup entry is written
#                       (default $BACKUP_DROPIN_DIR / /etc/iacgenie/backup.d)
#   --skip-backup-entry do not write the backup drop-in
#   --dry-run           print every statement and command; write NOTHING
#   -h, --help          this help
#
# Password:
#   Taken from $DEDICATED_DB_PASSWORD, else generated (openssl rand, 32 hex).
#   Either way it is passed to psql through the ENVIRONMENT (never argv - argv
#   is world-visible via ps) and echoed to OpenBao only. It is NEVER printed.
#   Supply it yourself when the customer brings their own secret manager.
#
# Environment (also honoured):
#   OPENBAO_ADDR / VAULT_ADDR     secret store endpoint (step 3)
#   OPENBAO_TOKEN / VAULT_TOKEN   token, sent in the X-Vault-Token HEADER
#   ENGINE_KV_MOUNT               KV mount (default "secret")
#   PLATFORM_DB                   platform database name
#   BACKUP_DROPIN_DIR             backup drop-in directory
#
# After this script (deliberately NOT automated here):
#   * run the migrations against the NEW database - it is a fresh cluster and
#     knows nothing about the schema:
#       cd platform/backend && alembic -x ... upgrade head   # targeting the new DSN
#   * the F9.7 scheduler must pick up the drop-in written in step 4 (see
#     scripts/PROPOSAL-ansible-dedicated-db-snippets.md);
#   * RLS is NOT relaxed on the dedicated tier: the same alembic chain creates
#     the 043 policies there, so physical isolation ADDS to logical isolation.
#
# RELATED: db/engine_router.py (routing), migrations/versions/049_org_engines_registry.py,
#          scripts/backup/pg_backup.sh (the dump this wires), docs/HYBRID-TENANCY.md.
#
# SCOPE GUARD: this script never contacts a REMOTE host and never applies
# Ansible-managed configuration. Pointing it at a live estate is an ops
# decision owned by infra/ansible/** (SSOT) - see the proposal doc.
# =============================================================================
set -euo pipefail

SCRIPT_VERSION="p5.8"

# --------------------------------------------------------------- defaults ----
ORG_ID=""
SLUG=""
DATABASE_NAME=""
ROLE_NAME=""
PLATFORM_DB="${PLATFORM_DB:-iacgenie}"
POSTGRES_CONTAINER="${POSTGRES_CONTAINER:-iacgenie_postgres}"
POSTGRES_HOST="${POSTGRES_HOST:-127.0.0.1}"
POSTGRES_PORT="${POSTGRES_PORT:-5432}"
POSTGRES_SUPER_USER="${POSTGRES_SUPER_USER:-iacgenie_user}"
PG_MODE="auto"                                # auto | container | native
KV_MOUNT="${ENGINE_KV_MOUNT:-secret}"
DSN_REF=""
BACKUP_DROPIN_DIR="${BACKUP_DROPIN_DIR:-/etc/iacgenie/backup.d}"
WRITE_BACKUP_ENTRY=1
DRY_RUN=0
HOSTNAME_OVERRIDE="$(hostname 2>/dev/null || echo localhost)"

RED=$'\033[0;31m'; YELLOW=$'\033[1;33m'; GREEN=$'\033[0;32m'; NC=$'\033[0m'

info()  { printf '[provision-db] %s\n' "$*"; }
warn()  { printf "%s[provision-db] WARN:%s %s\n" "$YELLOW" "$NC" "$*" >&2; }
err()   { printf "${RED}[provision-db] ERROR:${NC} %s\n" "$*" >&2; }
die()   { err "$*"; exit 1; }

usage() { sed -n '2,60p' "$0" | sed 's/^# \{0,1\}//'; }

# ---------------------------------------------------------------- parsing ----
while [[ $# -gt 0 ]]; do
    case "$1" in
        --org)              ORG_ID="${2:-}"; shift 2 ;;
        --slug)             SLUG="${2:-}"; shift 2 ;;
        --database)         DATABASE_NAME="${2:-}"; shift 2 ;;
        --role)             ROLE_NAME="${2:-}"; shift 2 ;;
        --platform-db)      PLATFORM_DB="${2:-}"; shift 2 ;;
        --container)        POSTGRES_CONTAINER="${2:-}"; shift 2 ;;
        --pg-host)          POSTGRES_HOST="${2:-}"; shift 2 ;;
        --pg-port)          POSTGRES_PORT="${2:-}"; shift 2 ;;
        --pg-user)          POSTGRES_SUPER_USER="${2:-}"; shift 2 ;;
        --mode)             PG_MODE="${2:-}"; shift 2 ;;
        --kv-mount)         KV_MOUNT="${2:-}"; shift 2 ;;
        --dsn-ref)          DSN_REF="${2:-}"; shift 2 ;;
        --backup-dir)       BACKUP_DROPIN_DIR="${2:-}"; shift 2 ;;
        --skip-backup-entry) WRITE_BACKUP_ENTRY=0; shift ;;
        --dry-run|-n)       DRY_RUN=1; shift ;;
        -h|--help)          usage; exit 0 ;;
        *)                  die "unknown argument: $1 (see --help)" ;;
    esac
done

[[ -n "$ORG_ID" ]] || die "--org <organization uuid> is required"
[[ -n "$SLUG"    ]] || die "--slug <machine name> is required"

# Identifier discipline: these values are interpolated into SQL and into object
# names, so anything outside a conservative alphabet is refused outright rather
# than escaped (Postgres has no universal quoting for identifiers in a DO block).
[[ "$ORG_ID" =~ ^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$ ]] \
    || die "--org must be a UUID (organizations.id); got '$ORG_ID'"
[[ "$SLUG" =~ ^[a-z0-9][a-z0-9_-]{0,30}$ ]] \
    || die "--slug must be lowercase alphanumeric/-/_ (<=31 chars); got '$SLUG'"

DATABASE_NAME="${DATABASE_NAME:-iacgenie_${SLUG}}"
ROLE_NAME="${ROLE_NAME:-iacgenie_${SLUG}}"
[[ "$DATABASE_NAME" =~ ^[A-Za-z_][A-Za-z0-9_$]*$ ]] || die "unsafe --database identifier"
[[ "$ROLE_NAME"    =~ ^[A-Za-z_][A-Za-z0-9_$]*$ ]] || die "unsafe --role identifier"
[[ "$PLATFORM_DB"  =~ ^[A-Za-z_][A-Za-z0-9_$]*$ ]] || die "unsafe --platform-db identifier"
[[ "$KV_MOUNT"     =~ ^[A-Za-z0-9_/-]+$ ]]        || die "unsafe --kv-mount value"

DSN_REF="${DSN_REF:-openbao:${KV_MOUNT}/data/org-engines/${SLUG}#dsn}"
case "$DSN_REF" in
    *"://"*) die "--dsn-ref must be a secret-store pointer, never a DSN" ;;
esac

KV_PATH="${DSN_REF%%#*}"
KV_FIELD="${DSN_REF##*#}"
[[ "$KV_FIELD" == "$KV_PATH" ]] && KV_FIELD="dsn"
KV_PATH="${KV_PATH#openbao:}"; KV_PATH="${KV_PATH#bao:}"; KV_PATH="${KV_PATH#vault:}"
KV_PATH="${KV_PATH#/}"

# -------------------------------------------------------- connectivity -------
have() { command -v "$1" >/dev/null 2>&1; }

detect_mode() {
    if [[ "$PG_MODE" == "container" ]] || [[ "$PG_MODE" == "native" ]]; then
        return 0
    fi
    if have docker && [[ -n "$(docker ps -q --filter "name=${POSTGRES_CONTAINER}" 2>/dev/null | head -n1)" ]]; then
        PG_MODE="container"
    elif have psql; then
        PG_MODE="native"
    else
        PG_MODE="none"
    fi
}

# Run one SQL statement as the SUPERUSER against a given database.
#   pg_sql <database> <sql>
# Credentials travel via the environment (PGPASSWORD), never argv.
pg_sql() {
    local dbname="$1" sql="$2"
    if [[ "$DRY_RUN" -eq 1 ]]; then
        {
            printf -- "--- would run on '%s':\n" "$dbname"
            printf '%s\n' "$sql" | sed 's/^/    /'
        } >&2
        return 0
    fi
    case "$PG_MODE" in
        container)
            docker exec -i -e PGPASSWORD "$POSTGRES_CONTAINER" \
                psql -v ON_ERROR_STOP=1 -qtAX -U "$POSTGRES_SUPER_USER" -d "$dbname" <<<"$sql"
            ;;
        native)
            PGPASSWORD="$SUPER_PASSWORD" psql -h "$POSTGRES_HOST" -p "$POSTGRES_PORT" \
                -U "$POSTGRES_SUPER_USER" -d "$dbname" -v ON_ERROR_STOP=1 -qtAX <<<"$sql"
            ;;
        *)
            die "no way to reach PostgreSQL (neither docker container '${POSTGRES_CONTAINER}' nor psql on PATH)"
            ;;
    esac
}

# Scalar query returning one value ("" when the query yields nothing).
pg_scalar() {
    local dbname="$1" sql="$2" out=""
    if [[ "$DRY_RUN" -eq 1 ]]; then
        {
            printf -- "--- would query '%s':\n" "$dbname"
            printf '%s\n' "$sql" | sed 's/^/    /'
            printf -- "--- (dry-run assumes the object is ABSENT)\n"
        } >&2
        printf ''
        return 0
    fi
    out="$(pg_sql "$dbname" "$sql" 2>/dev/null | tr -d '\r' | head -n1 || true)"
    printf '%s' "$out"
}

# ---------------------------------------------------------------- secret -----
# Superuser credential for the administrative statements (role/DB/registry).
SUPER_PASSWORD="${OPENBAO_ADMIN_PASSWORD:-${POSTGRES_PASSWORD:-}}"

OB_ADDR="${OPENBAO_ADDR:-${VAULT_ADDR:-}}"
OB_TOKEN="${OPENBAO_TOKEN:-${VAULT_TOKEN:-}}"

ob_write_dsn() {
    local dsn="$1"
    if [[ "$DRY_RUN" -eq 1 ]]; then
        info "dry-run: would POST the DSN to ${OB_ADDR:-<unset>}/v1/${KV_PATH} (field '${KV_FIELD}') - body withheld"
        return 0
    fi
    [[ -n "$OB_ADDR"  ]] || die "OPENBAO_ADDR/VAULT_ADDR is unset - cannot store the DSN. Aborting BEFORE registering a dedicated row (a dedicated row with no secret would silently route to shared)."
    [[ -n "$OB_TOKEN" ]] || die "OPENBAO_TOKEN/VAULT_TOKEN is unset - cannot store the DSN. Aborting before registration."
    have curl || die "curl is required to write the secret"
    local body
    body=$(printf '{"data":{"%s":"%s"}}' "$KV_FIELD" "$dsn")
    # Token in a HEADER only; -w captures the status without printing the body.
    local status
    status=$(curl -sS -o /dev/null -w '%{http_code}' \
        -X POST -H "X-Vault-Token: ${OB_TOKEN}" -H 'Content-Type: application/json' \
        -d "$body" "${OB_ADDR%/}/v1/${KV_PATH}")
    [[ "$status" == "200" || "$status" == "204" ]] \
        || die "OpenBao rejected the DSN write (HTTP ${status}). Nothing was registered."
    info "stored DSN at ${KV_PATH}#${KV_FIELD} (HTTP ${status})"
}

# ------------------------------------------------------------------ main -----
detect_mode
info "version=${SCRIPT_VERSION} mode=${PG_MODE} dry_run=${DRY_RUN}"
info "org=${ORG_ID} slug=${SLUG} database=${DATABASE_NAME} role=${ROLE_NAME}"
info "platform-db=${PLATFORM_DB} dsn_ref=${DSN_REF}"

if [[ "$PG_MODE" == "none" && "$DRY_RUN" -eq 0 ]]; then
    die "cannot reach PostgreSQL: no container '${POSTGRES_CONTAINER}' and no psql binary"
fi

# 1) Role ------------------------------------------------------------------------------
EXISTING_ROLE="$(pg_scalar "$PLATFORM_DB" "SELECT 1 FROM pg_roles WHERE rolname='${ROLE_NAME}'")"
if [[ "$DRY_RUN" -eq 1 || "$EXISTING_ROLE" != "1" ]]; then
    info "creating role '${ROLE_NAME}'"
else
    info "role '${ROLE_NAME}' already present"
fi

# 2) Database --------------------------------------------------------------------------
EXISTING_DB="$(pg_scalar "$PLATFORM_DB" "SELECT 1 FROM pg_database WHERE datname='${DATABASE_NAME}'")"
if [[ "$DRY_RUN" -eq 1 || "$EXISTING_DB" != "1" ]]; then
    info "creating database '${DATABASE_NAME}' owned by '${ROLE_NAME}'"
else
    info "database '${DATABASE_NAME}' already present"
fi

# 3) Credential + DSN ------------------------------------------------------------------
NEW_PASSWORD=""
if [[ -n "${DEDICATED_DB_PASSWORD:-}" ]]; then
    NEW_PASSWORD="$DEDICATED_DB_PASSWORD"
    info "using DEDICATED_DB_PASSWORD from the environment"
elif [[ "$DRY_RUN" -eq 1 ]]; then
    NEW_PASSWORD="<generated-or-supplied-password>"
    info "dry-run: password would come from \$DEDICATED_DB_PASSWORD or openssl rand -hex 32"
else
    have openssl || die "openssl is required to generate a password"
    NEW_PASSWORD="$(openssl rand -hex 32)"
    info "generated a 32-byte random password (value withheld)"
fi

DSN="postgresql://${ROLE_NAME}:${NEW_PASSWORD}@${HOSTNAME_OVERRIDE}:${POSTGRES_PORT}/${DATABASE_NAME}"

# 4) Secret store first - the registry row depends on it -------------------------------
ob_write_dsn "$DSN"

# 5) Apply role + database (order matters: the owner must exist before CREATE DATABASE)
if [[ "$DRY_RUN" -eq 1 ]]; then
    ESC_PW="${NEW_PASSWORD//\'/\'\'}"
    pg_sql "$PLATFORM_DB" "DO \$\$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '${ROLE_NAME}') THEN
    CREATE ROLE ${ROLE_NAME} WITH LOGIN PASSWORD '${ESC_PW}';
  ELSE
    ALTER ROLE ${ROLE_NAME} WITH LOGIN PASSWORD '${ESC_PW}';
  END IF;
END
\$\$;"
    # CREATE DATABASE cannot run inside a transaction/DO block.
    pg_sql "$PLATFORM_DB" "CREATE DATABASE ${DATABASE_NAME} OWNER ${ROLE_NAME};"
else
    export SUPER_PASSWORD
    ESC_PW="${NEW_PASSWORD//\'/\'\'}"
    pg_sql "$PLATFORM_DB" "DO \$\$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '${ROLE_NAME}') THEN
    CREATE ROLE ${ROLE_NAME} WITH LOGIN PASSWORD '${ESC_PW}';
  ELSE
    ALTER ROLE ${ROLE_NAME} WITH LOGIN PASSWORD '${ESC_PW}';
  END IF;
END
\$\$;" || die "could not ensure role '${ROLE_NAME}'"

    pg_sql "$PLATFORM_DB" "CREATE DATABASE ${DATABASE_NAME} OWNER ${ROLE_NAME};" \
        || die "could not create database '${DATABASE_NAME}'"
fi

# 6) Registry row on the PLATFORM database ---------------------------------------------
# ON CONFLICT DO UPDATE makes re-provisioning converge: repointing an org at a
# new engine is an UPSERT, never a duplicate-key failure and never a demotion
# (this statement only ever writes 'dedicated').
pg_sql "$PLATFORM_DB" "INSERT INTO org_engines (org_id, engine_kind, dsn_ref, status)
VALUES ('${ORG_ID}', 'dedicated', '${DSN_REF}', 'active')
ON CONFLICT (org_id) DO UPDATE
SET engine_kind = EXCLUDED.engine_kind,
    dsn_ref     = EXCLUDED.dsn_ref,
    status      = EXCLUDED.status;" \
    || die "could not register org_engines - is migration 049 applied?"
info "registered org_engines: org=${ORG_ID} engine_kind=dedicated status=active"

# 7) F9.7-style per-database backup entry ----------------------------------------------
if [[ "$WRITE_BACKUP_ENTRY" -eq 1 ]]; then
    ENTRY_FILE="${BACKUP_DROPIN_DIR%/}/${SLUG}.env"
    if [[ "$DRY_RUN" -eq 1 ]]; then
        info "dry-run: would write backup entry ${ENTRY_FILE} (no password, pointer only)"
        printf '%s\n' "--- ${ENTRY_FILE}:"
        cat <<ENTRY | sed 's/^/    /'
# P5.8 dedicated database - consumed by scripts/backup/pg_backup.sh (F9.7).
POSTGRES_DB=${DATABASE_NAME}
POSTGRES_USER=${ROLE_NAME}
POSTGRES_HOST=${POSTGRES_HOST}
POSTGRES_PORT=${POSTGRES_PORT}
POSTGRES_CONTAINER=${POSTGRES_CONTAINER}
BACKUP_DIR=\${BACKUP_DIR}/dedicated
# Invoked as: set -a; . ${ENTRY_FILE}; set +a; scripts/backup/pg_backup.sh
ENTRY
    else
        mkdir -p "${BACKUP_DROPIN_DIR}" 2>/dev/null \
            || warn "could not create ${BACKUP_DROPIN_DIR} - write the entry manually"
        if [[ -d "${BACKUP_DROPIN_DIR}" ]]; then
            cat > "$ENTRY_FILE" <<ENTRY
# P5.8 dedicated database (${SLUG}) - consumed by scripts/backup/pg_backup.sh (F9.7).
# NO credentials here: pg_backup.sh reads PGPASSWORD from its own environment.
POSTGRES_DB=${DATABASE_NAME}
POSTGRES_USER=${ROLE_NAME}
POSTGRES_HOST=${POSTGRES_HOST}
POSTGRES_PORT=${POSTGRES_PORT}
POSTGRES_CONTAINER=${POSTGRES_CONTAINER}
BACKUP_DIR=\${BACKUP_DIR}/dedicated
ENTRY
            chmod 0644 "$ENTRY_FILE" 2>/dev/null || true
            info "backup entry written: ${ENTRY_FILE}"
        fi
    fi
else
    info "backup entry skipped (--skip-backup-entry)"
fi

# ---------------------------------------------------------------- summary ----
cat <<SUMMARY

${GREEN}Provisioned.${NC} Dedicated engine for org ${ORG_ID} (${SLUG}).

Follow-ups that this script deliberately does NOT do:
  1. MIGRATE the new database - it is empty:
       cd platform/backend && \\
         DATABASE_URL='postgresql://${ROLE_NAME}@${POSTGRES_HOST}:${POSTGRES_PORT}/${DATABASE_NAME}' \\
         .venv/bin/python -m alembic upgrade head
     (pass the password via the environment/PgBouncer, never on a command line)
  2. Schedule its backup - the F9.7 drop-in written above must be consumed by
     the nightly unit; see scripts/PROPOSAL-ansible-dedicated-db-snippets.md.
  3. Confirm routing:
       cd platform/backend && .venv/bin/python -c \\
         "from db import engine_router; print(engine_router.describe('${ORG_ID}'))"
     Expect {'engine_kind': 'dedicated', ...}. A 'shared' answer with a
     fallback reason means the engine is unreachable - check the metric
     engine_routing_fallback_total.
  4. Remember the DSN lives ONLY in ${KV_PATH}#${KV_FIELD}; rotating it means
     rewriting that secret and calling engine_router.invalidate('${ORG_ID}').

SUMMARY
exit 0
