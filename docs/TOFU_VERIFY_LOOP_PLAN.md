# IaCGenie — OpenTofu Verify → Self-Repair → Simulated Apply (Floci)

Status: **IMPLEMENTED** (closed out 2026-12-09) · Board: `iacgenie-platform` · Task prefix: `VFY-*`
Owner: platform-architect (persona `.agent/personas/platform-architect.md`)

> **This plan is fully shipped.** All phases VFY-0 … VFY-4 landed on `main`; the §2
> "current-state audit" below is a **historical pre-implementation snapshot** — every item
> listed there as theatre/dead/broken has since been fixed (annotations inline).
>
> Verification & evidence:
> - `docs/QA-VFY-PHASE1-REPORT.md` — VFY-1.6 Phase-1 E2E (real stages + forced repair cycle)
> - `docs/QA-VFY-ACCEPTANCE-REPORT.md` — VFY-3.5 master acceptance E2E (verify → repair → plan → sim-apply → destroy)
> - `docs/QA-INTEGRATED-TOFU-FLOW-REPORT.md` — GT-4 integrated single-surface flow E2E
> - `docs/SECURITY-VFY-REVIEW.md` — VFY-4.1 security review + hardening verification
> - `docs/CHANGELOG-VFY.md` — full shipped-change ledger (VFY-0.1 … VFY-4.2, GT-1 … GT-4, GEN-BUG)
> - Runtime guide: `platform/docs/DEV-STACK.md` (§ "OpenTofu verify loop")
>
> Normative UX contract: `docs/GENERATOR_TOFU_FLOW_SPEC.md` (single-surface OpenTofu flow;
> `/tofu-workbench` retired with redirect to `/generator`).

## 1. Goal & acceptance criteria

End-to-end, driven from the UI:

1. Generated code runs through real `tofu fmt` → `tofu init` → `tofu validate` with streamed
   output and structured diagnostics.
2. Any stage failure automatically feeds code + error back to the LLM, regenerates, re-runs the
   stage (bounded), and shows the fix in Monaco with a diff.
3. When all three pass, `tofu plan` renders a real plan preview, then `tofu apply -auto-approve`
   runs **against Floci** (local AWS emulator, `floci/floci`, :4566) — never real cloud — with
   results, resource list, and cleanup shown in UI.

Acceptance scenario (scripted, reproducible): prompt → approve → fmt/init/validate green
(incl. ≥1 forced-repair cycle demonstrated) → plan preview → simulated apply completes →
`destroy` tears down → all events visible in UI timeline + audit log.

## 2. Current-state audit (evidence, 2026-12-08)

Real and reusable:

- OpenTofu **v1.12.5 binary already in the backend image** (Dockerfile stage 1).
- `agents/command_agents.py` — `CommandAgent` executes real `tofu fmt -recursive / init -upgrade /
  validate / plan -out=tfplan / apply -auto-approve tfplan` via argv subprocess in
  `$WORKSPACE_ROOT/{session_id}`, streams logs to Redis, classifies errors
  (RETRYABLE / CLARIFICATION / HUMAN_REQUIRED / FATAL), emits `retry_feedback` →
  `next_phase: GENERATE`. The repair-loop primitive exists.
- `state_machine.py` VALID_TRANSITIONS already allows VALIDATING→CODING, PLANNING→CODING,
  APPLYING→CODING repair cycles.
- Orchestrator nodes `_node_validating/_node_planning/_node_applying/_node_testing` exist.
- Frontend: `MonacoWorkspacePanel` has a 5-stage stepper (Format/Init/Validate/Plan/Apply),
  `TofuWorkflowStatusBar`, and an `onFixWithAi(stageId, errorLog)` callback.
- `human_loop/` (approval, escalation, interrupt) + `InterruptOverlay.tsx`; deployments subsystem
  with WS log streaming; `DiffPanel`/`TofuPlanOutput`/`OpenTofuTabPanel` built but unused.

Theatre / dead / broken at audit time — **all resolved, kept as a historical record**:

- ~~**Plan & Apply stages are hardcoded fiction**~~ — **FIXED (VFY-1.3, `e98fa63`)**: the
  stage-bar theatre in `MonacoWorkspacePanel.tsx` (canned success log lines, no API call;
  init faked with a timer) was deleted; `useTofuStages` now drives the real `/api/tofu/*`
  endpoints. See `docs/GENERATOR_TOFU_FLOW_SPEC.md` for the shipped contract.
