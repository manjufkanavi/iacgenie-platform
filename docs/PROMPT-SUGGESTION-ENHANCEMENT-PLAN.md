# IaCGenie — Infra Generation Prompt Autosuggestion: Enhancement Plan

Status: PROPOSED · Author: platform architect review · Date: 2026-12-19
Scope: `platform/backend/services/prompt_suggestions.py`, `platform/backend/routers/prompt_suggestions.py`, `platform/frontend/pipeline/promptSuggestions.ts`, `platform/frontend/pipeline/PromptCanvas.tsx`

---

## 1. Goal (as stated by product owner)

The infrastructure-generation prompt box must autosuggest **live, lag-free**, acting like a
**senior cloud + config infra engineer**:

1. Knows **every service of every supported cloud** (AWS first-class; GCP, Azure) — typing
   `e`, `ec`, `ec2`, `cloudfun` surfaces the right services.
2. Suggests **composites**, not just single services: "deploy EC2 **and then nginx inside
   it**", "EC2 **and a cron job**" — the config-engineer half of the brain.
3. Suggestions are **conditioned on the user's preference combo** selected in settings
   (e.g. `aws + ansible`, `gcp + chef`) — cloud provider pill + project CM tool.
4. **Zero perceptible lag** while typing.

---

## 2. Current-state audit (grounded in code)

### 2.1 What exists today

| Layer | File | Behavior |
|---|---|---|
| Backend route | `backend/routers/prompt_suggestions.py` | `POST /api/prompt-suggestions`, body `{prompt (1–500), project_id?, model_config_id?}`. Resolves the user's model config, 200 + `degraded` reason contract (`no_model_config` / `model_error` / `timeout` / `malformed_json`). |
| Backend service | `backend/services/prompt_suggestions.py` | Single-shot litellm call. System prompt = **"You are a senior AWS solutions architect…"**, rule 4 restricts to *real AWS services only*. Returns JSON array of `{label ≤6 words, template, category ∈ 8-enum}`. `temperature=0.2`, `max_tokens=300`, `timeout=20s`, `num_retries=0`. Tolerant parser (strips `<think>`, extracts first `[..last]`, tolerates object wrappers, item-wise validation). |
| Frontend shared | `frontend/pipeline/promptSuggestions.ts` | Frozen `STATIC_PROMPT_SUGGESTIONS` catalog — **20 entries, 19 AWS + 1 generic ansible-nginx**. `matchSuggestions()` = synchronous substring scorer (+3/token keyword-or-label hit, +2 multi-token label containment). `fetchPromptSuggestions()` = auth-first, never-throws, client cache (TTL 5 min, LRU 20, keyed on normalized full query), in-flight dedupe, 22 s abort ceiling. `mergeSuggestions()` interleaves LLM-first + local fill, dedupes, caps 5. |
| UI | `frontend/pipeline/PromptCanvas.tsx` | Fires at ≥2 chars. Local matches render instantly; **LLM fetch is gated behind `localMatches.length > 0`** (line ~111). 400 ms trailing debounce, staleness counter + AbortController, full keyboard nav (↑↓/Enter/Esc/Tab), dropdown shows label + template + category chip, shimmer "asking the architect…", featured starter chips when empty. |
| Preferences | `GeneratorUI.tsx` provider pill (`CloudProvider.AWS/GCP/AZURE` → `generatorConfig.provider`), `settings/CmSettingsPanel.tsx` (project `cm_tool ∈ none/ansible/chef/puppet`) | **Neither is sent to the suggestion endpoint.** The request carries only `prompt/project_id/model_config_id`. |
| Platform assets | `aws_production_architectures_1000.json` (repo root) | 1,000 production AWS blueprints: `title, domain, industry, architecture_pattern, use_case_summary, resilience_tier, compliance_standards, primary_aws_services[], data_flow[]` — an untapped combo-pattern corpus. |
| CM machinery | `services/coder_prompt_packs.py`, `services/cm_runner.py`, `routers/workflow.py::_enforce_cm_tool_gate` | Platform already generates + executes ansible/chef/puppet config; a CM-tool gate enforces project election at generation time. Suggestions are the only place this knowledge is missing. |

