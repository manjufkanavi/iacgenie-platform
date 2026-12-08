# QA Report — GT-4: Integrated Tofu Flow E2E (no manual meta seeding)

**Task:** t_231780bf · GT-4 QA: E2E verify integrated tofu flow end-to-end (no meta seeding)
**Executor:** iacgenie-qa (Hermes kanban worker)
**Run window:** 2026-12-08 17:57–18:10 UTC (23:27–23:40 IST), dev stack on Mac Studio
**Baselines tested:** `main` @ `a02e35a61d24fca39ba472bd28023e1f29dc3927` — includes all three precondition commits:
GT-1 spec `3afbf2bc61e254a0db205e9c72604c9d707329b5` · GT-2 backend `95826e4f820cf854aae8edfa9e3fe826dd9aec1e` · GT-3 frontend `9bf489d5d8b42bdde2fda4bf4a34832b5bd21d2a`
**Stack:** backend `127.0.0.1:3003` (image built from GT-2-containing tree, container recreated 17:38Z per orchestrator briefing), frontend `127.0.0.1:3002` (container serving host-swapped GT-3 dist, 23:31 IST build), celery worker, tofu-runner sidecar, postgres, redis, minio, keycloak, gitea, pgbouncer, openbao — **11/11 containers healthy at run end**.
**LLM relay:** `~/.hermes/cache/scratch/splash_relay.py` RUNNING (host PID 14937, started 23:11:23 IST; host `:18000` → `127.0.0.1:8000` with Host rewrite). Reachability probed from inside both app containers: `http://host.docker.internal:18000/v1/models` → **200** (backend AND worker).
**Driver:** `platform/backend/tests/e2e/gt4_integrated_flow.py` (committed with this report; stdlib-only, host-side; subcommands login/resolve/wfstart/wfpoll/wfpost/seed/plan/gate409/approve/apply/relock/bob403/evidence) + companion probes `gt4_ev_fix.py`, `gt4_plan404.py`, `gt4_unseal.sh` (workspace). Machine-readable evidence committed under `platform/backend/tests/e2e/gt4-results/` (29 files + suite logs, inventoried in Appendix B).
**Operator adjustment applied (briefing 2026-12-09 00:10 IST):** ONE real workflow start attempted for the record; on the expected CODING stall the happy-path stage proof pivots to a seeded workspace (legitimate here because the GT-2 defect was specifically about *generated* sessions lacking ownership meta — and the real generated session's auto-meta + 200-authz is proven separately in §5.1).

---

## 1. Executive summary

**Verdict: PASS (conditional).** GT-2 and GT-3 are fully verified against the live stack. The GT-1 single-surface contract is verified at API-contract, code-anchor, unit-suite and real-browser level. The full *prompted→applied* generation leg cannot complete on this stack because of a **pre-existing, separately-filed product defect** (GEN-BUG `t_6ac180d0`, CODING-leg LLM failure) which this run **independently reproduced and refined** (§5.2, Finding F-1). No GT-1/GT-2/GT-3 regression was found; seven findings (F-1…F-7) are recorded below, none fixed in code per task rules.

| # | Check | Result |
|---|-------|--------|
| 1a | Login (alice@example.com) → working bearer | ✅ PASS (HTTP 200, token 368 chars) |
| 1b | POST /api/workflow/start (tiny null_resource prompt), real, no seeding | ✅ PASS (HTTP 200, session `f8f48d35-b5eb-4737-87ab-a43d03606c74`) |
| 1c | **GT-2:** ownership meta auto-written at start; GET /api/tofu/\<sid\>/status → 200 for alice (was 403 pre-GT-2); anon → 401 | ✅ PASS (§5.1 — meta `created_from_workflow:true`, no manual seeding anywhere in 1b–1c) |
| 1d | Poll real generation until completed | 🔴 **FINDING F-1** — job failed in worker after 7.1 s ("All connection attempts failed", DLQ 0 retries); session state frozen at CODING 7.5+ min; 0 files. Reproduces GEN-BUG `t_6ac180d0`; pivoted per operator briefing |
| 1e | Stage chain fmt→init→validate→plan all `ok=true` (seeded pivot session) | ✅ PASS (§5.3; real OpenTofu v1.12.5, null provider 3.3.2 from cache) |
| 1f | GET /plan `resource_summary` matches prompt | ✅ PASS (`add:1, total:1` ↔ "exactly one null_resource") |
| 1g | POST /plan/approve → `approved=true` bound to plan sha256 | ✅ PASS (binding sha `3fbcfde7…e286`, approved_by = alice uid) |
| 1h | POST /apply succeeds after approval | ✅ PASS (HTTP 200 `ok=true exit=0`; real null_resource provisioning in sandbox stdout) |
| 1i | Audit rows + MinIO artifacts for the session | ✅ PASS (7 audit rows, 5 tofu_runs, 2 tofu_artifacts, 2 MinIO objects; artifact sha == approved plan sha) |
| 2a | bob@example.com stage APIs on alice's session → 403 | ✅ PASS (validate/status/approve all 403 "Not authorized for this tofu session") |
| 2b | apply WITHOUT approve → 409 | ✅ PASS (+ bonus: revoke → apply re-locks with 409 instantly) |
| 2c | GET /tofu-workbench in real browser → /generator | ✅ PASS (Playwright; `replace` semantics confirmed — Back does not resurrect the dead URL) |
| 3a | Backend suite green in container | ✅ PASS (203 passed, 1 skipped, exit 0, 11.3 s) |
| 3b | Frontend vitest + build green | ✅ PASS (10 files / 88 tests passed; `vite build` ✓ 25.24 s, exit 0) |
| 3c | ./platform/run_local.sh verify all healthy | ✅ PASS ("All services are healthy/local-reachable") — after env remediation E-1 (openbao unseal) |
| 3d | Sidecar container healthy | ✅ PASS (iacgenie_tofu_runner running/healthy; 11/11 containers healthy at run end) |
| 4 | GT-1 spec cross-check (walkthrough §5.9) | ✅ PASS with 3 documentation-level findings (F-4 test gap, F-5/F-6 spec-letter drifts); substance upheld |

---

## 2. Environment & remediations applied during the run

Dev-stack operations only; **no product code was modified** (task rule: file discrepancies as findings).

- **E-1 — OpenBao unsealed** (17:56Z): container was `unhealthy` with FailingStreak 392 (≈ its whole 3 h uptime — sealed since birth, i.e. it was started outside `run_local.sh up`, whose `ensure_openbao_init` unseals with the persisted dev key at `~/.iacgenie/dev/data/openbao-init/unseal.key`). Unsealed via the documented procedure → `sealed:false`; healthcheck green afterwards; `run_local.sh verify` fully green. Recorded as Finding F-7 (durability suggestion).
- **E-2 — LLM relay confirmed, not restarted**: `splash_relay.py` was already running (PID 14937); `/v1/models` → 200 on host `:18000` and from inside both app containers via `host.docker.internal:18000`.
- **E-3 — Frontend judgment basis**: per the orchestrator briefing, the **container** was judged (it serves the host-swapped GT-3 dist — bundle `assets/index-DHTHOfJx.js` contains the retired-route table string `tofu-workbench`); the pre-GT-3 **image** dist is recorded as observation F-3, not a GT-3 failure.
- **E-4 — Browser session injection**: the served dist's UI login is broken by a build-time env leak (Finding F-2, §5.7); for the redirect check the QA harness minted a real token via the proven same-origin `POST /api/auth/token` endpoint and injected it into the app's persisted auth store — the redirect under test is pure client-side routing, unaffected by the API-base defect.

---

## 3. Methodology

- **Two-track happy path** per the operator adjustment: track A exercises the REAL generated-session path (start → GT-2 meta → authz → poll → classify); track B (pivot) proves the stage/plan/approve/apply chain on a seeded workspace whose meta was written manually — explicitly labelled in the driver output (`seeded_from_job: gt4-qa-pivot`) and legitimate only because track A already proved GT-2's auto-write on a real workflow session.
- **REST = source of truth**; DB rows asserted via in-container asyncpg helper (`vfy_sql.py` reused from VFY-1.6); MinIO asserted via in-container minio client against `minio:9000`.
- **Rate-limit courtesy**: 6.5 s margins between stage POSTs (limiter 10/60 s); 3 logins total (limit 5/300 s).
- **Real browser**: Playwright-driven session; sign-in form attempted first (captured the F-2 defect via fetch instrumentation), then session injection for the routing checks.
- **Honesty rules**: every PASS cites a real response/row/log line; the generation leg is reported as a FINDING with exact attribution, not glossed over; the Splash metrics delta is reported with its ambient-traffic caveat rather than claimed as clean signal.

---

## 4. Identities & sessions used

| Role | Identity | UID | Sessions |
|------|----------|-----|----------|
| Owner | alice@example.com | `d9a3f8e1-1111-4444-8888-000000000001` | `f8f48d35-…` (real workflow start), `gt4seed-1796752747` (pivot) |
| Stranger | bob@example.com | `d9a3f8e1-2222-4444-8888-000000000002` | — (negative probes only) |

Project `Demo Infrastructure Project` `18b4e3e4-8086-448c-9671-db4083902dec`; model config `a821573a-4040-4c4a-b911-229ee08c8e94` (custom / `unsloth/Qwen4-35B-A3B-MLX-4bit`, base_url `http://host.docker.internal:18000/v1`).

---

## 5. Results & evidence

### 5.1 GT-2 on a REAL workflow-started session — no manual seeding anywhere ✅

Sequence (timestamps UTC, 2026-12-08):

1. `17:58:48` `POST /api/workflow/start` (alice; tiny null_resource prompt; project + model_config pinned) → **HTTP 200**, `data.id = f8f48d35-b5eb-4737-87ab-a43d03606c74`. Evidence: `wf_start_response.json`.
2. `17:58:5x` **Ownership meta auto-present** — `docker exec cat /workspace/sandboxes/f8f48d35-…/.iacgenie-tofu.json` →
   ```json
   {"user_id": "d9a3f8e1-1111-4444-8888-000000000001", "email": "alice@example.com",
    "project_id": "18b4e3e4-8086-448c-9671-db4083902dec",
    "created_from_workflow": true, "created_at": "2026-12-08T17:58:48.868009+00:00"}
   ```
   Written by the GT-2 start-path (`routers/workflow.py` → `write_session_owner_meta`), **not** by any seeding step in this run. Evidence: `wf_gt2_meta.json`.
3. `GET /api/tofu/f8f48d35-…/status` **as alice → HTTP 200** (`workspace_exists:true`). Pre-GT-2 this exact call 403'd (the defect GT-2 fixes: `_authorize_session` fell through to `check_edit_permissions(sid)` treating the session id as a project id). Evidence: `wf_gt2_status_alice.json`.
4. Same call **anonymous → HTTP 401** (`INVALID_TOKEN` family) — auth still enforced. Evidence: `wf_gt2_status_anon.json`.
5. Additional authz proof much later (§5.9, §4-row): `GET /api/tofu/f8f48d35-…/plan` as alice → **404** (*"No plan recorded for this session; run POST …/plan first"*) — authorization PASSED on the generated session (404-benign semantics per GT-1 §4/§7-backend); pre-GT-2 this would have been another 403. Evidence: `sd_plan_404_semantics.json`.

**GT-2 verdict: PASS** — generated sessions are auto-owned and authorizable with zero manual meta seeding. (File-count nuance: on this stalled session `status` correctly reports `file_count:0` — no files exist because generation never produced any, F-1; the "200 WITH files" variant is proven on the pivot session: `file_count:1, files:['main.tf']`, `sd_status.json`.)

### 5.2 Real generation attempt — FINDING F-1 (reproduces + refines GEN-BUG t_6ac180d0) 🔴

Timeline for session `f8f48d35-…`:

| Time (UTC) | Event | Source |
|------------|-------|--------|
| 17:58:48 | start → 200, meta written | REST + fs |
| 17:59:05 | CLARIFY → **HUMAN_REVIEW**; `clarify_question` broadcast attempted (formatter mangling visible — GEN-BUG item #3) | backend log |
| 17:59:05 | `POST …/human-review/approve` → **200** *"Session approved — resuming workflow"*, status → CODING | `wf_human_gate_approve.json` |
| 17:59:12 | worker: `update_generation_job keys=['model_config_id']` → **`ERROR Code generation failed: All connection attempts failed`** → job row `status='failed'` persisted → **`pushed to DLQ after 0 retries`**; celery task done in 7.10 s | worker log |
| 17:59:05 → 18:06:42 | **session state frozen at `CODING`** (7.5+ min of 10 s-interval polls, zero transitions), sandbox holds ONLY `.iacgenie-tofu.json` — **0 generated files** | `gt4_wfpoll.log`, fs listings |

Attribution analysis:

- **Network path ruled out at TCP level**: relay probe `host.docker.internal:18000/v1/models` → **200 from BOTH** `iacgenie_backend` and `iacgenie_celery_worker` at repro time. The failure originates in the worker's LLM client path, consistent with GEN-BUG item #2 (dead proxy path: `generate_completion(model_config=…)` TypeError → silent litellm fallback) and the VFY-1.6 FINDING-B lineage (task-side config losing `base_url` → litellm ollama-default → "All connection attempts failed").
- **Refinement over the GEN-BUG card** (posted as a comment on t_6ac180d0): the CODING-leg failure is not always a silent hang — it can surface as a **fast job failure (7.1 s) + DLQ**, while the **session state machine stays at CODING indefinitely** (job-failed is not propagated to session state). From the UI this presents as endless "generating" — a state-desync defect worth folding into the GEN-BUG fix.
- **Splash metrics delta inconclusive by construction**: +59 requests / +51 205 decode tokens across the window, but the QA agent itself runs on the same Splash server (ambient traffic); the GEN-BUG card's controlled zero-delta observation remains the cleaner signal. Reported honestly rather than claimed.

Per the operator briefing this is recorded as a FINDING citing GEN-BUG — **not** a GT regression: the stall lives in the coding-node/LLM-proxy leg that GT-1/2/3 do not touch, and every GT-controlled surface behaved correctly around it (gate, approve, resume trigger, meta, authz).

### 5.3 Seeded-pivot stage chain — real stages, real counts ✅

Pivot session `gt4seed-1796752747`; meta written manually (`seeded_from_job: gt4-qa-pivot` — disclosed, pivot-only); fixture `main.tf` declares exactly one `null_resource.gt4_probe` with a triggers map + local-exec (provider `hashicorp/null ~> 3.2`, resolved offline from the sidecar's `TF_PLUGIN_CACHE_DIR` cache, null 3.3.2).

| Stage | HTTP | ok | exit | duration | note |
|-------|------|----|------|----------|------|
| fmt (flush-save files=1) | 200 | true | 0 | 482 ms | `files_saved:1` |
| init | 200 | true | 0 | 6 427 ms | null provider linked from cache |
| validate | 200 | true | 0 | 1 335 ms | |
| plan | 200 | true | 0 | 5 819 ms | plan pipeline hooked |

`GET /plan` → `resource_summary = {"add": 1, "change": 0, "destroy": 0, "no_op": 0, "read": 0, "total": 1}` — **matches the prompt** ("exactly one null_resource"); `plan_sha256 = 3fbcfde764d95828bc38374cf78425e578a9645259ac0063b265d855a006e286`; `approved:false` initially. Evidence: `sd_fmt_response.json`, `sd_init_response.json`, `sd_validate_response.json`, `sd_plan_run.json`, `sd_plan_get.json`, `sd_status.json`.

### 5.4 Human-gate lifecycle: 409 → approve (sha-bound) → apply → revoke → re-lock ✅

1. `POST /apply` **without** approval → **HTTP 409**, verbatim citable detail: *"Plan approval required before apply. Review the plan (GET /api/tofu/gt4seed-1796752747/plan) then approve it (POST /api/tofu/gt4seed-1796752747/plan/approve)."* (`sd_apply_before_approve.json`) — satisfies GT-1 §7-backend "409 detail strings citable".
2. `POST /plan/approve` → 200 `approved:true`, `plan_sha256:3fbcfde7…e286` (**== the plan sha from §5.3**), approval record `{id: 2e145145-…, approved_by: d9a3f8e1-…0001 (alice), plan_run_id: f7dde6ce-…}`; `GET /plan` re-read confirms `approved:true` with the same binding. (`sd_approve.json`, `sd_plan_after_approve.json`)
3. `POST /apply` after approval → **HTTP 200 `ok:true exit:0`** (1 463 ms). Sandbox stdout shows real provisioning: `null_resource.gt4_probe: Creating... Provisioning with 'local-exec'... Executing: ["/bin/sh" "-c" "echo gt4 null_resource provisioned"]`. (`sd_apply.json`)
   *Observation:* `simulated` is absent/null — today's apply executes the real binary in the disposable sandbox, exactly as GT-1 §3 anticipates ("the badge copy must not claim simulation until VFY-3 lands"); the SIMULATED badge slots correctly remain unfilled.
4. **Bonus regression (GT-1 §7 "revoke re-locks instantly")**: `POST /plan/revoke` → 200 `approved:false revoked:true`; `POST /apply` → **409 again** with the same citable reason. (`sd_revoke.json`, `sd_plan_after_revoke.json`, `sd_apply_after_revoke.json`)

### 5.5 Persistence: audit rows + MinIO artifacts ✅

For session `gt4seed-1796752747`:

- **audit_logs — 7 rows**: `tofu.fmt`, `tofu.init`, `tofu.validate`, `tofu.plan`, `tofu.plan_approve`, `tofu.apply`, `tofu.plan_revoke`, each carrying stage/attempt/exit_code/ok/duration/details (`ev_audit.json`).
- **tofu_runs — 5 rows**, all `status=success exit_code=0` with real durations (`ev_runs.json`).
- **tofu_artifacts — 2 rows** (joined via `run_id`; the table has no session_id column — first-pass query flaw corrected, see Appendix C):
  - `kind=plan` → `artifacts/sessions/gt4seed-1796752747/iter_1/plan-20261208-175945-c26c61.json`, **sha256 `3fbcfde7…e286` — byte-identical binding to the approved plan sha**, 2 208 B
  - `kind=tfplan` → `…/tfplan-20261208-175945-ffb9a9.bin`, sha `36fb98df…6684`, 2 934 B (`ev_artifacts.json`)
- **MinIO — objects physically present**: bucket `artifacts`, keys `sessions/gt4seed-1796752747/iter_1/plan-20261208-175945-c26c61.json` (2 208 B) and `…/tfplan-20261208-175945-ffb9a9.bin` (2 934 B); 14 objects total in bucket across sessions (`ev_minio.json`).

### 5.6 Negative paths ✅

| Probe | Expected | Observed | Evidence |
|-------|----------|----------|----------|
| bob `POST /api/tofu/gt4seed-…/validate` | 403 | **403** `"Not authorized for this tofu session"` | `ng_bob_validate.json` |
| bob `GET /api/tofu/gt4seed-…/status` | 403 | **403** | `ng_bob_status.json` |
| bob `POST /api/tofu/gt4seed-…/plan/approve` | 403 | **403** | `ng_bob_approve.json` |
| alice `POST …/apply` w/o approve | 409 | **409** (+ citable detail) | §5.4.1 |
| alice `POST …/apply` after revoke | 409 | **409** | §5.4.4 |
| anonymous `GET /api/tofu/<sid>/status` | 401 | **401** | `wf_gt2_status_anon.json` |

Cross-user isolation holds on the meta-file grant path: bob's differing uid neither matches the meta owner nor inherits project edit rights on the session-as-project fallback.

### 5.7 Real-browser checks (GT-3) ✅ + deployment finding F-2

- **Sign-in form (served dist) is BROKEN** — instrumentation captured the exact fault: the bundle posts to **`http://localhost:8010/api/auth/token` → `TypeError: Failed to fetch`** (8010 is the backend's *internal* compose-network port; unreachable from a browser). Root cause: the host-swapped dist was built with `VITE_API_BASE_URL=http://localhost:8010` baked in from `platform/frontend/.env` (dated Dec 5), overriding `apiBase.ts`'s same-origin default. The same bundle DOES contain the GT-3 retired-route table (`tofu-workbench` string present in `assets/index-DHTHOfJx.js`) → **not a GT-3 regression**; recorded as Finding **F-2** with remediation.
- **Redirect check (with injected valid session, E-4)**: `GET http://127.0.0.1:3002/tofu-workbench` → final URL **`http://127.0.0.1:3002/generator`** ✅. `history.back()` → `/signin`, **not** `/tofu-workbench` — the dead URL was swapped OUT of the history stack, honouring the `<Navigate … replace />` contract (GT-1 §5). Screenshot captured.
- **Unauthenticated visit** to `/tofu-workbench` → `/signin` (guard fires before the retired-route redirect; expected layering).
- **Code-level single-surface proof (GT-1 §1/§5/§7-UI)**: `TofuWorkflowStatusBar`/`useTofuStages` are imported only by `ui/MonacoWorkspacePanel.tsx`, `ui/TofuWorkflowStatusBar.tsx`, `hooks/useTofuStages.ts`, `GeneratorUI.tsx` (+ the two tofu services); `pages/TofuWorkbenchPage.tsx` is DELETED; no `/tofu-workbench` route exists in `App.tsx` (only the `RETIRED_ROUTE_REDIRECTS` table entry `{from:'/tofu-workbench', to:'/generator'}` in `routes/RetiredRouteRedirects.tsx`, mounted as `{RetiredRouteRedirects()}`). GT-3's own unit suite `tests/RetiredRouteRedirects.test.tsx` ran green in §5.8.

### 5.8 Regression suites ✅

| Suite | Command | Result |
|-------|---------|--------|
| Backend (in-container) | `docker exec iacgenie_backend python3 -m pytest /app/tests -q` | **203 passed, 1 skipped** in 11.30 s, exit 0 (`gt4_pytest_backend.log`) |
| Frontend units | `npx vitest run --coverage` (host, main @ a02e35a) | **10 files / 88 tests passed**, exit 0 (`gt4_vitest.log`) — includes `useTofuStages.test.tsx`, `useTofuStages.vfy14.test.tsx`, `MonacoWorkspacePanel.tofuFlow.test.tsx` (403/404/409 cue scenarios 1–4), `TofuPlanOutput.test.tsx`, `ProblemsPane.test.tsx`, `RepairDiffModal.test.tsx`, `RetiredRouteRedirects.test.tsx`, `GeneratorUI.sessionBinding.test.tsx`, `diagnosticsMarkers.test.ts`, `repairDiffUtils.test.ts` |
| Frontend build | `npm run build` | ✓ built in 25.24 s, exit 0 (`gt4_build.log`) |
| Stack verify | `./platform/run_local.sh verify` | "All services are healthy/local-reachable" (post E-1) |
| Container health | `docker ps` | **11/11 healthy** incl. `iacgenie_tofu_runner` sidecar (running/healthy) and openbao (post-unseal) |

### 5.9 GT-1 spec cross-check (walkthrough: spec section → observed behavior)

| Spec § | Mandate | Observed | Verdict |
|--------|---------|----------|---------|
| §1 | One surface owns fmt/init/validate/plan/apply; no secondary workbench | Stage-control modules imported only within the Generator surface (§5.7 code proof); workbench page deleted; no competing route | ✅ PASS |
| §2 | State machine: generation level + stage level; precedence; invariants | Live: CLARIFY→HUMAN_REVIEW→approve→CODING observed on real session (then frozen by F-1, external to GT). Anchors: `REPAIR_MAX_ATTEMPTS_PER_STAGE=3` (useTofuStages.ts:126), `invalidateDownstream` (:515), `planAutoOpenedRef` once-per-session (MonacoWorkspacePanel.tsx:313,368-369) | ⚠️ PARTIAL — full walk blocked solely by F-1; all anchors verified; downstream-invalidation has NO test (F-4) |
| §3 | Control inventory: chips, runAll/Re-run, drawer (max-h-[42vh]), approve/revoke + confirm copy, Fix-with-AI, repair chip, SIMULATED slots | Copy anchors verbatim: "Plan approved — Apply unlocked." (:457), Approved/"Awaiting approval" pills (:1165; TofuPlanOutput:388), confirm "…binds to the plan's current sha256." (:1235), drawer `max-h-[42vh]` (:1194). **Fix-with-AI stage-naming gap CLOSED**: `onFixWithAi` pre-fills `Fix the OpenTofu ${label} error in …` (GeneratorUI.tsx:918-922). SIMULATED slots correctly dormant (apply ran real-in-sandbox, `simulated` null — §5.4.3) | ✅ PASS |
| §4 | Every non-2xx → chip errorLog + log entry + server-phrased message; no silent failures | Live: 401 anon, 403 bob ×3, 404-plan benign w/ endpoint quote, 409 gate citable ×2. Gate-reason strings verbatim in `computeEligibility` (:245 "No workspace session connected", :249 "Sign in required", :264 "Run Plan to produce a reviewable plan", :268 "Approve the plan before applying"); `describeTransportError` (:352) | ✅ PASS |
| §5 | Retire /tofu-workbench: redirect w/ replace, delete page, ban "workbench" copy | Redirect table + `Navigate replace` + page deleted + browser-verified (§5.7). Mechanics drift: spec prescribed inline App.tsx rows; GT-3 lifted them into `routes/RetiredRouteRedirects.tsx` (data + unit test) — contract-equivalent, arguably better (F-5) | ✅ PASS (letter drift F-5) |
| §6 | Out of scope: dashboard, VFY-3 internals, destroy UX, real-cloud apply | Not exercised (correctly) | ➖ N/A |
| §7-UI | 5 acceptance boxes | no-other-route ✅ · Fix-with-AI stage name ✅ · drawer auto-open ≤1/session ✅ (anchor) · shared SIMULATED component N/A until VFY-3 · gate reasons verbatim ✅ (anchor) | ✅ PASS |
| §7-backend | 409 citable · 404-plan benign · gate fail-closed before side effects | All three proven LIVE (§5.4.1, §5.1.5); gate-checked-before-snapshot/flush ordering confirmed in `routers/tofu.py` apply block | ✅ PASS |
| §7-QA | Extend useTofuStages tests (403/404/409 cues, downstream invalidation, cancel honesty) · E2E prompted→applied on /generator · redirect E2E · sha-change/revoke re-lock | Cue paths covered BUT at panel layer (`MonacoWorkspacePanel.tofuFlow.test.tsx` scenarios 2–4) not in `useTofuStages.test.tsx` as lettered (F-6); cancel-honesty ✅ (useTofuStages.test.tsx:453 asserts "Cancellation requested"); **downstream invalidation: 0 test matches anywhere (F-4)**; prompted→applied E2E blocked by F-1 (external); redirect E2E ✅ (§5.7); revoke re-lock ✅ live (§5.4.4) | ⚠️ PARTIAL — F-4 gap, F-6 placement drift, F-1 blocks the generation-dependent bullet |

---

## 6. Findings (filed, NOT fixed — per task rule)

| ID | Severity | Area | Summary |
|----|----------|------|---------|
| **F-1** | HIGH (product, pre-existing) | Generation CODING leg | Real workflow start fails to produce code: worker leg errors in 7.1 s ("All connection attempts failed"), job → failed + DLQ (0 retries), **session state frozen at CODING indefinitely (state desync)**, 0 files. Relay reachable from both containers (ruled out at TCP level). Independently reproduces GEN-BUG `t_6ac180d0`; refinement posted on that card. Not a GT-1/2/3 regression. |
| **F-2** | MEDIUM (deployment) | Frontend build env | Host-swapped dist baked `VITE_API_BASE_URL=http://localhost:8010` from `platform/frontend/.env` (Dec 5) → browser UI login impossible on the containerized stack (fetch → `localhost:8010` refused; instrumented evidence §5.7). GT-3 content present in the same bundle → not a GT-3 defect. **Remediation:** rebuild without the `.env` override (apiBase.ts same-origin default) or set it to `http://localhost:3003`; keep `.env` out of image/host builds (cf. commit 8138a7a which fixed the image the same way). |
| **F-3** | LOW (observation) | Frontend image | Image dist predates GT-3 (orchestrator-noted); container currently compensates via host-swapped dist. Rebuild the image so image==served state. Judged CONTAINER per briefing. |
| **F-4** | LOW (test gap) | Frontend tests | GT-1 §7 mandates downstream-invalidation coverage; **no test asserts it** (0 matches for invalidate/downstream across all frontend test files). Behaviour exists in code (`useTofuStages.ts:515`). |
| **F-5** | INFO (spec drift) | Docs | §5 retirement mechanics prescribed inline `App.tsx` rows; GT-3 consolidated into `routes/RetiredRouteRedirects.tsx` (unit-tested data table). Contract upheld. Suggest a spec footnote so future readers don't hunt App.tsx. |
| **F-6** | INFO (spec drift) | Tests placement | §7 letters the cue-path extension into `useTofuStages.test.tsx`; implementation covers 403/404/409 at the panel layer (`MonacoWorkspacePanel.tofuFlow.test.tsx` scenarios 1–4) — substance upheld, letter differs. |
| **F-7** | INFO (env durability) | Dev stack | OpenBao seals on restart and was sealed-from-birth at run start (started outside `run_local.sh up`); healthcheck then fails permanently until manual unseal. Suggestion: run `ensure_openbao_init` (or a seal-status-aware unseal) from `verify` too, or document the re-unseal one-liner in LOCAL-DEV-STACK-STATE.md. |

---

## 7. Bottom line

- **GT-2 (backend meta fix): VERIFIED.** Real workflow-started session `f8f48d35-…` received its ownership meta automatically at start and authorized alice's `/api/tofu/*` calls with 200/404-instead-of-403, anonymous 401, stranger (bob) 403 — with **no manual meta seeding anywhere in that track**.
- **GT-3 (frontend rewiring): VERIFIED.** `/tofu-workbench` redirects to `/generator` in a real browser with `replace` semantics; the workbench page is deleted; no other route exposes stage controls; GT-3's own redirect suite passes.
- **GT-1 (spec): SUBSTANCE VERIFIED.** Every mandated state/control/error-contract located in code and/or proven live (409↔approve↔apply↔revoke lifecycle with sha256 binding, citable gate reasons, benign 404, single surface). Three documentation/test-placement drifts filed (F-4/F-5/F-6); the prompted→applied E2E bullet remains blocked exclusively by pre-existing F-1 (GEN-BUG).
- **Integrated flow (the GT-4 thesis): PROVEN end-to-end minus the LLM generation leg** — generate→edit→stage→plan→approve→apply→persist all behave as one coherent surface contract; the only broken link is the coding-node LLM path already owned by `t_6ac180d0`.

---

## Appendix A — SHAs tested

| Item | SHA |
|------|-----|
| Repo HEAD at run start/end (`main`, origin=GitHub manjufkanavi/iacgenie-platform) | `a02e35a61d24fca39ba472bd28023e1f29dc3927` |
| GT-1 spec | `3afbf2bc61e254a0db205e9c72604c9d707329b5` |
| GT-2 backend meta fix | `95826e4f820cf854aae8edfa9e3fe826dd9aec1e` |
| GT-3 frontend rewiring | `9bf489d5d8b42bdde2fda4bf4a34832b5bd21d2a` |
| Backend image | built from GT-2-containing tree; container recreated 2026-12-08T17:38Z (orchestrator-verified md5 match to 95826e4) |
| Frontend served dist | host build 2026-12-08 23:31 IST (GT-3 bundle; see F-2 env leak, F-3 image lag) |
| Report commit | _(filled at push time — see task completion summary)_ |

## Appendix B — Evidence inventory (committed: `platform/backend/tests/e2e/gt4-results/`)

`gt4_evidence/wf_start_response.json` · `wf_gt2_meta.json` · `wf_gt2_status_alice.json` · `wf_gt2_status_anon.json` · `wf_human_gate_approve.json` · `wf_poll_result.json` · `wf_verdict.json` · `wf_backend_log_excerpt.txt` · `sd_fmt_response.json` · `sd_init_response.json` · `sd_validate_response.json` · `sd_plan_run.json` · `sd_plan_get.json` · `sd_plan_after_approve.json` · `sd_plan_after_revoke.json` · `sd_plan_404_semantics.json` · `sd_approve.json` · `sd_apply.json` · `sd_apply_before_approve.json` · `sd_apply_after_revoke.json` · `sd_revoke.json` · `sd_status.json` · `ng_bob_validate.json` · `ng_bob_status.json` · `ng_bob_approve.json` · `ev_audit.json` · `ev_runs.json` · `ev_artifacts.json` · `ev_minio.json`
Suite logs (same dir): `gt4_pytest_backend.log` · `gt4_vitest.log` · `gt4_build.log` · `gt4_wfpoll.log` · `splash_metrics_pre.txt`
(Run-time state file `gt4_state.json` — which holds live bearer tokens — is deliberately NOT committed.)

## Appendix C — Reproduction notes & harness flaws corrected mid-run (transparency)

1. `tofu_artifacts` has **no `session_id` column** (join via `run_id` → `tofu_runs.session_id`); the first evidence query erred on `object_name`/`checksum`/`size_bytes` — corrected in `gt4_ev_fix.py`. Product behaviour was never in question.
2. MinIO must be addressed as `minio:9000` **from inside** the backend container (first probe wrongly used 127.0.0.1:9000 → connection refused). Corrected; objects listed.
3. The first `wfpoll` background run was killed ~25 s short of its budget by the operator-clock mix-up; a second bounded poll (130 s) ran to natural completion so `wf_timed_out` bookkeeping is script-produced, not hand-set. Combined observation window: CODING frozen 17:59:05Z → 18:06:42Z (7.5+ min).
4. `model_configs` stores the endpoint in `metadata.config.base_url` (no top-level `base_url` column) — resolved via information_schema introspection.