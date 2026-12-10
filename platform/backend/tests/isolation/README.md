# F8.3 — Two-Tenant Isolation Suite (CI merge gate)

Merge gate for multi-tenant isolation. Runs on every PR to `main` and on every push to
`main` via [.github/workflows/isolation-gate.yml](../../../../.github/workflows/isolation-gate.yml).

State after F8.3: the suite is COMPLETE — every formerly tracked gap is an assertion,
nothing is permitted to fail or xfail, and the engine-level enforcement F8.2 added
(PostgreSQL ROW LEVEL SECURITY) now has its own proof module.

## Research-template properties — enforcement status

| # | Property | Enforcement today | Module (tests) | Status |
|---|----------|-------------------|----------------|--------|
| P1 | cross-tenant read ⇒ 0 rows | application predicates/filters **+** engine RLS | `test_cross_tenant_read.py` (16: predicate, filter, SQL, middleware) · `test_rls_enforcement.py` (engine leg) | **Enforced + tested at both layers.** |
| P2 | missing tenant ⇒ 0 rows | router 400 boundary + zero-match sentinel **+** engine RLS | `test_missing_tenant.py` (4) · `test_rls_enforcement.py` (engine leg) | **CLOSED (was GAP-1).** |
| P3 | 200 parallel pooled requests ⇒ no leakage | `SET LOCAL`-scoped transactions; pooled sessions | `test_parallel_no_leak.py` (2, `@pytest.mark.integration`) | **Tested** through a SQLite `QueuePool` proxy standing in for PgBouncer+Postgres. |
| P4 | cache-key isolation | `utils/cache_keys.cache_key(org_id, …)` | `test_cache_key_isolation.py` (2) | **ACTIVE since F8.2** — the discovery helper finds the builder and asserts per-tenant key separation. |
| — | writes cannot claim another org | RLS `WITH CHECK` | `test_rls_enforcement.py` | **Proven against a real PostgreSQL** (skips cleanly without one). |

## Final tally — the contract

The tally below is declared in THREE places that must move together: this file, the
header comment of `isolation-gate.yml`, and the markers in the modules. Verified with
`python3 -m pytest tests/isolation -v --tb=short -ra`.

| Run mode | Result |
|----------|--------|
| **Gated run** (CI: `postgres:15-alpine` service up ⇒ RLS proof activated) | **29 passed · 0 xfailed · 0 skipped · 0 failed · 0 errors** |
| **Bare local run** (no PostgreSQL, no opt-in) | **26 passed · 0 xfailed · 3 skipped · 0 failed · 0 errors** |

The 3-test delta is exactly `test_rls_enforcement.py`, which **skips cleanly** rather
than passing vacuously when no database is reachable. Nothing else in the suite is
conditional: **0 xfailed**, and no `xfail` marker of any kind remains (see GAP-1 below
for why removal beat `strict=True`).

Asymmetry that is deliberate: **inside the gated run the database is mandatory.** Under
`CI` the workflow has booted a `postgres:15-alpine` service for those three tests, so an
unreachable or unnavigable database makes the gate **FAIL** instead of skipping — a
silent skip there would render the 29-passed figure above untrue. Off-CI, the same
condition skips.

### Module inventory

| Module | Property | Tests | Notes |
|--------|----------|-------|-------|
| `test_cross_tenant_read.py` | P1 | 16 | Groups 1–4: predicate, filter, SQL, middleware (direct await). |
| `test_missing_tenant.py` | P2 | 4 | Fail-closed filter, zero-row SQL, 400 boundary, GAP-2 adapter pin. |
| `test_parallel_no_leak.py` | P3 | 2 | `integration`-marked; 200-task storm + contention reads. |
| `test_cache_key_isolation.py` | P4 | 2 | Auto-activated by discovery; would go red if the builder vanished. |
| `test_gap2_session_states.py` | GAP-2 disposition | 2 | Static (migration 042 classification) + behavioural (resolver ordering). |
| `test_rls_enforcement.py` | engine RLS | 3 | `integration`-marked; needs a reachable PostgreSQL. |
| `conftest.py` | — | 0 | Fixtures/helpers only; no tests. |

## Architecture reality note (updated by F8.2, completed by F8.3)

Isolation is **no longer application-layer only**. What exists:

* **Schema** — migration `042_org_id_columns` adds a nullable `org_id UUID` + leading
  index to every tenant table and backfills it (project → user → ancestor strategies);
  `audit_logs` is deliberately deferred to F8.8.
* **Policy** — migration `043_rls_policies` `ENABLE`s **and `FORCE`s** ROW LEVEL
  SECURITY per table with one policy whose `USING` and `WITH CHECK` are the same
  predicate: `org_id = nullif(current_setting('app.current_org_id', true), '')::uuid`.
  Missing context ⇒ zero rows; a write carrying another org's id is refused.
