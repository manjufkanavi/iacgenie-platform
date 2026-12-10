#!/usr/bin/env bash
# =============================================================================
# IaCGenie self-hosted LLM weight fetcher — EVOLUTION-PLAN card F9.9
# =============================================================================
# Pulls the weight files a self-hosted model server (vLLM, llama.cpp-style
# servers, anything that takes a local path) needs, VERIFIES every byte against
# checksums/models.sha256, and parks them in an offline cache directory.
# Companion document: platform/docs/LLM-HOSTING.md.
#
# WE ARE NOT A WEIGHT MIRROR. This script DOWNLOADS FROM UPSTREAM HUBS and
# never ships, vendors or re-hosts model weights — the same BYO-licence stance
# as the Chef/Puppet runner images (infra/runner-images/README.md: libraries
# yes, licensed binaries no). A checksum proves WHICH bytes arrived; the licence
# attached to the checkpoint stays the publisher's business.
#
# Usage:
#   scripts/download_models.sh --all                          fetch every pinned entry
#   scripts/download_models.sh --repo <org/name> --file <f>   one hub file
#   scripts/download_models.sh --url <https-url> --file <f>   any hub/mirror URL
#   scripts/download_models.sh --verify-only                  air-gap: check cache, no network
#   scripts/download_models.sh --list                         show entries + cache state
#   scripts/download_models.sh --repo <org/name> --file <f> --record --yes
#                                                             curate a new digest
#
# Options:
#   --all              Act on EVERY entry recorded in the checksum file.
#   --repo REPO        Hub repository, e.g. Qwen/Qwen2.5-Coder-32B-Instruct-GGUF.
#                      Resolved as <hub-base>/<repo>/resolve/<rev>/<file>.
#   --file NAME        Weight filename. Repeatable (comma-separated values also
#                      accepted). Implied by --url when the URL ends in a name.
#   --url URL          Absolute artifact URL (intranet mirrors included).
#   --rev REF          Hub revision for --repo (default: main). Pin a commit sha
#                      for reproducible estates — a moving branch can change
#                      underneath a previously verified digest.
#   --hub-base URL     Base URL of the hub (default: https://huggingface.co).
#   --allow-http       Permit http for --hub-base/--url (TLS terminated by your
#                      intranet proxy). Prints a warning; off by default.
#   --verify-only      Verify what is already cached; opens NO socket. Exits 1
#                      when anything is missing or mismatched.
#   --list             Print the manifest and the cache state of each entry.
#   --record           Curate mode: measure the download and APPEND its digest
#                      (+ #src/#size annotations) to the checksum file. Needs
#                      --yes, or an interactive terminal.
#   --yes              Non-interactive acceptance for --record.
#   --dest DIR         Cache directory (default: $IACGENIE_DATA_DIR/models when
#                      that is set, otherwise ~/.iacgenie/models).
#   --checksums FILE   Manifest to read/write (default: checksums/models.sha256).
#   --force            Re-download even when a verified copy is already cached.
#   -h, --help         Show this help.
#
# BEHAVIOUR WORTH KNOWING
#   * Fail-closed: an entry with no recorded digest is refused BEFORE any bytes
#     move — bandwidth is not a substitute for integrity. A mismatch parks the
#     suspect bytes as "<name>.mismatch" instead of deleting gigabytes on your
#     behalf.
#   * Interrupted transfers RESUME: bytes land in "<dest>/.<name>.part" and curl
#     continues from that offset; the file is renamed into place only after its
#     digest verifies.
#   * Ollama is NOT covered by this manifest — `ollama pull` owns its own
#     content-addressed store and registry digests (LLM-HOSTING.md §4).
#   * No credentials: a token on a command line is public to the host, so this
#     script never carries one. Gated or private checkpoints are fetched with
#     YOUR authenticated tooling straight into the cache dir, then pinned
#     (--record) and proved (--verify-only).
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

