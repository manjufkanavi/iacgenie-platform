#!/usr/bin/env bash
# =============================================================================
# IaCGenie offline bundle builder — F9.1 (EVOLUTION REF: F9 design 1)
#
# Builds a self-contained, air-gap-installable release bundle:
#   compose/            compose file(s) used to run the stack
#   images/*.tar[.gz]   every stack image, docker-save(d)
#   sbom/*.spdx.json    syft SBOM per image (skipped w/ warning if no syft)
#   env.example         env template (repo platform/env.example + compose vars)
#   manifest.json       version, commit, image ids/digests, signer fingerprint
#   images.list         one image ref per line (consumed by bundle.sh)
#   SHA256SUMS          checksums of every payload file
#   SHA256SUMS.sig      ed25519 detached signature over SHA256SUMS
#   keys/signer-public.pem  verification key (private key NEVER shipped
#                           unless --generate-test-key, which is DEMO ONLY)
#   bundle.sh           verify → load [--registry retag/push] → up → smoke
#   install.sh          one-script installer: preflight → secrets → OpenBao
#                       init/unseal → migrator gate → bootstrap admin → smoke
#                       → license/wizard handoff (idempotent, re-runnable)
#   QUICKSTART.md       operator quick-start
#   helm/               (only with --helm) packaged chart + image-tags.yaml
#                       fragment GENERATED FROM manifest.json — the single
#                       source of image tags for the Kubernetes track
#
# Usage:
#   scripts/bundle/build-bundle.sh [options]
#
# Options:
#   --compose FILE        compose file to ship (default: repo's base compose;
#                         repeatable; additional files are merged by bundle.sh)
#   --version STR         bundle version (default: git describe --tags --always)
#   --commit STR          git commit (default: git rev-parse HEAD)
#   --arch amd64|arm64    target arch label (default: from uname -m)
#   --os NAME             target os label (default: linux)
#   --only REGEX          only include image refs matching REGEX (extended)
#   --exclude REGEX       drop image refs matching REGEX
#   --key PATH            ed25519 PRIVATE key (PEM) to sign with. Required
#                         unless --generate-test-key.
#   --generate-test-key   generate a throwaway keypair INTO the bundle
#                         (demo/test only — never ship this in production)
#   --no-compress         ship plain .tar images instead of .tar.gz
#   --skip-sbom           do not run syft even if installed
#   --no-pull             never docker pull; fail if an image is missing
#   --outdir DIR          output dir (default: <repo>/dist)
#   --helm                also package charts/iacgenie into the bundle (helm/
#                         <chart>.tgz + helm/image-tags.yaml derived from
#                         manifest.json + the chart README)
#   --keep-stage          keep the staging directory (prints its path)
#   --dry-run             print the plan (images, drivers, signing mode) and exit;
#                         needs no signing key (writes nothing)
#
# Requirements (builder host): docker, openssl >= 3.0 (ed25519), jq. Optional: syft.
# NOTE: docker save captures images for the BUILDER's architecture. For a
#       linux/amd64 bundle built on arm64 (or vice versa), pull the target-arch
#       images first (docker pull --platform linux/<arch> ...).
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
TEMPLATE="$SCRIPT_DIR/assets/bundle.sh.in"
INSTALL_TEMPLATE="$SCRIPT_DIR/assets/install.sh.in"
QUICKSTART="$SCRIPT_DIR/assets/QUICKSTART.md"
DEFAULT_COMPOSE="$REPO_ROOT/infra/docker-compose/docker-compose.base.yml"

# ---------------------------------------------------------------- defaults --
VERSION="" COMMIT="" ARCH="" OSTARGET="linux"
ONLY="" EXCLUDE="" KEY_PATH="" GEN_TEST_KEY=0
COMPRESS=1 SKIP_SBOM=0 NO_PULL=0 KEEP_STAGE=0 DRY_RUN=0 WITH_HELM=0
OUTDIR="$REPO_ROOT/dist"
COMPOSE_FILES=()
CHART_DIR="$REPO_ROOT/charts/iacgenie"

