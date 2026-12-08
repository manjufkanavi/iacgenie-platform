# Local Dev Stack (Mac / Linux)

How to run the IaCGenie **platform** stack locally with Docker Compose.

The dev stack is scoped to the services `platform/` actually needs:

```
postgres · redis · pgbouncer · minio (+bucket-init client) · openbao ·
keycloak · gitea · iacgenie-backend · iacgenie-celery-worker · iacgenie-floci ·
iacgenie-frontend
```

(LightSerp, resume-platform, n8n, monitoring, security scanners and the
Cloudflare tunnel are **not** part of the local dev stack.)

## Single source of truth

All compose topology lives in `infra/docker-compose/`:

```
infra/docker-compose/
├── docker-compose.base.yml                          # canonical service topology
├── configs/dev/                                     # dev config templates seeded by run_local.sh
└── environments/
    ├── dev/
    │   ├── docker-compose.override.yml             # dev parameters
    │   └── .env.example                            # dev variable template
    └── prod/
        ├── docker-compose.override.yml            # prod parameters
        └── .env.example                           # prod variable template
```

There is no `docker-compose-local.yml` — `platform/run_local.sh` and the root
`Makefile` compose the base + dev override + dev `.env` for you.

## Quick start

```bash
# 1. Create the dev env file (first run only)
cp infra/docker-compose/environments/dev/.env.example \
   infra/docker-compose/environments/dev/.env
chmod 600 infra/docker-compose/environments/dev/.env
# review and adjust the values (usernames, ports, paths).
# On a workstation point the dirs at your home, e.g.:
#   IACGENIE_DATA_DIR=$HOME/.iacgenie/dev/data
#   IACGENIE_CONFIG_DIR=$HOME/.iacgenie/dev/config
#   IACGENIE_SECRETS_DIR=$HOME/.iacgenie/dev/secrets

# 2. Start the stack (everything below is automatic — see "What `up` does")
./platform/run_local.sh up
# or: make dev-up

# 3. Health-check everything
./platform/run_local.sh verify
# or: make dev-verify

# 4. (Optional) Seed dummy data (users, MinIO artifacts, Keycloak realm)
./scripts/seed-dev-data.sh
# or: make dev-seed
```

## What `run_local.sh up` does automatically

No manual provisioning is needed on a fresh checkout:

1. **Env file** — creates `environments/dev/.env` from `.env.example` if missing.
2. **Configs** — seeds `openbao-dev.hcl` + injector service-map JSON into
   `${IACGENIE_CONFIG_DIR}/openbao/`, creates keycloak/gitea config dirs.
3. **Secrets** — generates deterministic local-dev secret files
   (`keycloak_admin_password`, `keycloak_db_password`, `iacgenie_jwt_secret`)
   under `${IACGENIE_SECRETS_DIR}` if absent. *(Never do this for prod.)*
4. **OpenBao** — waits for the API, runs `bao operator init` (single-share
   Shamir) if uninitialized, and unseals it. Unseal key + root token persist
   under `${IACGENIE_DATA_DIR}/openbao-init/` so restarts stay unsealed.
5. **Databases** — `scripts/provision-dev-dbs.sh` idempotently creates the
   `gitea` role + database (postgres only auto-initializes on an *empty* data
   dir, so roles added later would otherwise never exist).
6. **Host uid/gid** — exports `HOST_UID`/`HOST_GID` so openbao runs as the
   host user (macOS forbids chown-ing bind mounts to another uid without root).

## Commands

| Command | Description |
|---------|-------------|
| `./platform/run_local.sh up [svc...]` | Start the stack (or selected services) incl. auto-provisioning |
| `./platform/run_local.sh down` | Stop the stack (keeps data) |
| `./platform/run_local.sh restart [svc...]` | Restart services |
| `./platform/run_local.sh logs [svc...] [-f]` | Tail logs |
| `./platform/run_local.sh ps` | Show service status |
| `./platform/run_local.sh verify` | Health-check all services (containers + localhost ports) |
| `./platform/run_local.sh seed` | Seed dev data (delegates to `scripts/seed-dev-data.sh`) |
| `make dev-up / dev-down / dev-logs / dev-ps / dev-verify / dev-seed` | Same via the root Makefile |

## Services & localhost endpoints

