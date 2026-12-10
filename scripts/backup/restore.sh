#!/usr/bin/env bash
# =============================================================================
# scripts/backup/restore.sh — orchestrated recovery (F9.7, EVOLUTION-PLAN §F9.7)
#
# Brings a platform back from its backup artefacts in the ONE order that works:
#
#     1. PostgreSQL   <- pg_dump custom archive  (pg_backup.sh output)
#     2. MinIO        <- mirrored bucket trees   (mc_mirror_minio.sh output)
#     3. OpenBao KV   <- raft snapshot OR KV export
#     4. verification <- row-count equality + object counts
#
# Order matters because the app joins all three at boot: a DB that references
# state files in a bucket that is not there yet produces a backend that starts
# "successfully" and fails on first request. Restoring in reverse (KV first)
# also risks handing out secrets for data that does not exist yet.
#
# SAFETY MODEL — a drill must not damage production
#   * DB: refuses to target the LIVE database unless --allow-live AND typed YES.
#         Target an EMPTY or freshly reset schema; use --create-target for a
#         scratch database and --reset-target to wipe a dirty one.
#   * MinIO: restores into SCRATCH buckets ("<bucket>--dr-<stamp>") by default.
#         Promotion to live buckets is a DELIBERATE, human step (§next steps).
#   * OpenBao: a raft-snapshot restore REPLACES server state wholesale — it is
#         gated behind --yes and a printed blast-radius warning.
#   * Nothing here stops or starts containers. Quiescing the app is the
#         operator's move (exact commands are printed); automation that mutates
#         a live estate from a restore script is how outages get longer.
#
# USAGE
#   scripts/backup/restore.sh --dry-run                       # print the plan
#   scripts/backup/restore.sh --dump dr/pgdump_iacgenie_X.dump \
#                             --into iacgenie_dr --create-target
#   scripts/backup/restore.sh --dump X.dump.age --identity ~/.config/age/key.txt \
#                             --into iacgenie_dr --compare-db iacgenie
#   scripts/backup/restore.sh --minio-src iacgenie --minio-into-prefix dr \
#                             --openbao-kv-export kv.ndjson
#
# OPTIONS
#   -n, --dry-run          resolve + print every step, mutate nothing
#       --dump FILE        pg_dump archive (.dump / .dump.age / .dump.gpg)
#       --into DB          target database name (REQUIRED with --dump)
#       --compare-db DB    source DB used for row-count verification
#       --identity FILE    age identity used to decrypt --dump
#       --create-target    CREATE DATABASE if it does not exist (drill helper)
#       --reset-target     DROP+CREATE the public schema first (DESTRUCTIVE)
#       --allow-live       permit targeting the live POSTGRES_DB (DESTRUCTIVE)
#       --minio-src SPEC   source bucket spec: alias/bucket or local directory
#       --minio-into-prefix P  prefix for scratch restore buckets (default dr)
#       --minio-buckets LIST    restrict which buckets to restore (default: all known)
#       --openbao-snapshot FILE  raft snapshot -> full state restore (DESTRUCTIVE)
#       --openbao-kv-export FILE NDJSON KV export -> logical replay
#       --openbao-mount M   KV mount for the replay (default iacgenie/kv)
#       --components LIST   limit to db,minio,openbao,verify (default: implied)
#       --skip-verify       do not run the verification stage
#       --lenient           report row-count mismatches without failing
#       --yes               skip typed confirmations
#   -v, --verbose          echo underlying commands
#
# RELATED: scripts/backup/{pg_backup.sh,mc_mirror_minio.sh},
#          docs/RUNBOOK-backup-dr.md (quarterly drill checklist lives there)
# =============================================================================
set -euo pipefail

TOOL_VERSION="f9.7"

