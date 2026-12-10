# F8.3 — Two-Tenant Isolation Suite (CI merge gate)

Merge gate for multi-tenant isolation. Runs on every PR to `main` and on every push to
`main` via [.github/workflows/isolation-gate.yml](../../../../.github/workflows/isolation-gate.yml).

## Research-template properties

| # | Property | Tests | Status today |
|---|----------|-------|--------------|
| P1 | cross-tenant read ⇒ 0 rows | `test_cross_tenant_read.py` (16 tests: predicate, filter, SQL, middleware) | **Enforced + tested.** Application-layer isolation holds at all four layers. |
| P2 | missing tenant ⇒ 0 rows | `test_missing_tenant.py` (tests 17–21) | **PARTIAL.** Router boundary is fail-closed (400 `MISSING_PROJECT_ID`, test 20 ✅); the query filter is **fail-open** ⇒ GAP-1 (tests 17/18 xfail, test 19 pins the gap). |
| P3 | 200 parallel requests through the pool ⇒ no leakage | `test_parallel_no_leak.py` (tests 22–23, `@pytest.mark.integration`) | **Tested** via a SQLite `QueuePool` proxy standing in for PgBouncer+Postgres. |
| P4 | cache-key isolation | `test_cache_key_isolation.py` (tests 25–26) | **Dormant until F8.2** — discovery-based skip that auto-activates the moment an org/tenant-prefixed key builder exists. |

Expected tally: **21 passed · 2 xfailed · 2 skipped · 0 failed · 0 errors**. The xfail pair and
the skip pair are *designed*, tracked outcomes — not flakes.

## Architecture reality note

Postgres RLS (**F8.2**) and the `organizations` table (**F8.1**) do not exist yet. What ships
today is **application-layer** isolation only:

* `middleware/multi_tenant.py` — `check_project_access()`, `tenant_isolation_filter()`,
  `enforce_project_isolation()` (403 `PROJECT_ACCESS_DENIED`).
* `middleware/tenant_middleware.py` — `require_project_id()` (400 `MISSING_PROJECT_ID`).
* `db/adapters/persistence_adapter.py` — real Core table definitions (`deployments` is
  project-scoped; `session_states` is **not**).

The suite exercises that real code as-is (no mocked production modules; the only seam patched
is the JWT validator `multi_tenant.get_current_user_info`, so no Keycloak is needed). It is
written so F8.2 slots in **without restructuring**: the xfail pair flips to `strict=True`, and
the P4 tests wake up by themselves.

## GAP-1 — `tenant_isolation_filter` is fail-open on a missing tenant

`tenant_isolation_filter(query, claims, "")` returns the query **unchanged**, so a non-admin
caller reaching a query path without tenant context reads *every* tenant's rows.

Covered by tests 17–19 in `test_missing_tenant.py`.

**Fix procedure (when F8.2/F8.4 lands):**
1. Make the filter pin a zero-match sentinel (or raise) for non-admins when `project_id` is falsy.
2. Re-run: tests 17/18 turn **XPASS**.
3. Flip both markers to `strict=True`.
4. Delete test 19 (`test_current_fail_open_behavior_PINNED_as_regression_guard`) — it fails by
   design once the gap closes, which is exactly how the gate tells you to perform steps 3–4.

## GAP-2 — `PersistenceAdapter.list_sessions(user_id=None)` has no tenant floor

An unpinned call returns **every** tenant's sessions (`session_states` carries no `project_id`
column at all). Pinned by test 21; flagged for the F8.2 follow-up (org-scoped session listing).

## Known-behaviour pins worth knowing

* `check_project_access(claims, "")` is `True` **by design** (empty filter ⇒ router-level
  `require_project_id` is the guard). Asserted in test 3 so tightening it is a conscious act.
* Platform-admin bypass (predicate, filter and SQL levels) is deliberate and asserted, so any
  future restriction is reviewed rather than accidental.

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
