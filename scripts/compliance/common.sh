#!/usr/bin/env bash
# =============================================================================
# scripts/compliance/common.sh - shared plumbing for the P5.7 SOC2 evidence
# collectors (collect_access_review.sh, collect_audit_export.sh,
# collect_ci_evidence.sh, collect_backup_drill.sh).
#
# SOURCE THIS FILE; NEVER EXECUTE IT. It holds the pieces every collector
# repeats and that must NOT differ between collectors, because an auditor
# compares them line by line:
#
#   * argument handling for the four common switches (--out/--stdout/--quiet/
#     --strict) - identical spelling everywhere, no per-script folklore;
#   * the dated evidence directory + append-only INDEX.tsv ledger;
#   * provenance stamping (commit, dirty flag, alembic head when reachable);
#   * ONE database access path (native psql, else the compose container) with
#     credentials taken from the environment or the DEV compose .env - never
#     from argv, never echoed;
#   * the GAP accounting that decides the exit status under --strict.
#
# OFFLINE CONTRACT: nothing here touches the network. Database access is
# localhost or the local docker container only. A collector that cannot reach
# the database RECORDS THAT FACT as evidence (STATUS=UNAVAILABLE) instead of
# pretending the control passed - a blank report is worse than an honest one.
#
# Bash 3.2 compatible (macOS /bin/bash): no associative arrays, no ${x,,},
# no empty-array expansion under `set -u`.
# =============================================================================

COLLECTOR_VERSION="p5.7"

# Name of the collector that SOURCED this file (for the provenance block).
COMP_SELF="${COMP_SELF:-$(basename "${BASH_SOURCE[1]:-compliance-collector}")}"

_COMMON_SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" >/dev/null 2>&1 && pwd)"
REPO_ROOT="${REPO_ROOT:-$(cd "$_COMMON_SRC_DIR/../.." && pwd)}"

# ----------------------------------------------------------------- knobs -----
EVIDENCE_DIR="${EVIDENCE_DIR:-$REPO_ROOT/evidence}"
DEV_ENV_FILE="${DEV_ENV_FILE:-$REPO_ROOT/infra/docker-compose/environments/dev/.env}"
BACKEND_DIR="${BACKEND_DIR:-$REPO_ROOT/platform/backend}"
RUNBOOK_DR="${RUNBOOK_DR:-$REPO_ROOT/docs/RUNBOOK-backup-dr.md}"

POSTGRES_CONTAINER="${POSTGRES_CONTAINER:-iacgenie_postgres}"
POSTGRES_HOST="${POSTGRES_HOST:-127.0.0.1}"
POSTGRES_PORT="${POSTGRES_PORT:-5432}"
POSTGRES_DB="${POSTGRES_DB:-iacgenie}"
POSTGRES_USER="${POSTGRES_USER:-}"
POSTGRES_PASSWORD=""
PG_CONNECT_TIMEOUT="${PG_CONNECT_TIMEOUT:-5}"
COMP_PG_MODE="${COMP_PG_MODE:-auto}"        # auto | native | container | none

# ------------------------------------------------------------ run state ------
COMP_OUT_STDOUT=0
COMP_QUIET=0
COMP_STRICT=0
COMP_RUN_DIR=""
COMP_SLUG=""
COMP_TMP=""
COMP_GAPS=0
COMP_WARNINGS=0
COMP_UNAVAILABLE=0
COMP_SHIFT=0
COMP_DB_STATE="unchecked"                   # unchecked | ok | unavailable

comp_log()  { [ "$COMP_QUIET" -eq 1 ] || printf '%s\n' "$*"; }
comp_note() { printf '[note] %s\n' "$*" >&2; }
comp_warn() { COMP_WARNINGS=$((COMP_WARNINGS + 1)); printf '[warn] %s\n' "$*" >&2; }
comp_gap()  { COMP_GAPS=$((COMP_GAPS + 1)); printf '[gap ] %s\n' "$*" >&2; }
comp_fail() { printf '[err ] %s\n' "$*" >&2; exit 2; }

# ------------------------------------------------------------- arguments -----
# Called as: comp_common_flag "$@"  -> 0 when $1 was a common switch and
# COMP_SHIFT tells the caller how many words to drop. Unknown => return 1.
# COMP_OUT_STDOUT / COMP_STRICT / COMP_SHIFT are READ BY THE SOURCING COLLECTOR,
# which shellcheck cannot see from here - hence the suppression.
# shellcheck disable=SC2034
comp_common_flag() {
    COMP_SHIFT=0
    case "$1" in
        --out|--out-dir|-o)
            EVIDENCE_DIR="${2:?--out requires a directory}"
            COMP_SHIFT=2
            ;;
        --stdout)          COMP_OUT_STDOUT=1; COMP_SHIFT=1 ;;
        --quiet|-q)        COMP_QUIET=1;      COMP_SHIFT=1 ;;
        --strict)          COMP_STRICT=1;     COMP_SHIFT=1 ;;
        --version)
            printf 'soc2-collectors %s (%s)\n' "$COLLECTOR_VERSION" "$REPO_ROOT"
            exit 0
            ;;
        *)                 return 1 ;;
    esac
    return 0
}

