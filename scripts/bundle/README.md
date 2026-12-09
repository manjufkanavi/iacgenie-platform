# Offline Bundle Builder (F9.1)

Builds a self-contained, air-gap-installable release bundle of the IaCGenie
stack: compose definitions, every container image (`docker save`), SPDX SBOMs
(`syft`), a signed `manifest.json`, `SHA256SUMS` + ed25519 detached signature,
public verification key, and a `bundle.sh` runtime driver
(`verify → load [--registry retag/push] → up → smoke`). Operators get
`QUICKSTART.md` inside the bundle.

## Layout

| Path                | Role                                                        |
|---------------------|-------------------------------------------------------------|
| `build-bundle.sh`   | Builder — runs on the release host (macOS/Linux)            |
| `selftest.sh`       | End-to-end self-test using a tiny image subset              |
| `assets/bundle.sh.in` | Template for the in-bundle `bundle.sh` (placeholders filled at build time) |
| `assets/QUICKSTART.md` | Operator quick-start shipped inside the bundle           |

## Building a release bundle

Builder requirements: `docker`, `openssl` ≥ 3.0 (ed25519), `jq`; optional
`syft` (strongly recommended — production bundles should carry SBOMs).

```sh
# Production: sign with the release ed25519 private key (kept OUTSIDE the repo)
scripts/bundle/build-bundle.sh \
  --key /secure/path/release-ed25519.pem \
  --outdir dist

# Inspect the plan first (no images pulled/saved, nothing written)
scripts/bundle/build-bundle.sh --generate-test-key --dry-run
```

Key flags (full list: `build-bundle.sh --help`):

- `--compose FILE` — repeatable; defaults to `infra/docker-compose/docker-compose.base.yml`
- `--version` / `--commit` — default to `git describe` / `HEAD`
- `--only REGEX` / `--exclude REGEX` — filter image refs
- `--no-compress` — plain `.tar` instead of `.tar.gz`
- `--generate-test-key` — **DEMO ONLY**; ships a throwaway keypair into the bundle
- `--skip-sbom`, `--no-pull`, `--keep-stage`, `--outdir`

Output: `dist/iacgenie-bundle-<version>-<os>-<arch>.tar.gz` plus a `.sha256`
sidecar. Publish the tarball checksum and the signer fingerprint through an
out-of-band channel (release announcement), per `QUICKSTART.md`.

### Architecture caveat

`docker save` captures images for the **builder's** architecture. An arm64 Mac
produces arm64 tars; for linux/amd64 targets pull first
(`docker pull --platform linux/amd64 …`) or build on/through an amd64 host.

### Signing policy

- Real releases: `--key` with an ed25519 private key held in the org's secret
  store (e.g. OpenBao). The private key is **never** placed in the bundle or repo.
- Tests/demos: `--generate-test-key` — obviously labelled, fingerprint check
  still enforced by `bundle.sh verify`.
- `bundle.sh verify` enforces three layers: SHA256SUMS coverage, ed25519
  signature validity, and signer-fingerprint agreement between
  `manifest.json` and the value embedded in `bundle.sh` (anti repack).

## Self-test

Exercises the whole pipeline on a small image subset (alpine/redis/postgres):
build → extract → manifest/list consistency → verify accepts → tamper/corrupt-
sig/embedded-FP rewrite all rejected → `docker load` round-trip → `info`.

```sh
bash scripts/bundle/selftest.sh          # needs a reachable docker daemon
SELFTEST_KEEP=1 bash scripts/bundle/selftest.sh   # retain artifacts on failure
```