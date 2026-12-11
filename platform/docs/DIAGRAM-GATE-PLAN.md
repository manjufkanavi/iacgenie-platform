# Platform Design: AI Infrastructure Diagram Gate (next-ai-draw-io sidecar)

Status: APPROVED for execution · Author: platform architect (Hermes default profile) · Date: 2026-12-11
Board: `iacgenie-platform` · Mission cards: T1–T7 below.

## 1. Goal

After a user enters a prompt and answers the CLARIFY questions, IaCGenie must render a **beautiful AWS
architecture diagram** of the refined spec BEFORE code generation. The user reviews/edits the diagram,
**approves the design**, and only then does CODING run — with the approved diagram as an authoritative
input to the coder.

```
prompt → CLARIFY (Q&A) → [NEW] DIAGRAM render → user reviews/edits → approve/reject
                                                    │                    │
                                             MinIO artifact      CODING (diagram-aware) → plan gate → apply
```

## 2. Why next-ai-draw-io (selection rationale)

- Apache-2.0, ~37.5k★ (verified via GitHub API 2026-12-11) — fully permissive, matches licensing bar.
- NL → real draw.io canvas with the official `aws4` shape library; exports `.drawio/.png/.svg`.
- 25 providers incl. OpenAI-compatible preset → Splash (`http://host.docker.internal:8000/v1`) or
  Ollama works; `AI_MODELS_CONFIG` / admin panel allow server-side model config (no per-user keys).
- Self-hostable via Docker (`docs/en/docker.md`, offline deployment guide).
- Alternative considered: vendoring `mingrammer/diagrams` (MIT) — rejected for v1 because it cannot give
  the interactive edit-then-approve UX (static PNG only); kept as future fallback.

## 3. Architecture decision: sidecar service (NOT vendored into frontend/backend)

- New compose service **`iacgenie-diagrammer`** running next-ai-draw-io self-hosted, bound to
  `127.0.0.1:6002` (port 6002 = upstream default; confirmed free on the dev stack).
- IaCGenie backend talks to it over HTTP from inside the compose network. The browser talks to it via
  the frontend nginx reverse-proxy path `/diagrammer/` (same-origin, no CORS, no new public port in prod).
- Fork maintained at `github.com/manjufkanavi/next-ai-draw-io` (Apache-2.0; keep LICENSE + NOTICE).
- Rationale: zero coupling to our React app; upgrades are image bumps; the editor UX (chat-edit,
  version history) comes for free and is what makes "review the design before approving" real.

## 4. Pipeline integration (minimal-diff — piggyback the EXISTING human-review gate)

Critical constraint from the existing engine (`platform/backend/modules/workflow_engine/orchestrator.py`):
the approve→resume protocol is fragile — a missing `human_review_decision=approved` stamp makes the graph
re-run CLARIFY forever; `human_review` is a SINK node so a second gate re-enters at START. Therefore we
do NOT add a new LangGraph node or a new session state. We enrich the EXISTING gate:

1. **Render trigger:** in `_node_clarify`, after `refined_spec` is produced (already stored in
   `metadata["refined_spec"]`), enqueue Celery task `generate_diagram_task(session_id)` alongside the
   existing HUMAN_REVIEW transition. Task builds the diagram and never blocks the clarify result.
2. **Diagram task (backend):** POST `{spec}` to the sidecar's generation endpoint → receive `.drawio` XML
   → also request PNG/SVG render → upload BOTH to MinIO (`diagrams/<session_id>/design.drawio|design.svg`)
   → stamp job metadata `diagram_artifact_key`, `diagram_svg_key`, broadcast WS event `diagram_ready`
   on `/api/workflow/{id}/ws`.
3. **GeneratorUI:** on `diagram_ready` (or status poll fallback), show a **DesignReviewPanel** between the
   clarify transcript and the Approve & Continue button: SVG preview + "Open in editor" (link/iframe to
   `http://127.0.0.1:6002` session) + existing Approve & Continue / Abort buttons unchanged.
4. **Edit loop:** user edits in the sidecar editor → on return, "Re-export" re-saves the edited XML to
   MinIO (PATCH endpoint) → same approval flow.
5. **Approve stamps the artifact:** `approve_review` already stamps `human_review_decision=approved`;
   extend the same route to copy `diagram_artifact_key` into job metadata `approved_diagram_key`.
6. **CODING consumes the approved diagram:** `_node_coding` loads `approved_diagram_key` from MinIO and
   injects the diagram (service list + topology summary derived from the XML, plus the .drawio reference)
   into the coder prompt as the authoritative design. Coder output must match the approved picture.
7. **Failure mode:** if diagram generation fails (sidecar down/model error), the gate still works — the
   panel shows a warning + "skip diagram" (spec-only approval). Never block code gen on the diagram.

## 5. Model wiring

- Sidecar env: `AI_PROVIDER` OpenAI-compatible preset → base URL `http://host.docker.internal:8000/v1`,
  model `unsloth/Qwen4-35B-A3B-MLX-4bit`, dummy key. Splash Host-header quirk: sidecar container must send
  `Host: 127.0.0.1:8000` OR Splash must be restarted with `--allowed-host host.docker.internal`
  (invasive — prefer Host header if the sidecar supports custom headers; otherwise fall back to a tiny
  nginx shim inside the diagrammer image). VERIFY during T3; do not assume.