| Service | URL | Notes |
|---------|-----|-------|
| PostgreSQL | `127.0.0.1:5432` | user/pass/db from the dev `.env` (default db: `iacgenie`) |
| PgBouncer | `127.0.0.1:6432` | transaction-pooled postgres |
| Redis | `127.0.0.1:6379` | password-protected |
| MinIO (S3 API) | `127.0.0.1:9000` | default bucket: `iacgenie` (image: `pgsty/silo`) |
| MinIO console | `http://127.0.0.1:9001` | |
| OpenBao | `http://127.0.0.1:8200` | auto-initialized + unsealed by `up` |
| Keycloak | `http://127.0.0.1:8083` | admin console at `/admin/`; realm: `iacgenie` |
| Gitea | `http://127.0.0.1:3000` | ssh on `:2222` |
| IaCGenie frontend | `http://127.0.0.1:3002` | nginx SPA; proxies `/api/` → backend |
| IaCGenie backend | `http://127.0.0.1:3003` | FastAPI; health at **`/api/health`** |
| IaCGenie celery worker | — (no published ports) | Consumes Redis queues `generations` + `pipeline_phases` (`celery -A celery_worker:celery_app worker -c 2`); shares the workspace/plugin-cache volumes with the backend |
| Floci (AWS emulator) | `http://127.0.0.1:4566` | Local AWS emulator for **simulated `tofu apply`** (VFY-3.1); dev-profile only — see below |

(Host ports are overridable per environment via the dev `.env`.)

### Persistent volumes: sandboxes + plugin cache (VFY-0.2)

`iacgenie-backend` and `iacgenie-celery-worker` both mount two named volumes
(declared in `docker-compose.base.yml` with pinned `name:`):

| Volume | Mount point | Env var | Purpose |
|--------|-------------|---------|---------|
| `iacgenie_workspaces` | `/workspace/sandboxes` | `WORKSPACE_ROOT` | per-session codegen sandboxes (generated `.tf` files, tofu state/plans) |
| `iacgenie_plugin_cache` | `/tf-plugin-cache` | `TF_PLUGIN_CACHE_DIR` | OpenTofu provider plugin cache — providers download once, then get reused |

These are Docker **named volumes**, not tmpfs: their content **survives
container restarts and recreation** (`docker compose up -d --force-recreate`,
image upgrades). They are only removed by `docker compose down -v` or an
explicit volume prune. Because backend and worker share the volumes, a
sandbox generated by the API is visible to the worker (and vice versa) when
`tofu` runs.

The worker consumes the Celery queues `generations` and `pipeline_phases` from
Redis and publishes no host ports. Its healthcheck is `celery inspect ping`
against the broker.

A one-shot **`iacgenie-workspace-init`** container (alpine, runs as root,
`restart: no`) chowns both volumes to the non-root `appuser` (uid/gid 999)
before backend/worker start — Docker creates fresh named volumes `root:root
0755`, which the non-root app could not otherwise write to. Backend and worker
`depends_on` it with `service_completed_successfully`. Override its image via
`ALPINE_IMAGE` (default `alpine:latest`).

### Simulated-apply substrate: Floci AWS emulator (VFY-3.1)

