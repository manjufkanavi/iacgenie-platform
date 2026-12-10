# Runbook — Upgrades (EVOLUTION-PLAN §F9.6)

Audience: whoever moves an IaCGenie installation from one release to the next —
internal or customer, bundle-installed or estate-managed.

Companion code and docs:

| Thing | Where |
|---|---|
| Installer that performs the upgrade | [`scripts/bundle/assets/install.sh.in`](../scripts/bundle/assets/install.sh.in) → rendered as `install.sh` inside every bundle (F9.2) |
| Bundle runtime driver (`verify`/`load`/`up`/`smoke`/`info`) | [`scripts/bundle/assets/bundle.sh.in`](../scripts/bundle/assets/bundle.sh.in) → `bundle.sh` (F9.1) |
| Backup/restore primitives the dump reuses | [`scripts/backup/`](../scripts/backup/) (F9.7) — [`RUNBOOK-backup-dr.md`](RUNBOOK-backup-dr.md) |
| Compatibility grid | [`docs/VERSION-COMPAT.md`](VERSION-COMPAT.md) |
| Schema chain | `platform/backend/migrations/versions/` (alembic, **forward-only**) |
| Estate-scale service rollback | [`infra/scripts/rollback.sh`](../infra/scripts/rollback.sh) |

---

## 0. Provenance — what is proven and what is promised

| Claim | Status |
|---|---|
| `install.sh` detects an existing install, quiesces the app tier, takes a timestamped pre-upgrade dump, then migrates — in that order | **Verified offline** (stubbed `docker`/`pg_dump`: ordering asserted, artifacts inspected) |
| A failed dump ABORTS the upgrade before the migrator starts, leaving no partial archive | **Verified offline** |
| Dump artifacts: `pg_dump -Fc` archive + `.sha256` + `meta.json` + redacted env + compose inputs + previous ledger + `compose ps` snapshot | **Verified offline** (contents and permissions inspected) |
| Delegation to the F9.7 toolkit (`pg_backup.sh`, `mc_mirror_minio.sh`) when reachable | **Verified offline** against stubs |
| Retention rotation of old pre-upgrade dumps | **Verified offline** |
| Restore of a real pre-upgrade dump into a scratch database, row-for-row | **NOT MEASURED HERE** — run it with [`scripts/backup/restore.sh`](../scripts/backup/restore.sh) and record it in the [backup drill log](RUNBOOK-backup-dr.md) |
| Upgrade wall-clock on a populated database | **NOT MEASURED** — dominated by dump size × disk speed |
| Zero-downtime upgrade | **NOT CLAIMED.** This is a maintenance window, not a rolling release |

⚠️ Anything marked above as *offline* was proven with stubs, not a live cluster.
Prove it on your first real upgrade and correct this file.

---

## 1. The rule that shapes everything: migrations are FORWARD-ONLY

Alembic revisions in this repo are written to be applied, never reverted. There
is no reviewed `downgrade()` discipline, so **`alembic downgrade` is not a
supported operation** and nobody should pretend otherwise in an outage.

Consequences, stated plainly:

* **Policy: restore-or-forward.** Either you go back to a dump taken before the
  migration, or you move forward from wherever the migration left you. There is
  no third door, and this runbook will never offer one.
* The **pre-upgrade dump IS the downgrade**. That is why the installer takes it
  automatically and refuses to migrate when it fails.
* Rolling back **application code** without rolling back the **schema** is only
  safe when the migration was additive (§5.3). Old code on a new schema is
  usually fine; new code on an old schema almost never is.
* Backwards compatibility of the *product* is a release-note obligation, not a
  migration obligation. See [`VERSION-COMPAT.md`](VERSION-COMPAT.md).

---

## 2. Supported upgrade paths

