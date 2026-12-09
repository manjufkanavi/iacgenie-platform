#!/usr/bin/env bash
# =============================================================================
# IaCGenie runner image builder — task F1.1
# =============================================================================
# Builds the five-image runner lineage described in infra/runner-images/:
#
#   iacgenie-runner-base:<RUNNER_VERSION>        tofu/git/ssh/awscli/openbao/
#                                                conftest/trivy (common base)
#   iacgenie-runner-cm-ansible:<RUNNER_VERSION>  ansible-core + pinned galaxy
#   iacgenie-runner-cm-chef:<RUNNER_VERSION>     chef/inspec gem LIBRARIES +
#                                                chef-bin binstubs — NO
#                                                knife/inspec CLI (upstream
#                                                19.x/7.x gap; BYO licence)
#   iacgenie-runner-cm-puppet:<RUNNER_VERSION>   bolt + puppet-agent
#   iacgenie-runner-scan:<RUNNER_VERSION>        vendored aws2tf generator
#                                                + python3.12 venv + tofu shim
#                                                (iteration-until-empty-plan)
#
# Every pin lives in infra/runner-images/versions.env (single source of truth);
# every downloaded archive is SHA256-checked against
# infra/runner-images/checksums.sha256.
#
# Usage:
#   scripts/build-runner-images.sh [options]
#
# Options:
#   --refresh-checksums  Re-download the pinned archives and rewrite
#                        checksums.sha256 (both amd64 + arm64 by default;
#                        override with RI_REFRESH_ARCHS="amd64 arm64").
#                        Run this after bumping ANY pin in versions.env.
#   --smoke              After building, assert tool versions / labels /
#                        non-root uid inside the images (same path CI uses).
#   --platform PLATFORM  Target platform for the builds, e.g. linux/amd64
#                        (default: the docker daemon's native platform).
#   --no-cache           Build with --no-cache.
#   --only IMAGE         Build a subset (repeatable). Names: base, cm-ansible,
#                        cm-chef, cm-puppet, scan. Default: all five.
#   --skip-builds        Only run --smoke against images that already exist.
#   -h, --help           Show this help.
#
# NOTES
#   * Images are tagged :<RUNNER_VERSION> only. Never :latest (repo rule).
#   * Legacy compose service `iacgenie-tofu-runner` is UNTOUCHED by this script
#     (it still runs the backend image) — see infra/runner-images/README.md.
#   * docker save / skopeo mirroring happens after the build; the puppet apt
#     repo is contacted at BUILD time only.
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
RI_DIR="$REPO_ROOT/infra/runner-images"
VERSIONS_FILE="$RI_DIR/versions.env"
CHECKSUMS_FILE="$RI_DIR/checksums.sha256"
BUILD_CONTEXT="$RI_DIR"          # Dockerfiles live in subdirs; context is the parent
IMAGE_PREFIX="iacgenie-runner-"

SUMS_TMPDIR=""
trap '[[ -n "${SUMS_TMPDIR:-}" ]] && rm -rf "$SUMS_TMPDIR" || true' EXIT

err()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
info() { printf '==> %s\n' "$*"; }

# ------------------------------------------------------------------ arguments --
DO_REFRESH=0 DO_SMOKE=0 NO_CACHE=0 SKIP_BUILDS=0
PLATFORM="${RI_DOCKER_PLATFORM:-}"
ONLY=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --refresh-checksums) DO_REFRESH=1; shift ;;
    --smoke)             DO_SMOKE=1; shift ;;
    --no-cache)          NO_CACHE=1; shift ;;
    --skip-builds)       SKIP_BUILDS=1; shift ;;
    --platform)          PLATFORM="${2:?--platform needs a value}"; shift 2 ;;
    --only)              ONLY+=("${2:?--only needs a value}"); shift 2 ;;
    -h|--help)           sed -n '2,45p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *)                   err "unknown argument: $1 (see --help)" ;;
  esac
done