- ~~**`/api/code/format|validate` docker-spawn sims**~~ — **FIXED (VFY-0.4, `fdda381`)**:
  they are now thin `TofuRunner` ad-hoc wrappers (no docker socket dependency); the
  silent-success trap is gone — tool errors map onto diagnostics (plan §4.1 legacy note).
- ~~**LangGraph rear half orphaned**~~ — **FIXED (VFY-1.1, `936591b`)**: coding → validating
  rewired; stage factory + repair node + stage events landed; the autonomous loop walks
  validating/planning/applying with human gates.
- ~~**`src/sandbox_manager/` stub**~~ — superseded: execution goes through the argv-only
  `TofuRunner` service (VFY-0.3, `d04b969`) + hardened sidecar (VFY-2.1, `ba50c8c`).
- ~~**Wrong-binary smell (`hashicorp/terraform`)**~~ — **FIXED**: everything targets the
  `tofu` v1.12.5 binary in the backend image; docker-spawn format/validate paths removed.
- ~~**Operational gaps**~~ — **FIXED**: persistent `iacgenie_workspaces` +
  `iacgenie_plugin_cache` named volumes, celery worker in compose, disk-backed `TMPDIR`
  staging for provider installs (VFY-0.2 `ffddd55`, VFY-2.2 `8ac44a8`); see
  `platform/docs/DEV-STACK.md`. Registry egress in airgapped prod still requires the
  mirrored plugin cache (§9 risk — unchanged).

## 3. Target architecture *(shipped — see `platform/docs/DEV-STACK.md` § "OpenTofu verify loop" for the runtime picture)*

```
Generator UI (Monaco + TofuStageRunner)
   │  REST: /api/tofu/{fmt,init,validate,plan,apply,destroy,status}
   ▼
Backend API ──► WorkflowOrchestrator (LangGraph, rewired)
   │               clarify → coding → validating ⇄ coding(repair)
   │                              → planning → [human gate] → applying(Floci) → testing → complete
   │               repair loop: diagnostics → coder agent → re-run stage (max N)
   ├──► TofuRunner service (sidecar container; shares workspace volume)
   │       argv-only exec of tofu; per-session dirs; timeouts; plugin cache
   ├──► Floci container (compose, :4566)
   └──► Redis pub/sub events → WS /api/workflow/{id}/ws → UI timeline
Persistence: generation_jobs (+ tofu_runs, tofu_artifacts), MinIO artifacts (plans, state, logs)
```

Two execution modes, one engine (core architectural rule — behaviour must never diverge):

- **Interactive mode**: user clicks stages in Monaco panel → REST calls → results into editor +
  stage bar.
- **Autonomous mode**: orchestrator walks the same nodes post-generate with the repair loop,
  pausing at human gates.

## 4. Contracts

### 4.1 Stage-run response (stable schema consumed by UI and repair loop)

```json
{
  "stage": "validate", "attempt": 2, "exit_code": 1, "ok": false,
  "stdout_tail": "...", "stderr_tail": "...", "duration_ms": 1234,
  "diagnostics": [{"severity":"error","message":"...","file":"main.tf","line":12,"column":3,"snippet":"..."}],
  "artifacts": {"plan_json": "minio://...", "state_ref": "..."},
  "log_ref": "..."
}
```

`validate` parses `tofu validate -json`; `plan` parses `tofu show -json tfplan`; `apply` returns
resource list + timings.

#### 4.1.1 REST endpoint contract (landed in VFY-0.4)

| Method | Route | Purpose | Quota |
|--------|-------|---------|-------|
| POST | `/api/tofu/{session_id}/{fmt\|init\|validate\|plan\|apply\|destroy}` | Execute one OpenTofu stage inside `$WORKSPACE_ROOT/{session_id}` | 10 stage calls/min/user |
| GET | `/api/tofu/{session_id}/status` | Sandbox inventory + last stage result (read-only) | 60 status reads/min/user |
| GET | `/api/tofu/{session_id}/plan` | Return the parsed plan (resource summary + sha256 + approval state) | 60 status reads/min/user |
| POST | `/api/tofu/{session_id}/plan/approve` | Record human approval binding session to the plan sha256 (gates apply) | 10 stage calls/min/user |
| POST | `/api/tofu/{session_id}/plan/revoke` | Withdraw a plan approval | 10 stage calls/min/user |

**Plan human gate (VFY-2.2).** `apply` — both over REST and inside the orchestrator's
`applying` node — requires an approved plan record (table `plan_approvals`, migration 012,
one row per session). Without one, or when the recorded digest no longer matches the plan on
disk, the request is refused with HTTP **409** carrying the reason (the orchestrator diverts to
`human_review` instead). The approval binds to the **semantic** sha256 of `tofu show -json`
(the volatile `timestamp` key is excluded before hashing), so no-op re-plans keep an existing
approval valid while any resource change forces a fresh review. A successful `plan` run also
archives the decoded plan and the binary `tfplan` to MinIO, registers `tofu_artifacts` rows and
publishes `plan_ready`; all of that is best effort and never fails the stage.

