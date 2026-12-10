# Runbook — Backup & Disaster Recovery (EVOLUTION-PLAN §F9.7)

Audience: whoever operates an IaCGenie installation — internal or customer.
Companion code: `scripts/backup/{pg_backup.sh,mc_mirror_minio.sh,restore.sh}`,
unit templates `scripts/backup/systemd/`, knobs
[`scripts/backup/README.md`](../scripts/backup/README.md).

Related, and worth reading first if you inherited the estate rather than built
it: [`infra/docs/BACKUP.md`](../infra/docs/BACKUP.md) (legacy all-services
procedure), [`infra/backup-restore.sh`](../infra/backup-restore.sh),
[`infra/scripts/backup_verification.sh`](../infra/scripts/backup_verification.sh),
[`docs/RUNBOOK-state-encryption.md`](RUNBOOK-state-encryption.md) (why losing
OpenBao loses your state).

---

## 0. Provenance — what is proven and what is promised

This runbook is unusually explicit about epistemics, because a DR document that
lies is worse than none.

| Claim | Status |
|---|---|
| Scripts parse, lint clean, and behave correctly under stubbed `pg_dump`/`psql`/`mc`/`bao`/`age` | **Verified offline** (`bash -n`, `shellcheck`, stub harness): dump→checksum→rotate, encrypted round-trip, mismatch detection, destructive guards |
| Rotation keeps N archives and removes sidecars together, including `.age`/`.gpg` twins | **Verified offline** |
| `restore.sh` refuses live/non-empty targets, verifies checksums, compares row counts | **Verified offline** (against stubs) |
| Real dump durations, compression ratios, restore timings on a populated DB | **NOT MEASURED** — fill in §7 after the first drill |
| `mc` shipped by `pgsty/silo` accepts `mirror --dry-run`/`--rewind` | **NOT CONFIRMED** — measure with `mc_mirror_minio.sh --check` (§6) |
| RPO/RZO attainment | **Targets only** until two consecutive drills succeed (§3) |

Anything marked ⚠️ below is an assumption carried forward, not a fact. Prove it
during the first drill and correct this file. A corrected runbook is worth more
than a confident one.

---

## 1. What we protect

Three stores must come back **together**; the app joins all three at boot, so a
partial recovery produces a backend that starts happily and fails on first
request.

| Store | Contents | Tool | Loses you… |
|---|---|---|---|
| PostgreSQL | users, orgs, projects, pipelines, approvals, audit logs, drift state | `pg_backup.sh` (`pg_dump -Fc`) | the platform's brain |
| MinIO `state` | OpenTofu **remote state** (F2.1, versioned per F2.3) | `mc_mirror_minio.sh` | ground truth of every managed environment |
| MinIO `artifacts` | generated IaC, plans, reports | `mc_mirror_minio.sh` | billable output; expensive to regenerate |
| OpenBao | KV secrets **+ transit KEKs** protecting state | raft snapshot / KV replay | **everything encrypted with it, permanently** |

The OpenBao row deserves emphasis: losing the KEKs does not merely inconvenience
decryption — it makes existing ciphertext **unreadable forever**. That asymmetry
is why OpenBao gets its own cadence and its own drill step (§5, §8).

Not covered here (deliberately): Redis (cache/queue — rebuildable), Keycloak
(realm export via `infra/scripts/keycloak-provision.sh`), Gitea (repos live in
git), nginx/TLS config (Ansible + certbot own it).

---

## 2. Cadence

| Job | Schedule | Unit template | Notes |
|---|---|---|---|
| DB dump | nightly 02:30 | `iacgenie-pg-backup.timer` | `Persistent=true`: a reboot must not eat a night |
| Object mirror | hourly at :30 | `iacgenie-minio-mirror.timer` | state changes constantly; lag = unreproducible state |
| Integrity verify | Sun 05:00 | `iacgenie-backup-verify.timer` | checksums + `mc --check`; does **not** restore |
| OpenBao snapshot | nightly | existing `infra/scripts/backup_openbao.py` | unchanged by F9.7 |
| **Restore drill** | **quarterly** | manual, §8 | the only control that proves the others |

Retention defaults: 14 dumps, 30 days (`--retain-count`, `--retain-days`).
Engineering continuity, not contractual retention — get legal sign-off before
promising a customer a retention period.

### Scheduler choice: host, not app

