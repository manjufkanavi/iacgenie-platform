# Offline Bundle Builder (F9.1)

Builds a self-contained, air-gap-installable release bundle of the IaCGenie
stack: compose definitions, every container image (`docker save`), SPDX SBOMs
(`syft`), a signed `manifest.json`, `SHA256SUMS` + ed25519 detached signature,
public verification key, and a `bundle.sh` runtime driver
(`verify → load [--registry retag/push] → up → smoke`). Operators get
`QUICKSTART.md` inside the bundle.

Price snapshots travel too (F9.8): the builder fills `prices/` so a disconnected
installation receives real, versioned price data instead of a wall of UNKNOWNs.
See `platform/docs/AIRGAP.md`.

## Layout

| Path                | Role                                                        |
|---------------------|-------------------------------------------------------------|
| `build-bundle.sh`   | Builder — runs on the release host (macOS/Linux)            |
| `selftest.sh`       | End-to-end self-test using a tiny image subset              |
| `assets/bundle.sh.in` | Template for the in-bundle `bundle.sh` (placeholders filled at build time) |
| `assets/install.sh.in` | Template for the in-bundle `install.sh` (F9.2 one-script installer) |
| `assets/QUICKSTART.md` | Operator quick-start shipped inside the bundle           |

Optional companion track: `--helm` also packages `charts/iacgenie` into the
bundle (see “Helm track” below).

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
- `--helm` — package the Kubernetes chart into the bundle (`helm/`)
- `--prices-file PATH` — ship a curated/pre-generated price-snapshot document
- `--skip-prices` — ship no prices (discouraged for air-gap installs)

Output: `dist/iacgenie-bundle-<version>-<os>-<arch>.tar.gz` plus a `.sha256`
sidecar. Publish the tarball checksum and the signer fingerprint through an
out-of-band channel (release announcement), per `QUICKSTART.md`.

### Price snapshots (`prices/`, F9.8)

Produced in this order, first success wins:

1. `--prices-file` — your audited dataset, copied verbatim.
2. Live export — `platform/backend/scripts/export_price_snapshots.py` reading
   `price_snapshots` + `price_terms` from a reachable database (`$DATABASE_URL`
   or `POSTGRES_*` on the builder).
3. `--from-seed` — the compiled-in catalogue, labelled `source: "seed"`
   (approximate list prices, not billing truth).
4. Nothing — warned loudly; the platform falls back to its own catalogue.

Whatever ships is summarised in `manifest.json` under `"prices"` (mode,
`snapshots`, `terms`, `prices_as_of`, `fetched_at`) and covered by
`SHA256SUMS`. On the target host, `./bundle.sh import-prices` (also run at the
end of `./bundle.sh load`) POSTs it to
`POST /api/cost/pricing/import-snapshots` with an admin bearer token.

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

## Installer (`install.sh`, F9.2)

`build-bundle.sh` renders `assets/install.sh.in` into the bundle next to
`bundle.sh`. The installer is the operator-facing entry point for a **fresh**
host and is safe to re-run (it doubles as the upgrade path F9.6 documents):

```
0 verify      bundle.sh verify (checksums + ed25519 + signer fingerprint)
1 preflight   docker/compose v2, host ports parsed from compose/, RAM + disk guidance
2 configure   .env from env.example, openssl-generated secrets, secrets/ + config dirs
3 load        bundle.sh load
4 data layer  postgres, redis, minio, openbao
5 openbao     init + unseal (keys persisted under <data-dir>/openbao-init/)
6 migrate     quiesce app tier -> PRE-UPGRADE DUMP (F9.6) -> one-off
              iacgenie-migrator: alembic upgrade head, gating backend
7 admin       bootstrap admin only while `users` is empty (forced_password_change flag)
8 up + smoke  full stack, then bundle.sh smoke
9 handoff     licence activation URLs + first-run wizard pointer
```

