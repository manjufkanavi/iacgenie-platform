#!/usr/bin/env bash
# =============================================================================
# scripts/backup/mc_mirror_minio.sh — MinIO object backup (F9.7, §F9.7)
#
# Mirrors the platform's MinIO buckets (by default `state` and `artifacts`)
# to a durable destination with `mc mirror`, so object storage survives the
# loss of the MinIO host/volume.
#
# WHY THESE BUCKETS MATTER MOST
#   * state     — OpenTofu REMOTE state (F2.1). Losing it loses every managed
#                 environment's ground truth. Provisioned VERSIONED (F2.3), so
#                 accidental deletes are recoverable with `mc mirror --rewind`.
#   * artifacts — generated IaC, plans, reports. Expensive to recreate, and
#                 customers care about them being there afterwards.
#   Other buckets (logs/plans/outputs, MINIO_BUCKET) ride along via --buckets.
#
# USAGE
#   scripts/backup/mc_mirror_minio.sh --check                      # compatibility probe
#   scripts/backup/mc_mirror_minio.sh --dry-run --dest /srv/dr/minio
#   scripts/backup/mc_mirror_minio.sh --dest /srv/dr/minio
#   scripts/backup/mc_mirror_minio.sh --dest remote:dr --buckets state,artifacts,plans
#   scripts/backup/mc_mirror_minio.sh --dest /srv/dr/minio --remove --yes   # DESTRUCTIVE
#
# OPTIONS
#   -n, --dry-run        print/execute nothing mutating; degrades to a report
#                        if this `mc` build lacks `mirror --dry-run`
#       --dest SPEC      destination: local path or `alias:bucket[/prefix]`
#       --buckets LIST   comma/space separated (default $MC_BUCKETS)
#       --alias NAME     mc alias for the SOURCE (default $MC_ALIAS / iacgenie)
#       --mode M         auto | container | native  (how `mc` is reached)
#       --check          probe only: mc version, alias, buckets, versioning
#       --remove         also delete destination objects absent at source
#       --rewind SPEC    mirror the bucket AS OF a time ("<24h>", RFC3339)
#       --yes            skip the destructive-operation confirmation
#       --extra FLAGS    additional flags appended to every `mc mirror`
#   -v, --verbose        echo the underlying commands
#
# COMPATIBILITY CAVEAT (read before trusting this on a new host)
#   The stack runs pgsty/silo, a MinIO-API-compatible FORK that happens to ship
#   `/usr/bin/mc` (see the note above the minio service in
#   infra/docker-compose/docker-compose.base.yml). Server-side S3 API parity is
#   the point; CLIENT-side `mc` parity is NOT guaranteed by that statement.
#   `--check` exists to measure it: it prints the mc build, proves the alias
#   authenticates, lists buckets, reports bucket versioning, and tells you
#   whether THIS build accepts `mirror --dry-run`. Record the answer in
#   docs/RUNBOOK-backup-dr.md (§Drill log) rather than assuming it.
#
# RELATED: scripts/backup/pg_backup.sh, restore.sh, docs/RUNBOOK-backup-dr.md
# =============================================================================
set -euo pipefail

TOOL_VERSION="f9.7"

# --------------------------------------------------------------- defaults ----
MC_ALIAS="${MC_ALIAS:-iacgenie}"
MC_ENDPOINT="${MC_ENDPOINT:-http://127.0.0.1:9000}"
MINIO_ROOT_USER="${MINIO_ROOT_USER:-}"
MINIO_ROOT_PASSWORD="${MINIO_ROOT_PASSWORD:-}"
MC_CLIENT_CONTAINER="${MC_CLIENT_CONTAINER:-iacgenie_minio_client}"
MC_MODE="${MC_MODE:-auto}"                                  # auto | container | native
MC_BUCKETS="${MC_BUCKETS:-state artifacts}"
MC_MIRROR_DEST="${MC_MIRROR_DEST:-}"
MC_EXTRA_FLAGS="${MC_EXTRA_FLAGS:-}"
REMOVE=0
DRY_RUN=0
CHECK_ONLY=0
REWIND=""
ASSUME_YES=0
VERBOSE=0

