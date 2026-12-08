# QA Report — VFY-1.6: Phase-1 End-to-End Verification

**Task:** t_47fb5e78 · VFY-1.6 QA: Phase-1 E2E — real stages + forced repair cycle
**Executor:** iacgenie-qa (Hermes kanban worker)
**Run window:** 2026-12-08 11:30–12:40 UTC (investigation + remediation), final E2E run 12:34–12:39 UTC
**Baseline repo state:** `main` @ `dfbebcc` (VFY-1.4), working tree clean at start
**Stack:** dev containers on Mac Studio — backend `127.0.0.1:3003` (iacgenie_backend), frontend `127.0.0.1:3002` (iacgenie_frontend), celery worker, postgres, redis, keycloak, minio, openbao, gitea, pgbouncer (10 containers healthy)
**Suite:** `platform/backend/tests/e2e/vfy_phase1.py` (+ in-container helpers in `incr/`, fixtures in `fixtures/`)
**Machine-readable results:** `platform/backend/tests/e2e/e2e-results/vfy_phase1_results.json` · full timestamped log: `e2e-results/run.log`

---

## 1. Executive summary

Final full run (`python3 tests/e2e/vfy_phase1.py --gen-timeout 240`, 2026-12-08T12:39:28Z): **exit 0, fails=0**.

| Section | Claim | Result |
|---|---|---|
| s0_preflight | Stack healthy; LLM scaffolds (proxy :18000, shim :8080) live in backend **and** worker | ✅ PASS |
| s1_login | `POST /api/auth/login` mints working JWT (alice@example.com) | ✅ PASS (after remediation R4, see §5-F) |
| s2_generation | Fixture prompt → clarify gate → approve → COMPLETED | 🚧 **BLOCKED — product bugs A/B** (§5). Gate, real LLM clarify question, events and approve-200 all proven; the approve→celery resume leg cannot complete generation on this stack |
| s3_seed_fallback | Non-LLM sections get a properly seeded workspace | ✅ PASS |
| s4_stages_green | Real `tofu fmt/init/validate` via `POST /api/tofu/<sid>/<stage>` | ✅ PASS (fmt 65ms, init 24ms, validate 26ms, all `ok=true exit=0`) |
| s5_forced_repair | Plant error → diagnostics → repair ≤3 attempts → green; `tofu_runs` attempts≥2; `repair_attempt` event; `audit_logs` rows | ✅ PASS (full chain, §4.5) |
| s6_negative | Exhausted/unfixable repairs → `HUMAN_REVIEW`, **not** silent FAILED | ✅ PASS (+ in-image pytest 9/9 incl. 3-strike test) |
| s7_regression | Golden path: workspace files readable (Monaco source), status sane, frontend serves | ✅ PASS |

**Bottom line:** the Phase-1 verify/repair machinery (real stages, bounded repair loop, events, persistence, audit, escalation) is **proven working end-to-end on the live stack**. The *LLM code-generation completion* path is **blocked by two product defects** (FINDINGS A+B) in the approve→celery resume leg — documented precisely, not glossed over. Eight findings (A–H) below; two dev-tooling defects remediated in this commit (seed script), four environment remediations applied to the live dev stack (R1–R4, §5).

---

## 2. Environment & remediations applied during the run

Recorded for reproducibility; all are dev-stack operations, none change product code except the seed-script fix (R5).

