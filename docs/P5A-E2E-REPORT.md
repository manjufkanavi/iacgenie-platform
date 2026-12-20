# P5a E2E Report — Browser Evidence + Consolidated API Proof

Card: `t_fbb6dd1a` (P5a continuation) · Date: 2026-12-20 · Repo HEAD at start: `3d45193`

## 1. Summary of verdicts

| Journey | Description | Verdict | Reason |
|---|---|---|---|
| J0 | Public surfaces render (`/signin`, `/signup`) | **PASS** | Both pages render fully; screenshots distinct (md5-grouped), pixel-sampled non-blank |
| J1 | Generator screen + PipelineGraph 6-stage rail | **BLOCKED (auth)** | `/` and `/generator` both 302→`/signin`; no credentials documented on host; component+chunk evidence recorded below |
| J3 | Cloud/config combo switch | **BLOCKED (auth)** | Controls live behind the same auth wall; unreachable unauthenticated |
| J4 | ThemeToggle light/dark flip | **BLOCKED (auth)** | Toggle mounts only in authenticated `TopBar` (`layout/TopBar.tsx:72`); theme-swap code confirmed present in deployed bundle |

**Honesty note:** J1/J3/J4 are reported BLOCKED, not passed. No fabricated green results. The API-level
equivalent of J1's happy path **was** proven live earlier (Section 3) — that evidence stands independent
of the browser auth barrier.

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
- To unblock J1/J3/J4 browser journeys: provision a documented dev account (see
  `docs/INSTALLATION_GUIDE.md` Phase 5 bootstrap-admin flow) and re-run the three journeys.
