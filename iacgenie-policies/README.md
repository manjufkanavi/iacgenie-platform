# iacgenie-policies

**This directory is the bootstrap seed of the SEPARATE, human-owned `iacgenie-policies`
repository referenced by EVOLUTION-PLAN F7 (design §2, §4-G2) and action item F7.12.**

## Governance — why this lives apart from the platform

Guardrail-placement doctrine (EVOLUTION-PLAN F7 research): *the policy bundle lives in
a separate repo with separate owners — an agent optimizing for green pipelines will
edit co-located policies.* Concretely:

1. **Separate repository.** In production this seed is pushed to its own Git remote
   (`iacgenie-policies`) owned by platform administrators / security engineers. The
   IaCGenie application repository and every AI agent identity are deliberately
   WITHOUT write access to it.
2. **Read-only consumption.** The platform gate engine (`platform/backend/services/gates/`)
   only ever *reads* the bundle located at `$IACGENIE_POLICIES_DIR` (default: this
   directory). There is no API, task, or code path that writes, patches, or commits
   policy files. `GET /api/gates/policies/status` reports the bundle version in use.
3. **Baseline applies to everyone.** These rules evaluate EVERY gated proposal,
   human-authored or AI-authored. There is no exemption flag.
4. **Versioning.** `VERSION` is the semver of the bundle; production deployments track
   the policies repo by git tag (`v<VERSION>`). Every gate result records the bundle
   version + git HEAD it was judged against, so a verdict is always reproducible.
5. **Changing rules is a human act.** Edit rego here, bump `VERSION`, add a
   `CHANGELOG.md` entry, tag, and let CI/deployments pick it up. Agents proposing
   infrastructure changes cannot weaken the bundle they are measured by.

## Layout

```
iacgenie-policies/
├── VERSION                      # semver of the bundle (single source of truth)
├── CHANGELOG.md
└── policy/
    ├── baseline/                # default bundle — every proposal is judged against this
    │   ├── encryption.rego          # S3 SSE, EBS encrypted, RDS/RDS-cluster storage encryption
    │   ├── public_ingress.rego      # 0.0.0.0/0 / ::/0 ingress on sensitive ports (deny), other public ingress (warn)
    │   ├── tagging.rego             # taggable resources must carry tags (warn at baseline)
    │   └── region_allowlist.rego    # provider region must be inside the org allow-list
    └── strict/                  # stricter bundle — selected for security-severity drift
        ├── encryption.rego          # same floor as baseline (bundles are self-contained)
        ├── public_ingress.rego      # ANY public ingress is a denial, sensitive ports or not
        ├── tagging.rego             # Name + Environment tags REQUIRED (denial)
        ├── region_allowlist.rego    # same allow-list as baseline
        └── hardening.rego           # IMDSv2 required, no public S3 ACLs, no public RDS
```

Bundles are **self-contained** (strict does not import baseline): each evolves
independently and a broken strict file can never take down baseline judging.

## Rule authoring constraints

- **Rego v1 syntax** (conftest ≥ 0.62 / OPA 1.x): partial-set rules use
  `deny contains msg if { ... }`; the `if` keyword is mandatory.
- Packages live under `iacgenie.baseline.*` / `iacgenie.strict.*`; the gate engine
  selects them with conftest `--namespace 'iacgenie.*'`.
- Messages must be **explainable denials**: name the resource address, the violated
  property, and the corrective action. `msg` strings are shown verbatim in the
  Proposal Card gate checklist (F7.11/F7.13).
- Targets are parsed by conftest's **hcl2 parser** (`conftest test --combine`):
  `input.resource.<type>.<label>[]` holds attribute objects; nested blocks arrive as
  arrays; interpolations/reference strings appear as `"${...}"`. Rules must tolerate
  unresolvable references (emit a warning, never crash).

## Testing the bundle locally

```bash
# inside the pinned runner image (conftest + trivy baked in):
conftest test path/to/workspace --policy policy/baseline --combine -n 'iacgenie.*' -o json
conftest test path/to/workspace --policy policy/strict   --combine -n 'iacgenie.*' -o json
```

The platform runs exactly these vectors (see `platform/docs/GATES.md`).