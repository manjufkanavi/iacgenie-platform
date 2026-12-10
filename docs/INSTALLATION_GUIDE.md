# IaCGenie Platform Installation Guide (F9.2)

**Version:** 1.0  
**Date:** 2026-12-10  
**Feature:** F9.2 - Comprehensive Installation Script

## Overview

The `install.sh` script provides a complete, production-ready installation experience for the IaCGenie Platform. It handles everything from prerequisite validation through first-run wizard handoff, following industry best practices from Plane.so, Callman, and other self-hosted platforms.

## Quick Start

```bash
# Standard interactive installation
./install.sh

# Automated installation (for CI/CD)
./install.sh --non-interactive

# Airgap/offline installation
./install.sh --offline

# Skip prerequisites (not recommended)
./install.sh --skip-prereqs
```

## Installation Phases

### Phase 1: Prerequisites Check
Validates system requirements before proceeding:
- ✅ Docker Engine installed and running
- ✅ Docker Compose v2 available
- ✅ Required ports available (5432, 6379, 9000, 8083, 3000, 3002, 3003, 8200)
- ✅ Minimum 4GB RAM for control plane
- ✅ Minimum 20GB disk space

**Failure Behavior:** Installation stops with clear error messages. Use `--skip-prereqs` to bypass (not recommended).

### Phase 2: Secret Generation
Generates cryptographically secure secrets:
- JWT secret for API authentication
- Secret key base for session encryption
- Database encryption key
- Keycloak admin and database passwords
- PostgreSQL password
- MinIO root password
- Grafana admin password

**Storage:** All secrets stored in `.secrets/` directory with 600 permissions.  
**Environment File:** Generates `.env` with all configuration.

**Security Notes:**
- Uses OpenSSL or `/dev/urandom` for randomness
- Each secret is 32 characters, alphanumeric
- Files have restrictive permissions (700 for directory, 600 for files)
- **IMPORTANT:** Back up `.secrets/` directory immediately after installation

### Phase 3: OpenBao Initialization
Sets up secrets management:
- Starts temporary OpenBao container
- Initializes with Shamir secret sharing (1-of-1 for simplicity)
- Extracts and securely stores unseal key and root token
- Enables KV v2 and Transit engines
- Verifies unsealed status

**Keys Storage:** `.openbao-keys/` directory contains:
- `unseal.key` - Master unseal key
- `root.token` - Root authentication token

**Production Note:** In production, consider using multiple key shares (e.g., 3-of-5) for higher security.

### Phase 4: Database Migration Gate
Prepares Alembic migration infrastructure:
- Creates `scripts/run-migrations.sh` execution script
- Generates `docker-compose.migrator.yml` for one-shot migration job
- Implements database readiness check (waits up to 60s)
- Runs `alembic upgrade head` automatically

**Pattern:** Borrowed from Plane.so and Callman - dedicated migrator job runs before main services start.

**Usage:**
```bash
# Run migrations (one-time)
docker compose -f docker-compose.migrator.yml up

# Wait for completion, then clean up
docker compose -f docker-compose.migrator.yml down
```

### Phase 5: Bootstrap Admin Creation
Configures initial administrator account:
- **Condition:** Only creates admin if users table is empty
- **Interactive Mode:** Prompts for email and password
- **Non-Interactive Mode:** Generates secure random password
- **Password Policy:** Minimum 12 characters, mixed case + digits + symbols
- **Forced Change:** Sets flag to require password change on first login

**Credentials Storage:** `.bootstrap-admin` file contains:
```
ADMIN_EMAIL=admin@example.com
ADMIN_PASSWORD=***
FORCE_PASSWORD_CHANGE=Y
```

**Security:** File has 600 permissions. Delete after first successful login.

### Phase 6: Health and Smoke Tests
Validates installation completeness:
- Backend API responsiveness (`http://localhost:3003/api/health`)
- Frontend accessibility (`http://localhost:3002`)
- Database migration gate prepared
- Service connectivity checks

