# IaCGenie Offline Bundle — Quickstart

This tarball is a complete, self-contained deployment: compose definition,
every container image, SBOMs, and cryptographic attestation. It works on a
host with **no internet access**.

## Contents

| Path | Purpose |
|---|---|
| `bundle.sh` | Runtime driver: `verify` → `load` → `up` → `smoke` |
| `install.sh` | One-script installer: preflight → secrets → OpenBao → migrations → admin → smoke |
| `compose/` | Docker Compose definition(s) for the stack |
| `images/*.tar.gz` | All stack images (`docker save`; load with `docker load`) |
| `sbom/*.spdx.json` | SPDX SBOM per image (generated with syft) |
| `env.example` | Environment template — copy to `.env` and fill in secrets |
| `prices/price-snapshots.json` | Versioned AWS price snapshots (F9.8) — the OFFLINE price source for air-gapped installs; imported by `bundle.sh import-prices` |
| `manifest.json` | Version, git commit, image IDs/digests, signer fingerprint |
| `images.list` | One image reference per line |
| `SHA256SUMS` / `SHA256SUMS.sig` | Checksums + ed25519 detached signature |
| `keys/signer-public.pem` | Public key used to verify the signature |
| `helm/` | *(only when built with `--helm`)* packaged chart + `image-tags.yaml` derived from `manifest.json` — see `helm/README.md` |

## 0. Preferred path: `./install.sh`

On a **fresh** host, let the installer drive everything:

```sh
./install.sh --preflight-only     # 1. look first: docker/compose/ports/RAM/disk
./install.sh                      # 2. do it (asks before changing anything)
./install.sh --dry-run            # (alternative) print the plan, change nothing
```

Ordered steps — every one of them idempotent:

| Step | What happens |
|---|---|
| 0 `verify` | `bundle.sh verify`: checksums + ed25519 signature + signer fingerprint |
| 1 `preflight` | docker + compose v2, host-port availability (parsed from `compose/`), RAM ≥ ~4 GiB and disk ≥ bundle×2 + growth guidance |
| 2 `configure` | `.env` from `env.example`, `openssl rand` secrets for every required credential, `IACGENIE_{DATA,CONFIG,SECRETS}_DIR` scaffolding, compose `secrets:` files (0600) |
| 3 `load` | `bundle.sh load` — every bundled image into the local daemon |
| 4 data layer | `postgres`, `redis`, `minio`, `openbao` start first |
| 5 `openbao` | init + unseal; unseal key and root token persisted under `<data-dir>/openbao-init/` (**back these up**) |
| 6 `migrate` | one-off `iacgenie-migrator` service runs `alembic upgrade head` and **gates the backend** (a half-migrated schema can never be served) |
| 7 `admin` | bootstrap admin created **only while the `users` table is empty**, with `forced_password_change` recorded in `users.metadata` |
| 8 `up` + `smoke` | full stack, then `bundle.sh smoke` |
| 9 handoff | license activation URLs + the first-run wizard pointer (printed at the end) |

Useful flags: `--data-dir/--config-dir/--secrets-dir`, `--env-file`,
`--admin-email`, `--license-file <issuer.pem>`, `--skip-load`, `--skip-migrate`,
`--skip-smoke`, `--no-bootstrap-admin`, `--allow-port-conflicts`,
`--strict-resources`, `-y`.

**Re-running is safe and is the upgrade path.** The installer never rotates a
secret it did not create, skips the admin when users already exist, and replays
migrations idempotently. Take a database dump before upgrading (see
`docs/RUNBOOK-upgrades.md` in the release docs).

Scope guard: **fresh installs only.** Hosts already managed by Ansible stay on
Ansible — never point this script at a live estate host.

After the run:

- bootstrap credentials: printed once and stored in `<data-dir>/bootstrap-admin.txt` (delete after first login)
- OpenBao root token / unseal key: `<data-dir>/openbao-init/`
- licence state (instance id + grant): named volume `iacgenie_license_state`

## Manual path (equivalent, step by step)

Use these when you want control over each stage — `install.sh` automates exactly
this sequence.

### 1. Verify authenticity (ALWAYS first)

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

### 2. Load images

```sh
./bundle.sh load                      # docker load into the local daemon
# — or — mirror into your own registry first:
./bundle.sh load --registry registry.internal.corp/iacgenie
```

With `--registry`, each image is retagged as `<registry>/<repo-path>:<tag>`
(registry domains like `quay.io`/`ghcr.io` are stripped from the source ref)
and pushed. Point your compose env at the mirrored refs afterwards if you do
not want to load locally.

`load` also imports the bundled **price snapshots** (`prices/`) into the running
backend — the offline counterpart of downloading prices. It needs an admin
bearer token, so on a first install (stack not up yet) it will report that and
you can retry later:

```sh
IACGENIE_ADMIN_TOKEN=<admin-jwt> ./bundle.sh import-prices
```

Set `AIRGAP_MODE=true` in `.env` on a disconnected host: the platform then
refuses every external price fetch and `POST /api/cost/pricing/refresh` answers
409 by design. Refresh procedure + staleness warnings: `platform/docs/AIRGAP.md`.

### 3. Configure and start

```sh
cp env.example .env    # EDIT ME: passwords, JWT secret, URLs, Keycloak/OpenBao settings
./bundle.sh up         # docker compose up -d --pull never
```

### 4. Smoke test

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
- **Ports already in use** → `./install.sh --preflight-only` lists every
  collision together with the owning process/container; then adjust the
  matching `*_PORT` variable in `.env` (or pass `--allow-port-conflicts` if the
  listener is benign).
- **Migration gate failed** → the stack intentionally stays down. Read
  `docker compose logs iacgenie-migrator`; migrations are forward-only, so
  restore your pre-upgrade dump rather than editing schemas by hand.
- **Upgrading** → unpack the new bundle and re-run `./install.sh`. It
  detects the existing install, stops the app tier, dumps the database under
  `<data-dir>/backups/pre-upgrade/<stamp>/`, then migrates. That dump is the
  downgrade; procedure in `docs/RUNBOOK-upgrades.md`.
- **First-run provisioning** (OpenBao init/unseal, `alembic upgrade head` behind
  the migrator gate, bootstrap admin) is performed by `install.sh`;
  `bundle.sh up` starts the containers mechanically and assumes `.env` is final.
- **Cost panels are all UNKNOWN / "prices stale"** → no snapshot was imported, or the
  imported one is old. Check `GET /api/cost/prices-status` (`freshness.stale`,
  `freshness.prices_as_of`) and re-run `./bundle.sh import-prices` with a newer
  document. Never treat an unknown price as `$0`.
- **Licence activation** → sign in as the bootstrap admin, then
  `GET /api/license/binding-request` → send the `instance_id` to your vendor →
  `POST /api/license/activate`. Community installs stay functional (warn-only)
  without a grant. Complete the first-run wizard on the dashboard afterwards.