Repo-side wrapper for dev trials (no release cut needed):

```sh
scripts/install.sh --preflight-only          # synthesises a throwaway trial bundle
scripts/install.sh --bundle dist/<bundle>/   # or point at a real bundle/tarball
```

On an UPGRADE the dump under `<data-dir>/backups/pre-upgrade/<stamp>/` is the
downgrade (migrations are forward-only): a failed dump aborts the run before
the migrator starts. Procedure, restore steps and the compatibility grid:
`docs/RUNBOOK-upgrades.md` and `docs/VERSION-COMPAT.md`.

Never target hosts that are already under Ansible management — that estate
keeps Ansible as its source of truth.

## Helm track (`--helm`, F9.3)

`charts/iacgenie` is the second distribution track: same images as the compose
payload, re-pointable through `global.imageRegistry`, with `values-lite.yaml`
(single replica + bundled dependencies) and `values-ha.yaml` (replicas,
anti-affinity, PodDisruptionBudgets, external dependencies) presets. Details:
[`charts/README.md`](../../charts/README.md).

```sh
scripts/bundle/build-bundle.sh --key /secure/release-ed25519.pem --helm
```

adds to the staged bundle (and therefore to `SHA256SUMS`):

| Path | Content |
|---|---|
| `helm/iacgenie-<chartVer>.tgz` | the packaged chart |
| `helm/image-tags.yaml` | values fragment whose repository/tag pairs are **generated from `manifest.json`** |
| `helm/README.md` | copy of `charts/README.md` |

`manifest.json` gains a `helm` block (`chart`, `chart_version`, `image_tags`)
recording the pairing. **Tag single-source rule:** the chart's own tags are
development defaults; the fragment derived from the manifest is what operators
install with, so the two tracks cannot drift:

```sh
helm upgrade --install iacgenie helm/iacgenie-<chartVer>.tgz \
  -f helm/image-tags.yaml --set global.imageRegistry=registry.internal.svc/iacgenie
```

Images that the manifest does not carry (e.g. a filtered `--only` build) are
skipped with a warning and keep the chart default.

## Self-test

Exercises the whole pipeline on a small image subset (alpine/redis/postgres):
build → extract → manifest/list consistency → verify accepts → tamper/corrupt-
sig/embedded-FP rewrite all rejected → `docker load` round-trip → `info` →
`install.sh` read-only modes (`--help`, `--preflight-only`, `--dry-run`,
unknown-flag rejection, and proof that neither mode mutates the bundle).

```sh
bash scripts/bundle/selftest.sh          # needs a reachable docker daemon
SELFTEST_KEEP=1 bash scripts/bundle/selftest.sh   # retain artifacts on failure
SELFTEST_FAST=1 bash scripts/bundle/selftest.sh   # CI-fast subset: skip the
                                                  # docker-load round trip
```

Knobs: `SELFTEST_FAST=1` drops only the load round trip (everything else,
tamper checks included, still runs); `SELFTEST_ONLY='<regex>'` +
`SELFTEST_MIN_IMAGES=N` narrow the image subset for a quicker build.

## Release gate (F9.10)

[`.github/workflows/release-gate.yml`](../../.github/workflows/release-gate.yml)
rebuilds this artifact in CI and drives it along the operator's own path —
`bundle.sh verify` → `load` → `up` → `smoke` — on a runner whose egress is
blocked and **measured** (host probes plus a probe from inside a running
container). Tags and published releases are signed with the release ed25519 key;
dispatch and the weekly soak always use an obvious test key. A sibling job tampers
the payload and demands that `verify` refuse it.

Threat model, defence-in-depth layers, the measured Docker facts behind them
(`internal: true` kills published ports; container egress rides `FORWARD`),
residual risk and the self-hosted fallback are written down in
[`platform/docs/RELEASE-GATE.md`](../../platform/docs/RELEASE-GATE.md). Read it
before treating the word "isolated" as a guarantee.