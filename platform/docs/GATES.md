# G1/G2/G3 Gates — deterministic judgement for the Guarded Remediation Loop

EVOLUTION-PLAN **F7.4** (with the F7.12 policies-repo bootstrap) plus **F7.5**, the
semantic plan check. Every AI-proposed (or human) infrastructure change passes
ordered, deterministic gates before a human ever sees an Approve button. Gates never
improvise: each verdict is folded from tool output, and every denial carries an
explainable reason.

## Code map

| Piece | Location |
|---|---|
| Engine (sync-pure, API + Celery share it) | `platform/backend/services/gates/` |
| G1 syntax/format checks | `services/gates/syntax_g1.py` |
| G2 policy checks (conftest/trivy/checkov) | `services/gates/policy_g2.py` |
| G3 semantic plan check (ephemeral clone + `tofu plan`) | `services/gates/semantic_g3.py` |
| Tool launching (container-first, local fallback) | `services/gates/launcher.py`, `executors.py` |
| Policies-repo contract (read-only, versioned) | `services/gates/policies_repo.py` |
| REST surface | `platform/backend/routers/gates.py` (`/api/gates/*`) |
| Celery task | `celery_worker.gate_run` |
| Policy bundle (SEPARATE repo seed) | `iacgenie-policies/` (repo root) |
| Tests | `tests/unit/test_gates.py` (hermetic), `tests/unit/test_gates_g3.py` (hermetic G3), `tests/unit/test_gates_integration.py` (`-m slow`, real docker) |

## G1 — Syntax & format

Detected per workspace (`.tf` → tofu, playbook-shaped YAML → ansible, `.pp`/Puppetfile →
puppet) or forced via the `kinds` parameter.

| Check | Vector | Notes |
|---|---|---|
| `tofu_fmt` | `tofu fmt -check -diff -recursive` | offending files become named reasons |
| `tofu_validate` | `tofu init -backend=false` + `tofu validate` | init failure is CLASSIFIED: environmental (provider download, registry unreachable) ⇒ **ERROR** (inconclusive, fails closed); defective config ⇒ **FAIL** |
| `ansible_lint` | `ansible-lint --offline` in the cm-ansible image | lint binary not provisioned yet ⇒ **loud, disclosed degradation** to `ansible-playbook --syntax-check` (meta.mode records it) |
| `puppet_syntax` | `puppet parser validate` in the cm-puppet image | missing image ⇒ honest SKIP with build hint |

## G2 — Policy (the separate policies repo)

* **Source of truth:** the `iacgenie-policies` repository — separate repo, separate
  owners. The platform has **no write path** to it; gate containers mount it `:ro`.
  Agents cannot edit the rules they are judged by. Resolution:
  `$IACGENIE_POLICIES_DIR` → bootstrap seed `<repo_root>/iacgenie-policies`.
* **Bundles:** `baseline` judges EVERY proposal; `strict` is selected automatically
  for **security-severity drift** (`severity ∈ {high, critical}` or `category =
  security`) or by explicit override (`bundle`, `$IACGENIE_POLICY_BUNDLE`).
  Baseline: encryption floor, sensitive-port public ingress, tagging advisories,
  region allow-list. Strict adds: ALL public ingress denied, Name+Environment tags
  required, IMDSv2 mandated, no public S3 ACLs, no public RDS.
* **conftest/OPA:** all `*.tf` files are concatenated into one synthesised
  `combined.tf` (conftest's own `--combine` wraps documents as raw `{path, contents}`
  pairs on the pinned build — text synthesis gives the hcl2 parser one coherent
  document and makes cross-file references resolvable). Judged with
  `--namespace 'iacgenie.*' -o json`; Rego v1 syntax required (no `strings` module on
  the pinned OPA — top-level builtins only).
* **Cross-checks:** `trivy config` (HIGH/CRITICAL ⇒ FAIL, MEDIUM ⇒ WARN) runs
  independently of our bundle — different rule base, same target. `checkov` (3.4.14) IS baked into `iacgenie-runner-base:1.0.0` and executes live
  (verified by the P0 spike, `docs/SPIKE-P0-SCANNER-PROVISIONING.md`); the
  missing-binary SKIP branch is defensive only and fires solely when the resolved
  image genuinely lacks the tool.

