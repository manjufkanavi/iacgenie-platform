# PROPOSAL — Ansible tasks for the F9.7 backup tooling

**Status: PROPOSAL ONLY. Nothing here has been applied, staged or tested against
a host.**

Scope guard: the live estate is managed by Ansible, and Ansible is the single
source of truth for what runs on those hosts. This card therefore ships the
*scheduler scaffolding as templates plus this proposal*, and deliberately does
**not** touch `infra/ansible/**`, does not create cron entries, and does not
`systemctl enable` anything. Applying it is a separate, reviewable change.

Owner: iacgenie-devops · Reviewers: platform + security · Cards involved:
F9.7 (this), F9.6 (consumes the same scripts for pre-upgrade dumps)

---

## 1. Goal / non-goal

**Goal.** Give Ansible-managed hosts the F9.7 scripts and a scheduler that runs
them, so the nightly dump + hourly object mirror + weekly verification become a
managed, idempotent, observable state rather than a per-host ritual.

**Non-goal.** Replacing `infra/ansible/roles/backup/` (the legacy
`backup.sh.j2` + pgBackRest render). That role keeps serving what it serves;
this proposal adds the *new* toolchain alongside it and can retire parts of the
old role later, deliberately.

---

## 2. Where it fits

Today: `infra/ansible/playbooks/backup.yml` → `hosts: all` → `roles: [backup]`,
whose tasks deploy `/usr/local/bin/backup.sh`, render
`/etc/pgbackrest/pgbackrest.conf`, and add one `ansible.builtin.cron` entry
(02:00 daily).

Proposed: **extend the existing `backup` role** with a clearly-namespaced
section rather than inventing a competing role — one role, one playbook, one
place to audit "what backs us up". Gate the new section behind a default-OFF
variable so existing hosts are untouched until someone opts in.

```yaml
# infra/ansible/roles/backup/defaults/main.yml  (additions)
iacgenie_backup_v2_enabled: false          # OPT-IN. Existing hosts unaffected.
iacgenie_backup_scripts_src: "{{ playbook_dir }}/../../scripts/backup"
iacgenie_backup_bin_dir: /usr/local/sbin
iacgenie_backup_env_file: /etc/iacgenie/backup.env
iacgenie_backup_user: iacgenie-backup
iacgenie_backup_group: iacgenie-backup
iacgenie_backup_scheduler: systemd         # systemd | cron
iacgenie_backup_pg_time: "02:30:00"
iacgenie_backup_mirror_minutes: "30"       # hourly at :30
iacgenie_backup_age_recipient: ""          # empty => plaintext dumps (discouraged)
iacgenie_backup_require_encryption: true
```

---

## 3. Proposed task snippets

*(Paste-ready. Names are prefixed so they group cleanly in `--tags` output and
in the playbook report.)*

```yaml
# infra/ansible/roles/backup/tasks/main.yml  (APPENDED — new section)

- name: "Backup v2 | Assert opt-in"
  ansible.builtin.assert:
    that:
      - iacgenie_backup_v2_enabled | bool
    quiet: true
  tags: [backup_v2]

- name: "Backup v2 | Create service account"
  ansible.builtin.user:
    name: "{{ iacgenie_backup_user }}"
    group: "{{ iacgenie_backup_group }}"
    system: true
    create_home: false
    shell: /usr/sbin/nologin
  tags: [backup_v2]

- name: "Backup v2 | Ensure backup destination exists"
  ansible.builtin.file:
    path: "{{ iacgenie_backup_dir | default('/var/backups/iacgenie/postgres') }}"
    state: directory
    owner: "{{ iacgenie_backup_user }}"
    group: "{{ iacgenie_backup_group }}"
    mode: "0700"
  tags: [backup_v2]

- name: "Backup v2 | Install scripts"
  ansible.builtin.copy:
    src: "{{ iacgenie_backup_scripts_src }}/{{ item }}"
    dest: "{{ iacgenie_backup_bin_dir }}/iacgenie-{{ item }}"
    owner: root
    group: root
    mode: "0755"
  loop:
    - pg_backup.sh
    - mc_mirror_minio.sh
    - restore.sh
  notify: Run backup verification
  tags: [backup_v2]

- name: "Backup v2 | Deploy environment file (secrets via vault)"
  ansible.builtin.template:
    src: backup.env.j2
    dest: "{{ iacgenie_backup_env_file }}"
    owner: root
    group: "{{ iacgenie_backup_group }}"
    mode: "0640"          # readable by the backup group, never world
    validate: "%s"
  no_log: true            # the file carries recipients/creds; keep it out of logs
  tags: [backup_v2]

- name: "Backup v2 | Install systemd units"
  ansible.builtin.copy:
    src: "{{ iacgenie_backup_scripts_src }}/systemd/{{ item }}"
    dest: "/etc/systemd/system/{{ item }}"
    owner: root
    group: root
    mode: "0644"
  loop:
    - iacgenie-pg-backup.service
    - iacgenie-pg-backup.timer
    - iacgenie-minio-mirror.service
    - iacgenie-minio-mirror.timer
    - iacgenie-backup-verify.service
    - iacgenie-backup-verify.timer
  when: iacgenie_backup_scheduler == 'systemd'
  notify: Reload systemd and enable backup timers
  tags: [backup_v2]

- name: "Backup v2 | Cron schedule (alternative to systemd)"
  ansible.builtin.cron:
    name: "{{ item.name }}"
    minute: "{{ item.minute }}"
    hour: "{{ item.hour | default('*') }}"
    job: ". {{ iacgenie_backup_env_file }} && {{ iacgenie_backup_bin_dir }}/iacgenie-{{ item.script }} >> /var/log/iacgenie-backup.log 2>&1"
    user: root
    cron_file: iacgenie_backup
  loop:
    - { name: "IaCGenie nightly pg dump", minute: "30", hour: "2", script: "pg_backup.sh" }
    - { name: "IaCGenie hourly minio mirror", minute: "30", script: "mc_mirror_minio.sh" }
  when: iacgenie_backup_scheduler == 'cron'
  tags: [backup_v2]

- name: "Backup v2 | Smoke-check the installed tooling"
  ansible.builtin.command:
    cmd: "{{ iacgenie_backup_bin_dir }}/iacgenie-pg_backup.sh --dry-run"
  become_user: "{{ iacgenie_backup_user }}"
  changed_when: false
  tags: [backup_v2]
```