# ------------------------------------------------------------- provenance ----
comp_utc_stamp() { date -u '+%Y-%m-%dT%H:%M:%SZ'; }

comp_git_value() {
    git -C "$REPO_ROOT" "$@" 2>/dev/null || printf '(unavailable)'
}

comp_provenance_lines() {
    local commit branch subject dirty
    commit="$(comp_git_value rev-parse --short HEAD)"
    branch="$(comp_git_value rev-parse --abbrev-ref HEAD)"
    subject="$(comp_git_value log -1 --pretty=%s)"
    if [ -n "$(git -C "$REPO_ROOT" status --porcelain 2>/dev/null)" ]; then
        dirty="YES - working tree NOT clean; evidence describes UNCOMMITTED state"
    else
        dirty="no"
    fi
    printf '| Commit | `%s` |\n' "$commit"
    printf '| Branch | `%s` |\n' "$branch"
    printf '| Head subject | %s |\n' "$subject"
    printf '| Working tree dirty | %s |\n' "$dirty"
}

comp_report_header() {
    local title="$1" subtitle="$2"
    printf '# %s\n\n' "$title"
    printf '> %s\n\n' "$subtitle"
    printf '| Field | Value |\n|---|---|\n'
    printf '| Collected at | %s |\n' "$(comp_utc_stamp)"
    printf '| Collector | `scripts/compliance/%s` (%s) |\n' "${COMP_SELF:-$COMP_SLUG}" "$COLLECTOR_VERSION"
    printf '| Host | %s |\n' "$(hostname 2>/dev/null || printf 'unknown')"
    comp_provenance_lines
    printf '\n'
}

# Compares the tree against the DATABASE schema version, when the DB answers.
comp_schema_head() {
    comp_sql_one "SELECT version_num FROM alembic_version ORDER BY version_num DESC LIMIT 1;" \
        || printf '(database unreachable)'
}

# ---------------------------------------------------------------- database ---
# Read one KEY=value out of the dev compose env WITHOUT sourcing it: this file
# is operator-owned and may legitimately contain anything, and an evidence
# collector has no business executing it.
comp_dotenv_get() {
    local key="$1" file="$2" value
    [ -f "$file" ] || return 1
    value="$(sed -n "s/^${key}=//p" "$file" | tail -n 1 | tr -d '\r')"
    [ -n "$value" ] || return 1
    value="${value%\"}"; value="${value#\"}"
    value="${value%\'}"; value="${value#\'}"
    printf '%s' "$value"
}

comp_resolve_credentials() {
    [ -n "$POSTGRES_USER" ] || POSTGRES_USER="$(comp_dotenv_get POSTGRES_USER "$DEV_ENV_FILE" || true)"
    [ -n "$POSTGRES_PASSWORD" ] || POSTGRES_PASSWORD="$(comp_dotenv_get POSTGRES_PASSWORD "$DEV_ENV_FILE" || true)"
    [ -n "$POSTGRES_DB" ] || POSTGRES_DB="$(comp_dotenv_get POSTGRES_DB "$DEV_ENV_FILE" || true)"
    [ -n "$POSTGRES_PORT" ] || POSTGRES_PORT="$(comp_dotenv_get POSTGRES_PORT "$DEV_ENV_FILE" || true)"
    [ -n "$POSTGRES_USER" ] && [ -n "$POSTGRES_PASSWORD" ]
}

comp_container_running() {
    command -v docker >/dev/null 2>&1 || return 1
    [ "$(docker inspect -f '{{.State.Running}}' "$POSTGRES_CONTAINER" 2>/dev/null)" = "true" ]
}

comp_pick_mode() {
    case "$COMP_PG_MODE" in
        none)
            COMP_DB_PATH=""
            COMP_DB_STATE="unavailable"
            return 1
            ;;
        native)
            command -v psql >/dev/null 2>&1 || { COMP_DB_PATH=""; COMP_DB_STATE="unavailable"; return 1; }
            COMP_DB_PATH="native"
            ;;
        container)
            comp_container_running || { COMP_DB_PATH=""; COMP_DB_STATE="unavailable"; return 1; }
            COMP_DB_PATH="container"
            ;;
        auto)
            if command -v psql >/dev/null 2>&1; then
                COMP_DB_PATH="native"
            elif comp_container_running; then
                COMP_DB_PATH="container"
            else
                COMP_DB_PATH=""
                COMP_DB_STATE="unavailable"
                return 1
            fi
            ;;
        *)
            comp_fail "COMP_PG_MODE must be auto|native|container|none (got '$COMP_PG_MODE')"
            ;;
    esac
    COMP_DB_STATE="ok"
    return 0
}

