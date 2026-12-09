# VFY-4.1 — Security Review: Verify Surface (Guardrail + Hardening)

Status: FINAL · Reviewer: iacgenie-security · Date: 2026-12-09
Scope: `/api/tofu/*`, `/api/code/*`, TofuRunner transports (inline+sidecar), tofu-runner
container, Floci wiring, sim transformer, WS endpoints, audit logging, rate limiting,
compose hardening, secrets presence.
Method: static review of every route/helper in the VFY path + black-box probing against the
live dev stack (backend on 127.0.0.1:3003, floci on :4566) with minted HS256 test identities
(owner `vfy-owner-001`, outsider `vfy-outsider-002`) — the only credentials used were test
tokens signed with the dev stack's own JWT_SECRET via `docker exec` on a stack this reviewer
administers. No real user data or credentials were touched.

Evidence files (working notes, not committed): scratch probe batteries
`prefix_probes.sh` / `round2_probes.sh` and their outputs.

---

## Findings register

| ID | Severity | Area | Finding | Status |
|----|----------|------|---------|--------|
| SEC-01 | **Critical** | tofu_runner | Backend secrets (JWT_SECRET, DB/Redis/MinIO creds) inherited by every tofu child process; exfiltratable via `data "external"` program execution during plan/apply into plan output/logs/artifacts | FIXED (env allow-list) |
| SEC-02 | **High** | ws_pipeline | `/ws/{session_id}` accepted unauthenticated handshakes and pushed `session_info` for ANY session id (auth result computed then discarded) | FIXED (pre-accept auth, 403) |
| SEC-03 | **High** | rate_limiting | `x-testing: true` request header disabled the GLOBAL rate-limit middleware — defeating login brute-force budgets (5/300s) for any caller | FIXED (bypass removed) |
| SEC-04 | **High** | sidecar | tofu-runner sidecar `POST /run` had NO authentication — any container on the network could execute tofu stages against any session workspace (proved live: HTTP 200 execution) | FIXED (shared-secret gate + body cap) |
| SEC-05 | **Medium** | deployments WS | `deployment_logs_websocket` accepted without auth (latent: router currently UNMOUNTED — app_factory wires `routers.crud`'s deployments_router, live route table has no such WS; frontend hook targets it, so mounting it would have exposed log streams anonymously) | FIXED (pre-accept auth) + mount-status documented |
| SEC-06 | **Medium** | rate_limiting | Client keying trusted the FIRST `X-Forwarded-For` entry — client-forgeable even THROUGH our nginx (`$proxy_add_x_forwarded_for` appends), allowing rate-limit evasion by XFF rotation | FIXED (last-entry trust) |
| SEC-07 | **Medium** | command_agents | GIT_PUSH executed `sh -c "git add . && git commit -m … && git push …"` — shell interpreter on state-derived strings (shlex.quote mitigated injection but violated the argv-only policy and the plan's explicit kill-list) | FIXED (argv sequence, no shell) |
| SEC-08 | **Medium** | code.py `/save` | `workspace_id` interpolated into `/tmp/workspace/<id>/<path>` WITHOUT validation (traversal primitive; presently gated only by the RBAC project lookup) + unbounded ETag cache | FIXED (allow-list + containment check + cache cap) |
| SEC-09 | **Medium** | sidecar transport | `_run_via_sidecar` used blocking `urlopen` inside async `run()` — one slow apply could freeze the API event loop up to 600 s | FIXED (`asyncio.to_thread`) |
| SEC-10 | **Medium** | compose/network | tofu-runner sat on the FLAT `iacgenie-backend` bridge with postgres/redis/minio/keycloak/gitea/openbao — contra plan §7 "network segmented" | FIXED (dedicated `iacgenie-runner-net`; datastores unreachable) — residual egress noted below |
| SEC-11 | **Low** | workspace_security | `validate_path(".")` normalised to `"."` and passed → `_flush_files` write onto a directory → unhandled IsADirectoryError → HTTP 500 (live-proved) | FIXED (reject `.`/empty) |
| SEC-12 | **Low** | auth_middleware | Non-expiry token failures (bad signature/issuer/audience/malformed) fell through to the generic handler → HTTP 500 instead of 401 (live-proved) | FIXED (mapped to 401) |
| SEC-13 | **Low** | tofu.py | `_last_results` cache grew unbounded (2 keys per stage run, never evicted) | FIXED (FIFO cap 2000) |
| SEC-14 | **Low** | nginx edge | No `client_max_body_size` — chunked/oversized bodies reached the API process before the Content-Length check could matter | FIXED (6m ceiling at the edge) |
| SEC-15 | **Info** | secrets | Dev JWT secret is 24 bytes (< RFC 7518 minimum 32 for HS256); PyJWT warns. Prod template enforces `:?` presence but not length | TICKET (dev-only today; prod .env governance) |
| SEC-16 | **Info** | workflow WS | `/api/workflow/{id}/ws` accepts the handshake THEN sends an auth-error JSON and closes (no business data leaks — verified live). Pre-accept rejection would be tidier | Accepted (behaviour correct; pattern noted) |
| SEC-17 | **Info** | runner egress | After SEC-10 the runner still has general internet egress (bridge NAT) — required for provider registry downloads. True registry-only egress needs an egress proxy/firewall | TICKET (follow-up infra hardening) |

Zero unresolved Critical/Medium after this revision — see per-finding evidence and fix SHAs below.

---

## Detailed findings & evidence

### SEC-01 (Critical) — Secret inheritance into tofu child processes

**Vector.** `TofuRunner._child_env()` built the child environment with `dict(os.environ)`.
The backend/worker containers carry `JWT_SECRET`, `POSTGRES_PASSWORD`, `DATABASE_URL`
(embeds password), `MINIO_SECRET_KEY`, `REDIS_PASSWORD` plus OpenBao-injected values
(compose `docker-compose.base.yml` environment blocks; runtime injection via
`inject-secrets.sh`). OpenTofu evaluates `data "external"` sources during **plan/apply** by
executing an arbitrary program from the configuration with the child environment
(Terraform/OpenTofu `external` data-source semantics). A malicious-but-legitimate flow —
upload `.tf` via the sanctioned `POST /api/tofu/{sid}/{stage}` files channel, run `plan`,
read the plan JSON/artifacts/logs — exfiltrates every inherited secret. `JWT_SECRET` forges
platform-wide admin sessions.

**Pre-fix proof (live, 2026-12-09).**
```
docker exec iacgenie_backend python3 -c "...TofuRunner()._child_env(None)..."
JWT_SECRET inherited by tofu child env: True
POSTGRES_PASSWORD inherited by tofu child env: True
DATABASE_URL inherited by tofu child env: True
MINIO_SECRET_KEY inherited by tofu child env: True
REDIS_PASSWORD inherited by tofu child env: True
```

**Fix.** `_child_env` now builds from an explicit allow-list (`_SAFE_CHILD_ENV_EXACT` ∪
prefixes `TF_`/`LC_`); `extra_env` (simulation overrides) still merges last. Verified
post-fix: all five probes return False (below). Residual: while stages run INLINE in the
backend, a same-uid program could still read `/proc/1/environ` (PID 1 owns the secrets);
full isolation comes from running stages in the sidecar (clean env by construction) —
transport now hardened (SEC-04/09) and mode-flip is a gated follow-up (ticket).

### SEC-02 (High) — Unauthenticated pipeline WebSocket

**Pre-fix proof (live).** `websockets.connect("ws://127.0.0.1:8010/ws/vfy-probe-session-001")`
(no token) → CONNECTED (101) and immediately received:
`{"type":"session_info","session_id":"vfy-probe-session-001","data":{"active":false,...}}`
— anonymous session-status oracle for any id. Code: `routers/ws_pipeline.py` called
`_authenticate_websocket(token)` and **discarded the result**, then accepted unconditionally.

**Fix.** Shared `utils/ws_auth.py::authenticate_websocket` (query `?token=*** or Bearer
header, same contract as workflow.py); handler rejects the handshake (`close(code=1008)`
before `accept()` ⇒ HTTP 403, zero data) on failure. Post-fix probe: 403 without token,
101 + data with valid token.

### SEC-03 (High) — `x-testing` header rate-limit bypass

**Pre-fix proof (live).** `POST /api/auth/login` (budget 5/300 s): attempts 1–5 → 422,
6–7 → **429**; identical burst with `x-testing: true` → 422 ×7, **no 429 ever**. Any
anonymous caller could disable global throttling (including credential-brute-force
protection) with one header.

**Fix.** Header bypass deleted; `ENVIRONMENT=test` / `TESTING=true` env switches retained
for legitimate harnesses. Post-fix probe: attempts 6–7 → 429 even with the header.

### SEC-04 (High) — Sidecar `/run` without authentication

**Pre-fix proof (live).** From inside the backend container (i.e. any workload on the
shared bridge): `POST http://iacgenie-tofu-runner:8080/run {"session_id":"…","command":"validate"}`
→ **HTTP 200** with a real StageResult (`stage: validate, exit_code: 1`) — execution granted
to an unauthenticated caller.

**Fix.** `TOFU_SIDECAR_TOKEN` shared secret: sidecar compares `X-Sidecar-Token`
(constant-time, `hmac.compare_digest`, UTF-8 encoded, **fail-closed** on any encoding
fault) when configured, else 401 + startup warning; backend/worker send the header when
set. Request bodies capped at 64 KiB; malformed/absent Content-Length → 411, oversized →
413. Compose wires the env through all three services; dev secret generated into the
gitignored dev `.env`.

### SEC-05 (Medium) — Deployment-log WebSocket (latent)

`routers/deployments.py::deployment_logs_websocket` accepted and streamed
`deployment:logs:<dep_id>` to anyone. **Mount status verified**: the live app's route table
(extracted from the running process) contains NO such WS route — `app_factory.py` imports
`deployments_router` from `routers.crud`, and a WS handshake to the path returns 403
(unmatched). The frontend hooks (`useDeploymentLogs.ts`) nonetheless target exactly this
path, so any future mount would have instantly exposed anonymous log streams. Fixed at the
source (pre-accept auth) so the landmine is defused whichever way the router gets wired.

### SEC-06 (Medium) — XFF-first client keying

`_get_client_key` used `X-Forwarded-For.split(",")[0]`. Our nginx uses
`$proxy_add_x_forwarded_for` (APPENDS the real IP), so the first entry is whatever the
client forged — rotation defeated per-client limits even through the proxy. Fix: trust the
LAST entry (the one our proxy wrote); `X-Real-IP` branch dropped (nginx sets both; XFF-last
suffices); socket peer remains the fallback.

### SEC-07 (Medium) — `sh -c` GIT_PUSH

`agents/command_agents.py::_build_command` returned
`["sh","-c","git add . && git commit -m {quoted} && git push origin {quoted}"]`. Although
`shlex.quote` neutralised metacharacters, the pattern violated the platform argv-only
policy (plan §7 names it explicitly) and left shell-interpreter surface on state-derived
strings. Fix: `_build_git_push_sequence()` returns three argv vectors
(`git add -- .`, `git commit -m <msg>`, `git push origin <branch>`), executed sequentially
by `create_subprocess_exec`, stopping at first non-zero exit (preserving `&&` semantics);
leading-`-` branch names rejected (option-injection guard). `grep '"sh",' command_agents.py`
and `grep 'sh -c'` both empty post-fix.

### SEC-08 (Medium) — `/api/code/save` workspace_id

`full_path = os.path.join("/tmp","workspace", workspace_id, safe_path)` — `filepath` was
validated, `workspace_id` was NOT. Exploitation today is gated by the preceding RBAC lookup
(the id must resolve to a project row the caller owns, and project ids are UUID-shaped),
making this a latent primitive rather than an open write — but defence-in-depth was absent.
Fix: strict allow-list regex on `workspace_id` + resolved-path containment double-check
(mirroring routers/tofu.py) + bounded ETag cache (10 000 entries, FIFO eviction).

### SEC-09 (Medium) — Blocking sidecar call in async path

`_run_via_sidecar` invoked `urlopen` synchronously inside `async def run()` — a 600 s apply
would stall the entire FastAPI event loop (all tenants). Fix: blocking POST moved to
`_sidecar_post_blocking`, dispatched via `asyncio.to_thread`; timeout unchanged.

### SEC-10 (Medium) — Runner network segmentation

Plan §7 required the runner segmented to "registry + floci only". Reality pre-fix: the
sidecar joined the flat `iacgenie-backend` bridge hosting every datastore. Fix: new
`iacgenie-runner-net`; runner membership reduced to that segment; backend, worker and floci
dual-homed so RPC + simulated-apply endpoints keep working. Post-fix verification (below):
postgres/redis/minio unreachable from the runner; floci reachable; registry egress intact.
Residual: general internet egress remains (bridge NAT; provider downloads need it) —
registry-only egress requires an egress proxy → SEC-17 ticket.

### SEC-11/12/13/14 (Low)

- SEC-11: `path="."` → 500 pre-fix (live); `validate_path` now rejects `.`/empty → 400.
- SEC-12: bogus-signature token → 500 pre-fix (live); now mapped to 401 INVALID_TOKEN.
- SEC-13: `_last_results` FIFO-capped at 2000 keys.
- SEC-14: nginx `client_max_body_size 6m` on `/api/` (edge rejection of oversized/chunked
  bodies; complements the backend Content-Length 413 which cannot see chunked transfers).

### SEC-15/16/17 (Info)

As per register. SEC-15 note: `utils/jwt_utils.py` enforces presence + character diversity
but not the 32-byte RFC 7518 minimum; dev secret measured at 24 bytes (PyJWT
InsecureKeyLengthWarning observed during probing). Production templates must enforce
length — tracked as ticket.

---

## Checks that PASSED (verdict + citation)

1. **Argv-only exec in the VFY path** — `services/tofu_runner.py`: single spawn point
   `_spawn()` → `asyncio.create_subprocess_exec(*argv)`; closed command set
   `VALID_COMMANDS`; module policy comment intact. `routers/code.py` delegates to the same
   runner. Grep sweep `shell=True|os.system|popen|sh -c` across `routers/tofu.py`,
   `routers/code.py`, `services/tofu_runner*.py`: clean post-fix (the only historical hit,
   GIT_PUSH, is SEC-07).
2. **Path-traversal fuzz** — 8 malicious payloads via `POST /api/tofu/{sid}/fmt` files
   channel (`../../../../etc/evil.tf`, `/etc/passwd`, `a/../../escape.tf`, `..`,
   `....//....//x.tf`, `sub/../../../tmp/x.tf`, `ok.tf/../../x.tf`, double-encoded
   `%2e%2e%2f…`): **all 400** "Path traversal detected" pre-fix; benign control
   `benign/check.tf` → 200. Defence is triple-layered: `validate_path` normpath rules →
   `dest.resolve().relative_to(ws)` containment → runner session-id regex.
3. **Symlink escape** — planted `link.tf -> /etc/passwd` and `dirlink -> /etc` inside the
   sandbox, then `GET /api/tofu/{sid}/file/link.tf` and `…/file/dirlink/shadow`: **400**
   (resolve-follows-symlink containment). Uploads can only create regular files
   (`write_text`), so remote symlink planting is not possible.
4. **Quota / payload abuse** — stage limiter: 10×200 then 11th → **429 + Retry-After: 59**
   (live). Oversized 6 MB body → **413** (live). File-count cap 500, attempt bound 1–10,
   snapshot ceilings (200 files / 1 MiB per file) present in code. Identifier validation
   runs BEFORE quota accounting (hostile ids cannot burn others' budgets) — verified in
   `run_tofu_stage` ordering.
5. **Broken-.tf bomb** — 50× unterminated attrs + 200× brace soup + control chars →
   **200 with ok=false, exit 1, 69 structured diagnostics**; no 5xx, no hang (live).
6. **Concurrent apply race** — 3 simultaneous `POST …/apply` → all **409** with identical
   gate reason, zero 5xx, sandbox untouched (gate evaluated before any flush/snapshot
   side effect; per-session asyncio.Lock serialises actual execution).
7. **RBAC matrix (live)** — outsider token on fmt/status/file/apply/plan-approve/sim-report:
   **6×403**. Owner token: 200. No token: 401. Authorization model = workspace meta file
   (`user_id`/`project_id`) → `check_edit_permissions` fallback; the VFY-0.4 ownerId/
   user_id snake-case fix is intact in `utils/workspace_security.py`.
8. **Human gate** — apply refused 409 without an approved plan binding the semantic
   sha256 (router AND orchestrator `ApprovalService().check_apply_gate`, orchestrator.py
   ≈L879); sim guard `apply_guard` requires `IACGENIE_SIM_ENABLED` + `sim_target=floci` +
   permitting profile (≈L908); transform-profile output must pass `tofu validate` before
   apply executes.
9. **Secrets absence in sim path** — `services/sim_profiles.py` credential literals are
   exclusively `test`/`test` emulator dummies (L583-585, L765-767); `sim_lifecycle.py`
   boto3 clients use `_EMULATOR_ACCESS_KEY/_EMULATOR_SECRET_KEY` against the floci
   endpoint only; repo-wide `AKIA[A-Z0-9]{16}` sweep: **zero hits**; no tracked `.env`
   with real values (only `.env.example`/Jinja templates); floci published on 127.0.0.1
   only. The ONE real secret-flow defect was SEC-01 (inheritance INTO the child), now fixed.
10. **WS auth matrix (live, post-fix)** — `/ws/{sid}`: 403 no-token / 101+data valid-token;
    `/api/workflow/{sid}/ws`: auth-error-then-close without token (unchanged, correct);
    deployments WS: 403 (unmounted path; handler now auth-gated at source).
11. **Audit logging** — every mutating tofu endpoint writes `audit_logs`
    (`action="tofu.<stage>"`, user/ip/ua/details) best-effort under a 2 s timeout;
    sim-template/sim-destroy/sim-policy/plan-approve/plan-revoke/revert audited; file
    CONTENTS never logged (paths/counts only) — verified in `_audit` + module docstring.
12. **Container hardening (compose)** — tofu-runner: `read_only: true`, `cap_drop: ALL`,
    `user: "999:999"` (non-root), `no-new-privileges`, tmpfs `/tmp` noexec/nosuid, no
    published ports, cpu/mem/pids limits. Service-defaults anchor applies
    no-new-privileges + cap_drop ALL + log rotation platform-wide. Backend runs as
    non-root `appuser` (Dockerfile L82-84). Floci caps re-added minimally
    (SYS_CHROOT/SETUID/SETGID) with justification comment. Post-SEC-10: runner on isolated
    segment (verification below).
13. **Least-privilege note (plan step 5)** — POST-FIX runner reachability (live probes from
    inside `iacgenie_tofu_runner`): postgres:5432 **REFUSED**, redis:6379 **REFUSED**,
    minio:9000 **REFUSED**, keycloak:8080 **REFUSED**, floci:4566 **OPEN**, registry
    egress **OPEN** (required for provider downloads). General-internet egress beyond the
    registry remains a bridge-NAT property; restricting it to registry+Floci needs an
    egress proxy → SEC-17 ticket. Verdict: **segmentation achieved at the lateral-movement
    layer; egress allow-listing outstanding (ticketed)**.

---

## Pen-style tests performed (safe, dev stack only)

| Test | Result |
|------|--------|
| Traversal fuzz (8 payloads + control) | 400×8, control 200 |
| `path="."` degeneracy | 500 pre-fix → 400 post-fix (SEC-11) |
| Symlink read escape ×2 | 400 blocked |
| Unauth WS ×3 surfaces | ws_pipeline LEAK pre-fix → 403 post-fix; workflow gated; deployments unmounted+gated |
| Sidecar unauth /run | 200 execute pre-fix → 401 post-fix (no token) |
| x-testing bypass | bypass pre-fix → 429 post-fix |
| Stage quota 12-burst | 429 + Retry-After at 11th |
| 6 MB body | 413 |
| .tf bomb | graceful 69 diagnostics |
| 3-way apply race | 3×409, no corruption |
| RBAC 6-endpoint matrix | 403×6 outsider |
| Env inheritance | 5 secrets True pre-fix → False post-fix |

## Fix commits

- Fixes commit: **d60b665** — "VFY-4.1: security hardening — secret-safe tofu env, WS
  auth, sidecar token, argv git, rate-limit + segmentation fixes" (15 files, +437/−94;
  verified via `git log`/`git show --stat d60b665`).
- Doc commit: this file's commit (see `git log -- docs/SECURITY-VFY-REVIEW.md`).

---

## Post-fix verification (rebuilt stack, 2026-12-09)

Backend image rebuilt from the patched tree; `iacgenie_backend`, `iacgenie_celery_worker`,
`iacgenie_tofu_runner`, `iacgenie_floci` recreated via `run_local.sh up`; frontend nginx
reloaded (`nginx -s reload`, conf is a repo bind-mount). Battery results:

| # | Check | Result |
|---|-------|--------|
| 1 | Child-env scrubbing | JWT_SECRET / POSTGRES_PASSWORD / DATABASE_URL / MINIO_SECRET_KEY / REDIS_PASSWORD all **False**; PATH / TF_PLUGIN_CACHE_DIR / TMPDIR / TF_IN_AUTOMATION / CHECKPOINT_DISABLE all **True** |
| 2 | `/ws/{sid}` no token | **403 Forbidden** handshake rejection, zero bytes of data |
| 2 | `/ws/{sid}` valid token | 101 + `session_info` (legit flow intact) |
| 2 | `/api/workflow/{sid}/ws` no token | auth-error-then-close (unchanged, correct) |
| 3 | Sidecar `/run` no token | **401** `{"error":"unauthorized"}` |
| 3 | Sidecar `/run` valid token | **200** + StageResult (RPC intact) |
| 3 | Sidecar `/run` wrong token | **401** |
| 3 | Sidecar `/run` 70 KB body | **413** |
| 4 | Login burst WITH `x-testing: true` | attempts 6–7 → **429** (bypass dead) |
| 5 | Bogus-signature token | **401** (was 500) |
| 6 | `files[].path="."` | **400** (was 500) |
| 7 | Traversal regression ×3 | **400 ×3** |
| 8 | RBAC outsider regression ×3 | **403 ×3** |
| 9 | Happy path under scrubbed env | fmt **ok:true exit:0**, init **ok:true exit:0** (provider/plugin flow healthy), validate **ok:true exit:0** |
| 10 | Runner → postgres/redis/minio/keycloak | **BLOCKED** (DNS unresolvable on the isolated segment) |
| 10 | Runner → floci:4566 / backend:8010 / registry.opentofu.org:443 | **OPEN** (legitimate peers + provider egress) |
| 11 | nginx `client_max_body_size 6m` | loaded (`nginx -T`); 7 MB via :3002 → **413** at the edge |

Unit/integration: full backend suite on the rebuilt image — **316 passed, 1 skipped**
(`docker run --rm iacgenie-backend:latest pytest tests/ -q`), including the 40 VFY-focused
runner/sidecar/router tests.

Sidecar hardening addendum (landed in d60b665): `_authorized()` fails CLOSED on encoding
surprises — a non-ASCII configured token or header would previously make
`hmac.compare_digest` raise TypeError and drop the TCP connection without any HTTP response
(observed during bring-up when a tooling artefact corrupted the dev `.env` token); it now
UTF-8-encodes both sides and answers 401 on any encoding fault.

Operational note: `TOFU_SIDECAR_TOKEN` (64-hex, `openssl rand -hex 32`) was generated into
the gitignored `infra/docker-compose/environments/dev/.env` and is interpolated into all
three services by compose. Production deployments must supply their own value (recommend
making it required — `${TOFU_SIDECAR_TOKEN:?...}` — in the prod template; tracked with
SEC-15/17 follow-ups).