wanted() { # wanted <name>
  local name="$1" w
  [[ ${#ONLY[@]} -eq 0 ]] && return 0
  for w in "${ONLY[@]}"; do [[ "$w" == "$name" ]] && return 0; done
  return 1
}

# ------------------------------------------------------------- prerequisites --
command -v docker >/dev/null 2>&1 || err "docker is required on the builder host"
docker info >/dev/null 2>&1      || err "cannot talk to the docker daemon (is it running?)"
[[ -f "$VERSIONS_FILE" ]]        || err "missing $VERSIONS_FILE"

# shellcheck disable=SC1090
set -a; source "$VERSIONS_FILE"; set +a

REQUIRED_VARS=(
  RUNNER_VERSION DEBIAN_VER
  TOFU_VERSION AWSCLI_VERSION OPENBAO_VERSION CONFTEST_VERSION TRIVY_VERSION
  CHECKOV_VERSION CHECKOV_PYTHON_VERSION CHECKOV_PBS_RELEASE
  ANSIBLE_CORE_VERSION ANSIBLE_LINT_VERSION
  AMAZON_AWS_COLLECTION_VERSION
  COMMUNITY_GENERAL_COLLECTION_VERSION ANSIBLE_POSIX_COLLECTION_VERSION
  CHEF_BIN_VERSION INSPEC_VERSION
  BOLT_VERSION PUPPET_AGENT_MAJOR PUPPET_AGENT_VERSION
  AWS2TF_VERSION PYTHON_BUILD_STANDALONE_RELEASE PYTHON_SCAN_VERSION
  BOTO3_VERSION REQUESTS_VERSION TQDM_VERSION SCAN_MAX_ITERATIONS
)
for v in "${REQUIRED_VARS[@]}"; do
  [[ -n "${!v:-}" ]] || err "$v is not set — $VERSIONS_FILE is the single source of truth"
done

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | awk '{print $1}'
  elif command -v shasum  >/dev/null 2>&1; then shasum -a 256 "$1" | awk '{print $1}'
  else err "need sha256sum or shasum to verify archives"; fi
}

# --------------------------------------------------------- pin-consistency ----
# versions.env is authoritative; cm-ansible/requirements.yml duplicates the
# collection pins (galaxy cannot read shell env). Diff them so drift fails HERE.
check_requirements_pins() {
  local req="$RI_DIR/cm-ansible/requirements.yml" mismatches=0 col ver
  [[ -f "$req" ]] || { warn "missing $req — skipping collection-pin consistency check"; return 0; }
  while IFS= read -r line; do
    col="$(printf '%s' "$line" | sed -nE 's/^[[:space:]]*-?[[:space:]]*name:[[:space:]]*([^ #]+).*$/\1/p')"
    [[ -z "$col" ]] && continue
    ver="$(sed -n "/name:[[:space:]]*${col//./\\.}/,/version:/p" "$req" \
            | sed -nE 's/^[[:space:]]*version:[[:space:]]*"?([^"#]+)"?.*$/\1/p' | head -n 1)"
    [[ -n "$ver" ]] || { warn "no version pin parsed for collection '$col'"; mismatches=$((mismatches+1)); continue; }
    case "$col" in
      amazon.aws)        expect="$AMAZON_AWS_COLLECTION_VERSION" ;;
      community.general) expect="$COMMUNITY_GENERAL_COLLECTION_VERSION" ;;
      ansible.posix)     expect="$ANSIBLE_POSIX_COLLECTION_VERSION" ;;
      *)                 expect="" ;;
    esac
    if [[ -n "$expect" && "$ver" != "$expect" ]]; then
      err "pin drift: requirements.yml has $col $ver but versions.env says $expect"
    fi
    info "collection pin OK: $col $ver"
  done < <(grep -E '^[[:space:]]*-?[[:space:]]*name:' "$req" || true)
  [[ $mismatches -eq 0 ]] || err "could not reconcile every collection pin"
}

