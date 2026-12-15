# SOC 2 Controls Checklist — IaCGenie Platform (card P5.7)

> **What this file is.** A mapping from Trust Services Criteria to artefacts that
> physically exist in this repository, plus the scripts that harvest evidence from
> them and an honest register of what is still missing.
>
> **What this file is NOT.** It is not an attestation, not a policy, not a
> substitute for engaging a qualified CPA firm, and not a claim that IaCGenie is
> SOC 2 compliant. Nobody has been audited. Several criteria below are marked
> **GAP** on purpose: a checklist that grades itself generously is worthless to an
> auditor and to the person who has to close the gaps.
>
> **Grounding rule.** Every "Repo evidence" cell names a path that exists in this
> tree at the time of writing. Claims about behaviour that was verified only with
> stubs say so; claims nobody has verified are GAPs, not assumptions.

---

## 0. Scope and framing

| Dimension | Decision |
|---|---|
| System in scope | The IaCGenie platform: `platform/backend` (FastAPI control plane), `platform/frontend` (React dashboard), the self-host bundle (`scripts/bundle/`, `install.sh`), and the infrastructure-as-code it manages for customers. |
| Out of scope | Customer-owned cloud accounts, the customer's own change process, and anything a self-hosted operator runs beyond the delivered bundle. |
| Trust categories claimed | Security, Availability, Confidentiality, Processing Integrity, Privacy (all five — the product sells into enterprises that ask for all five). |
| Point-in-time vs period | Neither yet. Type 1 (point in time) is the nearest achievable milestone; Type 2 requires a 3–12 month observation window that cannot start until the GAPs below are closed and evidence accrues. |
| Owners | `iacgenie-security` (controls, evidence review), `iacgenie-devops` (backup/DR, CI gates, hosting), `iacgenie-backend` (audit trail, tenancy, SCIM), `iacgenie-product` (privacy notices, vendor register). |

Two distinctions recur throughout and are worth stating once:

* **Mechanism** — code exists in this repository and can be pointed at by a path.
* **Operation** — a human or a schedule actually exercised it, and there is a dated
  record proving it. Mechanisms are cheap; operations are what audits test. Nearly
  every row below is *mechanism met, operation unproven*, and saying so plainly is
  the point of this document.

---

## 1. Evidence collection machinery

Four collectors live in `scripts/compliance/`. They share `common.sh` so that
argument handling, provenance stamping and database access cannot drift between
them — an auditor comparing two artefacts should see identical scaffolding.

| Collector | Emits | Reads | Answers |
|---|---|---|---|
| `scripts/compliance/collect_access_review.sh` | `collect-access-review.md` + `.privileged.csv` sidecar | `org_memberships`, `invitations`, `project_role_overrides`, `users`, `team_members` | Who can reach what, and which grants need a decision (CC6.1–CC6.3) |
| `scripts/compliance/collect_audit_export.sh` | `collect-audit-export.md` (+ `.csv` / `.json` when requested) | `audit_logs` over a date window | What actors did what, when (CC6.1, CC7.2, PI1.3) |
| `scripts/compliance/collect_ci_evidence.sh` | `collect-ci-evidence.md` | `.github/workflows/`, `.sast/`, local git history | Are change gates declared, and does history tie to cards (CC8.1, CC4.1) |
| `scripts/compliance/collect_backup_drill.sh` | `collect-backup-drill.md` | `scripts/backup/`, `docs/RUNBOOK-backup-dr.md`, systemd units | Has anyone proved a restore works (A1.2, A1.3, CC7.4) |

Behaviour that matters for evidence integrity:

* **Dated, append-only.** Each run writes `evidence/<UTC-stamp>/<collector>.md` and
  appends one line to `evidence/INDEX.tsv` (timestamp, collector, verdict, path,
  commit). Old runs are never overwritten, so a reviewer can see the trend.
* **Gitignored on purpose.** `evidence/` is in `.gitignore`: audit packets contain
  usernames, IPs and role assignments. Evidence leaves the building as a
  hash-listed attachment, never by cloning the repo.
* **Provenance stamped in every artefact** — collection time, host, commit, branch,
  head subject, and whether the working tree was dirty. An artefact describing an
  uncommitted tree says so rather than implying reproducibility.