CHECKSUMS_FILE="$REPO_ROOT/checksums/models.sha256"
HUB_BASE="https://huggingface.co"
REV="main"
DEST_DIR=""
ALLOW_HTTP=0

ACTION=""            # all | verify | list | (adhoc when empty)
RECORD=0 ASSUME_YES=0 FORCE=0
REPO="" SRC_URL=""
FILES=()

err()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
info() { printf '==> %s\n' "$*"; }

show_help() { awk 'NR==1 {next} /^set -euo pipefail/ {exit} {sub(/^# ?/, ""); print}' "${BASH_SOURCE[0]}"; }

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | awk '{print $1}'
  elif command -v shasum  >/dev/null 2>&1; then shasum -a 256 "$1" | awk '{print $1}'
  else err "need sha256sum or shasum to verify weights"; fi
}

# --------------------------------------------------------------- manifest -----
# Parallel indexed arrays: macOS still ships bash 3.2, which has no associative
# arrays, and every loop below is C-style because `seq 0 -1` happily emits
# "0\n-1" for an empty manifest.
ENTRY_NAMES=(); ENTRY_DIGESTS=(); ENTRY_SRCS=(); ENTRY_SIZES=()

valid_digest() { # 64 lowercase hex characters
  [[ ${#1} -eq 64 ]] || return 1
  case "$1" in *[!0-9a-f]*) return 1 ;; esac
  return 0
}

load_manifest() {
  [[ -f "$CHECKSUMS_FILE" ]] || err "manifest not found: $CHECKSUMS_FILE"
  local line digest name src="" size="" lineno=0
  while IFS= read -r line || [[ -n "$line" ]]; do
    lineno=$((lineno + 1))
    case "$line" in
      \#src\ *)  src="${line#\#src }" ;;
      \#size\ *) size="${line#\#size }" ;;
      \#*|"")    ;;
      *)
        digest="${line:0:64}"
        valid_digest "$digest" || err "$CHECKSUMS_FILE:$lineno is not a sha256sum-format line: '${line}'"
        [[ "${line:64:2}" = "  " ]] || err "$CHECKSUMS_FILE:$lineno needs TWO spaces between digest and filename"
        name="${line:66}"
        [[ -n "$name" ]] || err "$CHECKSUMS_FILE:$lineno carries a digest but no filename"
        ENTRY_NAMES+=("$name"); ENTRY_DIGESTS+=("$digest")
        ENTRY_SRCS+=("$src");   ENTRY_SIZES+=("$size")
        src=""; size=""
        ;;
    esac
  done < "$CHECKSUMS_FILE"
}

manifest_index() { # <filename> -> manifest row index; fails when unpinned
  local want="$1" i n="${#ENTRY_NAMES[@]}"
  for (( i = 0; i < n; i++ )); do
    if [[ "${ENTRY_NAMES[$i]}" = "$want" ]]; then printf '%s' "$i"; return 0; fi
  done
  return 1
}

# ------------------------------------------------------------ destination -----
default_dest() {
  if [[ -n "${IACGENIE_DATA_DIR:-}" ]]; then printf '%s/models\n' "${IACGENIE_DATA_DIR%/}"
  else printf '%s/.iacgenie/models\n' "${HOME:-$PWD}"; fi
}

preflight_space() { # <dir> <declared-bytes-or-empty> <label>
  local avail want_kb
  [[ -n "$2" ]] || return 0
  case "$2" in (*[!0-9]*|"") warn "$3 declares a non-numeric #size ('$2') — skipping the disk pre-flight"; return 0 ;; esac
  want_kb=$(( $2 / 1024 ))
  avail="$(df -pk "$1" 2>/dev/null | awk 'NR==2 {print $4}')"
  [[ -n "$avail" ]] || return 0
  if [[ "$avail" -lt "$want_kb" ]]; then
    warn "only $(( avail / 1024 )) MiB free in $1 but $3 declares $(( want_kb / 1024 )) MiB — a stalled transfer resumes, an exhausted volume does not"
  fi
}

# ---------------------------------------------------------------- fetching ----
curl_args() { # <outfile>; one argv element per line
  local out="$1"
  printf '%s\n' "--fail" "--silent" "--show-error" "--location" "--tlsv1.2"
  if [[ $ALLOW_HTTP -eq 1 ]]; then
    printf '%s\n' "--proto" "=https,http" "--proto-redir" "=https,http"
  else
    printf '%s\n' "--proto" "=https" "--proto-redir" "=https"
  fi
  printf '%s\n' "--retry" "5" "--retry-delay" "2" "--retry-connrefused"
  printf '%s\n' "--continue-at" "-" "--output" "$out"
  # Deliberately NO credential handling: a bearer token on a command line is
  # readable by every user on the host via ps. Gated/private checkpoints are
  # fetched with YOUR authenticated tooling into the cache dir, then pinned and
  # verified here (--record / --verify-only). See LLM-HOSTING.md §6.
}

confirm_write() { # <question>
  if [[ $ASSUME_YES -eq 1 ]]; then return 0; fi
  [[ -t 0 ]] || err "refusing to amend the manifest without --yes on a non-interactive shell"
  local reply
  printf '%s [y/N] ' "$1"
  read -r reply || reply=""
  case "$reply" in y|Y|yes|YES) return 0 ;; esac
  return 1
}