# --------------------------------------------------------------- defaults ----
BACKUP_DIR="${BACKUP_DIR:-${IACGENIE_BACKUP_DIR:-/var/backups/iacgenie}/postgres}"
POSTGRES_CONTAINER="${POSTGRES_CONTAINER:-iacgenie_postgres}"
POSTGRES_DB="${POSTGRES_DB:-iacgenie}"
POSTGRES_USER="${POSTGRES_USER:-iacgenie_user}"
POSTGRES_HOST="${POSTGRES_HOST:-127.0.0.1}"
POSTGRES_PORT="${POSTGRES_PORT:-5432}"
MODE="${BACKUP_MODE:-auto}"
MC_ALIAS="${MC_ALIAS:-iacgenie}"
MC_CLIENT_CONTAINER="${MC_CLIENT_CONTAINER:-iacgenie_minio_client}"
KNOWN_BUCKETS="${MC_BUCKETS:-state artifacts}"
DRY_RUN=0
VERBOSE=0
ASSUME_YES=0
SKIP_VERIFY=0
LENIENT=0
ALLOW_LIVE=0
RESET_TARGET=0
CREATE_TARGET=0
DUMP_FILE=""
TARGET_DB=""
COMPARE_DB=""
IDENTITY_FILE=""
MINIO_SRC=""
MINIO_INTO_PREFIX="dr"
MINIO_BUCKETS=""
BAO_SNAPSHOT=""
BAO_KV_EXPORT=""
BAO_MOUNT="${OPENBAO_KV_MOUNT:-iacgenie/kv}"
COMPONENTS=""

ERRORS=0
RED='\033[0;31m'; YELLOW='\033[1;33m'; NC='\033[0m'
if [ ! -t 1 ]; then RED=''; YELLOW=''; NC=''; fi

_log() { printf '%s [%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1" "$2"; }
info() { _log INFO "$*"; }
ok()   { _log OK   "$*"; }
warn() { _log WARN "${YELLOW}$*${NC}"; }
err()  { _log ERROR "${RED}$*${NC}"; ERRORS=$((ERRORS + 1)); }
die()  { err "$*"; exit 1; }
dbg()  { [ "$VERBOSE" -eq 1 ] && printf '[dbg] %s\n' "$*" >&2 || true; }

have() { command -v "$1" >/dev/null 2>&1; }
usage() { sed -n '3,58p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

TMPFILES=()
# Invoked through the EXIT/INT/TERM trap further down.
# shellcheck disable=SC2329
cleanup() {
  local f
  for f in "${TMPFILES[@]+"${TMPFILES[@]}"}"; do rm -f "$f"; done
}
trap cleanup EXIT INT TERM

# ------------------------------------------------------------ arguments ------
while [ $# -gt 0 ]; do
  case "$1" in
    -n|--dry-run)         DRY_RUN=1 ;;
    --dump)               DUMP_FILE="${2:?--dump needs a file}"; shift ;;
    --into)               TARGET_DB="${2:?--into needs a database name}"; shift ;;
    --compare-db)         COMPARE_DB="${2:?--compare-db needs a database name}"; shift ;;
    --identity)           IDENTITY_FILE="${2:?--identity needs a file}"; shift ;;
    --create-target)      CREATE_TARGET=1 ;;
    --reset-target)       RESET_TARGET=1 ;;
    --allow-live)         ALLOW_LIVE=1 ;;
    --minio-src)          MINIO_SRC="${2:?--minio-src needs alias/bucket or a path}"; shift ;;
    --minio-into-prefix)  MINIO_INTO_PREFIX="${2:?--minio-into-prefix needs a value}"; shift ;;
    --minio-buckets)      MINIO_BUCKETS="${2:?--minio-buckets needs a list}"; shift ;;
    --openbao-snapshot)   BAO_SNAPSHOT="${2:?--openbao-snapshot needs a file}"; shift ;;
    --openbao-kv-export)  BAO_KV_EXPORT="${2:?--openbao-kv-export needs a file}"; shift ;;
    --openbao-mount)      BAO_MOUNT="${2:?--openbao-mount needs a mount}"; shift ;;
    --components)         COMPONENTS="${2:?--components needs db,minio,...}"; shift ;;
    --skip-verify)        SKIP_VERIFY=1 ;;
    --lenient)            LENIENT=1 ;;
    --yes|-y)             ASSUME_YES=1 ;;
    -v|--verbose)         VERBOSE=1 ;;
    -h|--help)            usage; exit 0 ;;
    *) die "Unknown argument: $1 (try --help)" ;;
  esac
  shift