# ------------------------------------------------------- checksum refreshing --
# Artefact matrix: <tool> -> per-arch download URL + on-disk artefact name.
artifact_urls() { # artifact_urls <arch> <emit_universal:0|1>
  local arch="$1" emit_universal="${2:-0}" goarch cpu conf_arch trivy_os pbs_arch
  # Vendor-specific arch spellings (must mirror base/Dockerfile exactly):
  #   opentofu/openbao -> amd64|arm64, awscli -> x86_64|aarch64,
  #   conftest -> x86_64|arm64, trivy -> 64bit|ARM64
  case "$arch" in
    amd64) goarch="amd64"; cpu="x86_64";  conf_arch="x86_64"; trivy_os="64bit"; pbs_arch="x86_64" ;;
    arm64) goarch="arm64"; cpu="aarch64"; conf_arch="arm64";  trivy_os="ARM64"; pbs_arch="aarch64" ;;
    *)     err "unsupported arch for --refresh-checksums: $arch (want amd64|arm64)" ;;
  esac
  printf '%s\thttps://github.com/opentofu/opentofu/releases/download/v%s/tofu_%s_linux_%s.zip\n' \
    "tofu_${TOFU_VERSION}_linux_${goarch}.zip" "$TOFU_VERSION" "$TOFU_VERSION" "$goarch"
  printf '%s\thttps://awscli.amazonaws.com/awscli-exe-linux-%s-%s.zip\n' \
    "awscli-exe-linux-${cpu}-${AWSCLI_VERSION}.zip" "$cpu" "$AWSCLI_VERSION"
  printf '%s\thttps://github.com/openbao/openbao/releases/download/v%s/openbao_%s_linux_%s.tar.gz\n' \
    "openbao_${OPENBAO_VERSION}_linux_${goarch}.tar.gz" "$OPENBAO_VERSION" "$OPENBAO_VERSION" "$goarch"
  printf '%s\thttps://github.com/open-policy-agent/conftest/releases/download/v%s/conftest_%s_Linux_%s.tar.gz\n' \
    "conftest_${CONFTEST_VERSION}_Linux_${conf_arch}.tar.gz" "$CONFTEST_VERSION" "$CONFTEST_VERSION" "$conf_arch"
  printf '%s\thttps://github.com/aquasecurity/trivy/releases/download/v%s/trivy_%s_Linux-%s.tar.gz\n' \
    "trivy_${TRIVY_VERSION}_Linux-${trivy_os}.tar.gz" "$TRIVY_VERSION" "$TRIVY_VERSION" "$trivy_os"
  # Universal (arch-independent) artefacts — emitted ONCE per refresh run
  # (the duplicate-detector in refresh_checksums would otherwise reject the
  # second copy). Source tarball of the pinned aws2tf tag + the top-level
  # PyPI wheels for the F7.4-followup gate tools (ansible-lint in the
  # cm-ansible venv, checkov in the base's private venv). URLs are immutable
  # (content-addressed pythonhosted paths); digests cross-checked against the
  # PyPI JSON API when a pin is bumped.
  if [ "$emit_universal" = "1" ]; then
    printf '%s\thttps://github.com/aws-samples/aws2tf/archive/refs/tags/v%s.tar.gz\n' \
      "aws2tf-${AWS2TF_VERSION}.tar.gz" "$AWS2TF_VERSION"
    printf '%s\thttps://files.pythonhosted.org/packages/cf/03/966160a4d39059a77233af629c1dc36698178c81551ab898705af62e4d8e/ansible_lint-%s-py3-none-any.whl\n' \
      "ansible_lint-${ANSIBLE_LINT_VERSION}-py3-none-any.whl" "$ANSIBLE_LINT_VERSION"
    printf '%s\thttps://files.pythonhosted.org/packages/bb/02/bd19e80049706678cca35dd4ce2ed524cdbb0c045cf42cfea1233a40b36d/checkov-%s-py3-none-any.whl\n' \
      "checkov-${CHECKOV_VERSION}-py3-none-any.whl" "$CHECKOV_VERSION"
  fi
  # CPython via python-build-standalone (scan image venv interpreter; the base
  # image's private checkov venv pins the SAME release/version via
  # CHECKOV_PYTHON_VERSION/CHECKOV_PBS_RELEASE, so this one line covers both).
  printf '%s\thttps://github.com/astral-sh/python-build-standalone/releases/download/%s/cpython-%s+%s-%s-unknown-linux-gnu-install_only.tar.gz\n' \
    "cpython-${PYTHON_SCAN_VERSION}+${PYTHON_BUILD_STANDALONE_RELEASE}-${pbs_arch}-unknown-linux-gnu-install_only.tar.gz" \
    "$PYTHON_BUILD_STANDALONE_RELEASE" "$PYTHON_SCAN_VERSION" "$PYTHON_BUILD_STANDALONE_RELEASE" "$pbs_arch"
}