err()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
info() { printf '==> %s\n' "$*"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --compose)          COMPOSE_FILES+=("$2"); shift 2 ;;
    --version)          VERSION="$2"; shift 2 ;;
    --commit)           COMMIT="$2"; shift 2 ;;
    --arch)             ARCH="$2"; shift 2 ;;
    --os)               OSTARGET="$2"; shift 2 ;;
    --only)             ONLY="$2"; shift 2 ;;
    --exclude)          EXCLUDE="$2"; shift 2 ;;
    --key)              KEY_PATH="$2"; shift 2 ;;
    --generate-test-key) GEN_TEST_KEY=1; shift ;;
    --no-compress)      COMPRESS=0; shift ;;
    --skip-sbom)        SKIP_SBOM=1; shift ;;
    --no-pull)          NO_PULL=1; shift ;;
    --outdir)           OUTDIR="$2"; shift 2 ;;
    --helm)             WITH_HELM=1; shift ;;
    --keep-stage)       KEEP_STAGE=1; shift ;;
    --dry-run)          DRY_RUN=1; shift ;;
    -h|--help)          sed -n '2,55p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *)                  err "unknown argument: $1 (see --help)" ;;
  esac
done

# ------------------------------------------------------------ prerequisites --
command -v docker  >/dev/null || err "docker is required on the builder host"
command -v openssl >/dev/null || err "openssl is required on the builder host"
command -v jq      >/dev/null || err "jq is required on the builder host"
[[ -f "$TEMPLATE" ]] || err "missing template: $TEMPLATE"
[[ -f "$INSTALL_TEMPLATE" ]] || err "missing template: $INSTALL_TEMPLATE"
if [[ $WITH_HELM -eq 1 ]]; then
  command -v helm >/dev/null || err "--helm needs helm on the builder host"
  [[ -f "$CHART_DIR/Chart.yaml" ]] || err "--helm chart not found: $CHART_DIR"
fi

if [[ ${#COMPOSE_FILES[@]} -eq 0 ]]; then
  [[ -f "$DEFAULT_COMPOSE" ]] || err "no --compose given and default missing: $DEFAULT_COMPOSE"
  COMPOSE_FILES=("$DEFAULT_COMPOSE")
fi
for f in "${COMPOSE_FILES[@]}"; do
  [[ -f "$f" ]] || err "compose file not found: $f"
done

if [[ -z "$VERSION" ]]; then
  VERSION="$(git -C "$REPO_ROOT" describe --tags --always --dirty 2>/dev/null || echo "0.0.0-dev")"
fi
if [[ -z "$COMMIT" ]]; then
  COMMIT="$(git -C "$REPO_ROOT" rev-parse HEAD 2>/dev/null || echo "unknown")"
fi
if [[ -z "$ARCH" ]]; then
  case "$(uname -m)" in
    x86_64)          ARCH="amd64" ;;
    arm64|aarch64)   ARCH="arm64" ;;
    *)               ARCH="$(uname -m)" ;;
  esac
fi
[[ "$ARCH" == "amd64" || "$ARCH" == "arm64" ]] || warn "unusual arch label: $ARCH"

HAVE_SYFT=0
if [[ $SKIP_SBOM -eq 0 ]] && command -v syft >/dev/null 2>&1; then HAVE_SYFT=1; fi
if [[ $SKIP_SBOM -eq 0 && $HAVE_SYFT -eq 0 ]]; then
  warn "syft not found — SBOMs will be SKIPPED (install syft for production bundles)"
fi