| # | Path | From → To | Driver | Supported |
|---|---|---|---|---|
| 1 | **Bundle re-run** (primary) | any earlier bundle → newer bundle | `./install.sh` on the same host | ✅ recommended |
| 2 | **Image swap** | retagged images in a private registry | edit `.env` image vars → `bundle.sh up` | ✅ for stateless tiers only (§7) |
| 3 | **Manual window** | any → any, no installer | the procedure in §5 | ✅ when the installer cannot be used |
| 4 | **Estate hosts** (Ansible-managed) | as configured by Ansible | Ansible + `infra/scripts/deploy*.sh` | ➡️ different track — **do not** point `install.sh` at them |
| 5 | **Dev stack** | `run_local.sh` / compose profiles | developer workflow | ➡️ not governed here |

Notes on the edges:

* **Skipping intermediates is fine for the schema.** Alembic links revisions by
  ID, not by numeral: `upgrade head` applies every pending revision in chain
  order, so `040 → 045` works in one shot. What must NOT be skipped is the
  *reading* of the release notes between the two versions — a migration can be
  mechanically safe and still change behaviour your integrations depend on.
* **Downgrade of a bundle is not supported.** Re-running an older `install.sh`
  over a newer schema leaves new columns and tables in place; the old code will
  mostly ignore them, but nothing guarantees it. Restore the dump instead (§6).
* **Major-version jumps** deserve a staging rehearsal even when the chain says
  they will work. Budget a full dump/restore dry run beforehand.

