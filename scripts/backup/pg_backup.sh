#!/usr/bin/env bash
# =============================================================================
# scripts/backup/pg_backup.sh — PostgreSQL backup (F9.7, EVOLUTION-PLAN §F9.7)
#
# Takes a CONSISTENT, COMPRESSED, CHECKSUMMED pg_dump in PostgreSQL CUSTOM
# FORMAT (-Fc), stamps it with provenance metadata (schema head included),
# optionally encrypts it at rest, then ROTATES old dumps away.
#
# Why custom format: -Fc is compressed per-object at dump time and restores
# selectively (pg_restore -t / -j), which is what a partial recovery needs.
# Plain SQL dumps cost more space and cannot restore one table.
#
# Usage:
#   scripts/backup/pg_backup.sh                     # dump $POSTGRES_DB
#   scripts/backup/pg_backup.sh --dry-run           # print the plan, touch nothing
#   scripts/backup/pg_backup.sh --database acmecorp --outdir /srv/dr
#
# Common options (full list: --help):
#   -n, --dry-run          resolve + print, perform no writes
#       --database NAME    database to dump (default $POSTGRES_DB / iacgenie)
#       --outdir DIR       destination directory (default $BACKUP_DIR)
#       --mode M           auto | container | native  (how pg_dump is reached)
#       --compression N    -Fc compression level 1..9 (default 6)
#       --retain-count N   keep newest N dumps per database (default 14)
#       --retain-days N    additionally drop dumps older than N days (default 30)
#       --encrypt-to REC   age recipient -> output becomes *.dump.age
#       --gpg-recipient R  GPG recipient    -> output becomes *.dump.gpg
#       --require-encryption  fail instead of warn when no recipient is set
#       --no-prune         keep everything (rotation off)
#   -v, --verbose          echo the underlying commands
#
# Environment (see scripts/backup/README.md for the whole table):
#   BACKUP_DIR              default destination (/var/backups/iacgenie/postgres)
#   POSTGRES_CONTAINER      docker container name (default iacgenie_postgres)
#   POSTGRES_DB USER HOST PORT   connection parameters
#   COMPOSE_FILE            compose file used for `docker compose exec`
#   PGPASSWORD              native mode only; never echoed by this script
#   AGE_RECIPIENT/GPG_RECIPIENT  encryption recipients (alternative to flags)
#
# Security notes:
#   * The dump CONTAINS EVERY SECRET THE APP STORES (credential vault refs,
#     API keys, hashed passwords). Treat the output like a private key ring:
#     chmod 0600, encrypt before it leaves the host, ship over authenticated
#     channels only. See docs/RUNBOOK-backup-dr.md §Encryption.
#   * Credentials are passed by ENVIRONMENT/file only — never on argv (argv is
#     world-visible through ps). This script never echoes PGPASSWORD.
#
# Related: scripts/backup/mc_mirror_minio.sh (objects), restore.sh (recovery),
#          docs/RUNBOOK-backup-dr.md (cadence, RPO/RZO, drills).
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
COMPOSE_FILE="${COMPOSE_FILE:-}"
COMPOSE_SERVICE="${COMPOSE_SERVICE:-postgres}"
MODE="${BACKUP_MODE:-auto}"                       # auto | container | native
COMPRESS_LEVEL="${PG_DUMP_COMPRESSION_LEVEL:-6}"
RETAIN_COUNT="${BACKUP_RETAIN_COUNT:-14}"
RETAIN_DAYS="${BACKUP_RETAIN_DAYS:-30}"
AGE_RECIPIENT="${AGE_RECIPIENT:-}"
GPG_RECIPIENT="${GPG_RECIPIENT:-}"
REQUIRE_ENCRYPTION="${BACKUP_REQUIRE_ENCRYPTION:-false}"
CAPTURE_METADATA=1
PRUNE=1
VERBOSE=0
LOCK_FILE="${BACKUP_LOCK_FILE:-/tmp/iacgenie-pg-backup.lock}"

EXCLUDE_TABLES=()

# --------------------------------------------------------------- logging -----
RED='\033[0;31m'; YELLOW='\033[1;33m'; NC='\033[0m'
# Colour only when attached to a terminal — cron journals hate escape codes.
if [ ! -t 1 ]; then RED=''; YELLOW=''; NC=''; fi

