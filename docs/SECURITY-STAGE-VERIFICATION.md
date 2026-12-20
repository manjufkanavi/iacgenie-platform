# Security-Stage Campaign — Final Verification Report

Card: `t_b2e5cb24` (P5b — evidence consolidation + docs sync) · Date: 2026-12-20 ·
Repo HEAD at card start: `2c38849` (branch `main`). Campaign window: P0 spike → P5b,
13 commits, `db02a24..2c38849`.

This report consolidates the security-stage campaign: what shipped per card, the
gate outputs that prove the guarantees, the browser/API evidence inventory, and the
known limitations carried forward. It is the campaign's single close-out artifact;
journey-level detail lives in `docs/P5A-E2E-REPORT.md` and
`docs/P4-COMPOSITE-REGRESSION.md`.

---

## 1. What shipped (per card)

| Phase | Commit | Shipped |
|---|---|---|
| P0 spike | `db02a24` | Scanner provisioning verified live: trivy 0.77.0 + checkov 3.4.14 + conftest 0.71.1 + tofu v1.12.5 inside `iacgenie-runner-base:1.0.0`, versions matching `versions.env` pins. Verdict: the runner-image README was right; the "checkov not provisioned" SKIP guard was stale (`docs/SPIKE-P0-SCANNER-PROVISIONING.md`). Scans resolve through the gates-service `ToolLauncher`, NOT the tofu sidecar (which deliberately carries no scanners). |
| P1a | `9ade075` | Session security-scan service (`services/gates/session_scan.py`) — workspace-scoped trivy+checkov scan reused from the G2 gate code, scanner versions in the scan-cache key. |
| P1b | `4fbd0ba` | `POST /api/tofu/{session_id}/security` endpoint + fail-closed plan gating: only verdict `fail` blocks plan (structured 409 `SECURITY_FAILED`); `skip` passes with an amber warning; `GEN_SECURITY_STAGE` flag (default ON) restores the legacy 5-stage path when off. |
| P2a | `4fb8cc4` | `security_fixes` proposal kind with the no-suppression guarantee: `SecurityFixDraftingAgent` fixes ONLY IaC code; `validate_no_suppression` rejects patches adding inline skips (`trivy:ignore`, `checkov:skip`, `nosec`, …) or touching suppression/policy files; structured 422 refusals; one corrective retry then `suppression_violation`. |
| P2b | `879f9b4` | Security findings → Monaco markers + the `security` stage between validate and plan + Problems-pane grouping. |
| P2c | `48d192d` | Fix-with-AI wired for security findings via remediation proposals. |
| P3a | `6b90452` | `PipelineGraph` — GitHub-Actions-style 6-stage graph replaces the chip rail (`pipeline-node-{format,init,validate,security,plan,apply}`). |
| P3b | `313d136` | Light/dark token system, `iacgenieLight` Monaco theme, `ThemeToggle`. |
| P4 | `3dd168d` + `2c3ff13` | Composite/CM regression fences + journey matrix: backend `test_p4_composite_cm_regression.py` (11 pure-python fences: scan call-site census, `cm.py` isolation, route uniqueness, apply_guard vocabulary, chef argv/honesty doctrine) + frontend `P4JourneyMatrix.test.tsx` (13) + ProblemsPane lint-advisory describe. Supervisor-verified suite counts recorded. |
| compat | `3d45193` | Python 3.11 compatibility: `Path.walk()` (3.12+ only) crashed the production container (`python:3.11-slim`); replaced with `os.walk` in `session_scan.py`, `policy_g2.py`, `syntax_g1.py` + source-scan fence `test_python311_compat.py`. Found live by P5a E2E. |
| P5a | `0bfa286` + `2c38849` | Browser E2E evidence + consolidated report: J0 (auth wall / public signup), J1 (generator + PipelineGraph 6-stage rail), J3 (CM tool switch), J4 (theme flip + persistence) — all PASS, J1/J3/J4 via minted-JWT injection. 7 screenshots in `docs/evidence/`. |
| P5b | (this card) | Docs sync: this report; security stage + G2 gate matrix added to `docs/GENERATOR_TOFU_FLOW_SPEC.md`; campaign entry in `docs/CHANGELOG-VFY.md`; stale checkov "not provisioned" note retired in `platform/docs/GATES.md`. |