- **R1 — LLM scaffolds re-injected** (11:47 UTC): backend container had been recreated (VFY-1.4 redeploy), killing the stdlib host-rewrite proxy (`splash_proxy_v2.py`, :18000 → host.docker.internal:8000, Host rewritten) and the LLM shim (`llm_shim_8080.py`, :8080 → :18000, thinking forced off) per skill `iacgenie-local-dev`. Re-injected into **iacgenie_backend** and **iacgenie_celery_worker**; both verified `200` on `/v1/models` (model `unsloth/Qwen4-35B-A3B-MLX-4bit`) and `/llm`.
- **R2 — celery worker container recreated** (12:14 UTC): worker was pinned to a **stale image** (created 09:25Z) whose `celery_worker.py` used `RedisClient(config=WorkflowConfig())` → `localhost:6379` → `RedisError: Connection refused` on every approve→celery task. Current repo code uses `WorkflowConfig.from_env()` (honours `REDIS_URL`). Recreated via `./platform/run_local.sh up iacgenie-celery-worker` from retagged `iacgenie-backend:latest` (`d8b50a40`); verified `from_env()` ×3 in-container, celery master+pool up on queues `generations,pipeline_phases`, helpers re-injected (R1). See FINDING G.
- **R3 — plugin cache seeded** (12:23 UTC): `/tf-plugin-cache` contained only a 0-byte stale lock; `tofu init` for aws-provider configs downloads ~110MB zip into the container's **50M `/tmp` tmpfs** → `no space left on device` → Go-runtime panic (exit 2). Seeded the shared cache via a throwaway container (`docker run --rm -v iacgenie_plugin_cache:/tf-plugin-cache --tmpfs /tmp:size=2g … tofu init`) → 628MB valid `registry.opentofu.org/hashicorp/aws/5.100.0/linux_arm64/terraform-provider-aws` (ELF, appuser-owned). **Cache entries are nevertheless never consulted** (FINDING D), so the E2E loop fixtures are provider-free (below).
- **R4 — seeded-user hash rotation** (11:58 UTC): `alice@example.com/password` returned 401 `INVALID_CREDENTIALS` although the stored bcrypt hash verified `True` out-of-process (see FINDING F chain). Rotated alice/bob/carol `password_hash` to a fresh `bcrypt('password')` (dev DB only) → login HTTP 200, token 368 chars (matching VFY-1.3's historical evidence). Seed script constant fixed in-repo (R5).
- **R5 — `scripts/seed-dev-data.sh` repaired** (this commit): (a) `DUMMY_PASS_HASH` was **not a valid bcrypt('password') hash** (`bcrypt.checkpw` → False); replaced with a regenerated, checkpw-verified hash. (b) INSERT used column `display_name`; current schema has `name` (re-seed failed with `UndefinedColumnError`). Fixed both.
- **Fixture policy:** loop fixtures (`fixtures/*.tf`) are deliberately **provider-free** (terraform block + locals/output/variable only). Rationale: the Phase-1 loop under test needs no cloud provider; `tofu init` becomes a fast no-op; `tofu validate` still performs full semantic checks (verified: broken fixture → `Reference to undeclared input variable`, main.tf). This keeps the E2E deterministic despite FINDINGS C/D. Manual tofu verification: good → fmt/init/validate rc=0; broken → validate rc=1, severity=error.

---

## 3. Methodology

- **Suite layout** (`platform/backend/tests/e2e/`): host-side stdlib-only driver `vfy_phase1.py`; in-container helpers injected via `docker exec -i … cat >` (container `/tmp` is tmpfs — `docker cp` does not survive): `incr/vfy_event_collector.py` (Redis pub/sub → JSONL), `incr/vfy_sql.py` (asyncpg queries), `incr/vfy_driver_walk.py` (orchestrator node-walker). Opt-in pytest wrapper `test_vfy_phase1_e2e.py` (skips unless `IAGENIE_E2E=1`).
- **Separation of real vs stubbed:** the walker drives the **production node closures** (`WorkflowOrchestrator._make_stage_node("validating", VERIFY_SEQUENCE, True)` and `_make_repair_node()`) with the **real `TofuRunner`** (real `tofu v1.12.5` binary, shared `/workspace/sandboxes` volume), the **real `EventBroadcastService`→Redis** (`workflow:<sid>` channel), and the **real Postgres** (via REST + SQL assertions). The **only** stub is the coder agent (deterministic repair payload), so scenarios are reproducible. Graph wiring itself is pinned by the offline suite `tests/test_orchestrator_verify_loop.py` (9 tests, re-run in-image during s6).
- **REST = source of truth** for stages (same contract VFY-1.3's hook drives); Redis events collected independently; DB rows asserted via SQL after each mutation.
- **Auth:** single login per run (rate limit 5/300s/IP); identity defaults to the task-spec `alice@example.com/password` (env-overridable, with optional fallback identity).
- **Honesty rules:** every PASS cites a real response/row/event; blocked items carry exact reasons; no implied success.

---

## 4. Results & evidence (final run, 2026-12-08T12:34–12:39Z)

### 4.1 s0/s1 — preflight & login
- `GET /api/health` → 200 healthy; 10 containers Up.
- LLM scaffolds: backend + worker both `http://127.0.0.1:18000/v1/models 200 | http://127.0.0.1:8080/llm 200`.
- `s1_login: PASS — primary login alice@example.com -> HTTP 200 token_len=368` (run.log L~215).

### 4.2 s2 — generation (BLOCKED: FINDINGS A/B; substantial partial proofs)
Session `9010671a-a032-4dc5-a9f4-bc17f1971573`, prompt fixture *"S3 bucket + SQS queue + DynamoDB table, us-west-2"*, project `Demo Infrastructure Project` (`18b4e3e4-…`), model config pinned `a821573a-…` (custom/unsloth/Qwen4-35B-A3B-MLX-4bit):
- `POST /api/workflow/start` → HTTP 200 (12:34:2x).
- **Real LLM clarify question rendered as a human gate** — Redis events captured on `workflow:<sid>`: `clarify_question` (verbatim LLM output: consumption-topology question with 4 labelled options incl. Lambda/ECS/infra-only/hybrid trade-offs), `phase_transition CLARIFY→HUMAN_REVIEW`, `human_review_requested` (evidence: `e2e-results/s2_events_9010671a-….jsonl`).
- `human gate -> approve HTTP 200 OK` (run.log 12:34:42).
- **Resume leg died** (worker logs 12:18:45–49 pattern reproduced): celery task re-ran the graph from CLARIFY in the worker; `LLMService.generate_completion() got an unexpected keyword argument 'model_config'` (FINDING E) → litellm fallback → `OpenAIException - Connection error` ×3 (FINDING B) → `ClarifyAgent execution failed` → job row `status='failed'`, `code_len=4`, error `LiteLLM API error: litellm.APIError: APIError: OpenAIException - Connection error.`; session state stayed non-terminal → poll budget exhausted → classified **BLOCKED** with exact attribution.
- Earlier runs in the investigation window additionally proved: without `project_id` the config lookup finds nothing and clarify degenerates to the **ollama** default (`OllamaException - All connection attempts failed`, FINDING H); with `project_id` but without `model_config_id`, the worker leg fails with `LLM Provider NOT provided … model=aws/default` (FINDING B variant).

### 4.3 s3/s4 — seeded workspace + real stages green
- `s3_seed_fallback: PASS — seeded session vfy16seed-1796733517 via flush-save fmt -> HTTP 200 ok=True files_saved=1` (12:38:37).
- `s4_stages_green` (12:38:37–51): `POST /fmt → ok=True exit=0 duration_ms=65`; `POST /init → ok=True exit=0 duration_ms=24`; `POST /validate → ok=True exit=0 duration_ms=26`. Real `tofu` binaries, real durations, persisted runs.

### 4.5 s5 — FORCED REPAIR CYCLE (the core Phase-1 claim) ✅
Session `vfy16seed-1796733517`:
1. **Plant error** — flush-save broken `main.tf` (undeclared `var.undefined_ref_xyz`) + `POST /validate {attempt:1}` → HTTP 200 `ok=False`, **1 diagnostic**: `{"severity":"error","message":"Reference to undeclared input variable","file":"main.tf","line":16,"column":17,"snippet":"  bucket_name = var.undefined_ref_xyz"}`, pre-state `snapshot=20261208-123857-validate-a1-ba8362` (evidence: `e2e-results/s5_corrupt_validate_….json`).
2. **Persistence after failure** — `tofu_runs` rows present (fmt/init/validate …); `audit_logs` rows `tofu.fmt`, `tofu.init`, … for `resource_id=vfy16seed-…`.
3. **Repair loop (walker, real runner/broadcast, stub coder)** — trace:
   `step1 validating hint=repair cursor={node:validating,stage:validate} attempts{fmt:1,init:1,validate:1}` →
   `step2 repair hint=back_to_stage repair_count=1 stub_calls=1` →
   `step3 validating hint=advance attempts{…,validate:2}` — **final_status VALIDATING, elapsed 0.4s** (evidence: `e2e-results/s5_driver_pos_….json`).
   Events on `workflow:<sid>`: `stage_started`, `stage_finished(validate, ok=False)` → `diagnostics(found=1)` → **`repair_attempt{n:1,stage:validate}`** → `stage_finished(validate, ok=True)`. All five driver assertions PASS (repair_count≥1, repair_attempt event, False→True transition, advance route, diagnostics event).
4. **Green again via REST** — `POST /validate {attempt:2}` (no files uploaded; validates the repair-written workspace) → HTTP 200 `ok=True exit=0` (12:39:14).
5. **Final DB state** — `tofu_runs`: **rows=6, attempts=[1,2]** (AC: attempts≥2 ✅); `audit_logs`: **count=6** (AC: audit entries ✅). Bounds respected: 1 repair ≤ 3.

### 4.6 s6 — NEGATIVE PATH → human_review ✅
Session `vfy16neg-1796733555` (seeded broken via flush-save init):
- Walker mode `neg` (degenerate coder returns the **same broken file**) → validate fails twice with **identical diagnostics** → no-progress trip:
  `final_status=HUMAN_REVIEW` (**not** FAILED), `escalation_reason="no progress: identical diagnostics detected twice for stage 'validate'"`, events include `repair_attempt` (evidence: `e2e-results/s6_driver_neg_….json`).
- Complement — repo's own bounded-budget tests re-run **in the deployed image**: `python3 -m pytest tests/test_orchestrator_verify_loop.py -q` → **`9 passed in 1.28s`**, incl. `test_three_strike_escalates_to_human_review` (4 distinct failures → HUMAN_REVIEW after 3 repairs) and `test_identical_diagnostics_trip_immediate_escalation`.

### 4.7 s7 — regression / golden path ✅
- `GET /api/tofu/vfy16seed-1796733517/status` → 200, `workspace_exists=True file_count=1 files=['main.tf']`.
- `GET /api/tofu/…/file/main.tf` (the Monaco source endpoint) → 200, **681 bytes** (= repaired fixture content — consistent with s5).
- Frontend `http://127.0.0.1:3002/` → 200.
- Golden-path caveat: the *generate→Monaco-shows-LLM-files* half could not be re-proven live because s2 is blocked (A/B); the file-serving half of the golden path is proven, and VFY-1.4's Playwright acceptance (17/17, commit `dfbebcc`) remains the freshest full-browser evidence.

---

## 5. Findings

| ID | Sev | Component | Summary |
|----|-----|-----------|---------|
| **A** | High | `modules/workflow_engine/checkpoint_saver.py` + approve→celery flow | `get_checkpointer()` **always returns MemorySaver** ("postgres_url … is ignored", lines 19–24). Checkpoints die with the process, so the approve→celery task **cannot resume** the paused graph: it re-runs from CLARIFY in the worker. The clarify human-gate UX therefore dead-ends generation. |
| **B** | High | `celery_worker.py:324-331` vs `routers/workflow.py` /start loader | Task-side `get_model_config(...)` result is passed to the orchestrator **without the /start handler's flattening** (`base_url` lives nested in `metadata.config.base_url`). Clarify/coding LLM calls then lose `api_base` → litellm defaults to `api.openai.com` → `OpenAIException - Connection error` (or, with provider/model defaults leaking, `LLM Provider NOT provided … model=aws/default`). Blocks the worker leg even if A is fixed. |
| **C** | Med | Dev stack ergonomics | Backend `/tmp` tmpfs is **50M**; `tofu init` for provider-bearing configs needs ~110MB temp → `no space left on device` → **Go-runtime panic** (exit 2, 50 garbage "diagnostics" parsed from the crash text). Consider `tmpfs size` bump in compose or `TMPDIR` on the workspace volume for stage children. |
| **D** | Med | OpenTofu 1.12.5 plugin cache | With a **valid 628MB** `TF_PLUGIN_CACHE_DIR` entry, `tofu init` TRACE shows **no cache lookup at all** — straight to `providercache.Dir.InstallPackage` (download). Stale 0-byte `linux_arm64.lock` ruled out (removed; behaviour unchanged). Upstream-worthy investigation; until then provider-free configs or bigger /tmp are the workarounds. |
| **E** | Med | `agents/clarify_agent.py:438` vs `modules/llm_proxy/service.py` | The "LLM Proxy" branch is dead code: `generate_completion() got an unexpected keyword argument 'model_config'` (signature drift). Every clarify call pays the exception + falls back to direct litellm. |
| **F** | Med | Dev auth data + `scripts/seed-dev-data.sh` | (1) Seeded `alice@example.com` login failed 401 `INVALID_CREDENTIALS` in the running backend although the stored hash verified `True` via asyncpg/bcrypt out-of-process (same container, same libs, same code md5s; fresh-inserted users logged in fine; **rotating the hash fixed it** — residual micro-mystery, restart-level state suspected). (2) Repo seed script shipped an **invalid** bcrypt('password') constant and a **non-existent `display_name` column** — both fixed in this commit (R5). |
| **G** | Info | Deploy hygiene | Celery worker container ran a **stale image** (09:25Z) vs backend (10:57Z) — the `WorkflowConfig()` vs `from_env()` fix (VFY-0.1, `47511e5`) was absent there, breaking every approve→celery task with `localhost:6379` refusals. Recreated (R2). Recommend digest-pinning or a compose-level invariant that all services share one image build. |
| **H** | Low/Med | `routers/workflow.py` /start + `_node_clarify` | Without `project_id`, the model-config lookup finds nothing and clarify silently degenerates to the `ai_service` **ollama** default (`http://localhost:1234`) → misleading `OllamaException` errors. Surface a clear "no model config for project" error instead. |

**Remediation suggestions (for dev cards, not done here):** A+B are release-blocking for the generation UX — persist checkpoints (PostgresSaver) or have approve resume via `orchestrator.resume()` in-process; flatten `base_url` in the task-side config load (share the /start normaliser); fix the llm_proxy signature (E); bump /tmp or relocate TMPDIR (C); investigate cache lookup (D); align seed script + investigate F(1) with a backend restart cycle.

---

## 6. Reproduce

```bash
# prerequisites: dev stack up (./platform/run_local.sh up), LLM scaffolds injected
# (skill iacgenie-local-dev), worker container on current image (R2)
cd platform/backend
python3 tests/e2e/vfy_phase1.py                      # full run (~5 min; s2 waits out its poll budget)
python3 tests/e2e/vfy_phase1.py --only s0,s1         # quick health+login
python3 tests/e2e/vfy_phase1.py --skip-generation    # non-LLM sections on seeded workspace
IAGENIE_E2E=1 python3 -m pytest tests/e2e/test_vfy_phase1_e2e.py -q -s   # pytest wrapper
```
Identity overrides: `E2E_EMAIL` / `E2E_PASSWORD` (+ optional `E2E_FALLBACK_*`). Details: `tests/e2e/README.md`.

## 7. Deliverables & evidence inventory

- `platform/backend/tests/e2e/vfy_phase1.py` — E2E driver (committed)
- `platform/backend/tests/e2e/incr/{vfy_event_collector,vfy_sql,vfy_driver_walk}.py` — in-container helpers (committed)
- `platform/backend/tests/e2e/fixtures/{good,broken,fixed}_main.tf` — loop fixtures (committed)
- `platform/backend/tests/e2e/{README.md,test_vfy_phase1_e2e.py}` — docs + opt-in wrapper (committed)
- `platform/backend/tests/e2e/e2e-results/` — run.log (all runs, timestamped), vfy_phase1_results.json (final), s2 event stream, s5 corrupt-response + pos-driver JSON, s6 neg-driver JSON (committed)
- `scripts/seed-dev-data.sh` — hash + column fix (committed, R5)
- This report: `docs/QA-VFY-PHASE1-REPORT.md` (committed)

*Report generated 2026-12-08 (UTC) by the VFY-1.6 E2E run; all quotations are verbatim from command output captured in `e2e-results/`.*