Handlers:

```yaml
# infra/ansible/roles/backup/handlers/main.yml  (additions)
- name: Reload systemd and enable backup timers
  ansible.builtin.systemd:
    daemon_reload: true

- name: Enable backup timers
  ansible.builtin.systemd:
    name: "{{ item }}"
    enabled: true
    state: started
  loop:
    - iacgenie-pg-backup.timer
    - iacgenie-minio-mirror.timer
    - iacgenie-backup-verify.timer

- name: Run backup verification
  ansible.builtin.command:
    cmd: "{{ iacgenie_backup_bin_dir }}/iacgenie-mc_mirror_minio.sh --check"
  register: backup_v2_check
  changed_when: false
  failed_when: backup_v2_check.rc != 0
```

Template `templates/backup.env.j2` (shape only — values from vault/OpenBao):

```jinja
BACKUP_DIR={{ iacgenie_backup_dir | default('/var/backups/iacgenie/postgres') }}
POSTGRES_CONTAINER={{ iacgenie_postgres_container | default('iacgenie_postgres') }}
POSTGRES_DB={{ iacgenie_postgres_db | default('iacgenie') }}
POSTGRES_USER={{ iacgenie_postgres_user | default('iacgenie_user') }}
BACKUP_RETAIN_COUNT={{ iacgenie_backup_retain_count | default(14) }}
BACKUP_RETAIN_DAYS={{ iacgenie_backup_retain_days | default(30) }}
BACKUP_REQUIRE_ENCRYPTION={{ iacgenie_backup_require_encryption | lower }}
{% if iacgenie_backup_age_recipient %}
AGE_RECIPIENT={{ iacgenie_backup_age_recipient }}
{% endif %}
MC_MIRROR_DEST={{ iacgenie_backup_minio_dest }}
MC_BUCKETS={{ iacgenie_backup_buckets | default('state artifacts') }}
```

---

## 4. Secret handling (reviewer attention)

* The env file is the only place credentials/recipients appear. `no_log: true`,
  `mode: 0640`, root-owned, backup-group readable. Scripts receive them by
  environment — never argv.
* Preferred sourcing order: **OpenBao** (`community.hashi_vault.vault_read` or
  the repo's existing `scripts/deploy-secrets.py` pattern) → `ansible-vault`
  vars as the fallback. Do **not** commit recipient keys or MinIO roots.
* `BACKUP_REQUIRE_ENCRYPTION=true` by default in the proposal: an unencrypted
  dump of this database is a breach waiting to be filed.

---

## 5. Rollout & rollback

Rollout, one host at a time (canary first — ideally a staging box):

```bash
ansible-playbook infra/ansible/playbooks/backup.yml \
  -e iacgenie_backup_v2_enabled=true --limit <canary> --check --diff
ansible-playbook infra/ansible/playbooks/backup.yml \
  -e iacgenie_backup_v2_enabled=true --limit <canary>
# watch one full cycle, then journalctl -u iacgenie-pg-backup.service -n 50
```

Rollback is inert by design: setting `iacgenie_backup_v2_enabled=false` and
disabling the timers restores prior behaviour; removing the units and cron file
(`cron_file: iacgenie_backup`) completes it. Neither the legacy `backup.sh` nor
the pgBackRest render is disturbed.

---

## 6. Acceptance criteria (what "done" looks like)

1. Canary host produces a dump **and** a `.sha256` sidecar within one cycle.
2. `journalctl -u iacgenie-pg-backup.service` shows `STATUS: BACKUP OK`.
3. `iacgenie-backup-verify` passes without manual intervention.
4. A **restore drill** on that host reaches row-count equality (runbook §Drill)
   — this is the criterion that actually matters; the other three only prove the
   cron fires.
5. Non-opted-in hosts show `changed=0` for the new tags (proving the gate holds).

---

## 7. Known gaps / decisions deferred

* **Where the mirror destination lives** is an architectural choice (second
  MinIO? object store? NAS?) and is deliberately left as a required variable —
  the scripts refuse to guess.
* **Off-box copy** is out of scope for these scripts; pair with `rclone`/`restic`
  or replicate the destination itself. RPO is meaningless if the only copy sits
  on the same disks.
* **Alerting**: the units log to journald; wiring failures to PagerDuty/mail is
  a monitoring task (cf. `infra/configs/prometheus`), not a backup task.
* **Per-database backups** (multiple stanzas/tenants, cf. Phase 5 P5.8
  dedicated-DB hybrids) need one timer per database or a wrapper loop — decide
  when the first enterprise customer needs it.
* **Retention vs compliance**: 14 dumps / 30 days suits engineering continuity,
  not necessarily contractual retention. Legal sign-off pending.
