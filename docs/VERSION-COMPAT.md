# Version compatibility grid (EVOLUTION-PLAN §F9.6)

Audience: operators planning an upgrade, and release engineers deciding what a
release is allowed to break.

Companion: [`RUNBOOK-upgrades.md`](RUNBOOK-upgrades.md) (the procedure),
[`RUNBOOK-backup-dr.md`](RUNBOOK-backup-dr.md) (the dump/restore mechanics),
[`platform/docs/LICENSING.md`](../platform/docs/LICENSING.md) (instance-bound grants).

---

## 0. Provenance

| Statement | Status |
|---|---|
| The alembic chain is linear and **forward-only**; `041` is the first tenancy-aware revision | **Verified** (`alembic heads`, revision docstrings) |
| Head at the time of writing: **`045`** (`045_idp_group_mappings.py`) | **Snapshot** — re-derive with `alembic heads` before every upgrade |
| Backend/frontend/worker images ship in one bundle and share one tag namespace | **Verified** (`manifest.json`, compose `${…_IMAGE}` parameters) |
| Exact cross-release API compatibility for every historical pair | **NOT ENUMERATED** — no machine-readable API contract matrix exists yet; §5 proposes one |

⚠️ Version grids rot. This file is a **rule set plus a snapshot**, not a
guarantee: the rules in §2 hold regardless of the numbers in §3, and the numbers
must be re-derived at execution time (parallel workstreams land out of numeral
order — see `WORKSPACE-CONVENTIONS.md`).

---

## 1. Where each component's version lives

| Component | Ships as | Version identity | Source of truth |
|---|---|---|---|
| Bundle (whole release) | `iacgenie-bundle-<ver>-<os>-<arch>.tar.gz` | `git describe --tags --always --dirty` | `manifest.json` (`version`, `commit`, `built_at`) |
| Backend API | `iacgenie-backend` image | bundle version + `commit` | `manifest.json` |
| Celery worker / beat | **same** backend image | bundle version | `manifest.json` |
| OpenTofu runner sidecar | **same** backend image | bundle version | `manifest.json` |
| Frontend (SPA behind nginx) | `iacgenie-frontend` image | bundle version | `manifest.json` |
| Database schema | alembic revisions | revision IDs `0001 … <head>` | `platform/backend/migrations/versions/` |
| PostgreSQL / Redis / MinIO / OpenBao / Keycloak / Gitea | pinned images in compose | image tag in compose | `infra/docker-compose/docker-compose.base.yml` |
| Keycloak realm | realm `iacgenie` + client `iacgenie-app` | realm export / provisioning scripts | `infra/ansible/roles/keycloak_realm/`, `infra/scripts/keycloak-provision.sh`, `setup_keycloak_realm.py` |
| Licenses (grants) | Ed25519 grant bound to instance id | grant expiry, not app version | `LICENSE_STATE_DIR` volume (F9.4) |

Two consequences worth stating:

* **The frontend has no independent version.** `platform/frontend/package.json`
  carries `0.0.0`; its compatibility is mediated entirely by the bundle. Asking
  "which frontend am I running?" means asking "which bundle?".
* **The commit is the identity, the version is the label.** Two bundles can share
  a version string if built from different commits; `manifest.commit` and the
  signer fingerprint disambiguate them.

---

## 2. The compatibility rules

| Axis | Rule | Enforcement |
|---|---|---|
| backend ↔ frontend | Same bundle. Mixed generations are permitted only when the release notes state the REST contract is backward compatible | Release notes; `bundle.sh smoke` proves both respond, not that they agree |
| backend ↔ schema | The backend must never run against a schema OLDER than the revisions it imports. Newer-than-expected is tolerated (additive revisions) but untested | Migrator gate: `alembic upgrade head` completes **before** the backend starts (`depends_on: service_completed_successfully`) |
| schema ↔ schema | Forward-only. `alembic downgrade` is unsupported; the pre-upgrade dump is the downgrade | [`RUNBOOK-upgrades.md`](RUNBOOK-upgrades.md) §1, §6 |
| backend ↔ Keycloak realm | Realm `iacgenie`, client `iacgenie-app`; the app DB is the **authorization** source of truth. IdP groups are a role *suggestion* only | Token validation in `middleware/jwt_validator.py`; group→role mapping table (revision `045`) |
| bundle ↔ installer | `install.sh` warns when its baked-in version disagrees with `manifest.json` | installer banner check |
| bundle ↔ registry mirror | Tags are immutable and mirrored 1:1; `bundle.sh up` always uses `--pull never` | `bundle.sh load --registry HOST[/ns]` |
| licenses ↔ instances | Grants bind to `instance.id` on a persistent volume, not to a version | F9.4 license service |

Explicitly **not** guaranteed:

* No support window is promised for running two backend versions simultaneously.
* No promise that an old frontend drives a new backend beyond the notes.
* No promise that a database created by release N opens with release N−1.

---

## 3. Migration-head timeline (snapshot at head `045`)

Re-derive before use:

```bash
cd platform/backend && .venv/bin/python -m alembic heads      # expect a single head
ls migrations/versions | sort | tail -5
```

