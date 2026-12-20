# CHANGELOG — OpenTofu Verify Loop initiative (VFY / GT / GEN-BUG)

Window: 2026-12-08 → 2026-12-09 · Branch: `main` · Status: **CLOSED / IMPLEMENTED**

Authoritative narrative: `docs/TOFU_VERIFY_LOOP_PLAN.md` (status IMPLEMENTED).
Normative UX contract: `docs/GENERATOR_TOFU_FLOW_SPEC.md`. Runtime guide:
`platform/docs/DEV-STACK.md` (§ "OpenTofu verify loop"). QA evidence:
`docs/QA-VFY-PHASE1-REPORT.md`, `docs/QA-VFY-ACCEPTANCE-REPORT.md`,
`docs/QA-INTEGRATED-TOFU-FLOW-REPORT.md`, `docs/SECURITY-VFY-REVIEW.md`.

SHAs below are commits on `main`.

---

## GT arc — single-surface OpenTofu flow (design lock)

OpenTofu operations live **only** on the Generator screen (`/generator` → `GeneratorUI` →
`MonacoWorkspacePanel`). There is no standalone tofu screen; `/tofu-workbench` is retired.

- **GT-1** `3afbf2b` (2026-12-08) — spec: `docs/GENERATOR_TOFU_FLOW_SPEC.md`. Single-surface
  principle, screen state machine, control inventory, error-state matrix (401/403/404/409/413/429),
  workbench retirement plan, naming glossary.
- **GT-2** `95826e4` (2026-12-08) — backend: session ownership meta (`.iacgenie-tofu.json`)
  written at **workflow start**, fixing 403 authorization on freshly generated sessions.
- **GT-3** `9bf489d` (2026-12-08) — frontend: `/tofu-workbench` RETIRED — route replaced by a
  redirect to `/generator` (`routes/RetiredRouteRedirects.tsx`, `<Navigate replace/>`; page
  deleted); error banners for 403/404/409 with server detail; **Fix with AI** pre-fill now
  carries the failing stage name (stage context).
- **GT-4** `4af0f01` + `c542cda` (2026-12-08) — QA: integrated tofu-flow E2E report
  (`docs/QA-INTEGRATED-TOFU-FLOW-REPORT.md`) — GT-2/GT-3 verified end-to-end in a real browser;
  reproduced the CODING-leg failure later fixed by GEN-BUG below.

## GEN-BUG

- `d5c23f2` (2026-12-09) — coder-leg fix: revived the CODING leg (LLM-proxy path), restored
  logging correlation, propagated session terminal state. Regression-checked clean during
  VFY-4.2 (zero KeyError/Traceback across backend + worker under sustained pipeline load).

## VFY-0 — foundation

- `47511e5`, `92ade49`, `9c25e08` (2026-12-08) — dev-stack backend/frontend fixes from the
  2026-12-08 E2E session; master plan doc landed.
- `d04b969` — VFY-0.3: argv-only `TofuRunner` service with structured `StageResult` + tests.
- `ffddd55` — VFY-0.2: celery-worker service + `iacgenie_workspaces` / `iacgenie_plugin_cache`
  named volumes (compose + Ansible).
- `fdda381` — VFY-0.4: real `/api/tofu/*` stage endpoints on `TofuRunner`; docker-spawn
  format/validate sims in `routers/code.py` retired (thin ad-hoc wrappers remain, honest errors).
- `3863c0e` — VFY-0.4: same-second rate-limit undercount fix (Redis path).

## VFY-1 — real verify stages + repair loop + UI truth

- `936591b` — VFY-1.1: LangGraph rewired — coding → validating, stage factory, repair node,
  stage events (rear half no longer orphaned).
- `fbbc16f` — VFY-1.2: `tofu_runs` / `tofu_artifacts` / sim-target + `revoked_tokens`
  migrations and tofu run DAO.
- `e98fa63` — VFY-1.3: real `TofuStageRunner` in the UI — `useTofuStages` drives
  `/api/tofu/*`; **stage-bar theatre deleted** (no more canned success strings).
- `dfbebcc` — VFY-1.4: diagnostics → Monaco markers + Problems pane + repair diff
  Accept/Revert/Retry UX.
- `823638a` — VFY-1.5: crash sweep (icon JSX, slice guards, same-origin API base).
- `b39b0a4` — VFY-1.6: Phase-1 E2E suite + QA report — forced repair cycle proven live
  (`docs/QA-VFY-PHASE1-REPORT.md`).
- `b7711fb`, `38ce682`, `cfcc8a7`, `1e350a0`, `db2b0eb`, `cb07159` — VFY-1.7 a–f: persistent
  Postgres checkpointer (QA FINDING A), shared model-config normalizer (FINDING B),
  psycopg/checkpoint-table fixes, celery fallback config adoption, approve → skip_clarify
  resume, MinIO env honoring.

## VFY-2 — plan preview + runner sidecar + gating

- `ba50c8c` + `786eb60` — VFY-2.1: hardened `iacgenie-tofu-runner` sidecar container
  (isolated execution, segmented network) + transport interface tests.
- `8ac44a8` — VFY-2.2: plan JSON pipeline (`tofu show -json` parsing), MinIO plan artifacts,
  `plan_ready` event, **plan human gate** (approval bound to semantic plan sha256; apply
  refused with 409 otherwise; migration 012), disk-backed `TMPDIR` staging for provider
  installs (ENOSPC fix).
