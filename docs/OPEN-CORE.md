# Open-core: how IaCGenie is licensed

Last updated with card **F9.5** (open-core split). Related:
[`CONTRIBUTING.md`](../CONTRIBUTING.md) · [`ee/README.md`](../ee/README.md) ·
[`platform/docs/LICENSING.md`](../platform/docs/LICENSING.md) ·
[`LICENSE`](../LICENSE) (MPL-2.0) · [`ee/LICENSE`](../ee/LICENSE) (BUSL-1.1).

---

## 1. Positioning in one paragraph

IaCGenie is **open-core**. The platform you install, run, modify and ship is the
**core**, licensed under the **Mozilla Public License 2.0** — a permissive-leaning,
file-level copyleft licence chosen to sit alongside the ecosystem it integrates
with (the same posture OpenTofu took for the Terraform fork). A small, explicitly
bounded set of enterprise capabilities lives in [`ee/`](../ee/README.md) under the
**Business Source License 1.1**: readable, auditable, modifiable source-available
code that is *not* freely redistributable as a competing product, and that converts
to MPL-2.0 four years after each release is published.

There is no open-source theatre here: **every capability the Community edition
needs is in the core, under MPL-2.0, permanently.** Nothing is withheld to force a
sale, and nothing in the core stops working when no licence is present.

## 2. Editions

| | **Community** | **Enterprise** |
|---|---|---|
| Source tree | Everything except `ee/` | Adds entitled modules under `ee/` |
| Licence | MPL-2.0 ([`LICENSE`](../LICENSE)) | Core MPL-2.0 + `ee/` BUSL-1.1 ([`ee/LICENSE`](../ee/LICENSE)) |
| Cost | Free | Commercial subscription |
| Activation | None required | Signed grant uploaded offline (Instance-ID bound) |
| Telemetry | None by default | None by default — activation is an offline file upload, never a phone-home |
| Unsupported configurations | — | Same as Community; EE adds capability, not fragility |

**Unactivated is not degraded.** Without a grant the platform reports its state
and warns; hard enforcement (`LICENSE_READ_ONLY_UNTIL_ACTIVATED=true`, mutations →
`403 LICENSING_REQUIRED`) is opt-in and exists only for operators who contractually
need it. Details, lifecycle states (`no_license` → `valid` → `expiring_soon` →
`grace` → `expired`), the 30-day warning window and the 14-day grace period live in
[`platform/docs/LICENSING.md`](../platform/docs/LICENSING.md).

**Distribution is orthogonal to edition.** The offline bundle (images, compose or
Helm manifests, SBOM, signatures) ships the Community edition and can carry an EE
grant for air-gapped sites — see the F9.1/F9.2/F9.10 tooling under `scripts/bundle/`
and `install.sh`.

### What is where — today

Today the split is **boundary only**: `ee/` holds policy and placeholders, and
everything operational lives in the core. Planned residents (RBAC-override extras,
SAML connector extras, support tooling) and the promotion criteria for them are
documented in [`ee/README.md`](../ee/README.md). Of the former candidate backlog,
**SCIM provisioning is now BUILT — and deliberately stays in the core** (card
P5.4): a self-hosted install must be able to answer "who is in my tenant?" without
paying anybody. It ships as a *promotion candidate*: the implementation is a
framework-free package (`platform/backend/scim/`) with a written extraction
boundary, so moving it behind BUSL later is a directory move, not a rewrite. See
[`platform/docs/SCIM-PROVISIONING.md`](../platform/docs/SCIM-PROVISIONING.md) §EE
boundary. Marketplace publishing and dedicated-database hybrid tenancy remain
unbuilt. When a capability graduates, it gains an entry in the grant `features`
list and a row in the table below:

| Capability | Community | Enterprise | Unlock |
|------------|-----------|------------|--------|
| Generation, plans, apply, drift, state, cost estimation | ✅ | ✅ | — |
| Multi-tenancy (organisations, invitations, RLS isolation) | ✅ | ✅ | — |
| Offline bundle install, air-gap operation | ✅ | ✅ | — |
| Advanced RBAC-override extras | ✖ | ✅ | `ee/rbac/` *(planned)* |
| SAML / enterprise IdP connector extras | ✖ | ✅ | `ee/saml/` *(planned)* |
| Fleet support & diagnostics tooling | ✖ | ✅ | `ee/support/` *(planned)* |
| SCIM 2.0 provisioning (`/scim/v2`) | ✅ | ✅ | — *(ships in core; EE promotion candidate)* |

## 3. What each licence actually lets you do

### Core — MPL-2.0

* Use commercially, modify, self-host, embed in products. No arrangement request,
  no approval queue.
* **Copyleft is file-level.** If you modify an MPL-covered file, that file stays
  MPL-2.0 and you must keep its notices and licence text. You may write **new**
  files under whatever terms you like, including proprietary ones, and combine
  them with the core.
