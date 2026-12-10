# Execution Plan — Phase 4 (F8 Tenancy + F9 Self-host) & Phase 5 Breakdown

Audience: automated executor fleet (mini-swe-agent, one card per task, sequential, commit+push after EACH card).
Spec source: `platform/docs/EVOLUTION-PLAN.md` §F8 (~line 281), §F9 (~line 305), §6 roadmap, §7 DB delta, §8 API delta.

---

## 1. REPO FACTS (verified by exploration — corrections to mission premises in bold)

### Migrations / DB
- Chain is linear `0001 → … → 040`; **current head = `"040"`** (`040_shadow_infra_snapshots.py`). Historical numeral skips (018, dup-020 era) are documented in-file; alembic links by ID, not numeral. **Next free numeral: 041** (recompute at execution time).
- Style convention (009/012/014/034+ docstrings): plain idempotent SQL for PostgreSQL 15 — `CREATE TABLE IF NOT EXISTS`, `ADD COLUMN IF NOT EXISTS`, `ON CONFLICT`, application-generated VARCHAR ids.
- `users.id` / `projects.id` are **VARCHAR(String)**, not UUID (see `db/adapters/persistence_adapter.py:79-116`, `migrations/versions/0001_initial_schema.py`). New org tables use UUID org ids but VARCHAR(255) FKs to users/projects.
- `audit_logs` DDL at `0001_initial_schema.py:193`: `(id, user_id, action, resource_type, resource_id, details JSON, ip_address, user_agent, created_at)` — **no org_id**. Insert pattern example: `routers/approvals.py:271`.
- `team_members` (`0001:159`): project_id FK, role, permissions JSON, status. `api_keys` (`0001:177`): user_id, key_encrypted, permissions JSON.
- Data access is **heterogeneous**: dict-based `PostgreSQLAdapter` (`db/adapters/postgres_adapter.py`, huge, raw SQL), SQLAlchemy **Core** tables in `db/adapters/persistence_adapter.py` (users, projects, ai_generations, deployments, session_states, iterations, artifacts, user_repo_configs, processed_events), and raw-SQL repositories in `repositories/` (pipeline, plan_approval, state, tofu). Almost no classical ORM. New tenancy code must thread through ALL of these paths.
- `session_states` has **no project_id column** (isolation README GAP-2). Drift tables key on `workspace_id` + `project_id` (`039_drift_notifications.py:134+`).
- Stray `migrations/versions/__pycache__/013_org_tenancy_schema.cpython-314.pyc` exists — residue of a displaced worker; **the matching draft migration lives in stash@{4}** (below).

### **CORRECTION 1 — F8.3 isolation suite is ALREADY COMMITTED**
HEAD is `c1f6f31 test(orgs): absorb displaced-worker F8.3 isolation suite WIP (suite green: 21p/2s/2xf) + isolation-gate workflow`. `platform/backend/tests/isolation/` (README, conftest, 4 test modules) and `.github/workflows/isolation-gate.yml` are **tracked, tree clean**. Remaining F8.3 work = COMPLETE it (marker flips per README procedure, Postgres/RLS-level tests, GAP-2 disposition), not absorb-and-commit.

### Isolation suite contract (committed)
- Expected tally **21 passed · 2 xfailed · 2 skipped · 0 failed**. Run: `cd platform/backend && python3 -m pytest tests/isolation -v -ra` (never bare `pytest`).
- GAP-1: `middleware/multi_tenant.py:226 tenant_isolation_filter()` is **fail-open** when `project_id` falsy. README documents exact fix procedure: (1) pin zero-match sentinel or raise for non-admins, (2) tests 17/18 XPASS, (3) flip markers `strict=True`, (4) delete pinning test 19.
- P4 cache tests (`test_cache_key_isolation.py`) are **discovery-based auto-activating**: they look for a callable whose name contains "key" with a parameter matching `tenant|org|project` in candidate modules — first candidate: **`utils/cache_keys.py`** (package exists: `platform/backend/utils/` has crypto, jwt_utils, rate_limiter, etc.). Landing such a builder flips 2 skips → passes automatically.
- conftest bypasses `PersistenceAdapter.initialize()` (refuses non-postgres), reuses REAL Core tables on throwaway SQLite + QueuePool; only patched seam is `middleware.multi_tenant.get_current_user_info`.
- GAP-2: `PersistenceAdapter.list_sessions(user_id=None)` has no tenant floor; pinned by test 21.

### Auth / middleware / roles
- `platform/backend/app_factory.py`: `create_app()` + `lifespan` (:63; primes pricing seed :75-77). Middleware order (:258-276): CorrelationID → CORS → GZip → logging → **tenant_middleware** → error_handling → rate_limit. Routers imported :282-328, `include_router` from :330.
- Auth deps: `middleware/auth_middleware.py` — `verify_token` (:248), `require_admin` (:257). `middleware/jwt_validator.py` — Keycloak JWKS `validate_keycloak_token` (:100), `get_current_user_info` (:220), `_extract_role` (:183), `require_platform_admin` (:353). `middleware/multi_tenant.py` — `get_project_context`, `check_project_access` (:108), `enforce_project_isolation` (:163, 403 PROJECT_ACCESS_DENIED), `tenant_isolation_filter` (:226). `middleware/tenant_middleware.py` — `require_project_id` (400 MISSING_PROJECT_ID).
- Backend roles: `config/roles.py` — legacy (`user/developer/reviewer/admin`) + multitenant hierarchy (`member/project-admin/platform-admin`) with a permission matrix. **Frontend canonical roles differ**: `platform/frontend/constants/roles.ts` — `owner/admin/member/viewer` + `normalizeRole/roleLabel/roleBlurb/ROLE_TOOLTIPS`, `ui/RoleTooltip`. F8.4 must bridge both vocabularies.
- PgBouncer **already in stack**: `infra/docker-compose/docker-compose.base.yml:131` (edoburu/pgbouncer). Compose services: postgres:15-alpine, redis:7, pgbouncer, minio (pgsty/silo), minio-client, openbao 2.6.0, keycloak 26.0, gitea, iacgenie-backend (×4: api/worker/beat/tofu-runner share `${IACGENIE_BACKEND_IMAGE}`), workspace-init (alpine, :561), floci, frontend. All images overridable via `${*_IMAGE}` env — clean registry re-pointing story for bundle/Helm. Envs: `environments/{dev,prod}/docker-compose.override.yml`.

### Services / integrations
- Email: `services/email_service.py` is **SendGrid-based** and **already has `send_invitation_email` (:419)** + retry/templates. **"smtp2go exists" refers to INFRA docs only**: `infra/docs/INFRA-CICD-PLAN.md:375-403` (REST `https://api.smtp2go.com/v3/email/send`, `SMTP2GO_API_KEY`, creds in OpenBao; `infra/ansible/infrastructure_catalog.md:166` mail.smtp2go.com:2525). F8.5 = add an SMTP2GO REST transport alongside SendGrid, reuse templates.
- Drift notifier fan-out: `services/drift/notifier.py` — `dispatch_drift_alerts`, closed channel vocabulary `CHANNEL_BELL/EMAIL/WEBHOOK` (:80-82), ledger table `drift_alert_deliveries`, settings `drift_alert_settings(workspace_id, project_id, email_recipients, webhook_url, webhook_secret, min_severity)`. Slack/Teams (Phase 5) extend this vocabulary.
- Pricing (F3.1): tables `price_snapshots/price_terms/cost_assumptions/cost_estimates` (`014_pricing_core.py`); `services/pricing/{service,sync,seed,resolver,parser,bulk_urls,levers}.py`; **`sync.fetch_and_ingest` is the ONLY external-talk point** (air-gap hook for F9.8); `prime_pricing_seed` runs in lifespan.
- Cloud seams (F5.1): `services/cloud_adapters/protocol.py` — `CloudAdapter` Protocol (`cloud_name, capabilities, credentials_resolve, inventory_list, pricing_lookup, drift_query, regions_list`); impls `aws.py`, `registry.py`, `types.py`; docstring: *"Adding GCP or Azure means shipping a new class — never editing a router."* Tables in `013_cloud_seams.py`; router `routers/clouds.py`.
- Recipes catalog (F3.2): `recipes/architect_sessions/architect_options` (`015_recipe_catalog.py`).
- Celery beat: `celery_worker.py:1889 beat_schedule` (drift sweep, state retention, CM drift sweep, hourly shadow-infra; lanes incl. `'drift'`).
- Notifications: `routers/notifications.py` (settings/views, `_require_admin`), `services/notification_service.py` (U0.1 org-scoping owed).