* **Plumbing** — `db/tenant_scope.org_scope()` / `org_scope_sync()` issue `SET LOCAL`
  inside an explicit transaction (PgBouncer transaction-mode safe) for requests,
  repositories and Celery tasks; `middleware/org_context.py` publishes
  `request.state.org_id` from VERIFIED claims/membership only.
* **Proof tooling** — `scripts/shadow_read_verification.py` compares app-layer
  expectations against RLS-visible rows before anyone leans on the enforcement;
  `test_rls_enforcement.py` is its permanent, automated counterpart.
* **Application layer** (unchanged, still load-bearing) — `middleware/multi_tenant.py`
  (`check_project_access`, `tenant_isolation_filter`, `enforce_project_isolation`),
  `middleware/tenant_middleware.py` (`require_project_id`), and the real Core tables in
  `db/adapters/persistence_adapter.py`.

The suite still exercises that production code as-is (no mocked production modules; the
only seam patched is the JWT validator `multi_tenant.get_current_user_info`, so no
Keycloak is needed).

## GAP-1 — CLOSED by F8.2

`tenant_isolation_filter` used to return the query **unchanged** when `project_id` was
falsy, so a non-admin caller reaching a query path without tenant context read *every*
tenant's rows. The remediation procedure was executed in order:

1. the filter now pins `NO_TENANT_SENTINEL` for non-admins (platform-admins are still
   exempt, checked first, so an operator's unscoped read stays deliberate);
2. tests 17/18 turned XPASS;
3. their `xfail` markers were **removed** — the contract is asserted outright, which is
   stricter than a `strict=True` xfail on a passing test (**no residual xfail pins
   exist anywhere in this suite**);
4. the pinning test (`test_current_fail_open_behavior_PINNED_as_regression_guard`) was
   **deleted**: it photographed the gap and fails by design once the gap closes.

Deleting step 4 is the procedure, not a weakening — the behaviour it encoded is now the
positive assertion in 17/18.

## GAP-2 — disposition recorded (F8.2 decision) and pinned (F8.3)

`session_states` has **no `project_id`** column, so it could not be attributed through
the project join the way every other tenant table was.

**Decision: INCLUDE `session_states` in the tenant set — do not exempt it.**

* Rationale: a session is user-owned work (one build per prompting user), so its tenant
  is derivable from the **owner's** membership. Migration 042 backfills it with the
  `user` strategy, and `iterations` / `artifacts` / `tofu_runs` / `plan_approvals` /
  `pipelines` inherit the same org through `session_id`. Exempting the table would have
  left the largest write-heavy family outside RLS entirely.
* Coverage added by F8.3 (`test_gap2_session_states.py`), so the decision cannot reverse
  silently:
  * **static** — migration 042's `_BACKFILLS["session_states"]` is the `user` strategy,
    resolved through `org_memberships` and never through `tgt.project_id`; the session
    descendants are wired through it; the Core table really has no `project_id`.
  * **behavioural** — `db.tenant_scope.resolve_org_for_user` applies the identical
    ordering (org owning the user's projects first, then oldest membership, then org
    id) on a throwaway SQLite tenancy schema, and resolves a real `session_states` row
    to its owner's org.
* Consequence for readers: `PersistenceAdapter.list_sessions(user_id=None)` still has
  **no application-layer** tenant floor. Under RLS the engine now returns zero rows for
  a session with no `app.current_org_id`, and only the caller's own org otherwise — but
  the adapter predicate itself is still missing, so
  `test_missing_tenant.py::test_list_sessions_without_user_pin_GAP2` keeps pinning it.
  Closing the adapter floor is a deliberate follow-up, not something this suite
  pretends away.

## Engine-level RLS proof — how to activate it

`test_rls_enforcement.py` proves the three properties the policies promise, against a
real PostgreSQL, **through a privilege-demoted role** (a superuser or `BYPASSRLS` role
would sail through the policies and prove nothing):

1. cross-tenant read ⇒ 0 rows (with a positive control: each tenant sees its own rows,
   so a zero is *narrowing*, not an empty table);
2. missing `app.current_org_id` ⇒ 0 rows, including on a connection recycled from the
   pool after a scoped transaction (`SET LOCAL` must die with its transaction);
3. a write stamped with another org is **refused**, while the same role's own-org write
   succeeds.

The rig is a private schema (`isolated_rls_proof`) whose policy is created from the
CONSTANTS migration 043 ships (`POLICY_NAME`, `POLICY_PREDICATE`), so the proof tracks
the shipped spelling; teardown drops the schema and the role.

Activation — either form, both opt-IN (and `CI` upgrades "cannot" from skip to failure):

```bash
cd platform/backend
IACGENIE_RLS_TEST_DB_URL=postgresql+psycopg2://user:***@host:5432/db \
    python3 -m pytest tests/isolation/test_rls_enforcement.py -v

# or the CI service contract (what isolation-gate.yml exports):
CI=true POSTGRES_HOST=localhost POSTGRES_PORT=5432 \
       POSTGRES_USER=… POSTGRES_PASSWORD=*** POSTGRES_DB=… \
    python3 -m pytest tests/isolation -v
```

Ambient `POSTGRES_*` alone is **not** honoured: `config.database` loads
`platform/backend/.env` into the environment, so believing it unconditionally would
make a routine suite run erect a schema and a ROLE inside the developer's live
database. Hence the `CI` / `IACGENIE_RLS_TESTS=1` opt-in.

A target that is not PostgreSQL to begin with -- a stray `sqlite:`/`mysql:` URL, or an
interpreter with no `psycopg2`/`psycopg` driver installed -- is judged exactly like an
unreachable server: **skip** off-CI, **fail** under `CI`. Neither may surface as an opaque
collection error; a gate that crashes on its configuration is no better than one that
crashes on isolation.

## Known-behaviour pins worth knowing

* `check_project_access(claims, "")` is `True` **by design** (empty filter ⇒ router-level
  `require_project_id` is the guard). Asserted so tightening it is a conscious act.
* Platform-admin bypass (predicate, filter and SQL levels) is deliberate and asserted, so
  any future restriction is reviewed rather than accidental.
* The raw-table control in `test_cross_tenant_read.py` asserts BOTH halves: the table
  genuinely holds all rows, and a tenant-less filtered read yields none.
* The RLS rig's positive controls play the same role at the engine: rows demonstrably
  exist, so the zeros are the policy talking.

## Rolling the enforcement out (read before deploying 042/043)

`043` ships `FORCE ROW LEVEL SECURITY`, so on a PostgreSQL install the engine — not
the application — decides visibility from that moment on. Two consequences operators
must plan for:

1. **Reads** by a role without `BYPASSRLS` return **zero rows** unless the transaction
   pins a tenant. Wire them through `db.tenant_scope.org_scope(org_id)` (requests get
   `request.state.org_id` from `middleware/org_context.py`; Celery tasks pass the org
   explicitly — workers have no JWT).
2. **Writes** are checked by `WITH CHECK`: an `INSERT` that leaves `org_id` NULL (or
   stamps another org) is REFUSED. Writer paths must therefore stamp `org_id` from the
   same verified context before the enforcement is leaned on. Until they do, rows stay
   NULL (the column is deliberately nullable) and the Phase C audit measures the gap.

Safe order of operations: land 042 → stamp writers → run
`scripts/shadow_read_verification.py --org-id <uuid> --role <app-role>` (MATCH on every
sampled table) → only then rely on 043. Migrations themselves must run as a `BYPASSRLS`
role or superuser; the revision warns loudly when it cannot.

## Residual risks tracked elsewhere (not suite regressions)

* Uniqueness widening stopped at three indexes; `plan_approvals.session_id`,
  `state_addresses(workspace_id, resource_address)` and
  `architect_options(session_id, recipe_slug, variant_key)` are blocked by live
  `ON CONFLICT` targets — documented in `043_rls_policies`'s docstring.
* Writer paths that still insert without stamping `org_id` leave NULL rows; the column
  stays nullable until the Phase C audit. Count the remainder with the diagnostic
  queries in that migration's docstring.
* `projects` is deliberately NOT policy-covered yet: it is the tenancy anchor whose
  `org_id` migration 041 owns, and scoping it belongs with the F8.5 router work.
* `PersistenceAdapter.list_sessions(user_id=None)` has no application-layer tenant floor
  (pinned above; engine-level RLS compensates until it is threaded).

## How to run

```bash
cd platform/backend && python3 -m pytest tests/isolation -v
```

Always `python3 -m pytest` (never bare `pytest`) so the backend root is on `sys.path`.
Add `-ra` to print skip reasons (there are no xfail reasons left to print). Expect
**26 passed · 3 skipped** with no database, **29 passed** with one.

## CI

`.github/workflows/isolation-gate.yml` runs the suite on every PR to `main` and on
pushes to `main` (plus `workflow_dispatch`), on Python 3.11 to match
`platform/backend/Dockerfile`, with a `postgres:15-alpine` **service container** (same
major as `infra/docker-compose/docker-compose.base.yml`) so the RLS module runs instead
of skipping. GitHub Actions is the live runner on this instance — there is no Gitea
`act_runner` deployed here, so no `.gitea/workflows` mirror (same rationale as
`nightly-tofu-compat.yml`).
