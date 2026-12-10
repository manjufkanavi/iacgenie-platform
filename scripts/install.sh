#!/usr/bin/env bash
# =============================================================================
# scripts/install.sh — repo-side wrapper around the bundle installer (F9.2)
#
# The SHIPPING installer lives in the release bundle as install.sh (rendered
# from scripts/bundle/assets/install.sh.in by scripts/bundle/build-bundle.sh).
# This wrapper exists so a developer can TRIAL that installer straight from a
# checkout, without cutting a release first.
#
# Installer resolution order:
#   1. --bundle PATH      a bundle directory (contains install.sh) or tarball
#   2. $IACGENIE_BUNDLE   same, via environment
#   3. dist/              newest extracted iacgenie-bundle-* directory
#   4. fallback           a SYNTHESISED dev-trial bundle built in a temp dir
#                         from repo sources (compose file + env template +
#                         rendered bundle.sh/install.sh). It carries NO images,
#                         so use it for --preflight-only / --dry-run trials or
#                         pair it with a real bundle for load/up/smoke.
#
# Usage:
#   scripts/install.sh [--bundle PATH] [--compose FILE] [installer options…]
#
#   --bundle PATH    bundle dir or .tar.gz to install from
#   --compose FILE   compose file for the synthesised trial bundle (repeatable;
#                    default infra/docker-compose/docker-compose.base.yml)
#   --keep           keep the temp trial bundle after the run
#   -h, --help       this help
#
# Everything else is forwarded VERBATIM to the installer, e.g.:
#   scripts/install.sh --preflight-only
#   scripts/install.sh --dry-run --data-dir /srv/iacgenie/data -y
#
# Scope guard: the installer performs FRESH installs only. Hosts already under
# Ansible management stay on Ansible (SSOT) — never trial this against them.
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
ASSETS="$REPO_ROOT/scripts/bundle/assets"
INSTALL_TMPL="$ASSETS/install.sh.in"
BUNDLE_TMPL="$ASSETS/bundle.sh.in"
DEFAULT_COMPOSE="$REPO_ROOT/infra/docker-compose/docker-compose.base.yml"
DEV_ENV_TEMPLATE="$REPO_ROOT/infra/docker-compose/environments/dev/.env.example"
ALT_ENV_TEMPLATE="$REPO_ROOT/platform/env.example"

err()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
info() { printf '==> %s\n' "$*"; }

usage() { sed -n '2,32p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

# --------------------------------------------------------------- arguments ---
BUNDLE_ARG="" KEEP=0
COMPOSE_FILES=()
INSTALLER_ARGS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --bundle)  BUNDLE_ARG="${2:-}"; [[ -n "$BUNDLE_ARG" ]] || err "--bundle needs a path"; shift 2 ;;
    --compose) COMPOSE_FILES+=("${2:-}"); [[ -n "${2:-}" ]] || err "--compose needs a path"; shift 2 ;;
    --keep)    KEEP=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *)         INSTALLER_ARGS+=("$1"); shift ;;
  esac
done

[[ -f "$INSTALL_TMPL" ]] || err "installer template missing: $INSTALL_TMPL"
[[ -f "$BUNDLE_TMPL"   ]] || err "bundle template missing: $BUNDLE_TMPL"

git_desc() { git -C "$REPO_ROOT" describe --tags --always --dirty 2>/dev/null || echo "0.0.0-dev"; }
git_sha()  { git -C "$REPO_ROOT" rev-parse --short HEAD 2>/dev/null || echo "unknown"; }
uname_os() { printf '%s' "$(uname -s | tr '[:upper:]' '[:lower:]')"; }
uname_arch() {
  case "$(uname -m)" in
    x86_64) printf 'amd64' ;;
    arm64|aarch64) printf 'arm64' ;;
    *) uname -m ;;
  esac
}

render_template() { # render_template <template> <destination>
  local tmpl="$1" dest="$2"
  sed -e "s|@@VERSION@@|$(git_desc)|g" \
      -e "s|@@COMMIT@@|$(git_sha)|g" \
      -e "s|@@OS@@|$(uname_os)|g" \
      -e "s|@@ARCH@@|$(uname_arch)|g" \
      -e "s|@@BUILT_AT@@|$(date -u +%Y-%m-%dT%H:%M:%SZ)|g" \
      -e "s|@@SIGNER_FINGERPRINT@@|dev-trial-no-signature|g" \
      "$tmpl" > "$dest"
  chmod +x "$dest"
}

# ------------------------------------------------------------- temp scratch --
TRIAL_DIR=""
TRIAL_INSTALLER=""
# Invoked exclusively through the EXIT trap below.
# shellcheck disable=SC2329
cleanup() {
  local rc=$?
  if [[ -n "$TRIAL_DIR" && -d "$TRIAL_DIR" ]]; then
    if (( rc == 0 )) || (( KEEP )); then rm -rf "$TRIAL_DIR"; fi
  fi
  return "$rc"
}
trap cleanup EXIT