- Upstream warns small models produce broken draw.io XML. Qwen4-35B passes/fails empirically in T3/T7;
  fallback documented in risks.

## 6. run_local.sh integration (CRITICAL — user-mandated)

`platform/run_local.sh` is the single entrypoint for the local stack. It must BUILD and START the
diagrammer pod like every other service:

- New compose override service `iacgenie-diagrammer` in
  `infra/docker-compose/environments/dev/docker-compose.override.yml` (dev scope file — the file whose
  header says "only services platform/ needs"; this service now qualifies).
- Base file `infra/docker-compose/docker-compose.base.yml` gets the canonical service definition
  (image `${IACGENIE_DIAGRAMMER_IMAGE:-iacgenie-diagrammer:latest}`, container_name
  `iacgenie_diagrammer`, port `127.0.0.1:6002:6002`, healthcheck, networks).
- Image build: `infra/docker-compose/build/` gains a Dockerfile context for next-ai-draw-io
  (multi-stage: npm ci → next build → node runtime, pinned Node 22 per repo baseline).
- `run_local.sh`: add diagrammer to the service list in usage text, `up` (build-if-missing like other
  images), `ps`, `logs`, `verify` (health probe `curl -f 127.0.0.1:6002`), `down` untouched.
  Remember the runbook rule: `run_local.sh up` REUSES existing tags and never rebuilds — the script must
  build `iacgenie-diagrammer:latest` when the tag is absent.
- Dev `.env.example`: `IACGENIE_DIAGRAMMER_IMAGE`, `DIAGRAMMER_URL=http://iacgenie-diagrammer:6002`,
  `AI_MODEL_*` passthrough vars.
- Ansible parity: the VM deploy path (`infra/ansible` roles / iacgenie-deploy repo) gets the same service
  in its compose template — flag in T2 body; VM rollout is tracked as follow-up card, not blocking.

## 7. Security & licensing

- Sidecar binds 127.0.0.1 only (VM: Cloudflare Tunnel + nginx vHost later; not in scope now).
- No secrets in the sidecar; AI key stays server-side env (Splash needs none).
- Apache-2.0: keep upstream LICENSE/NOTICE in fork; third-party attribution in platform/docs/LICENSING.md
  gets a diagrammer entry (T2).
- AWS icons: official AWS Architecture Icons are FREE (aws.amazon.com/architecture/icons — customers may
  use them for architecture diagrams; © Amazon; no endorsement implied; no modification). draw.io's
  aws4 library ships them. Cost to AWS: $0. Icon assets are not open source — fine for internal use.

## 8. Risks & mitigations

| Risk | Mitigation |
|---|---|
| Qwen4-35B emits malformed draw.io XML | T3 empirical test; fallback: stronger model via provider config, or structured-XML retry prompt; last resort mingrammer/diagrams static backend |
| Splash Host-header 403 from sidecar container | Verify in T3; nginx shim or `--allowed-host` restart (flag to user before invasive step) |
| Port 6002 collision on dev Mac | Checked pre-flight in T2 (lsof); configurable via env |
| Frontend rebuild/stale-bundle traps | Follow runbook: arm64 platform build, full canonical compose invocation, prove image swap |
| Diagram failure stalls pipeline | Failure never blocks approval (degrade to spec-only gate) |

## 9. Task breakdown (board: iacgenie-platform, executor chain: Claude Code plan → mini executes)

| Card | Title | Assignee | Depends on |
|---|---|---|---|
| T1 | Fork next-ai-draw-io + verify self-host build + Splash model smoke | iacgenie-devops | — |
| T2 | Compose service `iacgenie-diagrammer` (base+override+Dockerfile+.env) + run_local.sh integration (CRITICAL) | iacgenie-devops | T1 |
| T3 | Backend: `generate_diagram_task` Celery task + MinIO artifacts + `diagram_ready` WS event + approve-route stamping | iacgenie-backend | T2 |
| T4 | Frontend: DesignReviewPanel (preview/edit/approve) wired to WS + status fallback | iacgenie-frontend | T3 |
| T5 | Coding-agent wiring: approved diagram injected into coder prompt (diagram-aware codegen) | iacgenie-backend | T3 |
| T6 | Docs + licensing: platform/docs/DIAGRAM-GATE.md, LICENSING.md entry, DEV-STACK.md service row | iacgenie-product | T2,T3,T4,T5 |
| T7 | E2E verification via Playwright MCP: prompt → clarify → diagram → approve → code; screenshot delivery | iacgenie-qa | T4,T5 |

Execution rules (all cards): MANDATORY WORKFLOW = Claude Code plan mode produces the plan file →
supervisor reviews → mini executes the plan → supervisor verifies gates → commit + push → kanban complete.
One task at a time, sequential. Commit after every task. Push verified against `git ls-remote origin main`.