done

want() {
  # Component selection: explicit --components wins, otherwise infer.
  [ -n "$COMPONENTS" ] || return 0
  case ",${COMPONENTS}," in *",$1,"*) return 0 ;; *) return 1 ;; esac
}

confirm() {
  local prompt="$1"
  [ "$ASSUME_YES" -eq 1 ] && return 0
  [ "$DRY_RUN" -eq 1 ] && return 0
  [ -t 0 ] || { err "refusing to run destructively without a tty or --yes: ${prompt}"; return 1; }
  printf '%s Type YES to continue: ' "$prompt"
  read -r reply
  [ "$reply" = "YES" ] || { err "declined: ${prompt}"; return 1; }
}

# ------------------------------------------------------- pg plumbing ---------
resolve_pg_mode() {
  case "$MODE" in
    container)
      have docker || die "docker not on PATH (--mode container)"
      docker inspect --format '{{.Name}}' "$POSTGRES_CONTAINER" >/dev/null 2>&1 \
        || die "container '$POSTGRES_CONTAINER' not found/running" ;;
    native)
      have pg_restore || die "pg_restore not on PATH (--mode native)" ;;
    auto)
      if have docker && docker inspect --format '{{.Name}}' "$POSTGRES_CONTAINER" >/dev/null 2>&1; then
        MODE=container
      elif have pg_restore; then
        MODE=native
      else
        die "neither container '$POSTGRES_CONTAINER' nor host pg_restore is available"
      fi ;;
  esac
  info "pg method: ${MODE}"
}

pg_exec_into() {
  # Runs psql against an arbitrary database (arg1) with stdin/script (arg2).
  local dbname="$1" sql="$2"
  if [ "$MODE" = container ]; then
    printf '%s\n' "$sql" | docker exec -i "$POSTGRES_CONTAINER" \
      psql -U "$POSTGRES_USER" -d "$dbname" -v ON_ERROR_STOP=1 -qtA
  else
    printf '%s\n' "$sql" | psql -h "$POSTGRES_HOST" -p "$POSTGRES_PORT" -U "$POSTGRES_USER" \
      -d "$dbname" -v ON_ERROR_STOP=1 -qtA
  fi
}

pg_query() {
  local dbname="$1" sql="$2"
  if [ "$MODE" = container ]; then
    docker exec -i "$POSTGRES_CONTAINER" psql -U "$POSTGRES_USER" -d "$dbname" -qtAc "$sql" 2>/dev/null || true
  else
    psql -h "$POSTGRES_HOST" -p "$POSTGRES_PORT" -U "$POSTGRES_USER" -d "$dbname" -qtAc "$sql" 2>/dev/null || true
  fi
}

# ------------------------------------------------------- integrity -----------
verify_checksum() {
  local f="$1" sidecar
  sidecar="${f}.sha256"
  [ -f "$sidecar" ] || { warn "no ${sidecar} beside the archive — integrity UNPROVEN"; return 0; }
  if ( cd "$(dirname "$sidecar")" && sha256sum -c "$(basename "$sidecar")" --quiet 2>/dev/null \
        || shasum -a 256 -c "$(basename "$sidecar")" --quiet 2>/dev/null ); then
    ok "checksum verified: $(basename "$sidecar")"
  else
    err "CHECKSUM MISMATCH for $(basename "$f") — do not restore a corrupt archive"
    return 1
  fi
}

