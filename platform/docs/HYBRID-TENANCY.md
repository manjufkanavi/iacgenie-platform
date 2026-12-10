# Hybrid tenancy — shared RLS plus dedicated databases (P5.8)

Cards: **P5.8** (this), built on **F8.1/F8.2** (org model + RLS), **F9.7**
(per-DB backup), **F9.4** (enterprise licensing hook). Spec: `EVOLUTION-PLAN.md`
§F8 — *"Hybrid: shared RLS for the mass, dedicated DB for enterprise/BYOK."*

---

## 1. The one-paragraph version

Most organisations ride the **shared** PostgreSQL cluster, separated by the
Postgres row-level-security policies of migration 043. An **enterprise**
organisation may instead be granted its **own** PostgreSQL instance — physical
isolation, its own backup window, its own resize. Which engine an org rides is
**data**, not code: one row per org in `org_engines` (migration 049), interpreted
per request and per task by `db/engine_router.py`.

RLS is the **default and is never relaxed**. A dedicated database is migrated by
the same alembic chain, so the 043 policies exist there too: physical isolation
*adds* a guarantee rather than replacing a logical one.

---

## 2. Components

| Piece | Path | Role |
|---|---|---|
| Registry table | `platform/backend/migrations/versions/049_org_engines_registry.py` | `org_engines`: `org_id`, `engine_kind`, `dsn_ref`, `status`, `created_at`; backfills every existing org as `shared` |
| Routing layer | `platform/backend/db/engine_router.py` | org → connection target; secret-ref resolution; caching; fallback; metrics |
| Request hook | `platform/backend/middleware/org_context.py` | publishes `request.state.engine_target` beside `request.state.org_id` |
| Query hooks | `db/tenant_scope.py` (`org_engine_scope`, `org_engine_scope_sync`), `db/db_provider.py` (`get_session_for_org`) | consult the router instead of assuming the shared pool |
| Provisioner | `scripts/provision_dedicated_db.sh` | role + database + secret + registry row + backup entry |
| Backup wiring | `scripts/backup/pg_backup.sh --database <db>` via `/etc/iacgenie/backup.d/<slug>.env` | F9.7 tooling, one entry per dedicated DB |
| Ops automation | `scripts/PROPOSAL-ansible-dedicated-db-snippets.md` | **proposal only** — Ansible is SSOT, nothing applied |

---

## 3. The registry

```sql
CREATE TABLE org_engines (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    org_id      UUID NOT NULL REFERENCES organizations (id) ON DELETE CASCADE,
    engine_kind VARCHAR(32) NOT NULL DEFAULT 'shared',   -- CHECK: shared | dedicated
    dsn_ref     VARCHAR(512),                            -- POINTER, never a DSN
    status      VARCHAR(32) NOT NULL DEFAULT 'active',   -- provisioning | active | retired
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT org_engines_org_id_key UNIQUE (org_id)
);
```

Constraints that carry real weight:

* `org_engines_dsn_ref_not_a_dsn` — **rejects any `dsn_ref` containing `://`**.
  A connection string embeds username *and* password; this makes it impossible
  for the registry to hold a credential, however it is written.
* `org_engines_dsn_ref_required_when_dedicated` — a dedicated row must have a
  pointer, a shared row must not. Half-configured rows are a mistake, so they
  cannot exist.
* `UNIQUE (org_id)` — one engine per org, enforced by the database.

`engine_kind` is a CHECK-constrained VARCHAR rather than a native `ENUM` for the
reason migration 015 gave: adding a kind later (`byok`, `read-replica`) must not
require a type-change migration.

---

## 4. Routing semantics

`engine_router.resolve(org_id) -> EngineTarget`:

| Situation | Result |
|---|---|
| `ENGINE_ROUTER_ENABLED=false` | shared (`router-disabled`) |
| no org context (tenant-less request) | shared, **not cached** — an unscoped cache key is the leak this design forbids |
| no registry row (fresh install, SQLite dev box, unmigrated org) | shared (`unknown-org`) — **never an error** |
| row `engine_kind='shared'` | shared |
| row `dedicated`, `status!='active'` | **shared + loud warning** (`status-not-active`) |
| row `dedicated`, secret unresolvable | **shared + loud warning** (`secret-unresolved`) |
| row `dedicated`, engine unreachable | **shared + loud warning** (`dedicated-unreachable`) |
| row `dedicated`, everything healthy | dedicated |

Failures fall back **loudly**: `engine_routing_fallback_total{reason=…}` rises
and a WARNING names the org and the reason. Falling back is a capacity/latency
regression, never a security one — shared RLS still isolates that tenant.
Silence would be the dangerous outcome: an org would believe it is on isolated
hardware while riding the shared pool.

Resolutions are cached through `utils.cache_keys.cache_key`, so every entry is
org-prefixed (`org:<id>:engines:route`) and enumerable/purgeable per tenant:

* positive entries: `ENGINE_ROUTE_CACHE_TTL_SECONDS` (default 300s) — bounds
  staleness after an operator repoints an org;
* misses and failures: 15s — a new registration or a healed secret store is
  picked up quickly without turning every request into a lookup.

`engine_router.invalidate(org_id)` clears one org immediately.

---

## 5. Secrets: pointer in, credential in memory only