### Frontend
- `App.tsx`: react-router `BrowserRouter` + internal view switch (`case 'team-members': <TeamManagementPage/>` etc.); pages flat in `pages/`. Zustand stores in `store/` (`useAppStore` with `projects/currentProject/setCurrentProjectId/listProjects/navigate` :162-185; `useAuthStore`, `useProjectStore`, …).
- `layout/TopBar.tsx:59` renders **`<ProjectDropdown/>`** (`layout/ProjectDropdown.tsx` consumes `useAppStore`) — org switcher mounts beside it. Search label already improved ("Search pages, projects, runs…" :76).
- `pages/TeamManagementPage.tsx` already has role machinery (RoleTooltip, normalizeRole gating via `user.roles.projects[projectId] ?? roles.global` :43-49). `services/teamMemberService.ts` = fetch + `/api/team-members/{projectId}[/{memberId}]` pattern; `authHeaders.ts` provides `getAuthHeaders()` / `retryWithFreshToken()`.
- Scripts: `typecheck = tsc --noEmit`, `test = vitest run --coverage` (jsdom, `tests/setup.ts`); many `tests/*.test.tsx` exist to mimic.

### Bundle / install assets (F9.1 DONE)
- `scripts/bundle/build-bundle.sh`: emits `dist/` (gitignored) with `images/*.tar[.gz]` (docker save), `sbom/*.spdx.json` (syft, optional), `manifest.json` (version/commit/image ids+digests/signer fingerprint), `SHA256SUMS` + ed25519 `SHA256SUMS.sig`, `keys/signer-public.pem`, `QUICKSTART.md`; flags `--version/--commit/--arch/--os/--key/--generate-test-key/--no-compress/--skip-sbom/--dry-run/--outdir`. `scripts/bundle/assets/bundle.sh.in` → verbs **info/verify/load/up/smoke**; `selftest.sh`; `README.md`.
- `platform/run_local.sh` (371 lines): wraps base+dev-over compose; seeds configs from `infra/docker-compose/configs/dev/` (`seed_one`, `IACGENIE_SECRETS_DIR`); **`ensure_openbao_init` (:150-190)** inits+unseals OpenBao, persists root token under `${IACGENIE_DATA_DIR}/openbao-init/`.
- Backups today: `infra/scripts/backup-to-gdrive.sh`, `backup_openbao.py`, `backup_verification.sh`, `bootstrap_openbao.sh`, `rotate-secrets.sh`, `rollback.sh`, `kc_clients.py`, `keycloak-provision.sh`. **No pg_dump/pgBackRest/mc-mirror tooling exists.** `.github/workflows/backup.yml` is manual-dispatch SSH-driven (disabled on GitHub; Gitea Actions primary historically).
- CI: **only `isolation-gate.yml` runs pytest** — there is no general backend-test workflow. `sast-platform.yml` runs ruff (`.sast/ruff.toml`) + mypy (`.sast/mypy.ini`) with JSON artifacts. `deploy.yml`/`destroy.yml` SSH-based. Runners: `ubuntu-latest` GitHub Actions (no Gitea act_runner deployed).
- Keycloak: `setup_keycloak_realm.py` (root; admin-API curl, creates realm+clients), `infra/keycloak/`, `infra/scripts/{kc_clients.py,keycloak-provision.sh,verify-keycloak.sh}`.
- No `LICENSE`, no `ee/`, no `CONTRIBUTING.md` in tree. Runbook precedent: `docs/RUNBOOK-state-encryption.md`. Docs dirs: `platform/docs/` (EVOLUTION-PLAN, DEV-STACK, GATES, SHADOW-INFRA, AWS_CONFIG_RELAY, audit/), `docs/` (runbooks, QA reports).
- Tooling: `platform/backend/pytest.ini` (asyncio_mode=auto, testpaths=tests, `-m "not slow"`, strict-markers; markers slow/integration/unit); `requirements.txt` (102 lines); Python 3.11 (Dockerfile/CI). Frontend TS strict via tsconfig.
- Test baseline: last full-suite note (commit 8f0212d): **"2168 passed, failure set IDENTICAL to baseline"** — known-fail set exists; parity is the bar, not zero.
- Conventions: `WORKSPACE-CONVENTIONS.md` (structure; ruff/mypy). Commit style (from log): `feat(scope): F<x.y> title` + bullet body + **`Kanban: t_<id>` trailer**. Remote: `github.com/manjufkanavi/iacgenie-platform`, branch `main` (direct commits observed).

### **CORRECTION 2 — license WIP is in stash@{4}, NOT stash@{3}**
`stash@{3}` = unrelated stray frontend edits. **`stash@{4}`** ("orphaned WIP from reclaimed dispatcher workers") contains, in its untracked-files commit (`git show 'stash@{4}^3'`):
- `LICENSE` — full **MPL-2.0** text (373 lines) → feeds F9.5.
- **F9.4 license WIP**: `platform/backend/services/license_service.py` (569 ln — Ed25519 verify, instance-id file, `WARNING_WINDOW_DAYS=30`, `DEFAULT_GRACE_DAYS=14`, states active/expiring_soon/grace/expired, `evaluate_now/mutations_allowed/enforcement_enabled`), `platform/backend/middleware/license_guard.py` (`ReadOnlyUntilActivatedMiddleware`, warn-only default, `EXEMPT_PREFIXES` incl. /api/license, /api/auth, health, docs), `platform/backend/routers/license.py` (GET /status, GET /binding-request, POST /activate, DELETE /), `platform/backend/scripts/license_tool.py` (vendor CLI genkey/sign/verify/inspect). **No tests for these in the stash.**
- **F8.1 draft (bonus)**: `migrations/versions/013_org_tenancy_schema.py` (185 ln — organizations/org_memberships/invitations/project_role_overrides/projects.org_id + fixed-UUID default-org backfill `00000000-0000-0000-0000-00000000f801`, partial unique index on pending invites, idempotent SQL, has downgrade()), `repositories/org_repository.py` (476 ln — OrgRepository: org CRUD/by-slug/default, member upsert/remove, invitation create/find-by-token/list/revoke/accept with SHA-256 token hashing, overrides set/list), `tests/test_org_repository_integration.py`, `tests/unit/test_org_repository_unit.py`. **Its `revision = "013"` COLLIDES with committed `013_cloud_seams` → must be renumbered to 041 and re-chained to "040".**
- Unrelated/out-of-scope: preview WIP (`routers/preview.py`, `services/preview_service.py`, `schemas/preview.py`, `tests/test_preview_service.py`) and STALE frontend hunks (TopBar/SearchModal label tweaks that would REGRESS the already-shipped U0.10 improvement; app_factory preview-router wiring). **Leave these in the stash; cherry-pick files individually, never `stash pop`.**

