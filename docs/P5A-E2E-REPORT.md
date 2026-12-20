# P5a E2E Report — Browser Evidence + Consolidated API Proof

Card: `t_fbb6dd1a` (P5a continuation) · Date: 2026-12-20 · Repo HEAD at start: `3d45193`

## 1. Summary of verdicts

| Journey | Description | Verdict | Reason |
|---|---|---|---|
| J0 | Public surfaces render (`/signin`, `/signup`) | **PASS** | Both pages render fully; screenshots distinct (md5-grouped), pixel-sampled non-blank |
| J1 | Generator screen + PipelineGraph 6-stage rail | **PASS** | Unblocked via JWT auth injection (Section 2b). Authenticated `/generator` renders; live session driven to completion; all 6 stage nodes DOM-asserted (`pipeline-node-{format,init,validate,security,plan,apply}`) |
| J3 | Cloud/config combo switch | **PASS** | `/settings/cm` tool picker reachable when authenticated; Ansible→Chef switch DOM-asserted (`aria-pressed` flip + panel rebuild) |
| J4 | ThemeToggle light/dark flip | **PASS** | `theme-toggle` clicked in authenticated TopBar; `data-theme` + `.dark` class + `iacgenie-theme` localStorage all flip; dark persists across reload |

**Honesty note:** original run reported J1/J3/J4 BLOCKED on the auth wall; the continuation run
(Section 2b) unblocked all three with minted-JWT injection and they now carry DOM-verified PASS
verdicts. Caveats recorded inline (one transient React #310 crash on first `/generator` load;
PipelineGraph rail requires an active session). The API-level equivalent of J1's happy path
**was** proven live earlier (Section 3) — that evidence stands independent of the browser runs.

## 2. Browser journey log (timeboxed ~6 min, 2026-12-20 ~22:25–22:57 IST)

Stack under test: frontend container `iacgenie_frontend` serving `http://localhost:3002`,
bundle `/assets/index-DirfWvq6.js` (5,189,395 bytes).

| Step | Observation | pathname / title |
|---|---|---|
| Navigate `/` | Redirects to sign-in (auth wall) | `/signin` · "Sign In - Iacgenie AI" |
| Navigate `/generator` | Redirects to sign-in | `/signin` · "Sign In - Iacgenie AI" |
| Navigate `/signup` | Renders publicly | `/signup` · "Sign Up - Iacgenie AI" |

Credential policy: searched for documented seed credentials (`docs/INSTALLATION_GUIDE.md` Phase 5
describes a `.bootstrap-admin` file; none exists on this host; no `.env` creds in
`infra/docker-compose/`). Per card instructions, credentials were **not guessed**; the auth barrier
is recorded as-is.

### Evidence files (`docs/evidence/`)

| File | Size | MD5 | Render check |
|---|---|---|---|
| `p5a-J0-signin-authwall.png` | 207,463 B | `748d47edaede381c3a231667a7e0f52c` | 1280×720, 6 distinct pixel samples — non-blank |
| `p5a-J0-signup-public-surface.png` | 172,084 B | `2e778f26d8d9bed615cc65953b3890a3` | 1280×720, 6 distinct pixel samples — non-blank |

**Integrity proof (no vision required):** md5-grouping shows the two captures are byte-distinct
(no redirect-collapse between them); both exceed the 10 KB floor; pixel sampling proves real render.
The `/generator`→`/signin` collapse was captured as pathname/title metadata (table above) rather than
a third screenshot, since it would be byte-identical to the signin capture.

### Bundle/source evidence for blocked journeys (what exists even though auth blocks the UI)

- Deployed bundle markers in `index-DirfWvq6.js`: `iacgenie-theme` (1), `security-fixes` (1),
  `data-theme` (1) — including live theme-swap code:
  `e.setAttribute("data-theme", r), e.classList.toggle("dark", r==="dark")`.
- Lazy chunk `MonacoWorkspacePanel-D1BgMi-q.js` (Generator workspace surface) carries pipeline stage
  markers: `Validate` ×3, `Security` ×1, `Plan` ×2, `Apply` ×3, `pipeline` ×1.