Auth: `Authorization: Bearer <jwt>` on both routes — anything else is a 401 raised by
`verify_access_token` before the handler body runs.

**Request body** (everything optional, <=5 MB, <=500 files):

```json
{"files": [{"path": "rel/path.tf", "content": "..."}], "attempt": 1}
```

Flush-save semantics: `files` are written into `$WORKSPACE_ROOT/{session_id}`
(traversal-guarded, nested directories created) **before** the stage executes, so a
caller can push a whole configuration in a single round trip. `attempt` is echoed into
the response and into the audit row (bounded 1-10).

**Response**: exactly the §4.1 `StageResult` schema plus two additive keys —
`"session_id"` and `"files_saved"` (number of flushed files). HTTP **200 whenever the
stage actually executed**; failures travel *in the body* (`ok=false`, `exit_code!=0`,
populated `diagnostics[]`) and never masquerade as success. Transport-level problems:

- `400` — invalid `session_id`, unknown stage, or a traversing file path
- `401` — unauthenticated
- `403` — not authorized for this session
- `413` — payload over 5 MB or more than 500 files
- `429` — rate limited (carries a `Retry-After` header)

Identifier validation deliberately runs **before** quota accounting so hostile ids can
never burn somebody else's rate-limit budget.

**Authorization model.** `<root>/<session_id>/.iacgenie-tofu.json` (written by
`scripts/seed_demo_workspace.py`) grants access directly to its `user_id`, or to the
holder of its `project_id` via `check_edit_permissions`. Absent meta falls back to
`check_edit_permissions(session_id, user)` (the session id is treated as a
project/workspace id). `check_edit_permissions` was lifted out of `routers/code.py`
into `utils/workspace_security.py` and **fixed**: `get_project` is already
owner-scoped (`WHERE id=:pid AND user_id=:uid`) and returns snake_case rows, so the old
`ownerId` comparison made the check permanently false on postgres.

**Audit.** Every stage invocation writes, best effort, an `audit_logs` row:
`action="tofu.<stage>"`, `resource_type="tofu_session"`, `resource_id=<session_id>`,
`details={stage, attempt, exit_code, ok, duration_ms, files_saved}` — wrapped in a 2 s
timeout and swallowed on failure (auditing never breaks the API call).

**Legacy note.** `/api/code/format` and `/api/code/validate` stay for the current
frontend but are now thin `TofuRunner` ad-hoc wrappers (ephemeral
`adhoc-<first 16 hex of sha256(content)>` workspace holding `main.tf`, removed after
every request). `/api/code/validate` no longer returns `success` when the underlying
tool errored — it maps runner diagnostics onto the Monaco marker shape and synthesizes
one error marker from `stderr` when the tool complains without structured diagnostics.
The docker-based `/api/code/lsp` websocket was removed (no docker socket in the backend
image, no callers); tflint is likewise absent until VFY-1.x reintroduces it behind the
runner sidecar. Frontend migration onto `/api/tofu/*` **landed in VFY-1.3** (`e98fa63`).

### 4.2 WS event taxonomy (Redis → `/api/workflow/{id}/ws`)

`stage_started`, `stage_finished(stage, ok, duration)`, `diagnostics(found)`,
`repair_attempt(n, stage)`, `plan_ready(resource_summary)`, `apply_progress(line)`,
`apply_finished(resources_created[])`, `simulate_destroyed`.

### 4.3 DB (Alembic)

- `tofu_runs(id, session_id, stage, attempt, status, exit_code, duration_ms, diagnostics_json, stdout_ref, created_at)`
- `tofu_artifacts(run_id, kind[plan|state|log|tfplan], minio_key, size, sha256)`
- `generation_jobs.sim_target` (floci|none) + `sim_profile_id`
- Batch the missing `revoked_tokens` migration with these.

## 5. Repair-loop contract (the heart)

- **Trigger**: any stage exit≠0. Classification: init egress/version issues → RETRYABLE without
  LLM; validate/plan/apply → diagnostics-driven LLM repair.
- **LLM input**: refined_spec + stage + machine-readable diagnostics + only referenced files
  (trimmed) + strict output contract (existing `FILE: name` blocks) + "change only what
  diagnostics implicate; do not restructure". Temperature lowered for repair calls; stderr
  fallback truncated ~4KB.