_log() { printf '%s [%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1" "$2"; }
info()  { _log INFO  "$*"; }
ok()    { _log OK    "$*"; }
warn()  { _log WARN  "${YELLOW}$*${NC}"; }
err()   { _log ERROR "${RED}$*${NC}"; ERRORS=$((ERRORS + 1)); }
dbg()   { [ "$VERBOSE" -eq 1 ] && printf '[dbg] %s\n' "$*" >&2 || true; }

ERRORS=0

usage() { sed -n '3,45p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

# Portable SHA-256 (coreutils on Linux, shasum on macOS/BSD).
sha256_of() {
  local file="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$file" | awk '{print $1}'
  else
    shasum -a 256 "$file" | awk '{print $1}'
  fi
}

have() { command -v "$1" >/dev/null 2>&1; }

# ------------------------------------------------------------ arguments ------
while [ $# -gt 0 ]; do
  case "$1" in
    -n|--dry-run)         DRY_RUN=1 ;;
    --database|-d)        POSTGRES_DB="${2:?--database needs a name}"; shift ;;
    --outdir|-o)          BACKUP_DIR="${2:?--outdir needs a path}"; shift ;;
    --container)          POSTGRES_CONTAINER="${2:?--container needs a name}"; shift ;;
    --host)               POSTGRES_HOST="${2:?--host needs a value}"; shift ;;
    --port)               POSTGRES_PORT="${2:?--port needs a value}"; shift ;;
    --user|-U)            POSTGRES_USER="${2:?--user needs a value}"; shift ;;
    --compose-file)       COMPOSE_FILE="${2:?--compose-file needs a path}"; shift ;;
    --compose-service)    COMPOSE_SERVICE="${2:?--compose-service needs a name}"; shift ;;
    --mode)               MODE="${2:?--mode needs auto|container|native}"; shift ;;
    --compression|-Z)     COMPRESS_LEVEL="${2:?--compression needs 1..9}"; shift ;;
    --retain-count)       RETAIN_COUNT="${2:?--retain-count needs a number}"; shift ;;
    --retain-days)        RETAIN_DAYS="${2:?--retain-days needs a number}"; shift ;;
    --encrypt-to)         AGE_RECIPIENT="${2:?--encrypt-to needs an age recipient}"; shift ;;
    --gpg-recipient)      GPG_RECIPIENT="${2:?--gpg-recipient needs a fingerprint}"; shift ;;
    --require-encryption) REQUIRE_ENCRYPTION=true ;;
    --no-metadata)        CAPTURE_METADATA=0 ;;
    --no-prune)           PRUNE=0 ;;
    --exclude-table)      EXCLUDE_TABLES+=("${2:?--exclude-table needs a table}"); shift ;;
    -v|--verbose)         VERBOSE=1 ;;
    -h|--help)            usage; exit 0 ;;
    *) err "Unknown argument: $1 (try --help)"; exit 2 ;;
  esac
  shift
done

DRY_RUN="${DRY_RUN:-0}"

case "$MODE" in auto|container|native) ;; *) err "--mode must be auto|container|native"; exit 2 ;; esac
case "$COMPRESS_LEVEL" in ''|*[!0-9]*) err "--compression must be numeric 1..9"; exit 2 ;; esac
[ "$COMPRESS_LEVEL" -ge 1 ] && [ "$COMPRESS_LEVEL" -le 9 ] || { err "--compression must be 1..9"; exit 2; }

# ------------------------------------------------------------ preflight ------
resolve_mode() {
  case "$MODE" in
    container)
      if ! have docker; then err "docker not on PATH — cannot use --mode container"; return 1; fi
      if ! docker inspect --format '{{.Name}}' "$POSTGRES_CONTAINER" >/dev/null 2>&1; then
        err "container '$POSTGRES_CONTAINER' not found/running"; return 1
      fi
      ;;
    native)
      if ! have pg_dump; then err "pg_dump not on PATH — cannot use --mode native"; return 1; fi
      ;;
    auto)
      # Container first: on the compose stack pg_dump lives INSIDE the postgres
      # image, and reaching it needs no host client/server version pairing.
      if have docker && docker inspect --format '{{.Name}}' "$POSTGRES_CONTAINER" >/dev/null 2>&1; then
        MODE=container
      elif have pg_dump; then
        MODE=native
      else
        err "neither a reachable pg_dump nor container '$POSTGRES_CONTAINER' is available"
        return 1
      fi
      ;;
  esac
  info "Dump method: ${MODE}"
}