refresh_checksums() {
  local arches=(${RI_REFRESH_ARCHS:-amd64 arm64}) tmpdir pairs
  command -v curl >/dev/null 2>&1 || err "curl is required for --refresh-checksums"
  tmpdir="$(mktemp -d "${TMPDIR:-/tmp}/iacgenie-sums.XXXXXX")"
  SUMS_TMPDIR="$tmpdir"          # removed by the EXIT trap (also on failure)
  pairs="$tmpdir/pairs.txt"; : > "$pairs"
  local first=1
  for arch in "${arches[@]}"; do
    while IFS=$'\t' read -r fname url; do
      [[ -z "$fname" ]] && continue
      info "downloading $fname"
      curl --proto '=https' --tlsv1.2 -fsSL --retry 3 --retry-delay 2 -o "$tmpdir/$fname" "$url" \
        || err "download failed: $url"
      printf '%s  %s\n' "$(sha256_of "$tmpdir/$fname")" "$fname" >> "$pairs"
    done < <(artifact_urls "$arch" "$first")
      first=0
  done
  # one digest per artefact name — a duplicated name means the URL matrix and
  # the checksum file disagreed, which must never slip through silently
  dupes="$(awk '{print $2}' "$pairs" | LC_ALL=C sort | uniq -d || true)"
  [[ -z "$dupes" ]] || err "duplicate artefact entries collected:\n$dupes"
  LC_ALL=C sort -k2 "$pairs" > "$tmpdir/body"
  {
    cat <<HDR
# =============================================================================
# SHA256 checksums for every archive downloaded by the IaCGenie runner images
# =============================================================================
# Format (standard sha256sum): "<sha256><two spaces><artefact filename>"
# The artefact filename encodes the target arch, so one file covers amd64+arm64.
# The base Dockerfile looks the CURRENT arch's artefact up by filename and
# refuses to build when a pin has no entry here (fail-closed).
#
# Regenerate after touching infra/runner-images/versions.env:
#   scripts/build-runner-images.sh --refresh-checksums
# Review the diff, commit the file, then re-run --smoke.
HDR
    cat "$tmpdir/body"
  } > "$CHECKSUMS_FILE.tmp"
  mv "$CHECKSUMS_FILE.tmp" "$CHECKSUMS_FILE"
  info "wrote $(grep -Ec '^[0-9a-f]{64}  ' "$CHECKSUMS_FILE") checksums to ${CHECKSUMS_FILE#"$REPO_ROOT"/}"
}

# ------------------------------------------------------------------- builders --
docker_build() { # docker_build <tag-suffix> <dockerfile-rel-path> [extra args...]
  local name="$1" dockerfile="$2"; shift 2
  local tag="${IMAGE_PREFIX}${name}:${RUNNER_VERSION}"
  local -a cmd=(docker build -t "$tag" -f "$BUILD_CONTEXT/$dockerfile")
  [[ $NO_CACHE -eq 1 ]] && cmd+=(--no-cache)
  [[ -n "$PLATFORM" ]] && cmd+=(--platform "$PLATFORM")
  cmd+=(--build-arg "RUNNER_VERSION=${RUNNER_VERSION}")
  cmd+=(--build-arg "DEBIAN_VER=${DEBIAN_VER}")
  cmd+=("$@")
  cmd+=("$BUILD_CONTEXT")
  info "building $tag"
  "${cmd[@]}"
  BUILT_TAGS+=("$tag")
}

host_targetarch() { # best-effort TARGETARCH for the chosen platform
  # The Dockerfiles' arch case statements accept ONLY the canonical Go names
  # (amd64|arm64). `docker info --format {{.Architecture}}` reports raw kernel
  # names (x86_64 / aarch64) and `uname -m` likewise — normalise here so the
  # build-arg is always canonical (observed live on Docker Desktop aarch64).
  local p="${PLATFORM:-}" a
  case "$p" in
    *amd64|x86_64*)  echo "amd64"; return ;;
    *arm64|aarch64*) echo "arm64"; return ;;
  esac
  a="$(docker info --format '{{.Architecture}}' 2>/dev/null || uname -m)"
  case "$a" in
    amd64|x86_64)   echo "amd64" ;;
    arm64|aarch64)  echo "arm64" ;;
    *)              echo "$a" ;;   # loud failure downstream beats silent guesses
  esac
}

