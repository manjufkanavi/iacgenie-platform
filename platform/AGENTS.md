# IaCGenie AI — Project Context

## Project Overview
SaaS platform that translates natural language prompts into deployable Terraform, Docker, and Kubernetes configurations using AI.

## Tech Stack
- **Backend:** Python (FastAPI) + Node.js (API layer)
- **Frontend:** React/Next.js dashboard
- **Database:** PostgreSQL (with authentication)
- **Auth:** JWT-based, GitHub integration
- **AI Models:** Google Gemini, Mistral, Claude, OpenAI (multi-model)
- **Infrastructure:** Docker, Terraform
- **Hosting:** AWS/GCP (multi-cloud)
- **Monitoring:** Netdata

## Key Features
- AI-powered infrastructure code generation
- Multi-cloud support (AWS, GCP, Azure)
- Modular monolith architecture
- Comprehensive workflow orchestration
- Enterprise-grade security
- Terraform, Docker, K8s output
- GitHub integration for direct deployment

## Current State
**Active** — Production-ready features implemented. All 11 infrastructure services unified on `newvm` (192.168.0.118) via single `docker-compose-unified.yml`.

## Infrastructure (newvm — 192.168.0.118)

### Unified Docker Stack (11 services)
| Service | Container Name | Bind Mount Path |
|---------|---------------|-----------------|
| PostgreSQL | `iacgenie-postgres` | `postgres_data` → `/var/lib/postgresql/data` |
| Redis | `iacgenie-redis` | `redis_data` → `/data/redis` |
| MinIO | `iacgenie-minio` | `minio_data` → `/data/minio` |
| Keycloak | `iacgenie-keycloak` | `keycloak_data` → `/opt/keycloak/data` |
| OpenBao | `iacgenie-openbao` | `openbao_data` → `/openbao/data` |
| NSQD | `iacgenie-nsqd` | In-memory (stateless) |
| SearXNG | `iacgenie-searxng` | `searxng-settings.yml` → `/etc/searxng/settings.yml` |
| Gitea | `iacgenie-gitea` | `gitea_data` → `/data/gitea` |
| LightSerp API | `iacgenie-lightserp-api` | Stateless (container image) |
| LightSerp WebUI | `iacgenie-lightserp-webui` | Stateless (container image) |
| PageZen | `iacgenie-pagezen` | Stateless (container image) |

### Nginx Reverse Proxy
- `gitea.iacgenie.com` → `localhost:3000`
- `iacgenie.iacgenie.com` → `localhost:8000`
- `keycloak.iacgenie.com` → `localhost:3070` (proxy) + `localhost:3070/auth` (auth)
- `lightserp.iacgenie.com` → `localhost:3071` (API) + `localhost:3070` (WebUI)

### Systemd Services
- `lightserp.service` → `docker-compose-unified.yml up -d` (restarts all 11 services)
- `cloudflared-tunnel.service` → Cloudflare Tunnel (exposes all services externally)

### Monitoring
- Prometheus: `iacgenie_prometheus` at `/home/mkanavi/docker/iacgenie/prometheus_data`
- Alertmanager: configured via `alertmanager.yml` + `iacgenie_rules.yml`

### Configuration Import
All infra configs are synced to local Git repos:
- `iacgenie/infra/` → docker-compose, nginx configs, systemd units, prometheus config
- `LightSerp/infra/` → docker-compose, keycloak setup scripts, nginx proxy config

### Credentials
- `.env` files are committed with `[REDACTED]` values for all secrets
- Real credentials remain only on VM (`/home/mkanavi/docker/iacgenie/.env`)

### Daily Sync
- Cron job `972ba9024229` runs at 21:00 daily to backup config changes to git

## Important Paths
- `src/` — Python backend (FastAPI)
- `server/` — Node.js API layer
- `frontend/` — React dashboard
- `docs/` — Full architectural documentation
- `docker/` — Container configs
- `infra/` — Terraform modules

## Verify Loop (VFY initiative) — architecture as shipped (2026-12-09)

