# F8.3 — Two-Tenant Isolation Suite (CI merge gate)

Merge gate for multi-tenant isolation. Runs on every PR to `main` and on every push to
`main` via [.github/workflows/isolation-gate.yml](../../../../.github/workflows/isolation-gate.yml).

## Research-template properties

| # | Property | Tests | Status today |
|---|----------|-------|--------------|
| P1 | cross-tenant read ⇒ 0 rows | `test_cross_tenant_read.py` (16 tests: predicate, filter, SQL, middleware) | **Enforced + tested.** Application-layer isolation holds at all four layers, now backed by engine-level RLS. |
| P2 | missing tenant ⇒ 0 rows | `test_missing_tenant.py` (tests 17–21) | **CLOSED (was GAP-1).** Router boundary answers 400 `MISSING_PROJECT_ID`; the query filter pins a zero-match sentinel for non-admins. |
| P3 | 200 parallel requests through the pool ⇒ no leakage | `test_parallel_no_leak.py` (tests 22–23, `@pytest.mark.integration`) | **Tested** via a SQLite `QueuePool` proxy standing in for PgBouncer+Postgres. |
| P4 | cache-key isolation | `test_cache_key_isolation.py` (tests 25–26) | **ACTIVE since F8.2** — the discovery helper finds `utils/cache_keys.cache_key` and both tests assert per-tenant key separation. |

Expected tally: **24 passed · 0 xfailed · 0 skipped · 0 failed · 0 errors**.
Every former tracked gap is now an assertion; there is deliberately nothing left in
the suite that is *allowed* to fail.

## Architecture reality note (updated by F8.2)

Isolation is no longer application-layer only. What now exists:

* **Schema** — migration `042_org_id_columns` adds a nullable `org_id UUID` + leading
  index to every tenant table and backfills it (project → user → ancestor strategies);
  `audit_logs` is deliberately deferred to F8.8.
* **Policy** — migration `043_rls_policies` `ENABLE`s **and `FORCE`s** ROW LEVEL SECURITY
  per table with one policy whose `USING` and `WITH CHECK` are the same predicate:
  `org_id = nullif(current_setting('app.current_org_id', true), '')::uuid`. Missing
  context ⇒ zero rows; a write carrying another org's id is refused.
* **Plumbing** — `db/tenant_scope.org_scope(org_id)` issues `SET LOCAL` inside an
  explicit transaction (PgBouncer transaction-mode safe) for requests, repositories
  and Celery tasks; `middleware/org_context.py` publishes `request.state.org_id` from
  VERIFIED claims/membership only.
* **Proof tooling** — `scripts/shadow_read_verification.py` compares app-layer
  expectations against RLS-visible rows before anyone leans on the enforcement.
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
tenant's rows. The remediation procedure below was executed in order:

1. the filter now pins `NO_TENANT_SENTINEL` for non-admins (platform-admins are still
   exempt, checked first, so an operator's unscoped read stays deliberate);
2. tests 17/18 turned XPASS;
3. their `xfail` markers were **removed** — the contract is asserted outright, which is
   stricter than a `strict=True` xfail on a passing test;
4. the pinning test (`test_current_fail_open_behavior_PINNED_as_regression_guard`) was
   **deleted**: it photographed the gap and fails by design once the gap closes.

Deleting step 4 is the procedure, not a weakening — the behaviour it encoded is now the
positive assertion in 17/18.

## GAP-2 — disposition recorded (F8.2 decision)

`session_states` has **no `project_id`** column, so it could not be attributed through
the project join the way every other tenant table was.

**Decision: INCLUDE `session_states` in the tenant set — do not exempt it.**

* Rationale: a session is user-owned work (one build per prompting user), so its tenant
  is derivable from the **owner's** membership. Migration 042 backfills it with the
  `user` strategy, and `iterations` / `artifacts` / `tofu_runs` / `plan_approvals`
  inherit the same org through `session_id`. Exempting the table would have left the
  largest write-heavy family outside RLS entirely.
* Consequence for readers: `PersistenceAdapter.list_sessions(user_id=None)` still has
  **no application-layer** tenant floor. Under RLS the engine now returns zero rows for
  a session with no `app.current_org_id`, and only the caller's own org otherwise — but
  the adapter predicate itself is still missing, so test 21 keeps pinning it. Closing
  the adapter floor is a deliberate follow-up, not something this suite pretends away.
* Attribution rule shared with live traffic: `db.tenant_scope.resolve_org_for_user`
  uses the identical ordering (org owning the user's projects first, then oldest
  membership), so a request and its historical rows resolve to the same tenant.

## Known-behaviour pins worth knowing

* `check_project_access(claims, "")` is `True` **by design** (empty filter ⇒ router-level
  `require_project_id` is the guard). Asserted in test 3 so tightening it is a conscious act.
* Platform-admin bypass (predicate, filter and SQL levels) is deliberate and asserted, so any
  future restriction is reviewed rather than accidental.
* The raw-table control in `test_cross_tenant_read.py` asserts BOTH halves now: the table
  genuinely holds all rows, and a tenant-less filtered read yields none.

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

## How to run

```bash
cd platform/backend && python3 -m pytest tests/isolation -v
```

Always `python3 -m pytest` (never bare `pytest`) so the backend root is on `sys.path`.
Add `-ra` to print the xfail/skip reasons.

## CI

`.github/workflows/isolation-gate.yml` runs the suite on every PR to `main` and on pushes to
`main` (plus `workflow_dispatch`), on Python 3.11 to match `platform/backend/Dockerfile`.
GitHub Actions is the live runner on this instance — there is no Gitea `act_runner` deployed
here, so no `.gitea/workflows` mirror (same rationale as `nightly-tofu-compat.yml`).