- `d47e2ce` — VFY-2.3: real tofu plan preview in the UI + apply approval gating wired
  end-to-end.

## VFY-3 — Floci simulated apply

- `3956838` — VFY-3.1: `iacgenie-floci` (floci/floci:2.6.0, pinned) in compose + Ansible;
  dev-profile only, dormant in prod.
- `56e22d4` — VFY-3.2: simulation profiles (`floci-native` / `transform` / `plan-only`) +
  deterministic provider-overrides transformer; `IACGENIE_SIM_ENABLED` guard.
- `41011b8` — VFY-3.3: floci-native template pack + apply/verify/destroy lifecycle
  (`SIM_RETENTION_HOURS`, `SIM_GC_INTERVAL_SECONDS`, auto-destroy + GC).
- `c39780b` + `f4301bb` — VFY-3.4: simulated apply panel — SIMULATED watermark, confirm,
  live log, resource checklist, destroy; chip/action audit consistency.
- `9ea4f6b` — VFY-3.5: master acceptance E2E — verify → repair → plan → sim-apply → destroy
  evidenced (`docs/QA-VFY-ACCEPTANCE-REPORT.md`).

## VFY-4 — hardening + observability + closeout

- `d60b665` — VFY-4.1: security hardening — secret-safe tofu env, WS auth, sidecar token
  (`TOFU_SIDECAR_TOKEN` / `X-Sidecar-Token`), argv git, rate-limit + network segmentation
  fixes.
- `065184c` — VFY-4.1: security review doc (`docs/SECURITY-VFY-REVIEW.md`) — findings
  register, evidence, post-fix verification.
- `618a68f` — VFY-4.2: Prometheus metrics (`tofu_stage_duration_seconds`,
  `repair_loops_total`, `sim_apply_total`, `sim_destroy_total`) on public `/api/metrics`;
  opt-in OTel tracing (`OTEL_EXPORTER_OTLP_ENDPOINT`); nightly Floci compat smoke CI
  (`.github/workflows/nightly-tofu-compat.yml`, tofu v1.12.5 + floci 2.6.0 pinned).
- `39e97a7` — VFY-4.2: refreshed VFY-3.5 E2E evidence artifacts.
- `8946a13` — VFY-4.2 (ci): nightly workflow PATH fix; re-run green.
- **VFY-4.3 (this entry)** — docs closeout: `platform/docs/DEV-STACK.md` (verify-loop
  services/env/workflow/troubleshooting), `docs/TOFU_VERIFY_LOOP_PLAN.md` status →
  IMPLEMENTED with historical annotations, this changelog, stale-theatre scrub. All docs
  reflect the post-GT single-surface architecture; no pre-GT flow is documented as current.

---

## Security-stage campaign (P0–P5b) — 2026-12-20

Successor arc to the VFY loop above: a `security` stage (trivy + checkov) joins the
OpenTofu rail between validate and plan, with a fail-closed plan gate, no-suppression
AI remediation, themed rails, regression fences, and browser-verified E2E evidence.
Final close-out: `docs/SECURITY-STAGE-VERIFICATION.md`.

- `db02a24` — P0 spike: scanner provisioning verified live in `iacgenie-runner-base:1.0.0`
  (trivy 0.77.0, checkov 3.4.14, conftest 0.71.1, tofu v1.12.5); the "checkov not
  provisioned" SKIP guard ruled stale (`docs/SPIKE-P0-SCANNER-PROVISIONING.md`).
- `9ade075` — P1a: session security-scan service (`services/gates/session_scan.py`).
- `4fbd0ba` — P1b: `POST /api/tofu/{sid}/security` endpoint + fail-closed plan gating
  (only verdict `fail` blocks, structured 409 `SECURITY_FAILED`; `GEN_SECURITY_STAGE`
  flag, default ON).
- `4fb8cc4` — P2a: `security_fixes` proposal kind with the no-suppression guarantee
  (red/green proof: neutering `validate_no_suppression` fails 15 suppression tests).
- `879f9b4` — P2b: security findings → Monaco markers + `security` stage + Problems grouping.
- `48d192d` — P2c: Fix-with-AI for security findings via remediation proposals.
- `6b90452` — P3a: PipelineGraph — GitHub-Actions-style 6-stage graph replaces the chip rail.
- `313d136` — P3b: light/dark token system, `iacgenieLight` Monaco theme, ThemeToggle.
- `3dd168d` + `2c3ff13` — P4: composite/CM regression fences + journey matrix; suite
  counts recorded (backend 4375, frontend 1300 passed / 2 pre-existing fails).
- `3d45193` — Python 3.11 compat fix (`Path.walk()` → `os.walk`) + source-scan fence,
  caught live by the P5a E2E run.
- `0bfa286` + `2c38849` — P5a: browser E2E evidence + report; J0–J4 journeys PASS via
  minted-JWT injection; 7 screenshots in `docs/evidence/`.
- P5b — docs sync: `docs/SECURITY-STAGE-VERIFICATION.md` close-out; security stage +
  G2 gate matrix in `docs/GENERATOR_TOFU_FLOW_SPEC.md` (§3.1); stale checkov note
  retired in `platform/docs/GATES.md`.

Campaign gates: backend 4377 passed / 8 skipped; frontend vitest 1300 passed /
2 pre-existing failures (LandingPage UX-R2, unrelated); gates suites 71 passed.
