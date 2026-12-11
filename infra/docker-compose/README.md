# IaCGenie Platform — Docker Compose

## Single source of truth

All Docker Compose topology lives in exactly two layers:

```
infra/docker-compose/
├── docker-compose.base.yml              # canonical service topology (edit here)
├── environments/
│   ├── dev/
│   │   ├── docker-compose.override.yml # dev parameters
│   │   └── .env.example              # dev variable template (copy to .env)
│   └── prod/
│       ├── docker-compose.override.yml # prod parameters
│       └── .env.example             # prod variable template (copy to .env)
```

The five legacy files (`docker-compose-unified.yml`, `docker-compose-iacgenie.yml`,
`docker-compose-lightsrp.yml`, `docker-compose-monitoring.yml[.j2]`,
`docker-compose-newvm.yml`) and the root-level `infra/docker-compose-iacgenie.yml`
have been **removed** in Phase 0. Their contents were consolidated into the
base + overrides above, with the following fixes:

- **Self-referential env vars fixed** — e.g. `REDIS_PASSWORD_FILE` previously
  expanded to `/run/secrets/lightserp_redis_password${REDIS_PASSWORD}`; it is now
  a plain secret path, and the value comes from the mounted secret file.
- **Volume typo fixed** — `openbao-appprope` → the approle volume is now
  declared correctly (and file-based secrets replaced the ad-hoc volume).
- **Undefined secrets fixed** — all `secrets:` entries are declared at the top
  level of the base file, sourced from `${IACGENIE_SECRETS_DIR}`.
- **No hardcoded host paths** — every bind mount derives from
  `${IACGENIE_DATA_DIR}`, `${IACGENIE_CONFIG_DIR}`, `${IACGENIE_SECRETS_DIR}`
  (defaults shown below; override per environment).
- **No inline credentials** — `.env.monitoring` (which contained a committed
  Grafana password) was deleted; the secret must be rotated on the VM.

### One exception: CI harness fragments

`ci/` holds fragments that are **never** part of a deployment or of a shipped
bundle. Today it contains exactly one file,
`ci/docker-compose.zz-release-gate-isolation.yml`, which the release gate
(card F9.10) copies into an extracted bundle at run time to pin
`pull_policy: missing` on every service and mark the tofu runner plane
`internal: true`. It changes how far the stack may reach and nothing else; the
threat model behind it is `platform/docs/RELEASE-GATE.md`.

## Services (dev profile additions)

The base file defines the full core platform topology plus dev-profile services
activated via `COMPOSE_PROFILES=dev` in the environment `.env`:

- `iacgenie-floci` — local AWS emulator (VFY-3.1, simulated-apply substrate).
- `iacgenie-diagrammer` + `iacgenie-splash-proxy` (T2) — self-hosted
  next-ai-draw-io fork as the diagram-generation sidecar (`127.0.0.1:6002`),
  pointed at the host Splash server (`:8000`) through an nginx Host-header
  workaround proxy. The diagrammer image is built from the pinned fork ref by
  `infra/docker-compose/build/diagrammer/Dockerfile` (built on first
  `platform/run_local.sh up` if missing); state lives in the named volume
  `iacgenie_diagrammer_data`. Both peers sit on the dedicated
  `iacgenie-diagram-net` segment. Dormant in prod (no `COMPOSE_PROFILES`).

## Usage

```bash
cd infra/docker-compose

# 1. Create the env file from the template and fill in secrets
cp environments/<dev|prod>/.env.example environments/<dev|prod>/.env
chmod 600 environments/<dev|prod>/.env

# 2. Preview the fully merged config
docker compose \
  -f docker-compose.base.yml \
  -f environments/<env>/docker-compose.override.yml \
  --env-file environments/<env>/.env config

# 3. Deploy
docker compose \
  -f docker-compose.base.yml \
  -f environments/<env>/docker-compose.override.yml \
  --env-file environments/<env>/.env up -d
```

## Variable conventions

| Variable | Default | Purpose |
|----------|---------|---------|
| `IACGENIE_DATA_DIR` | `/home/mkanavi/docker/iacgenie/data` | persistent state (postgres, redis, minio, ...) |
| `IACGENIE_CONFIG_DIR` | `/home/mkanavi/docker/iacgenie/config` | service config files (prometheus, loki, ...) |
| `IACGENIE_SECRETS_DIR` | `/home/mkanavi/docker/iacgenie/secrets` | file-based secrets mounted read-only |

All `*_PASSWORD`, `*_SECRET`, `*_USER` values are **required** (`${VAR:?...}`)
and must come from the environment file — never hardcode them here.