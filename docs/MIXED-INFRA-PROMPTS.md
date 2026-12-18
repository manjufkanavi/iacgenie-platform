# Mixed Infra Prompts — Composite (Provisioning + Configuration Management) Architecture

| | |
|---|---|
| **Status** | SHIPPED — cards P0–P5.1, commits `c071e19`…`da4aa1b` (records the state at ship time) |
| **Audience** | engineers, reviewers, QA |
| **Related** | `docs/GENERATOR_TOFU_FLOW_SPEC.md`, `docs/CM-PLATFORM-DESIGN.md`, `docs/TOFU_VERIFY_LOOP_PLAN.md` |

A single user request that needs BOTH provisioning (OpenTofu) AND configuration management
(ansible/chef/puppet) flows end-to-end as a **composite spec**: per-component codegen, combined
human review, a tfstate-outputs→inventory contract, correlated drift, and an ordered remediation
chain. This document is the technical map of that path: schema → codegen → gates → contract →
drift → remediation. It cites symbols, not line numbers (lines drift).

External provenance: the design condensed here originates from an out-of-repo master plan
(external context only, cited as such; no repo path is claimed for it).

---

## 1. Problem & locked decisions

**Failure modes of the old single-tool pipeline** (condensed from the external master plan):

1. **Silent capability drop.** A request like "provision EC2 and install nginx on it" was answered
   with Terraform only; the configure half vanished without a word.
2. **Post-apply CONFIGURE escalation.** CM work could only happen after apply, driven by a static
   project election (`projects.cm_tool`) that had no visibility into what the request actually asked.
3. **Drift blindness.** CM drift events carried no link back to the infrastructure that hosts them,
   so "nginx is unmanaged" could never be attributed to "the instance it lives on changed".

**The six locked architectural decisions** (master plan §4):

1. **Unit of work = composite job.** One session carries one spec with `components[]`; two languages
   are NEVER merged into one prompt or one validator pass.
2. **Tool derived from the approved spec**, with the project election (`projects.cm_tool`) kept as
   default/fallback only.
3. **tfstate-outputs→inventory is the ONLY provisioning↔CM contract.** No invented addresses, ever.
4. **One approval / two artifacts / ordered execution + rollback.** The human reviews infra plan diff
   and CM dry-run preview together; APPLY(infra) precedes CONFIGURE, which precedes VERIFY.
5. **Drift correlated by component + target_refs** so infra-caused config drift is attributable.
6. **Advisory-vs-proven ranking preserved** in the merged drift view (predictions rank below proven
   divergence).

**End-to-end flow** (phase order matches `SessionState` transitions in
`platform/backend/modules/workflow_engine/state_machine.py`: applying→configuring→verifying→testing,
and the node registrations in `platform/backend/modules/workflow_engine/orchestrator.py`):

```
CLARIFY ──► composite spec { components[] }
   │
   ▼
diagram gate ◄── CM-layer annotations (dashed rectangles on targeted hosts)
   │
   ▼
CODER ── per-component invocations
   │        ├─ opentofu ─► tofu/*.tf      (named outputs when targeted)
   │        └─ ansible / chef / puppet ─► cm/<id>/*
   ▼
validate ── "tofu" stage + "cm:<id>" pseudo-stages ─► tool-correct repair routing
   ▼
contract:outputs ── tfstate outputs ─► targets.selector   (pseudo-stage; NO TofuRunner)
   ▼
combined human review ── infra plan diff + CM dry-run preview ─► ONE approval
   │            (POST /plan/approve writes metadata.composite_approval)
   ▼
APPLY (infra) ──► inventory built from tfstate outputs ──► CONFIGURE (converge)
   ▼
VERIFY (look-only) ──► drift events keyed by component_id + target_refs
   ▼
Drift Inbox ── component groups + causal annotations ──► ordered remediation chain
                                  (infra fix/re-place ─► re-converge ─► re-verify)
```