# ------------------------------------------------------- signing key setup --
# Signing is a HARD requirement for a real build (an unsigned bundle is useless
# to operators and unverifiable downstream). It is deliberately NOT required for
# --dry-run: a dry run writes nothing, signs nothing, so demanding a key there
# only blocks planning on machines that legitimately hold no release key.
SIGMODE="" ; PRIV_KEY=""
if [[ -n "$KEY_PATH" ]]; then
  [[ -f "$KEY_PATH" ]] || err "signing key not found: $KEY_PATH"
  SIGMODE="external"; PRIV_KEY="$KEY_PATH"
elif [[ $GEN_TEST_KEY -eq 1 ]]; then
  SIGMODE="test-generated"; PRIV_KEY=""   # generated later into stage
elif [[ $DRY_RUN -eq 1 ]]; then
  SIGMODE="deferred"; PRIV_KEY=""         # plan only; resolved at real build time
else
  err "refusing to build unsigned-for-real bundle: pass --key <ed25519 private PEM> or --generate-test-key (DEMO ONLY)"
fi

# --------------------------------------------- image ref extraction/expansion --
# Expand ${VAR:-default} / ${VAR} in image lines WITHOUT eval.
expand_ref() {
  local val="$1" name suffix cur re
  re='\$\{([A-Za-z_][A-Za-z0-9_]*)(:-[^}]*)?\}'
  while [[ "$val" =~ $re ]]; do
    local full="${BASH_REMATCH[0]}"
    name="${BASH_REMATCH[1]}"; suffix="${BASH_REMATCH[2]}"
    if [[ "$suffix" == :-* ]]; then cur="${!name-}"; [[ -z "$cur" ]] && cur="${suffix#:-}";
    else cur="${!name-}"; [[ -z "$cur" ]] && { warn "unresolved image var \$$name in '$val' — skipping ref"; val="__DROP__"; break; };
    fi
    val="${val//$full/$cur}"
  done
  printf '%s' "$val"
}

collect_images() {
  local f raw ref
  for f in "${COMPOSE_FILES[@]}"; do
    while IFS= read -r raw; do
      raw="$(printf '%s' "$raw" | sed -E 's/^[[:space:]]*image:[[:space:]]*//; s/[[:space:]]+$//; s/^["'\'']//; s/["'\'']$//')"
      [[ -z "$raw" ]] && continue
      ref="$(expand_ref "$raw")"
      [[ "$ref" == "__DROP__" || -z "$ref" ]] && continue
      printf '%s\n' "$ref"
    done < <(sed -nE 's/^[[:space:]]*image:.*/&/p' "$f")
  done | sort -u
}