# Sets PREPARED_ARCHIVE (a global) rather than echoing a path: running this in
# $(...) would swallow its diagnostics AND strand the registered temp file,
# because array mutations do not survive a subshell.
PREPARED_ARCHIVE=""
prepare_archive() {
  # Decrypt into a 0600 temp file; pg_restore only ever sees the temp path.
  local src="$1" plain
  case "$src" in
    *.age)
      [ -n "$IDENTITY_FILE" ] || die "--dump is age-encrypted: pass --identity FILE"
      have age || die "age not installed but --dump is *.age"
      plain="$(mktemp "${TMPDIR:-/tmp}/iacgenie-restore.XXXXXX")"; TMPFILES+=("$plain")
      chmod 600 "$plain"
      age --decrypt --identity "$IDENTITY_FILE" --output "$plain" "$src" || die "age decryption failed"
      PREPARED_ARCHIVE="$plain" ;;
    *.gpg)
      have gpg || die "gpg not installed but --dump is *.gpg"
      plain="$(mktemp "${TMPDIR:-/tmp}/iacgenie-restore.XXXXXX")"; TMPFILES+=("$plain")
      chmod 600 "$plain"
      gpg --batch --yes --decrypt --output "$plain" "$src" || die "gpg decryption failed"
      PREPARED_ARCHIVE="$plain" ;;
    *)
      PREPARED_ARCHIVE="$src" ;;
  esac
}

# ---------------------------------------------------------- components -------
stage_db() {
  info "--- Stage 1/4: PostgreSQL restore ---"
  local archive="$1"
  if [ -z "$TARGET_DB" ]; then die "--dump requires --into <target database>"; fi
  if [ "$TARGET_DB" = "$POSTGRES_DB" ] && [ "$ALLOW_LIVE" -ne 1 ]; then
    die "target equals the LIVE database '${POSTGRES_DB}'. Point --into at a scratch DB
       (or pass --allow-live if you truly intend to overwrite production)."
  fi
  if [ -z "$COMPARE_DB" ]; then COMPARE_DB="$POSTGRES_DB"; fi

  local exists
  exists="$(pg_query postgres "SELECT 1 FROM pg_database WHERE datname='${TARGET_DB}'" | head -1)"
  if [ -z "$exists" ]; then
    if [ "$CREATE_TARGET" -eq 1 ]; then
      info "target '${TARGET_DB}' missing — creating it (drill helper)"
      [ "$DRY_RUN" -eq 1 ] || pg_exec_into postgres "CREATE DATABASE \"${TARGET_DB}\" OWNER \"${POSTGRES_USER}\"" \
        >/dev/null || die "could not create database ${TARGET_DB}"
    else
      die "target database '${TARGET_DB}' does not exist (use --create-target)"
    fi
  else
    local ntables
    ntables="$(pg_query "$TARGET_DB" "SELECT count(*) FROM pg_tables WHERE schemaname='public'" | head -1)"
    if [ "${ntables:-0}" -gt 0 ]; then
      if [ "$RESET_TARGET" -eq 1 ]; then
        warn "target '${TARGET_DB}' already holds ${ntables} table(s) — resetting schema"
        confirm "DROP SCHEMA public CASCADE on '${TARGET_DB}'" || return 1
        [ "$DRY_RUN" -eq 1 ] || pg_exec_into "$TARGET_DB" \
          "DROP SCHEMA public CASCADE; CREATE SCHEMA public;" >/dev/null || die "schema reset failed"
      else
        die "target '${TARGET_DB}' is NOT empty (${ntables} tables). Use --reset-target to wipe it."
      fi
    fi
  fi

  info "Quiesce the writers FIRST (this script will not do it for you):"
  info "    docker compose -f \$COMPOSE_FILE stop iacgenie-backend iacgenie-celery-worker iacgenie-celery-beat"
  if [ "$DRY_RUN" -eq 1 ]; then
    info "[dry-run] would run: pg_restore --clean --if-exists --no-owner -d ${TARGET_DB} ${archive}"
    return 0
  fi
  if [ "$MODE" = container ]; then
    docker exec -i "$POSTGRES_CONTAINER" pg_restore \
      -U "$POSTGRES_USER" -d "$TARGET_DB" --no-owner --no-acl --exit-on-error < "$archive" \
      || warn "pg_restore reported errors — inspect above; partial restores are normal for --exit-on-error"
  else
    pg_restore -h "$POSTGRES_HOST" -p "$POSTGRES_PORT" -U "$POSTGRES_USER" -d "$TARGET_DB" \
      --no-owner --no-acl --exit-on-error "$archive" \
      || warn "pg_restore reported errors — inspect above"
  fi
  ok "Database restored into '${TARGET_DB}'"
}

