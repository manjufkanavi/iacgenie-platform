# IaCGenie Platform — Harsh UX Audit
**Auditor persona:** Senior UX practitioner (critical review)
**Date:** 2026-12-09 · **Build audited:** frontend container built 2026-12-08/09 (HEAD ≈ 43d6a39)
**Environment:** local dev stack, http://127.0.0.1:3002 (backend :3003), account `uxaudit@example.com` (admin), project "UX Audit Sandbox"
**Method:** Playwright/Chromium walkthrough at 1440×900 + 390×844, full-page screenshots of every route, tab, modal and interaction (79 captures in `shots/`), plus DOM/network/console instrumentation and source cross-checks (`App.tsx`, `GeneratorUI.tsx`, `PromptCanvas.tsx`, `middleware/rate_limiting.py`, `SettingsPage.tsx`, …).
**Caveat:** a *successful* AI generation could not be demonstrated in this environment (no Ollama running; the local Splash inference server returns 403 to container traffic; no third-party API keys were used). The failure path was captured in full and is itself finding #1.

---

## 0. Executive summary

The promise — "natural language → deployable Terraform/Docker/K8s, instantly" — is compelling, and the visual craft (palette, cards, dark mode, Settings tab ergonomics) is respectable. But **the end-to-end journey is broken at every critical junction**: first-run setup dead-ends into Settings, the core Generate action fails out-of-the-box and leaks raw infrastructure exceptions, half the management pages are permanent error states because backend endpoints 404 for every new project, routing silently renders the Dashboard under a "Pipeline Detail" title, notifications leak other tenants' live activity into a brand-new account, and the rate limiter punishes legitimate users with generic errors. These are ship-stoppers rooted in trust and reliability, not cosmetics.

---

## 1. P0 — Critical (break trust, data, or the core job)

### P0-1 · The core journey fails out of the box, and blames the user with a stack trace
Evidence: `gen-3-result.png`, network log (`POST /api/workflow/start → 200`, then FAILED), generator log stream.
- Default model pill reads **"Ollama Llama 3 (Local)"** — a runtime that is not bundled, not started, and not health-checked. Every new user's first generation dies in seconds.
- The failure card says *"The AI model failed to generate valid code or encountered an error"* while the log console prints **`LiteLLM API error: litellm.APIConnectionError: OllamaException - All connection attempts failed`** — raw backend exception text served as user-facing copy.
- No recovery affordance in the failure state: no "Pick another model", no "Start Ollama" guidance, no docs link. (A Retry exists only on the dashboard row.)
- The submit control itself is an **unnamed 40×40 icon-only circle** (ArrowRight glyph, no text, no `aria-label`, no tooltip — `PromptCanvas.tsx:98-112`). The single most important action in the product is invisible to screen readers and ambiguous to everyone else (WCAG 4.1.2 / 2.4.6).
**Fix:** ship a working default (guided first-run model setup or a bundled/managed model); preflight model connectivity with a visible status dot on the pill; translate failures ("We couldn't reach your AI provider at localhost:11434. Start Ollama or choose another model.") with a one-click remedy; give the submit button a label + aria-label.

### P0-2 · Cross-tenant notification leak
Evidence: `shell-2-notifications.png` + extracted text. A **brand-new account with zero activity** received:
- "Clarification Required — 3m ago — Generator Agent requested feedback on **Pipeline #3842 (V2 Spec)**"
- "Terraform Deploy Complete — 1h ago — Successfully updated **AWS VPC architecture**…"
These are other tenants' live events (concurrent activity was visible in Redis rate-limit keys). Either the notification feed is not scoped per user/org — a privacy incident — or it broadcasts canned demo data to everyone — a trust killer. Both are unacceptable in an enterprise-leaning IaC tool.
**Fix:** enforce tenant scoping server-side; add per-notification deep links; add an audit test that asserts isolation between two seeded tenants.