mapfile -t ALL_IMAGES < <(collect_images)
[[ ${#ALL_IMAGES[@]} -gt 0 ]] || err "no image refs found in compose files"

IMAGES=()
for ref in "${ALL_IMAGES[@]}"; do
  if [[ -n "$ONLY"    ]] && ! grep -Eq "$ONLY"    <<<"$ref"; then continue; fi
  if [[ -n "$EXCLUDE" ]] &&    grep -Eq "$EXCLUDE" <<<"$ref"; then continue; fi
  IMAGES+=("$ref")
done
[[ ${#IMAGES[@]} -gt 0 ]] || err "--only/--exclude filters removed every image"

sanitized() { printf '%s' "$1" | sed 's|[/:@]|_|g'; }

# ------------------------------------------------------------------ dry run --
if [[ $DRY_RUN -eq 1 ]]; then
  info "DRY RUN — plan only, nothing written"
  printf 'version:  %s\ncommit:   %s\narch/os:  %s/%s\n' "$VERSION" "$COMMIT" "$OSTARGET" "$ARCH"
  printf 'compose:  %s\n' "${COMPOSE_FILES[*]}"
  case "$SIGMODE" in
    external)     SIGN_PLAN="external key $PRIV_KEY" ;;
    test-generated) SIGN_PLAN="GENERATED TEST KEY (do not ship)" ;;
    *)            SIGN_PLAN="not required for a dry run (real build needs --key or --generate-test-key)" ;;
  esac
  printf 'signing:  %s\n' "$SIGN_PLAN"
  printf 'syft:     %s\n' "$([[ $HAVE_SYFT -eq 1 ]] && echo yes || echo "no (SBOMs skipped)")"
  printf 'drivers:  bundle.sh + install.sh (rendered from assets/*.sh.in)\n'
  if [[ $WITH_HELM -eq 1 ]]; then
    printf 'helm:     %s -> helm/<chart>.tgz + helm/image-tags.yaml (tags FROM manifest.json)\n' "$CHART_DIR"
  else
    printf 'helm:     no (pass --helm to ship the Kubernetes track)\n'
  fi
  printf 'outdir:   %s\n\nimages (%d):\n' "$OUTDIR" "${#IMAGES[@]}"
  for ref in "${IMAGES[@]}"; do printf '  - %s\n' "$ref"; done
  exit 0
fi

# ------------------------------------------------------------------ staging --
STAGE="$(mktemp -d "${TMPDIR:-/tmp}/iacgenie-bundle.XXXXXX")"
cleanup_stage() { [[ $KEEP_STAGE -eq 0 ]] && rm -rf "$STAGE"; }
trap cleanup_stage EXIT
mkdir -p "$STAGE"/{compose,images,sbom,keys,docs}
[[ $WITH_HELM -eq 1 ]] && mkdir -p "$STAGE/helm"

BUNDLE_NAME="iacgenie-bundle-${VERSION}-${OSTARGET}-${ARCH}"
info "building $BUNDLE_NAME (stage: $STAGE)"

# 1) compose files -----------------------------------------------------------
for f in "${COMPOSE_FILES[@]}"; do
  cp "$f" "$STAGE/compose/$(basename "$f")"
done

# 2) env template ------------------------------------------------------------
if [[ -f "$REPO_ROOT/platform/env.example" ]]; then
  cp "$REPO_ROOT/platform/env.example" "$STAGE/env.example"
  {
    echo ""; echo "# ---- Detected compose variable defaults (informational) ----"
    for f in "${COMPOSE_FILES[@]}"; do
      sed -nE 's/.*\$\{([A-Za-z_][A-Za-z0-9_]*):-(.*)\}.*/# \1=\2/p' "$f"
    done
  } >> "$STAGE/env.example"
else
  warn "platform/env.example not found — generating minimal env.example from compose defaults"
  {
    echo "# Generated by build-bundle.sh — fill in secrets before './bundle.sh up'"
    for f in "${COMPOSE_FILES[@]}"; do
      sed -nE 's/.*\$\{([A-Za-z_][A-Za-z0-9_]*):-(.*)\}.*/\1=\2/p' "$f" | sort -u
    done
  } > "$STAGE/env.example"
fi

# 3) images: pull (if allowed) + save -----------------------------------------
: > "$STAGE/images.list"
IMG_JSON_PARTS=()
for ref in "${IMAGES[@]}"; do
  safe="$(sanitized "$ref")"
  if [[ $COMPRESS -eq 1 ]]; then ext="tar.gz"; else ext="tar"; fi
  dest="$STAGE/images/${safe}.${ext}"

  if ! docker image inspect "$ref" >/dev/null 2>&1; then
    if [[ $NO_PULL -eq 1 ]]; then err "image not present locally and --no-pull set: $ref"; fi
    info "pulling $ref"
    docker pull --quiet "$ref" >/dev/null || err "docker pull failed: $ref"
  fi

  info "saving $ref -> images/${safe}.${ext}"
  if [[ $COMPRESS -eq 1 ]]; then
    docker save "$ref" | gzip > "$dest"
  else
    docker save -o "$dest" "$ref"
  fi

  img_id="$(docker image inspect --format '{{.Id}}' "$ref")"
  repo_digest="$(docker image inspect --format '{{index .RepoDigests 0}}' "$ref" 2>/dev/null || true)"
  [[ "$repo_digest" == "<nil>" ]] && repo_digest=""
  size="$(wc -c < "$dest" | tr -d ' ')"

  printf '%s\n' "$ref" >> "$STAGE/images.list"

  # 4) SBOM -------------------------------------------------------------------
  sbom_field="null"
  if [[ $HAVE_SYFT -eq 1 ]]; then
    info "sbom: syft $ref"
    if syft "$ref" -o spdx-json="$STAGE/sbom/${safe}.spdx.json" >/dev/null 2>&1; then
      sbom_field="\"sbom/${safe}.spdx.json\""
    else
      warn "syft failed for $ref — SBOM omitted for this image"
    fi
  fi

  IMG_JSON_PARTS+=("{\"ref\":\"$ref\",\"file\":\"images/${safe}.${ext}\",\"size_bytes\":$size,\"image_id\":\"$img_id\",\"repo_digest\":\"$repo_digest\",\"sbom\":$sbom_field}")
done

# 5) docs ---------------------------------------------------------------------
[[ -f "$QUICKSTART" ]] && cp "$QUICKSTART" "$STAGE/docs/QUICKSTART.md"

# 6) signing key material ------------------------------------------------------
if [[ "$SIGMODE" == "external" ]]; then
  openssl pkey -in "$PRIV_KEY" -pubout -out "$STAGE/keys/signer-public.pem" 2>/dev/null \
    || err "could not derive public key from $PRIV_KEY (expected an ed25519 PEM private key)"
else
  info "generating THROWAWAY ed25519 test keypair (DEMO ONLY — not for production)"
  openssl genpkey -algorithm ED25519 -out "$STAGE/keys/signer-private-TESTKEY.pem" >/dev/null 2>&1
  openssl pkey -in "$STAGE/keys/signer-private-TESTKEY.pem" -pubout -out "$STAGE/keys/signer-public.pem" >/dev/null 2>&1
  PRIV_KEY="$STAGE/keys/signer-private-TESTKEY.pem"
fi
FP_HEX="$(openssl pkey -pubin -in "$STAGE/keys/signer-public.pem" -outform DER 2>/dev/null \
  | openssl dgst -sha256 -binary | od -An -tx1 | tr -d ' \n' | tr 'a-f' 'A-F')"
FP_COLON="$(printf '%s' "$FP_HEX" | sed 's/../&:/g; s/:$//')"
[[ -n "$FP_HEX" ]] || err "failed to compute signer fingerprint"

# 7) manifest.json --------------------------------------------------------------
BUILT_AT="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
BUILDER_HOST="$(hostname 2>/dev/null || echo unknown)"
IMAGES_JSON="[$(IFS=,; echo "${IMG_JSON_PARTS[*]}")]"

COMPOSE_LIST="$(printf '%s\n' "${COMPOSE_FILES[@]}" | while read -r f; do printf '"compose/%s",' "$(basename "$f")"; done | sed 's/,$//')"

jq -n \
  --arg schema "1" \
  --arg name "iacgenie-offline-bundle" \
  --arg installer "install.sh" \
  --arg version "$VERSION" \
  --arg commit "$COMMIT" \
  --arg built_at "$BUILT_AT" \
  --arg builder_host "$BUILDER_HOST" \
  --arg os "$OSTARGET" \
  --arg arch "$ARCH" \
  --arg signer_fp "$FP_COLON" \
  --argjson compose_files "[$COMPOSE_LIST]" \
  --argjson images "$IMAGES_JSON" \
  '{
    schema: ($schema|tonumber),
    name: $name,
    installer: $installer,
    version: $version,
    commit: $commit,
    built_at: $built_at,
    builder_host: $builder_host,
    os: $os,
    arch: $arch,
    compose_files: $compose_files,
    env_template: "env.example",
    images: $images,
    signature: {
      algorithm: "ed25519",
      signer_fingerprint: $signer_fp,
      checksums_file: "SHA256SUMS",
      signature_file: "SHA256SUMS.sig",
      public_key: "keys/signer-public.pem"
    }
  }' > "$STAGE/manifest.json"

# 8) helm chart (optional --helm) ------------------------------------------------
# The Kubernetes track must NOT fork image tags: the chart carries development
# defaults only, and the AUTHORITATIVE tags are written here straight out of
# manifest.json as a values fragment operators layer on top (`-f`). One source,
# two distribution tracks, no drift.
if [[ $WITH_HELM -eq 1 ]]; then
  info "packaging helm chart ($CHART_DIR)"
  CHART_VERSION="$(helm show chart "$CHART_DIR" | awk '$1 == "version:" {print $2}')"
  [[ -n "$CHART_VERSION" ]] || err "could not read chart version from $CHART_DIR/Chart.yaml"
  helm package "$CHART_DIR" --destination "$STAGE/helm" >/dev/null || err "helm package failed"
  CHART_TGZ="$(basename "$(find "$STAGE/helm" -maxdepth 1 -name '*.tgz' -print -quit)")"
  [[ -n "$CHART_TGZ" ]] || err "helm package produced no tarball"

  FRAGMENT="$STAGE/helm/image-tags.yaml"
  {
    echo "# GENERATED by build-bundle.sh --helm FROM manifest.json — DO NOT EDIT."
    echo "# Single source of image tags for the Helm track; charts/iacgenie/values.yaml"
    echo "# holds development defaults only. Layer it on every install/upgrade:"
    echo "#"
    echo "#   helm upgrade --install iacgenie helm/$CHART_TGZ \\"
    echo "#     -f helm/image-tags.yaml --set global.imageRegistry=<mirror>"
    echo "global:"
    echo "  imageRegistry: \"\"   # your mirror/host, e.g. registry.internal.svc/iacgenie"
    echo "images:"
  } > "$FRAGMENT"

  # chart image key <-> manifest ref matcher (mirrors compose ${*_IMAGE} vars)
  append_image_tag() { # <values key> <ref regex>
    local key="$1" pat="$2" ref repo tag
    ref="$(jq -r --arg p "$pat" '[.images[]?.ref | select(test($p))] | first // empty' "$STAGE/manifest.json")"
    if [[ -z "$ref" ]]; then
      warn "no manifest image matching '$pat' — chart default kept for '$key'"
      return 0
    fi
    ref="${ref%@*}"                                  # drop any @sha256 digest
    if [[ "$ref" == *:* ]]; then repo="${ref%:*}"; tag="${ref##*:}"; else repo="$ref"; tag="latest"; fi
    # QUOTED on purpose: an unquoted `tag: 26.0` parses as a FLOAT and would
    # render as `keycloak:26` — the exact tag drift this fragment exists to prevent.
    printf '  %s:\n    repository: "%s"\n    tag: "%s"\n' "$key" "$repo" "$tag" >> "$FRAGMENT"
  }
  append_image_tag backend   '(^|/)iacgenie-backend(:|@|$)'
  append_image_tag frontend  '(^|/)iacgenie-frontend(:|@|$)'
  append_image_tag postgres  '(^|/)postgres(:|@|$)'
  append_image_tag redis     '(^|/)redis(:|@|$)'
  append_image_tag minio     '(^|/)(minio|silo)(:|@|$)'
  append_image_tag openbao   '(^|/)openbao(:|@|$)'
  append_image_tag keycloak  '(^|/)keycloak(:|@|$)'

  [[ -f "$REPO_ROOT/charts/README.md" ]] && cp "$REPO_ROOT/charts/README.md" "$STAGE/helm/README.md"

  jq --arg chart "helm/$CHART_TGZ" --arg frag "helm/image-tags.yaml" --arg ver "$CHART_VERSION" \
     '. + {helm: {chart: $chart, chart_version: $ver, image_tags: $frag,
                  note: "image_tags is generated FROM this manifest — the single source"}}' \
     "$STAGE/manifest.json" > "$STAGE/manifest.json.tmp" \
     && mv "$STAGE/manifest.json.tmp" "$STAGE/manifest.json" \
     || err "could not attach the helm block to manifest.json"
  info "helm: $CHART_TGZ + image-tags.yaml ($(grep -c 'repository:' "$FRAGMENT") images pinned)"
