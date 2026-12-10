# `scripts/backup/` — Backup & Disaster-Recovery Tooling (F9.7)

Operational tooling for protecting an IaCGenie installation: the PostgreSQL
database, the MinIO object store, and the OpenBao secret store. It exists so a
customer running the self-hosted bundle (F9.2) has a *supported* path to take a
backup and — far harder — to get their data back.

> **Read [`docs/RUNBOOK-backup-dr.md`](../../docs/RUNBOOK-backup-dr.md) first.**
> This README explains the *knobs*; the runbook defines the *contract*: RPO/RZO
> targets, cadence, the quarterly drill checklist, and what "verified" means.

---

## What lives here

| Path | Purpose |
|---|---|
| `pg_backup.sh` | `pg_dump` custom-format archive + compression + checksum + provenance metadata + rotation |
| `mc_mirror_minio.sh` | mirrors MinIO buckets (`state`, `artifacts`, …) to a durable destination; `--dry-run`, `--check` |
| `restore.sh` | orchestrated restore: DB → MinIO → OpenBao KV, then row-count/object verification |
| `pgbackrest.conf.example` | **OPTIONAL, enterprise** pgBackRest config (physical incrementals + PITR). Not used by default |
| `systemd/` | **TEMPLATE** service+timer units. Not installed by anything here — see the proposal doc |
| `PROPOSAL-ansible-backup-snippets.md` | proposed Ansible tasks for managed hosts (**proposal only**) |

Deliberately **not** here: anything that talks to a live host, applies config,
or schedules itself. Those are Ansible's job (SSOT). These scripts are meant to
be pointed at a stack by a human or by a scheduler somebody chose on purpose.

Relationship to the pre-existing tooling:

* [`infra/backup-restore.sh`](../../infra/backup-restore.sh) — the legacy
  all-services script (SSH-driven, GPG+rclone to Google Drive). Still valid for
  the estate it serves; this directory supersedes it for **bundle-installed**
  deployments and is the reusable primitive F9.6's pre-upgrade dump calls.
* [`infra/scripts/backup_verification.sh`](../../infra/scripts/backup_verification.sh) —
  integrity checker. `pg_backup.sh` writes `<archive>.sha256` sidecars shaped so
  that checker can consume them (run it from inside the backup directory: the
  sidecar records basenames, not absolute paths).
* [`infra/scripts/backup_openbao.py`](../../infra/scripts/backup_openbao.py) —
  Raft snapshot backup/restore for OpenBao. `restore.sh` consumes its output
  (`--openbao-snapshot`) rather than reimplementing it.

---

## Quick start (dev stack)

```bash
export COMPOSE_FILE=infra/docker-compose/docker-compose.base.yml

# 1. See exactly what would happen — touches nothing.
scripts/backup/pg_backup.sh --dry-run

# 2. Take a real dump into a scratch directory.
BACKUP_DIR=/tmp/iacgenie-dr scripts/backup/pg_backup.sh

# 3. Prove it is intact, then put it somewhere else.
(cd /tmp/iacgenie-dr && sha256sum -c *.sha256)

# 4. Mirror the object store (dry run first — see the compatibility note below).
scripts/backup/mc_mirror_minio.sh --check
scripts/backup/mc_mirror_minio.sh --dry-run --dest /tmp/iacgenie-dr/minio

# 5. Drill: restore into a THROWAWAY database and compare row counts.
scripts/backup/restore.sh \
  --dump /tmp/iacgenie-dr/pgdump_iacgenie_<stamp>.dump \
  --into iacgenie_dr --create-target
```

Step 5 refuses to touch the live database. That refusal is the feature.

---

## How the pieces find your stack

Every script resolves its target the same way — **container first, native
second** — because on the compose stack `pg_dump`/`mc` live *inside* the images
and reaching them needs no host/client version pairing:

| Variable | Default | Meaning |
|---|---|---|
| `BACKUP_MODE` | `auto` | `auto` \| `container` \| `native` |
| `POSTGRES_CONTAINER` | `iacgenie_postgres` | container running PostgreSQL |
| `POSTGRES_DB` / `POSTGRES_USER` | `iacgenie` / `iacgenie_user` | database + role |
| `POSTGRES_HOST` / `POSTGRES_PORT` | `127.0.0.1` / `5432` | used in `native` mode |
| `MC_CLIENT_CONTAINER` | `iacgenie_minio_client` | container owning a configured `mc` alias |
| `MC_ALIAS` | `iacgenie` | source alias for mirroring |
| `MC_ENDPOINT` | `http://127.0.0.1:9000` | only used when `native` mode must create the alias |
| `BACKUP_DIR` / `IACGENIE_BACKUP_DIR` | `/var/backups/iacgenie/postgres` | dump destination |
| `MC_MIRROR_DEST` | *(unset)* | mirror destination — **required**, never guessed |

Credentials: `PGPASSWORD` (native mode) or `MINIO_ROOT_USER`/`MINIO_ROOT_PASSWORD`
(for a `native` `mc` alias). They travel by environment or file, **never argv**
(argv is world-readable via `ps`), and no script echoes them.