### 2.2 Gap analysis

| # | Gap | Evidence |
|---|---|---|
| G1 | **AWS-only brain.** Persona + service whitelist are AWS; GCP/Azure selections get AWS suggestions. | system prompt rule 4; catalog 19/20 AWS |
| G2 | **Preferences ignored.** `provider` pill + project `cm_tool` never reach the endpoint; no `aws+ansible` vs `gcp+chef` conditioning. | request schema; `PromptCanvas` props |
| G3 | **No composite intelligence.** "EC2 + nginx inside", "EC2 + cron" only covered by one static entry; no combo graph, no config-engineer persona half. | catalog; persona |
| G4 | **Latency architecture wrong for "no lag".** LLM round-trip (seconds; 20 s ceiling) is the *only* enricher, gated behind local matches; off-catalog queries (`gcp`, `run`, `firewall`…) get **nothing** until/unless an LLM call succeeds. Client cache keyed on exact normalized query → every keystroke variant misses. | `PromptCanvas.tsx:111-114`; cache key |
| G5 | **Local matcher is substring-only.** No typo tolerance, no fuzzy/subsequence matching, no semantic fallback; 20-entry ceiling limits recall. | `matchSuggestions` scoring |
| G6 | **No anti-hallucination guardrail.** LLM output trusted after JSON-shape validation only; service names unverified. | parser |
| G7 | **No telemetry.** No shown/accepted/dismissed instrumentation → ranking can't learn the user's preference combo over time. | absent |

---

## 3. Research synthesis — how modern AI web apps do this

(Rounds of research Dec 2026; sources listed in §8.)

### 3.1 GitHub Copilot inline suggestions (task-specific low-latency models)
- Suggestions are produced by a **dedicated low-latency model**, not a general chat model;
  model, prompting and UX are **co-designed end-to-end**.
- Latency levers that shipped: **trimmed prompts + reused cached tokens between calls**
  (prefix/KV reuse), **speculative decoding**, **progressive reveal** (show the relevant
  portion first), tuned **cache-delay + debounce** (they ablated configs; immediate model
  invocation while typing did *not* hurt UX).
- They measure **shown / accepted / dismissed / retained** per suggestion class and iterate;
  suppressing ignored suggestions reduced dismissals 10%.
- Takeaway for us: a **separate suggestion lane** (own model, own timeout budget, own
  metrics), byte-stable prompt prefix for KV-cache reuse, and telemetry from day one.

### 3.2 Search-as-you-type at scale (Qdrant, Elasticsearch-class techniques)
- **Prefix embedding cache**: precompute embeddings for short prefixes (≤5 chars / common
  terms); a keystroke query hits `recommend + lookup_from` and **skips the embedder
  entirely** → 1–16 ms answers; dual-path race (cache path + full embed path started
  concurrently, first non-empty result wins).
- **Batched multi-query merge**: run title-text, body-text, semantic-title, semantic-any
  queries in ONE batch; flatten in priority order, dedupe, keep top-N.
- Classic autocomplete structures: **edge-n-grams at index time only** (never at query
  time), or an in-memory **FST completion suggester** for "jump to entity" lists.
- Hybrid **BM25 + vector merged by Reciprocal Rank Fusion** is the standard quality
  pattern (Azure AI Search, etc.); 300 ms debounce, 1 h output cache, graceful
  degradation, feature flag, analytics — all present in production typeahead stacks.
- Takeaway for us: a **server-side index over the service catalog** answers keystrokes in
  milliseconds without any LLM; LLM only enriches/reranks.