fi

# 9) bundle.sh + install.sh from templates ---------------------------------------
render_template() { # render_template <template> <destination>
  sed -e "s|@@VERSION@@|$VERSION|g" \
      -e "s|@@COMMIT@@|$COMMIT|g" \
      -e "s|@@OS@@|$OSTARGET|g" \
      -e "s|@@ARCH@@|$ARCH|g" \
      -e "s|@@BUILT_AT@@|$BUILT_AT|g" \
      -e "s|@@SIGNER_FINGERPRINT@@|$FP_COLON|g" \
      "$1" > "$2"
  chmod +x "$2"
}

render_template "$TEMPLATE"         "$STAGE/bundle.sh"
render_template "$INSTALL_TEMPLATE" "$STAGE/install.sh"

# 10) SHA256SUMS + signature (sums cover EVERYTHING except themselves/the sig) ---
(
  cd "$STAGE"
  find . -type f ! -name 'SHA256SUMS' ! -name 'SHA256SUMS.sig' | sed 's|^\./||' | LC_ALL=C sort > /tmp/_bundle_sumlist.$$
  while IFS= read -r rel; do
    if command -v sha256sum >/dev/null 2>&1; then sha256sum "$rel"; else shasum -a 256 "$rel"; fi
  done < /tmp/_bundle_sumlist.$$ > SHA256SUMS
  rm -f /tmp/_bundle_sumlist.$$
)
openssl pkeyutl -sign -inkey "$PRIV_KEY" -rawin -in "$STAGE/SHA256SUMS" -out "$STAGE/SHA256SUMS.sig" \
  || err "ed25519 signing failed"