ERRORS=0
RED='\033[0;31m'; YELLOW='\033[1;33m'; NC='\033[0m'
if [ ! -t 1 ]; then RED=''; YELLOW=''; NC=''; fi

_log() { printf '%s [%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$1" "$2"; }
info() { _log INFO "$*"; }
ok()   { _log OK   "$*"; }
warn() { _log WARN "${YELLOW}$*${NC}"; }
err()  { _log ERROR "${RED}$*${NC}"; ERRORS=$((ERRORS + 1)); }
dbg()  { [ "$VERBOSE" -eq 1 ] && printf '[dbg] %s\n' "$*" >&2 || true; }

have() { command -v "$1" >/dev/null 2>&1; }
usage() { sed -n '3,50p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

# ------------------------------------------------------------ arguments ------
while [ $# -gt 0 ]; do
  case "$1" in
    -n|--dry-run)  DRY_RUN=1 ;;
    --dest)        MC_MIRROR_DEST="${2:?--dest needs a path or alias:bucket}"; shift ;;
    --buckets|-b)  MC_BUCKETS="${2:?--buckets needs a list}"; shift ;;
    --alias|-a)    MC_ALIAS="${2:?--alias needs a name}"; shift ;;
    --mode)        MC_MODE="${2:?--mode needs auto|container|native}"; shift ;;
    --endpoint)    MC_ENDPOINT="${2:?--endpoint needs a URL}"; shift ;;
    --check)       CHECK_ONLY=1 ;;
    --remove)      REMOVE=1 ;;
    --rewind)      REWIND="${2:?--rewind needs a duration or timestamp}"; shift ;;
    --yes|-y)      ASSUME_YES=1 ;;
    --extra)       MC_EXTRA_FLAGS="${2:?--extra needs flags}"; shift ;;
    -v|--verbose)  VERBOSE=1 ;;
    -h|--help)     usage; exit 0 ;;
    *) err "Unknown argument: $1 (try --help)"; exit 2 ;;
  esac
  shift
done

case "$MC_MODE" in auto|container|native) ;; *) err "--mode must be auto|container|native"; exit 2 ;; esac

# Normalise the bucket list into one-per-line-safe space separated words.
MC_BUCKETS_NORM="$(printf '%s' "$MC_BUCKETS" | tr ',' ' ')"

# --------------------------------------------------------- mc resolution -----
# Returns 0 on success and fills MC_PREFIX (array) with the invocable command.
MC_PREFIX=()
resolve_mc() {
  case "$MC_MODE" in
    container)
      have docker || { err "docker not on PATH — cannot use --mode container"; return 1; }
      docker inspect --format '{{.Name}}' "$MC_CLIENT_CONTAINER" >/dev/null 2>&1 \
        || { err "container '$MC_CLIENT_CONTAINER' not found/running"; return 1; }
      MC_PREFIX=(docker exec -i "$MC_CLIENT_CONTAINER" mc)
      ;;
    native)
      have mc || { err "mc not on PATH — cannot use --mode native"; return 1; }
      MC_PREFIX=(mc)
      ;;
    auto)
      # Container first: the compose minio-client service already owns a
      # configured alias, so no credentials have to touch this host at all.
      if have docker && docker inspect --format '{{.Name}}' "$MC_CLIENT_CONTAINER" >/dev/null 2>&1; then
        MC_MODE=container
        MC_PREFIX=(docker exec -i "$MC_CLIENT_CONTAINER" mc)
      elif have mc; then
        MC_MODE=native
        MC_PREFIX=(mc)
      else
        err "no usable mc: neither container '$MC_CLIENT_CONTAINER' nor a host 'mc'"
        err "either 'docker compose up -d minio-client' or install mc and retry"
        return 1
      fi
      ;;
  esac
  info "mc method: ${MC_MODE} (${MC_PREFIX[*]})"
}

# Run mc with our prefix; never puts credentials on argv of the OUTER shell.
mc_run() { "${MC_PREFIX[@]}" "$@"; }