**Expected Results:** Some tests may fail during initial installation if services haven't started yet. This is normal.

### Phase 7: License Activation
Handles licensing setup:
- Checks for existing `license.lic` file
- Offers to upload license file (interactive mode)
- Generates unique instance ID for license binding
- Prepares license activation page for first startup

**Instance ID:** Stored in `.instance-id` file. Used for:
- License binding (prevents copying licenses)
- Support ticket identification
- Telemetry attribution (if enabled)

**Trial Mode:** If no license provided, continues in community/trial mode. License can be activated later via web UI.

### Phase 8: First-Run Wizard Preparation
Sets up guided onboarding:
- Marks installation as fresh (`.fresh-install` timestamp)
- Creates wizard state file (`.wizard-state`)
- Defines pending setup steps:
  1. Login with admin credentials
  2. Change password
  3. Create organization
  4. Configure LLM gateway
  5. Create first project
  6. Run first generation

**Wizard Flow:** Automatically triggered on first login. Guides users through essential setup without overwhelming them.

## Post-Installation Steps

### 1. Run Database Migrations
```bash
cd /path/to/iacgenie-platform
docker compose -f docker-compose.migrator.yml up
# Wait for "✓ Migrations completed successfully"
docker compose -f docker-compose.migrator.yml down
```

### 2. Start Main Stack
```bash
docker compose \
  -f infra/docker-compose/docker-compose.base.yml \
  -f infra/docker-compose/environments/prod/docker-compose.override.yml \
  --env-file .env up -d
```

### 3. Monitor Startup
```bash
watch docker compose ps
# Wait for all services to show "healthy" status
```

### 4. Access Services
- **Frontend:** http://localhost:3002
- **Backend API:** http://localhost:3003
- **Grafana:** http://localhost:3001 (admin / password from `.env`)
- **MinIO Console:** http://localhost:9001
- **OpenBao:** http://localhost:8200 (use root token from `.openbao-keys/root.token`)

### 5. Login and Complete Setup
1. Navigate to http://localhost:3002
2. Login with bootstrap admin credentials (from `.bootstrap-admin`)
3. Change password when prompted
4. Follow first-run wizard to complete setup

## Important Files Created

| File | Purpose | Permissions | Backup Priority |
|------|---------|-------------|-----------------|
| `.env` | Main configuration | 600 | **CRITICAL** |
| `.secrets/` | Individual secret files | 700/600 | **CRITICAL** |
| `.openbao-keys/` | OpenBao master keys | 700/600 | **CRITICAL** |
| `.bootstrap-admin` | Initial admin credentials | 600 | Medium (delete after use) |
| `.instance-id` | Unique instance identifier | 644 | Low |
| `docker-compose.migrator.yml` | Migration job definition | 644 | Low |
| `scripts/run-migrations.sh` | Migration execution script | 755 | Low |
| `install.log` | Installation log | 644 | Low |

## Security Best Practices

### Immediate Actions After Installation
1. **Back up secrets:** Copy `.secrets/` and `.openbao-keys/` to secure storage
2. **Secure transfer:** Use encrypted channels for backups
3. **Access control:** Restrict access to installation directory
4. **Rotate secrets:** Plan periodic secret rotation (quarterly recommended)

### Production Hardening
1. **Firewall rules:** Review and restrict inbound access
2. **TLS/SSL:** Configure reverse proxy with valid certificates
3. **Network isolation:** Place in private subnet, use VPN for admin access
4. **Audit logging:** Enable comprehensive audit logs
5. **Monitoring:** Set up Prometheus/Grafana alerts
6. **Backup strategy:** Automate daily backups of database + secrets

### Secret Rotation Procedure
```bash
# 1. Generate new secrets
./install.sh --regenerate-secrets  # Future enhancement

# 2. Update .env manually or via script
# 3. Restart affected services
docker compose restart

# 4. Verify functionality
./test_install_sh.sh
```

## Troubleshooting

