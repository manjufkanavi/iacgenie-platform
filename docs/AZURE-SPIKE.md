# Spike — Azure support: adapter feasibility, module outline, go/no-go (card P5.3)

**STATUS: DESIGN DOCUMENT ONLY.** This card ships no production code, no Terraform and no
migration. It is a decision document: what an Azure adapter would cost against the seam that
already exists, what it would *not* buy us yet, and in what order it should be scheduled.

Audience: whoever decides whether Azure enters the roadmap, and whoever implements it if the
answer is yes (profile: `iacgenie-product` + a backend reviewer, per the Phase 5 card table).

Companion seams — read these before arguing with anything below:

| Seam | File | Why it matters here |
|---|---|---|
| The contract | `platform/backend/services/cloud_adapters/protocol.py` | Five verbs + `capabilities()`; the docstring's mandate is *"shipping a new class — never editing a router"* |
| Value objects | `platform/backend/services/cloud_adapters/types.py` | `CloudName.AZURE` already exists (`:30`); `ResourceRef` / `PriceQuote` / `DriftDelta` / `CredentialsResult` are stdlib dataclasses |
| Reference impl (partial by design) | `platform/backend/services/cloud_adapters/aws.py` | Shows the honest-degradation pattern: advertise `False`, raise `CloudFeatureNotImplemented`, price `UNKNOWN` |
| Second-cloud precedent | `platform/backend/services/cloud_adapters/gcp.py` (1,144 lines) | The closest thing we have to a blueprint for Azure (P5.1) |
| Registration point | `platform/backend/services/cloud_adapters/registry.py` | Today Azure is *explicitly refused* at `:75-79` with feature ref `F5.6` |
| Discovery endpoint | `platform/backend/routers/clouds.py` (`GET /api/clouds`, `:35`) | Reads the registry only — proving the "no router edit" claim empirically |
| Spec | `platform/docs/EVOLUTION-PLAN.md` §F5 (lines ~197-215) | "AWS depth → GCP → Azure (Entra/RM quirks)"; credential kinds; per-cloud `PriceAdapter` |
| Module contract | `platform/infra/modules/README.md` (`:28`) | "Future `modules/azure/` siblings must satisfy the same shapes" |

---

## 0. Provenance — how to read the claims in this document

Version grids rot and vendor docs lie by omission, so this spike separates the two classes of
statement the way `docs/VERSION-COMPAT.md` §0 does.

| Class | Status | Examples |
|---|---|---|
| **Repo facts** — paths, line anchors, LOC, DDL, runtime behaviour | **VERIFIED** against this tree at execution time (§2, Appendix A) | "`get_cloud_adapter('azure')` raises `CloudFeatureNotImplemented(feature_ref='F5.6')`" |
| **Vendor API shapes** — ARM endpoints, Resource Graph query syntax, Retail Prices `$filter` grammar, Entra token flows, azurerm resource addresses | **UNVERIFIED** — the spike ran offline by mandate; treat as *design intent to confirm in the first hour of implementation*, not as transcribed documentation | "`POST /subscriptions/{sub}/providers/Microsoft.ResourceGraph/resources` returns tags and `location` in one page" |
| **Effort figures** | Estimates with stated assumptions (§8), calibrated against the *actual* GCP landing (P5.1/P5.2 artefacts), not against industry folklore | "GCP adapter + its tests ≈ 2.6k lines ⇒ Azure vertical slice ≈ 0.8×that" |

Anything marked ⚠️ below is a vendor claim that must be confirmed against Microsoft's current
documentation before it becomes code. Nothing in this document was validated by contacting
Azure, and no Azure credential exists anywhere in this repository.

---

## 1. Executive summary

**Recommendation: CONDITIONAL GO for a narrow, read-only "Azure observability" adapter slice;
NO-GO for Azure parity (inventory + drift + modules + generation) until the GCP work proves
itself in the field.**

1. **The seam is real, and Azure fits it.** All five protocol verbs have a plausible Azure
   control-plane answer (§4), and the platform already models Azure structurally: the enum
   member, the Postgres CHECK constraint and both credential kinds shipped long ago
   (`platform/backend/migrations/versions/013_cloud_seams.py:45,48`). Registering Azure is a
   one-branch edit in `registry.py` plus a new module — **zero router edits**, which is the
   property `protocol.py` was written to guarantee.
2. **Cheap half vs expensive half.** Cheap: `regions_list`, `credentials_resolve`,
   `pricing_lookup` (+ its snapshot sync) — three verbs, no new tables, no new migrations,
   ≈8-12 person-days including tests (§8). Expensive: `inventory_list` and `drift_query` at
   *product* quality, because everything outside the adapter that consumes them is AWS-shaped
   today (`services/import_discovery.py`, `services/shadow_infra_detector.py`,
   `services/aws_config_relay.py`) — §6. Most expensive of all: making Azure *useful*, which
   means generated code, and the generator/architect catalog is AWS-only
   (`platform/backend/templates/architect/*`, `services/architect/intent.py:118`,
   `services/architect/ranking.py:70`).