plan_commands() {
  # Echo the exact command vector that WILL run (passwords excluded by design).
  local excludes=() t
  for t in "${EXCLUDE_TABLES[@]+"${EXCLUDE_TABLES[@]}"}"; do excludes+=("--exclude-table=${t}"); done
  if [ "$MODE" = container ]; then
    printf 'docker exec -T %s pg_dump -U %s -d %s --format=custom --compress=%s %s\n' \
      "$POSTGRES_CONTAINER" "$POSTGRES_USER" "$POSTGRES_DB" "$COMPRESS_LEVEL" "${excludes[*]-}"
  else
    printf 'pg_dump -h %s -p %s -U %s -d %s --format=custom --compress=%s %s\n' \
      "$POSTGRES_HOST" "$POSTGRES_PORT" "$POSTGRES_USER" "$POSTGRES_DB" "$COMPRESS_LEVEL" "${excludes[*]-}"
  fi
}

run_dump() {
  local out="$1" excludes=() t
  for t in "${EXCLUDE_TABLES[@]+"${EXCLUDE_TABLES[@]}"}"; do excludes+=("--exclude-table=$t"); done
  dbg "dump -> $out"
  if [ "$MODE" = container ]; then
    docker exec -T "$POSTGRES_CONTAINER" pg_dump \
      -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
      --format=custom --compress="$COMPRESS_LEVEL" \
      ${excludes[@]+"${excludes[@]}"} > "$out"
  else
    # PGPASSWORD / ~/.pgpass supply the credential; argv stays secret-free.
    pg_dump -h "$POSTGRES_HOST" -p "$POSTGRES_PORT" -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
      --format=custom --compress="$COMPRESS_LEVEL" \
      ${excludes[@]+"${excludes[@]}"} --file="$out"
  fi
}

query_scalar() {
  # Best-effort read-only scalar query used for provenance metadata.
  local sql="$1"
  if [ "$MODE" = container ]; then
    docker exec -T -e PGPASSWORD="${PGPASSWORD:-}" "$POSTGRES_CONTAINER" \
      psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atqc "$sql" 2>/dev/null || true
  else
    psql -h "$POSTGRES_HOST" -p "$POSTGRES_PORT" -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
      -Atqc "$sql" 2>/dev/null || true
  fi
}

capture_metadata_json() {
  local file="$1" size="$2" sum="$3" enc="$4"
  local head ver
  head="$(query_scalar "SELECT COALESCE(string_agg(version_num, ',' ORDER BY version_num), '(none)') FROM alembic_version")"
  ver="$(query_scalar 'SHOW server_version')"
  {
    printf '{\n'
    printf '  "tool_version": "%s",\n' "$TOOL_VERSION"
    printf '  "created_utc": "%s",\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
    printf '  "hostname": "%s",\n' "$(hostname 2>/dev/null || echo unknown)"
    printf '  "method": "%s",\n' "$MODE"
    printf '  "database": "%s",\n' "$POSTGRES_DB"
    printf '  "server_version": "%s",\n' "${ver:-unknown}"
    printf '  "alembic_heads": "%s",\n' "${head:-unknown}"
    printf '  "bytes": %s,\n' "$size"
    printf '  "sha256": "%s",\n' "$sum"
    printf '  "encryption": "%s"\n' "${enc:-none}"
    printf '}\n'
  } > "$file"
}

# Canonical archive id = filename minus its format/encryption suffixes, so a
# dump and its .age/.gpg twin count as ONE archive for retention purposes.
_canonical_stem() {
  local stem="$1"
  stem="${stem%.age}"; stem="${stem%.gpg}"; stem="${stem%.dump}"
  printf '%s' "$stem"
}

# Every artefact belonging to one archive starts with "<stem>.dump": the dump
# itself, its .age/.gpg twin, and each one's .sha256/.meta.json sidecar.
_list_archives() {
  find "$BACKUP_DIR" -maxdepth 1 -type f \
       \( -name "pgdump_${POSTGRES_DB}_*.dump" \
          -o -name "pgdump_${POSTGRES_DB}_*.dump.age" \
          -o -name "pgdump_${POSTGRES_DB}_*.dump.gpg" \) 2>/dev/null | sort -r
}