Use **host cron or systemd timers**. The tempting alternative is a Celery beat
entry — `platform/backend/celery_worker.py:1889` merges `beat_schedule`, so a
periodic backup task is five lines of Python. Do not.

* Beat runs **inside the app tier**: the backup mechanism dies exactly when the
  thing it protects does. That is not durability, it is correlation.
* Broker delivery semantics add failure modes (queued-but-unexecuted tasks
  vanish with the queue) for no benefit.
* A host scheduler survives application outages, misconfiguration, and a
  half-applied migration — the moments you most need the dump.

Installing schedulers on managed hosts is an Ansible decision: see
[`scripts/backup/PROPOSAL-ansible-backup-snippets.md`](../scripts/backup/PROPOSAL-ansible-backup-snippets.md)
(**proposal, not applied**).

---

## 3. RPO / RZO targets

⚠️ **These are targets, not achievements.** They become commitments only after
two consecutive successful drills (§8) record achieved figures in §7.

| Class | RPO (max data loss) | RZO (max time to recover) | Basis |
|---|---|---|---|
| PostgreSQL | ≤ 24 h (nightly dump) | ≤ 4 h | dump age bounds loss; restore speed unmeasured |
| MinIO `state` | ≤ 1 h (hourly mirror) | ≤ 2 h | state is irreplaceable; tighter cadence justified |
| MinIO `artifacts` | ≤ 1 h | ≤ 4 h | regenerable in principle, painful in practice |
| OpenBao KV | ≤ 24 h | ≤ 2 h | snapshot + replay |
| OpenBao **KEKs** | ≤ 24 h | ≤ 2 h, **hard** | no workaround exists if lost |

Buying a smaller RPO costs money and attention, in this order:

1. **WAL archiving + pgBackRest** → PITR (seconds) instead of nightly. Template:
   [`scripts/backup/pgbackrest.conf.example`](../scripts/backup/pgbackrest.conf.example).
   Costs a cluster restart and a repository to operate.