## G3 — Semantic plan check (F7.5)

G1 asks *"does it compile?"*, G2 asks *"is it allowed?"*, G3 asks **"what would this
actually do?"**. It is OPT-IN (`run_gates(..., include_g3=True)`,
`celery_worker.gate_run(..., include_g3=True)`, `POST /api/gates/g3`) because it spends
a real `tofu plan` — minutes of runner compute, not a lint pass.

**Ephemeral workspace.** The candidate tree is cloned into `mkdtemp(iacgenie-g3-*)`
(pin the parent with `IACGENIE_G3_TMPROOT`) and the SOURCE IS NEVER TOUCHED. The clone
drops `.terraform/`, `.git/`, `*.tfstate*` and `tfplan*`; the directory is `rmtree`d in
a `finally`, so a crashed judgement cannot leak provider caches or stray state. A
supplied `diff` is written into the clone as `.g3-patch.diff` and applied there —
`git apply --whitespace=nowarn`, retrying once with `patch -p1 -i` when git refuses.
Both refusing ⇒ **FAIL** `g3_patch_failed` with the merged output tail: a proposal that
cannot even be applied is inconclusive, never "clean".

| Step | Vector | Failure mapping |
|---|---|---|
| patch | `git apply` → `patch -p1` | both fail ⇒ **FAIL** `g3_patch_failed` |
| init | `tofu init -backend=false -input=false -no-color` | environmental wording ⇒ **ERROR** `g3_init_environmental`; defective config ⇒ **FAIL** `g3_init_defective` |
| plan | `tofu plan -detailed-exitcode -input=false -no-color -out tfplan.g3.bin` | exit `0` = no changes, `2` = changes present; anything else (incl. timeout) ⇒ **ERROR** `g3_plan_error` |
| show | `tofu show -json tfplan.g3.bin` | undecodable / non-object ⇒ **ERROR** `g3_show_unparseable` |

Exit `0` still writes a plan file, so `show` runs for both `0` and `2`.

**Three-way classification** (precedence is destructive-FIRST — a plan that merely
*also* adds something is still dangerous):

| Condition | `classification` | Verdict |
|---|---|---|
| any `delete`, or a `delete`+`create` pair on one address (**replace**) | `introduces_destroys` | **FAIL** `g3_destroy_hard_stop`, or **WARN** `g3_destroys_admin_confirmed` when confirmed |
| else any `add`/`create`/`update` | `converges_to_code` | **PASS** `g3_converges_to_code` |
| else (empty, `no-op`, `read` only) | `no_effect` | **PASS** `g3_no_changes` |

Action vocabulary mirrors `services/plan_pipeline.py` (legacy `add` **and** modern
OpenTofu `create`), so gates and the proposal pipeline can never disagree about what an
addition is. Counts land in `meta.classification.counts`; `destroyed_addresses` and
`changed_addresses` (capped at 200) travel with it.

**Destroy hard stop + typed confirmation.** Destroying resources is never implicit.
Without acknowledgement the gate returns **FAIL** naming up to 20 addresses then
`...and N more`. Acknowledgement is a TYPED PHRASE, matched case-sensitively after
trimming:

```
APPLY CHANGES THAT DESTROY RESOURCES
```

Submitted by an **admin-tier** caller (`ADMIN_ROLES = {admin, owner}`, checked against
the JWT `role` claim) it downgrades the gate to a **disclosed WARN** — acknowledgement
records that a human accepted the blast radius; it does NOT authorise the apply, which
stays with the F7.8 approval flow. A malformed phrase answers **422** quoting the exact
phrase and a non-admin answering with one gets **403** — both BEFORE any runner compute
is spent. Supplying no confirmation at all still returns **200** carrying the FAIL
report: the hard stop *is* the response.