# One SQL path for every collector. $1 = SQL, remaining words = psql flags
# (kept explicit at the call site so CSV vs tuple mode is never ambiguous).
# Credentials travel by ENVIRONMENT only - never on argv, never echoed.
comp_sql_raw() {
    local sql="$1"; shift
    if [ "$COMP_DB_STATE" != "ok" ]; then
        comp_pick_mode || return 1
    fi
    if [ "$COMP_DB_PATH" = "native" ]; then
        PGCONNECT_TIMEOUT="$PG_CONNECT_TIMEOUT" PGPASSWORD="$POSTGRES_PASSWORD" \
            psql "$@" -h "$POSTGRES_HOST" -p "$POSTGRES_PORT" -U "$POSTGRES_USER" \
            -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -q -c "$sql"
    else
        PGPASSWORD="$POSTGRES_PASSWORD" \
            docker exec -i -e PGPASSWORD "$POSTGRES_CONTAINER" \
            psql "$@" -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -q -c "$sql"
    fi
}

comp_sql_one()  { comp_sql_raw "$1" -A -t -F '|' 2>/dev/null; }
comp_sql_rows() { comp_sql_raw "$1" -A -t -F '|' 2>/dev/null; }
comp_sql_csv()  { comp_sql_raw "$1" --csv 2>/dev/null; }

# Marks the DB leg as unavailable ONCE, loudly, and keeps going: every other
# section of a report is still valid evidence.
comp_mark_db_unavailable() {
    if [ "$COMP_UNAVAILABLE" -eq 0 ]; then
        COMP_UNAVAILABLE=1
        comp_gap "database leg UNAVAILABLE (${POSTGRES_USER:+user '$POSTGRES_USER' }host $POSTGRES_HOST:$POSTGRES_PORT/db $POSTGRES_DB, mode=$COMP_PG_MODE) - see report"
    fi
}

comp_db_ready() {
    comp_resolve_credentials || { comp_mark_db_unavailable; return 1; }
    comp_pick_mode || { comp_mark_db_unavailable; return 1; }
    comp_sql_one "SELECT 1;" >/dev/null 2>&1 || { comp_mark_db_unavailable; return 1; }
    return 0
}

# --------------------------------------------------------------- artefacts ---
comp_start() {
    COMP_SLUG="$1"
    local stamp; stamp="$(date -u '+%Y%m%dT%H%M%S')"
    COMP_RUN_DIR="$EVIDENCE_DIR/$stamp"
    if [ -d "$COMP_RUN_DIR" ]; then
        COMP_RUN_DIR="${COMP_RUN_DIR}-$$"
    fi
    mkdir -p "$COMP_RUN_DIR" || comp_fail "cannot create $COMP_RUN_DIR"
    COMP_TMP="$(mktemp "${TMPDIR:-/tmp}/soc2-XXXXXX")" || comp_fail "mktemp failed"
    : >"$COMP_TMP"
}

# comp_end <extension> <status> <one-line-summary>
comp_end() {
    local ext="$1" status="$2" summary="$3"
    local dest="$COMP_RUN_DIR/${COMP_SLUG}.${ext}"
    cp "$COMP_TMP" "$dest"
    rm -f "$COMP_TMP"
    printf '%s\t%s\t%s\t%s\t%s\n' \
        "$(comp_utc_stamp)" "$COMP_SLUG" "$status" "${dest#$REPO_ROOT/}" \
        "$(comp_git_value rev-parse --short HEAD)" >>"$EVIDENCE_DIR/INDEX.tsv"
    comp_log ""
    comp_log "evidence: ${dest#$REPO_ROOT/}"
    comp_log "ledger  : ${EVIDENCE_DIR#$REPO_ROOT/}/INDEX.tsv"
    comp_log "verdict : $status - $summary"
    comp_log "counts  : gaps=$COMP_GAPS warnings=$COMP_WARNINGS db_unavailable=$COMP_UNAVAILABLE"
    if [ "$COMP_STRICT" -eq 1 ] && { [ "$COMP_GAPS" -gt 0 ] || [ "$COMP_UNAVAILABLE" -eq 1 ]; }; then
        comp_log "--strict: unresolved gaps present, exiting 1"
        exit 1
    fi
    exit 0
}

comp_section() {
    printf '\n## %s\n\n' "$1" >>"$COMP_TMP"
}

comp_kv_row() {
    printf '| %s | %s |\n' "$1" "$2" >>"$COMP_TMP"
}

# Renders PIPE-DELIMITED rows (stdin) under an explicit header string into a
# markdown table. Callers pass the header themselves because unaligned psql
# tuples carry no column names - guessing them from the SQL is how a report
# ends up mislabelled, which is worse than no report.
comp_render_pipe_table() {
    awk -F'|' -v hdr="$1" '
        BEGIN {
            n = split(hdr, cols, "|");
            printf "|";
            for (i = 1; i <= n; i++) printf " %s |", cols[i];
            printf "\n|";
            for (i = 1; i <= n; i++) printf "---|";
            printf "\n";
        }
        {
            printf "|";
            for (i = 1; i <= n; i++) printf " %s |", $i;
            printf "\n";
        }
    '
}
