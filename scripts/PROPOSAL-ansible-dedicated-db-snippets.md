# PROPOSAL — Ansible tasks for P5.8 dedicated (enterprise) databases

**Status: PROPOSAL ONLY. Nothing here has been applied, staged or tested against
a host.**

Scope guard: the live estate is managed by Ansible and Ansible is the single
source of truth for what runs on those hosts. This card therefore ships the
*routing layer, the registry migration and `scripts/provision_dedicated_db.sh`*,
plus **these task snippets as documentation**. It deliberately does **not**
touch `infra/ansible/**`, does not create timers, does not `systemctl enable`
anything and does not contact a database server. Applying it is a separate,
reviewable change owned by ops.

Owner: iacgenie-devops · Reviewers: platform + security · Cards involved:
P5.8 (this), F9.7 (per-DB backup scheduling), F9.4 (enterprise entitlement),
F8.1/F8.2 (org model + RLS, the shared-tier default this sits beside).

---

## 1. Goal / non-goal

**Goal.** Make "give enterprise org *X* its own PostgreSQL" a repeatable,
idempotent, auditable managed action instead of a ticket-and-SSH ritual: the
role and database exist, the DSN lives in OpenBao, `org_engines` says `dedicated`
and the nightly backup covers the new database.

**Non-goal.** Migrating an EXISTING org's data onto dedicated hardware. That is
a dump/restore cutover with a maintenance window (§7), not a provisioning step,
and no snippet here pretends otherwise. Also out of scope: choosing *which*
server hosts a dedicated database (placement stays an inventory/host-group
decision), and retiring databases (destructive; human-reviewed by design).

---

## 2. Where it fits

Today: `infra/ansible/playbooks/backup.yml` → `roles: [backup]` renders
`/usr/local/bin/backup.sh` + `/etc/pgbackrest/pgbackrest.conf` and adds one cron
entry. `infra/ansible/roles/postgresql/` provisions the SHARED cluster only.

Proposed: extend the existing **`backup`** role (scheduler side) and add a small
**`dedicated_db`** role (provisioning side) rather than growing `postgresql` —
that role owns the shared cluster and mixing per-tenant lifecycle into it makes
its blast radius ambiguous.

```yaml
# infra/ansible/roles/dedicated_db/defaults/main.yml   (new role)
iacgenie_dedicated_enabled: false        # OPT-IN. Estate untouched until flipped.
iacgenie_dedicated_orgs: []              # list of {org_id, slug, database?, role?}
iacgenie_dedicated_platform_db: iacgenie # DB holding org_engines (migration 049)
iacgenie_dedicated_script_src: "{{ playbook_dir }}/../../scripts/provision_dedicated_db.sh"
iacgenie_dedicated_bin_dir: /usr/local/sbin
iacgenie_dedicated_openbao_addr: "{{ vault_openbao_addr }}"   # from vault, never plaintext
iacgenie_dedicated_kv_mount: secret
iacgenie_dedicated_backup_dropin_dir: /etc/iacgenie/backup.d
```

```yaml
# infra/ansible/roles/backup/defaults/main.yml   (additions — closes the gap
# F9.7's own proposal left open: "per-database backups … decide when the first
# enterprise customer needs it". This is that decision.)
iacgenie_backup_dropin_dir: /etc/iacgenie/backup.d
iacgenie_backup_dropin_wrapper: true      # iterate *.env instead of one DB
```

---

## 3. Proposed task snippets

*(Paste-ready. Tagged so they group cleanly in `--tags` output.)*

