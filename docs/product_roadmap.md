# IaCGenie Platform — Product Roadmap & Implementation Guide

| | |
|---|---|
| **Status** | PROPOSED ARCHITECTURE ROADMAP |
| **Date** | 2026-12-20 |
| **Scope** | Five strategic capabilities + production-hardening prerequisites |
| **Related Docs** | [`platform/docs/EVOLUTION-PLAN.md`](../platform/docs/EVOLUTION-PLAN.md), [`docs/GENERATOR_TOFU_FLOW_SPEC.md`](GENERATOR_TOFU_FLOW_SPEC.md), [`docs/MIXED-INFRA-PROMPTS.md`](MIXED-INFRA-PROMPTS.md), [`platform/docs/GATES.md`](../platform/docs/GATES.md), [`platform/docs/LLM-HOSTING.md`](../platform/docs/LLM-HOSTING.md), [`platform/docs/AIRGAP.md`](../platform/docs/AIRGAP.md) |

---

## Executive Overview

IaCGenie's core moat is its **deterministic, policy-guarded control plane** (`clarify → diagram gate → codegen → fmt/init/validate → G1/G2/G3 gates → sandbox/apply → drift workspace`). To achieve unmatched unit economics, real-cloud staging trust, and AWS architectural authority—while preserving full self-hostability and `AIRGAP_MODE=true`—this roadmap specifies **five tightly coupled features**:

1. **Feature 1 — Fine-Tuned `<5B` Local IaC Codegen & Diff-Repair Model**
2. **Feature 2 — Fine-Tuned `<5B` Local AWS Architecture & Cost Decision Model**
3. **Feature 3 — Stage Infra Apply (Real Staging Environment Promotion)**
4. **Feature 4 — Context-Aware AWS Architect Q&A Agent with RAG Pipeline**
5. **Feature 5 — Pre-Staging Trivy + Checkov Security Gate & Guarded Auto-Fix**

```mermaid
flowchart LR
    RAG["Feature 4: AWS Architect RAG<br/>(1,000 blueprints + state + policies)"] --> DEC["Feature 2: <5B AWS Decision Model<br/>(NFRs + trade-offs -> service_specs JSON)"]
    DEC --> PR["Deterministic PriceResolver<br/>(Decimal snapshots, fail-closed)"]
    PR --> DG["Diagram Gate -> Coder<br/>(Feature 1: <5B Codegen & Repair)"]
    DG --> VAL["tofu fmt / init / validate"]
    VAL --> G2["Feature 5: Shift-Left G2 Security Gate<br/>(Conftest + Trivy + Checkov + Guarded Auto-Fix)"]
    G2 --> SIM["Floci Sim Apply (:4566)<br/>& Container CM Sandbox"]
    SIM --> G2P["Feature 5b: Staging tfplan.json<br/>Trivy + Checkov Check"]
    G2P --> STG["Feature 3: Stage Infra Apply<br/>(STS AssumeRole + Budget Cap + Auto-TTL)"]
    STG --> PROD["Production Promotion<br/>(G3 Destroy Hard-Stop + Human Approval)"]
```

---

## Feature 1: Fine-Tuned `<5B` Local IaC Codegen & Diff-Repair Model

### Goal & Architectural Principle
Replace expensive frontier-model calls for routine IaC synthesis and validation repair with a locally hosted **sub-5B parameter model** (e.g., 3B–4B quantized 4-bit) running via OpenAI-compatible HTTP endpoints (`LiteLLM` / `vLLM` / `Ollama` / `MLX` per `platform/docs/LLM-HOSTING.md`).

> **Non-Negotiable Design Constraint:** Sub-5B models degrade sharply on open-ended, multi-file greenfield HCL authoring. Scope the `<5B` model strictly to **constrained tasks** where deterministic validators close the loop, and escalate hard failures to a larger tier (`32B` local or configured fallback model).