## 2. Gate outputs (the proof numbers)

### Suite baselines

| Suite | Count | Notes |
|---|---|---|
| Backend unit | **4377 passed / 8 skipped** | Campaign final (supervisor-verified). Progression: 4326/8/4-deselected at P1b baseline → 4364 at P2a (+38 security-fixes tests) → 4375 post-P4 (+11 fences) → 4377 (+2 Python-3.11 fence tests). Zero new failures at every step. |
| Frontend vitest | **1300 passed / 2 failed** | Both failures pre-existing (`LandingPage` UX-R2), unrelated to the campaign; unchanged since P4 took the suite from 1284 → 1300 (+16: P4JourneyMatrix 13 + ProblemsPane lint-advisory). |
| Gates suites (post-3.11 fix) | **71 passed** | Includes the compat fence; container verified running Python 3.11.15 with the fix in place. |
| Security endpoint suite | **19 tests** | `tests/unit/test_security_endpoint.py` — verdicts, flag-off 501, plan-gate 409 semantics, stage-cache mirroring. |

### No-suppression red/green proof (P2a, commit `4fb8cc4`)

Neutering `validate_no_suppression` fails **15** suppression tests; restored, all
**29** pass — the guarantee is genuinely exercised, not vacuously green. The agent
fixes ONLY IaC code: added-content marker rules (`trivy:ignore`, `checkov:skip`,
`noqa`, `nosec`, `hadolint:ignore`, `tfsec:ignore`, Counter-diff vs before) plus
path rules (`.trivyignore*`, `.checkov.yaml*`, `conftest*`, `*.policy`, `*.rego`,
`policy//policies/` segments, `sentinel*`). Violations: one corrective retry, then
`RemediationDraftError("suppression_violation")`; API-side structured 422 refusals
(`SECURITY_FINDINGS_REQUIRED`, `SECURITY_FILES_REQUIRED`, …).

### Python 3.11 fence (commit `3d45193`)

`test_python311_compat.py` (2 tests): a source-scan fence that fails the build if
`Path.walk()` reappears anywhere in the gates modules, plus a 3.11-grammar parse
check over all of them. Red-check confirmed the regex catches `root.walk()` and
`Path(root).walk()` with no `os.walk` false positive. Root cause: `Path.walk()` is
Python ≥ 3.12 only, but `platform/backend/Dockerfile` pins `python:3.11-slim`;
host venvs (≥ 3.12) ran the suite green, hiding the defect until P5a drove the real
container.

### Fail-closed gate proofs (live, P5a §3)

- `plan` refused with `VALIDATE_NOT_PASSED` after state reset (stage-ordering gate enforced).
- `apply` refused while `sim_target='none'` (simulation-policy gate enforced).
- Repair fixture: `validate` fails with 2 errors carrying line ranges and code snippets;
  `/proposals` and `/proposals/security-fixes` routes live in the OpenAPI spec.

## 3. Security-stage contract snapshot

The normative UX contract lives in `docs/GENERATOR_TOFU_FLOW_SPEC.md` §3.1 (added by
this card). Machine-checked essentials:

- **Rail order** (`useTofuStages.ts` `STAGE_ORDER`):
  `format → init → validate → security → plan → apply`; prerequisite chain
  `validate → security → plan`; disabled chip tooltip: "Requires Security to succeed first".
- **Endpoint**: `POST /api/tofu/{session_id}/security` → `session_scan.run_session_security_scan`
  via the gates `ToolLauncher` (image `iacgenie-runner-base:<pin>`; trivy + checkov baked in
  per the P0 spike). Not the tofu sidecar.