**Cost delta — honesty over arithmetic.** `meta.classification.cost_delta` stays
`estimated: false` unless EVERY affected resource type maps to a rate in
`services/pricing/levers.py` (currently EC2 instances, NAT gateways, EBS volumes; the
sizing must come from the plan itself). Anything else — unmapped type, missing size,
broken pricing package — yields `estimated: false` plus a concrete
`unavailable_reason`. When it does estimate, `basis` labels the figure a **lower bound**
(recurring charges only). Estimating is wrapped end-to-end: it can decline, it can
never raise, and it never invents a number.

**Empty-state limitation is disclosed.** Planning without a `state_file` runs against
EMPTY state, so every pre-existing resource reads as a creation and destroys are
systematically UNDER-detected. The report therefore always carries the advisory reason
`g3_empty_state_plan` and `meta.state_source = "none"`. Pass a tfstate snapshot to make
the destroy analysis mean something.

**Fail-closed corners.** No `*.tf` in the workspace ⇒ **SKIP** `g3_no_tofu_artefacts`.
`tofu` unlaunchable (no image, no binary) ⇒ **SKIP** `g3_tool_unavailable` naming the
gap. An unexpected exception ⇒ **ERROR** `g3_internal_error`; a crashed gate has proved
nothing and must never read as clearance.

## Verdict semantics (fail-closed)

`FAIL` > `ERROR` > `WARN` > `SKIP` ≈ `PASS` when folding checks into a gate:

* any FAIL ⇒ gate FAIL (denials listed verbatim from tool output);
* any ERROR ⇒ gate ERROR — inconclusive **blocks**; nothing ever fakes a PASS;
* SKIP is neutral: a gate that ran real checks is judged by them; the skipped
  tooling is disclosed per-check (and in the UI checklist);
* every check records `exit_code`, `duration_ms`, `output_tail` and (for G2)
  `bundle`, `bundle_version`, `policies_git_head` — verdicts are reproducible.

## API

* `POST /api/gates/run` — body `{workspace_path, kinds?, severity?, category?, bundle?}`;
  workspace confined to `$IACGENIE_GATE_WORKSPACE_ROOTS` (defaults: CM sandbox root +
  repo `tmp/`). Returns `{overall_verdict, gates[{checks[reasons]}], policies, requested}`.
* `POST /api/gates/g3` — body `{workspace_path, diff?, state_file?, destroy_confirmation?}`;
  `diff` is applied inside the ephemeral clone before planning, `state_file` is confined
  like the workspace (403 when it escapes the roots) and staged as `terraform.tfstate`.
  Returns `{overall_verdict, gates[], classification, requested}` — `requested` echoes
  WHICH inputs arrived, never the confirmation text.
* `GET /api/gates/policies/status` — bundle version/HEAD, selection rules, governance
  statement (mirrors the design's `GET /api/remediation/policies/status`).
* Celery: `celery_worker.gate_run(workspace_path, severity, category, bundle, kinds,
  include_g3, destroy_confirmed)` — side-effect-free, retried on transient faults
  (cm_verify doctrine).

Persistence of gate results onto proposals (`gate_results`) belongs to the F7.3
proposal flow; this engine is deliberately stateless so all three callers share one
implementation.

## Operating notes

* Runner images: gates use `iacgenie-runner-base` (tofu/conftest/trivy),
  `iacgenie-runner-cm-ansible`, `iacgenie-runner-cm-puppet` — pins in
  `infra/runner-images/versions.env`, built by `scripts/build-runner-images.sh`.
* Timeouts: `GATE_TIMEOUT_{FMT,VALIDATE,ANSIBLE,PUPPET,CONFTEST,TRIVY,CHECKOV}_S`,
  plus `GATE_TIMEOUT_G3_{PATCH,INIT,PLAN,SHOW}_S` (defaults 120/600/900/120 s).
* G3 scratch space: `IACGENIE_G3_TMPROOT` pins where the ephemeral clones are made.
* Dev machines without docker fall back to host binaries (`tofu`/`conftest`/`trivy`
  on PATH); disable with `IACGENIE_GATES_ALLOW_LOCAL=0`.
* Provisioning gaps (ansible-lint; checkov ceased to be one with runner image 1.0.0 — P0 spike) are **disclosed, never hidden**: they
  produce SKIP/WARN-downgrade results that name the missing tool and the fix.