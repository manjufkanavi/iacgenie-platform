# IaCGenie Platform — Production Deployment Runbook

**Last Updated:** 2026-12-16  
**Target VM:** newvm (192.168.0.118, hostname vm.iacgenie.com)  
**Repository:** https://github.com/manjufkanavi/iacgenie-platform (branch: main)

---

## Architecture Overview

### Service Matrix (Prod)

| Service | Image/Build | Port(s) | Exposure | Health Check | Notes |
|---------|-------------|---------|----------|--------------|-------|
| **postgres** | postgres:15-alpine | 5432 | Internal only | `pg_isready` | Data dir: `/home/mkanavi/docker/iacgenie/data/postgres` |
| **redis** | redis:7-alpine | 6379 | Internal only | `redis-cli ping` | AOF persistence enabled |
| **pgbouncer** | edoburu/pgbouncer | 6432 | Internal only | TCP connect | Connection pooler for postgres |
| **minio** | pgsty/silo (minio fork) | 9000/9001 | Internal only | `mc ready local` | Object storage + tofu state bucket |
| **openbao** | openbao/openbao:2.6.0 | 8200 | Internal only | HTTP `/v1/sys/seal-status` | Secrets management; raft storage at `/home/mkanavi/docker/iacgenie/openbao_raft` |
| **keycloak** | quay.io/keycloak/keycloak:26.0 | 8083 | **Public via auth.iacgenie.com** | HTTP `/realms/master` | IdP for SSO/OIDC flows |
| **gitea** | gitea/gitea:1.23.4-rootless | 3000/2222 | Internal only | HTTP spider | Git service for repo import/adopt features |
| **iacgenie-backend** | Built on VM (`platform/backend`) | 3003→8010 | Internal (proxied by frontend nginx) | HTTP `/api/health` | FastAPI app; builds from source |
| **iacgenie-frontend** | Built on VM (`platform/frontend`) | 3002→80 | **Public via app.iacgenie.com** | HTTP `/` | Next.js SPA; internal nginx proxies `/api/` to backend |
| **iacgenie-celery-worker** | Same image as backend | N/A | None | Celery inspect | Async task queues: generations, pipeline_phases, cm, drift |
| **iacgenie-celery-beat** | Same image as backend | N/A | None | Pidfile liveness | Periodic schedule publisher (singleton) |
| **iacgenie-tofu-runner** | Custom runner image | 8080 | Internal only | HTTP `/health` | Isolated OpenTofu executor |
| **nginx** | nginx:1.27-alpine | 443 (host net) | **Public edge** | `nginx -t` | TLS termination; routes app/auth only |
| **cloudflared** | cloudflare/cloudflared:2025.6.0 | Host net | Public tunnel | Container running | Cloudflare Tunnel ingress: app/auth/ssh |

### Dormant Services (Dev Profile Only)

These services exist in base compose but are **NOT started in prod** (no `COMPOSE_PROFILES` set):

- `iacgenie-floci`: AWS emulator for simulated applies (enable with `profiles: [dev, sim]` + `COMPOSE_PROFILES=sim`)
- `iacgenie-diagrammer`: Draw.io AI sidecar (requires LLM endpoint — not configured in prod per DEC-3)
- `iacgenie-splash-proxy`: Proxy to Mac Splash server (meaningless on VM)

### Foreign Services (Stopped per T6 Cleanup)

The following services were stopped and removed during T6 cleanup. Their Ansible roles still exist in the repo but are **not referenced** by `prod-platform.yml`:

- lightserp-api/webui
- resume-platform (api/webui)
- n8n
- clamav, crowdsec
- searxng, nsqd, pagezen
- ollama (standalone container)
- prometheus, grafana, loki, promtail, exporters

**Re-enable path:** Each role remains in `infra/ansible/roles/`. To re-enable any service, add it back to a playbook and run deployment. Data directories remain intact at `/home/mkanavi/docker/iacgenie/data/<service>`.

---