---

## 2. GLOBAL ORDER (dependency-respecting)

| # | Card | Why here |
|---|------|----------|
| 1 | **F9.4** license service (salvage) | Oldest orphaned WIP (highest disappearance risk); independent of everything; MPL LICENSE lands early; F9.2's "license activation page" handoff needs it real. Swappable to any F9 slot otherwise. |
| 2 | **F8.1** org schema | Foundation: every F8 card depends on these tables. Salvage-renumber stash draft. |
| 3 | **F8.2** RLS enablement (XL) | Needs F8.1. Ships org_id columns/backfill, policies, SET LOCAL scope helper, `utils/cache_keys.py` (auto-wakes P4), fail-closed filter (GAP-1), org-prefixed MinIO paths, shadow-read verification before FORCE. |
| 4 | **F8.3** isolation suite COMPLETION | Validates F8.1/F8.2: marker flips per README procedure, Postgres-backed RLS tests, GAP-2 disposition, CI workflow extension. Must stay the merge gate. |
| 5 | **F8.4** abilities/permissions | Builds on org tables + RLS context; closes GAP-1 formally if deferred from F8.2; destructive-op registry consumed by F8.8 audit sweep and F8.6 UI hiding. |
| 6 | **F8.5** orgs router + invites | First consumer of org_repository; needs F8.4 role resolution for authZ; writes audit rows inline (approvals.py pattern) until F8.8 centralizes. |
| 7 | **F8.8** audit org scoping + sweep | After member/invite/destructive surfaces exist so the sweep covers real actions; adds `audit_logs.org_id`. |
| 8 | **F8.6** org switcher + permission-aware UI | Consumes F8.5 APIs + F8.4 abilities endpoint; UI last among F8 backend-heavy cards. |
| 9 | **F8.7** Keycloak group→role mapping | Small; after canonical role model (F8.4) stabilized. F8.9 (domain-capture) stays DEFERRED per spec; F8.10 SCIM → Phase 5. |
| 10 | **F9.2** install.sh | Needs F9.1 (done) + F9.4 (activation handoff); reuses run_local.sh/OpenBao patterns. |
| 11 | **F9.7** backup/DR tooling | Before F9.6: upgrade runbook's automatic pre-upgrade dump reuses backup mechanics. |
| 12 | **F9.6** upgrade runbook + pre-upgrade dump | References F9.7 dump/restore; F8.1's big additive migration doubles as dress rehearsal. |
| 13 | **F9.3** Helm chart | Independent; same images as compose (manifest.json single source). |
| 14 | **F9.8** air-gap price snapshots | Independent; hooks `pricing/sync.py` + bundle assets. |
| 15 | **F9.5** open-core split | Late on purpose: repo-wide license-header sweep is a giant mechanical diff — run it after code cards stabilize; LICENSE already landed via F9.4; ee/ scaffold informs nothing blocking. |
| 16 | **F9.9** LLM host guide | Docs-only, anytime. |
| 17 | **F9.10** release gate | LAST: proves the final artifact (bundle+install+license+split) on an isolated runner. |

Rationale summary: F8 chain is strictly schema → RLS → tests → permissions → API → audit → UI. F9 track is mostly independent; it is sequenced around its two hard edges (F9.4 before F9.2 handoff; F9.7 before F9.6 dump reuse) and parked the noisy F9.5 sweep late. Interleaving is unnecessary because the fleet is sequential; the order above minimizes stash-age risk and rework.

---

## 3. PER-CARD PLANS

### F9.4 — License service (salvage from stash@{4})
**Goal:** Instance-ID-bound signed licenses (Plane pattern), offline upload activation, 30-day expiry warning + 14-day grace, opt-in read-only-until-activated (Callman pattern), no phone-home.
**Files:**
- SALVAGE via `git show 'stash@{4}^3':<path> > <dest>`: `LICENSE`→repo root; `platform/backend/services/license_service.py`; `platform/backend/middleware/license_guard.py`; `platform/backend/routers/license.py`; `platform/backend/scripts/license_tool.py`.
- CREATE `platform/backend/tests/unit/test_license_service.py`, `platform/backend/tests/unit/test_license_router.py` (stash has NONE — author: keypair roundtrip, wrong-instance reject, expiry/grace boundary math, guard exemption prefixes, mutation blocking when enforced, warn-only pass-through when not).
- MODIFY `platform/backend/app_factory.py`: `include_router(license_router)`; conditionally mount `ReadOnlyUntilActivatedMiddleware` when `LICENSE_READ_ONLY_UNTIL_ACTIVATED=true` (register near :258-276 block; must sit AFTER auth/CORS but its own exemptions handle ordering).
- MODIFY config/settings (follow `config/database.py` pydantic-settings pattern): `LICENSE_PUBLIC_KEY` (PEM path or env), `LICENSE_READ_ONLY_UNTIL_ACTIVATED`, `LICENSE_STATE_DIR`.
- MODIFY `infra/docker-compose/docker-compose.base.yml`: backend service env + **persistent volume for the license state dir** (instance-id must survive container recreation — critical).
- FRONTEND: license status banner + activation upload page — new view case in `App.tsx` (e.g. `'license'`), `services/licenseService.ts` (fetch + `getAuthHeaders`/`retryWithFreshToken`), expiry-warning surfacing from `GET /api/license/status`.
- DISCARD from stash: TopBar/SearchModal hunks (stale — would regress U0.10), preview WIP, app_factory preview hunk. Do not pop/drop the stash.
**Key notes:** Router uses existing deps `verify_token`/`require_admin` (`middleware/auth_middleware.py:248,:257`) — compatible as-is. Vendor-side flow: `license_tool.py genkey|sign|verify|inspect`. Keep license-signing key SEPARATE from bundle signer key (`keys/signer-public.pem` from F9.1) — document.
**Verification:** `cd platform/backend && python3 -m pytest tests/unit/test_license_service.py tests/unit/test_license_router.py -v`; `ruff check --config .sast/ruff.toml platform/backend`; `mypy --config-file .sast/mypy.ini platform/backend`; frontend `npm run typecheck && npx vitest run tests/` (new tests); manual: with enforcement on, `POST /api/x` → 403 `LICENSING_REQUIRED` while `/api/license/activate` + `/api/auth/*` stay reachable.
**Risks:** instance-id regeneration bricks bindings → state dir MUST be a volume; clock tampering (document limitation); never brick community installs (default warn-only — preserve stash design); don't let the giant F9.5 header sweep conflict later (headers added in F9.5 will cover these files then).

### F8.1 — Org schema (salvage + renumber)
**Goal:** `organizations`, `org_memberships`, `invitations`, `project_role_overrides`, `projects.org_id` + default-org backfill. STRICTLY ADDITIVE; no RLS (that's F8.2); no routers (that's F8.5).
**Files:**
- CREATE `platform/backend/migrations/versions/041_org_tenancy_schema.py` — salvage `stash@{4}^3:.../013_org_tenancy_schema.py`; **renumber `revision "013"→"041"`, `down_revision "012"→"040"`** (recompute head at execution: `python3 -m alembic heads`). Keep: fixed `DEFAULT_ORG_ID` UUID, idempotent SQL, partial unique index `ux_invitations_pending_org_email` (pending-invite collapse for resend), `projects.org_id UUID ... ON DELETE RESTRICT` nullable-for-now, backfill (creators→owner, others→member, `ON CONFLICT DO NOTHING`), and its `downgrade()`.
- CREATE `platform/backend/repositories/org_repository.py` — salvage stash version (fits `repositories/` raw-SQL pattern; `_get_engine`, token SHA-256 hashing, 7-day expiry handled at create).
- CREATE `platform/backend/tests/unit/test_org_repository_unit.py` + `platform/backend/tests/test_org_repository_integration.py` — salvage; adapt paths/markers to `pytest.ini` (integration marker where DB-backed).
**Migration specifics:** next numeral after current head (expect 041); chain `down_revision` to ACTUAL head id at authoring time; never edit a pushed revision.
**Verification:** `python3 -m pytest tests/unit/test_org_repository_unit.py tests/test_org_repository_integration.py -v`; against dev stack: `make dev-up && cd platform/backend && python3 -m alembic upgrade head`, re-run upgrade (idempotence), `alembic current` = 041; psql spot checks (`\d organizations`, default-org membership counts == users count); `ruff`/`mypy`; isolation suite still 21p/2xf/2s.
**Risks:** numeral collision if head moved (recompute rule); stash draft predates 013-040 — confirm `users`/`projects` columns it FKs are unchanged (they are, per 0001 + persistence_adapter); SQLite-based integration tests may need the `integration` marker + postgres skip logic — inspect salvaged tests first.

