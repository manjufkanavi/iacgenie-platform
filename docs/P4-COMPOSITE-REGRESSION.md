# P4 — Composite/CM Regression & Journey Matrix (card t_6a0e0d11)

## Scope

The security-stage campaign (P0–P3) added a `security` stage (trivy + checkov)
to the OpenTofu rail: the scan service (`services/gates/session_scan.py`), the
`POST /api/tofu/{session_id}/security` endpoint, the plan-eligibility gate
(only verdict `fail` blocks with 409 `SECURITY_FAILED`; missing/skip/pass do
not block) and the frontend security stage between `validate` and `plan`.

This card is TEST-ONLY. It fences the regressions that campaign could plausibly
have caused in the composite / configuration-management lane:

* the security scan firing from (or being wired into) any CM module;
* drift in the apply_guard operation vocabulary or inventory-mode contract;
* legacy flat specs accidentally becoming "composite";
* chef look modes masquerading as a simulated apply (or the honesty language
  guarding that being edited away);
* frontend journey-matrix drift: stage order, gate-reason copy, CM-track
  rendering, lint-advisory affordances.

No production code was modified.

## Method

Code-level regression tests only (no docker, no database, no full suites):

| File | Purpose |
| --- | --- |
| `platform/backend/tests/unit/test_p4_composite_cm_regression.py` | 11 pure-python fences: scan call-site census, cm.py isolation, route uniqueness, scan signature, apply_guard vocabulary, inventory constants, tfstate smoke, legacy/composite projection, chef argv matrix, chef doctrine strings |
| `platform/frontend/tests/P4JourneyMatrix.test.tsx` | Journey matrix: composite spec semantics (AWS+Ansible / Azure+None / GCP+Chef / legacy), `computeEligibility` stage order + exact gate reasons, PipelineGraph rails (CM track presence/title/click) |
| `platform/frontend/tests/ProblemsPane.test.tsx` (one appended describe) | CM lint advisories render as non-blocking info items with NO fix affordance; Security contrast case keeps Fix-with-AI |
| `docs/P4-COMPOSITE-REGRESSION.md` | This report |

Existing suites already cover what this card deliberately does NOT re-test:

* `tests/unit/test_security_endpoint.py` — security endpoint verdicts, 501 flag-off, plan-gate 409 semantics;
* `tests/unit/test_cm_runner.py` — `build_argv` matrix, chef preflight-not-fake-noop;
* `tests/unit/test_spec_components.py` — normalize/projection/resolution contracts;
* `tests/unit/test_cm_inventory.py` — exhaustive `extract_outputs` dishonest-input matrix;
* `tests/unit/test_cm_validate_stage.py` — the `cm:{component_id}` pseudo-stage keys formed by `modules/workflow_engine/orchestrator.py` (~1069); referenced here, not re-tested;
* `tests/PipelineGraph.test.tsx`, `tests/PipelineRail.dualTrack.test.tsx`, `tests/ProblemsPane.test.tsx` (pre-existing describes) — component rendering baselines.

## Journey matrix

| Journey | Infra rail | CM rail | Tool resolution | Pinned by |
| --- | --- | --- | --- | --- |
| AWS + Ansible | 6 stages `format → init → validate → security → plan → apply` (security between validate and plan) | Track rendered with title `CONFIGURE · ANSIBLE` when `cmStages` supplied | `resolve_cm_tool == "ansible"`, primary component id = first CM component | backend `test_composite_journey_tool_resolution`; frontend `journey matrix — composite spec semantics`, `… — PipelineGraph rails` |
| Azure + None | Same 6 infra stages | NO CM row (`pipeline-cm-track` absent without `cmStages`; `primaryCmTool` null) | `resolve_cm_tool == "none"` (election fallback `"ansible"` also pinned) | same two files |
| GCP + Chef | Same 6 infra stages | Track labelled `CONFIGURE · CHEF`; look modes are **InsSpec profile preflights** — never presented as a simulated apply | `resolve_cm_tool == "chef"` | backend `test_chef_look_vector_matrix_is_inspec_preflight`, `test_chef_honesty_doctrine_pinned_in_source`; frontend `… — PipelineGraph rails` |

Gate-reason strings for every journey are pinned verbatim by
`P4JourneyMatrix.test.tsx` (`Requires <Label> to succeed first`,
`Run Plan to produce a reviewable plan`, `Approve the plan before applying`,
`Currently running`, `No workspace session connected`, `Sign in required`).

## Security-stage isolation findings

* Sole production caller of `run_session_security_scan` is `routers/tofu.py`
  (import ~116, call ~1551). Census test: the containing-file set under
  `platform/backend/**` (excluding `tests/`, `__pycache__/`, `.venv/`) is
  exactly `{services/gates/session_scan.py, routers/tofu.py}`.
* `routers/cm.py` contains ZERO occurrences of `security` (case-insensitive)
  and no `session_scan` reference — the P1b campaign did not leak into the CM
  lane (grep count 0 at card time; now fenced by test).
* Scan signature is workspace-scoped: `workspace_path` positional plus
  keyword-only tool-config knobs (`allow_local`, `trivy_timeout`,
  `checkov_timeout`, `use_cache`). Nothing spec-shaped — so legacy (non-
  composite) sessions are gated identically to composite ones.