* **Failures are recorded, not hidden.** If the database is unreachable, or the
  instance predates the tenancy migrations (`041`, `044`), the report states
  `STATUS=UNAVAILABLE` / `UNEVIDENCED` and names the missing precondition. A blank
  report would masquerade as "no privileged users" or "no audit events".
* **Offline by default.** Localhost or the local compose container only. The CI
  collector reaches the forge solely with an explicit `--with-api`, and says so in
  the artefact when it does.
* **`--strict` for pipelines.** Exits 1 while any GAP stands, so a scheduled job can
  nag; interactive runs stay quiet-friendly with `--quiet`.

Typical packet assembly for one review cycle:

```bash
scripts/compliance/collect_access_review.sh --org <customer-org>
scripts/compliance/collect_audit_export.sh --since 2026-10-01 --until 2027-01-01 --format csv
scripts/compliance/collect_ci_evidence.sh --since 2026-10-01
scripts/compliance/collect_backup_drill.sh
(cd evidence && find . -type f -print0 | xargs -0 shasum -a 256 > PACKET-SHA256SUMS)
```

---

## 2. Legend and scoreboard

| Marker | Meaning |
|---|---|
| **MET** | Mechanism exists in-repo *and* a dated artefact proves it operated. Rare by design. |
| **PARTIAL** | Mechanism exists; operation, coverage or persistence is incomplete. |
| **GAP** | No artefact in this repository supports the criterion. Ticket text in §8. |

### 3. Security