The OpenTofu verify → self-repair → simulated-apply loop is **implemented and verified**.
Normative sources: `docs/GENERATOR_TOFU_FLOW_SPEC.md` (UX contract) and
`docs/TOFU_VERIFY_LOOP_PLAN.md` (architecture/contracts, status IMPLEMENTED). Ledger:
`docs/CHANGELOG-VFY.md`. Runtime: `platform/docs/DEV-STACK.md`.

- **Single surface.** The Generator screen's Monaco workspace (`/generator`) is the ONLY
  surface for `fmt / init / validate / plan / apply`. `/tofu-workbench` is **RETIRED** —
  the route redirects to `/generator` (`routes/RetiredRouteRedirects.tsx`, replace
  semantics); `pages/TofuWorkbenchPage.tsx` is deleted. Never document or propose a
  standalone tofu screen as current.
- **Ownership meta (GT-2).** `.iacgenie-tofu.json` is written at workflow start, granting
  the originating user access to the generated session (fixes 403 on freshly generated
  sessions). Authorization falls back to project edit permissions.
- **Error handling (GT-3).** Every non-2xx surfaces visibly: 403/404/409 banners with
  server detail, stage-chip error panels, and **Fix with AI** pre-fills the prompt bar
  *with the failing stage name* (stage context). Downstream stages invalidate on failure;
  a fresh plan sha re-locks Apply.
- **Execution.** Argv-only `TofuRunner` (no shells, closed command set, per-stage
  timeouts) runs in the backend (inline) or the hardened `iacgenie-tofu-runner` sidecar
  (HTTP, `X-Sidecar-Token`). Simulated apply targets **Floci only** (`:4566`), gated by
  `IACGENIE_SIM_ENABLED` + an approved plan sha256 (409 otherwise), watermarked SIMULATED,
  with retention/auto-destroy (`SIM_RETENTION_HOURS`).
- **GEN-BUG `d5c23f2`.** CODING-leg revival (LLM-proxy path, logging correlation, session
  terminal-state propagation) — regression-checked clean in VFY-4.2.

### Contributor rules (verify surface — do not weaken)

1. **Argv-only exec.** OpenTofu is always spawned via `asyncio.create_subprocess_exec`
   with an explicit argv list. No `shell=True`, no `sh -c`, no command-string wrappers —
   anywhere in the tofu path (this killed the old `sh -c` git-push pattern).
2. **One engine, one behaviour.** Two transports (`inline` / `sidecar` via
   `TOFU_RUNNER_MODE`), one `TofuRunner` interface, identical `StageResult`s. Behaviour
   must never diverge between modes; the engine is **OpenTofu** (`tofu` v1.12.5) — never
   introduce `hashicorp/terraform` binaries or docker-spawn format/validate paths.
3. **Sim honesty gate.** Apply is simulated against Floci and nothing else. No real-cloud
   credentials ever reach the runner; SIMULATED labelling is mandatory in every UI slot
   and log/banner; unsupported resources are reported as "skipped (not emulated)", never
   silently dropped; no doc/UI copy may imply a real cloud apply happened.
4. **Fail loudly.** Stage failures travel in the response body (`ok=false` + diagnostics);
   never synthesize success. UI must not swallow non-2xx responses.

## Rules for Agents
- AI model prompts must be safe — no injection attacks
- Generated infrastructure must pass `terraform validate` and `docker build`
- Multi-model output must be normalized to a common schema
- GitHub integration must use OAuth tokens (never user tokens in DB)
- All user data encrypted at rest (AES-256)
- JWT tokens must have short expiration + refresh tokens
- API endpoints must rate-limit per user
- Phase priorities: Model integration → Validation → UX improvements → Multi-cloud

## Agent Permissions
- **developer:** Full write access to src/, server/, frontend/
- **architect:** Review all AI prompt and infrastructure generation changes
- **tester:** Run pytest, validate generated Terraform/Docker configs
- **devops:** Docker builds, AWS/GCP deployment, Netdata monitoring