### F8.2 — RLS enablement (XL — ship as 3 phased commits)
**Goal:** Engine-enforced tenant isolation: `FORCE ROW LEVEL SECURITY` + `USING`/`WITH CHECK` policies keyed on `current_setting('app.current_org_id', true)`; per-transaction `SET LOCAL` from VERIFIED JWT claims only; tenant_id in PK/uniques; org-prefixed Redis keys + MinIO paths; PgBouncer-transaction-mode safe; shadow-read verification before force-enable.
**Files:**
- CREATE migration `042_org_id_columns.py` (Phase A): classify tables — **identity/global (untouched):** `users`, oauth/auth tables, `price_snapshots/price_terms`, published `recipes`, license state; **tenant:** everything with `project_id`/`user_id`/`workspace_id` (ai_generations, deployments, artifacts, iterations, session_states, team_members, api_keys, billing_records, pipelines*, tofu/state/drift/cm/import/remediation/monitoring/architect/shadow tables, notifications, cost_assumptions/cost_estimates, audit_logs deferred to F8.8). `ADD COLUMN IF NOT EXISTS org_id UUID` + index; backfill via `JOIN projects` (project-scoped rows) or default-org membership (user-scoped rows). **Decision needed for GAP-2:** add `project_id`/`org_id` to `session_states` or formally exempt with updated pin. Drift `workspace_id` rows: map workspace→org explicitly (investigate semantics at execution; document).
- CREATE migration `043_rls_policies.py` (Phases B+C): `ENABLE`+`FORCE ROW LEVEL SECURITY` per tenant table; policies `USING (org_id = current_setting('app.current_org_id', true)::uuid)` AND identical `WITH CHECK`; ensure uniques/PKs include org_id where existence could leak (evaluated per table); `security_invoker=true` on any views. **Migrator role caveat:** FORCE applies to table owner — alembic must run as a `BYPASSRLS` role or with `session_replication_role=replica` in the migration window; encode + document in the migration docstring and F9.6 runbook.
- CREATE `platform/backend/db/tenant_scope.py`: `org_scope(org_id)` async context manager issuing `SET LOCAL app.current_org_id` inside an explicit transaction on the shared engine(s); usable from PersistenceAdapter sessions, repositories, and Celery tasks (explicit org param — workers have no JWT).
- MODIFY `platform/backend/app_factory.py`: org-context middleware registered AFTER auth resolution — sets `request.state.org_id` from **verified JWT claims / membership lookup ONLY** (never request params — the documented leak pattern); exempt `/api/auth/*`, health, docs, license-admin paths.
- MODIFY `platform/backend/middleware/multi_tenant.py`: make `tenant_isolation_filter` **fail-closed** for non-admins on missing tenant (zero-match sentinel or raise) per README GAP-1 procedure — coordinates with F8.3 marker flips.
- CREATE `platform/backend/utils/cache_keys.py`: `def cache_key(org_id: str, namespace: str, *parts: str) -> str` → `"org:{org_id}:{ns}:{...}"`. Satisfies the P4 discovery contract (candidate module list, name contains "key", org-ish param) → **auto-wakes the 2 skipped tests**. Route existing Redis usage (`config/redis.py`, `utils/rate_limiter.py`) through it where tenant-scoped.
- MODIFY MinIO/object-path builders (locate via `config/storage_config.py` + minio usages): org prefix on object paths.
- MODIFY `services/notification_service.py`: org-scope the notification feed (discharges U0.1 debt while here).
- CREATE `platform/backend/tests/isolation/test_rls_policies.py` (integration marker, real Postgres) — cross-tenant ⇒ 0 rows, missing context ⇒ 0 rows, write-with-WRONG-org rejected.
**Verification:** Phase-wise: A) pytest org-id backfill tests + full-suite parity; B) shadow-read comparator (pinned query vs RLS-visible rows equal) green BEFORE any FORCE; C) `python3 -m pytest tests/isolation -v -ra` — expect P4 awake (2 skips→passes), GAP-1 pair XPASS→flip `strict=True`, delete pinning test 19 (README procedure); new RLS module green; `ruff`/`mypy`; PgBouncer check: exercise through `pool_mode=transaction` path in dev stack.
**Risks:** XL — enforce 3 atomic commits (A columns/backfill, B policies+shadow reads, C FORCE+filters+prefixes); missed writer paths (celery tasks, workspace-init, seed scripts, `scripts/seed_demo_workspace.py`) leaving NULL org_id — keep column nullable until Phase C audit complete; FORCE + migrator lockout (BYPASSRLS); policy typo locks out legit traffic (shadow reads catch); perf (index org_id everywhere; policies evaluated per row); `session_states` GAP-2 decision must be recorded in isolation README.

### F8.3 — Isolation suite COMPLETION (gate hygiene + RLS-level proof)
**Goal:** Bring the committed suite to its post-F8.2 contracted state and extend it to real-Postgres RLS proof. Suite exists — COMPLETE, don't rewrite.
**Files:**
- MODIFY `platform/backend/tests/isolation/test_missing_tenant.py`: apply README GAP-1 steps if F8.2 didn't (sentinel fix ⇒ tests 17/18 XPASS ⇒ `xfail(strict=True)` ⇒ delete test 19 pin).
- MODIFY `platform/backend/tests/isolation/test_cache_key_isolation.py`: confirm auto-activation via `utils/cache_keys.py`; update module docstring tally notes.
- EXTEND `platform/backend/tests/isolation/`: Postgres-backed RLS module (land in F8.2 if preferred; this card owns the tally/README coherence) + GAP-2 disposition test (session_states tenant floor or documented exemption pin).
- MODIFY `.github/workflows/isolation-gate.yml`: add `services: postgres:15-alpine` (match compose) + `POSTGRES_*` env for integration-marked RLS tests; keep Python 3.11 + `python -m pytest tests/isolation -v --tb=short -ra`; **update the expected-tally comment block atomically**.
- MODIFY `platform/backend/tests/isolation/README.md`: new tally table, GAP statuses, architecture-reality note update (RLS now exists).
**Verification:** `cd platform/backend && python3 -m pytest tests/isolation -v -ra` matches the NEW documented tally exactly; workflow YAML valid; gate green on push to main.
**Risks:** tally comments are a CONTRACT (README + workflow header + markers must change in ONE commit); keep SQLite-proxy P3 test (still valid pool-hygiene proof); don't weaken platform-admin bypass pins (deliberate, asserted).