append_to_manifest() { # <name> <digest> <src> <bytes>
  local tmp="$CHECKSUMS_FILE.new"
  {
    cat "$CHECKSUMS_FILE"
    printf '\n# recorded by scripts/download_models.sh on %s\n' "$(date -u +%FT%TZ)"
    printf '#size %s\n' "$4"
    printf '#src %s\n' "$3"
    printf '%s  %s\n' "$2" "$1"
  } > "$tmp"
  mv "$tmp" "$CHECKSUMS_FILE"
  info "appended a digest for '$1' to ${CHECKSUMS_FILE#"$REPO_ROOT"/} — review it, then commit"
}

fetch_entry() { # <name> <src> <digest> <size>
  local name="$1" src="$2" digest="$3" size="$4"
  local target="$DEST_DIR/$name" part="$DEST_DIR/.$name.part" actual rc bytes

  mkdir -p "$DEST_DIR" || err "cannot create cache directory $DEST_DIR"
  preflight_space "$DEST_DIR" "$size" "'$name'"

  if [[ $FORCE -eq 0 && -f "$target" ]]; then
    actual="$(sha256_of "$target")"
    if [[ -n "$digest" && "$actual" = "$digest" ]]; then
      info "cached and verified: $name"
      return 0
    fi
    warn "the cached copy of $name did not verify — re-fetching"
  fi

  [[ -n "$src" ]] || err "no source URL for '$name' — add a '#src' annotation or pass --url"
  if [[ -z "$digest" && $RECORD -eq 0 ]]; then
    err "no SHA256 recorded for '$name' in ${CHECKSUMS_FILE#"$REPO_ROOT"/} — refusing to fetch unverifiable bytes. Curate it deliberately with '--record --yes', or paste the publisher's digest into the manifest by hand."
  fi

  local -a curl_cmd=()
  while IFS= read -r arg; do curl_cmd+=("$arg"); done < <(curl_args "$part")
  info "fetching $name"
  rc=0
  curl "${curl_cmd[@]}" "$src" || rc=$?
  if [[ $rc -ne 0 ]]; then
    warn "transfer stopped (curl exit $rc) — the partial file stays at $part and the next run resumes it"
    return "$rc"
  fi

  actual="$(sha256_of "$part")"
  bytes="$(wc -c < "$part" | tr -d '[:space:]')"

  if [[ -z "$digest" ]]; then
    info "measured $name: $bytes bytes, sha256 $actual"
    if confirm_write "Record this digest for '$name'?"; then
      append_to_manifest "$name" "$actual" "$src" "$bytes"
      mv "$part" "$target"
    else
      info "left the download staged at $part (manifest unchanged)"
    fi
    return 0
  fi

  if [[ "$actual" != "$digest" ]]; then
    mv "$part" "$target.mismatch"
    err "SHA256 MISMATCH for $name — expected $digest, measured $actual. Suspect bytes parked at $target.mismatch; delete them once you understand what happened."
  fi

  mv "$part" "$target"
  info "verified $name ($bytes bytes) -> $target"
}

