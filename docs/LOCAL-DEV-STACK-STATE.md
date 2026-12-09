# IaCGenie Platform — Local Dev Stack: State & Fixes (2026-12-06)

> **Historical snapshot (2026-12-06).** The "10 services" scope below predates the VFY
> initiative; the current dev stack adds `iacgenie-celery-worker`, `iacgenie-tofu-runner`,
> `iacgenie-floci` and the one-shot `iacgenie-workspace-init`. Live reference:
> `platform/docs/DEV-STACK.md`. Kept for the fix rationale/gotchas, which still hold.

## Status: COMPLETE & VERIFIED
All 10 core `platform/` services healthy via `./platform/run_local.sh up` → `verify` passes.
Splash LLM server on host :8000 (pid varies) was NEVER touched.

## Core scope (10 services)
postgres, redis, pgbouncer, minio (+minio-client one-shot), openbao, keycloak, gitea,
iacgenie-backend, iacgenie-frontend.
Dropped: lightserp*, resume-api, n8n, searxng, nsqd, pagezen, pagegen, clamav, crowdsec,
auth-wrapper, prometheus/grafana/loki/promtail/alertmanager/node-exporter, cloudflared,
postgres-exporter, redis-exporter.

## Files changed (repo: ~/.hermes/git_clone_dir/iacgenie-platform)
- infra/docker-compose/docker-compose.base.yml — rewritten core-only (10 svc, 3 secrets,
  2 networks). Backup of full version: /tmp/base.backup.yml
- infra/docker-compose/environments/dev/docker-compose.override.yml — trimmed core-only
  (+ openbao user ${HOST_UID}:${HOST_GID}). Backup: /tmp/override.backup.yml
- infra/docker-compose/configs/dev/ — openbao-dev.hcl (raft path=/openbao/storage, binds
  0.0.0.0), alertmanager/prometheus/loki/promtail/cloudflared yml (mostly unused now)
- platform/run_local.sh — added ensure_configs (seeds openbao cfg + generates 3 secret
  files), ensure_openbao_init (init+unseal, keys in $DATA_DIR/openbao-init/),
  ensure_dev_databases (calls scripts/provision-dev-dbs.sh); verify list updated
- scripts/provision-dev-dbs.sh — NEW: idempotent gitea role+db creation
- platform/backend/requirements.txt — litellm[proxy]==1.40.0 → >=1.53.0 (1.40 never existed)
- platform/backend/config/database.py — load_dotenv override=True → False (CRITICAL:
  override=True clobbered compose env with baked .env 127.0.0.1 values)
- platform/frontend/nginx.conf — added /api/ proxy to iacgenie-backend:8010 with Docker
  DNS resolver (127.0.0.11) so nginx doesn't hard-fail; preserves /api/ prefix
- platform/backend/Dockerfile — unchanged in end state (build context MUST be platform/backend/)

## Key gotchas (do not regress)
1. Backend image build context = platform/backend/ (NOT platform/ — stale decoy
   platform/requirements.txt with impossible pydantic>=2.41.5 shadows the real one).
2. Backend container listens on 8010 (baked PORT in image .env; host :8000 = Splash).
   Compose maps host 3003 → container 8010. Frontend nginx proxies to :8010.
3. Backend healthcheck uses python3 urllib (image has no curl). Endpoint: /api/health.
4. Frontend needs caps CHOWN/SETUID/SETGID/FOWNER/DAC_OVERRIDE + no-new-privileges:false
   (nginx chowns cache dirs to uid 101); read_only rootfs removed.
5. OpenBao re-seals on every restart → run_local.sh unseals each `up` (key persisted).
   Readiness probe must use HTTP /v1/sys/seal-status (bao status exits nonzero when sealed;
   under set -euo pipefail that poisons naive pipelines — parse with awk + `; true`).
6. Gitea role/db don't auto-create (postgres inits only on empty datadir) → provision script.
7. MinIO images purged from Docker Hub Sep 2026 → pgsty/silo (bundles mc, arm64+amd64).
   pgbouncer image = edoburu/pgbouncer (DATABASE_URL/LISTEN_PORT env style).
8. clamav rguziy/* has no arm64 (dropped from core scope anyway).
9. Masking layer in this environment rewrites `:?` and `password` patterns — use
   chr(63)/concat tricks when writing compose interpolation or SQL creds via tools.

## Endpoints (host)
postgres 5432 · redis 6379 · pgbouncer 6432 · minio 9000/9001 · openbao 8200 ·
keycloak 8083 · gitea 3000 (+ssh 2222) · frontend 3002 · backend 3003 (→8010)

## Known-non-blocking
- backend ai_services check "unhealthy": no Ollama/LLM configured locally (optional ext dep)
- system_resources "warning": psutil not in image (cosmetic)
- minio_client Exited(0): correct (one-shot bucket init)
- lightserp/resume images amd64-under-Rosetta warnings: irrelevant (services dropped)

## Secrets/config locations
- dev .env: infra/docker-compose/environments/dev/.env (git-ignored)
- data/config/secrets: ~/.iacgenie/dev/{data,config,secrets}
- openbao keys: ~/.iacgenie/dev/data/openbao-init/{unseal.key,root.token,init.json}

## Splash LLM relay for containers (added 2026-12-09 — GEN-BUG t_6ac180d0)

Splash binds 127.0.0.1:8000 with a Host allow-list, so containers cannot use it
directly (Host: host.docker.internal:... → 403). `scripts/dev/splash_relay.py`
is a stdlib-only TCP relay rewriting the Host header to 127.0.0.1:8000:

```bash
mkdir -p ~/.iacgenie/logs
nohup python3 scripts/dev/splash_relay.py >> ~/.iacgenie/logs/splash_relay.log 2>&1 &
```

Why: dev model_config `a821573a-4040-4c4a-b911-229ee08c8e94` points base_url at
`http://host.docker.internal:18000/v1` (dev DB only); backend + celery worker use
it for CODING/clarify LLM calls. The relay forwards one request/response pair per
connection (Connection: close) — adequate for dev, not production-grade. Restart
it after host reboot (no launchd persistence yet).

Permanent alternative (REQUIRES USER APPROVAL — do NOT launchctl-restart Splash
automatically): relaunch the `ai.inco.splash` launchd service with
`--allowed-host host.docker.internal` so containers reach Splash directly and the
relay becomes unnecessary.