```
org_engines.dsn_ref = "openbao:secret/data/org-engines/acme#dsn"
                                   │
                                   ▼  GET /v1/secret/data/org-engines/acme
                             OpenBao KV  ──►  DSN  ──►  in-memory EngineTarget
                                                  (repr=False, masked in logs)
```

Accepted pointer spellings: `openbao:`/`bao:`/`vault:` prefixes, bare KV v2 paths
(`<mount>/data/<path>`), and terse `<mount>/<name>` (expanded with the
configured `ENGINE_KV_MOUNT`). The field defaults to `dsn` (`#field` overrides).

The DSN is fetched with the platform's existing OpenBao conventions — address
and token from the environment, token in the `X-Vault-Token` **header**, never
argv (same doctrine as `services/state_encryption.py`). Diagnostics use
`EngineTarget.masked_dsn()` (`postgresql://[svc:***]@host:5432/db`); `as_dict()`
omits secret material entirely.

---

## 6. Licensing (F9.4) — warn-only, like the rest of the guard family

Dedicated capacity is an enterprise entitlement. Consistent with
`middleware/license_guard.py`, an install **without** the entitlement still
routes dedicated rows but logs a WARNING and increments
`engine_dedicated_unlicensed_total`. Set
`ENGINE_DEDICATED_LICENSE_ENFORCED=true` to make the same condition a hard gate
that falls back to shared (`license-denied`).

An unreadable/absent license is treated as *entitled* (`license-unavailable`):
losing a license file must not evict a paying enterprise off its own database.
Entitlement name: `ENGINE_DEDICATED_LICENSE_FEATURE` (default `dedicated-db`; a
`"*"` wildcard grant also matches).

---

## 7. Operating it

```bash
# 1. Provision (prints the plan; writes nothing)
scripts/provision_dedicated_db.sh --org <uuid> --slug acme --dry-run

# 2. Do it for real (stores the DSN in OpenBao, upserts org_engines,
#    writes /etc/iacgenie/backup.d/acme.env)
scripts/provision_dedicated_db.sh --org <uuid> --slug acme

# 3. MIGRATE the new database - it is empty and knows nothing about the schema
cd platform/backend && .venv/bin/python -m alembic upgrade head   # targeted at the new DSN

# 4. Verify routing
.venv/bin/python -c "from db import engine_router; print(engine_router.describe('<uuid>'))"
```

Move an org back to shared (instant, reversible, non-destructive):

```sql
UPDATE org_engines SET status='retired', engine_kind='shared', dsn_ref=NULL
WHERE org_id='<uuid>';
```

Rotate a DSN: rewrite the OpenBao secret, then `engine_router.invalidate(org_id)`
(or wait out the TTL). Rotating the password *alone* strands the org on the
fallback path until the secret matches.

### Metrics

| Metric | Meaning |
|---|---|
| `engine_routing_decisions_total{engine,outcome}` | routing volume by kind and how it was reached |
| `engine_routing_fallback_total{reason}` | **alarm**: dedicated intent served by shared hardware |
| `engine_secret_resolution_total{result}` | KV fetches (`hit`/`miss`) |
| `engine_dedicated_probe_total{result}` | reachability probes (`ok`/`failed`) |
| `engine_dedicated_unlicensed_total` | dedicated traffic without the F9.4 entitlement |
| `engine_routing_cache_total{result}` | cache effectiveness (`hit`/`miss`) |

Alert on `increase(engine_routing_fallback_total[15m]) > 0` for any enterprise
tenant: it means that customer is not where their contract says they are.

---

## 8. Configuration

Documented in `platform/backend/.env.example` and passed through
`infra/docker-compose/docker-compose.base.yml` (backend, worker, beat).

| Variable | Default | Notes |
|---|---|---|
| `ENGINE_ROUTER_ENABLED` | `true` | `false` ignores the registry entirely |
| `ENGINE_ROUTE_CACHE_TTL_SECONDS` | `300` | staleness bound after a repoint |
| `ENGINE_ROUTER_OPENBAO_ADDR` | *(ambient)* | falls back to `OPENBAO_ADDR`, then storage `VAULT_ADDR` |
| `ENGINE_ROUTER_OPENBAO_TOKEN` | *(empty)* | **required** wherever a dedicated org exists |
| `ENGINE_KV_MOUNT` | `secret` | mount holding the pointers |
| `ENGINE_DEDICATED_LICENSE_FEATURE` | `dedicated-db` | F9.4 feature name |
| `ENGINE_DEDICATED_LICENSE_ENFORCED` | `false` | `true` = hard gate instead of warn-only |

---

## 9. Limits and deliberate non-goals

* **No automatic data migration.** Moving an existing org onto dedicated
  hardware is a dump/restore cutover with a freeze window — a runbook, not a
  flag flip.
* **No cross-engine queries.** Nothing joins rows across engines; analytics that
  span tenants must aggregate in the application layer, never in SQL.
* **Pooling per dedicated engine is an ops choice.** Dedicated pools are built
  directly; putting PgBouncer (`pool_mode=transaction`) in front of each is
  undecided and tracked in the Ansible proposal.
* **Retirement is never automated** (destructive). Rows are `retired`, databases
  are deleted by a human.
* **Ansible is SSOT.** Nothing in this card touches live hosts; the task
  snippets ship as a proposal for review.