report_entry() { # <name> <digest> -> one status line; 0 only when verified
  local name="$1" digest="$2"
  local target="$DEST_DIR/$name"
  local actual
  if [[ ! -f "$target" ]]; then
    printf 'MISSING   %-52s %s\n' "$name" "$target"
    return 1
  fi
  actual="$(sha256_of "$target")"
  if [[ -z "$digest" ]]; then
    printf 'UNPINNED  %-52s sha256 %s\n' "$name" "$actual"
    return 1
  elif [[ "$actual" = "$digest" ]]; then
    printf 'OK        %-52s sha256 %s\n' "$name" "$actual"
    return 0
  fi
  printf 'MISMATCH  %-52s expected %s, measured %s\n' "$name" "$digest" "$actual"
  return 1
}

# -------------------------------------------------------------- arguments -----
while [[ $# -gt 0 ]]; do
  case "$1" in
    --all)         ACTION="all"; shift ;;
    --verify-only) ACTION="verify"; shift ;;
    --list)        ACTION="list"; shift ;;
    --repo)        REPO="${2:?--repo needs a value}"; shift 2 ;;
    --url)         SRC_URL="${2:?--url needs a value}"; shift 2 ;;
    --file)
      raw="${2:?--file needs a value}"; shift 2
      old_ifs="$IFS"; IFS=','
      for piece in $raw; do
        [[ -n "$piece" ]] && FILES+=("$piece")
      done
      IFS="$old_ifs"
      ;;
    --rev)         REV="${2:?--rev needs a value}"; shift 2 ;;
    --hub-base)    HUB_BASE="${2:?--hub-base needs a value}"; shift 2 ;;
    --dest)        DEST_DIR="${2:?--dest needs a value}"; shift 2 ;;
    --checksums)   CHECKSUMS_FILE="${2:?--checksums needs a value}"; shift 2 ;;
    --allow-http)  ALLOW_HTTP=1; shift ;;
    --record)      RECORD=1; shift ;;
    --yes)         ASSUME_YES=1; shift ;;
    --force)       FORCE=1; shift ;;
    -h|--help)     show_help; exit 0 ;;
    *)             err "unknown argument: $1 (see --help)" ;;
  esac
done

if [[ -z "$ACTION" && -z "$REPO" && -z "$SRC_URL" ]]; then show_help; exit 1; fi
if [[ -n "$ACTION" && ( -n "$REPO" || -n "$SRC_URL" ) ]]; then
  err "--$ACTION selects from the manifest and takes no repository selection"
fi
if [[ $ASSUME_YES -eq 1 && $RECORD -eq 0 ]]; then warn "--yes only matters together with --record"; fi

command -v curl >/dev/null 2>&1 || err "curl is required"
if [[ $ALLOW_HTTP -eq 1 ]]; then warn "http permitted: weights travel in the clear towards $HUB_BASE"; fi

load_manifest