# Native mode needs an alias on THIS host. Configure it once, from the env
# (credentials come from the environment / .env, never from argv of a logger).
ensure_native_alias() {
  [ "$MC_MODE" = native ] || return 0
  local aliases
  aliases="$(mc_run alias ls 2>/dev/null | awk '{print $1}' || true)"
  case "\n${aliases}\n" in
    *"\n${MC_ALIAS}\n"*)
      dbg "alias '$MC_ALIAS' already configured"
      return 0 ;;
  esac
  if [ -z "$MINIO_ROOT_USER" ] || [ -z "$MINIO_ROOT_PASSWORD" ]; then
    err "alias '$MC_ALIAS' is not configured and MINIO_ROOT_USER/MINIO_ROOT_PASSWORD are unset"
    err "configure it yourself ('mc alias set $MC_ALIAS $MC_ENDPOINT <user> <pass>') or export the creds"
    return 1
  fi
  dbg "creating alias '$MC_ALIAS' -> $MC_ENDPOINT"
  mc_run alias set "$MC_ALIAS" "$MC_ENDPOINT" "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD" >/dev/null \
    || { err "mc alias set failed against $MC_ENDPOINT"; return 1; }
}

# Two-layer `--dry-run` capability check: help text first (cheap, no I/O),
# then tolerate a build that advertises it but rejects it at runtime.
DRYRUN_SUPPORTED=1
probe_dry_run_support() {
  local help_text
  help_text="$(mc_run mirror --help 2>&1 || true)"
  case "$help_text" in
    *--dry-run*) DRYRUN_SUPPORTED=1 ;;
    *)
      DRYRUN_SUPPORTED=0
      warn "this mc build does not advertise 'mirror --dry-run' — falling back to a REPORT-ONLY pass"
      ;;
  esac
}

confirm_destructive() {
  [ "$ASSUME_YES" -eq 1 ] && return 0
  [ -t 0 ] || { err "--remove on a non-interactive shell requires --yes"; return 1; }
  printf 'About to DELETE destination objects absent from source. Type YES to continue: '
  read -r reply
  [ "$reply" = "YES" ] || { err "confirmation declined — nothing changed"; return 1; }
}

guard_self_mirror() {
  # Mirroring a bucket onto itself (typo in --dest) either no-ops or, with
  # --remove, churns. Refuse the obviously-identical case.
  case "$MC_MIRROR_DEST" in
    "${MC_ALIAS}:"*|"${MC_ALIAS}/"*)
      err "--dest '${MC_MIRROR_DEST}' points back at the source alias '${MC_ALIAS}'"
      return 1 ;;
  esac
}

# --------------------------------------------------------------- actions -----
do_check() {
  info "--- mc compatibility probe (record the output in the DR drill log) ---"
  local ver
  ver="$(mc_run --version 2>&1 | head -3 | tr '\n' '; ' || true)"
  info "mc build: ${ver:-unknown}"
  if mc_run alias ls >/dev/null 2>&1; then
    ok "alias listing works"
    mc_run alias ls 2>/dev/null | sed 's/^/    /' || true
  else
    err "cannot list aliases (broken mc install or unwritable config dir)"
  fi
  if mc_run ls "${MC_ALIAS}" >/dev/null 2>&1; then
    ok "authenticated against alias '${MC_ALIAS}'"
    mc_run ls "${MC_ALIAS}" 2>/dev/null | sed 's/^/    /' || true
  else
    err "authentication/listing against '${MC_ALIAS}' failed (bad creds, wrong endpoint, or server down)"
  fi
  local b
  for b in $MC_BUCKETS_NORM; do
    if mc_run stat "${MC_ALIAS}/${b}" >/dev/null 2>&1; then
      ok "bucket present: ${b}"
      local vi
      vi="$(mc_run version info "${MC_ALIAS}/${b}" 2>&1 | tr '\n' ';' || true)"
      info "    versioning[${b}]: ${vi:-unknown}"
    else
      err "bucket missing or inaccessible: ${b}"
    fi
  done
  probe_dry_run_support
  if [ "$DRYRUN_SUPPORTED" -eq 1 ]; then
    ok "'mc mirror --dry-run' is advertised by this build"
  else
    warn "'mc mirror --dry-run' NOT available — dry runs degrade to reporting"
  fi
  info "NOTE: pgsty/silo is a MinIO-API fork; the SERVER speaks S3, this probe"
  info "covers the CLIENT. Re-run --check after any image bump."
}