### F8.4 — CASL-style abilities + permission decorator + router sweep
**Goal:** `can(user, action, environment=None)` ability map; `@require_ability(...)` router enforcement; destructive ops gated; frontend permission-aware hiding primitives.
**Files:**
- CREATE `platform/backend/services/permissions.py`: ability tuples (subject/action/constraints incl. `environment`); effective-role resolution order **`project_role_overrides` > `org_memberships.role` > legacy JWT role**; BRIDGE `config/roles.py` (`member/project-admin/platform-admin` + legacy) ↔ canonical `owner/admin/member/viewer`; `DECISIONS: platform-admin retains cross-org bypass (isolation suite pins it)`; `DESTRUCTIVE_ACTIONS` registry (project delete/archive, deployment teardown, tofu apply, remediation approve/rollback, state restore/delete, member removal, invite revoke, license deactivate) ⇒ admin+ (override-aware).
- CREATE `platform/backend/routers/abilities.py` (or extend orgs later): `GET /api/abilities/me` → `{can: {action: bool}, role, overrides}` for FE consumption (org-scoped via F8.2 context).
- MODIFY routers sweep: decorate mutating endpoints across `routers/*.py` — priority: projects, deployments, tofu, state, remediation, drift, import_, cm, gates, approvals; GETs stay role-readable. Copy decorator pattern off `require_admin` (`middleware/auth_middleware.py:257`).
- FRONTEND: CREATE `platform/frontend/hooks/useAbilities.ts` (fetch/cache `/api/abilities/me`; fall back to `normalizeRole` heuristics from `constants/roles.ts` when endpoint unavailable); CREATE `platform/frontend/components/ui/PermissionDenied.tsx` (honest denied state per U0.4 policy); wire hide/disable into DangerZone, deployment actions, remediation approve/reject, team-member controls (deep sweep continues in F8.6).
- CLOSE GAP-1 formally here if F8.2 deferred the filter fix (README procedure).
**Verification:** CREATE `tests/unit/test_permissions.py` (role × action × override × environment matrix; both vocabularies); router 403 tests via TestClient with patched `verify_token`; `python3 -m pytest tests/unit/test_permissions.py -v`; isolation suite green (bypass pins untouched); frontend `npm run typecheck`, vitest for useAbilities + PermissionDenied; `ruff`/`mypy`.
**Risks:** ~40 routers is a big sweep — gate DESTRUCTIVE + mutating paths first, enumerate exemptions in the module docstring; role-vocabulary bridging is the subtle part (test both directions); don't break `check_project_access("",)==True` pin (test 3) — that's router-boundary responsibility.

### F8.5 — orgs.py router + invite emails
**Goal:** `/api/orgs` surface + invitation lifecycle (7-day single-use expiring links) + email delivery.
**Files:**
- CREATE `platform/backend/routers/orgs.py`: `GET/POST /api/orgs`; `GET /api/orgs/{id}/members`; `PATCH /api/orgs/{id}/members/{uid}` (role); `DELETE .../members/{uid}`; `GET/POST /api/orgs/{id}/invitations`; `POST /api/invitations/{token}/accept`; `GET/PUT /api/orgs/{id}/overrides` (+ per-project listing). Paginated, reference-coded errors, `@require_ability` from F8.4, audit inserts inline (copy `routers/approvals.py:271` INSERT pattern) until F8.8 centralizes.
- MODIFY `platform/backend/services/email_service.py`: add **SMTP2GO REST transport** (`https://api.smtp2go.com/v3/email/send`, `SMTP2GO_API_KEY` from config/OpenBao per `infra/docs/INFRA-CICD-PLAN.md:375-403`); keep SendGrid path; reuse existing `send_invitation_email` (:419) template + `_send_email_with_retry`.
- MODIFY `platform/backend/app_factory.py`: import + `include_router(orgs_router)` (blocks at :282-328 / :330+).
- MODIFY settings: `SMTP2GO_API_KEY` (+ provider selector); `.env.example` + compose base env passthrough.
- Consumer of salvaged `repositories/org_repository.py` (F8.1). Accept flow: `find_invitation_by_token` → expiry/single-use check via conditional `UPDATE ... WHERE accepted_at IS NULL AND revoked_at IS NULL AND expires_at > now()` (race-safe) → membership upsert with invited role → audit.
**Verification:** CREATE `tests/test_orgs_api.py` (TestClient, patched auth): member CRUD + role rules, invite create→accept happy path, expired/reused/unknown token rejections, non-admin 403, override PUT; `python3 -m pytest tests/test_orgs_api.py -v`; email transport unit-tested with mocked HTTP (both providers); `ruff`/`mypy`; manual curl pass on dev stack.
**Risks:** token entropy + single-use race (conditional UPDATE); dev email sink (no API key ⇒ log-only "Would send" path already exists — keep); don't accept invites into the wrong org (token binds org implicitly via invitation row).