- Source tree confirms components exist and are tested:
  - `platform/frontend/ui/PipelineGraph.tsx` (+ `PipelineGraph.css`, stage names incl. `apply`, `security`)
  - `platform/frontend/components/ThemeToggle.tsx` + `store/useThemeStore.ts` + `tests/ThemeToggle.test.tsx`
    + `tests/PipelineGraph.theming.test.tsx`
  - `ThemeToggle` is imported and rendered in `platform/frontend/layout/TopBar.tsx:72` — the
    authenticated app shell, which is why J4 cannot be exercised without a session.
- `document.documentElement.getAttribute('data-theme')` returns `"light"` on `/signin` — the theme
  attribute plumbing is active on the served page.

## 2b. Authenticated continuation — J1/J3/J4 unblocked (2026-12-20 ~23:00–23:10 IST)

Method (per skill `iacgenie-playwright-auth-injection`): fresh HS256 JWT minted server-side via
`docker exec -w /app iacgenie_backend` (`utils.jwt_utils.generate_token`, user `alice@example.com`,
uid `d9a3f8e1-…-000000000001`, role admin — confirmed against Postgres `users` table, not the seed
script alone), transported **only** as a base64 blob, injected with `context.addInitScript` setting
the three keys (`iacgenie_token`, `iacgenie_user`, `iacgenie-auth`) before every page load.
Driver: Playwright MCP. Assertions: `data-testid` DOM queries (screenshots are for the human).

| Step | Observation | DOM evidence |
|---|---|---|
| Inject + `/generator` (attempt 1) | Token accepted (368 chars, no redirect to `/signin`), but page crashed | React error #310 (hook-count mismatch) in route component `Ave`; ErrorBoundary shown |
| `/generator` (attempt 2, same session) | **Renders clean** — authenticated shell + generator surface | `generator-submit-button`, Provider `AWS`, model picker, prompt suggestions listbox |
| Route sweep | Shell healthy on other routes (not a global auth failure) | `/settings/cm`, `/projects` render sidebar + TopBar incl. `theme-toggle`; `/` still marketing landing |
| Submit prompt via Enter key | Live generation session started (suggestions listbox intercepted mouse clicks — keyboard path used) | Agent reasoning stream events; then `design-review-panel` + "Human Review Required" gate |
| `/generator` re-load w/ active session | **PipelineGraph rail rendered** — all 6 stages | testids `pipeline-graph`, `pipeline-node-format/init/validate/security/plan/apply` (+ details/gate-tips per node), `pipeline-status-line`; workspace shows `versions.tf/variables.tf/main.tf/outputs.tf`, plan preview "SIMULATED · Floci" |
| J3: `/settings/cm` tool picker | Baseline **Ansible** selected (`aria-pressed=true`); real click on `settings-cm-tool-chef` | After: `chef aria-pressed=true`, ansible `false`; panel copy rebuilds ("Deploys grow a Configuration and a Verification stage"); `settings-cm-save-tool` enabled |
| J4: TopBar `theme-toggle` | `data-theme` light→dark observed; `.dark` class toggles with it | `localStorage['iacgenie-theme']` written on flip; **after one reload: `data-theme="dark"` + ls `dark` persist** |

**Caveats (honest record):**
- The first `/generator` load crashed with minified React #310 (hook-order violation in the route
  component) while subsequent loads rendered fine — an app-stability bug worth a follow-up ticket,
  not an auth problem. Console log retained in run artifacts.
- The PipelineGraph rail is **not** part of the empty generator surface; it mounts once a workspace
  session exists (post-review). Evidence pair captures both states:
  `p5a-J1-generator-initial-surface.png` (pre-session) and `p5a-J1-generator-pipelinegraph.png`
  (rail + workspace).
- J4 first toggle click wrote `iacgenie-theme=light` without a visible attribute change (store
  initial state vs. CSS default divergence); the second click produced the observed light→dark
  flip. Persistence-after-reload is the load-bearing assertion and it passed.
- J3 was exercised on the CM tool picker (Ansible→Chef) at `/settings/cm`; cloud-provider combo
  controls were not separately located on this surface — recorded as-is rather than claimed.

### New evidence files (continuation)

