# Runbook — OpenTofu state encryption with OpenBao (EVOLUTION-PLAN F2.2)

Audience: whoever operates IaCGenie in production. Companion code:
`platform/backend/services/state_encryption.py`, migration
`platform/backend/migrations/versions/026_project_state_encryption.py`, policy
`infra/openbao/policies/iacgenie-state-transit.hcl`.

Everything below was **measured against OpenBao 2.6 and OpenTofu 1.12.5** (the
pinned runner version), not copied from vendor docs. Where behaviour surprised
us, the surprise is recorded — those notes save the next operator an evening.

---

## 1. Architecture recap

| Piece | Where it lives | Who touches it |
|---|---|---|
| KEKs (master keys) | OpenBao **transit** engine, mount `transit` (override: `STATE_ENCRYPTION_TRANSIT_MOUNT`) | platform token + every tofu child |
| One key per project | key name `iacgenie-state-<project namespace>` (`KEY_NAME_PREFIX` + sanitised namespace) | provision/rotate endpoints |
| Bookkeeping | Postgres table `project_state_encryption` (migration 026) | API only — never the hook |
| Rendered HCL | `<sandbox>/iacgenie_encryption.gen.tf` | tofu child (read) |
| Credential | **environment only**: `BAO_TOKEN` / `BAO_ADDR` in the tofu child process | tofu child |

How a stage gets protected:

1. `services.state_backend.install_runner_hook()` registers ONE callback on
   `services.tofu_runner.CHILD_ENV_HOOK`.
2. That callback calls `state_backend.ensure_workspace_backend()` (F2.1: the S3
   backend block + MinIO credentials) and then
   `state_encryption.ensure_workspace_encryption()` (F2.2: the encryption block
   + `BAO_TOKEN`/`BAO_ADDR`), merging the two overlays. Each half has its own
   `try/except`, so neither can cost the other its wiring.
3. The hook body is **pure config + filesystem** — no DB, no network — so the
   backend process, the Celery worker and the hardened `iacgenie-tofu-runner`
   sidecar behave identically.
4. OpenTofu reads `key_provider "openbao"` and asks OpenBao for a fresh **data
   key** per run (`PUT /v1/transit/datakey/plaintext/<key>`), then seals state
   and plans with AES-256-GCM.

Why the token is never on disk or in HCL: `tofu` is spawned argv-only with a
scrubbed environment, argv is visible to `ps`, the generated `.tf` would end up
in `terraform.tfstate`, in plan logs and — worst — in a git commit the moment
F6 repo-adoption runs. Both generated files are `.gitignore`d together with
`.iacgenie-encryption.json`.

What `enforced = true` means: a workspace **refuses** to plan/apply unencrypted.
Silently falling back to plaintext is the failure mode encryption exists to
prevent, so the default is loud.

Degradation behaviour (deliberately asymmetric):

* toggle **OFF** (default) → nothing rendered, state plaintext, platform behaves
  exactly as after F2.1;
* toggle **ON**, but no token/address in that process → **WARN + no rendering**;
  an empty `BAO_TOKEN` would turn every stage into an opaque crypto failure;
* toggle **ON**, wired, but the transit key is **missing** → `tofu init`/`plan`
  **fails loudly**. Intended. Fix by provisioning (§2 step 6).

---

## 2. Initial setup