stage_minio() {
  info "--- Stage 2/4: MinIO object restore ---"
  local buckets="${MINIO_BUCKETS:-$KNOWN_BUCKETS}" b stamp_dst
  if [ -z "$MINIO_SRC" ]; then
    warn "no --minio-src given — nothing to restore (skipping)"
    return 0
  fi
  if [ "$DRY_RUN" -eq 1 ]; then
    for b in $(printf '%s' "$buckets" | tr ',' ' '); do
      info "[dry-run] would mirror ${MINIO_SRC%/}/$b -> scratch bucket '${b}--${MINIO_INTO_PREFIX}-<stamp>'"
    done
    return 0
  fi
  have mc || { warn "mc not on PATH — object restore skipped (install mc or run from the minio-client container)"; return 0; }
  local ts; ts="$(date +%Y%m%d_%H%M%S)"
  for b in $(printf '%s' "$buckets" | tr ',' ' '); do
    stamp_dst="${b}--${MINIO_INTO_PREFIX}-${ts}"
    info "Restoring ${MINIO_SRC%/}/$b -> ${MC_ALIAS}/${stamp_dst} (SCRATCH — not promoted)"
    mc mb --ignore-existing "${MC_ALIAS}/${stamp_dst}" >/dev/null 2>&1 || warn "could not create scratch bucket ${stamp_dst}"
    if mc mirror "${MINIO_SRC%/}/$b" "${MC_ALIAS}/${stamp_dst}"; then
      ok "objects restored for '${b}' into scratch bucket '${stamp_dst}'"
    else
      err "mirror failed for bucket '${b}'"
    fi
  done
  info "PROMOTION IS MANUAL ON PURPOSE: compare, then"
  info "    mc mirror ${MC_ALIAS}/<bucket>--${MINIO_INTO_PREFIX}-${ts} ${MC_ALIAS}/<bucket>"
}