synthesize_trial_bundle() {
  TRIAL_DIR="$(mktemp -d "${TMPDIR:-/tmp}/iacgenie-install-trial.XXXXXX")"
  mkdir -p "$TRIAL_DIR/compose"

  local f
  if (( ${#COMPOSE_FILES[@]} == 0 )); then
    [[ -f "$DEFAULT_COMPOSE" ]] || err "default compose file missing: $DEFAULT_COMPOSE"
    COMPOSE_FILES=("$DEFAULT_COMPOSE")
  fi
  for f in "${COMPOSE_FILES[@]}"; do
    [[ -f "$f" ]] || err "compose file not found: $f"
    cp "$f" "$TRIAL_DIR/compose/$(basename "$f")"
  done

  if [[ -f "$DEV_ENV_TEMPLATE" ]]; then
    cp "$DEV_ENV_TEMPLATE" "$TRIAL_DIR/env.example"
  elif [[ -f "$ALT_ENV_TEMPLATE" ]]; then
    cp "$ALT_ENV_TEMPLATE" "$TRIAL_DIR/env.example"
  else
    err "no env template found (looked for $(basename "$DEV_ENV_TEMPLATE") and $(basename "$ALT_ENV_TEMPLATE"))"
  fi

  : > "$TRIAL_DIR/images.list"
  render_template "$BUNDLE_TMPL"   "$TRIAL_DIR/bundle.sh"
  render_template "$INSTALL_TMPL"  "$TRIAL_DIR/install.sh"
  cat > "$TRIAL_DIR/manifest.json" <<JSON
{
  "schema": 1,
  "name": "iacgenie-dev-trial",
  "version": "$(git_desc)",
  "commit": "$(git_sha)",
  "built_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "os": "$(uname_os)",
  "arch": "$(uname_arch)",
  "installer": "install.sh",
  "images": [],
  "signature": { "algorithm": "none", "note": "dev trial bundle — unsigned" }
}
JSON

  info "synthesised dev-trial bundle: $TRIAL_DIR"
  warn "this trial bundle carries NO container images — '--skip-load' is implied and"
  warn "smoke tests will fail until you point it at a real bundle (--bundle PATH)."
  TRIAL_INSTALLER="$TRIAL_DIR/install.sh"
}

unpack_tarball() { # unpack_tarball <file.tar.gz> -> sets TRIAL_INSTALLER
  local tb="$1" dir rc=0
  command -v tar >/dev/null 2>&1 || err "tar is required to unpack $tb"
  if [[ -f "$tb.sha256" ]]; then
    if command -v sha256sum >/dev/null 2>&1; then
      ( cd "$(dirname "$tb")" && sha256sum -c "$(basename "$tb").sha256" ) >/dev/null 2>&1 \
        || { warn "sidecar checksum FAILED for $tb — refusing to unpack"; return 1; }
    fi
  else
    warn "no $tb.sha256 sidecar — skipping the tarball checksum check"
  fi
  dir="$(mktemp -d "${TMPDIR:-/tmp}/iacgenie-bundle-extract.XXXXXX")"
  TRIAL_DIR="$dir"
  tar -xzf "$tb" -C "$dir" || { err "failed to unpack $tb"; }
  [[ -f "$dir/install.sh" ]] || err "$tb does not contain install.sh (older bundle?)"
  TRIAL_INSTALLER="$dir/install.sh"
}

# ------------------------------------------------------------- resolution ----
INSTALLER=""
SOURCE=""

if [[ -n "$BUNDLE_ARG" ]]; then
  SOURCE="--bundle $BUNDLE_ARG"
  if [[ -d "$BUNDLE_ARG" ]]; then
    [[ -f "$BUNDLE_ARG/install.sh" ]] || err "no install.sh inside bundle dir: $BUNDLE_ARG"
    INSTALLER="$BUNDLE_ARG/install.sh"
  elif [[ -f "$BUNDLE_ARG" ]]; then
    unpack_tarball "$BUNDLE_ARG"
    INSTALLER="$TRIAL_INSTALLER"
  else
    err "--bundle path does not exist: $BUNDLE_ARG"
  fi
elif [[ -n "${IACGENIE_BUNDLE:-}" ]]; then
  # shellcheck disable=SC2016  # literal label, not an expansion
  SOURCE='$IACGENIE_BUNDLE'
  if [[ -d "$IACGENIE_BUNDLE" ]]; then
    [[ -f "$IACGENIE_BUNDLE/install.sh" ]] || err "no install.sh inside \$IACGENIE_BUNDLE: $IACGENIE_BUNDLE"
    INSTALLER="$IACGENIE_BUNDLE/install.sh"
  else
    err "IACGENIE_BUNDLE is not a bundle directory: $IACGENIE_BUNDLE"
  fi
else
  # Newest extracted bundle under dist/, if the operator already unpacked one.
  local_candidate=""
  if [[ -d "$REPO_ROOT/dist" ]]; then
    local_candidate="$(
      find "$REPO_ROOT/dist" -maxdepth 1 -type d -name 'iacgenie-bundle-*' 2>/dev/null | while read -r d; do
        stat -f '%m %N' "$d" 2>/dev/null || stat -c '%Y %n' "$d" 2>/dev/null
      done | sort -rn | head -1 | cut -d' ' -f2-
    )"
  fi
  if [[ -n "$local_candidate" && -f "$local_candidate/install.sh" ]]; then
    SOURCE="dist/ ($local_candidate)"
    INSTALLER="$local_candidate/install.sh"
  else
    SOURCE="synthesised dev-trial bundle"
    synthesize_trial_bundle
    INSTALLER="$TRIAL_INSTALLER"
  fi
fi

[[ -f "$INSTALLER" ]] || err "installer not found: $INSTALLER"

info "installer source : $SOURCE"
info "forwarding args  : ${INSTALLER_ARGS[*]:-<none>}"
printf '\n'

rc=0
bash "$INSTALLER" "${INSTALLER_ARGS[@]+"${INSTALLER_ARGS[@]}"}" || rc=$?
exit "$rc"
