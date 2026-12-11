# Local Dev Stack (Mac / Linux)

How to run the IaCGenie **platform** stack locally with Docker Compose.

The dev stack is scoped to the services `platform/` actually needs:

```
postgres · redis · pgbouncer · minio (+bucket-init client) · openbao ·
keycloak · gitea · iacgenie-backend · iacgenie-celery-worker ·
iacgenie-tofu-runner · iacgenie-floci · iacgenie-frontend
(+ one-shot iacgenie-workspace-init)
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
| IaCGenie tofu-runner (sidecar) | — (no published ports; in-network `:8080`) | Dedicated OpenTofu execution sidecar (VFY-2.1): same backend image (tofu v1.12.5), hardened (non-root uid 999, read-only rootfs, `cap_drop: ALL`, no docker socket), on the segmented `iacgenie-runner-net` with only backend + floci as peers; `/health` healthcheck |
| Floci (AWS emulator) | `http://127.0.0.1:4566` | Local AWS emulator for **simulated `tofu apply`** (VFY-3.1); dev-profile only — see below |
| IaCGenie diagrammer (sidecar) | `http://127.0.0.1:6002` | Self-hosted next-ai-draw-io fork powering the AI diagram gate (`platform/docs/DIAGRAM-GATE.md`); loopback-only editor UI + generation API; image `iacgenie-diagrammer:t1` built by `run_local.sh` from the pinned fork ref (`infra/docker-compose/build/diagrammer/Dockerfile`, `DIAGRAMMER_REF`) when the tag is absent; dev-profile only (`COMPOSE_PROFILES=dev`) |
| IaCGenie splash proxy (sidecar) | — (no published ports; in-network `:8000`) | nginx shim that rewrites `Host` → `127.0.0.1:8000` so the diagrammer can reach Splash (Splash 403s `host.docker.internal`); no image build (`nginx:alpine`); dev-profile only |

(Host ports are overridable per environment via the dev `.env`.)

### Persistent volumes: sandboxes + plugin cache (VFY-0.2)

`iacgenie-backend` and `iacgenie-celery-worker` both mount two named volumes,
and `iacgenie-backend` alone mounts a third (all declared in
`docker-compose.base.yml` with pinned `name:`):

| Volume | Mount point | Env var | Purpose |
|--------|-------------|---------|---------|
| `iacgenie_workspaces` | `/workspace/sandboxes` | `WORKSPACE_ROOT` | per-session codegen sandboxes (generated `.tf` files, tofu state/plans) |
| `iacgenie_plugin_cache` | `/tf-plugin-cache` | `TF_PLUGIN_CACHE_DIR` | OpenTofu provider plugin cache — providers download once, then get reused |
| `iacgenie_license_state` | `/app/data/licenses` | `LICENSE_STATE_DIR` | F9.4 licensing state (`instance.id` + `license.lic`) — **losing the instance id orphans every issued grant**, so it must survive recreation |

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
| Feature flag | `IACGENIE_SIM_ENABLED` (plumbed into backend + celery worker; default `false`, dev `.env` sets `true`). Gates the sim endpoints and the apply guard (`services/sim_profiles.py::sim_enabled`) — shipped in VFY-3.2/3.3 |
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

### OpenTofu verify loop: services, env flags, stage-run workflow (VFY initiative)

The platform's verify loop (real `tofu fmt/init/validate/plan` + **simulated** `apply`
against Floci) is documented end-to-end in `docs/TOFU_VERIFY_LOOP_PLAN.md` (architecture +
contracts) and `docs/GENERATOR_TOFU_FLOW_SPEC.md` (**normative** UX contract: the Generator
screen's Monaco workspace is the ONLY surface for these stages — `/tofu-workbench` is
retired and redirects to `/generator`). Operations view: `docs/CHANGELOG-VFY.md`.

**Who runs what.**

- `iacgenie-backend` — FastAPI; exposes `/api/tofu/{session_id}/{fmt|init|validate|plan|apply|destroy}`
  plus `/status`, `/plan`, `/plan/approve`, `/plan/revoke` (contract: `TOFU_VERIFY_LOOP_PLAN.md` §4.1).
- `iacgenie-celery-worker` — autonomous orchestrator legs (queue `pipeline_phases`), including the
  LLM self-repair loop on stage failures.