# ------------------------------------------- resolve the selection ------------
SEL_NAMES=(); SEL_SRCS=(); SEL_DIGESTS=(); SEL_SIZES=()
if [[ -n "$REPO" || -n "$SRC_URL" ]]; then
  if [[ -n "$REPO" && -n "$SRC_URL" ]]; then err "--repo and --url are alternatives; pick one"; fi
  if [[ ${#FILES[@]} -eq 0 ]]; then
    if [[ -n "$SRC_URL" ]]; then
      inferred="${SRC_URL##*/}"
      [[ -n "$inferred" ]] || err "cannot infer a filename from $SRC_URL — pass --file"
      FILES=("$inferred")
    else
      err "--repo needs at least one --file"
    fi
  fi
  for f in "${FILES[@]}"; do
    name="${f##*/}"
    if [[ -n "$REPO" ]]; then
      src="${HUB_BASE%/}/$REPO/resolve/$REV/$f"
    else
      src="$SRC_URL"
    fi
    if idx="$(manifest_index "$name")"; then
      digest_line="${ENTRY_DIGESTS[$idx]}"
      size_line="${ENTRY_SIZES[$idx]}"
      # A reviewed manifest URL outranks a synthesised one.
      if [[ -n "${ENTRY_SRCS[$idx]}" ]]; then src="${ENTRY_SRCS[$idx]}"; fi
    else
      digest_line=""; size_line=""
    fi
    SEL_NAMES+=("$name"); SEL_SRCS+=("$src")
    SEL_DIGESTS+=("$digest_line"); SEL_SIZES+=("$size_line")
  done
elif [[ "$ACTION" = "all" || "$ACTION" = "verify" ]]; then
  n="${#ENTRY_NAMES[@]}"
  if [[ "$n" -eq 0 ]]; then
    info "no entries recorded in ${CHECKSUMS_FILE#"$REPO_ROOT"/} yet — see its header for how to curate one"
    exit 0
  fi
  for (( i = 0; i < n; i++ )); do
    SEL_NAMES+=("${ENTRY_NAMES[$i]}"); SEL_SRCS+=("${ENTRY_SRCS[$i]}")
    SEL_DIGESTS+=("${ENTRY_DIGESTS[$i]}"); SEL_SIZES+=("${ENTRY_SIZES[$i]}")
  done
fi

DEST_DIR="${DEST_DIR:-$(default_dest)}"
[[ -n "$DEST_DIR" ]] || err "no cache directory — pass --dest, or set HOME / IACGENIE_DATA_DIR"

# ---------------------------------------------------------------- actions -----
case "$ACTION" in
  list)
    if [[ "${#ENTRY_NAMES[@]}" -eq 0 ]]; then
      info "the manifest carries no entries yet (${CHECKSUMS_FILE#"$REPO_ROOT"/})"
      exit 0
    fi
    printf '%-10s %-52s %s\n' "STATE" "FILE" "LOCATION / DIGEST"
    bad=0; n="${#ENTRY_NAMES[@]}"
    for (( i = 0; i < n; i++ )); do
      report_entry "${ENTRY_NAMES[$i]}" "${ENTRY_DIGESTS[$i]}" || bad=$((bad + 1))
    done
    if [[ $bad -gt 0 ]]; then info "$bad of $n entr(y/ies) missing or unverified under $DEST_DIR"; fi
    ;;
  verify)
    bad=0; n="${#SEL_NAMES[@]}"
    for (( i = 0; i < n; i++ )); do
      report_entry "${SEL_NAMES[$i]}" "${SEL_DIGESTS[$i]}" || bad=$((bad + 1))
    done
    if [[ $bad -gt 0 ]]; then err "$bad of $n entr(y/ies) are not verified-present under $DEST_DIR"; fi
    info "all $n entr(y/ies) verified under $DEST_DIR"
    ;;
  *)
    if [[ "${#SEL_NAMES[@]}" -eq 0 ]]; then err "nothing selected"; fi
    failed=0; n="${#SEL_NAMES[@]}"
    for (( i = 0; i < n; i++ )); do
      fetch_entry "${SEL_NAMES[$i]}" "${SEL_SRCS[$i]}" "${SEL_DIGESTS[$i]}" "${SEL_SIZES[$i]}" || failed=$((failed + 1))
    done
    if [[ $failed -gt 0 ]]; then
      err "$failed of $n entr(y/ies) undelivered — partial transfers resume on the next run"
    fi
    info "cache ready under $DEST_DIR — point model_configs.base_url at your serving endpoint (platform/docs/LLM-HOSTING.md §5)"
    ;;
esac
