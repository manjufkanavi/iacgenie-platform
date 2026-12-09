# G1/G2 Gates — deterministic judgement for the Guarded Remediation Loop

EVOLUTION-PLAN **F7.4** (with the F7.12 policies-repo bootstrap). Every AI-proposed
(or human) infrastructure change passes ordered, deterministic gates before a human
ever sees an Approve button. Gates never improvise: each verdict is folded from tool
output, and every denial carries an explainable reason.

## Code map

| Piece | Location |
|---|---|
| Engine (sync-pure, API + Celery share it) | `platform/backend/services/gates/` |
| G1 syntax/format checks | `services/gates/syntax_g1.py` |
| G2 policy checks (conftest/trivy/checkov) | `services/gates/policy_g2.py` |
| Tool launching (container-first, local fallback) | `services/gates/launcher.py`, `executors.py` |
| Policies-repo contract (read-only, versioned) | `services/gates/policies_repo.py` |
| REST surface | `platform/backend/routers/gates.py` (`/api/gates/*`) |
| Celery task | `celery_worker.gate_run` |
| Policy bundle (SEPARATE repo seed) | `iacgenie-policies/` (repo root) |
| Tests | `tests/unit/test_gates.py` (hermetic), `tests/unit/test_gates_integration.py` (`-m slow`, real docker) |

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
  independently of our bundle — different rule base, same target. `checkov` is wired
  and will activate the moment it is baked into the runner images (follow-up card);
  until then it SKIPs with the gap named in the reason.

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
* `GET /api/gates/policies/status` — bundle version/HEAD, selection rules, governance
  statement (mirrors the design's `GET /api/remediation/policies/status`).
* Celery: `celery_worker.gate_run(workspace_path, severity, category, bundle, kinds)`
  — side-effect-free, retried on transient faults (cm_verify doctrine).

Persistence of gate results onto proposals (`gate_results`) belongs to the F7.3
proposal flow; this engine is deliberately stateless so all three callers share one
implementation.

## Operating notes

* Runner images: gates use `iacgenie-runner-base` (tofu/conftest/trivy),
  `iacgenie-runner-cm-ansible`, `iacgenie-runner-cm-puppet` — pins in
  `infra/runner-images/versions.env`, built by `scripts/build-runner-images.sh`.
* Timeouts: `GATE_TIMEOUT_{FMT,VALIDATE,ANSIBLE,PUPPET,CONFTEST,TRIVY,CHECKOV}_S`.
* Dev machines without docker fall back to host binaries (`tofu`/`conftest`/`trivy`
  on PATH); disable with `IACGENIE_GATES_ALLOW_LOCAL=0`.
* Provisioning gaps (ansible-lint, checkov) are **disclosed, never hidden**: they
  produce SKIP/WARN-downgrade results that name the missing tool and the fix.