# `ee/` — Enterprise Edition (source-available)

> **STATUS: SCAFFOLD ONLY (card F9.5).** This tree deliberately contains **policy
> and placeholders and no production code**. Nothing has been moved here yet — the
> open-core split lands the boundary first and the code follows only when a real
> enterprise capability earns the trip. No vaporware: an empty, well-described
> directory beats a stub pretending to be a product.

Everything under this directory is licensed under the **Business Source License
1.1** ([`ee/LICENSE`](LICENSE)) — *not* under the MPL-2.0 that governs the rest of
the repository. Each release converts to **MPL-2.0** at its Change Date, so the
enterprise tier eventually rejoins the commons rather than dying in a drawer.

Positioning, editions and contribution terms: [`docs/OPEN-CORE.md`](../docs/OPEN-CORE.md).

---

## 1. Occupants policy — what is allowed to live here

A capability belongs in `ee/` only when **all** of the following hold:

1. **It is genuinely enterprise-grade differentiation**, not a feature someone
   happened to build last: cross-org governance at scale, regulated-industry
   connectors, fleet-scale operations, contractual SLAs.
2. **Someone pays for it.** There is a named prospect, design partner or signed
   agreement — or a written decision that this is a deliberate revenue bet.
3. **The Community edition is complete and sane without it.** Removing it must not
   leave a hole, a warning banner over a broken flow, or a degraded core.
4. **It can degrade gracefully.** The core never crashes, hangs or loses data when
   the EE module is absent, unentitled or mid-upgrade.
5. **It does not fork the core.** EE code extends through the seams the core
   already exposes (protocols, registries, plugins, decorators) — never by copying
   a core module and editing it. Two divergent implementations of the same thing
   is the failure mode this whole exercise exists to avoid.

Conversely, these **must never** land here: bug fixes, security patches, general
performance work, or anything the Community edition needs to function correctly.
Those are core work, always, under MPL-2.0.

## 2. Hard invariant — dependency direction

```
core  ──✗──▶  ee          FORBIDDEN (no core module may import from ee)
ee    ──✓──▶  core        allowed (EE builds on core protocols/registries)
```

* Core code resolves EE capabilities **lazily and optionally**: probe for the
  plugin, and behave normally when it is missing.
* Entitlement comes from the F9.4 grant machinery, not from a build flag: a grant
  carries `edition` and a `features` list (see
  [`platform/docs/LICENSING.md`](../platform/docs/LICENSING.md)). An unentitled
  installation sees the capability as absent, never as an error.
* No `try: import ee` wrapped around a core code path that assumes success. If the
  import can fail, the fallback path must be the supported one.

## 3. Intended residents (placeholders today)

| Path | Intended occupants | Status |
|------|--------------------|--------|
| [`rbac/`](rbac/README.md) | Advanced RBAC-override extras: cross-org role inheritance, break-glass elevation with approval trails, custom ability packs | Empty — policy only |
| [`saml/`](saml/README.md) | SAML connector extras beyond the core Keycloak/OIDC path: enterprise IdP quirks, attribute mapping packs, metadata federation | Empty — policy only |
| [`support/`](support/README.md) | Support features: diagnostics bundles, escalation tooling, fleet health collectors | Empty — policy only |

Candidate backlog — discussed, **deliberately not residents yet**: marketplace/
gallery publishing (P5.6), dedicated-database hybrid tenancy (P5.8). They graduate
into `ee/` only when a customer asks loudly enough to justify maintenance.

P5.6 note: the CORE gallery shipped complete without publishing (MPL-2.0). Its
promotable half is already fenced behind a seam —
`platform/backend/services/recipe_marketplace.py` defines the
`RecipePublishSink` protocol plus `set_publish_sink()` registration; the
moderation flow calls `notify_approved()` exactly once per approved public
recipe, and with no sink registered it is a logged no-op. An EE marketplace
module would implement the protocol and register itself at bootstrap — no core
edit required. The sink receives the renderable recipe (schema + template
pointer), not the browsing projection. Behaviour and the surrounding gallery
rules: `platform/docs/RECIPE-GALLERY.md`.

**SCIM 2.0 provisioning (P5.4) shipped in the CORE instead** (`platform/backend/
scim/` + `routers/scim.py`, MPL-2.0): a self-hosted install must be able to answer
"who is in my tenant?" without paying anybody. It is nonetheless written as a
promotion candidate — framework-free package, injected collaborators, one tenant
rule — so moving it here later is a directory move plus two re-pointed imports.
See `platform/docs/SCIM-PROVISIONING.md` §8 and `docs/OPEN-CORE.md`.

## 4. House rules for whoever fills these in

* **License header on every file.** Python `# SPDX-License-Identifier: BUSL-1.1`,
  TypeScript `// SPDX-License-Identifier: BUSL-1.1`. Apply mechanically:

  ```bash
  python3 scripts/licensing/add_headers.py --identifier BUSL-1.1 ee
  ```

  (The core sweep uses the default `MPL-2.0` identifier.)
* **Tests travel with the code.** EE tests live beside the EE area
  (`ee/<area>/tests/`) and are invoked explicitly — `platform/backend/pytest.ini`
  sets `testpaths = tests`, so EE suites are never picked up accidentally by a
  community run. Add a companion core-side test proving graceful degradation when
  the EE area is absent.
* **Version in lockstep with the core.** EE releases track the core minor version;
  the compatibility matrix in [`docs/VERSION-COMPAT.md`](../docs/VERSION-COMPAT.md)
  is updated alongside.
* **Document the entitlement.** New feature identifiers go in the grant `features`
  list and in `docs/OPEN-CORE.md`'s edition table in the same change.
* **Nothing moves out of the core silently.** Demoting a Community capability into
  `ee/` is a breaking change: it needs a migration note, a changelog entry and a
  deprecation window first.

## 5. Contribution terms

Enterprise-edition code is **commercial**. Patches to `ee/` are accepted only
under a signed commercial agreement with the Licensor; unsolicited community
patches to this tree will be declined (they cannot be relicensed consistently
with BUSL-1.1). Everyone is welcome to contribute to the **core** — that is the
MPL-2.0 tree, governed by the DCO sign-off described in
[`CONTRIBUTING.md`](../CONTRIBUTING.md).

`ee/LICENSE` reproduces the official Business Source License 1.1 text; it is
supplied AS-IS, carries no warranty, and is not legal advice — route real
licensing questions through counsel.