---

## Retention, compression, provenance

`pg_backup.sh` defaults: `-Fc` custom format at compression level `6`, keep the
newest **14** dumps, prune anything older than **30** days, `0600` on every
artefact. Overrides: `--compression`, `--retain-count`, `--retain-days`
(`0` disables age pruning), `--no-prune`.

Each dump is accompanied by:

* `<archive>.sha256` — integrity sidecar (`<hash>␣␣<basename>`);
* `<archive>.meta.json` — timestamp, hostname, method, database, server version,
  **`alembic_heads`** and byte size. The schema head matters during recovery:
  it tells you which migration level the archive expects, which is exactly the
  question F9.6's upgrade runbook asks before migrating.

Writes go to `<archive>.part` and are renamed only on success, so a crashed run
cannot leave a convincing-looking truncated archive behind.

---

## Encryption at rest

The dump contains **everything the platform stores**: hashed passwords, cloud
credentials, Git tokens, OpenTofu state references. Treat it like a keystore.

```bash
# age (recommended: simple, auditable, no keyring)
AGE_RECIPIENT=age1... scripts/backup/pg_backup.sh          # -> .dump.age
BACKUP_REQUIRE_ENCRYPTION=true scripts/backup/pg_backup.sh # refuse plaintext outright

# GPG (matches the legacy backup-to-gdrive.sh flow)
scripts/backup/pg_backup.sh --gpg-recipient 0xABCD1234     # -> .dump.gpg
```

Behaviour worth knowing:

* the checksum covers the **encrypted** artefact (what actually travels);
* if encryption is requested but the tool is missing, the script **fails and
  deletes the plaintext dump** — it will not silently leave secrets lying about;
* decryption needs the key: `restore.sh --dump x.dump.age --identity <file>`.

Transport is a separate problem and is **not solved here**: pushing copies off
box is `rclone`/`rsync`/`s3` territory (see `infra/backup-restore.sh` for the
established pattern). Whatever you use, authenticate it and encrypt in flight.

---

## MinIO: verify before you believe

The stack runs **`pgsty/silo`**, a MinIO-API-compatible *fork* chosen after
`minio/minio` disappeared from Docker Hub (see the note above the `minio`
service in `infra/docker-compose/docker-compose.base.yml`). The fork guarantees
the **server** speaks the S3 API. It does **not** guarantee the bundled **`mc`
client** behaves like upstream `mc` — flags and exit codes can drift.

So measure it instead of assuming:

```bash
scripts/backup/mc_mirror_minio.sh --check
```

prints the `mc` build, proves the alias authenticates, lists buckets, reports
versioning per bucket, and states whether *this* build accepts
`mirror --dry-run`. Paste the output into the drill log
(runbook §Drill log) and repeat after every image bump.

When `--dry-run` is unavailable the script degrades to a **report-only** pass
rather than pretending to be safe.

Notes that bite people:

* `state` is provisioned **versioned** (F2.1/F2.3). `mc mirror` copies current
  versions; recovering a deleted object is `mc mirror --rewind "<24h>"`, which
  this script forwards via `--rewind`.
* `--remove` propagates deletions to the destination. It demands `--yes` (or a
  typed `YES`) and refuses destinations that point back at the source alias.
* Restores land in **scratch** buckets (`<bucket>--dr-<stamp>`); promoting them
  is a deliberate human act.

---

## Scheduling

`systemd/` holds six **template** units: nightly DB dump (02:30), hourly object
mirror (:30), weekly verification (Sun 05:00) — each with `Persistent=true` so a
reboot cannot silently eat a cycle. Installing them is a deployment decision:
[`PROPOSAL-ansible-backup-snippets.md`](PROPOSAL-ansible-backup-snippets.md)
spells out the tasks, and **nothing here applies them**.

Plain cron works equally well and is the lowest-dependency option:

```cron
30 2 * * *  . /etc/iacgenie/backup.env && /usr/local/sbin/iacgenie-pg-backup.sh >> /var/log/iacgenie-backup.log 2>&1
30 * * * *  . /etc/iacgenie/backup.env && /usr/local/sbin/iacgenie-mc-mirror-minio.sh >> /var/log/iacgenie-backup.log 2>&1
```

**Celery beat is the wrong home for this.** `celery_worker.py:1889` merges
`beat_schedule` (drift sweeps et al.), so adding a periodic backup task is
technically trivial — and technically wrong: backups would die whenever the app
tier dies, share a fate with the very database they protect, and inherit
broker/queue delivery semantics. Durability has to come from something that
survives the application. **Recommendation: host scheduler (cron/systemd).**

---

## Verifying a change to these scripts

They are offline-testable — no database required:

```bash
bash -n scripts/backup/*.sh                 # syntax
shellcheck scripts/backup/*.sh              # lint (must stay clean)
scripts/backup/pg_backup.sh --dry-run       # plan without side effects
```

Real confidence comes from the drill in the runbook: dump → checksum → restore
into a scratch database → row-count equality. A backup that has never been
restored is a hypothesis, not a control.