```bash
# 0) Is OpenBao even usable? Sealed = nothing works, and the symptom looks like
#    "encryption broke", so check first.
bao status -address="${OPENBAO_ADDR:-http://127.0.0.1:8200}"
# Sealed: true -> unseal with the configured shares (operator-held, never in git).

# 1) Install the least-privilege policy (verbatim from the repo).
bao policy write iacgenie-state-transit \
  infra/openbao/policies/iacgenie-state-transit.hcl

# 2) Issue a token for the platform. AppRole is preferred in production; a
#    token tied to this policy is acceptable for a first bring-up.
bao token create -policy=iacgenie-state-transit -ttl=720h
#   AppRole equivalent:
#   bao write auth/approle/role/iacgenie-state \
#     token_policies=iacgenie-state-transit token_ttl=1h token_max_ttl=24h

# 3) Export the three knobs in environments/<env>/.env (see the F2.2 block):
#      STATE_ENCRYPTION_ENABLED=false          <-- STILL OFF at this point
#      STATE_ENCRYPTION_OPENBAO_ADDR=http://openbao:8200
#      IACGENIE_STATE_ENCRYPTION_TOKEN=<the token from step 2>
#    (compose maps the latter onto STATE_ENCRYPTION_OPENBAO_TOKEN for the
#     backend, the worker and iacgenie-tofu-runner.)

# 4) Recreate backend + worker + sidecar so they pick the values up.
docker compose -f infra/docker-compose/docker-compose.base.yml up -d \
  iacgenie-backend iacgenie-celery-worker iacgenie-tofu-runner

# 5) Sanity-check reachability from INSIDE the backend container (the sidecar
#    lives on its own KMS segment; a firewall there mimics "OpenBao is down").
docker compose exec iacgenie-backend python -c \
  "import os,urllib.request;r=urllib.request.urlopen(os.environ['STATE_ENCRYPTION_OPENBAO_ADDR']+'/v1/sys/health',timeout=5);print(r.status)"

# 6) PROVISION BEFORE ENABLING. Creates the transit mount (if absent) and one
#    key per project. Admin, empty body = every project.
curl -sX POST localhost:8010/api/state/backends/encryption/provision \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d '{}'

# 7) Only now flip the global toggle and roll the containers again.
#    STATE_ENCRYPTION_ENABLED=true
```

**Rule: provision first, enable second.** With the toggle on and a key missing,
every stage fails at `tofu init`. That is the design; the ordering above is how
you avoid it.

Policy notes (measured):

* `POST /sys/mounts/transit` on an **already-mounted** path answers
  `403 permission denied` for a principal that may not create mounts. The
  service recognises that and verifies through `GET /sys/mounts` instead —
  a least-privilege token therefore works fine on a healthy stack.
* The data-plane rules (`transit/datakey/plaintext/...`, `transit/decrypt/...`)
  are **mandatory**: without them provisioning succeeds and every stage then
  dies with an opaque 403.
* `transit/encrypt/...` is deliberately **not** granted: tofu 1.12.5 uses
  `datakey/plaintext` instead.

---

## 3. Verifying encryption is real

```bash
# a) The sandbox carries both generated artefacts and both are ignored.
ls <workspace>/.iacgenie-encryption.json <workspace>/iacgenie_encryption.gen.tf
grep -c iacgenie_encryption <workspace>/.gitignore      # >= 1
cat <workspace>/.iacgenie-encryption.json               # key name, mount, version knobs

# b) The OBJECT in MinIO is ciphertext, not JSON resources. Encrypted state is
#    still a JSON envelope, so look for the envelope marker rather than for
#    "garbage": an encrypted object contains "encrypted_data" and NO plaintext
#    resource attributes.
mc cat alias/state/iacgenie/states/<project>/<session>.tfstate | head -c 400
#    EXPECT:  {"serial":…, "encrypted_data":"…base64…", "encryption_version":"v0"}
#    BAD: {"resources":[{"instances":[{"attributes":{"public_ip":"1.2.3.4"…

# c) Plans are sealed too (binary plan file, transparently decrypted on show).
tofu plan -out=tfplan && head -c 120 tfplan | strings | head -2

# d) The API agrees, with a LIVE probe (not a cached guess).
curl -s localhost:8010/api/state/backends/<pid>/encryption \
  -H "Authorization: Bearer $TOKEN"
#    EXPECT: "openbao_reachable": true, "key_exists": true, "latest_key_version": n

# e) Negative control — the fastest way to prove the protection is real: revoke
#    the child token (or point BAO_ADDR at a black hole) and re-run a plan. It
#    MUST fail. A plan that still succeeds means state was never encrypted.
```

UI: **Settings ▸ State & Encryption** shows the per-project badge
("Encrypted via OpenBao · KEK v<n>"), plus warnings for plaintext state and for
an unreachable KEK.

---

## 4. Rotation

Rotation creates a new key VERSION. Transit **retains history**, so this is
backward compatible: state written under v1 stays readable, and the next
plan/apply re-encrypts it under the new version.

```bash
# Preferred: through the API (audited, RBAC-checked, refreshes the row).
curl -sX POST localhost:8010/api/state/backends/<pid>/encryption/rotate \
  -H "Authorization: Bearer $TOKEN"
# -> 200 with the refreshed description: latest_key_version incremented,
#    rotated_at stamped.

# CLI equivalent (break-glass / bulk):
bao write -f transit/keys/iacgenie-state-<ns>/rotate
bao read  -field=latest_version transit/keys/iacgenie-state-<ns>
```