---

## 2. Composite spec schema & tool resolution

**Schema.** A composite spec adds a `components[]` array; each entry matches `SpecComponent` in
`platform/frontend/pipeline/compositeSpec.ts` (fields: `id`, `tool`, `resources`, `intent`,
`targets`):

```json
{
  "components": [
    { "id": "infra", "tool": "opentofu", "resources": ["...existing resource schema..."] },
    { "id": "webcfg", "tool": "ansible",
      "intent": "install & enable nginx serving /var/www/index.html on all ec2 instances",
      "targets": { "from_component": "infra", "selector": "aws_instance.web" } }
  ]
}
```

**Backend surface** — `platform/backend/services/spec_components.py`:

- `normalize_spec` — defensive normalization of `components[]`.
- `legacy_projection` — backward compatibility: a spec WITHOUT `components` projects as a single
  infra component; old sessions, recipes, and tests keep working byte-for-byte.
- `has_cm_component`, `is_composite_spec` — the predicates every gate consults.
- `resolve_cm_tool` — the CM component's declared tool BEATS the project election
  (locked decision #2).
- `primary_cm_component_id`, `coder_spec_text` — dispatch helpers for the coder loop (§3).
- `CM_TOOLS` — the tuple `("ansible", "chef", "puppet")`, mirrored by `SpecCmTool` on the frontend.

**Fail-loud gate.** `_enforce_cm_tool_gate` in `platform/backend/routers/workflow.py` raises HTTP 409
with `error_code="CM_TOOL_REQUIRED"` BEFORE any state transition or Celery dispatch when a CM
component exists and `projects.cm_tool='none'`. It reuses `routers.pipeline._resolve_project_cm_tool`
for the election read. The pipeline must never degrade a mixed deploy to provisioning-only.

**Diagram-gate awareness** (P0.2, `1078299`). `component_plan_text` (in `spec_components.py`) feeds
the CM-layer prompt block in `platform/backend/services/diagram_context.py`;
`platform/backend/services/diagram_sidecar.py` adds `_cm_layer_instructions` — CM stacks are drawn as
dashed rectangles annotated `<tool>: <short intent>` on targeted hosts, NEVER as cloud-service icons.
Legacy (non-composite) prompts stay byte-identical.

---

## 3. Per-component codegen (P1.1, `0178fc3`)

`platform/backend/services/coder_prompt_packs.py` defines four tool packs
(`SYSTEM_PROMPTS_BY_TOOL`: opentofu/ansible/chef/puppet) served through
`get_system_prompt(tool, require_named_outputs=...)`, plus:

- `build_component_user_prompt` — per-component instruction stream; files are tagged by component.
- `is_hcl_filename` — HCL salvage/dedup passes run on `.tf` files ONLY.
- `sanitize_relative_filename` — artifact names stay workspace-relative and safe.
- `component_namespace` — infra lands under `tofu/`, CM under `cm/<id>/`, so artifact keys stay
  namespaced per component.

The dispatch loop in `platform/backend/celery_worker.py` imports `component_namespace` and invokes
the coder once per component. The resume probe helper `_workspace_has_tofu_code` documents the
"root OR `tofu/`" workspace layout (composite sessions namespace infra under `tofu/`).

**Rule.** Two languages are never merged into one prompt or one validator pass (locked decision #1).

---

## 4. Validation & repair routing (P1.2, `4e10dfd`)

`platform/backend/services/component_validator.py` exposes `validate_component` returning
`ComponentCheckResult` records. Per-tool checkers: `_check_ansible`
(`ansible-playbook --syntax-check`), `_check_chef`, `_check_puppet`, with
`_chef_ruby_fallback` degrading chef validation to per-file `ruby -c` (SYNTAX-ONLY, disclosed).
Honesty note: real convergence is NOT used for validation — e.g. `chef-client --why-run` is
deliberately excluded.

Composite sessions add `cm:<id>` validating pseudo-stages alongside the shared `tofu` stage;
repair routing for a failed `cm:<id>` stage is tool-correct in
`platform/backend/modules/workflow_engine/orchestrator.py` (each component's diagnostics go back to
that component's own prompt pack, never to a generic retry).

---

## 5. Combined review gate & automatic apply ordering (P2.1, `6e578b4`)

**CM dry-run preview.** `platform/backend/services/config_preview.py` — `generate_preview`,
`cached_preview`, `inputs_digest` — runs the CM content as a dry-run against sandbox containers using
container-native profiles resolved from `platform/backend/services/cm_sim_profiles.py`. Status labels
go through `_honest_status`: simulated results are labeled as simulated, never passed off as proof.

**Gate.** `platform/backend/human_loop/approval_service.py` — `_composite_probe`, invoked inside
`check_apply_gate`: composite sessions require BOTH halves' matching stamps, written as
`metadata.composite_approval` by `POST /plan/approve` (plan digest = current plan sha, preview digest
= current cached preview, inputs digest = current workspace). Non-composite sessions — and sessions
whose job cannot be read (logged loudly, treated as non-composite) — degrade to legacy behavior; the
probe never raises.

**Graph legs.** The orchestrator registers `configuring` and `verifying` nodes via
`_make_cm_leg_node("converge")` / `_make_cm_leg_node("verify")`; `SessionState.CONFIGURING` and
`SessionState.VERIFYING` plus the transitions applying→configuring→verifying→testing live in
`platform/backend/modules/workflow_engine/state_machine.py` (legacy flat sessions still go
applying→testing directly).

**Convergence runs GENERATED content.** `platform/backend/agents/cm_stage_agent.py` —
`run_cm_stage`, `CmStageAgent`, `_provision_generated_playbook` — converges the playbook the coder
just generated (no Gitea playbook needed for composite sessions); failures are reported honestly,
never silently skipped.

**Ordering.** APPLY(infra) → inventory built from tfstate → CONFIGURE → VERIFY happens automatically
when components span both tool classes. `platform/backend/agents/apply_agent.py` resolves the CM tool
via `resolve_cm_tool` (imported from `services.spec_components`) — the composite component wins over
the static project election.

---

## 6. Output contract: tfstate outputs → inventory (P3.1, `882b57f`)

`platform/backend/services/output_contract.py` — `check_output_contract`, `parse_output_blocks`,
`discover_tf_files`, `resolve_selector`, `ContractViolation`, `ContractCheckResult` — enforces locked
decision #3: the ONLY provisioning↔CM handoff is named tfstate outputs resolving to inventory hosts.

- Enforced as the `CONTRACT_OUTPUTS_STAGE = "contract:outputs"` pseudo-stage in the orchestrator
  (NO TofuRunner involved). It is appended only when ≥1 CM component carries `targets`.
- When a configure component targets infra resources, the opentofu prompt pack is requested with
  `require_named_outputs=True` — the coder must emit named outputs (e.g. `web_public_ips`,
  `instance_ids`).
- The gate fails if a component's `targets.selector` resolves to zero outputs. Addresses are never
  invented — the `platform/backend/services/cm_inventory.py` rules carry forward.

---

## 7. Frontend UX (P2.2, `5cb2392`; P5.1, `da4aa1b`)

Parsing/projection — `platform/frontend/pipeline/compositeSpec.ts`: `parseSpecObject`,
`parseSpecPayload`, `isCompositeSpec`, `splitComponents`, `primaryCmTool`.

Review & execution surfaces:

- `platform/frontend/pipeline/CompositeSpecCards.tsx` — Provisioning/Configuration cards with tool
  badges, rendered inside `platform/frontend/pipeline/InlineReviewPanel.tsx` for composite specs.
- `platform/frontend/pipeline/ConfigPreviewPanel.tsx` — the CM dry-run preview, mounted beside the
  plan drawer by `platform/frontend/ui/MonacoWorkspacePanel.tsx` (`review_mode === 'composite'`
  handling lives there too).
- `platform/frontend/pipeline/PipelineRail.tsx` — dual-track timeline (infra lane + CM lane) when
  tracks were supplied and the pipeline has CM phases.
- `platform/frontend/ui/SimulatedWatermarkBadge.tsx` — SIMULATED watermark shown on BOTH halves
  (locked honesty rule).

Election UX (P5.1) — `platform/frontend/pipeline/CmToolElectionHint.tsx` plus
`platform/frontend/settings/CmSettingsPanel.tsx`: the project `cm_tool` setting is the DEFAULT; a
mixed request surfaces an election hint, never a hard blocker (the hard 409 stays server-side, §2).

Drift inbox — `platform/frontend/pages/DriftInbox.tsx` fed by
`platform/frontend/services/driftService.ts`, routed as `cm-drift` in `platform/frontend/App.tsx`.

---

## 8. Drift correlation (P4.1, `3e09634`; P4.2, `4a44ab2`)

**Schema.** Migration `platform/backend/migrations/versions/059_drift_event_correlation.py` adds
nullable `drift_events.component_id` VARCHAR (with a PARTIAL index `WHERE component_id IS NOT NULL`
— the inbox groups by equality on it) and `target_refs` JSONB (deliberately NO index: no query
pattern exists yet). Old rows are unaffected.

**Population.** `platform/backend/services/cm_inventory.py` — `build_target_refs` derives the
canonical host mapping (the infra resource addresses whose outputs fed the event's host list). The
mapping is recorded with the event via `record_events_for_cm_run` in
`platform/backend/services/drift/cm_events.py` (`component_id` + `target_refs` columns).

**Merged view.** `platform/backend/services/drift/inbox.py` — `build_component_groups` (component-
grouped inbox), `derive_causal_annotations` (the "config drift caused by infra drift" annotation),
`infra_address_matches`. Wired in `platform/backend/routers/drift.py` (`GET /api/drift/events`:
grouping + causal-candidate fetch, tenancy-scoped). The `advisory_only` ranking is preserved in the
merged view: why-run predictions rank BELOW proven divergence (locked decision #6).

---

## 9. Ordered remediation chain (P4.3, `50ff30a`)

`platform/backend/services/remediation/chain_executor.py`:

- `plan_chain` — derives the ordered chain BEFORE any write and degrades honestly (returns `None`
  for single-lane cases; derivation never breaks today's behavior).
- `execute_chain` — infra fix/re-place → CM re-converge → re-verify, behind ONE approval, each step
  independently rollback-able. Audit entries land under `resource_type='remediation_chain'`; chain
  identity is a uuid4 hex minted at approval time.

Opt-in surface — `platform/backend/routers/approvals.py`: the `ordered_chain` request flag plus
`chain_plan` / `chain_id` in the response. The chain NEVER consumes or duplicates the pre_apply
triad captured by the infra step.

---

## 10. Known limitations (honesty section)

Recorded as of ship time (see the Status header commit range); revisit if later phases change them.

1. **Risk-2 (flagged for E2E).** TofuRunner runs stages at the session root while composite infra
   lives under `tofu/` — recursive load covers the code; the backend-wiring guard checks the root
   `iacgenie_backend.gen.tf` literal in `platform/backend/services/tofu_runner.py`. Anyone testing
   `/generator` stages on a composite session should know this asymmetry exists.
2. **CM-step undo has no triad machinery.** The rollback triad is tofu-side only; chain CM steps
   rely on re-convergence semantics, documented in `chain_executor.py`.
3. **Auto-approve lane stays single-lane.** Composite sessions always require the human combined
   review (`_composite_probe` in `check_apply_gate`); nothing short-circuits it.
4. **Chain-status endpoint deferred.** Chain progress is observable via audits and run rows only
   (`resource_type='remediation_chain'`, `cm_runs.mechanism`); no dedicated status API yet.
5. **Non-goals carried from the master plan:** multi-cloud mixed prompts; any LLM in the deploy
   path; chef/puppet parity depth at launch (ansible first — chef validation can degrade to
   syntax-only, §4).

---

## Appendix A — Evidence map

| Card | Commit | Key files | Representative tests |
|---|---|---|---|
| P0.1 schema | `c071e19` | `platform/backend/services/spec_components.py`, `platform/frontend/pipeline/compositeSpec.ts` | `platform/backend/tests/unit/test_spec_components.py`, `platform/backend/tests/unit/test_spec_approval_gate.py` |
| P0.2 diagram | `1078299` | `platform/backend/services/diagram_context.py`, `platform/backend/services/diagram_sidecar.py` | `platform/backend/tests/unit/test_diagram_prompt_rules.py`, `platform/backend/tests/unit/test_diagram_coder_wiring.py` |
| P1.1 coder | `0178fc3` | `platform/backend/services/coder_prompt_packs.py`, `platform/backend/celery_worker.py` | `platform/backend/tests/unit/test_per_component_coder.py`, `platform/backend/tests/unit/test_coder_prompt_packs.py` |
| P1.2 validate | `4e10dfd` | `platform/backend/services/component_validator.py`, `platform/backend/modules/workflow_engine/orchestrator.py` | `platform/backend/tests/unit/test_component_validator.py`, `platform/backend/tests/unit/test_cm_validate_stage.py` |
| P2.1 gates | `6e578b4` | `platform/backend/services/config_preview.py`, `platform/backend/human_loop/approval_service.py`, `platform/backend/agents/cm_stage_agent.py`, `platform/backend/modules/workflow_engine/state_machine.py` | `platform/backend/tests/unit/test_composite_review_gate.py`, `platform/backend/tests/unit/test_composite_apply_ordering.py`, `platform/backend/tests/unit/test_orchestrator_cm_legs.py` |
| P2.2 frontend | `5cb2392` | `platform/frontend/pipeline/CompositeSpecCards.tsx`, `platform/frontend/pipeline/ConfigPreviewPanel.tsx`, `platform/frontend/pipeline/PipelineRail.tsx` | `platform/frontend/tests/ConfigPreviewPanel.test.tsx`, `platform/frontend/tests/PipelineRail.dualTrack.test.tsx` |
| P3.1 contract | `882b57f` | `platform/backend/services/output_contract.py`, `platform/backend/modules/workflow_engine/orchestrator.py` | `platform/backend/tests/unit/test_output_contract.py`, `platform/backend/tests/unit/test_contract_stage.py` |
| P4.1 correlation | `3e09634` | `platform/backend/migrations/versions/059_drift_event_correlation.py`, `platform/backend/services/cm_inventory.py`, `platform/backend/services/drift/cm_events.py` | `platform/backend/tests/unit/test_drift_cm_recording.py`, `platform/backend/tests/unit/test_cm_inventory.py` |
| P4.2 inbox | `4a44ab2` | `platform/backend/services/drift/inbox.py`, `platform/backend/routers/drift.py`, `platform/frontend/pages/DriftInbox.tsx` | `platform/backend/tests/unit/test_drift_inbox_grouping.py`, `platform/frontend/tests/DriftInbox.test.tsx` |
| P4.3 chain | `50ff30a` | `platform/backend/services/remediation/chain_executor.py`, `platform/backend/routers/approvals.py` | `platform/backend/tests/unit/test_remediation_chain.py` |
| P5.1 election | `da4aa1b` | `platform/frontend/pipeline/CmToolElectionHint.tsx`, `platform/frontend/settings/CmSettingsPanel.tsx` | `platform/frontend/tests/CmToolElectionHint.test.tsx`, `platform/frontend/tests/GeneratorUI.cmElectionHint.test.tsx` |
