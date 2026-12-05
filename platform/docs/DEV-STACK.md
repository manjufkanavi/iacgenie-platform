# Local Dev Stack (Mac / Linux)

How to run the IaCGenie platform stack locally with Docker Compose.

## Single source of truth

All compose topology lives in `infra/docker-compose/`:

```
infra/docker-compose/
├── docker-compose.base.yml                          # canonical service topology
├── environments/
│   ├── dev/
│   │   ├── docker-compose.override.yml               # dev parameters
│   │   └── .env.example                           # dev variable template
│   └── prod/
│       ├── docker-compose.override.yml               # prod parameters
│       └── .env.example                          # prod variable template
```

There is no `docker-compose-local.yml` — `platform/run_local.sh` and the root
`Makefile` compose the base + dev override + dev `.env` for you.

## Quick start

```bash
# 1. Create the dev env file (first run only)
cp infra/docker-compose/environments/dev/.env.example \
   infra/docker-compose/environments/dev/.env
chmod 600 infra/docker-compose/environments/dev/.env
# review and adjust the values (usernames, ports, paths)

# 2. Start the stack
./platform/run_local.sh up
# or: make dev-up

# 3. Health-check everything
./platform/run_local.sh verify
# or: make dev-verify

# 4. Seed dummy data (users, MinIO artifacts, Keycloak realm)
./scripts/seed-dev-data.sh
# or: make dev-seed
```

## Commands

| Command | Description |
|---------|-------------|
| `./platform/run_local.sh up [svc...]` | Start the stack (or selected services) |
| `./platform/run_local.sh down` | Stop the stack (keeps volumes) |
| `./platform/run_local.sh restart [svc...]` | Restart services |
| `./platform/run_local.sh logs [svc...] [-f]` | Tail logs |
| `./platform/run_local.sh ps` | Show service status |
| `./platform/run_local.sh verify` | Health-check all services (containers + localhost ports) |
| `./platform/run_local.sh seed` | Seed dev data (delegates to `scripts/seed-dev-data.sh`) |
| `make dev-verify` / `make dev-seed` | Same via the root Makefile |

## Services & localhost endpoints

| Service | URL | Notes |
|---------|-----|-------|
| PostgreSQL | `127.0.0.1:5432` | user/pass/db from the dev `.env` (default db: `iacgenie`) |
| Redis | `127.0.0.1:6379` | |
| MinIO (S3 API) | `127.0.0.1:9000` | default bucket: `iacgenie` |
| MinIO console | `http://127.0.0.1:9001` | |
| Keycloak | `http://127.0.0.1:8083` | admin console at `/admin/`; realm: `iacgenie` |
| Gitea | `http://127.0.0.1:3000` | |
| OpenBao | `127.0.0.1:8200` | |
| IaCGenie backend | `http://127.0.0.1:3003` | FastAPI, health at `/health` |
| IaCGenie frontend | `http://127.0.0.1:3002` | |

(Host ports are overridable per environment via the dev `.env`.)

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
| `IACGENIE_DATA_DIR` | persistent state (postgres, redis, minio, ...) |
| `IACGENIE_CONFIG_DIR` | service config files (prometheus, loki, ...) |
| `IACGENIE_SECRETS_DIR` | file-based secrets mounted read-only |

The tracked `.env.example` templates point at canonical Linux paths; on a
workstation, edit your local `.env` to match (e.g.
`IACGENIE_DATA_DIR=$HOME/.iacgenie/dev/data`). Volumes live under
`IACGENIE_DATA_DIR` and survive `down`; `down -v` wipes them.

## Troubleshooting

- **"Docker daemon is not reachable"** — start Docker Desktop / OrbStack, then
  retry `./platform/run_local.sh up`.
- **A port is already taken** — change the host port in the dev `.env`
  (e.g. `POSTGRES_PORT`, `MINIO_API_PORT`).
- **Service unhealthy** — `./platform/run_local.sh logs <service>` or
  `make dev-logs` and inspect the output.