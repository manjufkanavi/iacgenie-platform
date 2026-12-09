#!/usr/bin/env bash
# =============================================================================
# IaCGenie offline bundle builder self-test — F9.1
#
# End-to-end exercise of scripts/bundle/build-bundle.sh together with the
# generated bundle.sh runtime driver, using a deliberately SMALL image set
# (alpine / redis / postgres) so the run finishes fast.
#
# Proves:
#   * build-bundle.sh emits exactly ONE signed tarball + .sha256 sidecar and
#     the sidecar checksum validates
#   * the tarball unpacks to the documented layout
#   * manifest.json agrees with the payload (scalar fields, image entries,
#     referenced files exist on disk)
#   * images.list stays in sync with manifest.images
#   * bundle.sh verify ACCEPTS a fresh bundle and REJECTS:
#       - a tampered payload file        (checksum drift)
#       - a corrupt ed25519 signature    (bad SHA256SUMS.sig)
#       - a rewritten EMBEDDED_FP        (anti repack guard in bundle.sh)
#   * reg_retag() maps refs onto a mirror registry as documented
#   * bundle.sh load really loads every archived image (daemon permitting)
#   * bundle.sh info reports the bundle version
#
# Usage : bash scripts/bundle/selftest.sh   (works from any cwd)
# Env   : SELFTEST_BUILD_TIMEOUT=900  cap for the build step (needs timeout/gtimeout)
#         SELFTEST_KEEP=1             keep $WORK even on success
# Exit  : 0 => SELFTEST PASSED, 1 => failures listed on stderr
# =============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$SCRIPT_DIR/../.." && pwd)"
BUILD_SH="$REPO/scripts/bundle/build-bundle.sh"

VERSION="0.0.0-selftest"
COMMIT_ID="selftest123"
ONLY_REGEX='^((alpine|redis|postgres)[/:])'
MIN_IMAGES=3
BUILD_TIMEOUT="${SELFTEST_BUILD_TIMEOUT:-900}"

REQUIRED_ENTRIES=(
  bundle.sh
  manifest.json
  SHA256SUMS
  SHA256SUMS.sig
  keys/signer-public.pem
  images.list
  compose
  images
  env.example
  docs/QUICKSTART.md
)

# ---------------------------------------------------------------- bookkeeping --
CHECKS=0
FAILURES=()