## Deployment Procedure

### Prerequisites

1. **VM Access:** SSH key-based access to `newvm` (user: mkanavi)
2. **GitHub Secrets:** All required secrets must be set in GitHub repo (see [CI Secret Inventory](#ci-secret-inventory))
3. **Cloudflare Tunnel:** Active tunnel `iacgenie-pi` running on VM
4. **DNS Records:** `app.iacgenie.com`, `auth.iacgenie.com`, `ssh.iacgenie.com` pointing to tunnel

### Manual Deployment (Pre-CI Rehearsal)

```bash
# 1. Sync repo on VM
ssh newvm 'cd ~/iacgenie-platform && git fetch origin main && git checkout main && git reset --hard origin/main'

# 2. Create vars file with secrets (example — replace with actual values or use SOPS)
cat > /tmp/prod-vars.yml <<EOF
---
postgres_password: "actual-password"
redis_password: "actual-password"
minio_root_user: "iacgenie"
minio_root_password: "actual-password"
keycloak_admin_password: "actual-password"
keycloak_db_password: "actual-password"
gitea_db_password: "actual-password"
gitea_admin_password: "actual-password"
iacgenie_jwt_secret: "actual-jwt-secret"
fernet_key: "base64-encoded-32-byte-key"
tofu_sidecar_token: "random-hex-token"
openbao_root_token: "root-token"
openbao_unseal_keys:
  - "unseal-key-1"
  - "unseal-key-2"
  - "unseal-key-3"
seed_user_email: "admin@iacgenie.com"
seed_user_password: "strong-password"
vault_postgres_password: "same-as-postgres-password"
vault_gitea_db_password: "same-as-gitea-db-password"
EOF

# 3. Run Ansible playbook
ssh newvm 'cd ~/iacgenie-platform/infra/ansible && \
  ~/ansible-venv/bin/ansible-playbook \
    -i inventory/prod-local.ini \
    playbooks/prod-platform.yml \
    -e @/tmp/prod-vars.yml'

# 4. Verify deployment
ssh newvm 'bash ~/iacgenie-platform/scripts/verify-prod.sh'

# 5. Cleanup vars file
ssh newvm 'shred -u /tmp/prod-vars.yml || rm -f /tmp/prod-vars.yml'
```

### CI/CD Deployment (Automated)

Triggered automatically on push to `main` or manually via GitHub Actions:

1. Workflow: `.github/workflows/prod-deploy.yml`
2. Steps:
   - Install pinned cloudflared client
   - Establish SSH tunnel via Cloudflare Access service token
   - Build vars file runner-side from named secrets
   - Pipe vars to VM via SSH stdin
   - Clone/update repo, install ansible venv
   - Run `prod-platform.yml` playbook
   - Public verification: curl app/auth endpoints + login smoke test
3. View runs: https://github.com/manjufkanavi/iacgenie-platform/actions

---

## Verification Gates

### Local Verification Script

Run on VM after deployment:

```bash
ssh newvm 'bash ~/iacgenie-platform/scripts/verify-prod.sh'
```

Checks performed:
1. **CONTAINER**: All containers healthy or one-shots exited cleanly
2. **PORT**: Ports 5432, 6379, 6432, 9000, 8200, 8083, 3000, 3002, 3003 open
3. **BACKEND**: `/api/health` returns 200
4. **FRONTEND**: Root path returns valid HTML
5. **KEYCLOAK**: `/realms/master` returns 200
6. **OPENBAO**: Unsealed (`sealed=false`)
7. **LOGIN**: Seeded user can authenticate (single attempt, rate-limit safe)
8. **CLEANLINESS**: No foreign services running

Optional public check:
```bash
ssh newvm 'bash ~/iacgenie-platform/scripts/verify-prod.sh --public'
```

Adds checks for `https://app.iacgenie.com` and `https://auth.iacgenie.com`.

### Expected Output

```
==========================================
IaCGenie Platform Production Verification
==========================================

Check 1: Container health status...
[PASS] CONTAINER — all services healthy or one-shots exited cleanly

... (checks 2-8) ...

==========================================
Verification Summary
==========================================
Passed: 8
Failed: 0

ALL CHECKS PASSED
```

Exit code 0 = success, exit code 1 = failure.

---

## Rollback Procedure

### Quick Rollback (Legacy Compose Files)

If the new stack fails catastrophically, revert to legacy compose files:

```bash
# Stop current stack
ssh newvm 'cd ~/iacgenie-platform/infra/docker-compose && \
  docker compose -f docker-compose.base.yml \
    -f environments/prod/docker-compose.override.yml \
    --env-file environments/prod/.env down'

# Start legacy stack (files preserved from pre-T6 state)
ssh newvm 'cd /home/mkanavi/docker/iacgenie && \
  docker compose -f docker-compose.yml up -d'

# Verify legacy stack
ssh newvm 'docker ps --format "{{.Names}}\t{{.Status}}" | head -10'
```

**Note:** Legacy compose files remain at `/home/mkanavi/docker/iacgenie/docker-compose.yml` (+ backups). This is a temporary rollback aid — plan migration back to new stack ASAP.

### Full Rollback (Restore Pre-T6 State)

For complete rollback including foreign services:

1. Restore legacy compose project: `docker compose -f /home/mkanavi/docker/iacgenie/docker-compose.yml up -d`
2. Restore resume-platform: `cd /home/mkanavi/docker/iacgenie/resume-platform && docker compose up -d`
3. Restart ollama: `docker start ollama`
4. Re-enable crons: Uncomment disabled lines in `crontab -l` output
5. Update DNS/tunnel if needed (legacy configs may differ)

**Warning:** This defeats the purpose of T6 cleanup. Only do this if absolutely necessary.

---

## OpenBao Key Custody

### Unseal Keys

OpenBao uses Shamir's Secret Sharing (t=2, n=3). Unseal keys are stored in GitHub Secrets:

- `OPENBAO_UNSEAL_KEY_1`
- `OPENBAO_UNSEAL_KEY_2`
- `OPENBAO_UNSEAL_KEY_3`

Any 2 of 3 keys can unseal the vault. The deployment playbook automatically unseals using these keys.

### Root Token

Root token stored in GitHub Secret: `OPENBAO_ROOT_TOKEN`

Use for administrative operations:
```bash
# On VM
export BAO_ADDR=http://127.0.0.1:8200
export BAO_TOKEN=<root-token-from-github-secrets>

# List secrets
bao kv get -mount=iacgenie secret/path

# Rotate root token (requires valid unseal keys)
bao rotate -target=root
```

### Recovery from Lost Keys

If unseal keys are lost but you have access to VM:

```bash
# Recovery keys stored at:
ls ~/.cloudflared/init_keys.json  # May contain recovery info
ls /home/mkanavi/docker/iacgenie/openbao_raft/  # Raft data directory

# Last resort: re-initialize OpenBao (LOSES ALL DATA)
# NEVER DO THIS WITHOUT BACKUP
docker exec iacgenie_openbao bao operator init -recovery-shares=3 -recovery-threshold=2
```

**Critical:** Always backup unseal keys + root token to secure offline storage. GitHub Secrets are convenient but not a substitute for proper key custody.

---

## Seeded User Credential Rotation

### Current Seed User

- Email: `admin@iacgenie.com` (from `group_vars/prod.yml`)
- Password: Stored in GitHub Secret `SEED_USER_PASSWORD`
- Role: `admin`
- Created by: Stage 8 of `prod-platform.yml` (idempotent INSERT ... ON CONFLICT DO NOTHING)

### Rotating Credentials

To change the seeded user password:

1. Generate new strong password:
   ```bash
   openssl rand -base64 24
   ```

2. Update GitHub Secret:
   ```bash
   gh secret set SEED_USER_PASSWORD --repo manjufkanavi/iacgenie-platform
   # Paste new password when prompted
   ```

3. Re-run deployment (Stage 8 will update existing user):
   ```bash
   # Via CI: push empty commit or trigger workflow_dispatch
   # Or manually: run ansible playbook again
   ```

**Note:** The seed task uses `ON CONFLICT (email) DO UPDATE SET password_hash = EXCLUDED.password_hash`, so re-running updates the existing user rather than creating duplicates.

---

## Enabling Floci/Simulated Applies (Future Enhancement)

To enable simulated AWS applies using floci:

1. Modify `infra/docker-compose/docker-compose.base.yml`:
   ```yaml
   iacgenie-floci:
     profiles: [dev, sim]  # Add 'sim' profile
   ```

2. Set environment variable in prod `.env`:
   ```bash
   COMPOSE_PROFILES=sim
   ```

3. Redeploy. Floci will start alongside other services.

**Do NOT use `COMPOSE_PROFILES=dev`** — this would also start diagrammer and splash-proxy which require external dependencies not available in prod.

---

## CI Secret Inventory

All secrets required for deployment (names only — values never logged):

| Secret Name | Purpose | Required By |
|-------------|---------|-------------|
| `POSTGRES_PASSWORD` | PostgreSQL superuser password | deploy-env role, DB provisioning |
| `REDIS_PASSWORD` | Redis authentication | deploy-env role |
| `MINIO_ACCESS_KEY` | MinIO root username | deploy-env role |
| `MINIO_SECRET_KEY` | MinIO root password | deploy-env role |
| `KEYCLOAK_ADMIN_PASSWORD` | Keycloak admin bootstrap password | deploy-env role, seeding |
| `KEYCLOAK_DB_PASSWORD` | Keycloak database password | deploy-env role |
| `GITEA_DB_PASSWORD` | Gitea database password | deploy-env role |
| `GITEA_ADMIN_PASSWORD` | Gitea admin bootstrap password | deploy-env role |
| `JWT_SECRET` | JWT signing secret (maps to `IACGENIE_JWT_SECRET`) | deploy-env role |
| `FERNET_KEY` | Fernet encryption key (base64-encoded 32 bytes) | deploy-env role |
| `TOFU_SIDECAR_TOKEN` | OpenTofu sidecar authentication token | deploy-env role |
| `OPENBAO_ROOT_TOKEN` | OpenBao root token | Stage 5 unseal, KV bootstrap |
| `OPENBAO_UNSEAL_KEY_1..3` | OpenBao Shamir unseal keys (3 parts) | Stage 5 unseal |
| `SEED_USER_EMAIL` | Seeded admin user email | Stage 8 seeding |
| `SEED_USER_PASSWORD` | Seeded admin user password | Stage 8 seeding |
| `SSH_PRIVATE_KEY` | Deploy key for VM SSH access | CI workflow |
| `CF_ACCESS_SSH_TOKEN_ID` | Cloudflare Access service token ID | CI workflow |
| `CF_ACCESS_SSH_TOKEN_SECRET` | Cloudflare Access service token secret | CI workflow |

**Setting secrets:**
```bash
gh secret set SECRET_NAME --repo manjufkanavi/iacgenie-platform
# Or batch via script (never echo values)
```

---

## Known Follow-Ups

### Q9: Cloudflare Shared-IP Rate Limit Bucket

**Issue:** Production login rate limiting keys on right-most `X-Forwarded-For` header. Behind Cloudflare, all users share the edge-IP bucket (5 attempts/5min), causing legitimate users to lock out each other.

**Workaround:** Single login smoke test in CI consumes 1 slot. Manual testing should space attempts >5min apart.

**Proper fix:** Trust `X-Forwarded-For` chain from Cloudflare IP ranges, or key rate limit on email only instead of IP+email.

**Tracking:** Out of scope for current mission. File separate ticket.

### FERNET_KEY Custody

**Issue:** `FERNET_KEY` encrypts model configurations across restarts. If lost, encrypted configs become unreadable.

**Current state:** Generated once, stored in GitHub Secret. Not rotated automatically.

**Recommendation:** 
- Document key rotation procedure (decrypt old → re-encrypt with new → update secret)
- Consider adding rotation cron job (quarterly?)
- Backup key to secure offline storage

---

## Troubleshooting

### Backend Won't Start

```bash
# Check logs
ssh newvm 'docker logs iacgenie_backend --tail 50'

# Common issues:
# - Missing JWT secret: check .env has IACGENIE_JWT_SECRET set
# - Database connection failed: Check postgres is healthy, verify POSTGRES_PASSWORD
# - OpenBao sealed: Run unseal procedure (Stage 5 should handle this)
```

### Frontend Returns 502

```bash
# Check backend is responding
ssh newvm 'curl -f http://127.0.0.1:3003/api/health'

# If backend down, frontend nginx proxy fails
# Restart backend: docker restart iacgenie_backend
```

### Login Fails with 429

Rate limit hit. Wait 5 minutes or check rate limiter config. See Q9 above.

### OpenBao Sealed After Reboot

```bash
# Check seal status
ssh newvm 'curl -s http://127.0.0.1:8200/v1/sys/seal-status | jq'

# Unseal manually (if auto-unseal failed)
ssh newvm 'for i in 1 2; do
  curl -s -X PUT http://127.0.0.1:8200/v1/sys/unseal \
    -d "{\"key\":\"$(gh secret get OPENBAO_UNSEAL_KEY_$i --repo manjufkanavi/iacgenie-platform)\"}"
done'
```

### Incident 2026-12-22: VM offline + post-reboot recovery checklist

**What happened:** newvm became unreachable at L2 (no ping/SSH/ARP from two LAN
hosts) while GitHub pushes still succeeded — the tunnel edge returns 530/1033
when no connector is registered. The latest commit reached GitHub but never
mirrored to Gitea, so no Gitea Actions deploy ran. Root cause was VM-side
network/power loss (Realtek USB Wi-Fi dongle is the known suspect — see
WIFI-5G-MIGRATION-GUIDE.md).

**After any newvm reboot/outage, verify in this order:**

1. **OpenBao unsealed AND raft ownership correct.** A reboot leaves it sealed,
   and the raft dir may carry wrong ownership (`permission denied` on
   `/openbao/raft/vault.db` → crash loop). Fix:
   `sudo chown -R 1000:1000 ~/docker/iacgenie/openbao_raft`, restart the
   container, unseal with 2 of 3 keys. Confirm `bao kv get` reads work — the
   deploy CI vars script (`scripts/gitea-ci-vars.sh`) depends on them.
2. **Single cloudflared connector.** The legacy compose ships an
   `iacgenie_cloudflared` container duplicating the canonical systemd
   connector on the same tunnel (`iacgenie-pi`). Two connectors cause
   intermittent 502/flapping. Keep systemd; stop the container with
   `docker update --restart=no iacgenie_cloudflared && docker stop iacgenie_cloudflared`.
3. **Crash-looping foreign services.** E.g. n8n (Redis WRONGPASS) is not part
   of the platform stack (T6 cleanup); stop it with restart disabled instead
   of letting it burn restart cycles.
4. **Gitea mirror lag.** `git ls-remote gitea main` must equal `origin/main`
   before trusting CI — a failed mirror push means no Gitea Actions deploy ran.
5. **Keycloak "unhealthy" label can be cosmetic on the legacy stack** — its
   healthcheck uses `wget`, absent from the KC 26 image. Verify the service
   itself via `auth.iacgenie.com/realms/iacgenie/.well-known/openid-configuration`
   (expect 200). The canonical base compose already uses a bash `/dev/tcp`
   healthcheck.

---

## Secret Management Procedure (OpenBao-first — MANDATORY)

**Policy:** All secrets are stored in OpenBao FIRST, then exported to GitHub repo secrets. See `docs/SECRET-MANAGEMENT-POLICY.md` for the full policy. Never hardcode secrets in git-tracked files.

### Bootstrap state (2026-12-16, T10)

- OpenBao re-initialized fresh with Shamir t=2/n=3; root token + unseal keys in VM `~/.bash_profile` AND GitHub secrets (`OPENBAO_ROOT_TOKEN`, `OPENBAO_UNSEAL_KEY_1..3`).
- All service secrets live in OpenBao KV under `secret/<service>/<field>`:
  postgres/password, redis/password, minio/root_user, minio/root_password,
  keycloak/admin_password, keycloak/db_password, gitea/admin_password, gitea/db_password,
  backend/jwt_secret, backend/fernet_key, backend/tofu_sidecar_token,
  seed_user/email, seed_user/password.
- Exported to GitHub repo secrets (17 names) for CI consumption.

### Adding a NEW service with secrets

```bash
# On the VM (OpenBao running, ~/.bash_profile sourced):
./scripts/bootstrap-new-service-secrets.sh <service> <field> [password|hex|fernet]
# Generates secret → stores in OpenBao → verifies round-trip → prints gh export command

# Then export to GitHub (machine with gh auth):
bao kv get -field=value secret/<service>/<field> | gh secret set <SERVICE_FIELD> --repo manjufkanavi/iacgenie-platform
```

Then reference in deployment: CI workflow maps `${{ secrets.X }}` into vars.yml; deploy-env role renders `.env`; compose consumes via `${VAR:?}` interpolation.

### Retrieval

```bash
export BAO_ADDR=http://127.0.0.1:8200 BAO_TOKEN=$OPENBAO_ROOT_TOKEN
bao kv list secret/                      # list paths
bao kv get -field=value secret/<svc>/<field>
```

### Rotation

1. Generate new value (`bootstrap-new-service-secrets.sh` or manually)
2. `bao kv put secret/<svc>/<field> value=<new>`
3. Re-export to GitHub if CI uses it
4. Redeploy (Stage 2 re-renders .env; services pick up new values on restart)

---

## DNS/Tunnel Trim Review (T12 Findings)

**Date:** 2026-12-16  
**Decision:** LEAVE DNS records in place, rely on trimmed tunnel ingress. Do NOT delete DNS records.

### Rationale

1. **Safety:** Deleting DNS records is irreversible without re-creating them. Leaving them in place allows quick re-enablement if needed.
2. **No security risk:** Historical hostnames return HTTP 530 (Cloudflare "origin unreachable") because the tunnel ingress no longer routes them. This is effectively a soft 404.
3. **Simplicity:** Managing fewer moving parts reduces operational complexity. The trimmed nginx config + cloudflared ingress already enforces access control.

### Verification Matrix

| Hostname | DNS Resolution | HTTP Status | Tunnel Ingress | Notes |
|----------|----------------|-------------|----------------|-------|
| app.iacgenie.com | ✅ 172.67.219.34 | ✅ 200 | ✅ Enabled | IaCGenie frontend |
| auth.iacgenie.com | ✅ 104.21.67.88 | ✅ 200 | ✅ Enabled | Keycloak IdP |
| ssh.iacgenie.com | ✅ 172.67.219.34 | N/A (SSH) | ✅ Enabled | CI runner access |
| api.iacgenie.com | ✅ 104.21.67.88 | ❌ 530 | ❌ Disabled | Legacy LightSerp API |
| platform.iacgenie.com | ✅ 172.67.219.34 | ❌ 530 | ❌ Disabled | Legacy platform |
| search.iacgenie.com | ✅ 172.67.219.34 | ❌ 530 | ❌ Disabled | SearXNG |
| gitea.iacgenie.com | ✅ 104.21.67.88 | ❌ 530 | ❌ Disabled | Gitea web UI |
| vault.iacgenie.com | ✅ 104.21.67.88 | ❌ 530 | ❌ Disabled | OpenBao UI |
| grafana.iacgenie.com | ✅ 172.67.219.34 | ❌ 530 | ❌ Disabled | Grafana dashboards |
| lightserp.iacgenie.com | ✅ 172.67.219.34 | ❌ 530 | ❌ Disabled | LightSerp WebUI |
| resume.iacgenie.com | ✅ 172.67.219.34 | ❌ 530 | ❌ Disabled | Resume platform |
| n8n.iacgenie.com | ✅ 172.67.219.34 | ❌ 530 | ❌ Disabled | n8n workflows |

**Legend:**
- ✅ = Working/expected
- ❌ = Not working (expected for disabled services)
- 530 = Cloudflare error code indicating origin unreachable (tunnel not routing this hostname)

### Re-enablement Procedure

To re-enable any historical hostname:

1. Add service back to `cloudflared_enabled_services` in `infra/ansible/roles/cloudflare_tunnel/defaults/main.yml`
2. Add corresponding vhost to `nginx-unified.conf.j2` if needed
3. Redeploy via CI or manually
4. DNS record will automatically start routing again (no DNS changes needed)

**Example:** To re-enable Gitea web UI:
```yaml
# In cloudflared defaults/main.yml
gitea: true  # Change from false to true
```

Then redeploy. The existing DNS record for `gitea.iacgenie.com` will immediately start working.

---

## Gitea Actions Runner (standalone bootstrap)

The self-hosted runner (`gitea-runner.service`, `act_runner` v0.6.x at
`/home/mkanavi/bin/gitea-runner`, registration state at `/home/mkanavi/.runner`)
is **standalone, deploy-once infrastructure** managed by the dedicated role
`infra/ansible/roles/gitea_runner` and playbook `infra/ansible/playbooks/gitea-runner.yml`.

> **NEVER touched by normal platform deploys.** `prod-platform.yml` (and
> `site.yml` / `services.yml`) deliberately do NOT include or reference the
> runner — do not add it there. The runner is only ever (re)provisioned via the
> one-time command below.

### One-time setup / repair (from Mac)

The registration token must be passed at runtime via a vars file; it is never
committed to the repo and never appears in logs (the register task is
`no_log: true`).

```bash
# 1. Build the vars file locally under a tight umask, 0600:
(umask 077; printf 'gitea_runner_registration_token: "<token from Gitea UI (Site Admin -> Actions -> Runners) or KV>"\n' > /tmp/runner-vars.yml)

# 2. Ship it, run the standalone playbook on the VM, shred after:
scp /tmp/runner-vars.yml newvm:/tmp/runner-vars.yml
ssh newvm 'cd ~/iacgenie-platform/infra/ansible && ~/ansible-venv/bin/ansible-playbook \
  -i inventory/prod-local.ini playbooks/gitea-runner.yml -e @/tmp/runner-vars.yml && shred -u /tmp/runner-vars.yml'
```

### Deploy-once semantics

The role computes health facts first (registration config exists, service
`active`, journal free of `unregistered runner`/`Unauthenticated` errors). When
all healthy — the normal steady state after the initial registration — every
mutation task is skipped and the play reports `base infra already deployed —
nothing to do` with 0 changed. The bootstrap/repair path (stop → move stale
config aside → re-register → merge container options → enable+start) only runs
when the guard fails.

### Historical record

The runner was first brought up manually during mission card **G1** (see the
mission execution plan history); this role codifies that manual state. If the
registration token is rotated/expired while the runner is healthy, re-running
this playbook with a fresh token repairs it; a healthy runner is otherwise left
untouched.

## Related Documentation

- Master plan: `~/.claude/plans/mission-master-plan-quirky-kay.md`
- Ansible architecture: `infra/ANSIBLE-ROLES.md`
- Deployment guide: `infra/docs/DEPLOYMENT.md`
- Backup procedures: `infra/docs/BACKUP.md`
- Monitoring setup: `infra/docs/MONITORING.md`

---

**Document maintained by:** DevOps team  
**Review frequency:** Quarterly or after major infrastructure changes