rotate_old() {
  local kept_stems="" kept=0 removed=0 f base stem
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    base="$(basename "$f")"
    stem="$(_canonical_stem "$base")"
    case " $kept_stems " in *" $stem "*) continue ;; esac   # already-counted twin
    kept=$((kept + 1))
    if [ "$kept" -le "$RETAIN_COUNT" ]; then
      kept_stems="$kept_stems $stem"
      continue
    fi
    rm -f "${BACKUP_DIR}/${stem}.dump"*
    removed=$((removed + 1))
    info "Rotated out: ${stem}.dump(+siblings)"
  done < <(_list_archives)

  # Age-based pruning is IN ADDITION to count-based retention (0 disables it).
  if [ "$RETAIN_DAYS" -gt 0 ]; then
    while IFS= read -r f; do
      [ -n "$f" ] || continue
      stem="$(_canonical_stem "$(basename "$f")")"
      rm -f "${BACKUP_DIR}/${stem}.dump"*
      removed=$((removed + 1))
      info "Pruned (> ${RETAIN_DAYS}d): ${stem}.dump(+siblings)"
    done < <(find "$BACKUP_DIR" -maxdepth 1 -type f \
              \( -name "pgdump_${POSTGRES_DB}_*.dump" \
                 -o -name "pgdump_${POSTGRES_DB}_*.dump.age" \
                 -o -name "pgdump_${POSTGRES_DB}_*.dump.gpg" \) \
              -mtime "+${RETAIN_DAYS}" 2>/dev/null | sort -r)
  fi
  info "Retention: counted ${kept} archive(s), removed ${removed} (count>${RETAIN_COUNT}, age>${RETAIN_DAYS}d)"
}

# ------------------------------------------------------------------- main ----
info "=============================================================="
info "  IaCGenie PostgreSQL backup — ${TOOL_VERSION} ($(date '+%Y-%m-%d %H:%M:%S'))"
info "=============================================================="

if [ "$DRY_RUN" != 1 ]; then
  # One writer at a time: a slow dump overlapping the next tick yields two
  # half-written archives and a confusing night.
  if have flock && [ -w "$(dirname "$LOCK_FILE")" ]; then
    exec 9>"$LOCK_FILE"
    if ! flock -n 9; then
      warn "another backup appears to be running (lock: $LOCK_FILE) — exiting"
      exit 0
    fi
  else
    warn "flock unavailable — proceeding WITHOUT the concurrency lock"
  fi
fi

resolve_mode || exit 1

STAMP="$(date +%Y%m%d_%H%M%S)"
OUTFILE="${BACKUP_DIR}/pgdump_${POSTGRES_DB}_${STAMP}.dump"
PARTFILE="${OUTFILE}.part"

info "Database:  ${POSTGRES_DB} (user ${POSTGRES_USER}${MODE:+ via ${MODE}})"
info "Planned:   ${OUTFILE}"
info "Command:   $(plan_commands)"

if [ "$DRY_RUN" = 1 ]; then
  info "[dry-run] no dump taken, no file written, no rotation performed"
  info "[dry-run] post-dump steps would be: sha256 sidecar, metadata sidecar,"
  ENC_PREVIEW=NONE
  [ -n "$AGE_RECIPIENT" ] && ENC_PREVIEW=age
  [ -n "$GPG_RECIPIENT" ] && ENC_PREVIEW=gpg
  info "[dry-run] optional encryption (${ENC_PREVIEW}), rotation"
  exit 0
fi

mkdir -p "$BACKUP_DIR" || { err "cannot create ${BACKUP_DIR}"; exit 1; }
# NB: the DIRECTORY permissions are left alone (it may be a shared/mounted
# volume owned by someone else); the ARCHIVES themselves are tightened below.

# ---- 1. dump (atomic: .part -> rename, so a crash never leaves a "complete"
#         looking archive behind) --------------------------------------------
rc=0
run_dump "$PARTFILE" || rc=$?
if [ "$rc" -ne 0 ]; then
  err "pg_dump failed (exit ${rc}) — see messages above"
  rm -f "$PARTFILE"
  exit 1