### P0-3 · Routing silently lies: Pipeline Detail doesn't exist
Evidence: `pipe-7-detail-real.png` (URL `/pipelines/e87c9a23-…`, title "Pipeline Detail", body = Dashboard), `pipe-5-detail.png`, source `App.tsx`.
- There is **no `<Route path="/pipelines/:id">`** and **no `case 'pipeline-detail'`** in `renderContent()`. A bare pipeline URL falls through to `default:` → renders `DashboardPage` inside the shell while the tab title claims "Pipeline Detail". The 939-line `PipelineDetailView` is only reachable via stage suffixes.
- Auto-named pipelines get IDs like **"Pipeline 09/12/2026"** — spaces and slashes baked into a URL param. `/pipelines/Pipeline%2009/12/2026` truncates `:id` at the first slash; the "View" button produces the same dashboard impersonation.
- The six stage routes (`/generate`, `/static-analysis`, `/plan-review`, `/apply-review`, `/escalation`, `/sessions`) all render **the identical component**; only `document.title` changes ("Generator Agent" vs "Session Manager"…). Breadcrumb labels even disagree between them ("Home › Pipelines" vs "Home › OVERVIEW").
- `PipelineDetailView.tsx:228` — `useState(id || 'abc123-def456')`: a hardcoded fictional session ID as fallback, and `useState` freezing means in-place ID changes never propagate.
**Fix:** add the explicit route + render case; generate slug-safe IDs (UUID or kebab-case date slug); render an honest "Pipeline not found" for bad IDs; either differentiate stage experiences or stop advertising six of them.

### P0-4 · Whole pages are permanent error states for every new project
Evidence: network captures — `404 /api/billing/{pid}`, `404 /api/api-keys/{pid}`, `404 /api/audit-logs/{pid}?limit=1000`, `400 /api/workflow?status=running&limit=100`.
- **Billing**, **Developer**, **Audit Log** render "⚠️ Failed to Load … / Retry" cards that can never succeed; the **Dashboard homepage** carries a "Failed to fetch billing info: Not Found — Retry" chip; Billing even leaves a stray "Loading" string under the error.
- **Human Review** hides its own 400 behind *"No reviews found matching your filters"* — a reviewer reasonably concludes the queue is empty when the query is broken. Since failed runs are supposed to land here (the Runs-list "View" on a FAILED pipeline routes to /human-review), the product's safety net is a lie by omission.
**Fix:** API returns graceful defaults (200 + empty list; a default Free plan object) instead of 404 for "nothing yet"; UI must never conflate *empty* with *broken*; fix the workflow query contract; surface a support/reference code when a page truly fails.

### P0-5 · Rate limiting that bites real users
Evidence: `middleware/rate_limiting.py`, Redis inspection, reproduced 429s.
- `POST /api/auth/token`: **5 attempts / 5 min**, keyed on the right-most X-Forwarded-For entry — which behind the app's own nginx/tunnel resolves to the **proxy IP (172.20.0.1)**. In production every user behind NAT/Cloudflare shares one bucket: five typos by one person lock out everyone for five minutes.
- The 429 surfaces in the UI as **"An unexpected error occurred"** — no Retry-After, no countdown, no explanation. Users conclude the product is broken.
- Ordinary SPA browsing exhausts the default **100 req/h per path**: during the audit, Settings began showing *"Failed to fetch project: Too Many Requests"* — rendered **three times simultaneously** (duplication bug, see §4).
**Fix:** key login throttling by email+IP with progressive backoff and an honest message ("Too many attempts — try again in 4:32"); add client-side caching/ETags/batching for chatty GETs; respect `Retry-After`; exempt authenticated app traffic from API-style caps or raise them deliberately.

---

## 2. Per-page critique