### Target Tasks for Fine-Tuning
1. **Architect Parameter Extraction (`services/architect/agent.py`):**
   - Input: User prompt + recipe parameter schema (`@@token@@` slots).
   - Output: Strict JSON adhering to `schema_utils.py` constraints (region, instance class, AZ count, encryption flags).
2. **Bounded Unified-Diff Error Repair (`modules/workflow_engine/orchestrator.py`):**
   - Input: Stage (`fmt` / `validate` / `plan` / `cm`), structured diagnostics, and trimmed implicated files (`IMPLICATED_FILE_BYTES = 4096`, `IMPLICATED_TOTAL_BYTES = 12288`).
   - Output: Minimal unified diff or targeted file patch—never full-workspace rewrites.
3. **Component-Scoped CM Synthesis (`services/coder_prompt_packs.py`):**
   - Input: Composite component intent + `targets.selector` (`tfstate-outputs → inventory` contract).
   - Output: Idempotent `cm/<id>/*` Ansible tasks, Chef recipes, or Puppet manifests.

### Implementation Instructions

#### Step 1.1 — Build Automated Verifier Dataset Pipeline
- Create `[NEW] scripts/training/build_iac_dataset.py` to mine and synthesize training triples:
  - Positive pairs: Verified templates in `platform/backend/templates/` and curated `aws_production_architectures_1000.json` projections paired with natural-language prompts.
  - Negative→Repair pairs: Inject real mutations (missing required attributes, deprecated `aws_s3_bucket_acl` syntax, invalid CIDR, broken variable refs), run `TofuRunner` (`tofu init -backend=false` + `tofu validate -json`), capture exact diagnostics, and record minimal ground-truth diffs.
  - Filter every synthetic sample through `services/gates/gate_runner.py::run_gates()` (`Conftest` + `Trivy` + `Checkov`) so the model is trained on **secure-by-default** HCL (KMS encryption, IMDSv2 enforced, no wildcard IAM).

#### Step 1.2 — Fine-Tuning & Quantization Recipe
- Base candidates: 3B–4B code-specialized dense models (`Qwen2.5-Coder-3B-Instruct`, `Qwen3-4B`, or equivalent Apache-2.0/MIT checkpoint).
- Training stages:
  1. **SFT (QLoRA, rank 32–64):** Train on strict JSON parameter extraction, component-scoped HCL/Ansible synthesis, and unified-diff repair formats with zero conversational filler.
  2. **DPO / Rejection Sampling via Compiler Oracle:** Sample $N=4$ repairs per failing `tofu validate` / `G2` case; label passing diffs (`exit_code == 0` and zero new G2 violations) as chosen and failing/suppression-cheating diffs as rejected.
- Export quantized GGUF/MLX/AWQ artifacts and validate against a held-out benchmark measuring:
  - First-pass `tofu validate` pass rate,
  - Repair resolution rate within `MAX_STAGE_ATTEMPTS = 3`,
  - Average tokens/sec and cost-per-session vs. baseline 32B/frontier models.

#### Step 1.3 — Wire Tiered Model Routing in Backend
- Update `platform/backend/services/model_connectivity.py` and `orchestrator.py`:
  - Add task-routed profile slots: `IACGENIE_MODEL_SMALL_CODER` (`<5B` endpoint) and `IACGENIE_MODEL_ESCALATION` (32B / frontier fallback).
  - Route `clarify`, `architect_params`, and `repair_attempt == 1` to `IACGENIE_MODEL_SMALL_CODER`.
  - Automatically escalate to `IACGENIE_MODEL_ESCALATION` when `repair_attempt >= 2` or when the `<5B` model fails JSON/diff schema parsing twice.
  - Surface model tier used in `generation_jobs.metadata` and `AuditLogPage` for cost & quality observability.

### Acceptance Criteria
- `<5B` local model runs on <= 6 GB VRAM (or Apple Silicon unified memory) and resolves >= 80% of single-file `tofu validate` failures in <= 2 attempts.
- Escalation path triggers cleanly without stalling `orchestrator.py` when `repair_attempt >= 2`.
- `AIRGAP_MODE=true` works with zero external model endpoints.