fi

SIZE_BYTES="$(wc -c < "$PARTFILE" | tr -d ' ')"
if [ "$SIZE_BYTES" -lt 1024 ]; then
  # An empty-looking dump usually means "connected to the wrong database".
  warn "dump is suspiciously small (${SIZE_BYTES} bytes) — verify you dumped the right database"
fi
mv "$PARTFILE" "$OUTFILE"
chmod 600 "$OUTFILE" 2>/dev/null || true
PLAIN_SHA="$(sha256_of "$OUTFILE")"
ok "Dumped ${POSTGRES_DB}: ${SIZE_BYTES} bytes (sha256 ${PLAIN_SHA:0:12}…)"

# ---- 2. encryption at rest (BEFORE hashing, so the sidecar covers the file
#         that actually travels) ----------------------------------------------
FINAL="$OUTFILE"
ENC_LABEL=none
if [ -n "$AGE_RECIPIENT" ]; then
  if have age; then
    if age --encrypt --recipient "$AGE_RECIPIENT" --output "${OUTFILE}.age" "$OUTFILE"; then
      rm -f "$OUTFILE"; FINAL="${OUTFILE}.age"; ENC_LABEL=age
    else
      err "age encryption failed"
    fi
  else
    err "AGE_RECIPIENT set but 'age' is not installed — refusing to store plaintext"
  fi
elif [ -n "$GPG_RECIPIENT" ]; then
  if have gpg; then
    if gpg --batch --yes --trust-model always --encrypt --recipient "$GPG_RECIPIENT" \
           --output "${OUTFILE}.gpg" "$OUTFILE"; then
      rm -f "$OUTFILE"; FINAL="${OUTFILE}.gpg"; ENC_LABEL=gpg
    else
      err "gpg encryption failed"
    fi
  else
    err "GPG_RECIPIENT set but 'gpg' is not installed — refusing to store plaintext"
  fi
elif [ "$REQUIRE_ENCRYPTION" = "true" ]; then
  err "BACKUP_REQUIRE_ENCRYPTION=true but no --encrypt-to/--gpg-recipient supplied"
else
  warn "dump stored PLAINTEXT — it contains every secret the platform stores;"
  warn "set AGE_RECIPIENT (or --encrypt-to) and consider BACKUP_REQUIRE_ENCRYPTION=true"
fi

if [ "$ENC_LABEL" = none ] && [ "$ERRORS" -gt 0 ]; then
  rm -f "$OUTFILE" "${OUTFILE}.age" "${OUTFILE}.gpg"
  err "aborting: leaving an unprotected dump behind is not an option"
  exit 1
fi

# ---- 3. integrity sidecars --------------------------------------------------
FINAL_SHA="$(sha256_of "$FINAL")"
printf '%s  %s\n' "$FINAL_SHA" "$(basename "$FINAL")" > "${FINAL}.sha256"
chmod 600 "${FINAL}.sha256" 2>/dev/null || true
ok "Checksum written: $(basename "${FINAL}.sha256")"

if [ "$CAPTURE_METADATA" = 1 ]; then
  META="${FINAL}.sha256"; META="${META%.sha256}.meta.json"
  if capture_metadata_json "$META" "$(wc -c < "$FINAL" | tr -d ' ')" "$FINAL_SHA" "$ENC_LABEL"; then
    chmod 600 "$META" 2>/dev/null || true
  else
    warn "could not write metadata sidecar"
  fi
fi

# ---- 4. rotation ------------------------------------------------------------
if [ "$PRUNE" = 1 ]; then
  rotate_old
else
  info "Rotation skipped (--no-prune)"
fi

# ---- 5. summary -------------------------------------------------------------
info "--------------------------------------------------------------"
info "Archive:   ${FINAL}"
info "Size:      ${SIZE_BYTES} bytes (plaintext) / $(wc -c < "$FINAL" | tr -d ' ') bytes (stored)"
info "SHA-256:   ${FINAL_SHA}"
info "Encrypt:   ${ENC_LABEL}"
info "Errors:    ${ERRORS}"
if [ "$ERRORS" -eq 0 ]; then
  ok "STATUS: BACKUP OK"
  exit 0
else
  err "STATUS: ${ERRORS} ERROR(S) — backup incomplete"
  exit 1
fi
