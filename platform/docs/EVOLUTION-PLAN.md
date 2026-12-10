# IaCGenie Evolution Plan — From Prompt-to-Code to End-to-End Infra Deployment & Management Platform

**Version:** 1.0 · **Date:** 2026-12-09 · **Author:** Senior UX/Product-Engineering review (with deep-research backing per feature)
**Companion documents:** `REPORT.md` + `MANIFEST.md` (UX audit, 79 screenshots, 2026-12-09) in `iacgenie-ux-audit/`
**Scope:** Features F1, F2, F3, F5, F6, F7, F8, F9 (F4 unused in requester's numbering) + full remediation of every UX-audit finding.

---

## 0. Executive summary

IaCGenie today is a prompt→OpenTofu generator with an agentic review pipeline, sitting on a strong self-hosted substrate (Postgres, Redis, MinIO, OpenBao, Keycloak, Gitea, Celery, Nginx, Compose). The UX audit showed the current journey is broken at every critical junction (default model unreachable, routing lies, pages 404, cross-tenant notification leak, rate limiter punishing users). This plan therefore runs **two parallel tracks**:

- **Track U (Stabilize):** fix every audit finding in three waves (U0 trust/security hotfixes → U1 journey → U2 polish). Without this, no new feature can be trusted.
- **Track E (Evolve):** eight research-backed feature workstreams that turn the generator into a full **deployment + management platform**: multi-tool execution (OpenTofu + Ansible/Chef/Puppet), state persistence & drift detection, an Architect agent proposing multiple priced designs, AWS-first multi-cloud readiness, brownfield import, continuous monitoring with AI-assisted remediation, multi-user tenancy, and complete self-hostability.

Three strategic decisions shape everything:

1. **Local-LLM-only is a feature, not a limitation.** All agents run against the OpenAI-compatible endpoint at `127.0.0.1:8000` through the existing LiteLLM router. We compensate for model imperfection with **catalog-constrained generation** (recipes/templates, not free-form HCL), **validator-centered pipelines** (tofu validate, Conftest/OPA, Checkov/Trivy, sandbox apply), and **repair loops** — the pattern validated by 2025-26 research (arXiv 2510.03902; SafeFixAgent, IEEE 2026).
2. **Self-hostability dictates technology choices.** Embedded, versioned AWS price-list snapshots (no cloud pricing APIs required at runtime), OpenBao-encrypted state (OpenTofu ≥1.7 supports OpenBao as a state-encryption key provider natively), MinIO as the S3-compatible state/artifact backend, pull-based (outbound-only) monitoring so customers need no ingress, and signed offline license files.
3. **AWS depth before cloud breadth.** No cross-cloud IR/DSL now; instead cheap adapter seams (a `cloud` dimension, `CloudAdapter` protocol, per-cloud module interface contracts) so GCP/Azure slot in later without rewriting. Research consensus (HashiCorp guidance, Crossplane/kro experience reports): abstract naming/tags/policy/contracts, never networking or managed databases.

**Estimated program:** 5 waves ≈ 18 weeks to a demonstrable end-to-end platform (Wave 0 stability immediately; Waves 1-4 feature delivery; Wave 5 = GCP GA + enterprise extras), executable by a small team because ~40% of the scaffolding already exists in the repo (see §2.1).

---

## 1. Guiding constraints & principles

| Constraint | Consequence |
|---|---|
| Local LLM only, port 8000 (OpenAI-compatible, Qwen4-35B MoE, 1M ctx) | Formal **LLM Gateway** (health probe, model registry, default = local endpoint); constrained generation from catalogs; validators + repair loops; no feature may assume a frontier cloud AI API |
| AWS prime; GCP/Azure future | `cloud` dimension + adapter seams now; modules per cloud with identical interfaces; pricing adapters per cloud; no premature abstraction |
| Completely self-hostable | Offline bundles (images + compose/Helm + SBOM + signatures), OpenBao secrets, MinIO storage, outbound-only integrations, signed offline licenses, no phone-home by default |
| Security-first (existing culture: 127.0.0.1 binds, tunnel edge) | Tenant isolation via Postgres RLS + FORCE; state encrypted with OpenBao-held KEKs; policy packs in a separate repo agents cannot edit; approver ≠ detector/author |
| Existing stack is the platform | Build on: Celery beat (schedulers), MinIO (state/artifacts), OpenBao (keys/secrets), Keycloak (authN), Gitea (code), smtp2go (email), notification/alerting services, sim_lifecycle/sim_profiles/sim_templates (sandbox applies), snapshot endpoints, `iac_state.py`, `pipeline_phases.py`, `CostEstimationPanel.tsx`, `RepairDiffModal.tsx`, `DiffPanel.tsx`, audit_logs, team_members, cloud_credentials, git router |

**Non-goals (now):** Kubernetes-native reconciliation engine (Crossplane/kro) — revisit only if customers demand it; day-one GCP/Azure modules; auto-apply-to-prod without human approval (ever, by default); redistributing Chef/Puppet commercial binaries (customers supply licenses; we integrate).

---

## 2. Current baseline

### 2.1 What already exists (build on it)

- **Backend (FastAPI):** routers for auth, projects, generations, workflow, pipeline, `tofu` (fmt/init/validate/plan/apply/destroy/revert/status/file/snapshots/sim-*), `state`, `persistence` (session states, iterations, artifacts, idempotency), observability, agents, `llm` (LiteLLM router with fallback chains), deployments, billing, audit_logs, api_keys, team_members, cloud_credentials, git, integrations, webhooks, ws_pipeline, metrics, sandbox, secrets, artifacts, code. Celery worker exists. Alembic migrations in place.
- **Models:** `models/iac_state.py`, `models/pipeline_phases.py`, `models/domain/pipeline_models.py`, provider registry (ollama/openai/gemini/claude/mistral/custom).
- **Services:** ai_service, alerting_service, notification_service, plan_pipeline, **sim_lifecycle / sim_profiles / sim_templates** (simulation sandboxes — directly reusable for Gate-4 sandbox applies), tofu_runner + sidecar (OpenTofu v1.12.5 confirmed in container), webhook_service, error_classifier, health_service, smtp2go email.
- **Frontend:** agentic pipeline components — `PromptCanvas`, `PipelineRail`, `DiffPanel`/`DiffTabPanel`/`MonacoDiffPreview`, `TofuPlanOutput`, `OpenTofuTabPanel`, `ObservabilityTabPanel`, `SessionTable`, **`CostEstimationPanel`** (upgrade, don't rebuild), **`RepairDiffModal`** (reuse for AI remediation proposals), `ConversationalClarifyAgent`, `InlineReviewPanel`, `DeploymentActionBar`; shell with sidebar/topbar/notification bell/theme; Settings page with proper ARIA tablist.
- **Infra:** unified Compose stack (postgres, pgbouncer, redis, minio, openbao, keycloak, gitea, nsqd, loki/prometheus/grafana, nginx, cloudflared), dev stack scripted (`run_local.sh`), seed scripts.

### 2.2 What is broken (from the 2026-12-09 audit — full detail in REPORT.md)

P0 cluster: default model unreachable → first generation fails with raw LiteLLM stack traces; unnamed icon-only submit button; cross-tenant notification leak; `/pipelines/:id` route missing (renders Dashboard under "Pipeline Detail" title); slash-containing auto IDs ("Pipeline 09/12/2026"); six stage routes render one identical component; billing/api-keys/audit-logs 404 for every new project; human-review 400 masked as "no reviews"; rate limiter keyed on proxy IP with generic "unexpected error"; triplicated UI strings; dead CTAs/footer links; stub Workspace Manager; api-docs hardcoded `localhost:8000/openapi.json`; favicon 404; vocabulary chaos (Project/Workspace/Run/Pipeline/Session); ⌘K searches pages only; Danger Zone buried in AI Models tab; no first-run wizard.

---

## 3. Target architecture

```
                         ┌──────────────────────────── CONTROL PLANE ────────────────────────────┐
 User/CI ──HTTPS──▶ Nginx/Edge ──▶ FastAPI (routers: existing + NEW: architect, cost, drift,     │
                                   monitoring, remediation, import, orgs, license, system)        │
                                        │            │                    │                        │
                                   Celery beat ◀─────┴──── Celery workers │                        │
                                   (drift scans, price sync,              ▼                        │
                                    schedules, reminders)          PostgreSQL (RLS multi-org)      │
                                        │                        MinIO (state, artifacts,          │
                                        ▼                        bundles, price snapshots)         │
                                  OPENBAO (KEKs for state      Keycloak (authN) · Gitea (code)     │
                                  encryption, cloud creds,     smtp2go (alerts) · OpenBao transit  │
                                  secrets, license keys)                                           │
                         └─────────────────────────────────────────────────────────────────────────┘
                                          │  enqueue runs (WebSocket/ws_pipeline for live tails)
                                          ▼
                         ┌──────────────────────── DATA PLANE (runners) ───────────────────────────┐
                         │ iacgenie-runner-tofu   (OpenTofu pinned; existing)                      │
                         │ iacgenie-runner-cm-ansible / -chef / -puppet  (NEW, slim per tool)      │
                         │ iacgenie-runner-scan   (discovery/import: boto3, aws2tf-class gens)     │
                         │ iacgenie-runner-sandbox(LocalStack/sim profiles — exists as sim_*)      │
                         │ common base: tofu, git, ssh, awscli, openbao-cli, conftest, trivy       │
                         └─────────────────────────────────────────────────────────────────────────┘
                                          ▲ outbound-only (no customer ingress required)
                         ┌──────────────────────── EDGE AGENTS (customer AWS acct, OPTIONAL) ──────┐
                         │ tiny CFN stack: Config recorder + rules + EventBridge → HTTPS webhook    │
                         │ (HMAC-signed) for near-real-time drift; pull-based polling is the        │
                         │ default and works behind firewalls                                       │
                         └─────────────────────────────────────────────────────────────────────────┘
                                          │
                         ┌──────────────────────── AGENT PLANE (local LLM) ────────────────────────┐
                         │ LLM Gateway (LiteLLM router @ :8000, health probe, registry, budgets)    │
                         │ Agents: Clarify · Architect (recipe-constrained) · Generator ·           │
                         │ Remediation (diff proposer) · Critic (second-pass validator)             │
                         │ Validators: tofu validate/fmt · Conftest(OPA, separate policies repo) ·  │
                         │ Checkov/Trivy · ansible-lint/puppet-syntax · plan-diff classifier ·      │
                         │ sandbox apply + smoke                                                     │
                         └─────────────────────────────────────────────────────────────────────────┘
```

**Pipeline DAG evolution** (extends `pipeline_phases.py`):

```
clarify → architect(F3, new) → generate(tofu) → static-analysis → plan-review
       → apply-review → APPLY(tofu) → configure(F1, optional CM stage: ansible|chef|puppet)
       → verify(smoke/InSpec/noop) → register-monitoring(F7) → [continuous loop:
           drift scan → alert → AI proposal(F7) → gated review → approved apply → rollback artifact]
```

Stage routes become genuinely distinct components (fixes audit P0-3); `/pipelines/:id` gets a real route + outcome-first detail page.

---

## 4. Feature plans

### F1 — OpenTofu provisioning + configuration management (Ansible / Chef / Puppet)

**Research findings.**
- Harness IaCM's proven 5-stage pattern: *Provision → Resolve targets (inventory from state/outputs) → Attach context (vars/secrets) → Point at Git → Run CM step in the same controlled pipeline*; dynamic inventory keeps targets aligned with TF/OTF state. [OFFICIAL — developer.harness.io]
- HashiCorp validated-patterns: Terraform/OTF = greenfield, idempotent, stateful provisioning; Ansible = brownfield, mutable, day-2 config over dynamically discovered inventory; hybrid via workspace notifications/EDA. [OFFICIAL]
- Spacelift: native Ansible integration chained with provisioning stacks (outputs feed CM), OPA policies at every decision point, drift detection with policy-driven remediation, private/public workers, SaaS **and air-gapped self-hosted**. Validates our exact target shape. [VENDOR]
- Kestra: `local-exec`/`null_resource` provisioners are a last resort (failure taints resources, runs only at creation, no retry/rerun) → orchestrate CM as a **first-class pipeline stage**, never a provisioner. [COMMUNITY]
- Chef's own engineering stance: **why-run is unreliable as a drift/compliance oracle** (resources mutate each other; no-op observes in isolation; separation-of-duties demands an independent verifier) → use **InSpec** profiles for Chef-side verification. [OFFICIAL — chef.io blog]
- Puppet: agent-based continuous enforcement (~30-min cycles), PuppetDB facts/compliance history; **Bolt** for agentless tasks/plans/inventory. [COMMUNITY/VENDOR]
- Ansible: no native state → pseudo-state via facts snapshots + scheduled `--check --diff` runs + `aws_ec2` dynamic inventory. [OFFICIAL docs]
- OpenTofu advantages to exploit: state+plan encryption since 1.7 (**OpenBao supported as key provider**), native S3 locking without DynamoDB since 1.10 (conditional writes, `If-None-Match`), loopable `import` blocks (1.7), `moved`/`removed`, provider-defined functions, OCI registry mirrors (air-gap friendly), ephemeral values, `-exclude`, `tofu test`. [OFFICIAL/COMMUNITY version tables]

**Design.**
1. **CM choice is a project preference** (`projects.cm_tool ∈ {none, ansible, chef, puppet}`), set in Settings → new "Configuration Management" tab; pipeline inserts a `configure` stage only when set.
2. **Configure stage contract:** inputs = tofu outputs (host IPs, instance IDs, tags) → inventory builder (static-from-outputs default; dynamic `aws_ec2` plugin optional) → vars/secrets pulled from OpenBao → content (playbooks/recipes/manifests) registered per project in **Gitea** (repo+branch+path) → executed in the matching CM runner image → results streamed via ws_pipeline → `verify` stage runs smoke tests / InSpec / noop.
3. **Runner images:** common base (`tofu`, `git`, `ssh`, `awscli`, `openbao-cli`, `conftest`, `trivy`) + slim per-tool layers: `cm-ansible` (ansible-core, pinned collections via `requirements.yml`, amazon.aws collection), `cm-chef` (chef-bin/knife, **customer-supplied license**, InSpec), `cm-puppet` (bolt, puppet-agent, Puppetfile). Versions pinned in image labels; OCI-mirrorable for air-gap.
4. **Uniform Preview semantics** (one UI, per-tool fidelity badge): `tofu plan` (authoritative) · `ansible --check --diff` (good) · `chef why-run` (**advisory only**, flagged) + InSpec verify (authoritative for Chef) · `puppet --noop` / `bolt plan` (good) + PuppetDB facts.
5. **Idempotency & deps:** converge-on-rerun semantics; lockfiles honored (`requirements.yml`, `Berksfile.lock`/policyfiles, `Puppetfile`); re-converge after infra change is a normal operation.
6. **Inventory-from-state:** new `state_addresses` mapping (tofu address ↔ cloud ARN/ID ↔ CM node name) powers both CM targeting and F2/F7 drift correlation.

**Backend/API.** New router `cm.py`: `POST /api/cm/{project}/bindings` (tool, repo, path, inventory mode), `POST /api/cm/{project}/runs` (enqueue converge; body: stage refs, vars), `GET /api/cm/{project}/runs/{id}` (+ WS tail), `POST /api/cm/{project}/dry-run` (uniform preview), `GET /api/cm/{project}/inventory`, `POST /api/cm/{project}/verify` (InSpec/noop/smoke). Celery tasks: `cm_converge`, `cm_verify`. Extend `pipeline_phases.py` with `CONFIGURE`, `VERIFY`.

**DB.** `cm_bindings(project_id, tool, repo_ref, path, inventory_mode, vars_vault_path, created_by)`; `cm_runs(id, binding_id, project_id, mode[dry|converge|verify], status, logs_artifact, inventory_snapshot, started/finished)`; `cm_nodes(binding_id, node_name, address_map_id, last_converged_at, last_verdict)`.

**UI.** Settings → "Configuration Management" tab (tool picker with plain-language comparison, repo binding, inventory mode, secrets path); pipeline gains Configure + Verify stage panels (reuse `CurrentPhasePanel`, `LogViewer`, `PipelineRail`); Deployments page shows converged nodes + last verdicts; Preview button on every CM stage shows the uniform preview with fidelity badge.

**Action items:** F1.1 runner base+3 CM images (M) · F1.2 `cm.py` router + Celery tasks (L) · F1.3 inventory-from-outputs builder + state_addresses (M) · F1.4 pipeline CONFIGURE/VERIFY phases + stage UI (L) · F1.5 uniform preview service + fidelity badges (M) · F1.6 Settings CM tab + Gitea repo-binding flow (M) · F1.7 OpenBao secrets injection path for CM vars (S) · F1.8 docs: choosing Ansible vs Chef vs Puppet (S).

---

### F2 — State persistence & drift detection (all tools)

**Research findings.**
- OTF/Terraform state: S3 backend with **native locking, no DynamoDB** (OTF ≥1.10 conditional writes; TF ≥1.11 `use_lockfile`, DynamoDB locking deprecated); bucket versioning strongly recommended for recovery; KMS encryption options; `-backend-config` values land on disk in `.terraform/` → inject via env/CLI, never commit. [OFFICIAL]
- **OTF state+plan encryption (≥1.7) supports OpenBao as a key provider** — we already run OpenBao; this is a flagship self-host security story (state encrypted before it lands in MinIO, keys never leave OpenBao). [OFFICIAL]
- Drift mechanics per incumbent: **HCP Terraform** = scheduled refresh-only, non-actionable plans (~24h after last successful run), UI drift summary, Slack/webhook notifications, manual remediation workflow (Standard/Premium tiers). **Spacelift** = scheduled runs + optional auto-remediation (tracked run reverting to VCS), policy-driven responses, private-workers-only. **env0** = scheduled detection + cause analysis + optional auto-remediation, project-level cadence/remediation policies. All three converge on the same core: *periodic refresh-plan + diff-vs-VCS + notify + optional revert*. [OFFICIAL/VENDOR]
- Chef: no trustworthy dry-run oracle → **InSpec** compliance profiles + chef-client run-report ingestion. Puppet: agent noop cycles, **PuppetDB** facts/history, Bolt inventory/tasks. Ansible: no state → facts snapshots + scheduled `--check --diff` + dynamic-inventory diffing. [OFFICIAL/COMMUNITY]
- Cross-tool live-state oracles: AWS Config (rule evaluations, aggregator, EventBridge), Steampipe/Powerpipe (SQL over APIs), CloudQuery, Cloud Custodian — usable to correlate *recorded* state vs *live* reality regardless of owning tool. [OFFICIAL/COMMUNITY]

**Design.**
1. **State service (extend `state.py`/`persistence.py`/`iac_state.py`):** per-project state in **MinIO** (S3 API) with versioning on; OTF backend block generated per workspace pointing at MinIO with native locking; **state encryption ON** using per-project KEK held in OpenBao (transit/key engine); snapshots on every apply (snapshot endpoints exist) with retention policy (e.g., 30 days + 12 monthly); restore = download version → verify checksum → `tofu state push`-equivalent via runner, behind a confirm modal typing the project name; lock visibility + force-unlock (audited, admin-only); DR export bundle (state + metadata + KEK reference) per project.
2. **Drift engine (two layers):**
   - *Layer A (declared-vs-recorded):* Celery beat schedules `tofu plan -refresh-only -detailed-exitcode` per active workspace (default 24h ± jitter; per-project override 1h-7d); exit-code 2 ⇒ DriftEvents per resource; state never mutated by scans (refresh-only, non-actionable — HCP pattern).
   - *Layer B (recorded-vs-live):* optional AWS Config aggregator / inventory snapshots correlated via `state_addresses`; catches resources that exist live but were never in state (shadow infra).
   - *CM drift:* per-tool adapters — Chef: InSpec report ingestion + client run reports; Puppet: Bolt/puppet noop + PuppetDB fact deltas; Ansible: scheduled `--check --diff` + fact-snapshot diffs. Verdicts normalize into one `DriftEvent` schema: `{workspace, source[tofu|chef|puppet|ansible|config], resource_address, attribute_diff[], severity, detected_at, status[new|acked|snoozed|remediating|resolved], scan_id}`.
3. **Alerting:** Drift Inbox UI + notification bell (exists) + email (smtp2go service exists) + generic outbound webhook; Slack/Teams later. Severity classes: cosmetic (attrs), security (SG/IAM/IAM-policy changes), structural (deleted/replaced resources).

**Backend/API.** `drift.py` router: `POST /api/drift/scans` (trigger now), `GET /api/drift/scans`, `GET /api/drift/events?status=&severity=&workspace=`, `PATCH /api/drift/events/{id}` (ack/snooze/resolve), `GET /api/drift/events/{id}/diff`. `state.py` additions: `GET /api/state/{project}/versions`, `POST /api/state/{project}/restore`, `GET/DELETE /api/state/{project}/lock`, `GET /api/state/{project}/encryption-status`, `POST /api/state/{project}/export`. Celery: `drift_scan_workspace`, `drift_cm_adapter_{chef,puppet,ansible}`, `state_retention_gc`.

**DB.** `drift_scans(id, workspace_id, layer[a|b|cm], tool, status, started, finished, exit_code, artifact)`; `drift_events(...schema above..., scan_id, first_seen, last_seen)`; `state_versions(id, project_id, workspace_id, minio_key, checksum, size, created_at, retention_until)`; `state_locks(workspace_id, holder, acquired_at)`; `state_addresses(address, cloud_id, arn, cm_node, workspace_id)`; `cm_drift_reports(tool, node_id, payload, ingested_at)`.

**UI.** Drift Inbox page (filter by workspace/severity/status; each event → diff viewer reusing `DiffPanel`/`MonacoDiffPreview` + "Propose AI fix" CTA wired to F7); State page per project (versions list, restore wizard, lock status, encryption badge "Encrypted via OpenBao · KEK rotated YYYY-MM-DD"); scan schedule settings in Project Settings.

**Action items:** F2.1 MinIO state backend + generated backend blocks + native locking (M) · F2.2 OpenBao KEK provisioning + OTF state encryption config (M) · F2.3 state versions/retention/restore/force-unlock APIs+UI (L) · F2.4 drift scheduler (Celery beat, refresh-only plans, jitter, per-project cadence) (M) · F2.5 DriftEvent normalization + drift.py router (M) · F2.6 state_addresses correlation layer (M) · F2.7 CM drift adapters (chef InSpec / puppet noop+facts / ansible check-diff) (L) · F2.8 Drift Inbox UI + alerts (email/webhook/bell) (M) · F2.9 Layer-B optional AWS Config correlation (M, can defer) [**DELIVERED** — `services/shadow_infra_detector.py` pulls the Config inventory and correlates it against `state_addresses`; findings enter `drift_events` as `source='aws_config'`; audit rows in `shadow_infra_snapshots` (migration 040); `POST /api/drift/shadow-infra/scan` + `GET /api/drift/shadow-infra/history`; `celery_worker.shadow_infra_detect` on the `drift` queue, hourly beat gated by `monitoring_schedules.layers_enabled.layer_b`; setup: [`SHADOW-INFRA.md`](SHADOW-INFRA.md)] · F2.10 DR export/restore drills documented (S).

---

### F3 — Architect agent: multiple designs with real AWS cost

**Research findings.**
- **AWS Price List Query API** (SigV4; `DescribeServices` → `GetAttributeValues` → `GetProducts` with TERM_MATCH filters, AND-only; SKU-level; **no Savings-Plan prices**; regional endpoints; informational — pricing page wins disputes). **Bulk API**: per-service/region JSON/CSV files at `pricing.us-east-1.amazonaws.com` — large (EC2 ~267MB) → stream/single-pass + cache. [OFFICIAL]
- **Infracost**: parses HCL *or* plan JSON (`tofu show -json` supported, CLI ≥2.4.2 — detects `format_version`/`planned_values`); 1,100+ resources across AWS/Azure/GCP (vs ~200 for TFC); usage profiles for usage-based resources; discount rates (EDP/EA/custom price books); self-hosted pricing-API option; CLI never sends plan/secrets to their API. [OFFICIAL]
- **costgate** (community, current): embedded **versioned snapshots** of AWS bulk price lists for all 36 regions in a single offline binary; **fail-closed** on unpriceable resources (never silent $0); deterministic exact-decimal arithmetic; per-resource region pricing; cost lines carry SKU/usage-type/rate-code keys matchable to the Cost & Usage Report; PR-gate exit codes. → The exact doctrine for a self-hosted, offline, deterministic cost service. [COMMUNITY]
- CloudCostMCP: live CSV streaming + SQLite 24h cache + fallback tables with family-size interpolation. [COMMUNITY]
- Commercial norms: HCP Terraform per-resource + total estimates and deltas, combinable with Sentinel/OPA **cost guardrails**; env0 pre/post-deploy cost visibility, **budget enforcement (block applies over threshold)**, Terratag-based allocation. [VENDOR]
- Academic validation (arXiv 2510.03902): reliable IaC generation = **validators at the center** (schema-constrained decoding, provider-schema snapshots, OPA/Rego + Checkov cross-checks, LocalStack sandbox, counterexample-guided repair) — directly informs Architect/Generator agent design under a local 35B model. [COMMUNITY/arXiv]

**Design.**
1. **Recipe catalog (the key idea):** curated, parameterized architecture recipes per intent class — e.g. `containerized-web-app`, `saas-backend`, `data-lake`, `media-processing`, `static-site+api` — each with **2-4 structural variants** (compute: Fargate ECS vs EC2+ASG vs Lambda+APIGW; data: RDS vs Aurora vs DynamoDB; cache: none vs ElastiCache; edge: CloudFront yes/no; IA: Graviton vs x86). Stored as module templates in Gitea with **typed parameter schemas** (JSON Schema). The Architect agent selects + parameterizes recipes; it does **not** free-author HCL — constrained generation over the catalog (quality insurance under a local model).
2. **Architect agent flow:** prompt → intent classification (local LLM, few-shot against catalog) → recipe shortlist (embedding search over catalog descriptions) → variant instantiation (parameter fill, validated against schema) → render each variant to OTF via template + constrained completion → `tofu validate` each → **cost each** → rank with trade-off annotations (Cheapest / Most resilient / Lowest ops / Fastest delivery badges) → present options.
3. **Cost service (`pricing-svc`):** nightly sync of AWS bulk price lists (public files, no credentials) into versioned snapshot tables (dated, immutable); resolver maps plan-JSON resources → SKU terms for the **top ~150 resource types (~90% of spend)**, fail-closed with explicit `UNKNOWN_PRICE` markers (costgate doctrine); usage-profile assumptions (Lambda GB-s, S3 GB-month, data-transfer) editable per project with sane defaults; optional **Infracost OSS** integration in the runner for breadth (self-hosted pricing API or CLI mode); every estimate stamped `prices_as_of <date>` + confidence.
4. **Budget guardrail:** project max-monthly-cost → enforced as a policy gate at plan-review (env0 pattern) via OPA bundle.
5. **Saving levers engine:** per-option annotations — Graviton delta, storage-class/rightsize suggestions, Spot eligibility, NAT-Gateway→VPC-endpoint swaps, Compute SP applicability, lifecycle policies — computed from the snapshot + plan, not guessed.

**Backend/API.** `architect.py`: `POST /api/architect/sessions` (prompt → options job), `GET /api/architect/sessions/{id}/options`, `POST /api/architect/sessions/{id}/select` (option → feeds Generator), `GET /api/architect/recipes`, `POST /api/architect/recipes` (curate; admin). `cost.py`: `POST /api/cost/estimate` (plan-json or option-id in → breakdown out), `GET /api/cost/assumptions?project=`, `PUT /api/cost/assumptions`, `GET /api/cost/prices-status` (snapshot date/coverage). Celery: `price_sync_daily`, `architect_propose`.

**DB.** `architect_sessions(id, project_id, prompt, status, created_by)`; `architect_options(id, session_id, recipe_id, variant_key, title, badges[], est_monthly_usd, est_annual_usd, cost_breakdown_json, levers_json, confidence, rendered_artifact_id, selected_at)`; `recipes(id, slug, intent_class, title, description_embedding, param_schema_json, template_repo_ref, versions)`; `price_snapshots(id, service_code, region, effective_date, minio_key, checksum)`; `price_terms(sku, service_code, attribute_hash, usage_type, rate_json, snapshot_id)`; `cost_assumptions(project_id, key, value)`; `cost_estimates(option_id/run_id, breakdown_json, prices_as_of)`.

**UI.** New **Architect stage** in the pipeline (between Clarify and Generate): option cards (monthly + annual TCO, cost-driver bar chart, badges, levers list, "prices as of" stamp), side-by-side comparison table, assumption editor drawer, "Select this design" → proceeds to Generator with the chosen recipe+params. Upgrade existing `CostEstimationPanel.tsx` to render plan-level breakdowns post-generate (delta vs selected option). Budget-exceeded shows a blocking gate card at plan-review.

**Action items:** F3.1 pricing-svc: bulk-list sync + snapshot tables + resolver (top-150 types) (XL) · F3.2 fail-closed UNKNOWN_PRICE + prices_as_of stamps + confidence (S) · F3.3 usage-profile assumptions CRUD + defaults (M) · F3.4 recipe catalog v1: 3 recipes × 3 variants with param schemas + templates in Gitea (L) · F3.5 Architect agent (intent classify → shortlist → instantiate → constrained render → validate) (L) · F3.6 cost-each-variant + ranking + badges + levers engine (L) · F3.7 Architect stage UI (cards/compare/select) reusing CostEstimationPanel (L) · F3.8 budget policy gate at plan-review (OPA) (M) · F3.9 optional Infracost OSS integration in runner (M) · F3.10 recipe authoring docs + contribution flow (S).

---

### F5 — AWS-first, GCP/Azure later (structural readiness)

**Research findings.**
- HashiCorp's own guidance: Terraform deliberately does **not** abstract vendors; build lightweight multi-cloud abstractions through **composition**. Abstract: naming/tagging/labels, policy (encryption/logging/regions), the contract apps see (Kubernetes). Do **not** abstract: networking, managed databases/AI services — their differences are the reason to use them. [COMMUNITY citing OFFICIAL]
- Crossplane: XRD "promise" + per-cloud Compositions; excellent for platform teams wanting standardized self-service + reconciliation, but real operational cost (management cluster, per-cloud provider operators, continuous reconciliation API calls, harder debugging). kro: simpler ResourceGraphDefinitions; multi-cloud is a pattern you build; cautionary tale — flipping a cloud field on a live resource **deleted and recreated** it (data-loss shape). Conclusion: don't adopt k8s-native reconciliation prematurely. [COMMUNITY/VENDOR]
- Module strategy that scales: per-cloud modules exposing **identical variable names and output structures** ("standardize the interface, not the implementation"); small composable modules; thin root modules per environment; CI policy checks fail plans violating encryption/region/tag rules. [COMMUNITY]
- Pricing/catalog parity exists per cloud (AWS Price List; GCP Cloud Billing Catalog with CUDs; Azure Retail Prices API) → one cost interface, per-cloud adapters. Credentials differ fundamentally: AWS AssumeRole/IRSA · GCP SA keys + workload-identity federation · Azure Entra federated credentials → OpenBao stores credential *kinds*; least-privilege baselines per cloud. [OFFICIAL docs across clouds]
- Sequencing wisdom: AWS depth → GCP (closest mental model) → Azure (Entra/RM quirks); test matrix grows multiplicatively → per-cloud conformance suites from day one of each new cloud. [COMMUNITY]

**Design (mostly seams, cheap now).**
1. `cloud` dimension: `projects.cloud` (default `aws`, enum-extensible), `environments(cloud, region)`; every runner invocation carries cloud context.
2. **`CloudAdapter` protocol** in backend: `credentials.resolve()`, `inventory.list()`, `pricing.lookup(resource_spec)`, `drift.query(resources)`, `regions.list()` — AWS implementation first; GCP/Azure plug in later without touching routers/services.
3. Module catalog layout: `modules/aws/<pattern>/` with a documented **interface contract** (inputs/outputs names frozen per pattern) that future `modules/gcp/`, `modules/azure/` must satisfy; recipe templates reference patterns, not clouds.
4. Cost service: `PriceAdapter` per cloud (AWS bulk snapshots now; GCP catalog + Azure retail adapters when those clouds ship).
5. Credentials: `cloud_credentials` router extended with `kind ∈ {aws_assume_role, aws_access_key, gcp_sa_key, gcp_wif, azure_entra_fed, azure_sp_secret}`; OpenBao KV paths per org/project/cloud; least-privilege baseline IAM policy documents shipped as templates.
6. Explicitly deferred: cross-cloud IR/DSL, Crossplane/kro, multi-cloud apply in one pipeline.

**Action items:** F5.1 cloud column + enum + migration (S) · F5.2 CloudAdapter protocol + AWS impl, refactor tofu/credentials/drift call-sites behind it (M) · F5.3 module interface-contract doc + catalog reorganization (S) · F5.4 credential kinds + OpenBao paths + baseline policy templates (M) · F5.5 PriceAdapter seam in pricing-svc (S) · F5.6 GCP spike (pricing catalog + adapter only, no modules) — Wave 4 (M) · F5.7 per-cloud conformance test suite skeleton (pytest + LocalStack/moto for AWS) (M).

---

### F6 — Brownfield migration (import existing infra & code)

**Research findings.**
- Native backbone (2026): **declarative `import` blocks** (TF ≥1.5 / OTF ≥1.7, loopable `for_each`) + **`tofu plan -generate-config-out=generated.tf`** which reads live state and writes populated HCL; TF 1.14 adds `terraform query` + `list` blocks for bulk discovery with `-generate-config-out` (OTF lacks the query equivalent yet — note for parity). Import itself never modifies infra; the disaster shape is applying *without* config (⇒ destroy). [OFFICIAL]
- Generators: **aws2tf** (aws-samples; actively improved Dec 2024 — imports, de-references hardcoded values into data sources, follows dependencies, iterates `terraform plan` until empty) and **CloudtoRepo** (MIT, 2026 — scan → import blocks per service dir → generate-config → `drift.sh`/`report.sh`) are the current credible tools; **terraformformer is effectively unmaintained** (predates import blocks; output needs heavy cleanup); Former2 is browser-centric. Consensus: native import-blocks + generate-config-out is the spine; scanners accelerate discovery. **IAM is the hardest domain** (role/policy/attachment/instance-profile webs rarely map cleanly). [COMMUNITY/OFFICIAL mix]
- Adoption workflow canon: config matching current state → import → plan → iterate to "No changes" → remove import blocks (once-only); safeguards during adoption: `lifecycle { prevent_destroy = true }` + `ignore_changes = all`, relaxed progressively; phased **observe → guard → manage**. [COMMUNITY/OFFICIAL]
- Existing-code adoption: provider/version alignment check, state bootstrap when live resources exist (generate import blocks), module resolution, tfvars secrets → OpenBao mapping. CM brownfield: Ansible `aws_ec2` dynamic inventory → ad-hoc → playbooks; Chef bootstrap/knife; Puppet Bolt targets; fleet runbook discover→tag→baseline→converge→monitor. [OFFICIAL/COMMUNITY]

**Design.**
1. **Import wizard (new sidebar entry "Import"):**
   - Step 1 Connect: AWS account via AssumeRole (creds → OpenBao, `cloud_credentials.kind=aws_assume_role`), region selection.
   - Step 2 Discover: inventory scan (boto3/Config) grouped by service with counts + tag filters; user selects resources (IAM shown with an explicit "rough edges" warning).
   - Step 3 Generate: `iacgenie-runner-scan` container runs an aws2tf-class generator (vendored, pinned) → import blocks + skeleton HCL per service dir → `tofu plan -generate-config-out` loop in an **ephemeral workspace** until empty-plan or residual-diff report.
   - Step 4 Review: generated code through the existing plan-review UI (diffs, per-resource); adopt/guard options (`prevent_destroy` + `ignore_changes` defaults ON, shown plainly).
   - Step 5 Adopt: commit to the project's Gitea repo on a migration branch; apply-import into project state (F2 backend); baseline drift scan registered (F7); import blocks stripped after success (lint rule in static-analysis stage).
2. **Code adoption path ("Bring your repo"):** point at Gitea repo/branch/path (git router exists) → sandbox `init/validate/plan` → provider-version mismatch report → if resources exist live, offer import-block generation → adopt as-is vs regenerate-vs-refactor (agent-suggested, human-decided) → tfvars/secrets mapping to OpenBao.
3. **Safety rails (hard):** never auto-apply imports; diff-first always; `prevent_destroy` default-on during adoption; account-level dry-run report export (Markdown/JSON); everything audited (audit_logs).
4. **CM brownfield mini-flow:** for projects with hosts: dynamic-inventory discovery → baseline converge (F1) → schedule; Chef/Puppet bootstrap assistance docs.

**Backend/API.** `import_.py` router: `POST /api/import/sessions` (connect+discover), `GET /api/import/sessions/{id}/inventory`, `POST /api/import/sessions/{id}/generate`, `GET /api/import/sessions/{id}/artifacts`, `POST /api/import/sessions/{id}/adopt` (branch+state+guards), `POST /api/import/adopt-repo` (code path), `GET /api/import/sessions/{id}/report`. Celery: `import_discover`, `import_generate`.

**DB.** `import_sessions(id, project_id, cloud_account_ref, status, created_by, created_at)`; `import_inventory(session_id, service, resource_type, cloud_id, tags_json, selected)`; `import_artifacts(session_id, kind[skeleton|import_blocks|residual_diff|report], minio_key)`; `import_adoptions(session_id, repo_ref, branch, state_version_before, state_version_after, guards_json)`.

**UI.** Import wizard page (steps above, reusing FilterBar/Table/Modal primitives); "Adopt existing repo" card in Project Settings → Git tab; residual-diff review uses DiffPanel; post-import success screen links to Drift Inbox (baseline) and Deployments.

**Action items:** F6.1 import session model + discovery scanner (boto3, service-grouped) (L) · F6.2 vendor+pin aws2tf-class generator in runner-scan image (M) · F6.3 generate-config-out loop in ephemeral workspace + residual-diff classifier (L) · F6.4 adopt flow: Gitea branch + state import + guards default-on (L) · F6.5 code-adoption path (repo → sandbox plan → version report → import-block offer) (M) · F6.6 Import wizard UI (M) · F6.7 static-analysis lint: strip import blocks post-adoption; prevent_destroy/ignore_changes guard checks (S) · F6.8 IAM "rough edges" UX warnings + per-service coverage matrix docs (S) · F6.9 CM brownfield runbook (discover→tag→baseline→converge→monitor) (S).

---

### F7 — Continuous monitoring, drift alerts & AI-assisted remediation

**Research findings (richest area — strong convergence).**
- Detection architectures: **(a) scheduled refresh-only plans** — HCP Terraform ~24h cadence after last successful run, non-actionable, UI summary + Slack/webhook, manual remediation; Spacelift scheduled runs + optional auto-remediation (tracked run reverting to VCS) + policy-driven responses; env0 scheduled detection + cause analysis + project-level cadence/remediation policies. **(b) event-driven** — AWS Config rules + EventBridge → SNS/Lambda/webhook (near-real-time; Config recording costs; customer-account footprint). **(c) customer-CI webhooks**. **(d) hybrid.** Self-host constraint favors pull-based (outbound-only) default with optional customer-side relay. [OFFICIAL/VENDOR]
- **SafeFixAgent (IEEE 2026):** remediation pipeline emitting **Terraform patches as diffs** behind three deterministic gates — (i) policy-as-code approval of the patch diff, (ii) static validation / semantic plan check for breakage, (iii) **ephemeral sandbox apply + smoke test + auto-cleanup** — with a PR-style workflow for audit logs and explainable denial reasons; multi-stage gating significantly reduces unsafe/breaking changes while preserving utility. [COMMUNITY/academic]
- **Conf42 2025 (Equinix) "guarded junior SRE":** RAG-grounded agents (desired state + live API + change history + org policies + Well-Architected) that detect drift and propose diffs with reasoning; four checks before anything applies (syntax/lint → semantic → policy → dry-run); **dual-model verification** (second model/rules engine critiques); least-privilege credentials granted on demand; tiered human approvals with **time-boxed change windows**; versioned artifact behind every action for instant rollback; adoption path: retrieval+validation → RAG → detect-and-report → autonomous-with-HITL. Risks named: hallucination, over-privileged agents, runaway inference cost. [COMMUNITY]
- **Pulumi Neo (Nov 2025):** AI-powered automatic remediation of policy violations with configurable guardrails + approval workflows, org-wide policy enforcement — market validation that "AI proposes, guardrails gate, human approves" is the commercial norm. [VENDOR]
- Guardrail placement doctrine: policy bundle lives in a **separate repo with separate owners** (an agent optimizing for green pipelines will edit co-located policies); baseline rules apply to **every** plan, human or machine; static HCL checks **before** plan (Conftest parses HCL directly; Trivy/Checkov/tflint same stage); plan-time blindness acknowledged (post-apply values invisible); prevent self-approval; `-lockfile=readonly` so provider bumps are reviewed changes. [COMMUNITY/OFFICIAL]
- arXiv 2510.03902: counterexample-guided repair loops driven by structured validator JSON (blackboard pattern) — informs our gate-feedback → regen cycle. [COMMUNITY/academic]

**Design — the "Guarded Remediation Loop".**
1. **Trigger:** DriftEvent (F2) or policy violation (static-analysis) or scheduled compliance scan.
2. **Context assembly (RAG, local model):** repo code at HEAD, current state, live attributes (refresh), change history (audit_logs + git log), policy pack (separate `iacgenie-policies` repo, versioned, agents cannot edit), Well-Architected excerpts, similar past resolutions.
3. **Proposal:** Remediation agent emits a **unified diff** against generated HCL/playbook + reasoning trace + expected outcome ("converges SG ingress to code; no destroys; Δcost $0").
4. **Gates (deterministic, ordered, each explains denials):**
   - G1 Syntax/format: `tofu fmt/validate`, `ansible-lint`, `puppet syntax check`, HCL lints.
   - G2 Policy: Conftest/OPA (policies repo) + Checkov/Trivy cross-check; security-severity drift gets stricter bundles.
   - G3 Semantic plan check: apply patch in **ephemeral workspace**, `tofu plan -detailed-exitcode`, classify: converges-to-code / introduces-destroys / cost-delta / no-effect; destroys ⇒ hard stop unless explicitly approved by an admin with a typed confirmation.
   - G4 Sandbox apply (optional per project): **sim_lifecycle/sim_profiles/sim_templates services already exist** → sandbox apply + smoke tests + auto-teardown; results attached to the proposal.
   - Dual-model critique (same local endpoint, different prompt/persona): "what could go wrong?" — cheap insurance, logged.
5. **Human approval:** Proposal card in Drift Inbox (diff, gate checklist with pass/fail + reasons, blast radius, rollback plan, reasoning trace); **approver ≠ detector/author**; time-boxed change windows configurable per project (e.g., no prod applies Fri 18:00–Mon 09:00 unless emergency role); audit_logs records every decision.
6. **Execute & rollback:** approved ⇒ tracked run via existing pipeline (apply-review stage reused); **versioned artifact snapshot** (state + code + plan) before apply ⇒ one-click rollback; escalation stage (exists) handles contested cases.
7. **Autonomy ladder (opt-in per project + severity):** Level 0 report-only (default) → Level 1 propose-with-approval (default for prod) → Level 2 auto-remediate whitelisted cosmetic classes (e.g., tag drift) after N consecutive approvals → Level 3 never auto-apply structural/security changes, ever, by default.

**Backend/API.** `monitoring.py`: `GET/PUT /api/monitoring/schedules?project=` (cadence, layers, CM adapters on/off), `POST /api/monitoring/webhooks/aws-config` (HMAC-verified ingestion for optional event-driven mode), `GET /api/monitoring/health`. `remediation.py`: `POST /api/remediation/proposals` (from drift event/manual), `GET /api/remediation/proposals?status=`, `GET /api/remediation/proposals/{id}` (diff+gates+reasoning), `POST /api/remediation/proposals/{id}/approve|reject`, `POST /api/remediation/proposals/{id}/rollback`, `GET /api/remediation/policies/status` (policies-repo version). Celery: `remediation_draft`, `gate_runner`, `sandbox_apply_smoke`.

**DB.** `remediation_proposals(id, drift_event_id, project_id, status[drafted|gated|rejected|approved|applied|rolled_back|expired], diff_artifact, reasoning_artifact, blast_radius_json, created_by_agent, approved_by, approved_at, window_ok)`; `gate_results(proposal_id, gate[g1|g2|g3|g4|critique], verdict, reasons_json, ran_at)`; `rollback_artifacts(proposal_id, state_version, code_ref, plan_artifact, created_at)`; `change_windows(project_id, cron_expr, timezone, emergency_roles[])`; `monitoring_schedules(project_id, cadence_hours, jitter, layers_enabled{}, cm_adapters{})`.

**UI.** Drift Inbox (F2) gains per-event "Propose AI fix"; **Proposal Card** reuses `RepairDiffModal` + `DiffPanel` + a gate checklist component (new `GateChecklist.tsx`: G1-G4 + critique rows with expandable denial reasons); Approve/Reject with role checks + change-window indicator ("Outside change window — requires emergency approver"); Rollback button on applied proposals; Monitoring settings page (cadence sliders, layer toggles, optional AWS-relay CFN download button + HMAC setup docs).

**Action items:** F7.1 monitoring schedules API + Celery beat integration (F2 scans) (M) · F7.2 optional AWS Config/EventBridge relay: CFN template + HMAC webhook ingestion (M) · F7.3 remediation proposal model + drafting agent (RAG context assembler) (L) · F7.4 G1/G2 gates (tofu fmt/validate, Conftest on separate policies repo, Checkov/Trivy) (M) · F7.5 G3 semantic plan-check classifier (ephemeral workspace, destroys detection) (L) · F7.6 G4 sandbox apply+smoke via existing sim_* services (M) · F7.7 dual-model critique pass (S) · F7.8 approval flow: roles, change windows, audit, escalation hookup (M) · F7.9 rollback artifacts + one-click rollback (M) · F7.10 autonomy-ladder settings + whitelist engine (M) · F7.11 Proposal Card UI + GateChecklist component (L) · F7.12 policies repo bootstrap (baseline rego: encryption, public ingress, tagging, region allow-list) + versioning (M) · F7.13 explainable-denial UX + docs "how the loop stays safe" (S).

---

### F8 — Multi-user environment (orgs, members, roles, invites)

**Research findings.**
- **RLS vs schema-per-tenant:** shared-tables + RLS scales to 100k+ tenants with engine-enforced isolation (immune to a forgotten WHERE), one migration path, one connection pool; schema-per-tenant suffers catalog bloat past ~1.5-3k schemas (pg_class/pg_attribute memory thrash, slow migrations) but easing per-tenant dumps/customization. Production RLS hardening consensus: `FORCE ROW LEVEL SECURITY`; `USING` **and** `WITH CHECK` on every policy; session var via `current_setting('app.current_org_id', true)` + `nullif(...,'')` ⇒ missing tenant context = zero rows, not an error; **`SET LOCAL` inside explicit transactions** (PgBouncer transaction-pooling safe — pgbouncer already in our stack); `tenant_id` in every PK/unique/FK (constraint checks bypass RLS — duplicate-key errors otherwise leak existence); `security_invoker=true` views; tenant-scoped cache keys; **two-tenant leak tests as a CI template** (cross-tenant read ⇒ 0 rows; missing tenant ⇒ 0 rows; 200 parallel requests through pooler ⇒ no leakage). Hybrid: shared RLS for the mass, dedicated DB for enterprise/BYOK. [COMMUNITY engineering write-ups, highly consistent]
- Keycloak stays **authentication + coarse groups**; org membership/invites/roles live in the **app DB as the authZ source of truth** (mapping IdP orgs to tenancy complicates self-hosted Keycloak ceremonies); SCIM later for enterprise. [derived from OFFICIAL Keycloak docs + community practice]
- Role model norm: org-level `owner/admin/member/viewer` + per-project overrides; invitations = expiring signed email links (smtp2go exists); admin actions audited (audit_logs exists).

**Design.**
1. **Entities:** `organizations` (id, name, slug, plan, created_at), `org_memberships` (org_id, user_id, role), `projects.org_id` FK (backfilled to a default org), `invitations` (org_id/project_id, email, role, token_hash, expires_at, accepted_at), `project_role_overrides` (user_id, project_id, role). Existing `team_members`/`api_keys` migrate under the org umbrella.
2. **RLS rollout (additive, safe):** migration adds `org_id` to all tenant tables + backfills default org → enables `FORCE ROW LEVEL SECURITY` + policies keyed on `current_setting('app.current_org_id', true)` → FastAPI **dependency/middleware sets `SET LOCAL` per transaction from verified JWT claims only** (never request params — the documented leak pattern) → Redis keys and MinIO paths get org prefixes → **two-tenant isolation test suite becomes a CI gate** (the research's test template, adapted to pytest+httpx).
3. **Permissions:** CASL-style ability map in backend (`can(user, 'apply', environment='prod')`); permission-aware frontend (hide/disable destructive actions by role); approvals (F7) route to `admin`/`owner` or designated approvers; org switcher in TopBar beside the project dropdown.
4. **Invites & onboarding:** invite by email (expiry 7d, single-use, role preselected), domain-capture option (auto-join org by email domain, admin-toggleable), first-run org creation wizard.
5. **SSO:** Keycloak group→role mapping config UI (admin); SCIM deferred.

**Backend/API.** `orgs.py`: `GET/POST /api/orgs`, `GET /api/orgs/{id}/members`, `PATCH /api/orgs/{id}/members/{uid}` (role), `DELETE .../members/{uid}`, `POST /api/orgs/{id}/invitations`, `POST /api/invitations/{token}/accept`, `GET /api/orgs/{id}/overrides`, `PUT` override. Middleware: org-context setter (JWT claim → `SET LOCAL`), ability-check decorator on routers.

**DB.** as above + `audit_logs.org_id` (already has actor/action; add scoping).

**UI.** Org switcher (TopBar); Members page (existing TeamMembersPage extended: invites list, resend/revoke, role editor with plain-language权限 explanations, override badges); permission-aware nav/buttons; org settings (name, slug, domain-capture toggle); "You don't have permission" states replace silent failures everywhere.

**Action items:** F8.1 orgs/memberships/invitations schema + migration + backfill (M) · F8.2 RLS enablement (FORCE, policies, SET LOCAL middleware, org-prefixed caches/objects) (XL) · F8.3 two-tenant isolation test suite as CI gate (M) · F8.4 abilities/permission decorator + router enforcement sweep (L) · F8.5 orgs.py router + invite emails (smtp2go) (M) · F8.6 org switcher + permission-aware UI (M) · F8.7 Keycloak group→role mapping config (S) · F8.8 audit-log org scoping + admin-action audit sweep (M) · F8.9 domain-capture auto-join (S, defer ok) · F8.10 SCIM (defer to Wave 5).

---

### F9 — Completely self-hostable

**Research findings.**
- Distribution patterns converge: **Compose bundle** = tarball with compose file + every image (`docker save`/`load`, `pull_policy: missing`) + env template; **Helm** = chart with `global.imageRegistry` re-pointing; **Zarf**-style packages for k8s air-gap. The **UserTasks bundle** (2026) is a near-perfect template — and its stack (Postgres, MinIO, OpenBao, Keycloak, Valkey/Redis, Mailpit) is essentially ours: `images/ + charts/ + compose/ + docs/ + sbom/(syft) + manifest.json + SHA256SUMS(.sig, ed25519) + bundle.sh verify/load/up/smoke`, release gate proving the path on an internet-less host. [COMMUNITY/OFFICIAL]
- **Plane** licensing: signed `.lic` grant **bound to Instance ID** (upgrades don't invalidate), offline license-file upload for air-gap, grace semantics; migrator job runs before app start; backup guidance (DB + object storage + config). **Callman**: read-only until license activated; bootstrap admin created only while admin table empty; 30-day expiry warning + 14-day grace; **migrations are not reversed** ⇒ automatic pre-upgrade dump + restore path. **InfoQ cloud-pre**: the same artifact tested in CI is the artifact shipped; version everything; bake dependencies (no runtime internet for pulls). [COMMUNITY/OFFICIAL]
- LLM bundling: weights too large for default bundles → separate model-download script with checksums; platform runs against **any** OpenAI-compatible endpoint (ours does via LiteLLM router) — document vLLM/Ollama/Linux+CUDA options alongside the current macOS MLX dev setup. [derived]

**Design.**
1. **Bundle:** `iacgenie-bundle-<ver>-linux-amd64.tar.gz` (and arm64): compose file, all images saved, Keycloak realm import, OpenBao init/unseal ceremony script, env template with generated-secret placeholders, SBOMs (syft), `manifest.json` (version, commit, image IDs, signer fingerprint), `SHA256SUMS` + ed25519 signature + public key, `bundle.sh` (verify → load [--registry retag/push] → up → smoke), docs/. Helm chart as the second track (same images, `global.imageRegistry`).
2. **Install UX:** `./install.sh` → prereq check (docker, compose v2, ports, RAM ≥ guidance, disk) → secret generation (reuse run_local.sh patterns) → OpenBao init+unseal → **migrate-on-boot (alembic) gated by a migrator job** → bootstrap admin (created only when users table empty; forced password change) → health/smoke suite → license activation page → first-run wizard (U1).
3. **Licensing (open-core):** core platform under a permissive license (align with OpenTofu's MPL-2.0 posture); `ee/` directory (advanced RBAC overrides, SAML connector extras, support features) under BUSL-1.1 or commercial terms; **signed license file bound to Instance ID** (Plane pattern), offline activation via upload, 30-day expiry warning + 14-day grace, no phone-home by default (telemetry strictly opt-in, local-only logs default).
4. **Upgrades:** version compatibility matrix published; **automatic pre-upgrade DB dump** (Callman pattern) + restore runbook; forward-only migrations with tested downgrade-via-restore; blue/green for stateless tiers; image-registry mirror instructions; `bundle.sh verify` fingerprint published on the release page.
5. **Backup/DR:** pg_dump/pgBackRest cron + `mc mirror` for MinIO (state bucket versioning from F2 complements); documented quarterly restore drill; state DR export (F2.10).
6. **Runtime parity:** outbound-only internet (pull-based monitoring default — F7); SMTP relay config; OIDC redirect-URI configurability; resource sizing guidance (control plane ~4GB excl. LLM; LLM host separate, GPU optional); observability bundle (Prometheus/Grafana/Loki already in infra) shipped in-chart; air-gap mode disables all external fetches (price snapshots ship **inside** the bundle, refreshed by user-supplied sync when online).

**Action items:** F9.1 bundle builder script (images/save/sbom/manifest/sign/verify/load/up/smoke) (L) · F9.2 install.sh + prereq checks + secret ceremony + migrator gate + bootstrap admin (L) · F9.3 Helm chart track (M, Wave 4) · F9.4 license service: Instance-ID-bound signed grants, offline activation, grace/expiry UX (L) · F9.5 open-core split: ee/ directory + license headers + CONTRIBUTING/CLA (M) · F9.6 upgrade runbook + pre-upgrade dump + compat matrix (M) · F9.7 backup/DR tooling + restore-drill docs (M) · F9.8 air-gap price-snapshot bundling + offline sync docs (S) · F9.9 LLM host guide (Linux+CUDA vLLM/Ollama; model download script w/ checksums; endpoint config) (S) · F9.10 release gate: CI proves install→smoke on an internet-less runner (M) · F9.11 telemetry opt-in framework (local-only default) (S).

---

## 5. Track U — UX remediation plan (every audit finding → action)

### U0 — Trust & security hotfixes (Wave 0, ~1-2 weeks)

| # | Fix (audit ref) | Concrete change | Size |
|---|---|---|---|
| U0.1 | **Cross-tenant notification leak (P0-2)** | Server-side scope notification feed by org/user in `notification_service.py`; add two-tenant isolation test (mirror F8.3 template); deep-links on every item | S |
| U0.2 | **Rate limiter (P0-5)** | Key login throttle by email+IP (not proxy IP); progressive backoff; honest 429 copy with countdown ("Too many attempts — try again in 4:32"); honor Retry-After client-side; raise/cache chatty authenticated GETs (ETag/React Query staleTime) | M |
| U0.3 | **Routing lies (P0-3)** | Add `<Route path="/pipelines/:id">` + `case 'pipeline-detail'`; slug-safe auto-IDs (UUID or kebab-date, never spaces/slashes); honest "Pipeline not found"; differentiate or retire the six stage routes; remove hardcoded `abc123-def456` fallback in PipelineDetailView | M |
| U0.4 | **Permanent error pages (P0-4)** | Backend: billing/api-keys/audit-logs return 200+graceful-defaults (empty list / default Free plan) instead of 404 for new projects; fix `/api/workflow?status=running` 400; frontend: strict empty-vs-error-vs-loading state policy (ErrorState distinguishes "broken" from "nothing yet" with reference codes) | M |
| U0.5 | **Generator failure UX (P0-1 partial)** | Humanized error taxonomy ("Couldn't reach your AI provider at <url> — start it or choose another model") with one-click remedy; never render raw LiteLLM exceptions; labelled submit button (text + aria-label) in PromptCanvas | S |
| U0.6 | **Dead ends** | "View Code" on failed run → real viewer or disabled-with-reason; landing "Watch Demo" → real video or hidden; Pricing "Create Free Account" → /signup not /signin; footer dead links cut or built; Workspace Manager stub route deleted; api-docs → same-origin `/api/openapi.json`; favicon fixed; /reset-password hidden username field (Chrome a11y flag) | S |
| U0.7 | **Duplicate rendering** | Root-cause the 2-3× triplication of empty/error strings & sidebar DOM (desktop+mobile drawer duplication); single-source chrome | M |
| U0.8 | **Theme toggle missing on /generator** | Consistent TopBar chrome across all authenticated pages | S |
| U0.9 | **Stale-token silence** | Visible "session expired — please sign in" banner instead of silent 401 churn on load | S |
| U0.10 | **Search label** | "Search settings…" → "Search pages, projects, runs… ⌘K" (entity search lands in U1) | S |

**Wave 0 exit criterion:** a new user can sign up → create project → configure the local LLM → generate → see code → view a run, with **zero 4xx on the happy path** and no cross-tenant data anywhere.

### U1 — Journey & clarity (Wave 0-1, ~2-3 weeks)

| # | Fix | Change | Size |
|---|---|---|---|
| U1.1 | **First-run wizard** | Dashboard primary CTA + guided steps: create project → connect LLM (health-probed) → first generation → (optional) import/connect repo. Suppress "Upgrade to Pro" until first success | M |
| U1.2 | **Model health & default** | Default provider config = local OpenAI-compatible endpoint with **health dot** on the model pill; setup wizard when :8000 unreachable (root-causes audit P0-1); pre-flight probe before Generate | M |
| U1.3 | **Vocabulary governance** | One glossary (Project, Environment, Run/Pipeline, Session, Generation) applied across sidebar, mobile nav, page titles, empty states, docs; rename pass ("Workflows"→"Runs" section consistency; kill "Workspace" synonyms in UI) | M |
| U1.4 | **⌘K entity search** | Index projects, runs, generations, docs, settings actions; keyboard-first; recent items | M |
| U1.5 | **Danger Zone relocation** | Move Archive/Delete out of AI Models tab into dedicated Advanced tab; typed project-name confirmation; soft-delete grace period | S |
| U1.6 | **Settings deep links** | Tab state in URL (`/settings/models`); dedupe "+ Add Model Config"/"+ Add Model Configuration"; custom OpenAI-compatible base-URL provider type in wizard (power users/self-hosters) | S |
| U1.7 | **Dashboard integrity** | Remove billing error chip (graceful defaults from U0.4); metric cards link to filtered views; Recent Generations shows outcome-first rows with retry | S |
| U1.8 | **Runs list humanity** | Auto-names like "S3 blog images — failed 09 Dec"; row click → real detail; search/sort; per-row retry | M |
| U1.9 | **Human Review honesty** | Fix query; distinguish empty vs broken; SLA timers; assignee; jump-to-artifact | M |
| U1.10 | **Hand-rolled modals** | Replace ad-hoc overlays (create-project etc.) with `ui/Modal.tsx` (role=dialog, aria-modal, focus trap) everywhere; heading hierarchy pass (Deployments/Developer lack H1s; TeamMembers duplicate H1) | M |
| U1.11 | **Role vocabulary unification** | One canonical role matrix (owner/admin/member/viewer + project overrides) across Team Members invites and account roles; explanatory tooltips | S |
| U1.12 | **Usage Analytics** | Empty states with guidance; rolling date defaults (no hardcoded Mar-2026) | S |
| U1.13 | **Mobile** | Tap-target audit (≥44px incl. generator submit); mobile-specific empty states; consistent bottom-nav labels with desktop glossary | M |

### U2 — Polish & assurance (Wave 1-2, ongoing)

| # | Fix | Change | Size |
|---|---|---|---|
| U2.1 | A11y sweep | Icon-button labels/tooltips, focus trapping, reduced-motion, contrast audit, screen-reader pass on pipeline stages | M |
| U2.2 | Skeletons & perceived perf | Loading skeletons for all data pages; optimistic UI where safe | M |
| U2.3 | Error reference codes | Every error state shows a copyable ref code + "what happened / what to try" + support path | S |
| U2.4 | User menu richness | Profile, org settings, help/about-build, changelog (real one) | S |
| U2.5 | Docs & help center | In-app docs for every stage; glossary page; demo content or honest "coming soon" removal | M |
| U2.6 | Regression harness | Vitest + Playwright e2e smoke for the Wave-0 exit-criterion journey; runs in CI | M |

---

## 6. Integrated roadmap

| Wave | Weeks | Content | Exit criterion (demo-able) |
|---|---|---|---|
| **0 — Stabilize** | 1-2 | Track U0 (all 10 items) + U2.6 smoke harness | Fresh user journey with zero happy-path 4xx; no cross-tenant leak (test-proven); honest errors everywhere |
| **1 — Intelligence** | 3-6 | U1 (wizard, model health, vocabulary, ⌘K, modals) + F3 alpha (pricing-svc snapshots, recipe catalog v1 = 3 recipes, Architect agent, option cards) + F5.1-F5.5 seams | Prompt → **3 priced architecture options** → select → generate → plan → review → apply works against LocalStack/sim |
| **2 — State & Drift** | 7-10 | F2 (MinIO state + OpenBao encryption + versions/restore, drift scheduler, Drift Inbox, alerts) + F1 v1 (runner images, Ansible configure stage, uniform preview) | Drift seeded in AWS (sim/LocalStack or real sandbox acct) detected ≤24h, alerted, visible with diff; Ansible converge runs as pipeline stage |
| **3 — Remediation & Import** | 11-14 | F7 full loop (gates G1-G4, approvals, rollback, autonomy ladder) + F6 (discovery → import blocks → generate-config → adopt; repo adoption) + F1 Chef/Puppet adapters | Import a small real AWS account end-to-end; AI proposes gated fix for seeded drift; human-approved apply + rollback demonstrated |
| **4 — Tenancy & Self-host** | 15-18 | F8 (orgs, RLS, invites, permission-aware UI, isolation tests) + F9 (bundle, install.sh, license service, upgrade/backup runbooks, release gate) + F5.6 GCP spike | Two orgs provably isolated; cold install on clean Ubuntu VM < 30 min offline-bundle path; license grace/expiry demo |
| **5 — Scale & clouds** | Q2+ | GCP GA (modules + adapters), Azure planning, SCIM, Slack/Teams, recipe gallery/marketplace, SOC2 prep, enterprise dedicated-DB option (hybrid tenancy) | GCP pilot customer; enterprise checklist satisfied |

**Dependency chain:** F2 state service → F7 monitoring/remediation; F3 pricing → Architect GA; F8 RLS → multi-tenant SaaS launch; runner images (F1) → CM stages; policies repo (F7.12) → AI gates; U0.4 graceful defaults → dashboard credibility.

**Cut list (if带宽 shrinks):** Chef/Puppet adapters slip past Wave 3 (Ansible first — largest install base); F6 code-adoption path after resource-import; F9.3 Helm after Compose bundle; F5.6 GCP spike; U2 items ride along.

---

## 7. DB schema delta (consolidated)

New tables: `organizations`, `org_memberships`, `invitations`, `project_role_overrides`, `environments`(cloud, region), `cm_bindings`, `cm_runs`, `cm_nodes`, `cm_drift_reports`, `state_versions`, `state_locks`, `state_addresses`, `drift_scans`, `drift_events`, `architect_sessions`, `architect_options`, `recipes`, `price_snapshots`, `price_terms`, `cost_assumptions`, `cost_estimates`, `import_sessions`, `import_inventory`, `import_artifacts`, `import_adoptions`, `remediation_proposals`, `gate_results`, `rollback_artifacts`, `change_windows`, `monitoring_schedules`, `license_grants`, `shadow_infra_snapshots`.
Altered: `projects` (+org_id, +cloud, +cm_tool, +max_monthly_cost), all tenant tables (+org_id, RLS FORCE policies), `audit_logs` (+org_id), `cloud_credentials` (+kind enum), `api_keys`/`team_members` (org-scoped).
Migration strategy: additive alembic revisions, backfill default org, RLS enabled last with shadow-read verification, isolation tests gating each step.

## 8. API surface delta (consolidated)

New router groups: `/api/orgs`, `/api/invitations`, `/api/cm`, `/api/drift`, `/api/state` (extended), `/api/monitoring`, `/api/remediation`, `/api/architect`, `/api/cost`, `/api/import`, `/api/license`, `/api/system` (version/health/bundle-info). Changed contracts: billing/api-keys/audit-logs return graceful defaults (200 + empty/default objects); `/api/workflow?status=` fixed; notifications org-scoped; auth token endpoint rate-limit semantics (email+IP, Retry-After). All new endpoints: org-scoped via middleware, ability-checked, audited, paginated (no `limit=1000` patterns), with reference-coded errors.

## 9. Risk register

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| Local 35B model quality variance in Architect/Remediation | High | Med | Catalog-constrained generation (never free-form HCL), schema validation, validator-centered gates, repair loops, dual-model critique, recipe templates carry the quality burden |
| AWS pricing snapshot staleness/coverage gaps | Med | Med | Nightly sync, dated stamps, fail-closed UNKNOWN_PRICE (never silent $0), top-150-types coverage with honest "unpriced" UI, optional Infracost breadth |
| RLS migration on existing data | Med | High | Additive migrations, backfill + shadow reads, isolation test suite as CI gate, force-enable only after green |
| Customer AWS Config costs (event-driven mode) | Med | Low-Med | Pull-based polling default; relay optional with transparent cost docs; Layer-A refresh-only plans are free (no Config needed) |
| Scope creep across 8 features | High | High | Wave gating with demo-able exit criteria; explicit cut list (§6); each feature independently shippable |
| Solo/small-team bandwidth | High | High | ~40% scaffolding exists; agent harness (mini-swe-agent) for execution; Ansible-first CM sequencing; defer Helm/SCIM/GCP |
| OpenTofu version churn | Low-Med | Med | Pin runner image versions; conformance tests per release; `.tofu`/state-compat watched |
| Chef/Puppet licensing redistribution | Med | Med | BYO-license integration only; never bundle commercial binaries; InSpec/Bolt OSS paths emphasized |
| Auto-remediation misuse | Low | Critical | Autonomy ladder default Level 0/1; never auto-apply structural/security; approver≠author; change windows; rollback artifacts; policies repo untouchable by agents |
| Air-gap LLM usability | Med | Med | Endpoint-agnostic gateway; model-download script w/ checksums; documented vLLM/Ollama Linux paths; health-probe UX |

## 10. Master action-item register (priority · wave · effort)

**Track U:** U0.1-U0.10 (P0, Wave 0: S,M,M,M,S,S,M,S,S,S) · U1.1-U1.13 (P1, Waves 0-1) · U2.1-U2.6 (P2, Waves 1-2).
**Track E:** F1.1-F1.8 (Waves 2-3) · F2.1-F2.10 (Wave 2) · F3.1-F3.10 (Wave 1, F3.1 XL) · F5.1-F5.7 (seams Wave 1, GCP spike Wave 4) · F6.1-F6.9 (Wave 3) · F7.1-F7.13 (Wave 3) · F8.1-F8.10 (Wave 4, F8.2 XL) · F9.1-F9.11 (Wave 4).
Totals: ~95 action items; XL: F3.1, F8.2; L: ~20; M: ~45; S: ~30.

## 11. References (by feature; tags per evidence doctrine)

**F1:** developer.harness.io IaCM Ansible guides [OFFICIAL] · developer.hashicorp.com validated-patterns terraform+AAP [OFFICIAL] · hashicorp.com blog Terraform+Ansible unifying [OFFICIAL] · kestra.io terraform-and-ansible [COMMUNITY] · spacelift.io env-zero-vs-spacelift + puppet-alternatives [VENDOR] · chef.io why-why-run-harmful [OFFICIAL] · quake.ai ansible-provision-and-configure [VENDOR] · encore.dev/scalr/computese OTF-vs-TF feature tables [COMMUNITY] · opentofu.org docs (S3 backend, state encryption) [OFFICIAL].
**F2:** opentofu.org/docs/language/settings/backends/s3 + /language/state/encryption [OFFICIAL] · developer.hashicorp.com terraform tutorials cloud/drift-and-policy + backend/s3 + language/state/locking [OFFICIAL] · spacelift.io/blog/terraform-cloud-drift-detection [VENDOR] · env0.com ultimate-guide-to-terraform-drift-detection (Dec 2025) [VENDOR] · safeguard.sh best-drift-detection-tools (2026) [COMMUNITY] · scalr.com learning-center comparisons [VENDOR].
**F3:** docs.aws.amazon.com awsaccountbilling (Price List Query API, Bulk API, price-changes) [OFFICIAL] · infracost.io docs (FAQ, terraform_plan_json, self_hosted) [OFFICIAL] · github.com/leosavio/costgate [COMMUNITY] · github.com/JadenRazo/CloudCostMCP [COMMUNITY] · docs.terrakube.io cost-estimation [COMMUNITY] · arxiv.org/html/2510.03902 multi-agent IaC generation [COMMUNITY/academic].
**F5:** asksumanta.com multi-cloud module design (cites HashiCorp guidance) [COMMUNITY] · scopeforged.com crossplane-explained [COMMUNITY] · panditha.com kro-vs-crossplane [COMMUNITY] · stripesys.com multi-cloud-architecture [COMMUNITY] · phenomic.io terraform-modules multicloud [COMMUNITY] · qbeast.io crossplane-at-qbeast [COMMUNITY].
**F6:** developer.hashicorp.com/terraform/language/block/import [OFFICIAL] · oneuptime.com brownfield + import guides (Feb 2026) [COMMUNITY] · github.com/aws-samples/aws2tf [COMMUNITY/OFFICIAL-sample] · cloudtorepo.com (MIT, 2026) [COMMUNITY] · spacelift.io importing-existing-infrastructure (terraform query/list) [VENDOR].
**F7:** ieee.org SafeFixAgent (ICIETSD 2026, DOI 10.1109/ICIETSD68684.2026.11584684) [academic] · conf42.com LLM-agents-multicloud-drift-guardrails (Nov 2025, Equinix) [COMMUNITY] · pulumi.com Newsroom Neo AI remediation (Nov 5 2025) [VENDOR] · arjunkanojia.com AI-agents-terraform-guardrails [COMMUNITY] · docs.aws.amazon.com config monitor-with-eventbridge + MT blog CloudFormation drift alarm [OFFICIAL] · builder.aws.com detecting-drift-terraform-opentofu [OFFICIAL-community].
**F8:** metadesignsolutions.com RLS-vs-schema-per-tenant [COMMUNITY] · rorixtech.com RLS invoice-leak postmortem [COMMUNITY] · dev.to/upgrowtix/innovation-insight isolation-pattern guides [COMMUNITY] · keycloak.dev docs [OFFICIAL].
**F9:** usertasks.com/docs/self-hosting/air-gapped (bundle template) [COMMUNITY/OFFICIAL-theirs] · plane.so blog airgapped-licensing-offline-upgrades [VENDOR] · callman.io/docs/onprem [VENDOR] · distr.sh air-gapped-deployments [VENDOR] · infoq.com cloud-prem-architecture-challenges [COMMUNITY] · docs.kryptic.dev air-gapped [VENDOR].

*Evidence doctrine: [OFFICIAL]=vendor/product docs, [VENDOR]=competitor claims (stake disclosed), [COMMUNITY]=engineering blogs/repos, [academic]=peer-reviewed/preprint. Forward-looking claims tagged at citation; pricing/feature claims dated 2026-12-09.*