* `apply_guard` vocabulary unchanged: `MUTATING_OPERATIONS == {"converge"}`,
  `LOOK_OPERATIONS == {"verify","preview"}`; converge refused on
  `tfstate-mirror`/`plan-only`, allowed on `container-native`; unknown verbs
  refused fail-closed. The "mutation budget" check is the
  `PROFILE_INFO[profile]["mutates"]` flag — fully decidable from a bare
  `CmSimPolicy` dataclass, so all branches were pinned (nothing skipped).
* Inventory-mode contract unchanged: `INVENTORY_MODES == ("tofu_outputs",
  "manual")`, `DEFAULT_INVENTORY_MODE == "tofu_outputs"` (pinned via real
  import of `routers.cm`, same strategy as `tests/unit/test_cm_api.py`).

## Chef wording audit

All three honesty carriers survive and are pinned by
`test_chef_honesty_doctrine_pinned_in_source`:

* `cm_runner._LOOK_ARGV` chef comment: "Chef HAS NO NATIVE NOOP … Callers must
  never present a chef \"dry-run\" as a simulated apply."
* `cm_runner.build_argv` docstring CHEF CAVEAT: "… a chef verify/dry-run is an
  InsSpec PROFILE PREFLIGHT, not a simulation of the apply … (do not soften
  this in reviews or UI copy)".
* `routers/cm.py` chef dry-run note: "chef previews are InsSpec profile
  preflights (chef has no native noop)."

The run KIND name `dry-run` is schema vocabulary (`POST /api/cm/{pid}/dry-run`);
the doctrine forbids PRESENTING it as a simulated apply, which the audited
strings do not.

## Gaps / notes for P5a E2E (NOT fixed in code)

1. **ConfigPreviewPanel copy is tool-agnostic.**
   `pipeline/ConfigPreviewPanel.tsx` renders 'Configuration management
   dry-run', 'Dry-run passed/failed/timed out', 'Re-run dry-run' and the
   watermark 'SIMULATED · container dry-run' for ALL CM tools including chef.
   The backend chef note ('InsSpec profile preflights (chef has no native
   noop)') rides on the server `note` field. E2E should verify whether that
   `note` is actually rendered on the chef success path; if not, tool-aware
   copy is a candidate change (not trivially safe to change blind).
2. **CM lint advisory delivery channel is unwired.**
   `ui/MonacoWorkspacePanel.tsx` merges problems with hardcoded sources per
   channel (`source: 'opentofu'` for `tofu.diagnostics`, `source: 'validator'`
   for `validationIssues`). If CM lint advisories ever arrive through the
   diagnostics channel carrying their own source they would still be
   overwritten/hardcoded per that merge shape and could group as 'Validate'
   rather than 'Lint'. `PipelineGraph.cmStages` is a deliberate P4 placeholder
   that MonacoWorkspacePanel does not supply. P5a should confirm the real
   delivery channel before any grouping change.
3. **Converge-eligibility depth.** The hard gate fenced here is
   `apply_guard` (sim policy) plus the inventory-mode contract. If a deeper
   "converge requires prior apply/tfstate" refusal exists in the Celery task
   layer, it is outside this card's code-level reach — noted for E2E.

## Corrections (brief anchors vs actual code)

1. **Scan signature (backend test 4).** The brief said the scan "takes ONLY
   the workspace path". Actual signature: `workspace_path` positional PLUS
   keyword-only `allow_local`, `trivy_timeout`, `checkov_timeout`, `use_cache`.
   Test pins the real parameter list; the fenced property (workspace-scoped,
   spec-shape agnostic) is unchanged.
2. **Security route uniqueness (backend test 3).** A naive "route decorator
   containing security" scan also matches `routers/remediation.py`
   (`/proposals/security-fixes`, an unrelated remediation route) and
   `routers/auth.py` carries a `/settings/security` URL string. The test was
   adjusted to pin uniqueness of a decorator path ending in the bare
   `/security` segment — exactly one match: `tofu.py`'s `/{session_id}/security`.
3. **STAGE_ORDER is not exported (frontend file 2).**
   `hooks/useTofuStages.ts` keeps `STAGE_ORDER` module-private. Order is
   pinned via the key order of `computeEligibility`'s returned gates (built by
   iterating STAGE_ORDER) plus the exported `LABELS`.
4. **`extract_outputs` returns the raw outputs mapping**, not host records
   (host-record building is `build_inventory`, covered by
   `test_cm_inventory.py`). The smoke test asserts a non-empty outputs dict.

## Suite counts

BACKEND_BASELINE: 4364 passed / 8 skipped / 4 deselected (pre-P4); post-P4 full-suite rerun pending machine-load recovery — targeted new file 11/11 passed in 0.38s; test_cm_api.py timing-sensitivity under load documented as environmental (passes in isolation, 109s alone vs 20s baseline suite)
FRONTEND_BASELINE: 1284 passed / 2 failed (pre-P4, LandingPage UX-R2 pre-existing); post-P4 verified by supervisor: 1300 passed / 2 failed (+16 new tests: P4JourneyMatrix 13 + ProblemsPane lint-advisory describe)