mirror_bucket() {
  local bucket="$1" src="${MC_ALIAS}/$1" dst rc started ended secs
  dst="${MC_MIRROR_DEST%/}/$bucket"
  local flags=()
  [ "$DRY_RUN" -eq 1 ] && [ "$DRYRUN_SUPPORTED" -eq 1 ] && flags+=("--dry-run")
  [ "$REMOVE" -eq 1 ] && flags+=("--remove")
  [ -n "$REWIND" ] && flags+=("--rewind" "$REWIND")
  if [ -n "$MC_EXTRA_FLAGS" ]; then
    # Deliberately word-split: operators pass several flags in one string.
    local f
    for f in $MC_EXTRA_FLAGS; do flags+=("$f"); done
  fi

  info "Mirroring ${src} -> ${dst} $( [ "$DRY_RUN" -eq 1 ] && echo '(DRY-RUN)' )"
  dbg "cmd: ${MC_PREFIX[*]} mirror ${flags[*]-} ${src} ${dst}"

  if [ "$DRY_RUN" -eq 1 ] && [ "$DRYRUN_SUPPORTED" -eq 0 ]; then
    # Report-only fallback: show what EXISTS, change nothing.
    warn "report-only fallback for ${bucket} (no mutation possible either way)"
    mc_run ls --recursive "${src}" 2>/dev/null | tail -20 | sed 's/^/    /' || warn "could not list ${src}"
    return 0
  fi

  started="$(date +%s)"
  rc=0
  mc_run mirror "${flags[@]}" "$src" "$dst" || rc=$?
  ended="$(date +%s)"
  secs=$((ended - started))

  if [ "$rc" -eq 0 ]; then
    ok "${bucket}: mirrored in ${secs}s"
  else
    err "${bucket}: mc mirror exited ${rc} after ${secs}s"
  fi
  return "$rc"
}

# ------------------------------------------------------------------- main ----
info "=============================================================="
info "  IaCGenie MinIO mirror — ${TOOL_VERSION} ($(date '+%Y-%m-%d %H:%M:%S'))"
info "=============================================================="
info "Alias: ${MC_ALIAS}   Buckets: ${MC_BUCKETS_NORM}   Endpoint: ${MC_ENDPOINT}"

resolve_mc || exit 1
ensure_native_alias || exit 1
probe_dry_run_support

FAILED_BUCKETS=0
if [ "$CHECK_ONLY" -eq 1 ]; then
  do_check
  info "--------------------------------------------------------------"
  if [ "$ERRORS" -eq 0 ]; then ok "STATUS: CHECK OK"; exit 0; else err "STATUS: ${ERRORS} PROBLEM(S)"; exit 1; fi
fi

if [ -z "$MC_MIRROR_DEST" ]; then
  err "--dest is required (e.g. /srv/iacgenie-backups/minio or dr:minio-iacgenie)"
  err "Nothing is guessed here: a backup with an implicit destination is a rumor."
  exit 2
fi
guard_self_mirror || exit 1

if [ "$REMOVE" -eq 1 ]; then
  warn "--remove propagates DELETIONS to the destination"
  confirm_destructive || exit 1
fi
if [ "$DRY_RUN" -eq 1 ]; then
  info "[dry-run] no object will be created, overwritten or deleted"
fi

for bucket in $MC_BUCKETS_NORM; do
  mirror_bucket "$bucket" || FAILED_BUCKETS=$((FAILED_BUCKETS + 1))
done

info "--------------------------------------------------------------"
info "Buckets attempted: $(printf '%s' "$MC_BUCKETS_NORM" | wc -w | tr -d ' ')   Failed: ${FAILED_BUCKETS}"
if [ "$FAILED_BUCKETS" -eq 0 ] && [ "$ERRORS" -eq 0 ]; then
  ok "STATUS: MIRROR OK"
  exit 0
else
  err "STATUS: FAILURES PRESENT (${FAILED_BUCKETS} bucket(s), ${ERRORS} error(s))"
  exit 1
fi