- **Verdict semantics** (`routers/tofu.py`):
  - `fail` → `blocking: true`; next `plan` refused with structured 409
    `{gate: plan_eligibility, reason: SECURITY_FAILED, severity_counts, remedy}`.
  - `skip` → amber `warning` ("Security scan skipped — no scanner produced a verdict
    (amber, non-blocking)"); plan NOT blocked.
  - `pass` / missing verdict → no block. Only `fail` blocks; validate evidence is the
    in-memory stage cache (a restart clears it — fail-closed direction).
- **Flag**: `GEN_SECURITY_STAGE` (default `"true"`). OFF → endpoint answers
  `501 SECURITY_STAGE_DISABLED` and the plan-gate security branch is skipped entirely
  (legacy 5-stage path unchanged).
- **Remediation**: security findings render as Monaco markers (P2b); Fix-with-AI raises
  a `security_fixes` proposal (P2c) bound by the P2a no-suppression guarantee.

## 4. Evidence inventory (`docs/evidence/`)

All seven campaign captures re-verified in P5b: present, byte-identical md5 to the
`docs/P5A-E2E-REPORT.md` tables, and far above the 10 KB non-triviality floor.

| File | Size (B) | MD5 | Proves |
|---|---|---|---|
| `p5a-J0-signin-authwall.png` | 207,463 | `748d47edaede381c3a231667a7e0f52c` | `/` and `/generator` redirect to the sign-in auth wall |
| `p5a-J0-signup-public-surface.png` | 172,084 | `2e778f26d8d9bed615cc65953b3890a3` | public signup surface renders (distinct capture, no redirect-collapse) |
| `p5a-J1-generator-initial-surface.png` | 61,134 | `8b4bf5abb9ce2c98e0b19c46946f8f00` | authenticated generator, pre-session state |
| `p5a-J1-generator-pipelinegraph.png` | 121,797 | `a8dee3d0195ec4dcc5786c1279cc78b6` | PipelineGraph 6-stage rail incl. the security node + workspace |
| `p5a-J3-dynamic-view.png` | 145,184 | `a896a75f37938e7c1c38101776615e54` | CM tool switch Ansible→Chef (`aria-pressed` flip + panel rebuild) |
| `p5a-J4-theme-light.png` | 145,457 | `4888a7f0da26c497e8dd55068148649d` | light-theme render (max luma 255) |
| `p5a-J4-theme-dark.png` | 141,929 | `8c80640f25cc7528c8f4b091160ddda5` | dark-theme render (luma range 17–182), persists across reload |

All seven md5s re-computed in P5b and matched against `docs/P5A-E2E-REPORT.md` §2/§2b
programmatically — evidence integrity confirmed, no re-capture needed.

**No new `p5b-*` captures were taken — deliberate decision.** The campaign evidence
contract (P5A report §2/§2b) is fully satisfied by the seven files above; the
both-theme requirement (J4 light+dark) and the pipeline-state requirement (J1
initial + rail) are covered. The failed-security-state behavior is proven at the API
level (P5A §3: `plan` refused `VALIDATE_NOT_PASSED`; `apply` refused without sim
target) and fenced by unit tests (19 security-endpoint tests incl. the 409
`SECURITY_FAILED` semantics; P4 journey matrix pins the gate-reason copy verbatim).
Driving a live browser session to a failing security scan would add cost without
adding coverage the fences don't already provide.

## 5. Known limitations (carried forward)

1. **React #310 first-load crash** — the first authenticated `/generator` load after
   JWT injection crashed with a minified React #310 (hook-order violation in the route
   component); subsequent loads rendered clean. An app-stability bug worth a follow-up
   ticket, not an auth problem (P5A §2b caveat). Console log retained in run artifacts.
2. **Theme store initial-state divergence** — the first `theme-toggle` click wrote
   `iacgenie-theme=light` without a visible attribute change (store initial state vs
   CSS default divergence); the second click produced the observed light→dark flip.
   Persistence-after-reload — the load-bearing assertion — passed (P5A §2b).
3. **Backend image predates the 3.11 fix** — the running `iacgenie_backend` container
   carries the `os.walk` fix via hotpatch only; `iacgenie-backend:latest` would regress
   to the `Path.walk()` crash on a fresh recreate (`docker compose up --force-recreate`,
   reboot, CI redeploy). **Rebuild the backend image (recommended: P6)** so the fix is
   baked into the artifact (P5A §6).
4. **Chef note not surfaced in ConfigPreviewPanel** — the panel's copy is tool-agnostic;
   the backend chef honesty note ("InsSpec profile preflights (chef has no native noop)")
   rides on the server `note` field and is NOT rendered. Confirmed REAL by P5a §5
   (P4 gap 1). Candidate change, not trivially safe to make blind.