Unsupported and refused by design: installing over a host that is under
configuration management (the installer's scope guard says so in its header),
and running two installers concurrently against one data directory.

---

## 3. Compatibility before you start

Read [`docs/VERSION-COMPAT.md`](VERSION-COMPAT.md) first. Short version:

* backend, frontend, worker and beat images all ship **in the same bundle** —
  mixed-version app tiers are a support burden, not a feature;
* the **migration head** must match what the backend expects;
* the **Keycloak realm** (`iacgenie`, client `iacgenie-app`) is stable across
  ordinary releases; changes to it are called out explicitly per release.

Record the four values before touching anything — they are the "from" side of
every incident report you will ever write:

```bash
./bundle.sh info                                   # bundle version + commit + image list
grep -E '^(IACGENIE_BACKEND_IMAGE|IACGENIE_FRONTEND_IMAGE)=' .env || true
docker compose -f compose/*.yml exec -T postgres \
  psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc 'SELECT version_num FROM alembic_version;'
```

---

## 4. The automatic pre-upgrade dump (F9.6)

### 4.1 What the installer does

When `install.sh` finds evidence of an existing install (an env file, containers
of the compose project, or the `iacgenie_workspaces` volume), step 6 becomes a
**safe schema transition** with a fixed order:

```
quiesce app tier  →  dump  →  migrate  →  (later, step 8) up
```

Nothing is migrated before a dump exists. If the dump fails, the installer
stops with a non-zero exit and the migrator is never started.

Artifacts land in a timestamped directory (UTC, sortable, newest last):

```
<data-dir>/backups/pre-upgrade/20260131_024500/
├── meta.json                       provenance: bundle_from → bundle_to, alembic head
│                                   BEFORE, database, archive name/size/sha256, host
├── pgdump_iacgenie_<stamp>.dump    pg_dump -Fc custom format (compressed, selective)
├── pgdump_iacgenie_<stamp>.dump.sha256
└── config/
    ├── env.redacted                .env with secret-bearing keys masked
    ├── compose/*.yml               the compose inputs actually in effect
    ├── install-state.previous.env  the previous run's resumability ledger
    └── stack-before.txt            compose ps + head/version banner
```

Permissions are `0700` on the directory, `0600` on the files. The dump contains
**every secret the platform stores** — treat it like a keyring: encrypt before
it leaves the host, and remember it when decommissioning the disk.

Default retention keeps the newest **5** dump directories
(`IACGENIE_PRE_UPGRADE_KEEP`); the newest is never rotated away by a run that
just succeeded.

### 4.2 Reuse of the F9.7 backup toolkit

The dump does **not** reinvent backup mechanics. When the F9.7 scripts are
reachable they do the work:

| Reachable via | Effect |
|---|---|
| `IACGENIE_BACKUP_SCRIPT_DIR=/path/to/scripts/backup` | `pg_backup.sh` takes the DB dump (its own compression, checksum, provenance metadata, optional `age`/`gpg` encryption when `AGE_RECIPIENT` is set); `mc_mirror_minio.sh` mirrors `state`/`artifacts` into `minio/` |
| a copy dropped at `<bundle>/backup-scripts/` | same, discovered automatically |
| neither (bare offline bundle) | built-in `pg_dump -Fc` with the **same** archive naming and sidecar shape; object mirror skipped with an explanatory note |

Recommendation for anyone with a source checkout or a spare directory on the
host: ship `scripts/backup/` alongside the bundle and set
`IACGENIE_BACKUP_SCRIPT_DIR`. You inherit encryption-at-rest and the exact
artifact shape the DR runbook already documents.

### 4.3 What is deliberately NOT captured

| Store | Why it is skipped | When you must capture it anyway |
|---|---|---|
| OpenBao (transit KEKs, KV) | An upgrade does not touch keys, and a raft snapshot per upgrade is disproportionate. Transit keys are largely non-exportable by design | Whenever the same window also **rotates secrets**, or before any OpenBao maintenance — use [`infra/scripts/backup_openbao.py`](../infra/scripts/backup_openbao.py) ([DR runbook §5](RUNBOOK-backup-dr.md)) |
| Redis | Cache and broker queues; rebuildable by construction | Never required for a schema upgrade |
| MinIO objects (when the toolkit is absent) | Migrations do not rewrite objects, so object staleness cannot invalidate the downgrade | If the window also touches buckets, or you want a full-system checkpoint |
| Keycloak realm | Identity lives outside the app DB | Before realm changes — `infra/scripts/keycloak-provision.sh` / the `keycloak_realm` Ansible role |

### 4.4 Knobs

| Knob | Default | Meaning |
|---|---|---|
| `--no-pre-upgrade-dump` | off | Skip the dump. Loudly warned: a failed migration then has **no** local downgrade |
| `--pre-upgrade-dump-dir DIR` | `<data-dir>/backups/pre-upgrade` | Where timestamped dumps land |
| `IACGENIE_PRE_UPGRADE_DUMP_DIR` | same | Env equivalent of the flag |
| `IACGENIE_PRE_UPGRADE_KEEP` | `5` | How many dump directories to retain |
| `IACGENIE_PG_DUMP_COMPRESSION` | `6` | `pg_dump --compress` level 1..9 (higher = slower, smaller) |
| `IACGENIE_BACKUP_SCRIPT_DIR` | *(unset)* | Directory holding the F9.7 toolkit (§4.2) |
| `AGE_RECIPIENT` | *(unset)* | Passed through to `pg_backup.sh` → encrypted `.dump.age` |
| `--skip-migrate` | off | Skips the gate — and therefore the dump too (no schema change, nothing to insure) |

### 4.5 Large databases

`pg_dump -Fc` streams and compresses, so the constraint is usually wall-clock,
not disk. Rough planning: a dump costs roughly the time it takes to read the
database once. If that exceeds your window:

* raise `IACGENIE_PG_DUMP_COMPRESSION` downward (e.g. `1`) to trade space for time;
* ship the F9.7 toolkit and use **pgBackRest** physical incrementals for the
  periodic baseline ([`scripts/backup/pgbackrest.conf.example`](../scripts/backup/pgbackrest.conf.example))
  — an *enterprise* option, not the default path;
* rehearse the restore on a scratch box first, so the real window is arithmetic
  rather than archaeology.

---

## 5. Performing an upgrade

### 5.1 Bundle path (the normal one)

```bash
cd /srv/iacgenie-bundle            # the NEW bundle, unpacked
./bundle.sh verify                 # checksums + ed25519 + signer fingerprint
./install.sh --preflight-only      # look first: docker, ports, RAM, disk
./install.sh --dry-run             # print the whole plan, mutate nothing
./install.sh                       # do it (asks before changing anything)
```

`install.sh` is idempotent and resumable: it preserves existing secrets, keeps
the existing `.env`, recreates the bootstrap admin only while `users` is empty,
and re-runs the migrator gate safely (alembic no-ops when current). Re-running
it **is** the upgrade — there is deliberately no separate `bundle.sh upgrade`
verb, because `bundle.sh` is a bundle-local runtime driver with no host state,
while an upgrade needs host state, a dump and a migration gate.

What happens underneath, in order:

1. verify → preflight → configure (no secret rotation) → load images
2. data layer up (`postgres redis minio openbao`), OpenBao initialised/unsealed
3. **step 6**: quiesce `iacgenie-backend`, `iacgenie-frontend`,
   `iacgenie-celery-worker`, `iacgenie-celery-beat` → pre-upgrade dump →
   one-off `iacgenie-migrator` runs `alembic upgrade head` and **gates** the
   backend (`condition: service_completed_successfully`)
4. bootstrap admin (only if `users` is empty) → full `compose up -d` → smoke
5. handoff: license status URL + first-run wizard pointer

Services you started by hand outside that list stay stopped; bring them back
yourself after the smoke test passes.

### 5.2 The ordering, and why each arrow matters

```
stop app tier ──▶ dump ──▶ migrate ──▶ up
     │              │          │         │
     │              │          │         └── new code meets new schema
     │              │          └──────────── schema-only change, no writers
     │              └─────────────────────── point-in-time, consistent snapshot
     └────────────────────────────────────── no in-flight writes to lose
```

* **Stop first.** A dump taken while Celery workers are mid-job captures a
  schema-consistent but semantically interleaved state; a migration taken while
  the API serves traffic produces 500s and, worse, half-applied reads.
* **Dump second.** The dump must be of the *old* schema — that is the entire
  value of it as a downgrade.
* **Migrate third,** with the app tier still down, so nothing observes the
  transition.
* **Up last,** after the migrator exits 0.

### 5.3 Manual window (no installer, or an estate host)

Same order, spelled out. Adjust the compose file and project name to your host.

```bash
export COMPOSE_FILE=/path/to/docker-compose-unified.yml   # or the bundle's compose/
PROJECT=iacgenie

# 1. ANNOUNCE. Users are about to see a maintenance page.

# 2. Stop the app tier (writers first, then the UI).
docker compose -f "$COMPOSE_FILE" -p "$PROJECT" stop \
  iacgenie-celery-beat iacgenie-celery-worker iacgenie-backend iacgenie-frontend

# 3. Dump — prefer the F9.7 toolkit (checksums + provenance metadata included).
mkdir -p /srv/dr/pre-upgrade
scripts/backup/pg_backup.sh --outdir /srv/dr/pre-upgrade
#    Without the toolkit, the equivalent minimum is:
#      docker exec -T iacgenie_postgres pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" \
#        --format=custom --compress=6 \
#        > "/srv/dr/pre-upgrade/pgdump_$(date -u +%Y%m%d_%H%M%S).dump"
(cd /srv/dr/pre-upgrade && sha256sum -c *.sha256 2>/dev/null || true)

# 4. Snapshot config (cheap, and it is what you will wish you had).
cp -a .env "/srv/dr/pre-upgrade/env.$(date -u +%Y%m%d_%H%M%S).bak"
chmod 600 "/srv/dr/pre-upgrade"/env.*.bak

# 5. Migrate — as a role that can see the tables (RLS caveat below). A bundle
#    install gets a one-off `iacgenie-migrator` service from the installer's
#    compose fragment; on an estate host run the identical command directly.
docker compose -f "$COMPOSE_FILE" -p "$PROJECT" run --rm \
  --entrypoint sh iacgenie-backend -c 'cd /app && python -m alembic upgrade head'

# 6. Bring the stack back and prove it.
docker compose -f "$COMPOSE_FILE" -p "$PROJECT" up -d
./bundle.sh smoke            # bundle installs
curl -fsS "http://127.0.0.1:${IACGENIE_BACKEND_PORT:-3003}/api/health"

# 7. RECORD: bundle version, alembic head before/after, dump path, outcome.
```

**RLS caveat (post-F8.2).** Revision `043_rls_policies.py` enables
`FORCE ROW LEVEL SECURITY`, which applies to the table owner too. From that
revision onward, migrations must run as a `BYPASSRLS` role (recommended:
`ALTER ROLE iacgenie_migrator BYPASSRLS`), as the bootstrap superuser, or inside
a `SET session_replication_role = replica` window. The revision probes the role
and logs a warning rather than aborting — read that warning.

---

## 6. Restoring from the pre-upgrade dump (the downgrade)

This is the *only* sanctioned way back. Do it calmly; the artifacts exist
precisely so that this is a procedure and not an improvisation.

```bash
# Point these at YOUR install; the defaults are what install.sh uses.
PRE_DUMP_DIR="${IACGENIE_PRE_UPGRADE_DUMP_DIR:-/srv/iacgenie/.runtime/data/backups/pre-upgrade}"
STAMP=$(ls -1 "$PRE_DUMP_DIR" | tail -1)        # newest — or the stamp you actually need
DUMP="$PRE_DUMP_DIR/$STAMP"/pgdump_iacgenie_"$STAMP".dump   # .dump.age when encrypted
# (when the F9.7 toolkit took the dump, the archive sits under "$STAMP/db/")

# 0. Verify the archive before trusting it.
(cd "$PRE_DUMP_DIR/$STAMP" && sha256sum -c *.sha256)
cat "$PRE_DUMP_DIR/$STAMP/meta.json"            # head BEFORE, bundle_from, sha256

# 1. Stop the app tier — the database must not have readers or writers.
docker compose -f "$COMPOSE_FILE" -p "$PROJECT" stop \
  iacgenie-celery-beat iacgenie-celery-worker iacgenie-backend iacgenie-frontend

# 2. Restore into a SCRATCH database first. This is the drill that tells you
#    whether the restore works before production depends on it.
scripts/backup/restore.sh --dump "$DUMP" --into iacgenie_restored --create-target

# 3. Decide: restore-or-forward (§1). If the scratch restore verifies and the
#    old release is the one you must run, promote it:
scripts/backup/restore.sh --dump "$DUMP" --into "$POSTGRES_DB" --allow-live --yes

# 4. Pin the OLD images (a restore without a code rollback is not a rollback).
#    Edit .env image tags back to the previous release, then:
docker compose -f "$COMPOSE_FILE" -p "$PROJECT" up -d

# 5. Prove it: alembic head matches meta.json's alembic_head_before, health OK.
docker compose -f "$COMPOSE_FILE" -p "$PROJECT" exec -T postgres \
  psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc 'SELECT version_num FROM alembic_version;'
curl -fsS "http://127.0.0.1:${IACGENIE_BACKEND_PORT:-3003}/api/health"

# 6. Clean up the scratch database, then WRITE DOWN WHAT HAPPENED.
```

Rules that are not negotiable:

* **Verify the checksum before restoring.** A truncated archive restored
  confidently is worse than no archive.
* **Pin the old code with the old schema.** Restoring the dump while running new
  images reintroduces the mismatch you were escaping.
* **Objects and secrets travel with the database** if the window touched them:
  mirror MinIO back and, if secrets changed, restore OpenBao
  ([`restore.sh`](../scripts/backup/restore.sh) orchestrates all three in the
  only order that boots cleanly).
* **Expect to lose the writes made after the dump.** That is inherent to
  restore-based downgrade, not a defect. Quantify it from the audit log and
  decide with the business, not in the terminal.

---

## 7. Blue/green notes for the stateless tiers

The stateless tiers — `iacgenie-backend`, `iacgenie-frontend`,
`iacgenie-celery-worker`, `iacgenie-celery-beat` (and the
`iacgenie-tofu-runner` sidecar) — hold no durable state of their own. That makes
them the only part of the platform that can be moved blue/green, and equally the
part that must move **together**.

* **One bundle, one version.** All stateless images come from the same
  `manifest.json`. Running yesterday's frontend against today's backend is
  supported only when the release notes say the API is backward compatible.
* **Green-first is possible for the UI.** Start the new frontend on alternate
  host ports, verify, then flip the proxy/listener. The backend cannot be
  greened this way once the schema has moved, because both versions would share
  one database — that is the stateful boundary.
* **Workers drain, they do not fork.** Stop the beat before the worker so no new
  jobs are dispatched, then let in-flight jobs finish (or accept their loss and
  re-drive them). A worker on the old schema processing a queue written for the
  new one produces silent data defects — the worst class of upgrade bug.
* **Long-running plans.** `iacgenie-tofu-runner` executes multi-minute OpenTofu
  runs. Drain it explicitly before quiescing; killing a plan mid-apply leaves
  remote resources and local state disagreeing.
* **Rolling back code is cheap, rolling back schema is not.** Prefer reverting
  the *image tags* (§9) over reverting the database, whenever the migration was
  additive and the old code tolerates the new schema.
* **Instance binding survives.** The license instance id lives on the named
  volume `iacgenie_license_state`; recreating containers does not rebind a
  grant. Never mount that directory at a tmpfs during an upgrade
  ([LICENSING.md](../platform/docs/LICENSING.md)).

True blue/green across two databases (two stacks, one VIP, switched atomically)
is a Phase-5 conversation, not something this runbook pretends to support.

---

## 8. Registry mirroring

Air-gapped or firewalled estates should not pull from the internet at upgrade
time. Push the bundle's images into your own registry once, then point the stack
at it.

```bash
# Builder / jump host with internet:
./bundle.sh load --registry registry.internal/iacgenie     # load, retag, push

# Target host (air-gapped): the tarballs are already in the bundle, so loading
# is local; add --registry only if THAT host can also reach the mirror.
./bundle.sh verify                 # checksums + signature, before anything loads
./bundle.sh load                   # docker load every archived image

# …or retag/push manually from a host that can reach both sides:
docker tag iacgenie-backend:X.Y.Z registry.internal/iacgenie/iacgenie-backend:X.Y.Z
docker push registry.internal/iacgenie/iacgenie-backend:X.Y.Z
```

Point the stack at the mirror by editing `.env` — the compose files are fully
parametrised (`${IACGENIE_BACKEND_IMAGE}`, `${IACGENIE_FRONTEND_IMAGE}`,
`${FLOCI_IMAGE}`, …), and `bundle.sh up` always runs with `--pull never`, so a
wrong tag fails loudly instead of silently fetching from the internet:

```bash
IACGENIE_BACKEND_IMAGE=registry.internal/iacgenie/iacgenie-backend:2.1.0
IACGENIE_FRONTEND_IMAGE=registry.internal/iacgenie/iacgenie-frontend:2.1.0
```

Discipline that keeps this honest:

* **Tag single-source is `manifest.json`.** Do not hand-edit image tags in the
  compose files; the bundle manifest and the Helm chart (F9.3) both derive from it.
* **Immutable tags.** Publish release tags, never `:latest` for production —
  `:latest` makes "which code was I running Tuesday?" unanswerable.
* **Verify the fingerprint,** not just the tarballs: `./bundle.sh verify` prints
  the signer fingerprint that is published on the release page.
* **Mirror the SBOMs** (`sbom/*.spdx.json`) alongside the images; they are the
  artefact your security review consumes.

---

## 9. `infra/scripts/rollback.sh` — what it does and does not undo

[`infra/scripts/rollback.sh`](../infra/scripts/rollback.sh) belongs to the
**estate** track (unified compose, SSH-era hosts), not to the bundle. It stops a
service, removes its container and re-deploys it from the compose file, with a
lock file and a journalled log.

| It DOES | It does NOT |
|---|---|
| recycle/redeploy one or all services from the compose definition | revert a database migration |
| give you a repeatable "restart everything in dependency order" motion | select an arbitrary historical image (it redeploys what compose currently points at) |
| journal to `/var/log/iacgenie/rollback-*.log` | take or verify a backup |

So: use it to unwind a **code/container** problem on an estate host. For a
**schema** problem, the answer is §6 (restore the dump), full stop. Mixing the
two — redeploying old containers over a schema that has already moved — is the
classic way to turn a bad afternoon into a bad week.

---

## 10. Verifying the upgrade

Minimum bar before declaring success:

```bash
# DATA_DIR / IACGENIE_PRE_UPGRADE_DUMP_DIR: wherever this install keeps them
./bundle.sh smoke                                             # backend + frontend probes
curl -fsS "http://127.0.0.1:${IACGENIE_BACKEND_PORT:-3003}/api/health"
docker compose -f compose/*.yml exec -T postgres \
  psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc 'SELECT version_num FROM alembic_version;'
./bundle.sh info                                              # version/commit now live
cat "$DATA_DIR/install-state.env"                            # ledger: version, dump dir
cat "$IACGENIE_PRE_UPGRADE_DUMP_DIR"/*/meta.json              # head BEFORE the last upgrade
```

Then, in the product: sign in, open one project, run one generation, and check
one drift/monitoring screen. A green health endpoint proves the process booted;
it does not prove the tenancy middleware, the worker queue and the UI agree.

Finally, **write the record down** (append to the table below). An undocumented
upgrade is an incident waiting to be reconstructed from logs.

| Date | From → To (bundle) | Alembic head before → after | Dump path | Outcome | Notes |
|---|---|---|---|---|---|
| _(none yet)_ | — | — | — | — | awaiting the first recorded upgrade |

---

## 11. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `ERROR: pg_dump failed (rc=N) — refusing to migrate without a pre-upgrade dump` | postgres unreachable, wrong `POSTGRES_DB`/`POSTGRES_USER`, or the container is not running | `docker compose ps`; fix connectivity; re-run. Do **not** paper over it with `--no-pre-upgrade-dump` |
| Installer says FRESH install on a host that clearly has data | env file moved, or a different compose project name | point `--env-file`/`--data-dir` at the real install, or dump manually (§5.3) before proceeding |
| Migrator exits non-zero | a revision failed midway | Do **not** re-run blindly. Read `docker compose logs iacgenie-migrator`; the schema may be half-applied → §6 restore, or repair forward with the release engineer |
| Warning about `BYPASSRLS` during migration | migration role lacks privileges after `043` | `ALTER ROLE <migrator> BYPASSRLS`, then re-run the gate |
| Workers stuck after the upgrade | beat restarted before the worker drained, or a queue written by the new schema | restart beat → worker in that order; inspect the queue depth |
| UI 500s but health is green | frontend talking to a backend it was not built for | check both images come from the same bundle (§7) |
| `compose up` fails with "host not found in upstream" | backend container not yet on the shared network | `docker compose up -d iacgenie-backend` first, then the rest |
| Disk filled by dumps | retention too generous for the data dir | lower `IACGENIE_PRE_UPGRADE_KEEP`, or point `--pre-upgrade-dump-dir` at larger storage |

Escalation: a failed migration with no usable dump is a **leadership-visible**
event. Collect `meta.json`, the migrator logs and the alembic head before
calling anyone — those three answers determine whether the fix is minutes or days.