---

## Feature 2: Fine-Tuned `<5B` Local AWS Architecture & Cost Decision Model

### Goal & Architectural Principle
Replace the rigid 3-class keyword heuristic in `platform/backend/services/architect/intent.py` (`web_app`, `api_backend`, `analytics`) with an AWS-expert `<5B` decision model that reasons over latency, availability, compliance, and cost trade-offs.

> **Hard Rule — Zero Parametric Price Math:** The `<5B` model **must never compute or invent dollar figures** from weights. It outputs structured **architectural decisions and `service_specs` JSON**; all pricing calculations remain exclusively inside `services/pricing/resolver.py` (`Decimal` math over versioned `price_snapshots`, fail-closed `UNKNOWN_PRICE`) and `services/pricing/levers.py`.

### Implementation Instructions

#### Step 2.1 — Construct the AWS Decision Training Corpus
- Use `/aws_production_architectures_1000.json` (1,000 production blueprints across 18 industries) as the seed taxonomy.
- Create `[NEW] scripts/training/build_arch_decision_dataset.py` generating multi-option decision records:
  - Input: Workload profile (`RPS`, `SLA`, `RPO/RTO`, compliance frameworks like `SOC 2` / `HIPAA`, data volume, monthly budget target, team ops maturity).
  - Output (strict JSON):
    - `recommended_variants`: 3 distinct architectural options (`budget`, `balanced`, `ha_enterprise`), each containing:
      - `pattern_id`, `primary_aws_services[]`,
      - `tradeoffs` (pros, cons, operational complexity, failure domains),
      - `service_specs[]` formatted directly for `services/pricing/resolver.py::PriceResolver.lookup(spec)` (e.g., instance families, storage GB, Multi-AZ flags, NAT gateway counts),
      - `assumptions{}` matching `DEFAULT_ASSUMPTIONS` keys (`ec2_instances`, `s3_gb_months`, `data_transfer_out_gb`, etc.).

