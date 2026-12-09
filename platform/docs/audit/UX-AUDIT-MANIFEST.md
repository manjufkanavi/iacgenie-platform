# Screenshot Manifest — IaCGenie UX Audit (2026-12-09)
All shots: full-page PNG unless noted. Base dir: `shots/`. Viewport 1440×900 desktop / 390×844 mobile (prefixed `m-`).

## Public pages (logged out)
- landing.png — `/` hero, sections, pricing, footer (dead CTAs annotated in REPORT §2)
- signin.png, signin-filled.png — `/signin` empty + filled; after-signin.png — 429 failure state ("unexpected error")
- signup.png — `/signup` (strength meter present; not submitted)
- forgot-password.png, reset-password.png — auth recovery pages
- about.png, privacy.png, terms.png, contact.png, aup.png — legal/info pages (PublicLayout)
- docs.png — `/docs` static documentation
- api-docs.png — `/api-docs` broken: fetches http://localhost:8000/openapi.json (CORS-blocked)

## Auth & onboarding journey
- post-login-landing.png — first successful UI login (redirect target)
- dashboard-default.png — `/dashboard` with ZERO projects: single CTA "Go to Project Settings"
- onboard-1-settings-noproject.png — `/settings` empty state ("No Project Yet" + Create Project)
- onboard-2-create-project-modal.png — create-project modal (hand-rolled, no role=dialog)
- onboard-2b-create-filled.png — modal filled
- onboard-3-create-validation.png — empty-submit state (button silently disabled, no hint)
- onboard-4-after-create.png — post-creation (project selected in topbar; no success toast captured)

## Authenticated pages (project selected)
- dashboard-with-project.png — metrics, Recent Generations, billing error chip, Pro upsell
- generator.png / generator-with-project.png — prompt canvas, Git promo, Provider/Model pills, icon-only submit
- gen-1-prompt-filled.png — prompt entered; submit enabled (unnamed 40×40 arrow button)
- gen-3-result.png — GENERATION FAILED: Ollama connection error + raw LiteLLM exception in stream
- deployments.png / deployments-with-project.png — empty state + dual CTAs; no H1
- usage-analytics.png — zero-data charts; stale Mar-2026 custom-range defaults
- pipelines.png — "Pipeline Dashboard" empty (before any runs)
- pipelines-new.png — `/pipelines/new` clarify form (Name/Workspace ID/Request + "What happens next?")
- settings.png + settings-tab-{project,model-config,git,team,tuning,cloud-credentials,integrations}.png — all 7 tabs
- settings-add-model-modal.png — 3-step Add Model wizard (provider grid)
- billing.png / billing-with-project.png — permanent "Failed to Load Billing Info" + stray "Loading"
- developer.png / developer-with-project.png — API-keys 404 error card; Webhooks "(Coming Soon)"
- audit-log.png / audit-log-with-project.png — audit-logs 404 error card
- human-review.png — 400 hidden behind "No reviews found matching your filters"
- team-members.png — duplicate H1; invite-role vocabulary
- workspace-manager.png — STUB page (files=[] hardcoded), permanent "No Files Generated"

## Pipeline runs & stages
- pipe-1-new-form-validation.png — empty-request submit: no validation feedback
- pipe-3-stage-state.png — post-submit redirect state
- pipe-4-list.png — Runs table: UUID name + "Pipeline 09/12/2026", both FAILED
- pipe-5-detail.png — "View" on date-named run → dashboard impersonation (slash-broken ID)
- pipe-6-detail-uuid.png — "View" on FAILED run → /human-review (broken queue dead end)
- pipe-7-detail-real.png — /pipelines/<uuid> bare → DASHBOARD content under "Pipeline Detail" title
- pipe-8-stage-{generate,static-analysis,plan-review,apply-review,escalation,sessions}.png — six stage URLs, identical component, title-only differences

## Global shell interactions
- shell-1-project-dropdown.png — project menu ("Create New Workspace" naming clash)
- shell-2-notifications.png — CROSS-TENANT LEAK: other users' pipeline #3842 + deploy events on a fresh account
- shell-3-search-open.png, shell-4-search-results.png, shell-4b-search-terraform.png, shell-4c-search-typed.png — ⌘K: page-navigation search only; "terraform" → nothing; "deployment" → 2 page hits
- shell-5-user-menu.png — 2 items only (Project Settings, Sign Out)
- shell-6-dashboard-dark.png — dark mode (works)
- shell-7-sidebar-collapsed.png — collapsed sidebar (tooltips via title attr)
- dash-view-code.png — "View Code" on failed run → bare /generator, no code, no explanation
- dz-delete-confirm.png — settings under rate limit: "Failed to fetch project: Too Many Requests" ×3 duplicate banners
- dark-generator.png — NOTE: theme toggle not found on /generator in this pass; capture is light-mode (chrome-inconsistency evidence)

## Mobile (390×844)
- m-landing.png, m-dashboard.png, m-generator.png, m-pipelines.png, m-signin.png — no horizontal overflow on any (scrollWidth == clientWidth)

## Machine-readable
- index-public.json — public-route crawl index (final URLs, titles, console errors)