`iacgenie-floci` runs **[Floci](https://github.com/floci-io/floci)** — a free,
open-source local AWS emulator (drop-in LocalStack replacement) — the substrate
for the **simulated `tofu apply`** stage described in
`docs/TOFU_VERIFY_LOOP_PLAN.md` §6. Real AWS wire protocols, no credentials,
no cloud contact; anything an apply "creates" lives only on your machine.

| Property | Value |
|----------|-------|
| Service / container | `iacgenie-floci` / `iacgenie_floci` |
| Image | `floci/floci:2.6.0` — **pinned release tag** (override via `FLOCI_IMAGE`; never `:latest` in templates) |
| Endpoint | `127.0.0.1:${FLOCI_PORT:-4566}` (loopback-only) · in-network: `http://iacgenie-floci:4566` (`FLOCI_ENDPOINT`) |
| Activation | compose `profiles: [dev]` + `COMPOSE_PROFILES=dev` in the dev `.env` — **dormant in prod** deployments |
| Feature flag | `IACGENIE_SIM_ENABLED` (plumbed into backend + celery worker; default `false`, dev `.env` sets `true`). Gates the backend sim endpoints — consumption lands in VFY-3.2 |
| Storage | `FLOCI_STORAGE_MODE=persistent` (default here) journals emulated state to `/app/data` on the named volume `iacgenie_floci_data`; verified to survive `--force-recreate`. Set `memory` for a fully disposable emulator |
| Healthcheck | pure-bash `/dev/tcp` probe of `/_localstack/health` (expects HTTP 200). The native image ships bash but **no** wget/curl/python3/nc/grep, so the probe uses only bash builtins — and `$$` escapes compose interpolation inside the test script |
| Capabilities | `cap_drop: ALL` + `cap_add: SYS_CHROOT, SETGID, SETUID` — the entrypoint drops root→uid 1001 via GNU `chroot --userspec`; without those caps the container crash-loops (`Operation not permitted`) |
| Restart | `unless-stopped` |

**Emulation coverage limits** (why the plan defines three simulation profiles):

- ✅ Verified for simulation: **S3, DynamoDB, SQS, SNS, SSM** (plus the rest of
  the LocalStack-parity API surface floci serves — IAM, SecretsManager-class,
  API GW, etc.).
- ❌ Not reliable for simulation: **EKS, VPC, ELB** (and friends). Stacks of
  that class must use the `plan-only` profile (full-fidelity `tofu plan`, no
  apply) per `TOFU_VERIFY_LOOP_PLAN.md` §6.
- ⚠️ Lambda/EC2/RDS "real Docker" emulation needs a docker socket, which is
  deliberately **not** mounted — expect benign
  `DockerUnavailableException ... Docker daemon is unreachable` WARNs in
  `iacgenie_floci` logs. Irrelevant for the S3-class services above.

Credentials: floci accepts **any** access key/secret (the `test`/`test`
convention). Never point real cloud credentials at it, and never let real
credentials reach the tofu runner during simulation.

Smoke test (run from the backend container, which bundles the `minio` S3
client):

```bash
docker exec -i iacgenie_backend python3 - <<'PY'
from minio import Minio
c = Minio("iacgenie-floci:4566", access_key="***", secret_key="***",
          region="us-east-1", secure=False)
c.make_bucket("vfy-smoke")                       # CreateBucket
print([b.name for b in c.list_buckets()])       # ListBuckets
list(c.list_objects("vfy-smoke"))               # HeadBucket-equivalent
c.remove_bucket("vfy-smoke")                    # cleanup
PY
```

Ansible parity: the service, volume, and flag plumbing are mirrored in
`infra/ansible/roles/docker-compose-generator/templates/docker-compose.yml.j2`
(SSOT for deployed infra) with resource defaults `floci` in the role's
`defaults/main.yml`.

### Port 8000 is reserved (Splash)

The backend container listens on **8010** internally (baked into the image via
`platform/backend/.env`) because host `:8000` is reserved by the local Splash
LLM server. Compose maps `127.0.0.1:3003 → container:8010`, and the frontend
nginx proxies `/api/` to `iacgenie-backend:8010`. **Do not** move the backend
onto 8000 — it will collide with Splash.

## Building the backend image

The backend image must be built with **`platform/backend/` as the build
context** (the Dockerfile copies `requirements.txt` and `start.py` relative to
it; the repo-root `platform/requirements.txt` is a stale decoy):

```bash
cd platform/backend
docker build -t iacgenie-backend:latest -f Dockerfile .
```

Then `./platform/run_local.sh up` picks it up. (Frontend image likewise:
`cd platform && docker build -t iacgenie-frontend:latest -f frontend/Dockerfile .`)

## Seed data

`scripts/seed-dev-data.sh` is idempotent and does three things:

1. **PostgreSQL** — inserts three dummy users (`alice@example.com`,
   `bob@example.com`, `carol@example.com`; password: `password`) via `psql`.
2. **MinIO** — ensures the bucket exists and uploads `hello.txt` + `seed.md`
   sample artifacts.
3. **Keycloak** — creates the `iacgenie` realm, the `iacgenie-platform`
   client, and matching realm users via the Admin REST API.

It reads credentials from the dev `.env` and requires the stack to already be
running.

## Host paths (data / config / secrets)

The `.env` file defines where persistent state lives:

| Variable | Meaning |
|----------|---------|
| `IACGENIE_DATA_DIR` | persistent state (postgres, redis, minio, openbao-init, ...) |
| `IACGENIE_CONFIG_DIR` | service config files (openbao hcl, injector JSON, ...) |
| `IACGENIE_SECRETS_DIR` | file-based secrets mounted read-only |

The tracked `.env.example` templates point at canonical Linux paths; on a
workstation, edit your local `.env` to match (e.g.
`IACGENIE_DATA_DIR=$HOME/.iacgenie/dev/data`). Data lives under
`IACGENIE_DATA_DIR` and survives `down`; wiping the directory resets state.

## Troubleshooting

- **"Docker daemon is not reachable"** — start Docker Desktop / OrbStack, then
  retry `./platform/run_local.sh up`.
- **A port is already taken** — change the host port in the dev `.env`
  (e.g. `POSTGRES_PORT`, `MINIO_API_PORT`). Remember `:8000` belongs to Splash.
- **Backend `/api/health` shows `database: disconnected`** — the backend reads
  `POSTGRES_HOST`/`REDIS_HOST` env vars; ensure `config/database.py` keeps
  `load_dotenv(..., override=False)` so compose values win over the baked `.env`.
- **Gitea "password authentication failed"** — run `./scripts/provision-dev-dbs.sh`
  (or just re-run `up`; it provisions automatically).
- **OpenBao sealed** — re-run `./platform/run_local.sh up`; it unseals with the
  persisted key in `${IACGENIE_DATA_DIR}/openbao-init/`.
- **Service unhealthy** — `./platform/run_local.sh logs <service>` or
  `make dev-logs` and inspect the output.
- **Celery worker unhealthy** — check
  `./platform/run_local.sh logs iacgenie-celery-worker`; the healthcheck is
  `celery inspect ping` via the Redis broker, so a red worker usually means
  Redis is unreachable or the worker crashed on import.