### 3.3 Prompt-autocomplete UX patterns (ai-patterns spec, chatcn, Arc UI, Zyeon)
- Consensus mechanics: debounce ~150–450 ms, minimum ~3 chars, **abort on every change**,
  tiny client cache, silent failure (field just works without suggestions).
- **"Re-anchor" — the part everyone skips**: when the user types characters that match the
  pending suggestion, keep the remainder in place **without a new request** (no flicker,
  no refetch). This is the single biggest perceived-lag killer.
- Suggest only when caret is at end; IME-composition safe; never show a suggestion made
  for different text; Enter submits what was typed, accepting is always deliberate
  (Tab / click); late suggestions re-anchor instead of being discarded.
- Explicit warning: **don't ship ghost/suggest UX that can't return well under a second** —
  a late suggestion "reads as noise". Streaming continuations mitigate.
- Accessibility baseline already partially met by our dropdown (listbox roles); keep it.

### 3.4 Serving-side latency (vLLM automatic prefix caching, PrefixBench-H100)
- With a **stable shared system-prompt prefix**, APC cuts p95 TTFT by **~99.7%** at 2 k
  tokens (247 s → 362 ms under load) and gives **5–6.5×** TTFT reduction at 8 k tokens.
- Hit rate tracks `prefix_len / (prefix_len + query_len)` — so: **keep the persona +
  catalog digest byte-identical at the front, put everything dynamic (partial text, prefs)
  at the tail.**
- APC speeds prefill only, **not decode** → keep `max_tokens` small (our 300 is fine;
  consider 200).
- Eviction cliff: too many *distinct* long prefixes thrash the cache → don't vary the
  system prompt per user; vary only a short tail block.
- Our Splash Qwen4-35B-A3B (MoE, 3B active) is already a fast task-model candidate; the
  gateway should expose APC/guided-decoding knobs for the suggestion lane.

### 3.5 Structured output reliability (XGrammar / vLLM / SGLang / Together)
- Constrained decoding (grammar/logit-mask from a JSON schema) makes invalid JSON
  **impossible by construction**; XGrammar is the fastest backend; still describe the
  shape in the prompt (constraints act on sampling, not priors).
- Caveat: **over-constraint** — closed enums force wrong answers when the true value is
  missing; keep an escape hatch (our `mixed` category plays this role).
- Our current code deliberately dropped `response_format=json_object` because local models
  wrapped arrays in objects. Plan: use gateway-guided JSON **where supported**, keep the
  tolerant parser as universal fallback; add catalog post-validation (§5.4) regardless.

### 3.6 Fuzzy local matching
- For catalogs of 10²–10⁴ entries, subsequence fuzzy scoring is microseconds: **fzf-style
  scoring** (fzf-for-js / uFuzzy) or **Fuse.js** (richer options, heavier). Even a plain
  trie + Levenshtein-≤1 is fine at our scale. Typo tolerance (`clodfunwatch` → CloudWatch)
  is table stakes.

### 3.7 Machine-readable cloud service catalogs (sources to build on)
- **AWS**: botocore ships per-service API models (`service-2.json`: serviceId,
  endpointPrefix, docs) for every service — authoritative, scriptable. Cross-check with
  the AWS docs "Services" page.
- **GCP**: Google APIs **Discovery Service** (`https://www.googleapis.com/discovery/v1/apis`)
  enumerates all published products/APIs.
- **Azure**: ARM resource-provider list + Azure Retail Prices API (`serviceName` facets)
  give a machine-readable service inventory.
- **IaC mapping**: Terraform Registry API (module/resource search per provider) maps
  cloud services → HCL resources (`aws_instance`, `google_compute_instance`,
  `azurerm_linux_virtual_machine`); Ansible Galaxy / Chef Supermarket / Puppet Forge give
  the config-half vocabulary (roles/recipes/modules: `nginx`, `cron`, `logrotate`…).