3. **Testing asymmetry is the hidden tax.** We have an AWS emulator (Floci, pinned in
   `.github/workflows/nightly-tofu-compat.yml`) and a skip-gated live-smoke harness for GCP
   (`platform/backend/tests/test_gcp_live_smoke.py`). Azure has **no local emulator**, so an
   Azure adapter is either fixture-recorded or untested-offline — and the isolation/quality
   bars in `WORKSPACE-CONVENTIONS.md` do not bend for a new cloud.
4. **Sequencing.** Land P5.1 (already merged: `2c65aa3 feat(cloud): P5.1 GCP adapter GA`) and
   P5.2 (present in the tree, still untracked — see §2) and let them soak. Schedule the Azure
   slice *after* that soak and ideally adjacent to P5.5 (Slack **& Teams** alert channels),
   because a Teams notification path is the single cheapest credibility win with an Entra-shop
   audience. Detailed staging and gate criteria in §10.

Bottom line numbers: **Slice A ≈ 8-12 person-days**, **Stage 2 (inventory+drift) ≈ 10-17
person-days**, **full Azure parity incl. modules + generation ≈ 7-12 person-weeks**, of which
the adapter is barely a quarter.

---

## 2. State re-derived at execution time

Never trust a previous card's numbering. What was actually measured:

| Fact | Evidence |
|---|---|
| Alembic head is **`045`** (`045_idp_group_mappings.py`); chain linear | `.venv/bin/python -m alembic heads` → `045 (head)` |
| `azure` is a *supported cloud* at the DB level already | `migrations/versions/013_cloud_seams.py:45` — `projects.cloud ∈ ('aws','gcp','azure')` |
| Both Azure credential kinds are already legal | `migrations/versions/013_cloud_seams.py:48` — `'azure_entra_fed', 'azure_sp_secret'`; mirrored in `registry.py:23-33` |
| Registry refuses Azure loudly, with a feature ref | `registry.py:75-79` → `CloudFeatureNotImplemented("F5.6", "Azure adapter is post-GCP roadmap work…")` |
| The seam test **pins** Azure's absence — implementing it means editing that test | `tests/unit/test_cloud_seams.py:83-89` (`parametrize(["azure"])` expects the raise) and `:165-169` (`advertisements["azure"]["available"] is False`) |
| GCP adapter landed as one class + one registry branch | `services/cloud_adapters/gcp.py` (1,144 ln), `registry.py:69-73` |
| Its test debt is comparable to the implementation | `tests/unit/test_gcp_cloud_adapter.py` (905 ln), `tests/unit/test_gcp_pricing.py` (412 ln), `tests/test_gcp_live_smoke.py` (123 ln, skip-gated on env vars) |
| P5.2 GCP modules exist but are **untracked** (previous card in flight) | `git status --porcelain` → `?? platform/infra/modules/gcp-{network,compute,storage,iam,gke}`, `?? .github/workflows/tofu-gcp-modules.yml` |
| No Azure SDK is a declared dependency | `requirements.txt` has `boto3==1.44.20`, `httpx==0.26.0`, `google-generativeai` — no `azure-*`; the venv has none either |
| Yet an Azure credential-validation path already exists (lazily imported, therefore dead in practice) | `routers/cloud_credentials.py:793` `_test_azure()` imports `azure.identity` + `azure.mgmt.resource` inside the function |
| Rotation heuristics already anticipate Azure | `routers/cloud_credentials.py:195` — `{"aws": 90, "azure": 90, "gcp": 365}` |
| Drift-event provenance is unconstrained (an Azure source label needs **no migration**) | `migrations/versions/034_drift_events.py:113` — `source VARCHAR NOT NULL DEFAULT 'tofu'`, no CHECK |
| Pricing snapshots are source-labelled and uniquely keyed per source | `migrations/versions/014_pricing_core.py:71-82` — `UNIQUE (service_code, region, effective_date, source)`, `source` default `'aws_bulk'`; GCP wrote `'gcp_catalog'` (`services/pricing/gcp.py:60`) |
| The architecture is AWS-only outside the adapter | `services/import_discovery.py` (boto3 collectors, `:348-694`), `services/shadow_infra_detector.py` (AWS Config pull, `:17`), `services/aws_config_relay.py` (HMAC-signed Lambda push) |
| Layer A drift is provider-agnostic already | `services/drift/scheduler.py` doctrine #1 — the probe is `tofu plan -refresh-only -detailed-exitcode` |
| Alert channels are a closed trio | `services/drift/notifier.py:81-83` — `bell`, `email`, `webhook` (P5.5 would add `slack`/`teams`) |
| The SPA has no cloud concept at all | no `azure`/`gcp` hits under `platform/frontend/src` |

Two consequences fall straight out of this table. First, **adding Azure is cheaper than adding
a cloud usually is**, because the schema work was front-loaded in F5.1/F5.4. Second, **the
costliest surprises are outside `services/cloud_adapters/`** — discovery, shadow detection,
generation and the test suite that currently celebrates Azure's absence.

---

## 3. Findings

### F1 — The protocol is genuinely cloud-neutral; Azure needs a class, not a surgery