build_all() {
  BUILT_TAGS=()
  local targarch; targarch="$(host_targetarch)"

  if wanted base; then
    docker_build base base/Dockerfile \
      --build-arg "TARGETARCH=${targarch}" \
      --build-arg "TOFU_VERSION=${TOFU_VERSION}" \
      --build-arg "AWSCLI_VERSION=${AWSCLI_VERSION}" \
      --build-arg "OPENBAO_VERSION=${OPENBAO_VERSION}" \
      --build-arg "CONFTEST_VERSION=${CONFTEST_VERSION}" \
      --build-arg "TRIVY_VERSION=${TRIVY_VERSION}" \
      --build-arg "CHECKOV_VERSION=${CHECKOV_VERSION}" \
      --build-arg "CHECKOV_PYTHON_VERSION=${CHECKOV_PYTHON_VERSION}" \
      --build-arg "CHECKOV_PBS_RELEASE=${CHECKOV_PBS_RELEASE}"
  fi

  # ARRAY (not scalar): docker_build appends its extra args as individual argv
  # elements; a single "--build-arg KEY=VAL" STRING would reach docker as one
  # word and buildx's parser rejects it ("unknown flag: --build-arg BASE_IMAGE").
  local -a base_arg=(--build-arg "BASE_IMAGE=${IMAGE_PREFIX}base:${RUNNER_VERSION}")

  if wanted cm-ansible; then
    docker_build cm-ansible cm-ansible/Dockerfile "${base_arg[@]}" \
      --build-arg "ANSIBLE_CORE_VERSION=${ANSIBLE_CORE_VERSION}" \
      --build-arg "ANSIBLE_LINT_VERSION=${ANSIBLE_LINT_VERSION}" \
      --build-arg "AMAZON_AWS_COLLECTION_VERSION=${AMAZON_AWS_COLLECTION_VERSION}" \
      --build-arg "COMMUNITY_GENERAL_COLLECTION_VERSION=${COMMUNITY_GENERAL_COLLECTION_VERSION}" \
      --build-arg "ANSIBLE_POSIX_COLLECTION_VERSION=${ANSIBLE_POSIX_COLLECTION_VERSION}"
  fi

  if wanted cm-chef; then
    docker_build cm-chef cm-chef/Dockerfile "${base_arg[@]}" \
      --build-arg "CHEF_BIN_VERSION=${CHEF_BIN_VERSION}" \
      --build-arg "INSPEC_VERSION=${INSPEC_VERSION}"
  fi

  if wanted cm-puppet; then
    docker_build cm-puppet cm-puppet/Dockerfile "${base_arg[@]}" \
      --build-arg "BOLT_VERSION=${BOLT_VERSION}" \
      --build-arg "PUPPET_AGENT_MAJOR=${PUPPET_AGENT_MAJOR}" \
      --build-arg "PUPPET_AGENT_VERSION=${PUPPET_AGENT_VERSION}"
  fi

  if wanted scan; then
    docker_build scan scan/Dockerfile "${base_arg[@]}" \
      --build-arg "TARGETARCH=${targarch}" \
      --build-arg "AWS2TF_VERSION=${AWS2TF_VERSION}" \
      --build-arg "PYTHON_BUILD_STANDALONE_RELEASE=${PYTHON_BUILD_STANDALONE_RELEASE}" \
      --build-arg "PYTHON_SCAN_VERSION=${PYTHON_SCAN_VERSION}" \
      --build-arg "BOTO3_VERSION=${BOTO3_VERSION}" \
      --build-arg "REQUESTS_VERSION=${REQUESTS_VERSION}" \
      --build-arg "TQDM_VERSION=${TQDM_VERSION}" \
      --build-arg "SCAN_MAX_ITERATIONS=${SCAN_MAX_ITERATIONS}"
  fi
}

# --------------------------------------------------------------------- smoke --
SMOKE_FAILURES=0 SMOKE_CHECKS=0