- **Combos**: mine `aws_production_architectures_1000.json` (`primary_aws_services`
  co-occurrence per `architecture_pattern`) + hand-curated senior-engineer playbooks.
- (Verify each source's exact endpoint/licensing during implementation — flagged in §7.)

---

## 4. Target architecture — three-tier suggestion engine

```
keystroke
   │
   ├─ TIER 0  (<16 ms, in-browser)      static/preference-aware catalog + fuzzy matcher
   │                                     + re-anchor ghost behavior          → ALWAYS instant
   ├─ TIER 1  (<50 ms p95, server, no LLM)  service & pattern index
   │                                     (trie/edge-ngram + alias + embedding
   │                                      prefix-cache; preference-filtered) → smart rows
   └─ TIER 2  (async, 0.5–2 s warm)     LLM "senior cloud + config engineer"
                                         conditioned on (provider, cm_tool);
                                         streams/enriches, post-validated    → composites
```

Principle (from Copilot + typeahead research): **the LLM is never on the critical path of
showing *something*.** Tier 0/1 guarantee sub-frame feedback; Tier 2 upgrades rows
in-place when they land; failures degrade silently to the tier below (existing `degraded`
contract extended).

### 4.1 Tier 0 — client instant layer (fixes G4, G5)
- Ship the **preference-filtered catalog slice** to the browser (compressed JSON,
  lazy-loaded per selected provider; ~100–400 KB gz per cloud — see §7 size note).
- Replace substring scorer with **fuzzy subsequence scoring** (fzf-for-js or hand-rolled;
  typo tolerance ≤1 edit) over: service names, aliases, category keywords, combo labels.
- **Re-anchor**: typing through a shown suggestion keeps the remainder without refetch.
- Remove the `localMatches.length > 0` gate on the LLM lane (any query ≥2 chars may
  enrich).
- Keep: 2-char threshold, abort-on-change, staleness guard, Escape-dismiss semantics.

### 4.2 Tier 1 — server index (new `services/suggestion_index.py`)
- Built nightly (and on catalog update) from the **Unified Service Catalog** (§5.1):
  - inverted index over name/aliases/keywords (edge-n-grams, index-time only),
  - precomputed embeddings per entry + **embedding prefix-cache** for short prefixes
    (Qdrant pattern; in-process is enough at our scale — no new infra),
  - combo-pattern entries (seeded from the 1000-architecture corpus + curated playbooks),
  - **preference facets**: `(providers[], cm_tools[], iac_types[])` per entry.
- Query path: filter by selected provider → score (lexical + semantic RRF-merge) →
  boost by preference fit + acceptance history → top 5. Pure CPU, no LLM, <50 ms.
- Endpoint: `POST /api/prompt-suggestions/instant` (same degraded contract, `source:
  "index"`). Frontend fires it immediately (no debounce needed at this cost) or keeps
  results in the same dropdown slot as Tier 0.

### 4.3 Tier 2 — LLM enrichment lane (rework of existing service)
- **Persona upgrade**: "senior multi-cloud architect AND configuration-management
  engineer" — must suggest *stacks*: cloud resources + what runs/configures inside them
  (nginx, cron jobs, systemd timers, TLS certs, log rotation, monitoring agents) using
  the user's elected CM tool's vocabulary (ansible role/task, chef recipe/cookbook,
  puppet module/class).
- **Preference conditioning** (fixes G2): request gains `provider`, `cm_tool`,
  `output_type` — resolved **server-side from the project row** (authoritative; client
  values are UX hints only, same doctrine as `_resolve_project_cm_tool`).
- **Prompt layout for KV-cache**: `[stable system persona + catalog digest for
  (provider,tool)] [short dynamic block: prefs + user partial]` — byte-stable prefix
  maximizes APC hit rate on the local gateway (§3.4). Digest = top ~40 service/combo
  names for the selected combo, refreshed nightly.
- **Lane budget**: separate model config (route to the fast local model by default —
  Splash Qwen4-35B-A3B or a dedicated 3–4B), hard timeout **3 s** (not 20 s),
  `max_tokens ≈ 200`, `temperature 0.3`, streaming NDJSON optional (first suggestion
  renders before the array closes — progressive-reveal analogue).
- **Guided JSON** where the gateway supports it (XGrammar-class); tolerant parser kept as
  fallback for providers that don't.
- **Server-side cache**: key = `(prefix_bucket(first 3–4 normalized chars), provider,
  cm_tool)` with TTL — prefix-bucket sharing means "ek", "eks", "eks cluster" reuse one
  warm result family instead of missing on every keystroke (§3.2 output-cache pattern).

### 4.4 Composite-suggestion examples (what "smart" must produce)

Input `ec2` with prefs `aws + ansible`:
- "EC2 + Nginx web server" → *Deploy an EC2 instance with Nginx installed and enabled via
  an Ansible playbook, security group allowing 80/443*
- "EC2 + cron jobs" → *EC2 instance with scheduled cron jobs (logrotate, backup) managed
  by an Ansible role*
- "EC2 + monitoring" → *EC2 with CloudWatch agent + Ansible-managed alarms*

Input `gce` with prefs `gcp + chef`:
- "GCE + Nginx cookbook" → *Compute Engine instance bootstrapped with a Chef cookbook
  installing Nginx behind a Cloud HTTP(S) LB*

Input `eks` (any prefs): EKS + ingress controller + Redis, node-group autoscaling,
Container Insights — i.e. today's good AWS behavior, generalized and preference-ranked.

---

## 5. Data layer — Unified Service Catalog

### 5.1 Schema (one entry per service / pattern)

```jsonc
{
  "id": "aws-ec2",                    // stable, provider-prefixed
  "provider": "aws",                  // aws | gcp | azure | shared
  "kind": "service",                  // service | pattern | cm-module
  "name": "EC2",
  "aliases": ["ec2", "elastic compute cloud", "virtual machine", "vm"],
  "category": "compute",              // reuse existing 8-category enum
  "one_liner": "Scalable virtual servers",
  "iac": {
    "terraform": ["aws_instance", "aws_launch_template"],
    "ansible": ["community.aws.ec2", "ec2_instance"],
    "chef": ["aws_opsworks", "ec2 cookbook"],
    "puppet": ["puppetlabs-aws"]
  },
  "pairs_with": ["aws-ebs", "aws-vpc", "cm-nginx", "cm-cron"],  // combo edges
  "popularity": 0.98                  // prior for ranking
}
```

`cm-module` entries (`cm-nginx`, `cm-cron`, `cm-logrotate`, `cm-ssl`, `cm-monitoring`…)
carry the config-engineer vocabulary per tool (role/recipe/module names) so composites
render in the elected tool's language.

### 5.2 Build pipeline (scripts under `platform/backend/scripts/`)
1. `build_service_catalog.py` — pull AWS (botocore models), GCP (Discovery API), Azure
   (ARM providers / Retail Prices facets); normalize to §5.1; dedupe aliases; assign
   categories (LLM-assisted bulk classification, human-reviewable diff).
2. `map_iac_resources.py` — Terraform Registry provider schemas → `iac.terraform`
   mapping; Galaxy/Supermarket/Forge top-lists → `cm-module` entries.
3. `mine_combo_patterns.py` — co-occurrence mining over
   `aws_production_architectures_1000.json` (`primary_aws_services` × `architecture_pattern`)
   + curated seed list (~50–100 hand-written combos per cloud covering the 90% case:
   web tier, LB+ASG, serverless, DB+cache, container platform, VM+config-agent…).
4. Nightly refresh job + checksummed artifacts committed under `platform/data/catalog/`
   (versioned; the running app reads the pinned artifact — no runtime dependency on
   external APIs).

### 5.3 Preference facets & ranking
Entry ↔ (provider, cm_tool, output_type) compatibility drives: filter (hide AWS-only when
GCP selected), boost (preferred tool's vocabulary preferred in templates), and — once
telemetry exists (§6) — per-user acceptance priors ("suggestion based on user's
preference combo" becomes a learned ranking, not just a static filter).

### 5.4 Anti-hallucination guardrail (fixes G6)
Post-filter every Tier-2 suggestion: extract service-ish tokens from `template`, verify
against the catalog for the selected provider; drop or repair unknowns. Optional
upgrade: grammar-constrain the service-name field when the gateway supports enum
constrained decoding. Golden eval set: ~50 prompts × 3 clouds × 4 tool settings, run in
CI; metric = hallucinated-service rate (target 0) + category validity (100%).

---

## 6. UX & latency mechanics (the "no lag" contract)

| Moment | What happens | Budget |
|---|---|---|
| Keystroke → paint | Tier 0 fuzzy match (client) | <16 ms (same frame) |
| Keystroke → smart rows | Tier 1 index query (debounced 100 ms, abortable) | <50 ms p95 server |
| Pause ≥200 ms → enrich | Tier 2 LLM (cached prefix-bucket first) | p95 <1.5 s warm; hard 3 s |
| Late Tier-2 result | Merge in-place, dedupe, **re-anchor** if user typed through it | no reflicker |
| Failure anywhere | Silent degrade to lower tier (extended `degraded` contract) | invisible |

Additional mechanics adopted from research:
- **Cache-delay discipline**: slight delay before presenting cached LLM rows (matches
  typing rhythm; Copilot ablation finding).
- **Ignored-suggestion suppression**: a dismissed suggestion doesn't resurface for the
  same query (we have this via `dismissedQueryRef`; extend to Tier 1/2 rows).
- **Empty-state warm-up**: on focus with empty box, prefetch preference-aware starters
  (replace the 3 fixed featured chips with top-N for the selected provider+tool).
- **Telemetry (fixes G7)**: emit `suggestion_shown / accepted / dismissed` with
  `{tier, source, category, provider, cm_tool}` → analytics table; weekly report feeds
  ranking priors and catalog gap-finding (queries with zero good matches = catalog TODOs).
- Feature flag `prompt_suggestions_v2` for safe rollout/rollback (standard in the
  researched production stacks).

---

## 7. Rollout plan

### Phase 0 — Quick wins (1–2 days)
- Remove `localMatches.length > 0` gate on LLM lane.
- Wire `provider` + project `cm_tool` into the request; server resolves from project.
- Persona → multi-cloud + config-engineer; inject prefs into prompt tail.
- Timeout 20 s → 4 s; `max_tokens` 300 → 200; route suggestion lane to fast local model.
- Static catalog: add GCP/Azure top-20 + 10 combo entries (nginx/cron on EC2/GCE/VM) so
  Tier 0 improves immediately.
- Re-anchor behavior in `PromptCanvas`.
- Verify: existing `PromptSuggestions.test.tsx` + `PromptCanvas.suggestions.test.tsx`
  green; manual keystroke walkthrough on all 3 provider pills.

### Phase 1 — Catalog + Tier 1 index (3–5 days)
- Build scripts (§5.2) → committed catalog artifacts; nightly refresh.
- `services/suggestion_index.py` + `/api/prompt-suggestions/instant`; client loads
  preference-filtered slice; fuzzy matcher replaces substring scorer.
- Anti-hallucination post-filter on Tier 2; golden eval set in CI.
- Verify: p95 instant-row latency <50 ms (load test); typo queries resolve
  (`clodfunwatch`, `k8s`, `obj stroage`).

### Phase 2 — LLM lane upgrade (2–3 days)
- Stable-prefix prompt layout (KV-cache friendly) + prefix-bucket server cache.
- Guided JSON where gateway supports; streaming NDJSON optional flag.
- Preference-conditioned digest in system prompt (nightly-generated per combo).
- Verify: TTFT improvement measured on Splash (APC hit-rate metric); cache-hit ratio
  on repeated typing sessions >60%.

### Phase 3 — Learning loop (ongoing)
- Telemetry pipeline → acceptance priors per (user/project, provider, tool).
- Combo-graph expansion from mined architectures + observed gaps.
- Monthly catalog refresh review; new-service onboarding checklist.

### Risks & mitigations
- **Catalog staleness** (clouds ship services monthly) → nightly refresh + CI drift
  check + versioned artifacts.
- **Client bundle size** → per-provider lazy slices; fallback to server Tier 1 if slice
  >500 KB gz.
- **Small-model combo quality** → A/B via telemetry; escalate lane model if composite
  acceptance < baseline.
- **Over-constrained decoding** → keep `mixed` escape hatch; prefer post-validation over
  hard enums for service names.
- **GCP/Azure long tail** → start with top ~100 services each (covers mainstream usage);
  long-tail served by Tier 2 with catalog post-validation.

### Success criteria
- Keystroke→visible-suggestion p50 <100 ms (Tier 0/1) on landing page.
- Tier-2 enrichment p95 <1.5 s warm; zero 20 s stalls.
- Hallucinated-service rate = 0 on golden eval (3 clouds × tool combos).
- Acceptance rate per tier tracked; dismissed-rate trending down after re-anchor +
  suppression.
- All 3 providers × 4 cm_tool settings produce preference-correct suggestions
  (manual matrix + automated tests).

---

## 8. Sources (research rounds, Dec 2026)

1. VS Code blog — *Building the new GitHub Copilot Inline Suggestions Model* Part One/Two
   (speculative decoding, progressive reveal, cache-delay/debounce ablations, prompt
   trimming + cached tokens): code.visualstudio.com/blogs/2026-09-{16,23}
2. arXiv 2611.33314 — *Building a Unified Inline Code Editing Model for GitHub Copilot*
   (time-to-display −6.77%, output tokens −58.93%).
3. github.blog — *Evolving Copilot's NES through custom model training* (low-latency
   task model; know when not to suggest).
4. Qdrant — *Semantic Search As You Type* + tutorial (prefix embedding cache,
   `recommend`+`lookup_from`, dual-path race, batched multi-query merge; 1–16 ms).
5. Engineering Atlas — *Types of search* (edge-n-grams index-time-only, FST completion
   suggester, hybrid+RRF).
6. Microsoft Learn — *Hybrid Search Overview* (BM25+vector, RRF merge).
7. ai-patterns.app — *Prompt Autocomplete* UX spec (debounce/min-length/abort/re-anchor/
   a11y; "under a second or don't ship").
8. chatcn / uiarc / zyeon docs — production ghost-text components (160–450 ms debounce,
   re-anchor trick, IME safety, silent failure, word-wise accept).
9. vLLM docs — *Automatic Prefix Caching*; PrefixBench-H100 (arXiv 2609.19657);
   wais benchmarks (−99.7% p95 TTFT @2 k-token shared prefix; eviction cliff).
10. XGrammar / vLLM structured-decoding blog / SGLang / Together docs (guided JSON,
    over-constraint caveat).
11. fusejs.io, leeoniya/uFuzzy benchmarks, fzf-for-js (subsequence fuzzy at our scale).
12. HashiCorp Terraform Registry API docs (provider/module search endpoints).
13. Repo evidence: `platform/backend/services/prompt_suggestions.py`,
    `platform/backend/routers/prompt_suggestions.py`,
    `platform/frontend/pipeline/promptSuggestions.ts`,
    `platform/frontend/pipeline/PromptCanvas.tsx`,
    `platform/frontend/settings/CmSettingsPanel.tsx`,
    `platform/backend/routers/workflow.py` (`_enforce_cm_tool_gate`),
    `aws_production_architectures_1000.json`.