### Landing (`/`) — `landing.png`
- Primary-ish CTA **"Watch Demo" → toast "Demo coming soon"** — a dead button on the marketing page (§LandingPage.tsx:90).
- Pricing CTA **"Create Free Account" navigates to SIGN-IN**, not sign-up (LandingPage.tsx:128) — a conversion-path error at the exact moment of purchase intent.
- Footer ships **five dead links** (Changelog, Status Page, Blog, Careers, Cookie Policy → "coming soon" toasts). A "Cookie Policy" teaser without a cookie banner is also a compliance smell.
- Hero copy is competent-generic; no product imagery/screenshot in the DOM above the fold; no social proof, no visible pricing numbers in the extracted text.
**Improvements:** real demo (video or interactive sandbox), fix the sign-up routing, cut or build the footer links, add proof (logos, benchmarks, latency/cost claims with sources).

### Sign In (`/signin`) — `signin.png`, `signin-filled.png`, `after-signin.png`
- Social buttons (Google / GitHub / SSO / "Enterprise SSO") render while the backend advertises **local auth only** (authConfig defaults) — likely dead buttons inviting 404s; hide disabled providers entirely.
- Wrong password → "Invalid email or password" (good, non-enumerating). **429 → "An unexpected error occurred"** (terrible; see P0-5).
- Chrome flags the password form for missing a hidden username field (autofill/a11y). No caps-lock warning. Remember-me present.
- Stale-expiry path: an expired token in localStorage triggers silent 401 churn on load (`/api/projects`, refresh ×2) with **no visible banner** — the user just lands on /signin wondering why.
**Improvements:** provider-driven rendering, rate-limit-aware messaging, caps-lock indicator, explicit "session expired" notice.

### Sign Up / Forgot / Reset — `signup.png`, `forgot-password.png`, `reset-password.png`
- Sign-up is a 541-line page with a password-strength meter (good). Not submitted during the audit (no junk accounts created).
- Reset-password page carries the same Chrome a11y flag; token-invalid states weren't exercisable safely.
**Improvements:** inline realtime validation messages, show reset-token expiry explicitly, mirror sign-in's rate-limit honesty.

### Dashboard (`/dashboard`) — `dashboard-default.png`, `dashboard-with-project.png`
- **New user sees exactly one action**: "Go to Project Settings". The homepage — the natural place for "Create your first project" — has no primary CTA. Onboarding is one click too shallow.
- Metric cards (Total Generations / Deployments / Last Run / Status) are fine; "LAST RUN: Never" is honest.
- Homepage embeds a **billing error chip** ("Failed to fetch billing info: Not Found — Retry") — your storefront window shows a broken-register sign.
- **"Upgrade to Pro" promo shown to a user with 0 generations** — premature monetization nag before first value.
- Recent Generations: failed run offers "View Code" → **navigates to a bare /generator with no code and no explanation** (misleading label, dead end; `dash-view-code.png`). "Retry" is good.
**Improvements:** first-run checklist card (project → model → first generation), suppress upsell until first success, View Code opens a real code viewer (or is disabled with "no code generated — retry"), error chips replaced by graceful defaults.

### Generator (`/generator`) — `generator.png`, `generator-with-project.png`, `gen-1-prompt-filled.png`, `gen-3-result.png`
- Hierarchy inversion: a **Git-integration promo card** ("🐱 … Recommended … Configure Git Integration") occupies prime space above the prompt; the actual submit control is the anonymous icon circle (§P0-1).
- Model/provider pills are custom dropdowns with **zero availability signalling** — "Ollama Llama 3 (Local)" looks as viable as a configured cloud model until it explodes.
- Prompt textarea is modest (min-h 120px) for the product's centerpiece; no prompt templates/examples for newcomers, no character/context budget feedback.
- Failure UI: phase rail (Preparation → Generation → Validation → Review → Deployment) + "Agent Reasoning Stream" with severity filters is good scaffolding, but the stream prints raw LiteLLM/Ollama exceptions; "CONNECTION DIAGNOSTICS / Source: WebSocket" exposes plumbing to end users.
- Positives worth keeping: the rail concept, log severities, clarify-agent conversational component, reload-continuity work visible in recent commits.
**Improvements:** promote the prompt canvas, demote/remove the Git promo until a project has code, model health dots, templated starter prompts, humanized error taxonomy with remedies, labelled submit button.