5. **cmStages lint-advisory channel unwired by design** — `PipelineGraph.cmStages` is a
   deliberate P4 placeholder that `MonacoWorkspacePanel` does not supply; problem sources
   are hardcoded per channel. Intentional, not a regression (P4 gap 2, P5A §5).

Residual (code-comment staleness, out of scope for a docs card): `policy_g2.py`'s
`check_checkov` docstring still reads "SKIPs loudly until provisioned" and
`models.py`'s SKIP definition says "tool not provisioned in any runner image yet" —
both contradict the P0 verdict at the comment level. The runtime behavior is correct
(the defensive `_is_missing_binary` branch fires only when the binary is genuinely
absent); a future code card may reword the comments.

## 6. Docs-sync ledger (what P5b changed)

- **Created** `docs/SECURITY-STAGE-VERIFICATION.md` (this file).
- **Updated** `docs/GENERATOR_TOFU_FLOW_SPEC.md`: security stage woven into the stage
  enumerations (§1, §2, §3, §5 glossary, §8, Appendix A), new §3.1 "Security stage &
  G2 gate" (position, endpoint, verdict matrix, flag), new §4 error-matrix row for the
  security gate 409. Note: the spec carried NO stale checkov "not provisioned" note at
  P5b time (`grep -i checkov` → 0 hits); the P0 follow-up anticipated one — there was
  nothing to retire in this file beyond the stage additions.
- **Updated** `docs/CHANGELOG-VFY.md`: "Security-stage campaign (P0–P5b)" section
  appended with per-phase SHAs and gate counts.
- **Updated** `platform/docs/GATES.md`: retired the stale checkov claim ("will activate
  the moment it is baked into the runner images … until then it SKIPs") per the P0
  spike verdict — checkov 3.4.14 IS provisioned in `iacgenie-runner-base:1.0.0`; the
  missing-binary SKIP branch is defensive only. The ansible-lint provisioning gap
  remains genuine and untouched.
- **Not touched**: source code, tests, migrations, infra. Evidence files unchanged
  (md5-verified).

## 7. Reproduction pointers

- Scanner probe: `docker run --rm --entrypoint sh iacgenie-runner-base:1.0.0 -c "trivy --version | head -1; /opt/iacgenie/checkov-venv/bin/checkov --version; conftest --version | head -1"` (SPIKE-P0 §Reproduction).
- Backend suite: `platform/backend/tests/unit` (project venv; `PYTHONPATH` stripped).
  Frontend suite: `platform/frontend` vitest under node v22 (`export PATH="/opt/homebrew/bin:$PATH"` first).
- Authenticated browser runs: mint a fresh admin JWT per skill `iacgenie-playwright-auth-injection`
  (`docker exec -w /app iacgenie_backend` + `utils.jwt_utils.generate_token`; uid from
  Postgres `users`), inject the three localStorage keys via `addInitScript`, navigate
  `/generator`. The PipelineGraph rail only mounts with an active workspace session.
- Evidence integrity: `md5 docs/evidence/*.png` must match §4 and the P5A report tables.

## 8. Campaign closed (P6 hygiene, card `t_dbb31657`)

- Final full-suite proof at HEAD `d4901dd`: backend unit **4377 passed / 8 skipped**
  (4 deselected); frontend vitest **1300 passed / 2 failed** — both failures pre-existing
  (`LandingPage` UX-R2), unchanged from the §2 baselines. Flag-matrix suite re-run green:
  **19 passed** in `tests/unit/test_security_endpoint.py`.
- Commit range `db02a24..d4901dd` (P0–P5b) closed by this P6 hygiene commit (card
  `t_dbb31657`).
- Flag matrix, one line: `GEN_SECURITY_STAGE` ON (default) → security endpoint live +
  plan gated on verdict `fail`; OFF → structured 501 `SECURITY_STAGE_DISABLED` + legacy
  5-stage path — proven by `tests/unit/test_security_endpoint.py`.

Done. The security-stage campaign is closed; no follow-up cards remain in scope.