| Criterion | Objective | Repo evidence | Collector | Status |
|---|---|---|---|---|
| CC6.1 | Logical access is authorized, identified and authenticated | `platform/backend/middleware/jwt_validator.py` (Keycloak JWKS validation, `require_platform_admin`), `middleware/auth_middleware.py`, `utils/password_utils.py` (bcrypt), `utils/token_revocation.py` (jti deny-list), `setup_keycloak_realm.py` + `infra/ansible/roles/keycloak/` | — | **PARTIAL** |
| CC6.1 | Actions of authorised users are recorded | `platform/backend/services/audit.py` (single INSERT choke point, `log_admin_action`, org-scoped `list_audit_page`), `routers/crud.py` `audit_logs_router` (:1167, paginated, cap 200), `migrations/versions/044_audit_logs_org_id.py`, UI `platform/frontend/pages/AuditLogPage.tsx` | `collect_audit_export.sh` | **PARTIAL** |
| CC6.2 | New users are registered and authorised through a controlled process | `routers/orgs.py` (invite lifecycle: hashed single-use tokens, 7-day expiry, conditional-update race guard), `migrations/versions/041_org_tenancy_schema.py` (`invitations`), `services/idp_group_mapping.py` + `platform/docs/IDP-GROUP-MAPPING.md` (IdP group → role suggestion), `routers/scim.py` + `platform/docs/SCIM-PROVISIONING.md` (Okta/Entra joiner flow) | `collect_access_review.sh` | **PARTIAL** |
| CC6.3 | Least privilege; access removed promptly on change of role/departure | `config/roles.py` (permission matrix), `middleware/multi_tenant.py` (`check_project_access`, `enforce_project_isolation` → 403 `PROJECT_ACCESS_DENIED`), `project_role_overrides` table, `repositories/org_repository.py` | `collect_access_review.sh` | **PARTIAL** |
| CC6.3 | Tenant separation is enforced, not merely intended | `migrations/versions/043_rls_policies.py` (PostgreSQL RLS), `platform/backend/tests/isolation/` (cross-tenant read, missing tenant, 200-way parallel pooling, cache-key isolation, RLS proofs), `.github/workflows/isolation-gate.yml` (declared tally contract: 29 gated / 26 bare-local) | `collect_ci_evidence.sh` | **PARTIAL** |
| CC6.6 | Boundary protection against misuse | `middleware/rate_limiting.py` + `utils/rate_limiter.py` (`org_aware_key_func` stops one tenant exhausting another's quota), `utils/prompt_sanitizer.py` (template-injection patterns), `utils/workspace_security.py` (`validate_path` traversal defence), `utils/ws_auth.py` | — | **PARTIAL** |
| CC6.7 | Information in transit is protected | `infra/nginx/vault-iacgenie.conf` (TLS vhost), `infra/systemd/certbot-renew.{service,timer}`, `infra/scripts/certbot-auto.sh`, `cert_expiry` alert in `infra/configs/prometheus/prometheus-alerts.yml` | — | **PARTIAL** |
| CC6.8 | Threats from unauthorized software are reduced | `.sast/` toolchain (`Dockerfile`, `ruff.toml`, `bandit.toml`, `semgrep.yml`, `gitleaks.toml`, `mypy.ini`, `sast-parse.py`), `.github/workflows/sast-platform.yml` (Ruff/Bandit/Semgrep/Mypy/Flake8/Gitleaks), `.github/workflows/sast-lightserp.yml` | `collect_ci_evidence.sh` | **PARTIAL** |
| CC7.1 | Deficiencies are identified from routine monitoring | `infra/configs/prometheus/prometheus-alerts.yml` (`service_down`, `disk_full`, `backup_failed`, `oom_killed`, `host_unreachable`, `cert_expiry`), `infra/configs/loki/` + `infra/configs/promtail/`, `routers/observability.py`, `routers/monitoring_webhooks.py`, `infra/MONITORING.md` | — | **PARTIAL** |
| CC7.2 | Vulnerabilities and configuration anomalies are monitored | `services/drift/` (scheduled drift scans + notifications), `services/aws_config_relay.py` + `platform/docs/AWS_CONFIG_RELAY.md`, `services/shadow_infra_detector.py`, `platform/docs/SHADOW-INFRA.md` | — | **PARTIAL** |
| CC7.3 / CC7.4 | Incidents are evaluated, responded to, and communicated | `docs/RUNBOOK-backup-dr.md` §12 (escalation ladder), `infra/scripts/rollback.sh`, `middleware/error_handling.py`, `services/error_classifier.py`, `routers/remediation.py` (guarded remediation with approval) | — | **GAP** |
| CC8.1 | Changes are authorised, designed, developed, approved and tested | `.github/workflows/isolation-gate.yml`, `sast-platform.yml`, `release-gate.yml` (+ `platform/docs/RELEASE-GATE.md`), `dco.yml` (sign-off), `Makefile` (`license-headers-check`), `WORKSPACE-CONVENTIONS.md` (migration-numbering rule) | `collect_ci_evidence.sh` | **PARTIAL** |
| CC9.2 | Vendor/business-associate risk is managed | Implicit only: BYO LLM endpoints (`platform/docs/LLM-HOSTING.md`), `services/smtp2go_email_service.py`, cloud adapters in `services/cloud_adapters/` | — | **GAP** |

Reading notes:

* The audit trail is the strongest asset here and the weakest guarantee. Writes funnel
  through `services/audit.py`, which is exactly what makes an export trustworthy — the
  `DELETE /api/audit-logs/{project_id}/{log_id}` route once mounted by
  `routers/audit_logs.py` was removed on 2026-12-15 (ST-8/GAP-AUD-1, fenced by
  `tests/test_audit_append_only.py`), but there is still no retention/WORM policy, and
  `AUDIT_WRITE_DISABLED` can still silence the trail globally with no database-visible
  record of having been set. See **GAP-AUD-2/3**.
* Tenant separation is unusually well evidenced for a product this young: the isolation
  suite is a merge gate with a declared tally contract, and the RLS proofs run against a
  real PostgreSQL service rather than a SQLite proxy. What is missing is the *period*
  dimension — proof that the gate ran for every change in the window (**GAP-CM-3**).
* Access review data is queryable but not decidable: the collectors produce the census,
  a human still has to justify each privileged seat and sign (**GAP-ACC-1**), and
  departure-driven revocation is manual (**GAP-ACC-2**; SCIM inbound is the intended fix).

### 4. Availability

| Criterion | Objective | Repo evidence | Collector | Status |
|---|---|---|---|---|
| A1.1 | Capacity is maintained to meet objectives | `charts/iacgenie/` (Helm, lite/HA presets), `infra/docker-compose/docker-compose.base.yml` (`deploy.resources` per service), `platform/docs/LLM-HOSTING.md` (VRAM/control-plane sizing), `platform/docs/DEV-STACK.md` | — | **PARTIAL** |
| A1.2 | Data is backed up and recovered per obligations | `scripts/backup/pg_backup.sh` (`pg_dump -Fc`, checksums, age/GPG encryption, rotation), `scripts/backup/mc_mirror_minio.sh`, `scripts/backup/restore.sh` (row-count equality, refuses non-empty target), `scripts/backup/systemd/*.timer`, `docs/RUNBOOK-backup-dr.md`, `infra/DISASTER-RECOVERY.md` | `collect_backup_drill.sh` | **GAP** |
| A1.3 | Recovery activities are tested | `docs/RUNBOOK-backup-dr.md` §8 (nine-step quarterly drill), §9 (append-only drill log), `scripts/bundle/selftest.sh`, `scripts/bundle/assets/bundle.sh.in` (`verify`/`smoke`) | `collect_backup_drill.sh` | **GAP** |
| CC7.4 | Incidents are responded to within commitments | `docs/RUNBOOK-backup-dr.md` §12, `infra/scripts/rollback.sh`, `docs/RUNBOOK-upgrades.md` (maintenance-window upgrade with mandatory pre-upgrade dump) | — | **GAP** |
| CC7.5 | Systems are recovered from disruption | `docs/VERSION-COMPAT.md` + `docs/RUNBOOK-upgrades.md` (forward-only alembic chain), `infra/scripts/backup_openbao.py` (raft snapshot path), `platform/backend/services/state_backend.py` (state durability in MinIO) | — | **PARTIAL** |
| A1.1 (runtime health) | Degradation is detected before users notice | `platform/backend/services/health_service.py`, `infra/HEALTH-CHECKS.md`, `platform/run_local.sh verify`, release-gate smoke stage | — | **PARTIAL** |

The availability story is honest about itself, which is the best available starting
position: `docs/RUNBOOK-backup-dr.md` §0 lists what is *proved* versus *promised*, and
§7 leaves measured dump/restore times as `_not measured_` until a drill earns them.
Tooling exists and is executable; **no drill has been recorded**, so A1.2/A1.3 are GAPs
rather than PARTIALs. Running `collect_backup_drill.sh` today returns
`STATUS=GAP - no restore drill recorded`, and that sentence is the single most useful
line in this file. Close **GAP-AVL-1** first: everything downstream (RPO/RZO credibility,
customer questionnaires, the Type 2 window) waits on it.

### 5. Confidentiality

| Criterion | Objective | Repo evidence | Collector | Status |
|---|---|---|---|---|
| C1.1 | Confidential information is identified and protected | `platform/backend/services/state_encryption.py` (OpenTofu state encrypted via OpenBao Transit), `docs/RUNBOOK-state-encryption.md`, `utils/crypto.py` (Fernet-wrapped API keys), `infra/OPENBAO-SECRETS.md`, `infra/ansible/roles/openbao/` | — | **PARTIAL** |
| C1.1 | Backups do not become the soft underbelly | `scripts/backup/pg_backup.sh` (`--encrypt-to`/`--gpg-recipient`, `--require-encryption`), `docs/RUNBOOK-backup-dr.md` §5 (threat model: the dump contains every credential the app stores) | `collect_backup_drill.sh` | **PARTIAL** |
| C1.2 | Disposal/end-of-life protects confidential data | Simulation lifecycle destroys ephemeral infrastructure (`destroy_due_at`, retention descriptors in `docs/QA-VFY-ACCEPTANCE-REPORT.md` lineage), but no customer-data erasure procedure exists | — | **GAP** |
| CC6.1 | Cross-tenant confidentiality of stored data | `migrations/versions/043_rls_policies.py`, `middleware/multi_tenant.py`, `utils/cache_keys.py` (tenant-scoped cache keys), `tests/isolation/test_rls_enforcement.py` | `collect_ci_evidence.sh` | **PARTIAL** |
| CC6.3 | Secret custody | OpenBao for production secrets (`WORKSPACE-CONVENTIONS.md`), `scripts/init-git-secret.sh` (encrypted bootstrap material), `.gitignore` rules excluding `.env`, `*.pem`, `*.key`, vault keys | `collect_ci_evidence.sh` | **PARTIAL** |
| IP protection | Licensing posture is unambiguous | Root `LICENSE` (MPL-2.0), `ee/LICENSE` (BUSL-1.1), `docs/OPEN-CORE.md`, `CONTRIBUTING.md` (DCO), `scripts/licensing/add_headers.py` + `make license-headers-check` | — | **MET** |

Secrets hygiene deserves one caution for the audit: `.sast/gitleaks.toml` documents
that `lc-keycloak.env` and `grafana-datasources.yml` historically carried **real**
credentials and are deliberately still flagged. Rotating anything those files ever held
belongs in the same ticket as **GAP-CONF-1**, because "the scanner kept shouting and we
kept the file" is not an answer an auditor accepts twice.

### 6. Processing Integrity

| Criterion | Objective | Repo evidence | Collector | Status |
|---|---|---|---|---|
| PI1.2 | Processing is complete, valid, accurate | Ordered gates before any human sees a proposal: `platform/backend/services/gates/` (`syntax_g1.py`, `policy_g2.py`, `semantic_g3.py`, `sandbox_g4.py`), `platform/docs/GATES.md`, `routers/gates.py` | — | **PARTIAL** |
| PI1.3 | Completion is tracked and reported | Approval chain `routers/approvals.py` + `repositories/plan_approval_repository.py` + `services/approvals/windows.py` (change windows), audit trail via `services/audit.py`, `platform/frontend/pages/HumanReviewQueuePage.tsx` | `collect_audit_export.sh` | **PARTIAL** |
| PI1.4 | Processing remains reliable under load/failure | `services/error_classifier.py`, `middleware/rate_limiting.py`, Celery workers (`infra/docker-compose/docker-compose.base.yml` `celery_worker`/`celery_beat`), guarded-autonomy settings (`services/remediation/`) | — | **PARTIAL** |
| PI1.5 | Operational data is accurate and timelier than the alternatives | Pricing fail-closed on unknown rates (`UNKNOWN_PRICE`, never a silent `$0`), `services/pricing/`, air-gap snapshot export `platform/backend/scripts/export_price_snapshots.py` + `platform/docs/AIRGAP.md`, `services/metrics_service.py` | — | **PARTIAL** |
| Input integrity | Malformed/hostile input is rejected before processing | `middleware/validation.py`, `utils/prompt_sanitizer.py`, `utils/workspace_security.py`, `services/import_lint.py` | — | **PARTIAL** |

The gate architecture is the strongest Processing-Integrity argument in the product: an
AI-proposed infrastructure change must survive syntax, policy and semantic checks before
a human approve button appears, and denials carry explanations. What is missing is the
administrative wrapper — no documented acceptance thresholds, no record that gate
results are periodically reviewed for false negatives (**GAP-PI-1**).

### 7. Privacy

| Criterion | Objective | Repo evidence | Collector | Status |
|---|---|---|---|---|
| P1.1 / P1.2 | Disclosure of practices; choices offered | `platform/frontend/pages/PrivacyPolicyPage.tsx`, `TermsOfServicePage.tsx`, `AcceptableUsePolicyPage.tsx`, `ContactUsPage.tsx` | — | **PARTIAL** |
| P3 / P4 | Choice and consent around collection/use | Signup + email verification (`pages/CompleteSignupPage.tsx`, `VerifyEmailPage.tsx`), `services/oauth_service.py` (federated identity), `services/email_service.py` / `smtp2go_email_service.py` (transactional mail processor) | — | **PARTIAL** |
| P5 | Use, retention, disposal of personal information | Audit rows carry `ip_address` and `user_agent` (`audit_logs` DDL in `0001_initial_schema.py`); no retention schedule, no erasure path — and `routers/audit_logs.py` permits deletion by any caller who owns the row | — | **GAP** |
| P6 | Third parties/disclosures are controlled | Processors implied by code (`smtp2go_email_service.py`, cloud adapters, BYO LLM endpoints) with no register, DPAs or review cadence | — | **GAP** |
| P7 | Individuals can access, amend, delete their data | Users can read their own audit slice (`routers/crud.py` org-scoped listing) and profile/settings (`pages/SettingsPage.tsx`); no data-subject-request workflow, no export-all, no erase | — | **GAP** |
| P8 | Contracts demonstrate effectiveness | No privacy programme artefacts in-repo (no DPIA, no data map, no breach-notification procedure) | — | **GAP** |

Privacy is the thinnest family here and it should stay visibly thin rather than be
papered over. The product stores personal data (emails, IPs, role assignments, generated
infrastructure descriptions) and offers no retention clock, no erasure routine and no
DSR intake. Two concrete consequences worth fixing first: audit rows retain client IPs
indefinitely (**GAP-PRIV-2**), and the only "deletion" primitive in the audit subsystem is
an ad-hoc DELETE endpoint, which solves the privacy complaint by destroying the security
evidence (**GAP-AUD-1** and **GAP-PRIV-3** pull in opposite directions — the resolution is
retention-plus-redaction, not deletion).

---

## 8. Gap register — remediation tickets

Each entry is written so it can be pasted into the tracker unchanged. Owners are
*suggestions*; the platform lead confirms. "Blocking" means an auditor would reasonably
stop on it.

### GAP-AVL-1 — Perform and record the first restore drill *(blocking)*
**Owner:** `iacgenie-devops` · **Effort:** 1 sprint · **Blocks:** A1.2, A1.3
> Run the nine-step drill in `docs/RUNBOOK-backup-dr.md` §8 against a staging stack:
> fresh `pg_backup.sh` dump, checksum verify, quiesce writers, `restore.sh --into
> iacgenie_dr --create-target`, row-count equality, object mirror comparison, OpenBao KEK
> decryption, health check, then write the §9 log entry and populate §7 measurements.
> **Done when:** `scripts/compliance/collect_backup_drill.sh` reports `STATUS≠GAP` and the
> artefact is attached to the audit packet.

### GAP-AVL-2 — Put the drill on a calendar *(blocking for Type 2)*
**Owner:** `iacgenie-devops` · **Effort:** S
> Quarterly recurrence exists only as prose. Add a recurring reminder/calendar entry with
> a named owner and deputy per quarter, and record the slip-escalation rule from §8 in the
> ops rota. **Done when:** two consecutive quarters show entries in the §9 log.

### GAP-AUD-1 — Make the audit trail append-only *(blocking)* — **RESOLVED at the API layer (2026-12-15)**
**Owner:** `iacgenie-backend` · **Effort:** M
> **Resolved (ST-8, 2026-12-15).** `platform/backend/routers/audit_logs.py` no longer
> mounts `DELETE /api/audit-logs/{project_id}/{log_id}`; the route and its `delete_audit_log`
> service method were removed, and the append-only guarantee is fenced by
> `platform/backend/tests/test_audit_append_only.py` (source fence + route-table check +
> 405 surface check). Honest residual: the ticket's database-level guard ("revoke DELETE
> for the application role") remains **open** as ops hardening under **GAP-AUD-2**.
> Original ticket text: `platform/backend/routers/audit_logs.py` exposed
> `DELETE /api/audit-logs/{project_id}/{log_id}` gated only by `verify_access_token`.
> Either remove the route or restrict it to a break-glass role that writes a compensating
> audit record, and add a database-level guard (revoke DELETE for the application role).
> **Done when:** no authenticated path deletes an audit row, covered by a test in
> `platform/backend/tests/`.

### GAP-AUD-2 — Define and implement audit retention *(blocking)*
**Owner:** `iacgenie-backend` + `iacgenie-security` · **Effort:** M
> Decide retention (suggest 400 days hot + archived cold), implement a purge/redaction job,
> and document it. Purging must redact (`ip_address`, `user_agent`) rather than drop rows so
> statistical completeness survives. **Done when:** a scheduled job exists, its first run is
> recorded, and the retention statement appears in the privacy policy.

### GAP-AUD-3 — Record the audit kill-switch state
**Owner:** `iacgenie-security` · **Effort:** XS
> `AUDIT_WRITE_DISABLED` can silence the trail. Surface its effective value in the health/
> diagnostics endpoint (never writable remotely) and capture it in every evidence packet.
> **Done when:** `collect_audit_export.sh` can state the switch value from the system itself.

### GAP-ACC-1 — Persist the access-review sign-off *(blocking)*
**Owner:** `iacgenie-security` + `iacgenie-backend` · **Effort:** M
> Reviews happen nowhere durable. Add an `access_reviews` table (period, reviewer, census
> digest, dispositions, attestations) plus an admin endpoint/UI, seeded from the collector
> output. **Done when:** at least one signed review is queryable and exportable.

### GAP-ACC-2 — Automate departure-driven revocation
**Owner:** `iacgenie-backend` · **Effort:** M
> SCIM (`routers/scim.py`, `platform/docs/SCIM-PROVISIONING.md`) admits the joiner path; the
> leaver path still depends on an administrator noticing. Wire SCIM `ACTIVE=false` to
> membership suspension + token revocation (`utils/token_revocation.py`) and audit both.
> **Done when:** disabling a SCIM user demonstrably removes access within one request cycle.

### GAP-CM-1 — Capture forge governance settings as evidence
**Owner:** `iacgenie-devops` · **Effort:** XS
> Branch protection, required reviews, and signed-commit enforcement live in provider
> settings, invisible to a clone. Export them (API screenshot or JSON) per audit period and
> attach next to `collect-ci-evidence.md`. **Done when:** the packet contains provider-side
> proof, not only in-tree workflow declarations.

### GAP-CM-2 — Add CODEOWNERS and a PR template
**Owner:** `iacgenie-devops` · **Effort:** XS
> Neither `.github/CODEOWNERS` nor `.github/pull_request_template.md` exists, so reviewer
> identity and change narrative depend on individual habit. Add both; the template should
> ask for the control impacted and the evidence link. **Done when:** `collect_ci_evidence.sh`
> stops reporting them as missing artefacts.

### GAP-CM-3 — Bind commits to workflow runs
**Owner:** `iacgenie-devops` · **Effort:** S
> Today a reviewer must manually pair a commit with a run URL. Have the release/isolation
> gates emit a run-index artefact (commit SHA → run URL → verdict) into the evidence pack.
> **Done when:** any commit in the audit window can be traced to a gate verdict mechanically.

### GAP-SDLC-1 — Automated dependency vulnerability scanning
**Owner:** `iacgenie-devops` · **Effort:** S
> SAST covers first-party code; nothing watches third-party packages (no `.github/dependabot.yml`,
> no renovate). Enable Dependabot/ Renovate plus an image CVE scan (syft/grype already appear
> in the release gate) and triage cadence. **Done when:** CVE advisories arrive automatically
> and a triage SLA is documented.

### GAP-INC-1 — Written incident-response plan
**Owner:** `iacgenie-security` · **Effort:** M · **Blocks:** CC7.3/CC7.4
> Escalation contacts exist inside runbooks; there is no IR plan (severity classes, comms
> templates, post-mortem duty, regulator/customer notification clocks). Draft it, tabletop it
> once, and reference it from the runbooks. **Done when:** a dated plan exists and a tabletop
> record accompanies it.

### GAP-VEN-1 — Vendor / subprocessor register
**Owner:** `iacgenie-product` + `iacgenie-security` · **Effort:** M · **Blocks:** CC9.2, P6
> Maintain a register of processors (mail, LLM endpoints, cloud APIs, hosting) with purpose,
> data category, DPA status and review date; reconcile it against the privacy policy.
> **Done when:** every outbound integration in `platform/backend/services/` maps to a row.

### GAP-CONF-1 — Data retention, erasure and secret-rotation closure
**Owner:** `iacgenie-security` · **Effort:** M · **Blocks:** C1.2, P5
> Publish a retention schedule per data class, implement erasure for customer-initiated
> requests, and rotate any credential that `.sast/gitleaks.toml` historically flagged
> (`lc-keycloak.env`, `grafana-datasources.yml`). **Done when:** retention is documented, an
> erasure rehearsal is recorded, and the flagged credentials are confirmed rotated.

### GAP-PRIV-1 — Data map / lightweight DPIA
**Owner:** `iacgenie-product` · **Effort:** M
> No inventory of personal data, purposes, lawful basis or transfers exists in-repo. Produce
> `docs/DATA-MAP.md` covering control-plane tables, audit fields (incl. IPs), LLM prompts and
> telemetry. **Done when:** the map is reviewed annually and referenced by the privacy policy.

### GAP-PRIV-2 — Audit-log personal-data minimisation
**Owner:** `iacgenie-backend` · **Effort:** S
> `audit_logs.ip_address` / `user_agent` are personal data retained indefinitely. Truncate or
> hash after the hot window (ties to GAP-AUD-2) and disclose in the privacy policy.
> **Done when:** retention job truncates these columns on schedule.

### GAP-PRIV-3 — Data-subject-request workflow
**Owner:** `iacgenie-backend` + `iacgenie-product` · **Effort:** L
> No intake, export-all or erase path for individuals. Implement an admin-facing DSR queue
> (export + redact, never silent delete) with audit records of the request itself.
> **Done when:** a rehearsed DSR completes end-to-end and is evidenced.

### GAP-PI-1 — Gate-threshold review record
**Owner:** `iacgenie-security` · **Effort:** S
> Gates judge proposals but nobody reviews the judges. Sample gate outcomes quarterly for
> false negatives/positives and record the review. **Done when:** a dated review note exists
> alongside `platform/docs/GATES.md`.

---

## 9. Scoreboard

Counts are of the rows in §3–§7 of this file (regenerate after editing the tables):

| Family | MET | PARTIAL | GAP |
|---|---|---|---|
| Security (CC4/CC6/CC7/CC8/CC9) | 0 | 11 | 2 |
| Availability (A1.x, CC7.4/7.5) | 0 | 3 | 3 |
| Confidentiality (C1.x, CC6.x) | 1 | 4 | 1 |
| Processing Integrity (PI1.x) | 0 | 5 | 0 |
| Privacy (P1–P8) | 0 | 2 | 4 |
| **Total** | **1** | **25** | **10** |

Sequencing advice, cheapest first: the XS/S tickets (GAP-CM-1, GAP-CM-2, GAP-AUD-3,
GAP-SDLC-1, GAP-PRIV-2) convert several PARTIALs into evidenced controls in under a day
each. The ticket that unlocks everything else is **GAP-AVL-1** (perform the drill —
without it Availability has no operating evidence at all). (GAP-AUD-1 closed at the API
layer on 2026-12-15; remaining audit work is retention under **GAP-AUD-2**.)

---

## 10. Operating rhythm

| Frequency | Activity | Artefact |
|---|---|---|
| Every change | Push through `isolation-gate.yml`, `sast-platform.yml`, `dco.yml` | Workflow runs (attach per GAP-CM-3) |
| Monthly | `collect_access_review.sh` + `collect_audit_export.sh`; disposition the exception tables | Dated `evidence/` folders + `INDEX.tsv` line |
| Monthly | Triage dependency advisories once GAP-SDLC-1 lands | Advisory tickets |
| Quarterly | Restore drill per `docs/RUNBOOK-backup-dr.md` §8, then `collect_backup_drill.sh` | Drill-log entry + collector artefact |
| Quarterly | Signed access review (GAP-ACC-1) and gate-outcome sample (GAP-PI-1) | Sign-off record |
| Semi-annually | Vendor register reconciliation (GAP-VEN-1), retention/erasure rehearsal (GAP-CONF-1) | Register + rehearsal note |
| Annually | Refresh this document; re-derive every path claim against the tree | Updated `docs/SOC2-CONTROLS.md` |

Refresh discipline matters more than it sounds: a controls map that cites files which have
moved is worse than no map, because it teaches the auditor that the rest is unreliable too.
When you edit this file, re-check every path — `ls` beats memory.

---

## 11. Explicit non-claims

* No auditor has examined this system; nothing here constitutes assurance.
* "Mechanism exists" is not "control operates". Rows marked PARTIAL say which half is missing.
* Evidence produced by the collectors reflects the database it queried. A developer laptop
  at alembic `032` proves nothing about a production instance at `048` — the artefact says
  which schema it saw, and reviewers must collect against the environment under audit.
* The isolation gate measures containment on a shared runner; `platform/docs/RELEASE-GATE.md`
  documents the residual risk rather than hiding it. Carry that caveat into any customer
  conversation about "air-gapped".
* Typographical honesty: where a runbook says `_not measured_`, this document agrees.