### Deployments (`/deployments`) — `deployments.png`, `deployments-with-project.png`
- **No H1/H2 on the page** (title lives only in the tab) — broken heading hierarchy for screen readers and SEO-ish structure.
- Empty state is decent: "Get started by generating and deploying your first piece of infrastructure" + two CTAs (Generate Infrastructure / Deploy Existing Generation). Filters (2 selects) present.
**Improvements:** add page heading, tie CTAs to real navigation, show deployment history schema (env, region, cost) even when empty.

### Usage Analytics (`/usage-analytics`) — `usage-analytics.png`
- Renders for a zero-data account with **no empty-state guidance** — charts with nothing to say.
- Custom date range defaults are hardcoded to **March 2026** (`customStartDate '2026-03-01'`) — stale constants that will confuse whoever opens this in 2027.
**Improvements:** empty states with "generate something to see analytics", rolling default windows (last 30 days relative to today), cost/quota forecasting once billing works.

### Runs list (`/pipelines`) — `pipelines.png`, `pipe-4-list.png`
- Table: Name / Status / Phase / Created / Actions. Names are **raw UUIDs** ("e87c9a23-dfaf-…") or **date strings** ("Pipeline 09/12/2026") — zero human meaning; scanning 50 rows of UUIDs is miserable.
- "View" on a FAILED run routes to the (broken) Human Review queue — dead end (§P0-4).
- Status segmented filter (All/Running/Paused/Completed/Failed/Escalated) is fine; no search, no sorting controls observed.
**Improvements:** auto-names like "S3 blog images — failed 09 Dec", row click → real detail page, searchable/sortable, per-row retry.

### Pipeline detail + stages — `pipe-5..8-*.png`
See §P0-3. Beyond routing: the detail view leads with **Session ID + WebSocket diagnostics** instead of outcome (what was generated, what failed, what to do). Six advertised stage experiences are one component with a renamed tab title.
**Improvements:** outcome-first detail (diff, logs digest, next action), real per-stage views or honest consolidation, deep-linkable stages with distinct UI.

### Session Manager (`/pipelines/:id/sessions`) — `pipe-8-stage-sessions.png`
Same component as every other stage; title "Session Manager". A sidebar item promising a session-management surface delivers a renamed pipeline view.
**Improvements:** either build it (list/attach/terminate sessions) or remove the nav item.

### Settings (`/settings`) + 7 tabs — `settings.png`, `settings-tab-*.png`
The **best-engineered page in the product**: proper `role="tablist"`, `aria-selected`, arrow-key navigation, per-tab subtitles, contextual "Create a project first…" messaging, consistent testids. Credit where due.
Flaws:
- **Danger Zone (Archive/Delete Project) lives inside the AI Models tab**, directly under the models empty state — destructive actions adjacent to daily配置 with no spatial or visual quarantine. Move to a dedicated Advanced/Danger tab, require typed confirmation ("type the project name"), and consider a soft-delete grace period.
- Two near-identical CTAs on one screen: "+ Add Model Config" and "+ Add Model Configuration".
- The 3-step wizard (Provider → Model & Key → Test & Save) is a good pattern, but the provider grid is a long scroll with no visible **custom/OpenAI-compatible base-URL** option — power users with local/self-hosted models (exactly this audience!) are locked out.
- Under rate-limit pressure the page rendered the same error banner **three times**.
**Improvements:** relocate Danger Zone, dedupe CTAs, add custom-endpoint provider type, fix duplicate rendering, persist last-active tab in the URL (`/settings/models`) for deep links — currently tab state is invisible to the URL.