### F8.8 — audit_logs org scoping + admin-action sweep
**Goal:** `audit_logs.org_id`, scoped queries, every admin action audited.
**Files:**
- CREATE migration `044_audit_logs_org_id.py` (numeral per head at execution): `ADD COLUMN IF NOT EXISTS org_id UUID` + index; backfill heuristics (resource project join; else actor's default-org membership); NULL tolerated for legacy rows.
- CREATE `platform/backend/services/audit.py`: `log_admin_action(actor, org_id, action, resource_type, resource_id, details, ip, ua)` centralizing the INSERT; opportunistic migration of inline inserts (approvals.py et al.).
- MODIFY `platform/backend/routers/crud.py` `audit_logs_router` (:85, :1147-1171): org-scoped listing (current org; platform-admin all), paginated.
- SWEEP audit writes: member role change/removal + invite lifecycle + overrides (F8.5 endpoints), destructive ops (F8.4 registry — hook the decorator or call sites), license activate/deactivate (F9.4), auth-sensitive events.
**Verification:** CREATE `tests/test_audit_org_scoping.py` (rows scoped per org; admin bypass; missing org ctx ⇒ zero rows not error; legacy NULL visibility rule); existing audit tests green; full-suite parity; `ruff`/`mypy`.
**Risks:** high-volume writes stay synchronous (fine at this scale); NULL-org legacy rows need a documented visibility rule; decorator-hook approach preferable to sprinkling calls (single choke point).

### F8.6 — Org switcher + Members extensions + permission-aware UI
**Goal:** Org switcher in TopBar beside project dropdown; Members page extensions; permission-denied states replace silent failures.
**Files:**
- CREATE `platform/frontend/layout/OrgSwitcher.tsx`; MODIFY `platform/frontend/layout/TopBar.tsx` (mount beside `<ProjectDropdown/>` at :59).
- MODIFY `platform/frontend/store/useAppStore.ts`: `orgs`, `currentOrg`, `setCurrentOrgId`, `listOrgs` mirroring the projects pattern (:162-185) — or a slim `store/useOrgStore.ts` if store bloat argues for it (prefer mirroring).
- CREATE `platform/frontend/services/orgService.ts` + `invitationService.ts` (fetch + `getAuthHeaders`/`retryWithFreshToken`, teamMemberService.ts pattern).
- MODIFY `platform/frontend/pages/TeamManagementPage.tsx`: invites list (resend/revoke), role editor (reuse `constants/roles.ts` ROLES/roleBlurb + `ui/RoleTooltip`), override badges (from overrides endpoint), denied states.
- MODIFY nav/button gating: `useAbilities` (F8.4) hides/disables destructive actions; Sidebar/nav filtering where applicable; `PermissionDenied` component replaces silent failures on 403 paths.
- Vitest: `tests/OrgSwitcher.test.tsx`, `tests/TeamManagement.invites.test.tsx`, `tests/PermissionDenied.test.tsx`.
**Verification:** `npm run typecheck`; `npx vitest run tests/OrgSwitcher.test.tsx tests/TeamManagement.invites.test.tsx`; `npm run test` full; MANUAL dev-stack walkthrough: login → create org → switch org → members page → invite → accept as second user → role change reflected → destructive button hidden for viewer.
**Risks:** integrate with EXISTING role gating (`user.roles.projects[...]` :43-49) rather than duplicating; App.tsx view-switch may need a case for an org-settings page; mobile/desktop chrome duplication lesson (U0.7) — single-source the switcher.

### F8.7 — Keycloak group→role mapping config
**Goal:** Admin-configurable IdP-group→app-role mapping; app DB remains authZ source of truth; SCIM deferred.
**Files:**
- CREATE `platform/backend/services/idp_group_mapping.py`: mapping rows (Keycloak group/claim → canonical role) in app DB (tiny table via migration, numeral per head) + resolver consulting `realm_groups`/configured claim from validated token.
- MODIFY `platform/backend/middleware/jwt_validator.py` `_extract_role` (:183): apply mapping as a ROLE SUGGESTION at login/join; **membership/override in app DB always wins** (authZ truth rule).
- Admin surface: CRUD endpoints (extend `routers/orgs.py` admin section or new `routers/idp_mapping.py`) + minimal Settings→SSO editor page (frontend).
- Optionally extend `setup_keycloak_realm.py` / `infra/scripts/kc_clients.py` to pre-create groups in dev realm provisioning.
**Verification:** unit tests for resolver (group present/absent/multiple, precedence); jwt extraction tests with synthetic `realm_groups` claims; manual: dev Keycloak login with mapped group ⇒ suggested role appears in UI; `ruff`/`mypy`/`typecheck`.
**Risks:** actual claim name varies (`groups` vs `realm_roles`) — verify against a real dev token before coding the resolver; never let IdP claims override explicit app-DB roles; keep SAML/SCIM out (Phase 5).

### F9.2 — install.sh
**Goal:** One-script installer: prereq checks → secret ceremony → OpenBao init/unseal → migrator gate → bootstrap admin (only when users empty, forced password change) → health/smoke → license handoff → first-run wizard pointer.
**Files:**
- CREATE `scripts/bundle/assets/install.sh.in` (shipped inside the bundle beside `bundle.sh`; templated like bundle.sh.in) + optional repo-side `scripts/install.sh` wrapper for dev trials.
- Steps/patterns to reuse: prereqs (docker, compose v2, port availability derived from `docker-compose.base.yml`, RAM ≥ ~4GB guidance, disk ≥ bundle+growth); secrets via `openssl rand` + `IACGENIE_SECRETS_DIR` seeding modeled on `platform/run_local.sh` (`seed_one`, configs/dev) and `infra/scripts/bootstrap_openbao.sh`/`rotate-secrets.sh`; **OpenBao init+unseal copied from `run_local.sh:150-190` `ensure_openbao_init`** (persist root token under data dir); **migrator gate**: one-off compose service running `alembic upgrade head` before backend (mirror `iacgenie-workspace-init` at base compose :561); **bootstrap admin**: count rows in `users` via postgres container — create only when 0, set forced-password-change flag (prefer `users.metadata` JSON to avoid a migration); then `bundle.sh smoke`; print license-activation URL (F9.4 `GET /api/license/status`) and first-run wizard pointer (U1.1 dashboard CTA).
- MODIFY `scripts/bundle/build-bundle.sh` (ship install.sh; QUICKSTART.md update) and `scripts/bundle/selftest.sh` (exercise `install.sh --preflight-only|--dry-run`).
- Installer must be IDEMPOTENT/RESUMABLE (safe re-run = upgrade path feeding F9.6).
**Verification:** `bash -n` on every script; `shellcheck` if available; `scripts/bundle/build-bundle.sh --dry-run`; `scripts/bundle/selftest.sh`; MANUAL gate (fleet may lack a clean VM): cold install on fresh Ubuntu < 30 min per Wave-4 exit criterion — record as manual verification item.
**Risks:** podman/SELinux/port-collision variance; OpenBao seal persistence across reboots (copy run_local exactly); never target existing deployed hosts (fresh installs only — Ansible remains SSOT for the live estate); forced-password-change flag must actually gate first login (wire into auth flow or document interim).

### F9.7 — Backup/DR tooling
**Goal:** pg_dump/pgBackRest cron + `mc mirror` for MinIO + documented quarterly restore drill.
**Files:**
- CREATE `scripts/backup/pg_backup.sh` (pg_dump custom-format + compression + rotation; OPTIONAL `pgbackrest.conf` template for enterprise incremental backups), `scripts/backup/mc_mirror_minio.sh` (mirror state/artifacts buckets; `--dry-run` support), `scripts/backup/restore.sh` (orchestrated DB+MinIO+OpenBao-KV restore), `scripts/backup/README.md`.
- CREATE `docs/RUNBOOK-backup-dr.md` (RPO/RZO guidance, quarterly drill checklist, verification steps — model on `infra/scripts/backup_verification.sh` and `docs/RUNBOOK-state-encryption.md` tone).
- Scheduling: systemd timer unit TEMPLATE under `scripts/backup/systemd/` + an Ansible task-snippet PROPOSAL doc — **do not modify live infra or apply to hosts** (Ansible SSOT rule); alternatively note a celery-beat option (`celery_worker.py:1889`) but recommend host cron for app-independent durability.
**Verification:** `bash -n`; LIVE dev-stack drill: `make dev-up` → run backup → verify archive+checksums → restore into scratch DB/bucket → row-count equality; `mc mirror --dry-run`.
**Risks:** MinIO flavor is `pgsty/silo` — verify `mc` compatibility before promising mirror; backup encryption-at-rest + secret handling in transit (document); drills must be calendar-real, not aspirational.

### F9.6 — Upgrade runbook + automatic pre-upgrade dump
**Goal:** Published upgrade path with Callman-pattern automatic pre-upgrade DB dump, restore runbook, compat matrix, blue/green notes. Migrations are forward-only ⇒ dump is the downgrade.
**Files:**
- CREATE `docs/RUNBOOK-upgrades.md`: supported paths, **automatic pre-upgrade dump** (reuse F9.7 `pg_backup.sh` + `mc_mirror_minio.sh` + OpenBao KV export + env/config snapshot, timestamped), stop-app→dump→migrate→up ordering, restore-via-dump procedure, blue/green notes for stateless tiers (backend/frontend/worker), registry-mirror instructions, `infra/scripts/rollback.sh` cross-ref.
- CREATE `docs/VERSION-COMPAT.md` (or runbook section): backend↔frontend↔Keycloak realm↔migration-head compatibility grid; F8.1's 041 migration referenced as the first tenancy-aware upgrade.
- MODIFY `scripts/bundle/assets/install.sh.in` (F9.2): detect existing install ⇒ run pre-upgrade dump automatically before `up` (upgrade path); MODIFY `bundle.sh.in` only if a dedicated `upgrade` verb proves cleaner (decision at execution).
**Verification:** `bash -n`; dry-run on dev stack: dump produced + checksummed; restore drill into scratch DB succeeds; runbook reviewed against a simulated minor upgrade (doc-only assertion).
**Risks:** dump duration on large DBs (stream+compress; note pgBackRest incrementals as F9.7 enterprise option); schema stability during window (backend stopped first); don't promise automatic rollback of migrations — restore-or-forward policy stated plainly.

### F9.3 — Helm chart track
**Goal:** Second distribution track: same images as the compose bundle, `global.imageRegistry` re-pointing, lite vs HA presets.
**Files:**
- CREATE `charts/iacgenie/`: `Chart.yaml`, `values.yaml` (defaults), `values-lite.yaml` (single-replica, bundled postgres/redis/minio/openbao/keycloak subcharts or simplified deps), `values-ha.yaml` (replicas, anti-affinity, PodDisruptionBudgets, external-DB options), `templates/` (Deployment/Service/ConfigMap/Secret/PVC/Ingress per component: backend, celery-worker, celery-beat, frontend; deps toggleable).
- Image sourcing mirrors compose's `${*_IMAGE}` parametrization (base compose :54-1027) — values expose `global.imageRegistry` + per-image `repository/tag`; **tag single-source = bundle `manifest.json`** (avoid drift).
- MODIFY `scripts/bundle/build-bundle.sh`: optional `--helm` to package the chart into the bundle; CREATE `charts/README.md` (install, registry re-point example, lite-vs-HA guidance).
**Verification:** `helm lint charts/iacgenie`; `helm template` with both presets render cleanly; `kubeconform`/`kubeval` if available; OPTIONAL integration: kind-cluster smoke (mark heavy; not a merge gate).
**Risks:** chart sprawl vs compose parity (keep templates thin/value-driven); secrets story v1 (env/values + OpenBao exterior — document, don't invent Vault-agent); don't fork image tags from the bundle manifest.

### F9.8 — Air-gap price snapshots
**Goal:** Price snapshots ship INSIDE the bundle; user-triggered refresh when online; air-gap mode disables external fetches.
**Files:**
- CREATE `platform/backend/scripts/export_price_snapshots.py` (dump `price_snapshots`+`price_terms` → versioned JSON with `fetched_at` + schema version).
- MODIFY `scripts/bundle/build-bundle.sh` (include `prices/` dir; exporter run at build time or curated seed dataset shipped) and `scripts/bundle/assets/bundle.sh.in` (`load` imports snapshots — psql copy or backend admin import endpoint `POST /api/cost/pricing/import-snapshots`).
- MODIFY `platform/backend/services/pricing/sync.py`: honor `AIRGAP_MODE` env — `fetch_and_ingest` refuses external talk when set (it is the package's ONLY external point, per its docstring); keep `allow_sync_or_async` decorator semantics.
- MODIFY `platform/backend/routers/cost.py`: user-triggered refresh endpoint (online-only) + snapshot freshness surfacing (dated stamps; existing fail-closed `UNKNOWN_PRICE` principle — never silent $0).
- MODIFY settings + `.env.example` + compose base env: `AIRGAP_MODE`. CREATE `platform/docs/AIRGAP.md` (refresh procedure, staleness warnings).
**Verification:** pytest roundtrip (export→import→resolver serves prices), air-gap refusal test; `build-bundle.sh --dry-run` lists `prices/`; manual: import into clean DB, `GET /api/cost/*` works with zero egress.
**Risks:** schema drift between exporter/loader (version field + tolerant loader); bundle bloat (compress; top-150-types coverage per risk register); snapshot staleness honesty in UI.

### F9.5 — Open-core split
**Goal:** Core permissive (MPL-2.0 posture — LICENSE text already salvaged in F9.4), `ee/` under BUSL-1.1/commercial, license headers, CONTRIBUTING + DCO, source-available positioning docs.
**Files:**
- Root `LICENSE` (MPL-2.0) — landed via F9.4; VERIFY presence here.
- CREATE `ee/` scaffold: `ee/README.md` (occupants policy), `ee/LICENSE` (official BUSL-1.1 text), placeholder dirs documenting intended residents (advanced RBAC-override extras, SAML connector extras, support features per spec). **v1 = scaffold + policy only; no code movement** (avoids churn; moves become follow-ups).
- CREATE `CONTRIBUTING.md` (DCO sign-off model — `Signed-off-by:` trailer; lighter than CLA) + optional `.github/workflows/dco.yml` checker.
- CREATE `docs/OPEN-CORE.md`: positioning (core MPL-2.0 vs ee commercial/source-available), supported editions, contribution terms, trademark note.
- CREATE `scripts/licensing/add_headers.py` (+ Makefile target): SPDX header sweep (`# SPDX-License-Identifier: MPL-2.0` after shebang, before docstring; TS equivalent) across `platform/backend/**/*.py` and frontend source dirs; exclude node_modules/dist/coverage/vendor/generated; idempotent re-run.
**Verification:** header script idempotence (second run = no-op diff); FULL pytest suite parity (headers are inert — but docstring/shebang ordering can upset ruff: run `ruff check --config .sast/ruff.toml platform/backend` and fix placements); `npm run typecheck`; single dedicated mega-commit for the sweep.
**Risks:** giant mechanical diff (isolate it); BUSL text accuracy (copy official 1.1 verbatim); DCO-vs-CLA choice — DCO recommended; keep ee/ empty-but-described until a real EE feature exists (no vaporware code).

### F9.9 — LLM host guide
**Goal:** Document self-hosted LLM paths (Linux+CUDA vLLM/Ollama), model download script with checksums, endpoint-agnostic gateway docs, sizing.
**Files:**
- CREATE `platform/docs/LLM-HOSTING.md`: vLLM (image, serve flags, OpenAI-compatible port), Ollama, Linux+CUDA prerequisites, sizing guidance (control plane ~4GB excl. LLM; VRAM tiers by model size), endpoint-agnostic config (model_configs `base_url`; LiteLLM router — platform already speaks any OpenAI-compatible endpoint), health-probe UX cross-ref (U1.2), macOS MLX dev continuity note.
- CREATE `scripts/download_models.sh` + `checksums/models.sha256`: hub downloads with SHA256 verification, resume, offline cache dir convention. **Link to hubs — never redistribute weights** (mirrors the Chef/Puppet BYO-license principle).
- MODIFY `platform/docs/DEV-STACK.md` cross-link.
**Verification:** `bash -n`; checksum script self-test on a tiny fixture; docs link/render check.
**Risks:** CUDA driver variance (document only tested combos); model licenses (hub links only); keep guide endpoint-agnostic — no vendor lock-in language.

### F9.10 — Release gate
**Goal:** CI proves install→smoke on a network-isolated runner and publishes the bundle fingerprint. Same artifact tested = artifact shipped.
**Files:**
- CREATE `.github/workflows/release-gate.yml`: triggers = release/tag + `workflow_dispatch` + weekly schedule. Steps: build bundle (`build-bundle.sh --generate-test-key` for dispatch/PR-shaped runs; release key for tags) → **isolation**: `ubuntu-latest` with an egress-block step (iptables/nftables OUTPUT policy DROP except loopback; belt-and-braces: compose `internal: true` networks + `pull_policy: missing` since `bundle.sh load` pre-loads every image) → `bundle.sh verify` → `load` → `up` → `smoke` → publish fingerprints (SHA256SUMS, `.sig`, manifest.json image digests) to job summary + artifacts; negative test: tamper an image tar ⇒ `verify` must FAIL.
- POSSIBLY MODIFY `scripts/bundle/selftest.sh` for a CI-fast subset.
**Verification:** workflow green on dispatch; fingerprints published; tamper-negative-test red-as-expected.
**Risks:** true net-isolation on shared runners is imperfect (egress block + pull_policy + pre-load = defense in depth; document the threat model); runtime budget (image loads take minutes — timeout 45min); if GitHub isolation proves insufficient, self-hosted restricted runner is the fallback (note `runner-images.yml` precedent for self-hosted labels).

---

## 4. PHASE 5 CARD BREAKDOWN (Wave 5 proposals)

| # | Title | Body | Assignee profile | Dependencies |
|---|-------|------|------------------|--------------|
| P5.1 | GCP cloud adapter GA | Implement `services/cloud_adapters/gcp.py` against the existing `CloudAdapter` Protocol (inventory_list, pricing_lookup, drift_query, regions_list, credentials_resolve) and register it — the seam docstring mandates "a new class, never a router edit." Cover GCP SKU pricing into `price_snapshots` and add emulator/mock-backed tests plus a LiveSmoke integration test. | iacgenie-backend | F5.1 seams (done); F8.2 org-scoping for credentials; P5.2 optional |
| P5.2 | GCP Terraform modules GA | Author GA-quality Terraform modules under `platform/infra/` for GCP (network/VPC, compute, GCS, IAM, optional GKE) paralleling the AWS module set, with outputs consumable by the generator and documented variable contracts. Validate with `tofu validate`/plan in CI against a sandbox project or emulator. | iacgenie-devops | None hard; pairs with P5.1 for pilot demos |
| P5.3 | Azure planning spike (design doc only) | Produce `docs/AZURE-SPIKE.md`: adapter feasibility against the CloudAdapter Protocol, ARM/az API mapping for inventory+drift+pricing, auth story (managed identity vs SP), TF module outline, effort estimate. NO production code — decision document with a recommended go/no-go and sequencing. | iacgenie-product (+backend reviewer) | None |
| P5.4 | SCIM provisioning (F8.10) | Implement SCIM 2.0 `/scim/v2/Users` + `/Groups` endpoints backed by `org_memberships`/`invitations`/`project_role_overrides`, enabling Okta/Entra-driven joiner-leaver flows; map SCIM groups onto the F8.7 group→role mapping; enterprise-tier candidate for `ee/`. | iacgenie-backend + iacgenie-security | F8.1/F8.5 (orgs, invites), F8.7 (mapping), F8.4 (roles) |
| P5.5 | Slack & Teams alert channels | Extend the drift notifier's closed channel vocabulary (`services/drift/notifier.py` CHANNEL_*) with `slack`/`teams` webhook channels, add settings columns to `drift_alert_settings`, delivery-ledger rows, and NotificationBell/Settings UI chips; honor severity floors and cooldowns identically to existing channels. | iacgenie-backend + iacgenie-frontend | F2.8 notifier (done); F8.2 (org-scoped settings) |
| P5.6 | Recipe gallery / marketplace | Evolve the F3.2 `recipes` catalog into a browsable gallery: community submission + moderation flow, versioning/ratings, org-scoped private recipes vs published globals, one-click instantiate into an architect session or project. Marketplace publishing is an EE candidate. | iacgenie-fullstack | F3.2 catalog (done); F8.x (org ownership/scoping) |
| P5.7 | SOC2 preparation | Build the controls checklist (`docs/SOC2-CONTROLS.md`) mapped to actual repo evidence: audit-log exports (F8.8), access-review reports from `org_memberships`, change-management linkage to CI/isolation-gate, backup/DR drill records (F9.7), vulnerability mgmt (sast workflows); automate evidence collection scripts and file gap-remediation tickets. | iacgenie-security + iacgenie-devops | F8.8 audit scoping, F9.6/F9.7 runbooks, F9.10 release gate |
| P5.8 | Enterprise dedicated-DB hybrid tenancy | Add the enterprise option from F8 research: shared-RLS for the mass, dedicated Postgres per enterprise org — an org→engine routing layer (registry table), provisioner script/Ansible task, per-DB backup wiring (F9.7), and RLS retained as the shared-tier default. Pilot with one design-partner shape. | iacgenie-backend + iacgenie-devops | F8.1/F8.2 (org model + RLS), F9.7 (per-DB backup), F9.4 (enterprise licensing hook) |

Deferred by design: F8.9 domain-capture auto-join (spec says "defer ok") — candidate to slot beside P5.4 if enterprise demand materializes.

---

## 5. CROSS-CUTTING RULES FOR THE EXECUTOR FLEET

1. **Commit format** (match repo log exactly): `<type>(<scope>): F<x.y> <title>` — types seen: `feat`, `test`, `fix`, `docs`; scopes: `orgs`, `drift`, `bundle`, `state`, … Blank line, bullet body listing files/decisions/tradeoffs, then trailer **`Kanban: t_<card-id>`**. End every card with commit **+ push**.
2. **Push verification:** after `git push origin main`, confirm `git ls-remote origin refs/heads/main` equals local `git rev-parse HEAD`. NEVER force-push; never rewrite published history.
3. **One card per task, sequential.** Tree must be clean (`git status` empty) at card boundaries except intended files. No WIP/fixup commits left behind.
4. **Migration numbering rule:** never edit a pushed revision. New numeral = `max(existing)+1` recomputed AT EXECUTION (`ls platform/backend/migrations/versions/*.py`), `down_revision` = the ACTUAL head id then (`python3 -m alembic heads`). Alembic links by ID, not numeral. Plain idempotent SQL, PG15 dialect (`IF NOT EXISTS`/`ON CONFLICT`/`ADD COLUMN IF NOT EXISTS`). Phase-4 migrations are ADDITIVE only. Expect 041 (F8.1), 042/043 (F8.2), 044 (F8.8) — recompute regardless.
5. **Ansible is SSOT for deployed infra:** never SSH into hosts or hand-edit live/deployed configuration. Repo files (compose base, `infra/ansible/**`, `scripts/**`) are editable; anything that must change on running machines ships as playbook/role changes or documented task snippets for ops to apply.
6. **Test baselines:** backend full suite ≈ **2168 passed with a KNOWN failure set — parity is the bar** (per 8f0212d note); don't chase pre-existing failures. Isolation suite tally is a CONTRACT: `python3 -m pytest tests/isolation -v -ra` from `platform/backend` (NEVER bare `pytest`); any marker/tally change updates README + workflow comment + markers in ONE commit. Frontend: `npm run typecheck` + `npm run test` (vitest). Lint parity with CI: `ruff check --config .sast/ruff.toml platform/backend`, `mypy --config-file .sast/mypy.ini platform/backend`. `bash -n` every touched shell script.
7. **Stash hygiene:** `stash@{4}` is a mixed bag — cherry-pick INDIVIDUAL files with `git show 'stash@{4}^3':<path> > <dest>`; NEVER `stash pop`/`drop`. Leave the preview WIP and stale TopBar/SearchModal hunks alone (they regress shipped U0.10 work). Reference the salvage in the commit body.
8. **Env/config discipline:** every new env var lands in `.env.example` + compose-base passthrough + docs in the same card. Never commit real `.env` (gitignored; `.env.test`/`.env.example` allowed). `dist/` is gitignored — bundle outputs never committed.
9. **Scope discipline:** no speculative refactors, no backwards-compat shims, no comments explaining WHAT. Destructive/irreversible operations on shared state (deploys, host changes, force-push, stash drops, migration squashing) are OUT OF SCOPE for the fleet — flag for human review instead.
10. **Branch:** work directly on `main` per repo convention; the isolation-gate + sast workflows are the PR/push gates.

---

## Verification summary (end-to-end after all cards)

- `cd platform/backend && python3 -m pytest tests/isolation -v -ra` → new contracted tally (P4 awake, GAP-1 closed+strict, RLS proofs green).
- Full backend suite at baseline parity; `ruff`/`mypy` deltas not worse than baseline.
- `cd platform/frontend && npm run typecheck && npm run test` green.
- `scripts/bundle/selftest.sh` + `build-bundle.sh --dry-run` green; release-gate workflow proven on dispatch.
- Manual gates (recorded, not automatable by fleet): clean-VM cold install < 30 min; backup→wipe→restore drill; two-browser org-switch/invite walkthrough; license grace/expiry demo (Wave-4 exit criteria).