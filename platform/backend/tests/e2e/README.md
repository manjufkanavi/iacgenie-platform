# VFY-1.6 — Phase-1 E2E (`vfy_phase1.py`)

End-to-end verification of the OpenTofu verify/repair loop against the **live
dev stack** (backend `127.0.0.1:3003`, frontend `127.0.0.1:3002`).

## What it proves

| Section | Claim |
|---------|-------|
| s0 | Stack healthy; LLM scaffolds (host-rewrite proxy `:18000`, shim `:8080`) live inside backend **and** celery containers |
| s1 | `POST /api/auth/login` mints a working JWT |
| s2 | Generator fixture prompt → clarify gate → approve → workflow reaches terminal state; Redis `workflow:*` events collected |
| s4 | Real `tofu fmt/init/validate` via `POST /api/tofu/<sid>/<stage>` → all green |
| s5 | **Forced repair**: corrupt `main.tf` (undeclared variable) → real validate failure + diagnostics → orchestrator walker (real `TofuRunner`, real Redis broadcast, stubbed coder) repairs within bounds → validate green again; `tofu_runs` rows (attempts ≥ 2), `repair_attempt` event, `audit_logs` rows asserted |
| s6 | **Negative**: degenerate unfixable error → identical-diagnostics trip → `HUMAN_REVIEW` (never silent `FAILED`); complements `pytest tests/test_orchestrator_verify_loop.py` |
| s7 | Golden-path regression: workspace files readable (Monaco source), status sane, frontend serves |

## Prerequisites

- Dev stack up (`./platform/run_local.sh up`), containers named `iacgenie_backend` / `iacgenie_celery_worker`.
- LLM scaffolds injected per skill **iacgenie-local-dev** (proxy + shim die on container
  recreation because `/tmp` is tmpfs). Without them s2 is reported **BLOCKED** and the
  non-LLM sections fall back to a seeded workspace.
- `docker` CLI reachable from the host (the script injects `incr/*.py` helpers into the
  backend container and uses it for SQL + driver runs).

## Run

```bash
cd platform/backend
python3 tests/e2e/vfy_phase1.py                     # full run (~5-15 min; generation dominates)
python3 tests/e2e/vfy_phase1.py --only s0,s1        # quick subset
python3 tests/e2e/vfy_phase1.py --skip-generation  # non-LLM sections on a seeded session
python3 tests/e2e/vfy_phase1.py --session-id vfy13demo --only s4,s5
```

Identity: defaults to the task-spec `alice@example.com/password` (env `E2E_EMAIL` /
`E2E_PASSWORD`). If that row misbehaves (see QA report §Anomalies — VFY-1.6 finding),
pass a working dev identity via `E2E_FALLBACK_EMAIL` / `E2E_FALLBACK_PASSWORD`; the
script records the anomaly and continues. **Auth rate limit is 5 logins / 300 s per IP —
the script logs in once per run; do not hammer it in a loop.**

Artifacts land in `tests/e2e/e2e-results/` (run.log, per-section JSON evidence,
collected Redis event streams, driver traces, `vfy_phase1_results.json`).
Exit code 0 = no FAILED section (BLOCKED/SKIP allowed with reasons), 1 otherwise.

## Pytest wrapper

`test_vfy_phase1_e2e.py` runs the whole suite as ONE pytest test, skipped unless
`IAGENIE_E2E=1` is set (it needs the live stack and mutates dev data):

```bash
IAGENIE_E2E=1 python3 -m pytest tests/e2e/test_vfy_phase1_e2e.py -q -s
```

## Layout

```
vfy_phase1.py            host-side driver (stdlib only)
incr/vfy_event_collector.py   in-container Redis pub/sub collector
incr/vfy_sql.py              in-container SQL runner (asyncpg, DATABASE_URL)
incr/vfy_driver_walk.py      in-container orchestrator node-walker (pos/neg modes)
fixtures/*.tf              good / broken (undeclared var) / fixed (declared var)
```

The walker stubs ONLY the coder agent (deterministic repair output); every other
collaborator is the real production component. Graph wiring itself is pinned by
`tests/test_orchestrator_verify_loop.py` (offline, 9 tests).