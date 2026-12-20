# GT-1 — Generator ⇄ OpenTofu Single-Surface Flow Spec

| | |
|---|---|
| **Status** | SPEC — approved direction (architect decision, 2026-12-08) |
| **Audience** | UI implementers, backend implementers, QA |
| **Surface** | `/generator` route → `GeneratorUI` → `MonacoWorkspacePanel` |
| **Related** | `docs/TOFU_VERIFY_LOOP_PLAN.md` (§4.1 StageResult, §5 repair loop, §6 Floci); security-stage campaign close-out: `docs/SECURITY-STAGE-VERIFICATION.md` |

**Decision.** OpenTofu operations are NOT a separate screen. After code generation, the
Generator screen's Monaco workspace (`platform/frontend/ui/MonacoWorkspacePanel.tsx`) is the
ONLY surface where `fmt / init / validate / security / plan / apply` happen (the `security` stage was added by the security-stage campaign, 2026-12 — see §3.1). `/tofu-workbench` is an
orphaned QA harness (registered in `App.tsx` only; absent from `layout/Sidebar.tsx`,
`layout/MobileNav.tsx`, `layout/SearchModal.tsx`) and is retired (§5).

Every claim below cites the component that implements or must implement it. Paths are
repo-relative; symbols are cited instead of line numbers where practical (lines drift).

**Composite (mixed) sessions.** Requests needing provisioning AND configuration management extend this surface — composite spec review cards, config preview, and the dual-track rail are additive; the single-surface rule and stage rail semantics are unchanged. See `docs/MIXED-INFRA-PROMPTS.md`.

---

## 1. Single-surface principle

**Rule.** One screen owns the create-time verify loop: prompt → generate → edit →
fmt/init/validate/security/plan → approve → apply. No new route, no detached panel, no secondary
workbench for these stages.

**Rationale (why one surface):**