```yaml
# infra/ansible/roles/dedicated_db/tasks/main.yml   (new role)

- name: "Dedicated DB | Assert opt-in"
  ansible.builtin.assert:
    that:
      - iacgenie_dedicated_enabled | bool
    quiet: true
  tags: [dedicated_db]

- name: "Dedicated DB | Install provisioner"
  ansible.builtin.copy:
    src: "{{ iacgenie_dedicated_script_src }}"
    dest: "{{ iacgenie_dedicated_bin_dir }}/iacgenie-provision-dedicated-db.sh"
    owner: root
    group: root
    mode: "0750"
  tags: [dedicated_db]

# One iteration per enterprise org. `unless` keeps re-runs quiet; the script is
# idempotent anyway (CREATE-if-absent + ON CONFLICT upsert), so this is a
# reporting nicety, not the safety mechanism.
- name: "Dedicated DB | Ensure role + database + registry row"
  ansible.builtin.command:
    cmd: >-
      {{ iacgenie_dedicated_bin_dir }}/iacgenie-provision-dedicated-db.sh
      --org {{ item.org_id }}
      --slug {{ item.slug }}
      --database {{ item.database | default('iacgenie_' ~ item.slug) }}
      --role {{ item.role | default('iacgenie_' ~ item.slug) }}
      --platform-db {{ iacgenie_dedicated_platform_db }}
      --kv-mount {{ iacgenie_dedicated_kv_mount }}
      --backup-dir {{ iacgenie_dedicated_backup_dropin_dir }}
  environment:
    OPENBAO_ADDR: "{{ iacgenie_dedicated_openbao_addr }}"
    # Token comes from the OpenBao AppRole/token file on the host, NOT from this
    # variable list — see §4. Empty here on purpose.
    OPENBAO_TOKEN: "{{ lookup('community.sops.sops', 'openbao_token',
                                 decrypt=True) | default('', true) }}"
  loop: "{{ iacgenie_dedicated_orgs }}"
  loop_control:
    label: "{{ item.slug }}"
  register: dedicated_result
  changed_when: "'registered org_engines' in dedicated_result.stdout"
  tags: [dedicated_db]

- name: "Dedicated DB | Report routing decisions"
  ansible.builtin.command:
    cmd: >-
      {{ iacgenie_backend_venv | default('/opt/iacgenie/backend/.venv') }}/bin/python
      -c "from db import engine_router; print(engine_router.describe('{{ item.org_id }}'))"
    chdir: "{{ iacgenie_backend_dir | default('/opt/iacgenie/platform/backend') }}"
  loop: "{{ iacgenie_dedicated_orgs }}"
  loop_control:
    label: "{{ item.slug }}"
  register: routing_report
  changed_when: false
  failed_when: "'dedicated' not in routing_report.stdout"
  tags: [dedicated_db]
```

Scheduler side — the wrapper that makes per-DB backups a managed state:

```yaml
# infra/ansible/roles/backup/tasks/main.yml   (APPENDED — new section)

- name: "Backup v2 | Ensure drop-in directory"
  ansible.builtin.file:
    path: "{{ iacgenie_backup_dropin_dir }}"
    state: directory
    owner: "{{ iacgenie_backup_user | default('iacgenie-backup') }}"
    group: "{{ iacgenie_backup_group | default('iacgenie-backup') }}"
    mode: "0755"
  tags: [backup_v2, dedicated_db]

# The provisioner writes one <slug>.env per dedicated database (no credentials —
# see §4). This unit loops over them, so adding an enterprise org needs NO new
# timer and NO playbook edit: the drop-in directory IS the inventory.
- name: "Backup v2 | Install per-database backup wrapper"
  ansible.builtin.template:
    src: backup_each.sh.j2
    dest: /usr/local/sbin/iacgenie-backup-each.sh
    owner: root
    group: root
    mode: "0750"
  when: iacgenie_backup_dropin_wrapper | bool
  notify: Reload backup timer
  tags: [backup_v2, dedicated_db]
```

```bash
#!/usr/bin/env bash
# templates/backup_each.sh.j2 — one pg_dump per drop-in (F9.7 script, unchanged).
set -euo pipefail
shopt -s nullglob
for entry in {{ iacgenie_backup_dropin_dir }}/*.env; do
    set -a; . "$entry"; set +a
    /usr/local/sbin/iacgenie-pg-backup.sh --database "$POSTGRES_DB" --outdir "$BACKUP_DIR"
done
```

Restarting the backend after a repoint is **usually unnecessary**: the routing
cache TTL (`ENGINE_ROUTE_CACHE_TTL_SECONDS`, default 300s) ages out on its own.
Only a forced immediate cutover warrants a handler, and it should be explicit:

```yaml
- name: "Dedicated DB | Restart backend to drop routing cache"
  ansible.builtin.systemd:
    name: iacgenie-backend
    state: restarted
  when: iacgenie_dedicated_force_restart | default(false) | bool
  tags: [dedicated_db]
```

---

## 4. Secret handling (reviewer attention)

* **The DSN never appears in Ansible.** The provisioner generates or accepts a
  password, sends it to OpenBao KV over HTTPS with the token in a header, and
  stores only the resulting *pointer* (`openbao:secret/data/org-engines/<slug>#dsn`)
  in `org_engines`. Migration 049's CHECK constraint rejects any `dsn_ref`
  containing `://`, and `db/engine_router.py` refuses to read one — so a
  plaintext DSN cannot land in the registry even by accident.
* **No password in `vars/`, inventory, logs or `no_log`-less output.** The
  snippet above reads the OpenBao token through a secret lookup; the database
  password is never templated by Ansible at all.
* **Least privilege.** The provisioning token needs write on
  `secret/data/org-engines/*` and superuser-equivalent rights on the target
  cluster. Model it as its own policy (cf.
  `infra/openbao/policies/iacgenie-state-transit.hcl` for the F2.2 precedent)
  rather than widening the platform token.
* **Rotation** = rewrite the secret, then expire the routing cache
  (`engine_router.invalidate(org_id)` or the TTL). Rotating the password *alone*
  strands the org on the fallback path until the secret matches.

---

## 5. Rollout & rollback

Rollout, smallest step first:

1. Land migration 049 (already in the tree) — additive, backfills every org as
   `shared`, changes no behaviour.
2. Flip `iacgenie_dedicated_enabled` on ONE staging host with ONE org.
3. Watch `engine_routing_fallback_total` and the backend log for
   `routes to a DEDICATED engine`.
4. Only then propose additional orgs.

Rollback is a **registry edit, not a code revert**:

```sql
UPDATE org_engines SET status = 'retired', engine_kind = 'shared', dsn_ref = NULL
WHERE org_id = '<uuid>';   -- then let the TTL lapse or restart the backend
```

The org resumes on shared RLS hardware immediately; its dedicated database keeps
existing (and keeps backing up) until someone destroys it deliberately. Removing
the Ansible role leaves previously provisioned databases orphaned but intact —
deleting tenant data is never automated by this proposal.

---

## 6. Acceptance criteria (what "done" looks like)

1. `org_engines` holds exactly one row per provisioned org with
   `engine_kind='dedicated'`, `status='active'` and a pointer (never a DSN).
2. `engine_router.describe('<org>')` reports `engine_kind: dedicated`.
3. `engine_routing_fallback_total{reason="dedicated-unreachable"}` stays flat —
   a rising counter means the org thinks it is isolated while riding shared.
4. One nightly dump exists per dedicated database with a `.sha256` sidecar
   (F9.7 contract), produced by the drop-in wrapper without a per-DB timer.
5. A restore drill for one dedicated database reaches row-count equality.
6. Hosts that have not opted in show `changed=0` for the new tags.

---

## 7. Known gaps / decisions deferred

* **Cutover of existing data** (dump/restore + DNS-or-DSN switch + verification)
  is a runbook, not a task: it needs a freeze window and a rollback plan per
  customer. Deferred to the first real design partner.
* **Placement**: which cluster/server hosts a dedicated database is an inventory
  decision (host group per region/tier). The snippet assumes "wherever the
  playbook runs".
* **Connection pooling**: dedicated engines bypass the shared PgBouncer, so
  `pool_mode=transaction` semantics (and `SET LOCAL` tenant pinning) must be
  reproduced per engine. `db/engine_router.py` builds direct pools; putting
  PgBouncer in front of each dedicated DB is an ops choice, undecided.
* **Cross-engine queries**: nothing joins rows across engines. Reporting/analytics
  that spans tenants must aggregate at the application layer, never in SQL.
* **Cost/allocation metering** per dedicated engine is not collected here;
  `engine_routing_decisions_total` proves routing, not billing.
* **Retirement automation** is deliberately absent (destructive).