### Common Issues

#### Port Conflicts
**Symptom:** Installation warns about ports in use  
**Solution:** 
```bash
# Identify conflicting services
lsof -i :3002  # Replace with problematic port

# Option 1: Stop conflicting service
# Option 2: Edit .env to use different ports
# Option 3: Continue anyway (risks conflict)
```

#### Insufficient Resources
**Symptom:** Warnings about RAM/disk space  
**Solution:**
- Increase available resources
- Or proceed with caution (performance may suffer)
- Monitor resource usage closely

#### OpenBao Won't Unseal
**Symptom:** OpenBao remains sealed after installation  
**Solution:**
```bash
# Manual unseal
docker exec -it iacgenie-openbao-init bao operator unseal $(cat .openbao-keys/unseal.key)

# Verify
docker exec -it iacgenie-openbao-init bao status
```

#### Migration Failures
**Symptom:** Database migration job fails  
**Solution:**
```bash
# Check logs
docker compose -f docker-compose.migrator.yml logs db-migrator

# Common fixes:
# - Ensure PostgreSQL is healthy
# - Check database credentials in .env
# - Verify network connectivity
```

### Getting Help
1. **Check logs:** `cat install.log`
2. **Run diagnostics:** `./test_install_sh.sh`
3. **Review documentation:** `docs/DEPLOYMENT.md`
4. **Contact support:** Provide `install.log` and error messages

## Advanced Usage

### Custom Configuration
Edit `.env` after installation to customize:
- Port assignments
- External service endpoints (SMTP, LDAP)
- Resource limits
- Feature flags

### Offline/Airgap Installation
```bash
# Pre-download images on connected machine
docker save -o iacgenie-images.tar \
  iacgenie-backend:latest \
  iacgenie-frontend:latest \
  postgres:15 \
  redis:7 \
  minio/minio:latest \
  openbao/openbao:latest

# Transfer to airgapped machine
scp iacgenie-images.tar user@airgap-host:/tmp/

# Load images
docker load -i /tmp/iacgenie-images.tar

# Install with offline flag
./install.sh --offline
```

### Automation Integration
```bash
# CI/CD pipeline example
./install.sh --non-interactive --offline

# Capture outputs
INSTANCE_ID=$(cat .instance-id)
ADMIN_CREDENTIALS=$(cat .bootstrap-admin)

# Proceed with automated testing
./run-e2e-tests.sh
```

## Comparison with Other Installers

| Feature | IaCGenie | Plane.so | Callman | Traditional |
|---------|----------|----------|---------|-------------|
| Prereq checks | ✅ | ✅ | ❌ | ❌ |
| Secret generation | ✅ | ✅ | ✅ | Manual |
| OpenBao integration | ✅ | ❌ | ❌ | N/A |
| Migration gate | ✅ | ✅ | ✅ | Manual |
| Bootstrap admin | ✅ | ✅ | ✅ | Manual |
| Health checks | ✅ | ✅ | ❌ | Manual |
| License binding | ✅ | ✅ | ❌ | N/A |
| First-run wizard | ✅ | ✅ | ❌ | ❌ |
| Offline mode | ✅ | ✅ | ❌ | Manual |

## Roadmap

Future enhancements planned:
- [ ] Web-based installer GUI
- [ ] Automatic secret rotation scheduling
- [ ] Enhanced monitoring dashboards
- [ ] Multi-node clustering support
- [ ] Kubernetes/Helm deployment option
- [ ] Automated backup/restore tooling
- [ ] Performance tuning recommendations
- [ ] Security audit reporting

## Support

- **Documentation:** `/docs` directory
- **Issues:** GitHub Issues (if applicable)
- **Email:** support@iacgenie.example.com
- **Community:** Discord/Slack (future)

## License

See LICENSE file for details. Enterprise features require separate licensing.

---

**Last Updated:** 2026-12-10  
**Maintainer:** IaCGenie DevOps Team  
**Version:** 1.0