- **Bounds**: ≤3 attempts/stage, ≤6/session, wall-clock budget per session; exhaustion →
  `human_review` (existing InterruptOverlay + approve endpoint) with full attempt history.
- **Idempotency**: each attempt = new `tofu_runs` row + workspace snapshot dir; revert = restore
  snapshot. Identical diagnostics-hash twice consecutively → stop and escalate (no-progress trip).

## 6. Floci simulated apply

Coverage reality: Floci emulates S3, DynamoDB, SQS, SNS, SSM, SecretsManager-class services with
real AWS wire protocols and per-service `endpoints {}` overrides; it does **not** emulate
EKS/VPC/ELB/ElastiCache/IAM. Hence three **Simulation Profiles**:

1. `floci-native` — curated template library (S3+DynamoDB+SQS+SSM) demonstrating the full
   verify→apply→destroy loop; default for simulator/workshop flows.
2. `transform` — deterministic transformer emits `provider_overrides.tf` (endpoints→floci:4566,
   `skip_credentials_validation`, `skip_requesting_account_id`, `s3_use_path_style`, test/test
   creds), maps supported resources, honestly reports unsupported ones as "skipped (not
   emulated)". Transformer output must pass `validate` before apply.
3. `plan-only` — full-fidelity `tofu plan`, no apply; honest default for EKS-class stacks.

State: local backend per session (M3), S3-backend-on-Floci as stretch. Lifecycle: apply →
verify (query Floci, show checklist) → retain N hours → auto `destroy` → archive artifacts to
MinIO. Resources tagged `iacgenie-{session_id}`. Safety: apply refuses unless `sim_target=floci`;
no real-cloud credentials ever reach the runner; SIMULATED watermark everywhere.

## 7. Security & guardrails

Argv-only subprocess exec (kill `sh -c` git-push pattern), path-traversal validation (reuse
`code.py`), payload caps, per-user/project quotas, rate limits on `/api/tofu/*`. Runner
container: read-only rootfs except workspace, non-root, no docker socket, dropped caps, network
segmented (registry + floci only). RBAC via existing `check_edit_permissions`; audit-log every
invocation; WS auth via existing token query param.

## 8. Milestones ↔ board phases *(all complete — 2026-12-09)*

| Phase | Theme | Tasks | Status |
|-------|-------|-------|--------|
| VFY-0 | Foundation: land fixes, compose services, TofuRunner abstraction, plan doc | 0.1–0.4 | ✅ DONE |
| VFY-1 | Real verify stages + repair loop + UI truth + crash sweep + E2E | 1.1–1.7 | ✅ DONE |
| VFY-2 | Plan preview + runner sidecar + gating | 2.1–2.3 | ✅ DONE |
| VFY-3 | Floci simulated apply (service, profiles, templates, panel, acceptance E2E) | 3.1–3.5 | ✅ DONE |
| VFY-4 | Hardening: security review, metrics/CI, docs closeout | 4.1–4.3 | ✅ DONE |

Cross-cutting GT arc (single-surface UX): GT-1 spec, GT-2 ownership meta, GT-3 workbench
retirement, GT-4 integrated E2E — plus GEN-BUG `d5c23f2` (CODING-leg revival). Ledger:
`docs/CHANGELOG-VFY.md`.

Dependency map lives in `~/.hermes/vfy_deps.json` (machine-readable, used by the dispatch cron).

## 9. Risks & open decisions

- Floci coverage vs ambition → three-profile strategy; simulator defaults to template pack.
- Transformer correctness → deterministic-first templated overrides; LLM only for mapping
  suggestions; output must pass validate.
- Interim in-backend exec (before sidecar) acceptable only behind the TofuRunner interface with
  timeouts/quotas.
- Provider egress in prod/airgap → mirrored plugin cache required before non-dev deploys.
- State pollution → per-session dirs + snapshots + TTL GC; shared-Floci tagging agreed upfront.

## 10. Working agreements for all VFY tasks

- Repo: `~/.hermes/git_clone_dir/iacgenie-platform` (remote `origin` = GitHub main).
- Every task ends with commit + `git push origin main`; SHA recorded in the kanban completion
  summary (verified via `git ls-remote origin main`).
- If the shared clone is contended (`index.lock`), use a worktree: `git worktree add
  /tmp/vfy-<task-id> main`, commit there, `git push origin HEAD:main`, then remove worktree.
- Verification gate: cite real command output in the completion summary; never imply success
  that was not run.
- Compose/Infra changes go through `infra/docker-compose/` + Ansible templates (Ansible is the
  source of truth); never hand-edit deployed containers.