### Billing (`/billing`) — `billing.png`, `billing-with-project.png`
Permanent error card for every project (§P0-4); stray "Loading" text under the error; no plan comparison, invoices, or usage meters reachable. Meanwhile the dashboard nags "Upgrade to Pro". Monetization surface is aspirational copy over a 404.
**Improvements:** default Free-plan representation, real usage counters, invoice history, honest "billing not configured" state if that's the truth.

### Developer (`/developer`) — `developer.png`, `developer-with-project.png`
No H1; API-keys panel is a permanent 404 error card; **Webhooks subsection literally labelled "(Coming Soon)"** — shipping nav-visible placeholders erodes confidence. API keys are central to an IaC platform's automation story; this page must work.
**Improvements:** working key issuance/revocation with scopes + last-used, real webhooks or hidden nav, page heading.

### Audit Log (`/audit-log`) — `audit-log.png`, `audit-log-with-project.png`
404 → error card (§P0-4). The fetch pattern `?limit=1000` (grab-everything) is a scalability smell; no export, no filter UI reachable in the broken state. For a security-sensitive product, an audit log that doesn't load is a compliance non-starter.
**Improvements:** paginated/server-filtered endpoint, CSV/JSON export, retention display, actor/action/resource facets.

### Human Review (`/human-review`) — `human-review.png`
Filters (Priority / Status / Assigned To) are well-shaped, but the page's data query 400s and the UI says "No reviews found matching your filters" (§P0-4). This is the queue where failed/ambiguous generations are supposed to wait for human judgment — currently it can never show anything, so failed runs vanish from every surface.
**Improvements:** fix the query, distinguish empty vs error, SLA timers, assignee avatars, direct jump-to-artifact.