* Includes an **express patent grant** from every contributor (MPL-2.0 §3.2) — a
  meaningful protection neither MIT nor BSD offers.
* Redistributing modified source, or shipping compiled/containerised images built
  from it, is fine provided the MPL files remain available and unmodified in
  licence terms.

### Enterprise — BUSL-1.1

* **Source-available, not open source.** You may read, copy, modify and privately
  run it. Production use as part of a commercial product or service requires a
  commercial licence, subject to the Additional Use Grant printed in
  [`ee/LICENSE`](../ee/LICENSE) (internal business use, evaluation and academic
  use are permitted).
* Offering a hosted/managed service whose substance *is* the EE functionality is
  the classic restriction — that is what the commercial agreement buys the
  licensor, and it is why the core stays unrestricted.
* **Time-limited openness.** Each release converts to **MPL-2.0** at its Change
  Date (four years from publication by default). Enterprise code eventually joins
  the commons instead of rotting behind a paywall.
* Every copy and derivative must conspicuously display the licence; portions you
  reasonably judge are not derivative may drop the notice. The licence conveys no
  rights in any trademark or logo of the licensor or its affiliates.

Neither licence is legal advice, and the BUSL text supplies the EE work AS-IS with
no warranties of merchantability, fitness or non-infringement. Consult counsel
before restructuring a business around either text.

## 4. Contribution terms

Short version — full text in [`CONTRIBUTING.md`](../CONTRIBUTING.md):

1. **DCO, not a CLA.** Every commit carries a `Signed-off-by:` trailer certifying
   you have the right to submit it. Copyright remains yours; no assignment, no
   paperwork. Enforced by [`.github/workflows/dco.yml`](../.github/workflows/dco.yml).
2. **Inbound equals outbound.** Contributions to the core arrive under MPL-2.0 and
   are redistributed under MPL-2.0. Mixed-licence dependencies are not acceptable
   in the core tree.
3. **SPDX headers are the machine-readable truth.** `# SPDX-License-Identifier: MPL-2.0`
   for Python, `// SPDX-License-Identifier: MPL-2.0` for TypeScript/JavaScript,
   placed after any shebang and before the module docstring. Applied and verified
   with `make license-headers` / `make license-headers-check`
   ([`scripts/licensing/add_headers.py`](../scripts/licensing/add_headers.py)).
4. **`ee/` is closed to unsolicited patches.** Enterprise code is contributed only
   under a signed commercial agreement; maintaining licence coherence there is not
   possible through a public PR.
5. **Third-party code** enters only under a compatible OSI-approved licence with
   its notice text preserved, and vendored/generated blobs must be labelled as such.

## 5. Trademarks

**No trademark rights are granted by either licence.** "IaCGenie", "IaCGenie
Platform", the project logo and associated marks are reserved by the project;
using them descriptively (e.g. "compatible with IaCGenie", "built on IaCGenie") is
welcome, implying endorsement or official status is not.

Practical consequences:

* A fork must rename the product, the logo, the containers/images and the docs
  titles before distributing anything user-visible. Renaming is cheap; a trademark
  dispute is not.
* Package names on registries, PyPI/npm namespaces and domain names follow the same
  rule — do not squat or imitate.
* Documentation and marketing copy that references the marks belongs to the project;
  factual technical descriptions of interoperability do not.

Questions about permitted use go to the maintainers before you publish, not after.

## 6. Fair questions, answered

**Can I run this in production?** Yes — Community edition, no licence, no signup,
no phone-home. State encryption, secrets management and monitoring are all core.

**Can I sell support or managed services on top of the core?** Yes. Selling expertise,
hosting and hardened deployments of the core is explicitly allowed; the MPL imposes
only file-level obligations on the MPL-covered files themselves.

**Can I take core code into a closed product?** Yes, with MPL duties: keep modified
MPL files under MPL-2.0 with notices intact, and your own new files may stay
proprietary. Do not strip headers or licence texts.

**Will a feature disappear from the Community edition?** Core capabilities are not
demoted into `ee/` silently — that is a breaking change requiring a migration note,
a changelog entry and a deprecation window (rule recorded in
[`ee/README.md`](../ee/README.md)).

**Is the EE code secret?** No. It is in this repository and readable. It is
*source-available*: you may audit it, which is the point — enterprises buy the
licence and the support, not obscurity.

**Does licensing phone home?** Never. Grants are Ed25519-signed files bound to a
locally generated Instance ID and activated by upload; expiry is evaluated locally
(host clock tampering is a documented limitation). Telemetry is strictly opt-in.

## 7. Governance

Maintainers decide what is core and what is EE, and that decision is made in the
open — in issues and design docs, not in a private channel. Disagreements about a
capability's placement are resolved by argument and evidence (who needs it, what
it costs to maintain, what the community loses without it), and the outcome is
recorded here or in [`ee/README.md`](../ee/README.md) so the next reader inherits
the reasoning rather than guessing it.