die()  { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
step() { printf '\n==> %s\n' "$*"; }
pass() { CHECKS=$((CHECKS + 1)); printf 'PASS %s\n' "$*"; }
fail() { CHECKS=$((CHECKS + 1)); FAILURES+=("$*"); printf 'FAIL %s\n' "$*"; }

# check <desc> <command...> — run a command, record PASS/FAIL (terse output)
check() {
  local desc="$1"; shift
  local out rc=0
  out="$("$@" 2>&1)" || rc=$?
  if (( rc == 0 )); then
    pass "$desc"
  else
    fail "$desc (rc=$rc)"
    [[ -n "$out" ]] && printf '%s\n' "$out" | tail -5 | sed 's/^/      | /'
  fi
  return 0
}

# expect_fail <desc> <command...> — negative test: command MUST fail
expect_fail() {
  local desc="$1"; shift
  local out rc=0
  out="$("$@" 2>&1)" || rc=$?
  if (( rc == 0 )); then
    fail "$desc (command unexpectedly succeeded)"
  else
    pass "$desc"
  fi
  return 0
}

# ------------------------------------------------------------------ scratchpad --
WORK=""
cleanup() {
  local rc=$?
  if [[ -n "$WORK" && -d "$WORK" ]]; then
    if (( rc == 0 )) || [[ "${SELFTEST_KEEP:-0}" == "1" ]]; then
      rm -rf "$WORK"
    else
      printf '\nARTIFACTS RETAINED FOR INSPECTION: %s\n' "$WORK" >&2
    fi
  fi
}
trap cleanup EXIT

# --------------------------------------------------------------- prerequisites --
step "PRECONDITIONS"
(( BASH_VERSINFO[0] >= 4 )) || die "bash >= 4 required (running $BASH_VERSION)"
for bin in docker openssl jq tar; do
  command -v "$bin" >/dev/null 2>&1 || die "required tool missing on this host: $bin"
done
[[ -x "$BUILD_SH" || -f "$BUILD_SH" ]] || die "bundle builder not found: $BUILD_SH"
[[ -f "$REPO/scripts/bundle/assets/bundle.sh.in" ]] || die "bundle.sh template missing"
docker info >/dev/null 2>&1 || die "docker daemon is not reachable (start Docker/colima and retry)"
printf 'PASS prerequisites: docker, openssl, jq, tar, bash %s, builder present\n' "$BASH_VERSION"
CHECKS=$((CHECKS + 1))

if command -v sha256sum >/dev/null 2>&1; then
  SUMCMD=(sha256sum)
elif command -v shasum >/dev/null 2>&1; then
  SUMCMD=(shasum -a 256)
else
  die "neither sha256sum nor shasum is available"
fi

# runner for the build step: bound the wall clock if coreutils timeout exists
RUNNER=()
if command -v timeout >/dev/null 2>&1; then
  RUNNER=(timeout "$BUILD_TIMEOUT")
elif command -v gtimeout >/dev/null 2>&1; then
  RUNNER=(gtimeout "$BUILD_TIMEOUT")
else
  printf 'NOTE no timeout/gtimeout on PATH — build step runs uncapped\n'
fi

# how to launch the builder: honour the exec bit when present, otherwise run it
# through bash (usable on checkouts where file modes were lost)
BUILD_INVOCATION=()
if [[ -x "$BUILD_SH" ]]; then
  BUILD_INVOCATION=("$BUILD_SH")
else
  BUILD_INVOCATION=(bash "$BUILD_SH")
  printf 'NOTE %s is not executable — invoking it via bash\n' "$(basename "$BUILD_SH")"
fi

WORK="$(mktemp -d "${TMPDIR:-/tmp}/iacgenie-selftest.XXXXXX")"
OUT="$WORK/out"
X="$WORK/x"
PRISTINE="$WORK/pristine"
mkdir -p "$OUT" "$X" "$PRISTINE"

# =========================================================== 1) BUILD ==========
step "STEP BUILD"
BUILD_LOG="$WORK/build.log"
if "${RUNNER[@]+"${RUNNER[@]}"}" "${BUILD_INVOCATION[@]}" \
     --generate-test-key --skip-sbom \
     --only "$ONLY_REGEX" \
     --outdir "$OUT" \
     --version "$VERSION" --commit "$COMMIT_ID" \
     >"$BUILD_LOG" 2>&1; then
  pass "build-bundle.sh completed"
else
  rc=$?
  printf 'BUILD FAILED (rc=%s) — last 60 lines of %s:\n' "$rc" "$BUILD_LOG" >&2
  tail -60 "$BUILD_LOG" >&2 || true
  exit 1
fi

shopt -s nullglob
TARBALLS=( "$OUT"/iacgenie-bundle-"$VERSION"-*.tar.gz )
shopt -u nullglob
check "exactly one tarball produced" test "${#TARBALLS[@]}" -eq 1
((${#TARBALLS[@]} >= 1)) || { printf 'no tarball in %s\n' "$OUT" >&2; exit 1; }
TB="${TARBALLS[0]}"
SIDECAR="$TB.sha256"
check "sha256 sidecar present alongside tarball" test -f "$SIDECAR"
_sidecar_ok() { ( cd "$OUT" && "${SUMCMD[@]}" -c "$(basename "$SIDECAR")" ); }
check "sidecar checksum validates (${SUMCMD[0]} -c)" _sidecar_ok

# ========================================================= 2) EXTRACT ==========
step "STEP EXTRACT"
check "tarball extracts cleanly" tar -xzf "$TB" -C "$X"
for entry in "${REQUIRED_ENTRIES[@]}"; do
  check "layout contains $entry" test -e "$X/$entry"
done

# pristine copies live OUTSIDE the verified tree so they cannot affect sums
cp "$X/images.list"     "$PRISTINE/images.list"
cp "$X/SHA256SUMS.sig"  "$PRISTINE/SHA256SUMS.sig"
cp "$X/bundle.sh"       "$PRISTINE/bundle.sh"
_pristine_ok() { [[ -f "$PRISTINE/images.list" && -f "$PRISTINE/SHA256SUMS.sig" && -f "$PRISTINE/bundle.sh" ]]; }
check "pristine snapshots taken (images.list, SHA256SUMS.sig, bundle.sh)" _pristine_ok

MANIFEST="$X/manifest.json"
IMAGELIST="$X/images.list"
BUNDLERUN="$X/bundle.sh"

# ======================================================= 3) ASSERTIONS ========
step "ASSERTIONS"

# (a) manifest scalars ---------------------------------------------------------
check "manifest.version == $VERSION" \
  jq -e --arg v "$VERSION" '.version == $v' "$MANIFEST"
check "manifest.commit == $COMMIT_ID" \
  jq -e --arg c "$COMMIT_ID" '.commit == $c' "$MANIFEST"
check "manifest.schema == 1" \
  jq -e '.schema == 1' "$MANIFEST"
check "manifest.signature.algorithm == ed25519" \
  jq -e '.signature.algorithm == "ed25519"' "$MANIFEST"
check "manifest.images length >= $MIN_IMAGES" \
  jq -e --argjson min "$MIN_IMAGES" '(.images | length) >= $min' "$MANIFEST"

_manifest_fields_ok() {
  jq -e '(.images | length) > 0
         and (.images | all(.[]; ((.image_id // "") | length) > 0
                                 and ((.file // "") | length) > 0))' \
     "$MANIFEST" >/dev/null
}
check "every image entry has non-empty image_id and file" _manifest_fields_ok

_manifest_files_exist() {
  local f
  while IFS= read -r f; do
    [[ -n "$f" && -f "$X/$f" ]] || return 1
  done < <(jq -r '.images[].file' "$MANIFEST")
}
check "every manifest image file exists on disk" _manifest_files_exist

# (b) images.list <-> manifest ------------------------------------------------
_img_count_matches() {
  local listed declared
  listed="$(awk 'NF { n++ } END { print n + 0 }' "$IMAGELIST")"
  declared="$(jq '(.images | length)' "$MANIFEST")"
  [[ "$listed" -ge "$MIN_IMAGES" && "$listed" -eq "$declared" ]]
}
check "images.list line count == manifest .images|length" _img_count_matches

# (c) happy-path verify --------------------------------------------------------
check "./bundle.sh verify succeeds on the fresh bundle" "$BUNDLERUN" verify

# (d) tamper detection ---------------------------------------------------------
printf 'T' >> "$IMAGELIST"
expect_fail "./bundle.sh verify REJECTS a tampered images.list" "$BUNDLERUN" verify
cp "$PRISTINE/images.list" "$IMAGELIST"
check "./bundle.sh verify passes again after restoring images.list" "$BUNDLERUN" verify

# (e) broken signature ---------------------------------------------------------
head -c 64 /dev/urandom > "$X/SHA256SUMS.sig"
check "SHA256SUMS.sig replaced with 64 random bytes" test "$(wc -c < "$X/SHA256SUMS.sig" | tr -d ' ')" -eq 64
expect_fail "./bundle.sh verify REJECTS a bogus ed25519 signature" "$BUNDLERUN" verify
cp "$PRISTINE/SHA256SUMS.sig" "$X/SHA256SUMS.sig"
check "./bundle.sh verify passes again after restoring SHA256SUMS.sig" "$BUNDLERUN" verify

# (f) embedded fingerprint guard ----------------------------------------------
sed 's/^EMBEDDED_FP=.*/EMBEDDED_FP="AA:BB"/' "$PRISTINE/bundle.sh" > "$X/bundle.sh.tampered" \
  && mv "$X/bundle.sh.tampered" "$BUNDLERUN" \
  && chmod +x "$BUNDLERUN"
check "EMBEDDED_FP rewritten to AA:BB in bundle.sh" grep -qx 'EMBEDDED_FP="AA:BB"' "$BUNDLERUN"
expect_fail "./bundle.sh verify REJECTS a rewritten EMBEDDED_FP" "$BUNDLERUN" verify
cp "$PRISTINE/bundle.sh" "$BUNDLERUN"
chmod +x "$BUNDLERUN"
check "./bundle.sh verify passes again after restoring bundle.sh" "$BUNDLERUN" verify

# (g) reg_retag unit checks ----------------------------------------------------
_reg_block="$(sed -n '/^reg_retag()/,/^}/p' "$BUNDLERUN")"
if [[ -n "$_reg_block" ]]; then
  # shellcheck disable=SC2086
  eval "$_reg_block"
  check "reg_retag() extracted from bundle.sh" test -n "$_reg_block"
else
  fail "reg_retag() not found in bundle.sh"
fi

# Exact-match unit checks: the mirrored ref must equal the expected value
# character for character (source host stripped, repository path preserved,
# tag kept or defaulted to latest).
_reg_case() { # <ref> <registry> <expected> -> echoes diagnostics on mismatch
  local got want
  got="$(reg_retag "$1" "$2")"
  want="$3"
  if [[ "$got" == "$want" ]]; then
    return 0
  fi
  printf 'got "%s", expected "%s"' "$got" "$want"
  return 1
}
_reg_checks_done=0
while IFS='|' read -r _ref _reg _want; do
  [[ -z "$_ref" ]] && continue
  diag="$(_reg_case "$_ref" "$_reg" "$_want")" && rc=0 || rc=$?
  if (( rc == 0 )); then
    [[ -n "$diag" ]] && printf 'NOTE %s\n' "$diag"
    pass "reg_retag $_ref $_reg -> $_want"
  else
    fail "reg_retag $_ref $_reg -> $_want ($diag)"
  fi
  _reg_checks_done=$((_reg_checks_done + 1))
done <<'CASES'
postgres:15-alpine|reg.local/ns|reg.local/ns/postgres:15-alpine
quay.io/keycloak/keycloak:26.0|reg.local|reg.local/keycloak/keycloak:26.0
ghcr.io/org/app|reg.local/x/|reg.local/x/org/app:latest
localhost:5000/foo/bar:v1|mirror.io|mirror.io/foo/bar:v1
CASES
check "all 4 reg_retag cases evaluated" test "$_reg_checks_done" -eq 4

# (h) load (daemon permitting) -------------------------------------------------
if docker info >/dev/null 2>&1; then
  LOAD_LOG="$WORK/load.log"
  lrc=0
  ( cd "$X" && ./bundle.sh load ) >"$LOAD_LOG" 2>&1 || lrc=$?
  declared_total="$(jq '(.images | length)' "$MANIFEST")"
  summary_line="$(grep -E '^Loaded [0-9]+/[0-9]+ images' "$LOAD_LOG" | tail -1 || true)"
  if [[ -n "$summary_line" ]]; then
    _counts="${summary_line#Loaded }"
    loaded_n="${_counts%%/*}"
    total_n="${_counts#*/}"; total_n="${total_n%% *}"
  else
    loaded_n="-1"; total_n="-1"
  fi
  _load_ok() {
    (( lrc == 0 )) && [[ "$loaded_n" == "$total_n" && "$total_n" == "$declared_total" ]]
  }
  if _load_ok; then
    pass "./bundle.sh load reports Loaded $loaded_n/$total_n images (matches images.list)"
  else
    fail "./bundle.sh load reported Loaded $loaded_n/$total_n (wanted $declared_total/$declared_total, rc=$lrc)"
    tail -10 "$LOAD_LOG" | sed 's/^/      | /'
  fi
  while IFS= read -r _ref; do
    [[ -z "$_ref" ]] && continue
    docker rmi "$_ref" >/dev/null 2>&1 || true
  done < "$PRISTINE/images.list"
  pass "loaded refs cleaned up with docker rmi (errors ignored)"
else
  printf 'SKIP load/up checks: docker daemon unreachable\n'
fi

# (i) info ---------------------------------------------------------------------
INFO_LOG="$WORK/info.log"
irc=0
( cd "$X" && ./bundle.sh info ) >"$INFO_LOG" 2>&1 || irc=$?
check "./bundle.sh info exits 0" test "$irc" -eq 0
check "./bundle.sh info prints version $VERSION" grep -q "$VERSION" "$INFO_LOG"

# ============================================================== 4) SUMMARY ====
step "SUMMARY"
if (( ${#FAILURES[@]} == 0 )); then
  printf 'SELFTEST PASSED (%d checks)\n' "$CHECKS"
  exit 0
fi
printf 'SELFTEST FAILED — %d of %d checks failed:\n' "${#FAILURES[@]}" "$CHECKS" >&2
for f in "${FAILURES[@]}"; do printf '  - %s\n' "$f" >&2; done
exit 1