#### Step 2.2 — Fine-Tune & Integrate into `services/architect/`
- Fine-tune the `<5B` decision model with strict JSON-schema constrained decoding (`response_format: json_schema` in vLLM/Ollama/LiteLLM).
- Extend `platform/backend/services/architect/intent.py` and `agent.py`:
  - Add `[NEW] services/architect/decision_advisor.py` invoked by `ArchitectAgent.propose()` when `IACGENIE_ARCH_DECISION_MODEL` is configured.
  - Fallback guarantee (preserving `intent.py`'s invariant *"classification never raises and never depends on the network"*): on timeout, invalid JSON, or missing model, seamlessly degrade to `classify_intent_heuristic()` + catalog ranking.
  - Feed every generated `service_specs[]` through `services/pricing/service.py` + `levers.py` so `Budget / Balanced / HA` monthly USD figures and savings levers remain deterministic and auditable.

#### Step 2.3 — Surface Trade-off Cards in UI
- Update `platform/frontend/pages/ArchitectPage.tsx` and `pipeline/ArchitectStage.tsx`:
  - Render decision rationale (`SLA`, `RPO/RTO`, scaling strategy, why RDS vs. Aurora Serverless v2 vs. DynamoDB was chosen) alongside deterministic `PriceQuote` confidence badges (`high` / `medium` / `low` / `UNKNOWN_PRICE`).

### Acceptance Criteria
- Given an enterprise prompt (e.g., *"Fintech ledger requiring 99.99% SLA, SOC 2, RPO=0 under $800/mo"*), the decision model produces valid `service_specs` JSON in < 3s locally.
- Zero hallucinated prices: every dollar amount displayed originates from `PriceResolver` and records its snapshot date (`prices_as_of`).

---

## Feature 3: Stage Infra Apply (Real Cloud Staging Environment Promotion)

### Goal & Architectural Principle
Close the gap left by Floci (`services/sim_profiles.py`), which only emulates 6 AWS service prefixes (`aws_s3_`, `aws_dynamodb_`, `aws_sqs_`, `aws_sns_`, `aws_ssm_`, `aws_secretsmanager_`) and comments out VPC, EC2, ALB, RDS, EKS, Lambda, and IAM resources. Give teams a **3-tier promotion pipeline**:

1. **Tier 1 — Simulated Sandbox (Floci `:4566` + Docker CM Nodes):** `$0`, fast syntax/CM convergence smoke checks.
2. **Tier 2 — Stage Infra Apply (Isolated Real Staging AWS Account):** Ephemeral or persistent real cloud deployment behind strict IAM, budget, and TTL controls so teams verify live endpoints, security groups, and CM convergence.
3. **Tier 3 — Production Apply:** Promoted from the verified staging plan/artifact with G3 semantic checks + human approval.

### Implementation Instructions

#### Step 3.1 — Implement Real STS `AssumeRole` Credential Resolution
- Complete `AwsCloudAdapter.credentials_resolve()` in `platform/backend/services/cloud_adapters/aws.py` (currently raising `CloudFeatureNotImplemented("F5.4")`):
  - Resolve `cloud_credentials` (`kind = 'aws_assume_role'`) via OpenBao (`infra/ansible/roles/openbao/` patterns) to obtain `role_arn` + `external_id`.
  - Call `sts:AssumeRole` with short-lived `DurationSeconds=900`–`3600` and scoped `RoleSessionName = iacgenie-stage-{project_id}-{session_id}`.
  - Inject temporary `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN` **only** into the isolated `iacgenie-tofu-runner` sidecar child environment (`CHILD_ENV_HOOK`), never onto disk or logs.

#### Step 3.2 — Database Schema & Environment Isolation
- Check `alembic heads` first per `WORKSPACE-CONVENTIONS.md` before creating the next sequential migration!
- Add migration extending `projects` / `environments` (or new `environment_targets` table):
  - `environment_tier` (`sandbox` | `staging` | `production`),
  - `staging_credential_profile_id` (FK → `cloud_credentials.id`, **must** be distinct from production credential profile via DB/API check),
  - `staging_monthly_budget_cap_usd` (`NUMERIC(12,2)`),
  - `staging_ttl_hours` (`INTEGER DEFAULT 24`, nullable for persistent staging),
  - `state_prefix` enforcing strict MinIO key separation (`iacgenie/states/{org_id}/{project_id}/staging/` vs. `/prod/`).

#### Step 3.3 — Stage Promotion Workflow & Auto-TTL Teardown
- Add `[NEW] routers/staging.py` (or extend `routers/deployments.py` & `routers/tofu.py`):
  - `POST /api/staging/{session_id}/promote`:
    1. Verifies upstream **Checkpoint 1 & Checkpoint 2** security gates (`Feature 5`) passed with zero `CRITICAL`/`HIGH` unwaived findings.
    2. Runs `PriceResolver` on the staging `tfplan.json`; rejects with `409 BUDGET_CAP_EXCEEDED` if lower-bound monthly cost exceeds `staging_monthly_budget_cap_usd`.
    3. Executes `tofu apply` inside `iacgenie-tofu-runner` (`TOFU_RUNNER_MODE=sidecar`) against the staging AWS account.
    4. If composite (`has_cm_component`), builds inventory from staging `tfstate` outputs and runs `cm_converge` + `cm_verify` (`services/cm_runner.py`).
    5. Schedules a Celery beat/ETA task `celery_worker.staging_ttl_destroy` at `now + staging_ttl_hours` (with UI countdown + "Extend TTL" / "Destroy Staging Now" controls).

#### Step 3.4 — Frontend Stage Promotion UI
- Extend `platform/frontend/ui/MonacoWorkspacePanel.tsx` and `pages/DeploymentsPage.tsx`:
  - Replace binary `Simulated vs. Real` toggle with a clear 3-step promotion bar: **Sim (`Floci`) → Stage (`AWS Staging`) → Prod (`Gated`)**.
  - Display live staging endpoints/outputs (`tfstate` outputs), remaining TTL countdown, real-time WS deployment logs, and a one-click **"Promote Verified Bundle to Production"** / **"Destroy Staging Stack"** bar.

### Acceptance Criteria
- Staging applies cannot reuse production `cloud_credentials` or production MinIO state keys.
- Budget gate blocks any staging apply exceeding `staging_monthly_budget_cap_usd` before `tofu apply` executes.
- Auto-TTL teardown reliably runs `tofu destroy` and logs outcome to `audit_logs`.

---

## Feature 4: Context-Aware AWS Architect Q&A Agent with RAG Pipeline

### Goal & Architectural Principle
Turn `ArchitectPage.tsx` from a static form into an interactive **Staff AWS Architect Q&A Agent** that answers architecture, sizing, cost, and migration questions—and converts approved answers directly into a Diagram Gate session.

> **Differentiation Rule:** Generic "chat with AWS docs" is a commodity. IaCGenie's RAG must fuse **three corpora**: (1) curated AWS blueprints & Well-Architected/quota docs, (2) the org's `iacgenie-policies` Rego rules + `price_snapshots`, and (3) the project's live `state_addresses` and `drift_events`.

### Implementation Instructions

#### Step 4.1 — Hybrid Local Vector + Metadata Store (`pgvector`)
- Use the existing PostgreSQL cluster (`infra/docker-compose/docker-compose.base.yml`) with the `pgvector` extension (keeping stack footprint minimal and `AIRGAP_MODE=true` compliant).
- Check `alembic heads`, then add migration creating `rag_knowledge_chunks`:
  - Columns: `id`, `org_id` (nullable — `NULL` for global AWS/blueprint docs, tenant-scoped with **Postgres RLS** for workspace state/policies!), `source_kind` (`blueprint` | `aws_doc` | `policy` | `state` | `drift`), `source_ref`, `title`, `content`, `metadata JSONB`, `embedding vector(dim)`, `updated_at`.
- Create `[NEW] services/rag/indexer.py`:
  - **Global Corpus (seeded offline in bundle):** Chunk `/aws_production_architectures_1000.json` (1,000 blueprints), AWS Well-Architected Pillar summaries, and service quota tables.
  - **Tenant Corpus (incremental sync):** Index `iacgenie-policies/policy/` Rego rule descriptions, active `state_addresses` / resource attributes, and open `drift_events`—strictly isolated by `org_id` RLS so tenant A never retrieves tenant B's topology.
  - **Local Embeddings:** Run a small local embedding model (e.g., `bge-small-en-v1.5` / `nomic-embed-text` via Ollama/vLLM `/v1/embeddings`) so zero data leaves the VPC.

#### Step 4.2 — Retrieval & Grounded Citation Pipeline
- Create `[NEW] services/rag/architect_qa.py` and `[NEW] routers/architect_qa.py`:
  - `POST /api/architect/ask`:
    1. Hybrid retrieval: BM25/keyword (`tsvector`) + cosine vector similarity (`pgvector`), filtered by `org_id IS NULL OR org_id = :caller_org_id`.
    2. Attach live `PriceResolver` cost lookup for any AWS services compared in the query.
    3. Prompt the `<5B` Decision Model (or configured LLM) with retrieved chunks + strict citation instructions (`[Source: AWS-ARCH-0042]`, `[Policy: strict/public_ingress.rego]`, `[State: prod/aws_db_instance.pg]`).
    4. Return `{ answer_markdown, citations[], estimated_cost_comparison[], blueprint_handoff_payload }`.
  - `POST /api/architect/ask/{qa_id}/to-diagram`: Instantiates a `GeneratorUI` / `Diagram Gate` session pre-populated with the discussed architecture spec.

#### Step 4.3 — Frontend Conversational Architect Panel
- Extend `platform/frontend/pages/ArchitectPage.tsx`:
  - Add a split **Ask AWS Architect (RAG)** drawer/tab showing inline citations, policy compatibility badges, deterministic monthly cost deltas, and a **"Send to Diagram Gate →"** CTA.

### Acceptance Criteria
- Cross-tenant RAG isolation verified in `platform/backend/tests/isolation/` (org A queries never retrieve org B's `state_addresses` or `drift_events`).
- Works 100% offline under `AIRGAP_MODE=true` using local embeddings and pre-bundled `aws_production_architectures_1000.json` + Well-Architected chunks.
- Every architectural answer renders verifiable citations and can launch a Diagram Gate workflow in one click.

---

## Feature 5: Pre-Staging Trivy + Checkov Security Gate & Guarded Auto-Fix

### Goal & Architectural Principle
Eliminate security misconfigurations before code ever reaches Staging or Production by activating real `Trivy` + `Checkov` scanning (already built into `infra/runner-images/base/Dockerfile` and `services/gates/policy_g2.py`) across the **main creation → staging pipeline**, paired with guarded AI auto-remediation.

> **Critical Placement Rule (Avoid the Floci Trap):**
> Never scan the Floci-transformed workspace *after* simulated apply. `services/sim_profiles.py::transform_stack()` writes dummy `test`/`test` credentials into `provider_overrides.tf` and **comments out all unsupported AWS resources** (EC2, VPC, RDS, EKS, IAM, Lambda). Scanning post-transform misses 80%+ of real risks and triggers false positives on Floci overrides.

### Implementation Instructions

#### Step 5.1 — Wire Two-Checkpoint Security Scanning into Creation & Staging
1. **Checkpoint 1 (Shift-Left Source Gate — After `tofu validate`, *Before* Floci Sim):**
   - Replace/augment the regex-only review in `agents/static_analysis_agent.py` by calling `services/gates/gate_runner.py::run_gates()` on the **untransformed workspace** (`tofu/*.tf` and `cm/<id>/*`).
   - Runs `Conftest` (`iacgenie-policies`), `Trivy config` (`0.77.0`), and `Checkov` (`3.4.14`) inside the hardened runner container.
2. **Checkpoint 2 (Pre-Staging Plan Gate — Right *Before* Staging `tofu apply`):**
   - After staging `tofu plan -out=tfplan.staging.bin`, export `tofu show -json tfplan.staging.bin > tfplan.staging.json`.
   - Run `trivy config` + `checkov -f tfplan.staging.json` + `conftest` on the resolved plan JSON so variable interpolations, `for_each` loops, and module defaults are evaluated accurately before real cloud resources are created.

#### Step 5.2 — Finding Deduplication & Severity Policy
- Create `[NEW] services/gates/finding_normalizer.py`:
  - Trivy (`AVD-AWS-*`) and Checkov (`CKV_AWS_*`) overlap heavily on AWS checks. Normalize and deduplicate findings by `(resource_address, normalized_control_category)` while preserving both scanner IDs for auditability.
  - Default enforcement policy:
    - `CRITICAL` / `HIGH` (Trivy) or failed `Conftest` / `Checkov` high-severity rules ⇒ **BLOCK (`FAIL`)** before Staging Apply.
    - `MEDIUM` / `LOW` ⇒ **`WARN`** (non-blocking, logged to `audit_logs` and displayed in `ProblemsPane`).

#### Step 5.3 — Guarded Security Auto-Fix Loop
- Extend `orchestrator.py` and `agents/remediation_agent.py` with a dedicated `security_repair` sub-loop (bounded by `MAX_SECURITY_REPAIRS = 2`):
  1. **Allow-listed Safe Hardening (Auto-Fixable):** Missing encryption at rest (`storage_encrypted`, S3 SSE/KMS), missing S3 `aws_s3_bucket_public_access_block`, IMDSv2 (`http_tokens = "required"`), KMS key rotation, CloudWatch log retention, TLS minimum version.
  2. **Intent-Changing Findings (Escalate to Human via `RepairDiffModal`):** Open ingress CIDRs (`0.0.0.0/0` requiring user's corporate CIDR), IAM policy wildcard removal, or public-to-private subnet relocation.
  3. **Anti-Cheating Suppression Guard (Mandatory):** Before accepting any AI-generated security patch, scan the diff and **reject (`422` / fail patch)** if the model added any inline suppression (`#checkov:skip=`, `#trivy:ignore:`, `#tfsec:ignore:`, `# nosec`).
  4. **Mandatory Re-Verification:** Every accepted fix automatically re-runs `tofu fmt → tofu validate → Checkpoint 1 (G2)` so security fixes never break HCL syntax.

### Acceptance Criteria
- Scanning runs on untransformed source *before* Floci transform, and on `tfplan.staging.json` *before* Staging Apply.
- Any AI patch attempting `#checkov:skip` or `#trivy:ignore` is deterministically rejected.
- `CRITICAL`/`HIGH` findings block Staging Apply (`409 SECURITY_GATE_FAILED`) until fixed or explicitly waived with an audited justification + expiry.

---

## Platform Production-Hardening Prerequisites

Before rolling out Features 1–5 to external enterprise customers, resolve these foundational risks identified in the platform audit:

1. **Remove `/var/run/docker.sock` from `iacgenie-backend` & Celery Worker:** Currently mounted in `infra/docker-compose/docker-compose.base.yml` for `cm_runner.py`. Move CM container execution behind a dedicated, narrow-API `cm-runner` sidecar (mirroring `iacgenie-tofu-runner`) or rootless isolated runners.
2. **Enforce `TOFU_RUNNER_MODE=sidecar` + Registry Egress Proxy:** Forbid `inline` OpenTofu execution in production (`SEC-01`) and route `iacgenie-runner-net` through a domain-allowlisted proxy (`SEC-17`) so untrusted `.tf` `data "external"` blocks cannot exfiltrate `BAO_TOKEN` or `MINIO_SECRET_KEY`.
3. **Auto-Unseal & Single Canonical Compose:** Configure OpenBao auto-unseal + automated restore drills (`scripts/compliance/collect_backup_drill.sh`) and retire the legacy Ansible `docker-compose.yml.j2` drift path (`docs/VM-BASELINE-AUDIT.md`).
4. **Right-Size Control Plane Limits:** Raise `iacgenie-backend` limits above `512m` RAM / `100` PIDs in `docker-compose.base.yml` to prevent OOM/fork failures during concurrent WebSocket streams, RAG queries, and staging plans.

---

## Recommended Rollout Sequence

| Phase | Deliverables | Primary Verification Command / Gate |
|---|---|---|
| **Phase A (Weeks 1–3)** | Hardening prerequisites + **Feature 5** (Pre-Staging Trivy/Checkov + Guarded Auto-Fix) | `pytest tests/unit/test_gates.py tests/unit/test_gates_g3.py` + anti-suppression tests |
| **Phase B (Weeks 4–7)** | **Feature 3** (Stage Infra Apply + STS `AssumeRole` + Budget Gate + Auto-TTL) | End-to-end staging apply → verify → TTL destroy test |
| **Phase C (Weeks 8–10)** | **Feature 4** (AWS Architect RAG Q&A on `pgvector` + `aws_production_architectures_1000.json`) | Tenant isolation suite (`isolation-gate.yml`) + offline `AIRGAP_MODE=true` test |
| **Phase D (Weeks 11–16)** | **Feature 2** (`<5B` AWS Decision Model) + **Feature 1** (`<5B` IaC Codegen/Repair Model) | Offline eval suite against OpenTofu v1.12.5 + `PriceResolver` determinism checks |

---

*Note: A companion interactive 3D frontend showcase demonstrating Diagram Gate, Mixed OpenTofu+CM contracts, G1–G3 Gates, Floci/CM Sandboxes, and Shadow Infra Radar was prototyped outside the repo tree during planning and can be ported into `platform/frontend/pages/LandingPage.tsx` in a dedicated frontend PR.*