Cadence: quarterly is a reasonable default; rotate immediately after any
suspected exposure (§5).

Hard rules:

* **NEVER** `bao delete transit/keys/<name>` or disable old versions while
  encrypted state exists — that state becomes permanently undecryptable.
* Rotation does **not** re-encrypt existing objects by itself. Trigger a
  plan/apply per project (or let the next scheduled run do it) to move
  ciphertext onto the new version. Until then both versions coexist safely.
* A stale `latest_key_version` in the table is cosmetic: OpenBao is
  authoritative and `GET …/encryption` always reports the live value.

Bulk rotation sketch:

```bash
for k in $(bao list -mount=transit keys/ | grep '^iacgenie-state-'); do
  bao write -f "transit/keys/${k%/}/rotate" && echo "rotated $k"
done
```

---

## 5. Compromise / disaster recovery

**Suspected token compromise**

1. Revoke: `bao token revoke -tree <token>` (or roll the AppRole secret).
2. Issue a replacement, update `IACGENIE_STATE_ENCRYPTION_TOKEN`, roll the
   containers.
3. Rotate **every** key (bulk sketch in §4) and re-apply each project so
   ciphertext moves onto the new versions.
4. Treat ciphertext written under a compromised key version as **readable by
   the attacker** — rotation protects the future, re-application clears the
   past. Say so in the incident report; do not imply otherwise.

**Loss of OpenBao storage / unseal keys**

This is now state-critical: OpenBao holds the only material that decrypts
every project's state. Loss of the storage backend **plus** the unseal keys
means loss of all IaCGenie-managed state, irrecoverably. Consequences to act
on:

* OpenBao storage backups join the database backups (see
  `infra/backup-restore.sh`, `infra/ansible/roles/openbao/files/backup_openbao.py`);
* unseal-key custody is a documented, split-trust duty — review it quarterly;
* a restore drill must include "unseal → read a key → decrypt a state object".

---

## 6. Rollback (and its brutal caveat)

```bash
# 1) Stop rendering encryption.
#    environments/<env>/.env: STATE_ENCRYPTION_ENABLED=false
docker compose -f infra/docker-compose/docker-compose.base.yml up -d \
  iacgenie-backend iacgenie-celery-worker iacgenie-tofu-runner
```

Stating it plainly, because hiding it is how organisations lose states:

* State written **while encryption was on cannot be read** by a stack without
  the keys. Rolling the toggle back does not make old state plaintext — it
  makes it unreadable unless OpenBao (with the same keys) is restored.
* Safe rollback therefore means ONE of:
  1. keep OpenBao alive and reachable (preferred: the toggle only stops
     *new* encryption, existing state stays decryptable), or
  2. restore from a **pre-encryption snapshot** of the state bucket
     (F2.3 versioning makes this practical: MinIO object versions predate the
     rollout), accepting the loss of everything applied since.
* Deleting or disabling transit keys during a rollback destroys the ability to
  ever read that state again. Don't.
* Dropping migration 026 removes bookkeeping only — keys and ciphertext
  survive; re-provisioning recreates the rows.

---

## 7. Troubleshooting cheat-sheet

| Symptom | Cause | Fix |
|---|---|---|
| `tofu init`: `Unable to fetch encryption key data` / 403 | child token lacks `transit/datakey/plaintext/...` | reload the policy from §2 step 1 |
| second `tofu plan` fails after a successful apply | token lacks `transit/decrypt/...` | same |
| `unknown key type aesgcm-256` | someone "corrected" `TRANSIT_KEY_TYPE_AES_GCM` | the real vocabulary is `aes256-gcm96` / `chacha20-poly1305` |
| provision 503 `state_encryption_provision_failed` | OpenBao sealed/unreachable, or the mount is occupied by a NON-transit engine | `bao status`; `bao read -field=type sys/mounts/transit` |
| stages suddenly unencrypted | `STATE_ENCRYPTION_ENABLED` missing in ONE container (backend ≠ worker ≠ sidecar) | compare `docker compose exec <svc> env \| grep STATE_ENCRYPTION` |
| sidecar stages fail, inline stages fine | `iacgenie-kms-net` missing (sidecar cannot reach `openbao:8200`) | re-create with the current compose file |
| `Permission denied` when enabling the mount | benign — the mount already exists | the service verifies via `GET /sys/mounts`; ignore |