- `iacgenie-tofu-runner` — dedicated sidecar that actually spawns the `tofu` binary (VFY-2.1).
  Same image as the backend; runs `services/tofu_runner_sidecar.py` on in-network `:8080`;
  hardened: non-root (uid/gid 999), `read_only: true` rootfs (tmpfs `/tmp` 50 m),
  `cap_drop: ALL`, `no-new-privileges`, no docker socket, cpu/mem/pids limits, and placed on
  the **segmented** `iacgenie-runner-net` (peers: backend + floci only — VFY-4.1).
- `iacgenie-floci` — simulated-apply substrate (section above).
- `iacgenie-workspace-init` — one-shot chown of the shared volumes (section above).

**Environment flags (backend / worker / sidecar).** All plumbed in
`infra/docker-compose/docker-compose.base.yml`; tunables in the environment `.env`
(template: `environments/dev/.env.example`):

| Var | Default | Set on | Meaning |
|-----|---------|--------|---------|
| `TOFU_RUNNER_MODE` | `inline` | sidecar (forced `inline`); backend defaults to `inline`, override to `sidecar` to route stage exec over HTTP to the runner container | Selects the TofuRunner transport. Two transports, **one interface** — both return identical `StageResult`s; behaviour must never diverge |
| `TOFU_SIDECAR_URL` | `http://iacgenie-tofu-runner:8080` | backend (when in sidecar mode) | Address of the runner sidecar RPC endpoint |
| `TOFU_SIDECAR_TOKEN` | *(unset)* | backend + worker + sidecar | Shared secret sent as `X-Sidecar-Token` on every sidecar call; the sidecar rejects mismatches when set (VFY-4.1). Leave unset only on isolated dev nets (it warns) |
| `WORKSPACE_ROOT` | `/workspace/sandboxes` | backend + worker + sidecar | Per-session sandbox root (volume `iacgenie_workspaces`) |
| `TF_PLUGIN_CACHE_DIR` | `/tf-plugin-cache` | backend + worker + sidecar | Provider plugin cache (volume `iacgenie_plugin_cache`) — providers download once, reused across recreates |
| `TMPDIR` | `/workspace/sandboxes/_tmp` | backend + worker + sidecar | Disk-backed staging for provider installs — the 50 m tmpfs `/tmp` cannot hold the ~650 MB AWS provider unpack (ENOSPC kills `tofu init`, VFY-2.2) |
| `IACGENIE_SIM_ENABLED` | `false` (dev `.env`: `true`) | backend + worker | Gates sim endpoints + the apply guard; **without it, simulated apply refuses** |
| `FLOCI_ENDPOINT` | `http://iacgenie-floci:4566` | backend + worker | In-network Floci address used by the sim transformer/provider overrides |
| `SIM_RETENTION_HOURS` | `4` | backend + worker | How long simulated applies are retained before auto-`destroy` (VFY-3.3 lifecycle) |
| `SIM_GC_INTERVAL_SECONDS` | `60` | backend + worker | Sweeper cadence for expired simulations |
| `LICENSE_PUBLIC_KEY` | `./data/licenses/license-public.pem` | backend | Path to the issuer's Ed25519 public key (inline PEM/base64 also accepted); bind-mounted read-only inside the state volume — a missing file degrades to "activations unsupported", never a failed boot (F9.4) |
| `LICENSE_READ_ONLY_UNTIL_ACTIVATED` | `false` | backend | `true` answers mutations with 403 `LICENSING_REQUIRED` while unlicensed/expired; the default stays warn-only so a community install is never bricked (F9.4) |
| `LICENSE_STATE_DIR` | `/app/data/licenses` | backend | Where `instance.id` + `license.lic` live (volume `iacgenie_license_state`) (F9.4) |

**Stage-run workflow (what happens per stage click / orchestrator pass).**

1. UI (Generator surface only) delta-flushes changed buffers (`buildDeltaPayload`) then
   `POST /api/tofu/<sid>/<stage>`; files are written into `$WORKSPACE_ROOT/<sid>` **before**
   the stage executes (traversal-guarded).
2. Authorization: session ownership meta `<root>/<sid>/.iacgenie-tofu.json` (written at
   workflow start — GT-2) or project edit permission; otherwise **403**.