2. Replicate the mirror destination off-site (currently the weakest link — see
   §4's single-copy warning).
3. More frequent dumps (diminishing returns; the dump window eventually collides
   with peak load).

Say the quiet part in customer conversations: **RPO is bounded by your worst
backing-up dataset, not your best.** A perfect DB backup with a week-old object
mirror has an effective RPO of one week.

---

## 4. Taking and checking a backup

```bash
export COMPOSE_FILE=infra/docker-compose/docker-compose.base.yml

# Plan only — always the first command on an unfamiliar host.
scripts/backup/pg_backup.sh --dry-run

# Real run (age-encrypted; see §5 for why)
AGE_RECIPIENT=age1… BACKUP_REQUIRE_ENCRYPTION=true \
  BACKUP_DIR=/var/backups/iacgenie/postgres scripts/backup/pg_backup.sh

# Prove the copy is readable — from INSIDE the backup dir (sidecars hold
# basenames, so `sha256sum -c` resolves them relative to the CWD).
cd /var/backups/iacgenie/postgres && sha256sum -c *.sha256

# Know WHICH schema the archive came from — decisive before any upgrade (F9.6).
cat pgdump_iacgenie_*.dump.meta.json | jq '.alembic_heads, .created_utc'
```

Expected on success: `STATUS: BACKUP OK`, a `.dump[.age]` plus `.sha256` and
`.meta.json`, all mode `0600`. The archive is written as `.part` and renamed only
on completion, so a killed run leaves no convincing-looking corpse.

Objects:

```bash
scripts/backup/mc_mirror_minio.sh --check                                   # §6 first, really
scripts/backup/mc_mirror_minio.sh --dry-run --dest /var/backups/iacgenie/minio
scripts/backup/mc_mirror_minio.sh --dest /var/backups/iacgenie/minio
```

⚠️ **Single-copy warning.** A backup on the same host as the data is a snapshot,
not a backup. Disk failure, ransomware and "who ran `rm -rf`" all take both.
Replicate off-box (`rclone`, `restic`, replicated bucket) and verify the replica
independently. `infra/backup-restore.sh` shows the established rclone pattern.

Monitoring: the units log to journald. Alert on **absence** of a success line,
not just on non-zero exit — a host that stops trying is the failure mode that
looks healthy.

```bash
journalctl -u iacgenie-pg-backup.service -n 50 --no-pager | tail -5
systemctl list-timers 'iacgenie-*'          # are they still armed?
```

---

## 5. Encryption at rest & secrets in transit

The dump is the most sensitive artefact the platform produces: hashed
passwords, cloud credentials, Git tokens, OpenTofu state pointers. Assume anyone
who reads it owns the installation.

At rest:

```bash
AGE_RECIPIENT=age1… scripts/backup/pg_backup.sh            # -> .dump.age
scripts/backup/pg_backup.sh --gpg-recipient 0xABCD1234    # -> .dump.gpg (legacy flow)
BACKUP_REQUIRE_ENCRYPTION=true scripts/backup/pg_backup.sh # refuse plaintext
```

Guarantees worth relying on:

* checksums cover the **encrypted** artefact (what actually travels);
* requesting encryption without the tool installed **fails and deletes the
  plaintext dump** — no silent demotion to secrets on disk;
* `restore.sh --dump x.dump.age --identity <file>` decrypts to a `0600` temp
  file removed by an exit trap; `pg_restore` never sees a stray copy.

In transit: **not solved by these scripts.** Push copies with an authenticated,
encrypted channel (`rclone crypt`, `rsync -e ssh`, S3 SSE + TLS). Never paste a
dump into ticket systems, chat, or object buckets you do not control. Never put
credentials on a command line — argv is world-readable via `ps`; every script
here takes them from the environment or a file.

Key custody: the age/GPG private key is as critical as the unseal keys. Store it
outside the host being backed up (password manager + escrowed split knowledge).
**Losing it means the backups are unreadable — a backup you cannot decrypt is a
backup you do not have.**

---

## 6. MinIO compatibility (`pgsty/silo`) — measure, don't assume

The stack runs `pgsty/silo`, a MinIO-API-compatible **fork**, adopted because
`minio/minio` vanished from Docker Hub and Quay anonymous pulls began 401-ing
(note above the `minio` service in `infra/docker-compose/docker-compose.base.yml`).
The fork promises the **server** speaks S3. It says nothing about the bundled
**`mc` client**, and `mc mirror` is where our object backups live.

⚠️ Therefore: run the probe and RECORD the output.

```bash
scripts/backup/mc_mirror_minio.sh --check
```

It reports the `mc` build, alias authentication, bucket presence, per-bucket
versioning, and whether this build advertises `mirror --dry-run`. Paste it into
§9's drill log and repeat after **every** image bump — a fork's client can change
under you on `latest`.

Consequences if the probe disappoints:

* no `--dry-run` → the script degrades to a report-only pass instead of
  pretending to simulate;
* no `--rewind` → version-based recovery of deleted objects is unavailable;
  fall back to restoring from the mirror copy;
* `mc` absent entirely → run the mirror from the `iacgenie_minio_client`
  container (`MC_MODE=container`, the default) or the documented `docker run`
  pattern used by `scripts/seed-dev-data.sh`.

`state` is **versioned** (F2.3). `mc mirror` copies current versions; to undo a
deletion, rewind rather than re-upload:

```bash
mc mirror --rewind "24h" iacgenie/state /somewhere/safe   # forward via --rewind
```

---

## 7. Measured performance (fill in during drills)

Empty until earned. Numbers here are what make §3 credible.

| Metric | Value | Date | Stack size |
|---|---|---|---|
| Dump wall-clock | _not measured_ | — | — |
| Dump size (raw / compressed) | _not measured_ | — | — |
| Mirror duration (state / artifacts) | _not measured_ | — | — |
| Restore wall-clock (DB) | _not measured_ | — | — |
| Row-count equality achieved | _not exercised on live stack_ | — | — |

Measure with `/usr/bin/time -v` around each command, or read the durations the
scripts already print.

---

## 8. Quarterly restore drill — the control that matters

An untested backup is a hypothesis. This drill is **calendar-real**: it has an
owner, four dates a year, and evidence requirements. Aspirational DR programmes
die because nobody books the meeting; book it.

**Scheduling discipline**

* Book all four occurrences at once, a quarter apart, with a reminder 7 days
  ahead: Q1 late-January, Q2 late-April, Q3 late-July, Q4 late-October.
  (Avoid month-end close and major release weeks.)
* Named owner + named deputy per quarter. If the owner is on holiday the drill
  moves, it does not evaporate.
* A drill that slips more than 30 days escalates to the platform lead; two
  slipped quarters is a finding, not a nuisance.

**Pass criteria — all four must hold**

1. Archive restores into a **throwaway** database and reaches **row-count
   equality** with the source.
2. Object mirror restores into **scratch buckets** with matching object counts.
3. OpenBao material is retrievable: unseal → read a KV value → **decrypt a
   state object** (ties into `RUNBOOK-state-encryption.md` §5).
4. Elapsed time is recorded and is within the RZO target of §3.

**Procedure**

```bash
# 0. Announce it. A drill on a shared stack disturbs people.
# 1. Fresh backup, verified.
scripts/backup/pg_backup.sh --dry-run && scripts/backup/pg_backup.sh
cd "$BACKUP_DIR" && sha256sum -c *.sha256

# 2. QUIESCE WRITERS (restore.sh prints this; do it yourself — the script will
#    not stop containers on your behalf).
docker compose -f "$COMPOSE_FILE" stop iacgenie-backend iacgenie-celery-worker

# 3. Restore into a SCRATCH database. Note the refusal if you forget --into:
#    that guard is the reason drills are safe.
scripts/backup/restore.sh \
  --dump "$BACKUP_DIR/pgdump_iacgenie_<STAMP>.dump" \
  --into iacgenie_dr --create-target

# 4. Equality is checked for you; re-read the summary.
#    Expect: "ROW-COUNT EQUALITY: every table matches"

# 5. Objects into scratch buckets (never promoted automatically).
scripts/backup/mc_mirror_minio.sh --dry-run --dest /tmp/dr-minio
scripts/backup/restore.sh --minio-src iacgenie --minio-into-prefix drill
mc ls --recursive "iacgenie/state--drill-<STAMP>" | wc -l   # compare to source

# 6. OpenBao: unseal, read a secret, decrypt a state object.
bao status
# paths are RELATIVE to the mount (see the export recipe below)
bao kv get -mount=iacgenie/kv "secrets/<KEY>"

# 7. Clean up. Scratch databases and buckets are litter, not assets.
docker compose -f "$COMPOSE_FILE" exec -T postgres \
  dropdb -U "$POSTGRES_USER" iacgenie_dr
for b in state artifacts; do
  mc rb --force "iacgenie/${b}--drill-<STAMP>"
done

# 8. START THE APP BACK UP and confirm health.
docker compose -f "$COMPOSE_FILE" up -d iacgenie-backend iacgenie-celery-worker
# Public, unauthenticated endpoint; host port defaults to 3003 -> container 8010.
curl -fsS "http://127.0.0.1:${IACGENIE_BACKEND_PORT:-3003}/api/health" \
  || echo "HEALTH CHECK FAILED — investigate before signing the drill off"

# 9. Write the log entry BELOW. Undocumented drills did not happen.
```

**OpenBao KV export recipe** (producer for `restore.sh --openbao-kv-export`).
Paths come out relative to the mount; `restore.sh` also tolerates absolute ones
and strips the duplicate prefix rather than creating `iacgenie/kv/iacgenie/kv/…`:

```bash
MOUNT=iacgenie/kv
OUT=/tmp/iacgenie-kv.ndjson
: > "$OUT"

emit() {   # one leaf path -> one NDJSON line
  jq -c --arg p "$1" '{path:$p, data:(.data.data // {})}' \
    < <(bao kv get -mount="$MOUNT" "$1" 2>/dev/null) >> "$OUT"
}

# Two levels: prefixes directly under the mount, then the keys beneath them.
for p in $(bao list -mount="$MOUNT" "" 2>/dev/null); do
  case "$p" in
    */) for q in $(bao list -mount="$MOUNT" "$p" 2>/dev/null); do
          case "$q" in */) : ;; *) emit "${q%/}" ;; esac   # trailing "/" = subtree
        done ;;
    *)   emit "${p%/}" ;;
  esac
done

wc -l < "$OUT"    # sanity check: should approximate your real key count
```

Limitations, stated plainly: this walks **two levels** — deepen the loop if your
mount nests further, or use the raft snapshot instead. It captures **values**,
not version history, leases or TTLs. Structured values serialise to JSON strings
on the way back in, so review anything non-scalar after a replay.

Logical replay is a **fallback**, not the preferred path: it reproduces values
but not version history, leases or TTLs, and structured values come back as
strings. For a genuine recovery prefer the raft snapshot
(`infra/scripts/backup_openbao.py`, consumed via `restore.sh --openbao-snapshot`)
— it is byte-exact but replaces server state wholesale and needs single-node
recovery mode.

---

## 9. Drill log

Append-only. Newest first. Empty rows are admissions, not blanks to hide.

| Quarter | Scheduled | Executed | Owner | Deputy | Duration | Row-equality | Objects OK | KEK decrypt OK | Result | Evidence |
|---|---|---|---|---|---|---|---|---|---|---|
| _(none yet)_ | — | — | — | — | — | — | — | — | **awaiting first drill** | — |

Recording template:

```
Quarter:        FY__ Q_
Scheduled:      YYYY-MM-DD
Executed:       YYYY-MM-DDHH:MM (started) -> HH:MM (finished)
Owners:         ____________ (deputy: ____________)
Stack:          <host>, postgres <version>, silo <digest>, alembic head ____
Archive:        pgdump_iacgenie_<stamp>.dump  (<size>)  sha256 <first12>…
mc --check:     <paste output>
Row equality:   PASS/FAIL  (tables compared: n, mismatches: n)
Objects:        PASS/FAIL  (source n / restored n)
KEK decrypt:    PASS/FAIL
RZO met:        yes/no (target from §3)
Findings:       ___
Follow-ups:     ___ (ticket links)
```

---

## 10. Recovery decision tree

```
Data loss incident
├─ Single object/file gone?
│    └─ state bucket is VERSIONED -> mc mirror --rewind "<window>" (fastest path)
├─ Whole database corrupted / bad migration applied?
│    ├─ Restore newest verified dump into a scratch DB, verify, then swap.
│    │   Migrations are FORWARD-ONLY: the dump is your downgrade (F9.6).
│    └─ Suspect corruption rather than a bad change? Inspect before overwriting.
├─ MinIO host/volume lost?
│    └─ Mirror back from the destination into SCRATCH buckets, compare, promote.
├─ OpenBao lost (storage AND unseal keys)?
│    └─ STOP. Encrypted state is unrecoverable. Escalate immediately; assess
│        which projects must be re-imported from their real clouds instead.
└─ Entire host lost?
     └─ Reinstall (F9.2 installer, idempotent/resumable) -> restore DB ->
        restore objects -> restore OpenBao -> verify -> start -> announce.
```

Never promise automatic migration rollback. Policy is **restore-or-forward**:
either you go back to a dump, or you move forward from the current schema.

---

## 11. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `neither a reachable pg_dump nor container … is available` | wrong `POSTGRES_CONTAINER`, or stack down | `docker ps`; set `POSTGRES_CONTAINER`/`BACKUP_MODE=native` |
| Dump succeeded but suspiciously small | connected to an empty/wrong database | check `.meta.json` `database` + row counts; re-run |
| `target … is NOT empty (n tables)` | drilling into a used database | `--into iacgenie_dr --create-target`, or `--reset-target` knowingly |
| `CHECKSUM MISMATCH` | truncation, or tampering | do **not** restore; use the previous archive; investigate |
| `sha256sum -c` fails but file looks fine | ran it outside the backup directory | `cd` into the dir — sidecars store basenames |
| `AGE_RECIPIENT set but 'age' is not installed` | tool missing on host | install `age`, or unset the recipient consciously |
| `--remove on a non-interactive shell requires --yes` | cron cannot type `YES` | add `--yes` **only** after reviewing the destination |
| `mc` reports unknown flag | `pgsty/silo` client drift (§6) | run `--check`; pin an image; adjust flags |
| Mirror "succeeds" with 0 transfers | destination already current, or wrong path | inspect destination; check `--dest` prefixing |
| Restore finishes, app 500s | objects or KV not restored with the DB | redo all three stores; order matters (§1) |
| Timers not firing | units never enabled, or host clock jumped | `systemctl list-timers 'iacgenie-*'`; check `Persistent=true` |
| `iacgenie-postgres` not found | legacy docs use hyphens; compose uses `iacgenie_postgres` | use the underscore name (or `POSTGRES_CONTAINER=…`) |

---

## 12. Escalation

| Situation | Contact | Target |
|---|---|---|
| Backup job red for > 1 cycle | on-call platform | same day |
| Drill FAIL on any criterion | platform lead + security | 48 h remediation plan |
| Suspected dump exfiltration | security, then rotate **every** secret (`infra/scripts/rotate-secrets.sh`) | immediate |
| Lost OpenBao KEKs | leadership + affected customers | immediate — irreversible |

Rotate immediately, not eventually, after any suspicion that an archive left the
building unencrypted: the dump contains every credential the platform holds.
