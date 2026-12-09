# IaCGenie Offline Bundle — Quickstart

This tarball is a complete, self-contained deployment: compose definition,
every container image, SBOMs, and cryptographic attestation. It works on a
host with **no internet access**.

## Contents

| Path | Purpose |
|---|---|
| `bundle.sh` | Runtime driver: `verify` → `load` → `up` → `smoke` |
| `compose/` | Docker Compose definition(s) for the stack |
| `images/*.tar.gz` | All stack images (`docker save`; load with `docker load`) |
| `sbom/*.spdx.json` | SPDX SBOM per image (generated with syft) |
| `env.example` | Environment template — copy to `.env` and fill in secrets |
| `manifest.json` | Version, git commit, image IDs/digests, signer fingerprint |
| `images.list` | One image reference per line |
| `SHA256SUMS` / `SHA256SUMS.sig` | Checksums + ed25519 detached signature |
| `keys/signer-public.pem` | Public key used to verify the signature |

## 1. Verify authenticity (ALWAYS first)

Compare the tarball's own checksum against the value published on the release
page, then unpack and verify contents:

```sh
sha256sum -c iacgenie-bundle-*.tar.gz.sha256
tar -xzf iacgenie-bundle-*.tar.gz && cd <extracted-dir>
./bundle.sh verify
```

`verify` checks: every file against `SHA256SUMS`, the ed25519 signature over
those checksums, and that the public key's fingerprint matches both
`manifest.json` and the value baked into `bundle.sh`. **Do not proceed if any
step fails.** Cross-check the signer fingerprint against the official release
announcement before trusting a brand-new bundle.

## 2. Load images

```sh
./bundle.sh load                      # docker load into the local daemon
# — or — mirror into your own registry first:
./bundle.sh load --registry registry.internal.corp/iacgenie
```

With `--registry`, each image is retagged as `<registry>/<repo-path>:<tag>`
(registry domains like `quay.io`/`ghcr.io` are stripped from the source ref)
and pushed. Point your compose env at the mirrored refs afterwards if you do
not want to load locally.

## 3. Configure and start

```sh
cp env.example .env    # EDIT ME: passwords, JWT secret, URLs, Keycloak/OpenBao settings
./bundle.sh up         # docker compose up -d --pull never
```

## 4. Smoke test

```sh
./bundle.sh smoke
```

Checks the backend health endpoint (default `http://127.0.0.1:3003/api/health`,
honouring `IACGENIE_BACKEND_PORT` from `.env`) and the frontend (default
`http://127.0.0.1:3002/`), then prints the compose service summary.
Overrides: `SMOKE_BACKEND_URL`, `SMOKE_FRONTEND_URL`, `SMOKE_TIMEOUT` (seconds).

## Troubleshooting

- **`verify` fails** → corrupt transfer or tampering. Re-download; contact the
  release publisher if the checksum matches theirs but verify still fails.
- **`load` fails on an archive** → the tar may be truncated; re-copy the
  tarball and re-verify.
- **Ports already in use** → adjust the `*_PORT` variables in `.env`.
- **First-run provisioning** (database migrations, Keycloak realm import,
  OpenBao init/unseal, bootstrap admin) is driven by `install.sh` in the full
  release; `bundle.sh up` starts the containers mechanically.