1. **Object continuity.** The stages operate on the exact buffers the user is editing.
   `MonacoWorkspacePanel.collectKnownFiles()` feeds `useTofuStages({ getFiles })`, which
   delta-uploads only changed, non-blank buffers (`buildDeltaPayload`, FNV-1a fingerprints)
   before each stage POST. Edits therefore reach the next stage with zero export/import.
   A second screen would have to re-sync the same object and risks clobbering server truth
   — the delta design exists precisely to prevent that ("a half-mounted workspace can never
   clobber server truth with empty files", `useTofuStages.ts` header).
2. **Repair loop closure.** Failure → diagnostics → Monaco markers + `ProblemsPane` →
   **Fix with AI** (`TofuWorkflowStatusBar` failure panel → `onFixWithAi`) → prompt bar
   pre-filled in `GeneratorUI` (`setPromptValue('Fix the OpenTofu validation error in …')`)
   → regenerate → re-run stages. The whole loop is visible in one viewport. Splitting the
   screen breaks the causal chain the user must see (error beside the code that caused it).
3. **One test surface.** QA covers one route and one panel. Existing suites already target
   the primitives: `hooks/useTofuStages.test.tsx`, `hooks/useTofuStages.vfy14.test.tsx`,
   `tests/TofuPlanOutput.test.tsx`, `tests/ProblemsPane.test.tsx`,
   `tests/RepairDiffModal.test.tsx`, backend `tests/test_tofu_router.py`. The retired
   workbench duplicated panel hosting with divergent behavior (hardcoded `demo-tofu`
   session, toast-only Fix-with-AI) — two behaviors to test instead of one.

**When a separate screen IS justified:** operating *applied* stacks — steady-state
lifecycles (drift inspection, destroy, rollback, cost) after `applied`. That belongs to
the deployments/dashboard initiative, not to this spec (see §6). Heuristic:
**creation-time verify loop = Generator; lifetime operations = Deployments area.**

---

## 2. Screen state machine

Two owners compose the visible state:

- **Generation level** — `GeneratorUI`: `generationStatus`
  (`'pending' | 'running' | 'completed' | 'failed'`, `types.ts`) + WebSocket `wsRawStatus`
  (`CLARIFY`, `HUMAN_REVIEW`, `COMPLETED`, `FAILED`, …) + `currentPhase`
  (`PipelinePhase`, `types.ts`).
- **Stage level** — `useTofuStages`: six chips, each `'idle' | 'running' | 'success' |
  'failed'` (`TofuStage`), plus `repair` progress and `eligibility` gates.

Precedence: once the workspace is mounted, the stage rail governs the bottom of the screen;
generation-level banners/panels occupy the top. They never fight over the same pixels.

```
prompting ──submit──▶ generating ──files──▶ code-ready ◀────────────┐
   │                        │                    │                  │
   ▼ (WS CLARIFY)           ▼ (WS FAILED)        ▼ stage failure    │ fix/regenerate
clarify? ──answers──▶ generating            repairing ──repaired────┘
                                                │ stage success
                                             planned ──approve──▶ approved ──apply──▶ applying
                                                                                        │
                                                              applied ◀─────────────────┤
                                                                   failed ◀─────────────┘
```

| # | State | Entered when | Exited when | UI cue (anchor) |
|---|-------|--------------|-------------|-----------------|
| 1 | `prompting` | `generationStatus === 'pending' \|\| 'failed'` | Submit fires `handleGenerate` | Full `PromptCanvas` (model/provider pickers) — `GeneratorUI` renders it in the `pending\|failed` branch |
| 2 | `clarify` *(optional)* | WS `CLARIFY`, or `HUMAN_REVIEW` with questions | Answers submitted / cleared | `ConversationalClarifyAgent` overlay; rail phase `clarify` marked `needs_input` (`railPhaseStates`) |
| 3 | `generating` | `generationStatus === 'running'` / `isLoading` | `completed`+files, or `failed` | Compact `PromptCanvas`; `PipelineRail` progress; workspace-band skeleton "Generating Infrastructure Code" with Synthesis shimmer (`GeneratorUI`) |
| 4 | `code-ready` | `generatedCode.length > 0` and status settled | User runs a stage | `MonacoWorkspacePanel` (editor + `FileTree` + `ProblemsPane`) with **pinned `TofuWorkflowStatusBar`** (the stage rail: Format · Init · Validate · Security · Plan · Apply); `AiChatPromptBar` below; success banner "Generation Complete" |
| 5 | `repairing` | A chip flips `failed` | Repaired & re-run succeeds | Red chip + expandable error panel ("{Stage} Failed — OpenTofu reported errors"); **manual**: "Fix with AI" pre-fills prompt bar; **autonomous**: amber chip "AI repairing · n/3" (`repairChip`, budget `REPAIR_MAX_ATTEMPTS_PER_STAGE = 3`); `RepairDiffModal` for accept/revert/retry |
| 6 | `planned` | Plan chip `success` (server records plan, new sha256) | User approves | Drawer **"Plan preview"** auto-opens once per session (`planAutoOpenedRef`); `TofuPlanOutput` resource table; pill "Awaiting approval"; Apply chip gated ("Approve the plan before applying") |
| 7 | `approved` | `POST /plan/approve` 2xx | Plan sha changes (re-plan) or revoke | Pill "Approved"; toast "Plan approved — Apply unlocked."; Apply chip enables (`computeEligibility` + `planApproval`) |
| 8 | `applying` | Apply chip clicked / `runAll` reaches apply | Stage result arrives | Blue pulse chip; **SIMULATED treatment applies here** (§3 badge slots); log lines streamed via `onAddLog` |
| 9 | `applied` | Apply result `ok === true` | New iteration begins | Emerald check chip; success prose built only from server fields (`describeSuccess`: artifact summary or added/changed/destroyed counts) |
| 10 | `failed` | Any stage `ok === false`, non-2xx, or network error | Fixed & re-run | Red chip + `errorLog` panel; downstream chips invalidated to `idle` (`invalidateDownstream`); entry persists until re-run |

Transition invariants:

- **Downstream invalidation.** Any non-success at stage *n* resets stages *n+1…* to `idle`
  and drops their trust (`recordOutcome` → `invalidateDownstream`). UI must never show a
  green Plan chip next to a red Validate chip from a newer run.
- **Fresh plan invalidates approval.** When the plan chip re-succeeds, `MonacoWorkspacePanel`
  re-reads `GET /plan` (`planStageSeenRef` effect); a new sha256 un-approves server-side, so
  the pill must flip back to "Awaiting approval" without user action.
- **Cancel is honest.** `cancel()` aborts client requests only; the bar logs "Cancellation
  requested — the server-side stage may still finish." Keep this copy.
- **Failed generation ≠ failed stage.** `generationStatus === 'failed'` with no files shows
  the "Generation Failed" panel in `GeneratorUI`; the stage rail is irrelevant there.

---

## 3. Control inventory & placement

| Control | Rendered by | Placement | Notes / required behavior |
|---|---|---|---|
| Stage chips **Fmt · Init · Validate · Security · Plan · Apply** | `ui/TofuWorkflowStatusBar.tsx` (labels via `useTofuStages.LABELS`: Format/Init/Validate/Security/Plan/Apply; backend names `fmt/init/validate/security/plan/apply`; rail rendering moved to `pipeline/PipelineGraph.tsx` in P3a `6b90452`, stage vocabulary unchanged) | Pinned bottom strip of `MonacoWorkspacePanel` | Click = run stage when `eligibility[id].enabled`; disabled chip shows `gate.reason` as tooltip; failed chip toggles the error panel instead of running |
| Run Pipeline / Re-run Checks / Cancel Run | `TofuWorkflowStatusBar` (right side) | Same strip | `runAll()` walks `STAGE_ORDER`, stops at first failure; label swaps to "Re-run Checks" after any failure; disabled + tooltip "Connect a workspace session…" when `!ready` |
| Plan drawer ("Plan preview") | `MonacoWorkspacePanel` drawer section wrapping `pipeline/TofuPlanOutput.tsx` | Between editor and stage rail; `max-h-[42vh]`, collapsible | Header carries summary chips (+add / ~change / −destroy), approval pill, reload button; auto-opens once per session when a plan exists |
| Resource table + **Raw JSON** toggle | `TofuStructuredPlan` inside `TofuPlanOutput.tsx` | Drawer body | Categories add/change/destroy/noop/read/other; expandable `ResourceRow` with attribute diffs; `resources_truncated` warning; Raw JSON = pretty-printed plan document |
| **Approve / Revoke + confirm** | Buttons in `TofuPlanOutput` banner; confirm bar + handlers (`doApprove`/`doRevoke`) in `MonacoWorkspacePanel` | Drawer body top | Approve requires inline confirm ("…binds to the plan's current sha256.") → `POST /api/tofu/<sid>/plan/approve`; Revoke → `POST …/plan/revoke`; toasts: "Plan approved — Apply unlocked." / "Plan approval revoked — Apply re-locked."; errors → `toast.error(server detail)` + drawer reload |
| **Fix-with-AI hook** | "Fix with AI" button in `TofuWorkflowStatusBar` failure panel → `onFixWithAi(stageId, errorLog)` → `GeneratorUI` | Failure panel under the rail | `GeneratorUI` pre-fills `AiChatPromptBar` with the error log. **Gap to close (UI):** the handler ignores `stageId` today (`(_, errorLog) => …`); pre-fill must name the stage ("Fix the tofu **validate** error…") so the repair prompt carries stage context |
| Self-repair chip | `TofuWorkflowStatusBar` `repairChip` prop ← `useTofuStages.repair` (fed by WS `repair_attempt` frames) | Attached to the repairing chip | Amber pulse "AI repairing · n/3"; clears on `stage_finished` for that stage |
| Repair review modal | `pipeline/RepairDiffModal.tsx` hosted by `MonacoWorkspacePanel` | Overlay | Accept / Revert (`POST /revert` snapshot restore) / Retry (re-runs the retriable stage via `RETRYABLE_STAGES`) |
| Problems pane + editor markers | `ui/ProblemsPane.tsx` + `ui/diagnosticsMarkers.ts` ← `useTofuStages.diagnostics` | Below editor, above drawer | Dedupes opentofu + validator issues by `file\|line\|message`; click jumps to `line/column` (`revealPosition`) |
| Log viewer | `pipeline/UnifiedAgentLog.tsx` in `GeneratorUI` | Band beneath workspace/prompt bar | Receives every `TofuStageLogEntry` via `onAddLog`; auto-expanded on failure or when no code; filter-empty copy: "No logs found matching filters." |
| **SIMULATED badge slot** | Two reserved spots: dashed badge in the drawer header (`MonacoWorkspacePanel`) and `applySimulatedBadge` prop on the Apply node (`TofuWorkflowStatusBar`, intentionally unfilled today) | Drawer header + Apply chip | **Contract for VFY-3:** when apply is simulated (Floci), BOTH slots must light up with the same watermark token; apply results stay labeled simulated in logs and banners. Engine internals are out of scope (§6); today's apply executes the real binary in the disposable sandbox, so the badge copy must not claim simulation until VFY-3 lands |

Ancillary controls that ride along in the panel (unchanged by this spec): diff mode,
GitHub push dropdown, offline banner + save-conflict modal, lazy-file loading overlay
("Loading {file}…").

### 3.1 Security stage & G2 gate (added by the security-stage campaign, 2026-12)

The rail gained a sixth stage, `security`, between validate and plan
(`useTofuStages.STAGE_ORDER`: `format → init → validate → security → plan → apply`;
prerequisite chain `validate → security → plan`; disabled-chip tooltip
"Requires Security to succeed first").

- **Endpoint:** `POST /api/tofu/<sid>/security` runs trivy + checkov over the
  workspace through the gates-service `ToolLauncher` (image `iacgenie-runner-base:<pin>`;
  both scanners baked in per `docs/SPIKE-P0-SCANNER-PROVISIONING.md`) — NOT through the
  tofu sidecar, which deliberately carries no scanners. Service:
  `platform/backend/services/gates/session_scan.py`.
- **Verdict semantics (fail-closed toward plan):**
  - `fail` → `blocking: true`; the next `plan` call is refused with structured 409
    `{gate: "plan_eligibility", reason: "SECURITY_FAILED", severity_counts, remedy}`.
  - `skip` → amber `warning` ("Security scan skipped — no scanner produced a verdict
    (amber, non-blocking)"); plan is NOT blocked.
  - `pass` / missing verdict → no block. Only `fail` blocks; validate evidence lives in
    the in-memory stage cache (a backend restart clears it — fail-closed direction).
- **Flag:** `GEN_SECURITY_STAGE` (default `"true"`). When OFF, the endpoint answers
  `501 SECURITY_STAGE_DISABLED` and the plan-gate security branch is skipped entirely —
  the legacy 5-stage path is unchanged.
- **Findings UX:** scanner findings render as Monaco markers grouped under the security
  stage (P2b, `879f9b4`); **Fix with AI** raises a `security_fixes` remediation proposal
  (P2c, `48d192d`) bound by the no-suppression guarantee (P2a, `4fb8cc4`): AI patches may
  fix IaC code only — added inline suppressions (`#checkov:skip=`, `#trivy:ignore:`,
  `# nosec`, …) or edits to suppression/policy files are rejected (422 /
  `suppression_violation` after one corrective retry).
- **Rail rendering:** the stage graph is rendered by `pipeline/PipelineGraph.tsx`
  (P3a, `6b90452`); security-node testid `pipeline-node-security`.
- Verification: `docs/SECURITY-STAGE-VERIFICATION.md` (campaign close-out).

---

## 4. Empty, loading & error states — no silent failures

Principle: **every non-2xx produces (a) a stage-chip `errorLog`, (b) a log-console entry,
(c) a visible message phrased from server fields.** `useTofuStages.runStage` already emits
on every failure path; implementers must not add swallowing catches.

| Situation | Signal | Required cue | Anchor |
|---|---|---|---|
| No workspace session | `workspaceId` falsy | Chips disabled, tooltip "Connect a workspace session to run OpenTofu stages"; gate reason "No workspace session connected" | `computeEligibility`, `MonacoWorkspacePanel` run-tooltip |
| Signed out / token gone | no bearer token | Gate reason "Sign in required"; plan reads throw `TofuPlanError(status 0)` "Sign in required…" | `useTofuStages`, `tofuPlanService.authorize` |
| **401** | stage/plan call | Detail suffixed "— sign in again" **(UI target:** pair with a re-sign-in CTA, not just text**)** | `describeTransportError` |
| **403** | any `/api/tofu/<sid>/*` | Message "Not authorized for this tofu session" (server detail; hook falls back to same string). Cue: failed chip + error panel + advice to switch to a session you own. Never auto-retry | `routers/tofu.py::_authorize_session`, hook fallback |
| **404 — plan** | `GET /plan` | BENIGN: drawer shows inbox empty state "No plan recorded yet. Run Format → Init → Validate → Plan…" — not an alarm | `loadPlan` maps 404 → `planStatus 'none'`; server detail quotes the endpoint to run |
| **404 — file/snapshot** | file read / revert | Surface per-item error ("Could not read {path}: …"); never substitute blank content (delta-flush protection keeps server truth) | `tofuSessionService`, `buildDeltaPayload` skip-unloaded logging |
| **409 — apply gate** | `POST …/apply` without approval | `toast.error(server detail)`; drawer reloads; Apply tooltip explains. Quotable reasons come from `approval_service.check_apply_gate`: no plan recorded / approval required / approval bound to a stale sha256. Gate fails CLOSED on repository outage | `routers/tofu.py` apply block; `computeEligibility` mirrors it client-side ("Run Plan to produce a reviewable plan", "Approve the plan before applying") |
| **409 — security gate** | `POST …/plan` while the latest security verdict is `fail` | Structured detail `{gate: plan_eligibility, reason: SECURITY_FAILED, severity_counts, remedy}`; failed Security chip + error panel; never auto-retry. A `skip` verdict does NOT block (amber warning); `GEN_SECURITY_STAGE` OFF → 501 `SECURITY_STAGE_DISABLED` | `routers/tofu.py` plan-eligibility block; §3.1 |
| **409 — approve w/o plan** | `POST …/plan/approve` | Toast with server reason; drawer stays in its current state | `tofuPlanService.approveTofuPlan` propagation |
| **413** | oversized payload | Client pre-check: "Editor payload exceeds the 500-file / 5 MB limit — stage not run."; server `detail` "Payload too large" otherwise | `buildDeltaPayload` limits; `_flush_files` |
| **429** | rate limit | Append "— retry after {Retry-After}s" | `describeTransportError` |
| Network error / offline | fetch throws; `navigator.onLine` | Log "Network error: {msg}"; offline banner; on reconnect, save-conflict modal if local cache exists | hook catch path; panel online listeners |
| Cancelled run | AbortController | Stage back to `idle`; log "Run cancelled." + honesty note about server-side continuation | `cancel()` |
| WS mirror down | socket error/close | **Allowed silence:** mirror is supplementary; REST stays source of truth; degrade quietly (`wsMirrored=false`) | hook WS effect header comment |

Empty states checklist: no-session (§above) · no-plan drawer · zero-resource plan ("No
resource changes — the configuration matches the current state.", `TofuPlanOutput`) ·
no-files generation-failed panel (`GeneratorUI`) · log-filter empty (`UnifiedAgentLog`).
Loading states: plan drawer spinner "Loading plan…", lazy-file overlay, generating skeleton,
chip pulse while running, `approvalPending` button spinners ("Approving…" / "Working…").

---

## 5. Retiring `/tofu-workbench` + naming glossary

### Retirement plan (mechanical, low-risk)

1. **Redirect.** In `App.tsx`, replace the `/tofu-workbench` route element with
   `<Navigate to="/generator" replace />`, following the existing "301 redirects for
   deleted routes" precedent (`/generation-history`, `/state-timeline`, … → `/pipelines`).
2. **Delete the harness.** Remove `pages/TofuWorkbenchPage.tsx` and its `App.tsx` import
   after the redirect ships. Verified orphan: the string `tofu-workbench` appears nowhere
   else in `platform/frontend` (no sidebar/nav/search/mobile-nav entry, no tests).
3. **Accepted loss:** the `?session=` deep-link param dies with it (QA-harness-only
   affordance; Generator derives its workspace from `jobId || lastCompletedJobId`).
4. **Copy sweep:** forbid "workbench" in user-visible strings; use "workspace" (§glossary).
5. **Related orphan (flag, separate micro-PR):** `components/GeneratorUI.tsx` is a dead
   near-copy of the canonical `GeneratorUI.tsx` (root, imported by `App.tsx`); deleting it
   prevents future spec/code divergence. Hotspot-flagged, not required by this spec.

### Naming glossary (single vocabulary for UI copy, docs, tickets)

| Term | Meaning | Canonical source |
|---|---|---|
| **Generator** | The `/generator` screen; the single surface of this spec | `GeneratorUI.tsx` |
| **Workspace session** | Sandbox directory + persistence keyed by session id (= generation `jobId`) | `routers/tofu.py`, `tofuSessionService.ts` |
| **Stage rail** | The pinned six-node pipeline strip (rendering moved to `pipeline/PipelineGraph.tsx` in P3a `6b90452`) | `PipelineGraph` (formerly `TofuWorkflowStatusBar`) |
| **Stage chip** | One node: Format/Init/Validate/Security/Plan/Apply (UI) ↔ `fmt/init/validate/security/plan/apply` (API) | `useTofuStages.STAGE_ORDER` / `BACKEND_STAGE` |
| **Security stage (G2)** | trivy+checkov scan between validate and plan; only a `fail` verdict blocks plan (409 `SECURITY_FAILED`) | `routers/tofu.py`, `session_scan.py`; §3.1 |
| **Plan drawer / Plan preview** | Collapsible panel showing the reviewable plan | `MonacoWorkspacePanel` drawer |
| **Human gate / Apply gate** | Approval binding session → plan sha256; apply refuses without it (409) | `approval_service.check_apply_gate` |
| **Fix with AI** | Manual repair entry: error log → pre-filled prompt bar | StatusBar → `GeneratorUI.handleFixWithAi` |
| **Self-repair loop** | Autonomous LLM repair attempts per stage, budget 3 | `repair_attempt` WS frames, `REPAIR_MAX_ATTEMPTS_PER_STAGE` |
| **Problems pane** | Deduped diagnostics list with jump-to-source | `ProblemsPane` + `diagnosticsMarkers` |
| **SIMULATED badge** | Watermark marking apply as non-real-cloud (VFY-3/Floci) | Reserved slots, §3 |
| **Delta flush** | Change-detected buffer upload preceding each stage | `buildDeltaPayload` |
| ~~Tofu Workbench~~ | Deprecated QA harness — term banned in new copy | retired (§5) |

---

## 6. Out of scope

- **Dashboard rework** — separate initiative; this spec touches no dashboard layouts.
- **VFY-3 Floci internals** — simulation profiles (`floci-native` / `transform` /
  `plan-only`), provider transform, retention/auto-destroy lifecycle
  (`TOFU_VERIFY_LOOP_PLAN.md` §6). This spec fixes only the UX contract: watermark slots,
  labeling, and state-machine placement of `applying/applied`.
- **Destroy stage UX** — backend accepts `destroy` (`VALID_COMMANDS`), but no chip exists
  today; adding one is a future decision tied to the Deployments-area surface (§1 heuristic).
- **Real-cloud apply** — prohibited by product decision; apply targets simulation only.

---

## 7. Implementer acceptance criteria

**UI**
- [ ] No route besides `/generator` exposes fmt/init/validate/security/plan/apply controls after GT-1.
- [ ] Fix-with-AI pre-fill includes the failing stage name (close the ignored-`stageId` gap).
- [ ] Drawer auto-open happens at most once per session; approval-pill flips track sha changes.
- [ ] Both SIMULATED slots consume one shared badge component when VFY-3 lands (no drift).
- [ ] Every gate reason string from `computeEligibility` renders as a chip tooltip verbatim.

**Backend**
- [ ] Keep 409 `detail` strings citable (they are surfaced verbatim in toasts/tooltips).
- [ ] `GET /plan` 404 stays semantically "no plan yet" (drawer maps it to the benign state).
- [ ] Apply gate remains fail-closed; gate check stays before any snapshot/flush side effect.

**QA**
- [ ] Extend `useTofuStages.test.tsx` suite for: 403/404/409 cue paths, downstream
      invalidation, cancel honesty note.
- [ ] E2E: happy path prompting→applied on `/generator` only; assert `/tofu-workbench`
      redirects to `/generator` (replace, no history entry).
- [ ] Regression: plan sha change re-locks Apply without reload; revoke re-locks instantly.

---

## 8. Composite sessions (mixed provisioning + configuration management)

Requests that need provisioning AND configuration management run as composite specs on this same surface. Everything below is additive — the single-surface contract of §1 is unchanged.

**What changes for composite specs:**

- Spec review renders per-component Provisioning/Configuration cards (`platform/frontend/pipeline/CompositeSpecCards.tsx`, mounted by `platform/frontend/pipeline/InlineReviewPanel.tsx`).
- The CM dry-run preview panel sits beside the plan drawer (`platform/frontend/pipeline/ConfigPreviewPanel.tsx`, mounted by `platform/frontend/ui/MonacoWorkspacePanel.tsx` when `review_mode === 'composite'`).
- The pipeline rail shows a dual-track timeline (`platform/frontend/pipeline/PipelineRail.tsx`).
- The SIMULATED watermark appears on BOTH halves (`platform/frontend/ui/SimulatedWatermarkBadge.tsx`).

**What does NOT change:**

- The single-surface rule (§1): fmt/init/validate/security/plan/apply stay on this screen only.
- Stage rail semantics and gate eligibility (`computeEligibility` tooltips render verbatim).
- Fail-closed apply-gate behavior and the 403/404/409 cue paths — composite 409s carry an object detail (`{error_code, message, …}`) but still flow through the same cue machinery.

**Caveat (Risk-2):** TofuRunner runs stages at the session root while composite infra lives under `tofu/` — recursive load covers the code; the backend-wiring guard checks the root `iacgenie_backend.gen.tf`. Anyone testing `/generator` stages on a composite session should read this first.

Details: combined review gate + automatic apply ordering → `docs/MIXED-INFRA-PROMPTS.md` §5; frontend UX → §7; known limitations → §10.

---

## Appendix A — Evidence map

| Responsibility | File |
|---|---|
| Screen composition, generation states, Fix-with-AI pre-fill, log band | `platform/frontend/GeneratorUI.tsx` |
| Workspace host: editor, drawer, stage rail mounting, approve/revoke handlers | `platform/frontend/ui/MonacoWorkspacePanel.tsx` |
| Stage chips, gates tooltips, failure panel, repair chip, badge slot | `platform/frontend/ui/TofuWorkflowStatusBar.tsx` |
| Stage execution, eligibility, delta flush, transport-error phrasing, WS mirror | `platform/frontend/hooks/useTofuStages.ts` |
| Plan table / Raw JSON / approve-revoke banner / legacy text mode | `platform/frontend/pipeline/TofuPlanOutput.tsx` |
| Plan API + typed errors (404/409 discrimination) | `platform/frontend/services/tofuPlanService.ts` |
| Session/file/snapshot/revert API | `platform/frontend/services/tofuSessionService.ts` |
| Routes, `/tofu-workbench` registration, redirect precedent | `platform/frontend/App.tsx` |
| Retired harness (delete target) | `platform/frontend/pages/TofuWorkbenchPage.tsx` |
| Stage endpoints, 403/404/409/413/429 emission, apply gate ordering | `platform/backend/routers/tofu.py` |
| Valid stage set `{fmt,init,validate,plan,apply,destroy}` + timeouts (the `security` stage is NOT a runner command — it is a separate endpoint via the gates service, §3.1) | `platform/backend/services/tofu_runner.py` |
| Session security scan (trivy + checkov) + `/security` endpoint + plan-eligibility gate | `platform/backend/services/gates/session_scan.py`, `platform/backend/routers/tofu.py` |
| Gate predicate + quotable deny reasons (fail-closed) | `platform/backend/human_loop/approval_service.py` |
| StageResult schema, repair-loop contract, Floci simulation plan | `docs/TOFU_VERIFY_LOOP_PLAN.md` |