# CRITICAL: Secret Management Policy for IaCGenie Platform

**Effective Date:** 2026-12-16  
**Applies To:** All services, all environments, all future development

---

## The Rule

**ALL secrets MUST be stored in OpenBao FIRST, then exported to GitHub repo secrets.**

Never hardcode secrets in:
- Configuration files committed to git
- Environment variable files (`.env`) checked into version control
- Ansible playbooks or roles (except template references)
- Docker compose files
- Shell scripts
- Any other file tracked by git

---

## Workflow for New Services

When adding a new service that requires secrets:

### Step 1: Generate Secure Secret
```bash
# For passwords/tokens (24+ characters):
openssl rand -base64 24

# For hex-encoded secrets (JWT, API keys):
openssl rand -hex 32

# For Fernet encryption keys:
python3 -c 'import secrets,base64; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())'
```

### Step 2: Store in OpenBao
```bash
# On VM (after unsealing OpenBao)
export BAO_ADDR=http://127.0.0.1:8200
export BAO_TOKEN=$OPENBAO_ROOT_TOKEN

# Store at path: secret/<service>/<field>
bao kv put secret/newservice/api_key value="your-generated-secret"
bao kv put secret/newservice/database_password value="another-secret"
```

### Step 3: Export to GitHub Repo Secrets
```bash
# From your local machine (not VM)
gh secret set NEW_SERVICE_API_KEY --repo manjufkanavi/iacgenie-platform
# Paste the secret value when prompted

gh secret set NEW_SERVICE_DB_PASSWORD --repo manjufkanavi/iacgenie-platform
# Paste the secret value when prompted
```

### Step 4: Reference in Deployment
In Ansible vars.yml or CI workflow, reference via GitHub secret mapping:
```yaml
# In .github/workflows/prod-deploy.yml
env:
  NEW_SERVICE_API_KEY: ${{ secrets.NEW_SERVICE_API_KEY }}
```

Then pass to playbook as `-e @vars.yml` where vars.yml contains:
```yaml
new_service_api_key: "{{ lookup('env', 'NEW_SERVICE_API_KEY') }}"
```

---

## Retrieving Secrets from OpenBao

### List All Secrets
```bash
bao kv list secret/
```

### Get Specific Secret
```bash
bao kv get secret/postgres/password
bao kv get secret/keycloak/admin_password
```

### Bulk Export (for CI setup)
```bash
# Script to export all secrets to GitHub
for path in $(bao kv list secret/ | grep -v '^$'); do
  secret_name=$(echo $path | tr '/' '_' | tr '[:lower:]' '[:upper:]')
  value=$(bao kv get -field=value $path)
  echo "Setting $secret_name..."
  gh secret set $secret_name --body "$value"
done
```

---

## OpenBao Key Custody

### Unseal Keys
- Stored in GitHub Secrets: `OPENBAO_UNSEAL_KEY_1`, `OPENBAO_UNSEAL_KEY_2`, `OPENBAO_UNSEAL_KEY_3`
- Threshold: 2 of 3 keys required to unseal
- **NEVER commit these to git**
- Backup to secure offline storage (encrypted USB, password manager)

### Root Token
- Stored in GitHub Secret: `OPENBAO_ROOT_TOKEN`
- Used for administrative operations only
- Rotate quarterly: `bao rotate -target=root`
- **NEVER commit to git**

### Recovery Procedure
If unseal keys are lost but you have VM access:
1. Check backup locations: `~/.bash_profile`, `~/docker/iacgenie/openbao_raft.backup.*`
2. Last resort: Re-initialize (LOSES ALL DATA — requires full redeployment)
   ```bash
   docker exec iacgenie_openbao bao operator init -recovery-shares=3 -recovery-threshold=2
   ```

---

## Helper Scripts

### bootstrap-new-service-secrets.sh
Located at `scripts/bootstrap-new-service-secrets.sh` (to be created in T10.5).

Usage:
```bash
./scripts/bootstrap-new-service-secrets.sh <service-name> <field-name>
# Generates secret, stores in OpenBao, prompts for GitHub export
```

### sync-openbao-to-github.sh
Syncs all OpenBao secrets to GitHub repo secrets (one-way sync).

---

## Verification Checklist

Before deploying any new service with secrets:

- [ ] Secret generated using cryptographically secure method
- [ ] Secret stored in OpenBao at correct path
- [ ] Secret exported to GitHub repo secret with matching name
- [ ] No hardcoded secrets in any git-tracked file
- [ ] CI workflow references secrets via `${{ secrets.NAME }}`
- [ ] Ansible templates use variable interpolation, not literals
- [ ] Documentation updated with new secret names

---

## Common Mistakes to Avoid

❌ **DON'T:** Commit `.env` file with real passwords to git  
✅ **DO:** Use `.env.example` with placeholder values, render actual `.env` from OpenBao during deployment

❌ **DON'T:** Hardcode API keys in Python/JS code  
✅ **DO:** Read from environment variables populated by deployment pipeline

❌ **DON'T:** Store secrets in plain text in Ansible group_vars  
✅ **DO:** Use `-e @vars.yml` passed at runtime, sourced from GitHub secrets

❌ **DON'T:** Share secrets via chat/email/tickets  
✅ **DO:** Store in OpenBao first, reference by path/name

---

## Audit Trail

All secret operations should be logged:
- OpenBao has built-in audit logging (enable with `bao audit enable file file_path=/var/log/bao-audit.log`)
- GitHub Actions logs show secret usage (values never displayed)
- Review audit logs monthly for unauthorized access attempts

---

## Related Documentation

- Production Runbook: `infra/docs/PROD-DEPLOY-RUNBOOK.md` (section "OpenBao Key Custody")
- Master Plan: `~/.claude/plans/mission-master-plan-quirky-kay.md`
- T10 Bootstrap Tasks: Kanban board `iacgenie-prod`, tasks T10.1-T10.5

---

**Remember:** OpenBao is the SINGLE SOURCE OF TRUTH for all secrets. GitHub Secrets are a distribution mechanism for CI/CD. Never bypass this flow.