### Team Members (`/team-members`) — `team-members.png`
Duplicate H1 "Team Members" ×2. Invite-role vocabulary (**owner/admin/editor/viewer**) collides with the account role model seen in the DB/API (**admin/user/viewer**) — two role taxonomies for one product invites permission bugs and support tickets.
**Improvements:** one canonical role matrix documented in-UI (tooltips explaining each role's powers), dedupe heading, invitation状态 tracking.

### Workspace Manager (`/workspace-manager`) — `workspace-manager.png`
A **stub**: `App.tsx` routes it as `<MonacoWorkspacePanel files={[]} selectedFile={null} onFileSelect={() => {}} />` — permanently "No Files Generated", zero interactivity, yet it has a route, a title, and shell presence. Dead weight that trains users to distrust nav items.
**Improvements:** delete the route or merge the real Monaco workspace into Generator (where the code eventually lives).

### Docs (`/docs`) & API Reference (`/api-docs`) — `docs.png`, `api-docs.png`
Docs is a large static page (acceptable). **API Reference fetches `http://localhost:8000/openapi.json` — hardcoded to a developer's laptop** — and is CORS-blocked for everyone else: the page is permanently broken in any real deployment (console proves it).
**Improvements:** serve OpenAPI same-origin (`/api/openapi.json`), render Swagger/Redoc from it, version-pin the spec.

### Global shell — header, sidebar, footer, search, notifications, theme
- **Vocabulary drift**: sidebar section "Workflows" contains "Runs"; the mobile bottom nav renames the same destinations "Pipelines" and "Analytics"; pages say "Pipeline Dashboard"; settings say "Workspace"; the project dropdown says "Create New Workspace". Project vs Workspace vs Run vs Pipeline vs Session vs Generation are used interchangeably — the single cheapest trust-killer to fix (one glossary, one voice).
- Sidebar: 12+ items in 4 collapsible sections — heavy for a tool whose core loop is prompt→code→deploy. Consider collapsing Management/Resources behind a "Help/Admin" cluster.
- **⌘K search** is labelled "Search settings…" but searches *pages only* — no projects, runs, generations, docs, or commands. Typing "terraform" yields nothing. A command palette that can't find your own entities is a toy.
- Notifications: mark-read/dismiss/mark-all exist (good), but items lack deep links in the extracted DOM and the feed leaks across tenants (§P0-2).
- User menu: two items (Project Settings, Sign Out). No profile, account, help, or about-this-build.
- Theme toggle works on dashboard (dark captured, `shell-6-dashboard-dark.png`) but was **not findable on /generator** in a later pass — inconsistent chrome across pages (verify).
- Duplicate DOM: the sidebar renders twice (desktop + hidden mobile drawer) and empty/error strings appear 2–3× — bloated a11y tree, confusing for screen-reader users.
- **Favicon 404s sitewide** (`/vite.svg`) — a dev leftover shipped to production. Small, loud signal of carelessness.
**Improvements:** naming governance pass, entity-aware ⌘K, deep-linked notifications, richer user menu, single source for chrome, real favicon.

### Mobile (390×844) — `m-*.png`
No horizontal overflow on landing/dashboard/generator/pipelines/signin (credit where due). Bottom nav exists but re-labels destinations (§above). Density and tap-target sizing not formally measured; the generator's icon-circle submit is ~40px — borderline against the 44px guideline.
**Improvements:** tap-target audit, mobile-specific empty states, test the Monaco workspace on small screens (likely painful — consider read-only mobile view).

---

## 3. Cross-cutting patterns

1. **Triplicated UI** — empty states, error banners, and sidebars render 2–3× in the DOM. Causes: duplicated component trees (desktop/mobile), or state effects mounting listeners thrice. Fix the root; it degrades a11y, perf, and maintenance simultaneously.
2. **Errors speak backend** — "Not Found", "Too Many Requests", "LiteLLM API error", raw 400s. There is no translation layer, no reference IDs, no support path. Users can't report what they can't read.
3. **Empty vs broken vs loading conflated** — "No reviews found" over a 400; "Loading" stranded under error cards; no skeleton loaders observed (0 skeleton/spinner elements during 4s waits on broken pages — they just error).
4. **Placeholder debt shipped as product** — six "coming soon" toasts, a stub page, a dev favicon, a localhost API-spec URL, "(Coming Soon)" webhooks. Every one teaches users the product is vaporware-adjacent.
5. **Naming governance absent** — see shell. One glossary would fix a dozen complaints.
6. **What's genuinely good (keep):** Settings tablist a11y + keyboard nav; disciplined `data-testid`s; dark mode; breadcrumbs; notification actions; phase-rail concept; 3-step wizard pattern; log severity filters; no mobile overflow; coherent slate/brand visual language.

---

## 4. Prioritized roadmap

**P0 — trust & correctness (days):**
tenant-scope notifications · add `/pipelines/:id` route + slug-safe IDs + honest not-found · billing/api-keys/audit-logs return graceful defaults; fix `/api/workflow` 400 · error-vs-empty state policy · rate-limit keying (email+IP), honest 429 copy with countdown · generator model preflight + humanized failure + labelled submit · same-origin OpenAPI for /api-docs.

**P1 — journey (weeks):**
first-run wizard (project → model → first generation) with a working default model · dashboard primary CTA + suppress premature upsell · View Code → real viewer or disabled-with-reason · unified vocabulary (Project/Workspace, Run/Pipeline) · entity-aware ⌘K · remove Workspace Manager stub · real demos/content or cut footer links · sign-up CTA consistency from landing/pricing.

**P2 — polish (ongoing):**
a11y sweep (icon labels, dialog roles on hand-rolled modals — the Settings create-project modal lacks `role="dialog"`/focus-trap while `ui/Modal.tsx` has them; heading hierarchy; focus trapping; reduced-motion) · DOM dedup · user-visible error reference codes + telemetry · skeletons · rate-limit-aware client (cache/ETag/backoff/jitter) · typed confirmation for Danger Zone · role-matrix tooltips · tap-target audit.

---

## 5. Blunt scorecard (1–10)

| Domain | Score | One-liner |
|---|---|---|
| Core journey (prompt→code) | 2 | Dies at the default model; unrecoverable without insider knowledge |
| Reliability / error handling | 2 | 404s, 400s, 429s shown raw or hidden; Retry buttons that can't succeed |
| Trust & safety signals | 3 | Cross-tenant notification leak is disqualifying on its own |
| Navigation & IA | 4 | Five nouns for two concepts; six stage URLs, one component |
| Onboarding | 3 | Homepage CTA buries project creation; first run ends in an error card |
| Visual craft | 7 | Genuinely pleasant; consistent palette, decent dark mode |
| Accessibility | 5 | Settings tabs excellent; icon buttons, stub modals, dup DOM, missing headings undo it |
| Mobile | 6 | No overflow (rare!), but relabelled nav and borderline targets |
| Documentation surface | 3 | API Reference hard-coded to localhost: forever-broken off-laptop |
| Perf signals observed | 5 | Chatty GETs collide with rate caps; limit=1000 fetches; duplicate DOM |

**Verdict:** beautiful cockpit, engines on fire, and a fuel gauge borrowed from another aircraft. Fix the P0 cluster before adding a single feature — none of the impressive machinery (agentic pipeline, review queues, analytics) can earn trust while the default path fails, pages 404, and notifications arrive from strangers.

---

## Appendix A — Evidence index (highlights)

| File | Shows |
|---|---|
| landing.png / m-landing.png | dead Demo CTA, footer "coming soon" links, pricing→signin mismatch |
| signin.png, signin-filled.png, after-signin.png | provider buttons vs local-only auth; 429→"unexpected error" |
| dashboard-default.png / -with-project.png | lone "Go to Project Settings" CTA; billing error chip; premature Pro upsell |
| onboard-1..4 | create-project journey; silently-disabled submit; no success toast captured |
| generator*.png, gen-1-prompt-filled, gen-3-result | icon-only submit; Git promo inversion; Ollama failure + raw LiteLLM exception |
| pipe-4-list.png | UUID/date pipeline names; FAILED rows |
| pipe-5-detail.png, pipe-7-detail-real.png | dashboard impersonation under "Pipeline Detail" title |
| pipe-8-stage-*.png (×6) | identical component, different titles |
| settings.png, settings-tab-*.png (×7) | tablist a11y (good); Danger Zone in AI Models tab; duplicate add CTAs |
| dz-delete-confirm.png | rate-limited settings ("Too Many Requests" ×3 banners) |
| billing/developer/audit-log*-with-project.png | permanent 404 error cards; stray "Loading" |
| human-review.png | 400 hidden behind "No reviews found matching your filters" |
| workspace-manager.png | stub page, permanent "No Files Generated" |
| api-docs.png | localhost:8000 openapi.json CORS failure (console-proven) |
| shell-1..7 | project dropdown ("Create New Workspace"), leaked notifications, page-only ⌘K search, thin user menu, dark mode, collapsed sidebar |
| m-*.png (×5) | 390px sweep — no horizontal overflow |

## Appendix B — Reproduction notes
- Stack: `iacgenie_frontend` (127.0.0.1:3002) → nginx → `iacgenie_backend` (:3003→8010); Postgres/Redis/MinIO/Keycloak/OpenBao/Gitea local.
- Audit identity: `uxaudit@example.com` (added during audit; role admin). Seeded `alice/bob/carol@example.com` accounts had non-standard password hashes (plaintext unknown) — left untouched.
- Artifacts left behind: project "UX Audit Sandbox", 1 failed generation, 2 pipeline records (UUID + "Pipeline 09/12/2026"), notification read-states. Delete via Settings → Danger Zone when convenient.
- Rate-limit buckets inspected live in Redis (`rate_limit:<client>:<METHOD:path>` ZSETs) — sliding window confirmed; blocked requests are not counted.