`protocol.py` declares seven members: `cloud_name`, `capabilities`, `credentials_resolve`,
`inventory_list`, `pricing_lookup`, `drift_query`, `regions_list` (`:29-58`). It is a
`runtime_checkable` Protocol, so conformance is asserted with `isinstance` rather than
inheritance — the assertion already used for GCP in
`tests/unit/test_cloud_seams.py:92-98`. `types.py` is deliberately dependency-free, so an
Azure adapter can be imported by routers, Celery and the unit suite alike.

**Verdict:** feasible with no interface change. The only unavoidable non-adapter edit is the
`registry.py` branch (and that file is the designed registration point, not a router).

### F2 — Partial support is a first-class, precedented state

`AwsCloudAdapter.capabilities()` (`aws.py:71-86`) advertises `inventory: False`,
`drift: False` and says so in prose; `pricing_lookup` returns `PriceQuote.unknown(...)`
(`aws.py:109-126`) instead of `0.0`; unimplemented verbs raise `CloudFeatureNotImplemented`
with the owning feature ref (`types.py:129-143`). `adapter_capabilities()` renders that as
`available: false` + `feature_ref` for `GET /api/clouds`.

**Verdict:** an Azure adapter may ship with `inventory`/`drift` false and still be shippable,
reviewable and honest. This is what makes "Slice A" (§10) legitimate rather than vapourware.

### F3 — Pricing: the plumbing is extensible, the *semantics* are the work

The write path is one function — `services/pricing/sync.py:412 ingest_terms(..., source=...)`
— and GCP proved a second cloud can ride it unchanged by translating its catalogue into the
house term shape (`services/pricing/gcp.py:408 parse_gcp_catalog`, `:454 ingest_gcp_skus`,
label `gcp_catalog`). Three doctrines carry over verbatim to Azure:

* **Money stays `Decimal`**, floats only at the API edge.
* **Unit honesty**: GCP collapses meters onto `Hours` / `Requests` / `GB-Month` and stores
  anything else unscaled so the resolver *refuses* it (`gcp.py:63-69`). Azure meters would need
  the same discipline (⚠️ Azure retail items carry `meterName`, `unitOfMeasure` such as `Hour`,
  `GB`, `100 Blocks`; the mapping table is the deliverable, not the fetch).
* **Fail closed**: no snapshot ⇒ `PriceQuote.unknown(...)`.

The friction is naming. `services/pricing/resolver.py:163-181 _SERVICE_CANONICAL` maps only AWS
spellings (`ec2 → amazonec2`, …) and `canonical_service_code()` (`:185`) lowercases whatever it
gets. Azure's natural key is a *productName* string ("Virtual Machines", "Storage", "SQL
Database") plus `armRegionName` and `skuName`, which will not collide with AWS slugs but will
silently mismatch unless an explicit normaliser is added. Expect a small
`services/pricing/azure.py` mirroring `gcp.py`, plus additions to the canonical map.

Air-gap note: `AIRGAP_MODE` already refuses external price fetches
(`services/pricing/sync.py:97,616-637`; behaviour documented in `platform/docs/AIRGAP.md`), and
the bundle exporter dumps `price_snapshots` wholesale
(`platform/backend/scripts/export_price_snapshots.py`). An `azure_retail` source therefore
inherits both behaviours for free — a genuine, cheap win.

### F4 — Inventory and drift: the adapter is the *easy* half

Inside the adapter, Azure inventory is one paged query (Resource Graph) and drift is
"observed vs declared" exactly as `gcp.py:897-943` implements it. Outside it, nothing is
ready:

* `services/import_discovery.py` is the brownfield wizard's boto3 boundary — eight curated
  collectors (`_collect_ec2` `:348` … `_collect_sns` `:653`), partial-scan tolerance, tag-filter
  honesty rules. An Azure equivalent is a parallel module, not a refactor, but it duplicates
  the *doctrine* work (throttle-per-collector, fatal-vs-degradable classification).
* `services/shadow_infra_detector.py` pulls **AWS Config** `ListDiscoveredResources` and writes
  `drift_events` with `source='aws_config'` (`:17`), tolerating throttling (`_looks_like_throttle`
  `:713`) and withholding findings when state is unknowable. The Azure twin would pull Resource
  Graph and correlate against the same `state_addresses` table
  (`migrations/versions/036_state_addresses.py:108-118` — `cloud_id` nullable, no cloud CHECK),
  so **the correlation substrate needs no schema change**.
* Push-side ingestion (`services/aws_config_relay.py`, HMAC-SHA256 signed Lambda) has no Azure
  analogue in-repo; the Azure equivalent would be an Event Grid / Activity Log diagnostic
  setting pointed at our ingress — a new signed-ingress verifier, i.e. real work.