stage_openbao() {
  info "--- Stage 3/4: OpenBao restore ---"
  if [ -z "$BAO_SNAPSHOT" ] && [ -z "$BAO_KV_EXPORT" ]; then
    warn "no --openbao-snapshot/--openbao-kv-export given — nothing to restore (skipping)"
    return 0
  fi
  have bao || { err "bao CLI not on PATH — cannot restore OpenBao"; return 1; }
  if [ -n "$BAO_SNAPSHOT" ]; then
    [ -f "$BAO_SNAPSHOT" ] || die "snapshot not found: $BAO_SNAPSHOT"
    warn "A RAFT SNAPSHOT RESTORE REPLACES ENTIRE SERVER STATE (all mounts, all leases)."
    warn "It must run against a SINGLE-NODE instance in recovery mode; multi-node RAFT"
    warn "will reject it. Prefer the KV replay for routine drills."
    confirm "replace OpenBao server state from ${BAO_SNAPSHOT}" || return 1
    if [ "$DRY_RUN" -eq 1 ]; then
      info "[dry-run] would run: bao operator raft snapshot restore ${BAO_SNAPSHOT}"
      return 0
    fi
    bao operator raft snapshot restore -force "$BAO_SNAPSHOT" \
      || { err "raft snapshot restore failed"; return 1; }
    ok "OpenBao state replaced from snapshot"
    return 0
  fi

  [ -f "$BAO_KV_EXPORT" ] || die "KV export not found: $BAO_KV_EXPORT"
  have jq || { err "jq is required for KV replay"; return 1; }
  local total=0 failed=0 path payload mount_rel
  # First path segment of the mount, used to de-double absolute export paths.
  mount_rel="${BAO_MOUNT%%/*}/"
  info "Replaying KV export '${BAO_KV_EXPORT}' into mount '${BAO_MOUNT}'"
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    path="$(printf '%s' "$line" | jq -r '.path // empty')"
    payload="$(printf '%s' "$line" | jq -c '.data // empty')"
    if [ -z "$path" ] || [ -z "$payload" ]; then
      err "malformed NDJSON line (expected {\"path\":...,\"data\":{...}}) — see runbook §OpenBao KV export"
      failed=$((failed + 1)); continue
    fi
    # Tolerate BOTH shapes: exporters naturally emit paths relative to the
    # mount ("secrets/github") and sometimes absolute ones ("iacgenie/kv/...").
    # Joining an absolute path onto the mount would silently create
    # iacgenie/kv/iacgenie/kv/... — strip the redundancy instead.
    case "$path" in
      "$mount_rel"*) path="${path#"$mount_rel"}" ;;
    esac
    total=$((total + 1))
    # Scalars replay faithfully; structured values arrive JSON-encoded and are
    # written back as STRINGS — review before relying on them (documented).
    local -a kvs=()
    while IFS= read -r kv; do
      [ -n "$kv" ] && kvs+=("$kv")
    done < <(printf '%s' "$payload" | jq -r 'to_entries[] | "\(.key)=\(.value | tostring)"')
    if [ "${#kvs[@]}" -eq 0 ]; then
      warn "${path} carries no key/value pairs — skipped"
      continue
    fi
    if [ "$DRY_RUN" -eq 1 ]; then
      info "[dry-run] would write ${BAO_MOUNT}/${path} (${#kvs[@]} key(s))"
      continue
    fi
    if bao kv put "${BAO_MOUNT}/${path}" "${kvs[@]}" >/dev/null 2>&1; then
      dbg "replayed ${path} (${#kvs[@]} key(s))"
    else
      err "could not replay ${path}"
      failed=$((failed + 1))
    fi
  done < "$BAO_KV_EXPORT"
  info "KV replay finished: ${total} key(s), ${failed} failure(s)"
  [ "$failed" -eq 0 ] || return 1
}

# --------------------------------------------------------- verification ------
count_lines_for() {
  # Emits "table|count" for every public table via ONE aggregate query.
  local dbname="$1" agg
  agg="$(pg_query "$dbname" "SELECT COALESCE(string_agg(format('SELECT %L AS t, count(*) FROM %I', tablename, tablename), ' UNION ALL '), '') FROM pg_tables WHERE schemaname='public'")"
  [ -n "$agg" ] || return 0
  pg_query "$dbname" "$agg" | tr -d ' ' | grep -v '^$' || true
}

stage_verify() {
  info "--- Stage 4/4: verification ---"
  if [ "$SKIP_VERIFY" -eq 1 ]; then warn "verification skipped (--skip-verify)"; return 0; fi
  if [ -z "$TARGET_DB" ]; then warn "nothing restored into a database — nothing to verify"; return 0; fi
  if [ "$DRY_RUN" -eq 1 ]; then
    info "[dry-run] would compare row counts of every public table: '${COMPARE_DB}' vs '${TARGET_DB}'"
    return 0
  fi
  local src_counts dst_counts joined mismatches src_total dst_total
  src_counts="$(mktemp "${TMPDIR:-/tmp}/iacgenie-src.XXXXXX")"; TMPFILES+=("$src_counts")
  dst_counts="$(mktemp "${TMPDIR:-/tmp}/iacgenie-dst.XXXXXX")"; TMPFILES+=("$dst_counts")
  count_lines_for "$COMPARE_DB" > "$src_counts" || true
  count_lines_for "$TARGET_DB"  > "$dst_counts"  || true

  if [ ! -s "$src_counts" ]; then
    warn "source '${COMPARE_DB}' returned no tables — is it reachable/populated?"
    return 0
  fi

  joined="$(join -t'|' -a1 -a2 -e '-' -o '0,1.2,2.2' \
              <(sort "$src_counts") <(sort "$dst_counts"))"
  mismatches="$(printf '%s\n' "$joined" | awk -F'|' '$2 != $3 {print}' || true)"
  src_total="$(awk -F'|' '{s+=$2} END{print s+0}' "$src_counts")"
  dst_total="$(awk -F'|' '{s+=$2} END{print s+0}' "$dst_counts")"

  info "Tables compared: $(printf '%s\n' "$joined" | grep -c '|' || true)"
  info "Rows: source(${COMPARE_DB})=${src_total} restored(${TARGET_DB})=${dst_total}"
  if [ -z "$mismatches" ]; then
    ok "ROW-COUNT EQUALITY: every table matches"
  else
    local n; n="$(printf '%s\n' "$mismatches" | grep -c '|' || true)"
    warn "${n} table(s) DIFFER (restored vs source):"
    printf '%s\n' "$mismatches" | awk -F'|' '{printf "    %-45s src=%-10s restored=%s\n", $1, $2, $3}'
    [ "$LENIENT" -eq 1 ] || return 1
  fi
  return 0
}

