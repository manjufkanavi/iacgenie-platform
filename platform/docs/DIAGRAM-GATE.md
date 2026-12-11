# AI Infrastructure Diagram Gate

Status: shipped (T1–T5) · Design rationale: [`DIAGRAM-GATE-PLAN.md`](DIAGRAM-GATE-PLAN.md)

## Overview

After you enter a prompt and answer the CLARIFY questions, IaCGenie renders an
**AWS architecture diagram** of the refined infrastructure spec **before** any
code is generated. The diagram is produced by a self-hosted
[next-ai-draw-io](https://github.com/dayuanjiang/next-ai-draw-io) sidecar
(`iacgenie_diagrammer`) driven by your local model server (Splash by default).
You review it — preview, edit in the full draw.io editor, or re-export hand-edited
XML — and **approve the design**; only then does the CODING stage run, with the
approved diagram injected into the coder prompt as the authoritative design.

If diagram generation fails (sidecar down, model error, timeout), the gate
degrades gracefully: the approval panel shows a warning and you can still
approve the spec on its own. Code generation is never blocked on the diagram.

## Architecture

```
prompt ──▶ CLARIFY (Q&A) ──▶ generate_diagram_task (Celery, worker)
                                    │
                                    ▼
                 iacgenie_diagrammer:3000  (next-ai-draw-io sidecar, host 127.0.0.1:6002)
                                    │  AI_BASE_URL = http://iacgenie-splash-proxy:8000/v1
                                    ▼
                 iacgenie-splash-proxy (nginx, rewrites Host → 127.0.0.1:8000 = Splash)
                                    │
                                    ▼  .drawio XML (+ SVG preview)
                 MinIO  diagrams/<session_id>/design.drawio + design.svg
                                    │  WS event `diagram_ready` on /api/workflow/{id}/ws
                                    ▼
                 DesignReviewPanel (preview · open editor · re-export)
                                    │  Approve & Continue
                                    ▼
                 approval stamps `approved_diagram_key` in job metadata
                                    │
                                    ▼
                 CODING — diagram block (services + topology from the XML)
                          injected into the coder prompt
```

The approve→resume protocol piggybacks the EXISTING human-review gate: no new
LangGraph node, no second gate. Approval already stamped
`human_review_decision=approved`; the same route now also copies
`diagram_artifact_key` into `approved_diagram_key`.

## Components

| Piece | Where | Role |
|-------|-------|------|
| `iacgenie_diagrammer` | compose service `iacgenie-diagrammer`, host `127.0.0.1:${DIAGRAMMER_PORT:-6002}` → container `:3000` | Self-hosted next-ai-draw-io fork; NL → draw.io canvas with the official `aws4` shape library; exports `.drawio`/`.svg`. Image built from the pinned fork ref if the tag is absent. |
| `iacgenie_splash_proxy` | compose service `iacgenie-splash-proxy`, in-network `:8000` (no published port) | Tiny nginx shim that rewrites the `Host` header to `127.0.0.1:8000`, which Splash accepts (see Troubleshooting). |
| Backend diagram task | `celery_worker.generate_diagram_task` (queue `generations`) | POSTs the refined spec to the sidecar, stores `diagrams/<sid>/design.drawio` + `design.svg` in MinIO, broadcasts `diagram_ready`. Failures are logged and non-blocking. |
| Frontend panel | `platform/frontend/pipeline/DesignReviewPanel.tsx` (wired in `GeneratorUI.tsx`) | SVG preview + "Open in editor" + Re-export, shown between the clarify transcript and the Approve & Continue button. |
| API endpoints | `platform/backend/routers/workflow.py` | `GET /api/workflow/{session_id}/diagram` (poll fallback for the WS event), `POST /api/workflow/{session_id}/diagram/re-export` (PATCH registered too; stores hand-edited mxGraphModel XML back to MinIO). |

Both diagram services sit on the dedicated `iacgenie-diagram-net` segment
(backend + celery worker attach as peers) and are gated behind compose
`profiles: [dev]`.

## Configuration

All knobs live in the dev `.env` (`infra/docker-compose/environments/dev/.env`):

| Variable | Default | Meaning |
|----------|---------|---------|
| `DIAGRAMMER_IMAGE` | `iacgenie-diagrammer:t1` | Sidecar image tag; `run_local.sh up` builds it from `infra/docker-compose/build/diagrammer/` when missing. |
| `DIAGRAMMER_PORT` | `6002` | Host port (loopback-only) for the draw.io editor UI. |
| `DIAGRAMMER_REPO` | `github.com/manjufkanavi/next-ai-draw-io` | Fork used by the image build. |
| `DIAGRAMMER_REF` | `5a0dd0f…` (full SHA in compose) | **Pin** of the fork commit the image is built from — bump deliberately, not incidentally. |
| `DIAGRAMMER_AI_PROVIDER` | `custom` | OpenAI-compatible provider preset inside the sidecar. |
| `DIAGRAMMER_AI_MODEL` | `unsloth/Qwen4-35B-A3B-MLX-4bit` | Model served by Splash for diagram generation. |
| `DIAGRAMMER_API_KEY` | `local-no-key-needed` | Must be ASCII — sent as `Authorization: Bearer`. Splash needs none. |
| `DIAGRAMMER_BASE_URL` | `http://iacgenie-splash-proxy:8000/v1` | Never point this at the host directly (Host-header trap below). |
| `DIAGRAMMER_ADMIN_PASSWORD` | *(empty)* | Optional password for the sidecar admin panel (server-side model config). |
| `DIAGRAMMER_URL` | `http://iacgenie-diagrammer:3000` | In-network URL the backend/worker call. |
| `DIAGRAM_TIMEOUT_SECONDS` | `300` | Per-attempt generation timeout for `generate_diagram_task`. |
| `COMPOSE_PROFILES` | `dev` (dev `.env`) | The diagram pair is `profiles: [dev]` — dormant unless set, exactly like floci. |

## Troubleshooting

- **Splash returns 403 for the sidecar** — Splash validates the `Host` header
  and rejects `host.docker.internal:8000`; the Next.js app cannot inject a
  custom `Host`. That is why `iacgenie-splash-proxy` exists: nginx forwards to
  `host.docker.internal:8000` while setting `Host: 127.0.0.1:8000`, the value
  Splash accepts. **Do not** restart Splash with `--allowed-host` and do not
  point `DIAGRAMMER_BASE_URL` at the host.
- **Broken/garbled draw.io XML** — small models sometimes emit malformed
  draw.io markup. Fallbacks in order: pick a stronger model in the sidecar
  admin panel (or via `DIAGRAMMER_AI_MODEL`), retry (fresh generation), and as
  a last resort approve spec-only while the diagram issue is investigated.
- **Sidecar down / unhealthy** — the pipeline degrades, it does not stall:
  `generate_diagram_task` logs the failure, no `diagram_ready` event fires, and
  the review panel falls back to spec-only approval. Restart with
  `./platform/run_local.sh up iacgenie-diagrammer`; verify with
  `curl -f http://127.0.0.1:6002`.
- **"My env changes do nothing" in the sidecar** — the admin panel persists
  state to `/app/data/settings.json` (named volume `iacgenie_diagrammer_data`)
  and **settings.json overrides the container env vars**. A stale file from an
  earlier experiment wins over `DIAGRAMMER_AI_MODEL` etc. Edit the values in
  the admin panel or delete the volume to reset.