| Revision | Card | What it does | Upgrade significance |
|---|---|---|---|
| `0001 … 040` | F1–F7 | Platform evolution (state, drift, approvals, pricing, shadow infra…) | Ordinary additive territory; `040_shadow_infra_snapshots` is the last PRE-tenancy head |
| **`041_org_tenancy_schema`** | **F8.1** | Creates `organizations`, `org_memberships`, `invitations`, `project_role_overrides` and adds nullable `projects.org_id`, with a default-org backfill | **THE FIRST TENANCY-AWARE UPGRADE.** Strictly additive, no RLS yet, no consumer yet — designed to land early so later tenancy cards build on stable ground |
| `042_org_id_columns` | F8.2(A) | Adds `org_id` to every tenant table + backfill | Makes the tenancy classification discoverable by `043` |
| `043_rls_policies` | F8.2(B/C) | `ENABLE` + `FORCE ROW LEVEL SECURITY` with `USING`/`WITH CHECK` on `app.current_org_id` | **Behaviour cliff.** Missing tenant context ⇒ **zero rows**, for every role including the owner. Migrations must run as `BYPASSRLS`/superuser (or a `session_replication_role = replica` window) |
| `044_audit_logs_org_id` | F8.8 | `audit_logs.org_id` + index; scoped admin auditing | Audit queries change shape; legacy NULL rows keep a documented visibility rule |
| `045_idp_group_mappings` | F8.7 | Keycloak group/claim → canonical role mapping rows | Realm groups become configurable; app-DB membership/overrides still win |

Reading the table as an operator:

* Crossing **`041`** is safe and boring — that is the point of an additive
  skeleton revision. Old code ignores the new tables.
* Crossing **`043`** is the one that demands simultaneity: pre-F8.2 code does not
  set `app.current_org_id`, so after `043` commits it would observe **zero rows**
  on every tenant table. Code-only rollback across that boundary is not a
  rollback, it is an outage — restore the dump instead (§6 of the runbook).
* Between `041` and `045` the schema is *changing meaning*, not just shape. Each
  of those crossings deserves a staging rehearsal.

---

## 4. Worked example — the first tenancy-aware upgrade (`040 → 045`)

The scenario every self-hoster will hit once: moving from a pre-F8 release to a
tenancy-aware one.

```
BEFORE                                AFTER
bundle  1.x, head 040                 bundle  2.x, head 045
no org tables                         organizations / memberships / invites / overrides
no org_id anywhere                    org_id on every tenant table + audit_logs
no RLS                                FORCE RLS on app.current_org_id
Keycloak groups unused                optional group→role mapping (045)
```

Checklist, in order:

1. Read the release notes for every card between the two heads — especially
   F8.2 (RLS) and F8.4/F8.5 (permission enforcement), which change *who may do
   what*, not just what exists.
2. Take the pre-upgrade dump (automatic when you use `install.sh`; §4 of the
   runbook otherwise). Record `alembic_head_before` from `meta.json`.
3. Ensure the migration role can survive `043`:
   `ALTER ROLE iacgenie_migrator BYPASSRLS;` (or run as superuser for the window).
4. Upgrade backend + frontend + worker + beat **together** — they are one image
   family in one bundle; do not mix.
5. After the gate passes, confirm the head advanced and the platform still sees
   its data: a tenant-scoped query returning zero rows for an org that definitely
   has rows means the tenant context is not being set (`db/tenant_scope.py`).
6. Invite the first additional user and watch `org_memberships` populate — that
   is the observable proof tenancy is live, and it exercises the new tables
   end-to-end.
7. Write the record down (runbook §10 table).

Rollback plan for this specific crossing: restore the dump **and** pin the old
images. There is no code-only path back across `043`.

---

## 5. Declaring and detecting incompatibility

Today compatibility is communicated by release notes and enforced by tests
(isolation suite, unit tests around migrations). That is adequate but informal.
Proposed, not yet built:

* a machine-readable `compat.json` in the bundle manifest recording
  `schema_head_min`, `schema_head_max`, `api_contract` and `realm_requirements`;
* `install.sh` refusing (or loudly warning) when the running schema is outside
  the incoming bundle's declared range;
* a CI job that fails when a revision drops a column or narrows a type without a
  corresponding "breaking" label in the release notes.

Until then: **the release notes are the contract.** If a release changes an API
shape, a role name, an env var, or the realm, it must say so here and in the
notes — silently incompatible changes are the failure mode this document exists
to prevent.

---

## 6. Checking what you are actually running

```bash
# DATA_DIR / IACGENIE_PRE_UPGRADE_DUMP_DIR: wherever this install keeps them

# Bundle identity (version, commit, images, signer fingerprint)
./bundle.sh info

# Live schema head
docker compose -f compose/*.yml exec -T postgres \
  psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc 'SELECT version_num FROM alembic_version;'

# Repo-side head, for comparison
(cd platform/backend && .venv/bin/python -m alembic heads)

# Installed-ledger history (written by install.sh)
cat "$DATA_DIR/install-state.env"

# Last pre-upgrade dump: what you were running before, and at which head
cat "$IACGENIE_PRE_UPGRADE_DUMP_DIR"/*/meta.json

# Runtime health of both app tiers
curl -fsS "http://127.0.0.1:${IACGENIE_BACKEND_PORT:-3003}/api/health"
curl -fsSI "http://127.0.0.1:${IACGENIE_FRONTEND_PORT:-3002}/"
```

If the schema head is ahead of what the running backend expects, or the frontend
answers from a different bundle than the backend, stop and reconcile before
doing anything clever.