3. The runner spawns tofu **argv-only** (no shell, closed command set, per-stage wall-clock
   timeout) in the session dir with the sanitized env + plugin cache; result is a structured
   `StageResult` (exit code, stdout/stderr tails, parsed diagnostics, durations) persisted to
   `tofu_runs` (+ `tofu_artifacts` for plans/state/logs in MinIO) and audited.
4. Failures feed the LLM self-repair loop (≤3 attempts/stage, ≤6/session; identical
   diagnostics twice → escalate to human review). UI shows chips/markers/Problems pane and
   offers **Fix with AI** with stage context.
5. `plan` parses `tofu show -json`, archives artifacts, publishes `plan_ready`; `apply` is
   **gated** on an approval bound to the semantic plan sha256 (else **409**) and executes
   against Floci only when `IACGENIE_SIM_ENABLED=true` — always labelled **SIMULATED**;
   retention/auto-destroy via `SIM_RETENTION_HOURS` + sweeper.

**Observability (VFY-4.2).** Prometheus families `tofu_stage_duration_seconds{stage,outcome}`,
`repair_loops_total{stage,resolved}`, `sim_apply_total{outcome}`, `sim_destroy_total{outcome}`
are scraped from the public `GET /api/metrics`. OTel tracing is **opt-in** via
`OTEL_EXPORTER_OTLP_ENDPOINT` (unset ⇒ spans are not exported; no collector spam). A nightly
GitHub Actions job (`.github/workflows/nightly-tofu-compat.yml`, 03:30 UTC) smoke-tests tofu
v1.12.5 + `floci/floci:2.6.0` (pinned identical to this dev stack) via
`platform/backend/tests/fixtures/compat_smoke`.

### Port 8000 is reserved (Splash)

The backend container listens on **8010** internally (baked into the image via
`platform/backend/.env`) because host `:8000` is reserved by the local Splash
LLM server. Compose maps `127.0.0.1:3003 → container:8010`, and the frontend
nginx proxies `/api/` to `iacgenie-backend:8010`. **Do not** move the backend
onto 8000 — it will collide with Splash.

### Local LLM endpoints

The dev stack ships **no** model server and passes no LLM environment through
compose: which model answers a generation is per-project database state edited
under Settings → **AI Models** (`/settings/model-config`). Day-to-day on a
workstation that means Splash on `:8000` (relay it for containers with
`scripts/dev/splash_relay.py`, see above) or an LM Studio / Ollama server on
`:1234` / `:11434`.

Production-grade hosting — vLLM on Linux+CUDA, Ollama, sizing, VRAM tiers,
weight downloads with checksum verification and the browser-side health probe —
is documented in **[`platform/docs/LLM-HOSTING.md`](LLM-HOSTING.md)**. Nothing
there changes this dev stack; it is the same OpenAI-compatible contract, reached
at a different `base_url`.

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
- **Sidecar RPC rejected (`X-Sidecar-Token` mismatch)** — `TOFU_SIDECAR_TOKEN` must be
  identical on backend, worker and `iacgenie-tofu-runner` (dev `.env`); after changing it,
  recreate all three. Logs: `./platform/run_local.sh logs iacgenie_tofu_runner`.
- **`tofu init` dies with ENOSPC / "no space left"** — provider installs stage under
  `TMPDIR`; ensure it points at the disk-backed workspace volume
  (`/workspace/sandboxes/_tmp`), not the 50 m tmpfs `/tmp` (VFY-2.2).
- **Simulated apply refused (409 / sim guard)** — check `IACGENIE_SIM_ENABLED=true` in the
  dev `.env` (backend **and** worker), that `iacgenie_floci` is up (requires
  `COMPOSE_PROFILES=dev`), and that a plan is approved for the current plan sha256.
- **Providers re-download constantly** — the `iacgenie_plugin_cache` volume is missing or
  not shared; backend, worker and sidecar must all mount it at `TF_PLUGIN_CACHE_DIR`.
- **Model pill red / “Cannot reach …”** — the probe runs in the *browser* against
  `GET <base_url>/models`; confirm the endpoint answers from your machine
  (`curl -sS <base_url>/models`) and that the address is not a loopback belonging
  to another host. Details: `platform/docs/LLM-HOSTING.md` §7.
- **Metrics look empty** — `GET /api/metrics` only reflects activity since process start;
  trigger a stage run and re-scrape. Tracing spans are opt-in
  (`OTEL_EXPORTER_OTLP_ENDPOINT` unset ⇒ none exported — that is intended, not a fault).