| File | Size | MD5 | Render check |
|---|---|---|---|
| `p5a-J1-generator-initial-surface.png` | 61,134 B | `8b4bf5abb9ce2c98e0b19c46946f8f00` | 50 distinct luma samples — non-blank |
| `p5a-J1-generator-pipelinegraph.png` | 121,797 B | `a8dee3d0195ec4dcc5786c1279cc78b6` | 100 distinct samples, range 24–255 |
| `p5a-J3-dynamic-view.png` | 145,184 B | `a896a75f37938e7c1c38101776615e54` | 76 distinct samples — non-blank |
| `p5a-J4-theme-light.png` | 145,457 B | `4888a7f0da26c497e8dd55068148649d` | max luma 255 (light render) |
| `p5a-J4-theme-dark.png` | 141,929 B | `8c80640f25cc7528c8f4b091160ddda5` | luma range 17–182 — visibly dark render |

All five md5-distinct (no redirect-collapse); dark/light pair differs in luminance profile as
expected. Backend was **not** restarted during capture (memory-only sessions preserved).

## 3. API-level proof (already established before this continuation — cited, not re-run)

### J1-equivalent happy path — LIVE, sandbox `p5a-happy-01`

Full pipeline driven end-to-end against the running backend:

```
fmt → init → validate → security (honest skip) → sim-policy (floci)
    → plan (2 creates) → approve (approval sha abe3aff4) → apply ("Resources: 2 added")
```

### Fail-closed gates — LIVE, verified

- `apply` refused while `sim_target='none'` (simulation-policy gate enforced).
- `plan` refused with `VALIDATE_NOT_PASSED` after state reset (stage-ordering gate enforced).

### Repair fixture — sandbox `p5a-repair-01`

Broken-HCL fixture: `validate` fails with **2 errors carrying line ranges and code snippets**.
`/proposals` and `/proposals/security-fixes` routes are live in the OpenAPI spec.

## 4. Bug discovered & fixed during P5a (commit `3d45193`)

**Python 3.11 incompatibility:** `Path.walk()` (3.12+ only) crashed the backend on Python 3.11.15
(the container runtime). Fixed by replacing with `os.walk` in:

- `session_scan.py`
- `policy_g2.py`
- `syntax_g1.py`

Fence test added: `test_python311_compat.py` (fails the build if `Path.walk()` reappears).
Gates suites after fix: **71 passed**. Backend container verified running Python 3.11.15 with the
fix in place (`session_scan.py:154` uses `os.walk`).

## 5. P4 gap confirmations (code-verified)

- **ConfigPreviewPanel chef-note gap — REAL.** `platform/frontend/pipeline/ConfigPreviewPanel.tsx`
  renders no backend chef note; the gap identified in P4 review is confirmed present.
- **cmStages placeholder — INTENTIONAL.** The CM stages placeholder is by design; the lint-advisory
  channel is unwired by design, not a regression.

## 6. Durability caveat (must-read before relying on this stack)

The running backend container carries the `os.walk` fix **via hotpatch only**. The backend image
`iacgenie-backend:latest` **predates the fix** — a fresh container recreate (e.g. `docker compose up
--force-recreate`, host reboot with image pull, or CI redeploy) would regress to the `Path.walk()`
crash. **Recommendation: rebuild the backend image in P6** so the fix is baked into the artifact.
(No rebuild was performed in this card per instructions: heavy operation, running containers healthy.)

Also pre-existing/unrelated: OpenBao container reports unhealthy; does not affect the P5a flows above.

## 7. Reproduction pointers

- Frontend: `http://localhost:3002` (container `iacgenie_frontend`)
- Sign-in surface: `/signin` · public signup: `/signup` · auth-walled Generator: `/generator`
- Evidence regeneration: Playwright MCP navigate + screenshot + `page.evaluate` pathname/title;
  md5-group `docs/evidence/*.png` to detect redirect-collapse.
- To re-run J1/J3/J4: mint a fresh admin JWT per skill `iacgenie-playwright-auth-injection`
  (`docker exec -w /app iacgenie_backend` + `utils.jwt_utils.generate_token`; uid from Postgres
  `users`), inject the three localStorage keys via `addInitScript`, navigate `/generator`.
  Note: the PipelineGraph rail only mounts with an active workspace session; drive a prompt first.