Free wins worth stating plainly: `drift_events.source` has **no CHECK constraint** (`034:113`),
so `source='azure_graph'` needs no migration; and **Layer A drift works for any provider today**
because it is literally `tofu plan -refresh-only` (`services/drift/scheduler.py`, doctrine #1).
Once azurerm modules exist, Azure workspaces get drift detection with zero backend change.

### F5 — Credentials: two kinds are already modelled; the decision is custody, not capability

Migration `013` permits `azure_entra_fed` and `azure_sp_secret`; `registry.py:23-33` accepts
them; `routers/cloud_credentials.py:793` already knows how to prove a client-secret triple
works. Resolution must stay org-scoped: GCP's implementation derives the org from the project
and **refuses without one** (`gcp.py:706-790`, using `db/tenant_scope.py:220 org_scope_sync` and
`:296 resolve_org_for_project`), with `org_id` repeated in SQL as defence in depth
(`gcp.py:190-201`). Whatever Azure does must repeat that shape verbatim — the isolation suite
(`tests/isolation`, currently 26 passed / 3 skipped) is the merge gate and a credential lookup
without a tenant is precisely the regression it hunts.

Secret storage is already provider-parameterised (`modules/secret_store/secret_manager.py:89`
`_build_vault_path(tenant_id, secret_name, provider)`), so no new OpenBao topology is needed.

### F6 — Managed identity vs service principal: the honest trade-off

| | **User/system-assigned managed identity** | **Service principal (client secret)** | **SP + federated identity credential (OIDC)** |
|---|---|---|---|
| Secret custody | None — no secret to store in OpenBao | Secret in OpenBao KV, rotated | Short-lived token exchange; no long-lived secret |
| Works when IaCGenie runs **on** Azure (AKS/VM/AVS) | ✅ ideal | ✅ | ✅ |
| Works from a laptop / arbitrary self-hosted VM / Docker Compose | ❌ IMDS absent | ✅ | ⚠️ needs a trusted issuer + audience config |
| Blast radius if leaked | Low (host-bound) | High until rotated | Low (minutes-scale validity) |
| Setup friction for a customer | Trivial in-tenant | Moderate (app registration, role assignment) | Highest (issuer/subject juggling) |
| Repo precedent | none | `routers/cloud_credentials.py:793` | `gcp_wif` is the conceptual twin (`registry.py:28`) |

Because IaCGenie's dominant deployment shape is self-hosted Docker/Helm on customer
infrastructure (`docs/INSTALLATION_GUIDE.md`, `charts/`, `scripts/install.sh`), **IMDS-based
managed identity is usually unavailable to the platform process**. Recommendation: ship
`azure_sp_secret` first (matches the existing 90-day rotation hint at
`routers/cloud_credentials.py:195`), design the resolver so `azure_entra_fed` is a payload-shape
swap rather than a rewrite, and document managed identity as the *customer-side* option for
runners that execute inside their own Azure tenants.

### F7 — Modules: the GCP set is a near-perfect stencil, with four Azure wrinkles

`platform/infra/modules/README.md` documents the GA GCP set (five modules, ~1,665 lines of
`.tf` total, per-variable contracts, `examples/minimal`, validate-only CI). `.github/workflows/
tofu-gcp-modules.yml` adds a guard that fails the build on apply-time escapes
(`provisioner`, `data "external"`, `local-exec`, `null_resource`) — a check worth copying
verbatim for Azure.

Wrinkles that make Azure heavier than GCP:

1. **Hierarchy.** Subscription → resource group → resource, with RBAC assignable at any level.
   The GCP modules assume one project; Azure modules need `subscription_id` + `resource_group_name`
   threaded through every resource address.
2. **Association resources.** NSG↔subnet/NIC binding, role assignments and locks are separate
   resources with their own lifetimes — more `depends_on` bookkeeping than the GCP firewall model.
3. **Tag inheritance.** Azure tags propagate downward from resource groups; the generator's
   attribution contract (`managed-by=opentofu`, cf. `platform/infra/modules/README.md`) must
   decide whether to stamp parents or leaves, or it will fight the platform.
4. **Provider churn.** `azurerm` 4.x renamed many resources versus 3.x; pin `~> 4.0` and accept
   that a future minor bump is a breaking-change conversation. Resources azurerm lacks land in
   `microsoft/azapi` — a second provider to justify or forbid in the module README.

Runner consequence: providers are fetched at `tofu init` time (`services/tofu_runner.py:380-381`
runs `init -input=false -no-color`; OpenTofu `1.12.5` pinned in `platform/backend/Dockerfile:25`).
An air-gapped install therefore additionally needs the **azurerm provider binary** shipped
inward — `platform/docs/AIRGAP.md` governs *pricing* only, so this is a new bundle concern, not
a covered one.

### F8 — Offline testability is the weakest joint

There is no Azure emulator in the toolchain (Floci is AWS: `.github/workflows/nightly-tofu-compat.yml`),
and Azure's own Azurite covers Storage/Blobs/Queues only — not ARM, not Resource Graph, not
Retail Prices. Practical options, in ascending cost: (a) injectable fake requester à la
`gcp.py:324 _httpx_requester` / `:404 GcpRestClient.__init__(client=…)`, exercising paging,
throttling and malformed payloads deterministically; (b) recorded JSON fixtures under
`tests/fixtures/`; (c) a skip-gated LiveSmoke mirroring `tests/test_gcp_live_smoke.py`. Option
(a)+(c) is the realistic floor; (b) buys regression safety for the Retail Prices translator.

### F9 — Generation is where Azure becomes expensive

The architect catalog is AWS-shaped end to end: recipe templates
(`platform/backend/templates/architect/{containerized-web-app,data-lake,saas-backend}/*.tpl`
emit `aws_*` resources), intent keywords (`services/architect/intent.py:118`), ranking badges
(`services/architect/ranking.py:70`). EVOLUTION-PLAN §F5 anticipated exactly this: *"recipe
templates reference patterns, not clouds"*, with per-cloud module catalogs satisfying a frozen
interface contract. Until that indirection exists, an Azure adapter with no Azure generator
produces visibility and cost estimates but **no deployable design** — valuable, but a smaller
promise than "Azure support".

### F10 — Surfacing Azure to users is a separate, small card

`GET /api/clouds` already computes availability from the registry (`routers/clouds.py:35-46`),
so the backend flip is automatic once registered. The SPA has no cloud picker at all
(no `azure`/`gcp` references under `platform/frontend/src`), meaning today's user journey is
API/credential-shaped. Budget a small UI card separately rather than smuggling it into the
adapter PR.

---

## 4. Mapping — `CloudAdapter` verb → Azure control plane

Method-by-method against `protocol.py`. Endpoint strings are ⚠️-unverified (§0).

| Verb (`protocol.py`) | Azure source | Sketch | Lands in | Fidelity caveat | Est. |
|---|---|---|---|---|---|
| `cloud_name()` `:29` | — | return `CloudName.AZURE` (`types.py:30`) | new `services/cloud_adapters/azure.py` | none | 0.1 d |
| `capabilities()` `:33` | — | static dict; Slice A advertises `inventory:false, drift:false` (precedent `aws.py:71`) | same | must stay truthful or `GET /api/clouds` lies | 0.1 d |
| `credentials_resolve()` `:42` | Entra ID token endpoint (**no ARM call needed**) + OpenBao read | org-resolved row lookup → secret payload → kind check (`azure_sp_secret` ⊕ `azure_entra_fed`) | same, cloned from `gcp.py:681-790` | must refuse without an org (F8.2); never log secret material | 1-2 d |
| `inventory_list(region)` `:46` | **Resource Graph** query (preferred) or per-RP list / RG walk | one filtered query returning `id`, `type`, `location`, `tags` for a curated type list | `ResourceRef(cloud_id=<ARM id>, resource_type='azurerm_<type>', region=<location>, tags)` | Resource Graph is eventually consistent and needs `Microsoft.Resources` read perms; per-RP fan-out is N×round-trips (the same rejection GCP made of zonal APIs — `gcp.py` module docstring) | 3-5 d |
| `pricing_lookup(spec)` `:50` | **Retail Prices API** | `$filter=serviceName eq '<Product>' and armRegionName eq '<loc>'`, follow `NextPageLink` | translated terms → `PriceResolver` (`gcp.py:847-895` shape) | paging token differs from `pageToken` — the knob already exists (`gcp.py:426 pages(page_param=…, token_field=…)`); currency/spot/reservation semantics need a policy decision | 2-3 d |
| *(pricing sync)* | Retail Prices API | `parse_azure_prices()` + `ingest_terms(source='azure_retail')` | new `services/pricing/azure.py` (mirrors `gcp.py:408,454`) | no snapshot ⇒ UNKNOWN; `AIRGAP_MODE` already blocks the fetch | 1-2 d |
| `drift_query(refs)` `:54` | Resource Graph (observed props/tags) + optionally **Activity Log** for the change timeline | `exists` + `tags` deltas, exactly `gcp.py:897-943`; deeper attribute diffs belong to Layer A | `DriftDelta` list | do **not** invent attributes we cannot observe — the GCP docstring's rule applies doubly here | 3-5 d |
| `regions_list()` `:58` | **Subscriptions → Locations** | `GET /subscriptions/{sub}/locations` for the authoritative list; curated static fallback for the no-credential case | `AZURE_REGIONS` tuple + optional live method (precedent: `gcp.py:944 regions_list` static, `:950 zones_list` live) | Azure location display names ≠ ARM location ids; sovereignty clouds differ per tenant | 0.5-1 d |

**Why Resource Graph over per-resource-provider listings.** One authenticated call spans
subscriptions and resource groups, returns tags and location in the same payload, and supports
`$filter`/aggregation server-side. Costs, stated honestly: it is a distinct authorization
surface (`Microsoft.ResourceGraph/resources/read`), it lags reality by seconds-to-minutes, and
some resource types are absent or thinly populated there. Mitigation identical to GCP's: keep
the type list curated and small, cap paging (`gcp.py:131-135` uses `PAGE_SIZE=500`,
`MAX_PAGES=40`), and prefer strong-consistency per-RP calls only where correctness demands it.

**Why Retail Prices over Cost Management usage.** The Retail Prices API is anonymous/public and
answers "*what would this cost*", which is the platform's question (F3 pricing, budget gates).
Usage/Actual-Cost APIs answer "*what did we spend*", need billing-scope permissions, and would
drag invoice semantics into a quoting path. Different product, later card.

---

## 5. Mapping — credentials detail

| Concern | Current AWS/GCP behaviour (citation) | Azure proposal |
|---|---|---|
| Kinds | `aws_assume_role`, `aws_access_key`, `gcp_sa_key`, `gcp_wif` (`registry.py:23-33`) | `azure_sp_secret` (ship), `azure_entra_fed` (follow-up) — both already legal per migration `013:48` |
| Tenant scoping | refuse without org; `org_scope_sync` + SQL predicate (`gcp.py:706-790`, `:190-201`) | clone verbatim; `provider='azure'` filter in the row query |
| Secret location | OpenBao KV, provider-parameterised path (`secret_manager.py:89`) | unchanged — no new mount, no new policy document beyond an `azure` provider allowance |
| Validation | `_test_azure` proves creds by listing ≤5 resource groups (`routers/cloud_credentials.py:793-836`) | promote that logic into the adapter as the "does it authenticate" probe; keep the router thin |
| Rotation | 90-day advisory for azure (`routers/cloud_credentials.py:195`) | keep; make the advisory actionable (expiry surfacing) rather than decorative |
| Least privilege | EVOLUTION-PLAN §F5 item 5 wants baseline policy documents shipped as templates | ship a `Reader`-at-scope baseline + the Resource Graph read action as a documented, copy-pasteable role definition (⚠️ confirm exact action names) |

---

## 6. Mapping — the producers around the adapter

| Producer today | Cloud coupling | Azure counterpart | Change required |
|---|---|---|---|
| Layer A drift — `services/drift/scheduler.py` (`tofu plan -refresh-only`) | **none** (provider-agnostic) | same | **Zero backend change**; needs azurerm workspaces + modules |
| Layer B shadow infra — `services/shadow_infra_detector.py` (AWS Config pull → `drift_events.source='aws_config'`) | AWS Config only | Resource Graph pull, correlated against `state_addresses` (`036:108-118`) | New sibling module + `source='azure_graph'` (**no migration** — `034:113` has no CHECK) + `monitoring_schedules.layers_enabled` semantics for a second cloud |
| Push relay — `services/aws_config_relay.py` (HMAC Lambda) | AWS Config + Lambda | Event Grid / Activity Log diagnostics → signed ingress | New verifier + inbound route; defer |
| Brownfield discovery — `services/import_discovery.py` (boto3 collectors) | boto3 | Resource Graph + per-RP collectors | New `azure` discovery module; reuse the session/error-ledger scaffolding |
| Notifications — `services/drift/notifier.py:81-83` | none | `teams` channel (P5.5) | Adjacent card, high Azure-audience leverage |
| Generation — `templates/architect/*`, `services/architect/*` | AWS-only | azurerm recipe variants | Big; out of scope for any Azure spike-sized card |

---

## 7. Terraform module outline (`azurerm`)

Paralleling `platform/infra/modules/gcp-*` one-for-one, same file layout
(`main.tf` / `variables.tf` / `outputs.tf` / `versions.tf` / `README.md` / `examples/minimal`),
same validate-only CI shape, same anti-escape-hatch guard.

| GCP module (landed) | Proposed Azure sibling | azurerm resources (indicative ⚠️) | Contract outputs to preserve |
|---|---|---|---|
| `gcp-network` (329 ln) | `azure-network` | `azurerm_virtual_network`, `azurerm_subnet`, `azurerm_network_security_group` (+ `azurerm_subnet_network_security_group_association`) | `network_id`, `network_name`, `subnet_ids`, `nsg_names` |
| `gcp-compute` (452 ln) | `azure-compute` | `azurerm_linux_virtual_machine_scale_set`, `azurerm_public_ip`, `azurerm_managed_disk` | `instance_group_ids`, `principal_id` |
| `gcp-storage` (235 ln) | `azure-storage` | `azurerm_storage_account`, `azurerm_storage_container`, lifecycle mgmt policy | `storage_account_ids`, `container_names` |
| `gcp-iam` (230 ln) | `azure-iam` | `azurerm_role_assignment`, `azurerm_user_assigned_identity`, `azurerm_federated_identity_credential` | `identity_ids`, `assignment_ids` |
| `gcp-gke` (419 ln) | `azure-aks` (optional, last) | `azurerm_kubernetes_cluster`, node pools | `kube_config` (sensitive), `fqdn` |

Contract honesty: `platform/infra/modules/README.md:28` freezes *shapes*, not synonyms. Some GCP
output names (`subnet_self_links`) have no Azure meaning; the rule to adopt is **"same semantic
slot, Azure-native name, documented equivalence"** — decided once, in the module README, before
the first module merges, so the generator never guesses.

Provider pinning: `required_providers { azurerm = { source = "hashicorp/azurerm", version = "~> 4.0" } }`,
mirroring `platform/infra/modules/gcp-network/versions.tf` (`>= 1.5.0` + `~> 7.0` google). CI:
clone `tofu-gcp-modules.yml` into `tofu-azure-modules.yml` with the path glob swapped; keep the
`find … -name '*.tf' -exec dirname` loop and the escape-hatch grep intact.

---

## 8. Effort estimate

Assumptions: one experienced backend engineer familiar with this repo; tests written alongside
(not retrofitted); no generator/architect work; no emulator investment; figures are
implementation-days excluding review cycles. Calibration anchor: the GCP landing produced
≈1.1k adapter lines + ≈1.4k test lines (`wc -l`, §2).

| Item | Days | Confidence | Anchor |
|---|---|---|---|
| `azure.py` skeleton, lazy imports, REST client, paging/timeout guards | 1 | High | `gcp.py:324-460` |
| `regions_list` (static + live locations) | 0.5-1 | High | `gcp.py:944-978` |
| `credentials_resolve` (org-scoped, two kinds, payload validation) | 1-2 | Medium | `gcp.py:681-790` |
| `services/pricing/azure.py` translator + `azure_retail` source + resolver map additions | 2-3 | Medium | `gcp.py`(pricing) 497 ln + `test_gcp_pricing.py` 412 ln |
| Unit tests (fake requester: happy path, 429/`Retry-After`, malformed payload, empty catalogue) | 2-3 | High | `test_gcp_cloud_adapter.py` ratio |
| Skip-gated LiveSmoke (`tests/test_azure_live_smoke.py`) | 0.5-1 | High | `tests/test_gcp_live_smoke.py` |
| Registry branch + `test_cloud_seams.py` updates (`:83-89`, `:165-169`) | 0.5 | High | direct |
| **Slice A subtotal (regions + credentials + pricing)** | **8-12** | | item-days sum to 7.5-11.5; rounded for review cycles, excludes PM overhead |
| `inventory_list` (curated types, sorting, partial-scan disclosure) | 3-5 | Medium | `gcp.py:791-846` + `import_discovery.py` doctrine |
| `drift_query` (exists + tags; Activity Log timeline optional) | 3-5 | Medium | `gcp.py:897-943` |
| Shadow-infra Azure sibling + monitoring-layer semantics | 3-5 | Low-Medium | `shadow_infra_detector.py` (1,423 ln) |
| Baseline RBAC policy documents + operator docs | 1-2 | High | EVOLUTION-PLAN §F5 item 5 |
| **Stage 2 subtotal** | **10-17** | | |
| Five `azure-*` Terraform modules + examples + READMEs | 8-12 | Medium | GCP set ≈1.66k ln across 5 modules |
| `tofu-azure-modules.yml` CI + provider caching | 1 | High | clone of the GCP workflow |
| Architect recipe variants (≥2 per pattern) + intent/ranking keyword work | 10-15 | Low | `templates/architect/*`, `services/architect/*` |
| Air-gap bundling of the azurerm provider | 1-2 | Medium | `platform/docs/AIRGAP.md` scope gap |
| **Full-parity roll-up** | **≈ 7-12 person-weeks** | | adapter ≈ ¼ of it |

---

## 9. Risks

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| **ARM / Resource Graph / Retail throttling** (HTTP 429 + `Retry-After`; per-subscription quotas) | High | Degraded scans, noisy beats | Copy the house pattern: bounded paging (`MAX_PAGES`), per-call timeouts, classify throttle distinctly from failure (`shadow_infra_detector.py:713 _looks_like_throttle`), exponential backoff with jitter, partial-result disclosure instead of raising |
| **RBAC granularity surprises** — `Reader` at subscription scope misses some RP data; Azure Policy denials; role-assignment propagation lag | Medium-High | Empty-looking inventories read as "nothing exists" — the exact failure `gcp.py` refuses | Never answer with an empty list on ambiguity: distinguish *authorized-empty* from *could-not-tell* (`shadow_infra_detector.py` rule #2); document the minimum role set; surface denied-operation counts |
| **Resource Graph eventual consistency / type gaps** | Medium | Missed or stale drift | Prefer strong-consistency per-RP reads for critical types; label scan freshness in the ledger |
| **No Azure emulator** | Certain | Weak offline tests; slower CI feedback | Injected fake requester + recorded fixtures + skip-gated LiveSmoke (§F8); never let the isolation gate depend on Azure |
| **Tenant-isolation regressions** (F8.2) | Medium | Security incident; isolation-gate red | Clone GCP's refuse-without-org path; keep `org_id` in SQL; run `tests/isolation` on every PR (currently green: 26 passed / 3 skipped) |
| **SP secret custody** | Medium | Long-lived credential leakage | 90-day advisory already coded (`cloud_credentials.py:195`); prefer `azure_entra_fed` next; never log payloads |
| **Naming drift in the pricing catalogue** (productName/skuName churn) | Medium | Silent UNKNOWN storms | Fail closed + a monitored "unresolved service" counter; keep the canonical map in one reviewed table |
| **azurerm major-version renames** | Medium | Breaking module bumps | Pin `~> 4.0`; renovate-style PRs; forbid `azapi` unless justified in the README |
| **Test-suite coupling** — `test_cloud_seams.py` asserts Azure is unavailable | Certain (by design) | Red CI at the moment of success | Update those two assertions in the *same* commit that registers Azure; do not soften any other assertion |
| **Maintenance multiplication** (EVOLUTION-PLAN §F5: "test matrix grows multiplicatively") | High | Sustained cost, not one-off | Ship a per-cloud conformance suite skeleton before Azure code (F5.7 spirit), so the marginal cloud is a fixture swap |
| **Scope creep toward "Azure support" meaning generation** | High | Months of unfunded work | Publish §10's stages as separate cards; refuse bundling |

---

## 10. Recommendation and sequencing

**Conditional GO — three stages, gated.**

**Stage 0 (this card, done):** decision document. No code. Trigger to reopen: a named customer
or partner commitment, or two consecutive releases where GCP GA showed no Sev-1 in the adapter.

**Stage 1 — "Azure observability slice" (recommended, ≈1-2 weeks).**
`regions_list` + `credentials_resolve` + `pricing_lookup`/sync, `capabilities()` advertising
`inventory:false, drift:false`, registry branch, seam-test updates, unit + LiveSmoke tests.
Value delivered without lying: cost estimates and credential plumbing, with the unimplemented
verbs visibly unimplemented (`aws.py` precedent). Entry criterion: **P5.1 soaked** (GCP adapter
in at least one real deployment or a completed dogfood cycle) and **P5.2 landed** (its modules
are still untracked today — §2).

**Gate before Stage 2** — all of:
* GCP adapter has run ≥4 weeks in a real or dogfooded environment with no Sev-1 attributable to the seam;
* `tofu-gcp-modules.yml` green for ≥2 consecutive releases and the module contract wording in
  `platform/infra/modules/README.md` ratified (semantic-slot rule, §7);
* a per-cloud conformance-suite skeleton exists, so Azure joins a harness rather than founding one;
* someone has answered the throttling and RBAC questions against a real sandbox (§9 rows 1-2).

**Stage 2 — inventory + drift (≈2-4 weeks).** Resource Graph-backed `inventory_list` and
`drift_query`, shadow-infra Azure sibling, baseline RBAC policy documents, brownfield-discovery
collector. Do **not** start before the gate.

**Stage 3 — modules + generation (≈4-6 weeks, separate epic).** Five `azure-*` modules,
`tofu-azure-modules.yml`, then architect recipe variants. Pair Stage 3 with **P5.5 (Slack &
Teams)** so the first Azure-visible feature an operator sees is a Teams alert, not a blank page.

**Explicit NO-GOs (unchanged from EVOLUTION-PLAN §F5):** cross-cloud IR/DSL, Crossplane/kro
reconciliation, multi-cloud apply inside one pipeline, and any Azure generator work bundled into
an adapter card.

**Where it sits in Wave 5:** after P5.1 (landed) and P5.2 (landing), comfortably clear of the
F8 tenancy chain, and adjacent to P5.5 for audience leverage. Doing Azure *instead of* letting
P5.1/P5.2 mature would violate the plan's own sequencing wisdom ("AWS depth → GCP → Azure") and
double the test matrix before either new cloud has earned its keep.

---

## 11. Deliberately not evaluated here

Multi-cloud state backends; Azure DevOps/Git integration (distinct from the `azure` git-provider
enum in `middleware/validation.py:473`); AKS-first architectures; sovereign/private clouds;
Azure Advisor/Policy remediation; Cost Management spend analytics; and any assessment of
commercial Support/EA discount modelling (adjacent to `services/pricing/levers.py`, which is
AWS-oriented today).

---

## Appendix A — commands used to re-derive state

```bash
# alembic head (never assume the numeral)
cd platform/backend && .venv/bin/python -m alembic heads          # -> 045 (head)

# isolation contract (must stay green; no weakening)
cd platform/backend && .venv/bin/python -m pytest tests/isolation -q -p no:cacheprovider
#                                                                    -> 26 passed, 3 skipped

# what already exists for clouds / modules / tests
wc -l platform/backend/services/cloud_adapters/*.py               # aws 136, gcp 1144, protocol 60
wc -l platform/backend/tests/unit/test_gcp_*.py platform/backend/tests/test_gcp_live_smoke.py
find platform/infra -path '*gcp*' -name '*.tf' | sort
git status --porcelain                                            # P5.2 modules still untracked
grep -rn "azure" platform/backend/requirements.txt                # no Azure SDK declared
```

## Appendix B — files consulted

`platform/backend/services/cloud_adapters/{protocol,types,registry,aws,gcp,__init__}.py` ·
`platform/backend/routers/{clouds,cloud_credentials}.py` ·
`platform/backend/services/pricing/{gcp,sync,resolver,bulk_urls}.py` ·
`platform/backend/services/{import_discovery,shadow_infra_detector,aws_config_relay,tofu_runner}.py` ·
`platform/backend/services/drift/{scheduler,notifier}.py` · `platform/backend/db/tenant_scope.py` ·
`platform/backend/modules/secret_store/secret_manager.py` ·
`platform/backend/migrations/versions/{013_cloud_seams,014_pricing_core,034_drift_events,036_state_addresses}.py` ·
`platform/backend/tests/unit/test_cloud_seams.py` · `platform/backend/tests/test_gcp_live_smoke.py` ·
`platform/infra/modules/{README.md,gcp-network/}` ·
`.github/workflows/{tofu-gcp-modules,nightly-tofu-compat,isolation-gate}.yml` ·
`platform/docs/{EVOLUTION-PLAN,AIRGAP,SHADOW-INFRA}.md` · `docs/VERSION-COMPAT.md` ·
`WORKSPACE-CONVENTIONS.md`.