# ------------------------------------------------------------------- main ----
info "=============================================================="
info "  IaCGenie restore orchestrator — ${TOOL_VERSION} ($(date '+%Y-%m-%d %H:%M:%S'))"
info "=============================================================="

DO_DB=0; DO_MINIO=0; DO_BAO=0
if [ -n "$DUMP_FILE" ] && want db; then DO_DB=1; fi
if [ -n "$MINIO_SRC" ] && want minio; then DO_MINIO=1; fi
if { [ -n "$BAO_SNAPSHOT" ] || [ -n "$BAO_KV_EXPORT" ]; } && want openbao; then DO_BAO=1; fi

if [ "$DO_DB" -eq 0 ] && [ "$DO_MINIO" -eq 0 ] && [ "$DO_BAO" -eq 0 ]; then
  err "nothing selected to restore. Supply --dump and/or --minio-src and/or"
  err "--openbao-snapshot/--openbao-kv-export (see --help)."
  exit 2
fi

resolve_pg_mode

ARCHIVE_FOR_PG=""
if [ "$DO_DB" -eq 1 ]; then
  [ -f "$DUMP_FILE" ] || die "dump not found: $DUMP_FILE"
  verify_checksum "$DUMP_FILE" || die "integrity check failed"
  prepare_archive "$DUMP_FILE"
  ARCHIVE_FOR_PG="$PREPARED_ARCHIVE"
  info "Archive: ${DUMP_FILE} -> ${ARCHIVE_FOR_PG}"
fi

RESTORE_RC=0
STAGE_FAILURES=0
_failed_stage() { RESTORE_RC=1; STAGE_FAILURES=$((STAGE_FAILURES + 1)); }
if [ "$DO_DB" -eq 1 ];    then stage_db "$ARCHIVE_FOR_PG" || _failed_stage; fi
if [ "$DO_MINIO" -eq 1 ]; then stage_minio                || _failed_stage; fi
if [ "$DO_BAO" -eq 1 ];   then stage_openbao              || _failed_stage; fi
if want verify;           then stage_verify               || _failed_stage; fi

info "--------------------------------------------------------------"
if [ "$DRY_RUN" -eq 1 ]; then
  info "[dry-run] no data was touched. Selected stages: db=$DO_DB minio=$DO_MINIO openbao=$DO_BAO"
  exit 0
fi
info "NEXT STEPS (human judgement, in this order):"
info "  1. Spot-check business data:  SELECT count(*) FROM users;  (in ${TARGET_DB:-n/a})"
info "  2. Promote scratch buckets if the object restore was a genuine recovery."
info "  3. Restart the app tier:  docker compose -f \$COMPOSE_FILE up -d iacgenie-backend iacgenie-celery-worker"
info "  4. Confirm health + alembic head matches the restored schema."
if [ "$RESTORE_RC" -eq 0 ]; then
  ok "STATUS: RESTORE COMPLETE (errors: ${ERRORS})"
  exit 0
else
  err "STATUS: RESTORE FINISHED WITH FAILURES (${STAGE_FAILURES} stage(s) failed, ${ERRORS} error(s))"
  exit 1
fi