img_present() { docker image inspect "$1" >/dev/null 2>&1; }
skip_section() { # skip_section <image> <name> — honour --only subsets
  if [[ ${#ONLY[@]} -gt 0 ]] && ! img_present "$1"; then
    warn "--only subset: image $1 not present locally — skipping $2 smoke section"
    return 0
  fi
  return 1
}

smoke_run() { # smoke_run <image> <description> <command...>
  local img="$1" desc="$2"; shift 2
  SMOKE_CHECKS=$((SMOKE_CHECKS+1))
  if out="$(docker run --rm "$img" "$@" 2>&1)"; then
    printf '  \033[32mok\033[0m   %-58s %s\n' "$desc" "$(printf '%s' "$out" | head -n1)"
  else
    SMOKE_FAILURES=$((SMOKE_FAILURES+1))
    printf '  \033[31mFAIL\033[0m %-58s %s\n' "$desc" "$(printf '%s' "$out" | tail -n2 | tr '\n' ' ')"
  fi
}

smoke_grep() { # smoke_grep <image> <description> <ERE-pattern> <command...>
  local img="$1" desc="$2" pat="$3"; shift 3
  SMOKE_CHECKS=$((SMOKE_CHECKS+1))
  if out="$(docker run --rm "$img" "$@" 2>&1)" && printf '%s' "$out" | grep -Eq "$pat"; then
    printf '  \033[32mok\033[0m   %-58s %s\n' "$desc" "$(printf '%s' "$out" | grep -Em1 "$pat")"
  else
    SMOKE_FAILURES=$((SMOKE_FAILURES+1))
    printf '  \033[31mFAIL\033[0m %-58s (no match for /%s/)\n' "$desc" "$pat"
  fi
}

smoke_label() { # smoke_label <image> <label> <expected>
  local img="$1" lbl="$2" want="$3" got
  SMOKE_CHECKS=$((SMOKE_CHECKS+1))
  got="$(docker image inspect "$img" --format "{{index .Config.Labels \"$lbl\"}}" 2>/dev/null || true)"
  if [[ "$got" == "$want" ]]; then
    printf '  \033[32mok\033[0m   %-58s %s=%s\n' "label $lbl" "$lbl" "$got"
  else
    SMOKE_FAILURES=$((SMOKE_FAILURES+1))
    printf '  \033[31mFAIL\033[0m %-58s want=%s got=%s\n' "label $lbl" "$want" "${got:-<unset>}"
  fi
}

run_smoke() {
  local base="${IMAGE_PREFIX}base:${RUNNER_VERSION}"
  local ans="${IMAGE_PREFIX}cm-ansible:${RUNNER_VERSION}"
  local chef="${IMAGE_PREFIX}cm-chef:${RUNNER_VERSION}"
  local pup="${IMAGE_PREFIX}cm-puppet:${RUNNER_VERSION}"
  local scan="${IMAGE_PREFIX}scan:${RUNNER_VERSION}"

  if ! skip_section "$base" "base"; then
    info "SMOKE — base image ($base)"
    smoke_grep "$base" "tofu version == $TOFU_VERSION"        "$TOFU_VERSION" tofu version
    smoke_run    "$base" "git present"                          git --version
    smoke_run    "$base" "openssh client present"               ssh -V
    smoke_grep "$base" "awscli version == $AWSCLI_VERSION"     "$AWSCLI_VERSION" aws --version
    smoke_grep "$base" "openbao cli version == $OPENBAO_VERSION" "$OPENBAO_VERSION" bao version
    smoke_grep "$base" "conftest version == $CONFTEST_VERSION" "$CONFTEST_VERSION" conftest --version
    smoke_grep "$base" "trivy version == $TRIVY_VERSION"       "$TRIVY_VERSION" trivy --version
    smoke_grep "$base" "checkov version == $CHECKOV_VERSION"   "$CHECKOV_VERSION" checkov --version
    smoke_grep "$base" "runs as uid 1001"                       "^1001$" id -u
    smoke_run    "$base" "build provenance file present"       cat /opt/iacgenie/build-info.txt
  fi

  if ! skip_section "$ans" "cm-ansible"; then
    info "SMOKE — cm-ansible ($ans)"
    smoke_grep "$ans" "ansible-core == $ANSIBLE_CORE_VERSION" "core $ANSIBLE_CORE_VERSION" ansible --version
    smoke_grep "$ans" "ansible-lint == $ANSIBLE_LINT_VERSION" "$ANSIBLE_LINT_VERSION" ansible-lint --version
    smoke_grep "$ans" "collection amazon.aws installed"       "amazon\.aws" ansible-galaxy collection list
    smoke_grep "$ans" "collection community.general installed" "community\.general" ansible-galaxy collection list
    smoke_grep "$ans" "collection ansible.posix installed"     "ansible\.posix" ansible-galaxy collection list
    smoke_grep "$ans" "inherits base tofu"                    "$TOFU_VERSION" tofu version
  fi

  if ! skip_section "$chef" "cm-chef"; then
    info "SMOKE — cm-chef ($chef)"
    # CONTRACT CHANGE (card t_7b5f8634): upstream chef 19.x removed Knife from
    # the chef repo (chef/chef#15847) and inspec 7.x gems ship no executable;
    # the official knife channel (Workstation 26 natives) needs a licence key
    # at DOWNLOAD time — incompatible with the BYO/air-gap stance. Assert
    # library presence, ruby-loadability, the key-free chef-client binstub,
    # and the POSITIVE absence of knife/inspec. See
    # infra/runner-images/cm-chef/LICENSE-README.md § "The CLI gap".
    smoke_grep "$chef" "chef library gem == $CHEF_BIN_VERSION" "chef \(${CHEF_BIN_VERSION//./\\.}\)" gem list --local '^chef$'
    smoke_grep "$chef" "inspec library gem == $INSPEC_VERSION" "inspec \(${INSPEC_VERSION//./\\.}\)" gem list --local '^inspec$'
    smoke_grep "$chef" "chef + inspec libs load via ruby" "^${CHEF_BIN_VERSION//./\\.} ${INSPEC_VERSION//./\\.}$" \
      sh -c 'ruby -e "require %(chef/version); require %(inspec); print Chef::VERSION, %( ), Gem::Specification.find_by_name(%(inspec)).version, $/"'
    smoke_run    "$chef" "chef-client binstub answers --version (key-free)" \
      sh -c 'chef-client --version 2>/dev/null'
    smoke_run    "$chef" "knife/inspec CLIs absent by design (documented)" \
      sh -c '! command -v knife >/dev/null 2>&1 && ! command -v inspec >/dev/null 2>&1'
    smoke_grep "$chef" "CLI gap disclosed in build provenance" "LIBRARY-ONLY" cat /opt/iacgenie/build-info.txt
    smoke_grep "$chef" "licence dir exists and is EMPTY (BYO)" "^0$" sh -c 'ls -A /etc/chef | wc -l'
    smoke_grep "$chef" "CHEF_LICENSE_PATH advertised"         "^/etc/chef/license\.json$" sh -c 'echo "$CHEF_LICENSE_PATH"'
    smoke_grep "$chef" "inherits base tofu"                   "$TOFU_VERSION" tofu version
  fi

  if ! skip_section "$pup" "cm-puppet"; then
    info "SMOKE — cm-puppet ($pup)"
    smoke_grep "$pup" "bolt == $BOLT_VERSION"                  "$BOLT_VERSION" bolt --version
    smoke_grep "$pup" "puppet-agent == $PUPPET_AGENT_VERSION"  "${PUPPET_AGENT_VERSION%%-*}" /opt/puppetlabs/bin/puppet --version
    smoke_grep "$pup" "runs as uid 1001"                       "^1001$" id -u
    smoke_run    "$pup" "Puppetfile template shipped"          cat /opt/puppet/Puppetfile.template
    smoke_grep "$pup" "inherits base tofu"                    "$TOFU_VERSION" tofu version
  fi

  if ! skip_section "$scan" "scan"; then
    info "SMOKE — scan ($scan)"
    smoke_grep "$scan" "scan venv python == $PYTHON_SCAN_VERSION" \
      "Python $PYTHON_SCAN_VERSION" sh -c '"$SCAN_PYTHON" -VV'
    smoke_run    "$scan" "boto3/requests/tqdm importable (floor 1.42.16)" \
      sh -c '"$SCAN_PYTHON" -c "import boto3,requests,tqdm; assert tuple(map(int,boto3.__version__.split(\".\")[:3]))>=(1,42,16)"'
    smoke_run    "$scan" "vendored aws2tf -h exits 0" \
      sh -c 'cd /workspace && iacgenie-scan -h >/dev/null'
    smoke_run    "$scan" "aws2tf LICENSE + DISCLAIMER shipped" \
      sh -c 'test -s /opt/iacgenie/aws2tf/LICENSE && test -s /opt/iacgenie/aws2tf/DISCLAIMER.md'
    smoke_grep "$scan" "terraform shim discloses OpenTofu" "OpenTofu" terraform version
    smoke_grep "$scan" "shim banner parses as Terraform vX.Y.Z" "^Terraform v[0-9]" sh -c 'terraform version | head -n1'
    smoke_run    "$scan" "converge offline self-test (stubbed engine)" \
      iacgenie-scan-selftest
    smoke_grep "$scan" "inherits base tofu" "$TOFU_VERSION" tofu version
    smoke_grep "$scan" "runs as uid 1001" "^1001$" id -u
  fi

  info "SMOKE — labels"
  if ! skip_section "$base" "labels"; then
    smoke_label "$base" "org.opencontainers.image.version"    "$RUNNER_VERSION"
    smoke_label "$base" "io.iacgenie.runner.role"             "common-base"
    smoke_label "$base" "io.iacgenie.tool.opentofu.version"   "$TOFU_VERSION"
    smoke_label "$base" "io.iacgenie.tool.awscli.version"     "$AWSCLI_VERSION"
    smoke_label "$base" "io.iacgenie.tool.openbao.version"    "$OPENBAO_VERSION"
    smoke_label "$base" "io.iacgenie.tool.conftest.version"   "$CONFTEST_VERSION"
    smoke_label "$base" "io.iacgenie.tool.trivy.version"      "$TRIVY_VERSION"
    smoke_label "$base" "io.iacgenie.tool.checkov.version"    "$CHECKOV_VERSION"
    smoke_label "$base" "io.iacgenie.runner.lineage"           "F1.1"
  fi

  if ! skip_section "$ans" "labels"; then
    smoke_label "$ans"  "io.iacgenie.runner.role"             "cm-ansible"
    smoke_label "$ans"  "io.iacgenie.tool.ansible-core.version" "$ANSIBLE_CORE_VERSION"
    smoke_label "$ans"  "io.iacgenie.tool.ansible-lint.version" "$ANSIBLE_LINT_VERSION"
    smoke_label "$ans"  "io.iacgenie.collection.amazon.aws.version"        "$AMAZON_AWS_COLLECTION_VERSION"
    smoke_label "$ans"  "io.iacgenie.collection.community.general.version" "$COMMUNITY_GENERAL_COLLECTION_VERSION"
    smoke_label "$ans"  "io.iacgenie.collection.ansible.posix.version"     "$ANSIBLE_POSIX_COLLECTION_VERSION"
  fi

  if ! skip_section "$chef" "labels"; then
    smoke_label "$chef" "io.iacgenie.runner.role"             "cm-chef"
    smoke_label "$chef" "io.iacgenie.tool.chef-bin.version"   "$CHEF_BIN_VERSION"
    smoke_label "$chef" "io.iacgenie.tool.inspec.version"     "$INSPEC_VERSION"
    smoke_label "$chef" "io.iacgenie.cli.knife.bundled"       "false"
    smoke_label "$chef" "io.iacgenie.cli.inspec.bundled"      "false"
    smoke_label "$chef" "io.iacgenie.license.mount-point"     "/etc/chef/license.json"
  fi

  if ! skip_section "$pup" "labels"; then
    smoke_label "$pup"  "io.iacgenie.runner.role"             "cm-puppet"
    smoke_label "$pup"  "io.iacgenie.tool.bolt.version"       "$BOLT_VERSION"
    smoke_label "$pup"  "io.iacgenie.tool.puppet-agent.version" "$PUPPET_AGENT_VERSION"
    smoke_label "$pup"  "io.iacgenie.tool.puppet-collection.major" "$PUPPET_AGENT_MAJOR"
  fi

  if ! skip_section "$scan" "labels"; then
    smoke_label "$scan" "io.iacgenie.runner.role"               "scan"
    smoke_label "$scan" "io.iacgenie.runner.lineage"            "F6.2"
    smoke_label "$scan" "io.iacgenie.tool.aws2tf.version"       "$AWS2TF_VERSION"
    smoke_label "$scan" "io.iacgenie.tool.python.version"       "$PYTHON_SCAN_VERSION"
    smoke_label "$scan" "io.iacgenie.tool.boto3.version"        "$BOTO3_VERSION"
    smoke_label "$scan" "io.iacgenie.generator.iteration-support" "until-empty-plan"
  fi

  printf '\n'
  if [[ $SMOKE_FAILURES -gt 0 ]]; then
    err "smoke FAILED: $SMOKE_FAILURES of $SMOKE_CHECKS checks did not pass"
  fi
  info "smoke PASSED — $SMOKE_CHECKS/$SMOKE_CHECKS checks green"
}

# ------------------------------------------------------------------ summaries --
print_summary() {
  info "runner image tags"
  local t
  for t in "${BUILT_TAGS[@]:-}"; do [[ -n "$t" ]] && printf '  %s\n' "$t"; done
  info "label summary (docker image inspect)"
  local img
  for img in "${BUILT_TAGS[@]:-}"; do
    [[ -n "$img" ]] || continue
    printf '  %s\n' "$img"
    docker image inspect "$img" \
      --format '    role={{index .Config.Labels "io.iacgenie.runner.role"}} version={{index .Config.Labels "org.opencontainers.image.version"}}' 2>/dev/null || true
    # (length-guarded: slicing a shorter key would panic the template engine)
    docker image inspect "$img" --format '{{range $k, $v := .Config.Labels}}{{ if gt (len $k) 12 }}{{ if eq (slice $k 0 12) "io.iacgenie." }}    {{$k}}={{$v}}
{{end}}{{end}}{{end}}' 2>/dev/null | LC_ALL=C sort || true
  done
}

# ------------------------------------------------------------------------ main --
main() {
  info "runner version: ${RUNNER_VERSION} | versions file: ${VERSIONS_FILE#$REPO_ROOT/}"
  if [[ $DO_REFRESH -eq 1 ]]; then
    refresh_checksums
  elif [[ ! -s "$CHECKSUMS_FILE" ]]; then
    err "$CHECKSUMS_FILE is missing/empty — run with --refresh-checksums first"
  fi
  check_requirements_pins
  if [[ $SKIP_BUILDS -eq 0 ]]; then
    build_all
    print_summary
  else
    warn "--skip-builds: not building; asserting against existing images"
  fi
  if [[ $DO_SMOKE -eq 1 ]]; then
    run_smoke
  fi
  info "done"
}

main "$@"