# sanity: signature must verify before we ship it
# NOTE: OpenSSL >= 3.6 requires -inkey for verify even with -pubin; this form
# also works on OpenSSL 1.1.1/3.0.
openssl pkeyutl -verify -pubin -inkey "$STAGE/keys/signer-public.pem" -rawin \
  -in "$STAGE/SHA256SUMS" -sigfile "$STAGE/SHA256SUMS.sig" >/dev/null 2>&1 \
  || err "internal sanity check failed: freshly created signature does not verify"

# 11) tarball --------------------------------------------------------------------
mkdir -p "$OUTDIR"
TARBALL="$OUTDIR/${BUNDLE_NAME}.tar.gz"
info "packing $TARBALL"
tar -czf "$TARBALL" -C "$STAGE" .
if command -v sha256sum >/dev/null 2>&1; then
  (cd "$OUTDIR" && sha256sum "${BUNDLE_NAME}.tar.gz" > "${BUNDLE_NAME}.tar.gz.sha256")
else
  (cd "$OUTDIR" && shasum -a 256 "${BUNDLE_NAME}.tar.gz" > "${BUNDLE_NAME}.tar.gz.sha256")
fi

info "DONE"
printf '  bundle:   %s (%s)\n' "$TARBALL" "$(wc -c < "$TARBALL" | tr -d ' ') bytes"
printf '  images:   %d\n' "${#IMAGES[@]}"
printf '  sboms:    %s\n' "$([[ $HAVE_SYFT -eq 1 ]] && echo "$(ls "$STAGE/sbom" 2>/dev/null | wc -l | tr -d ' ') generated" || echo "SKIPPED (no syft)")"
printf '  signer:   %s (%s)\n' "$FP_COLON" "$SIGMODE"
[[ $WITH_HELM -eq 1 ]] && printf '  helm:     helm/%s + helm/image-tags.yaml\n' "$CHART_TGZ"
[[ $KEEP_STAGE -eq 1 ]] && printf '  stage:    %s\n' "$STAGE"
exit 0