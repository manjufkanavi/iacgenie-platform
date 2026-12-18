# IaCGenie CM Platform Design: Settings, Deployment Sandbox & Drift Management

**Date:** 2026-12-18 · **Author:** Platform architect review · **Status:** Design document

---

## Executive Summary

Three features are requested for IaCGenie's configuration management (CM) leg. Two already have partial foundations in the codebase; the third (deployment sandbox) needs new architecture. This document specifies the complete design for each.

| Feature | Current State | Work Required |
|---|---|---|
| **1. CM tool selection in settings** | ✅ DONE — `CmSettingsPanel.tsx` (713 lines), migration 019, `projects.cm_tool` column, binding CRUD in `routers/cm.py` | Minor: wire sandbox/drift toggles into the same panel |
| **2. Deployment sandbox (all 3 tools)** | ⚠️ PARTIAL — `cm_runner.py` spawns containers with real inventory; `sim_profiles.py` handles Floci for tofu only; no CM-specific simulation profile exists | New: `cm_sim_profiles.py`, container-as-node lifecycle, verify endpoints, UI sandbox panel |
| **3. Drift management (all 3 tools)** | ⚠️ PARTIAL — Layer B adapters exist (`drift/cm_events.py`: ansible/chef/puppet classifiers, fact snapshots, `advisory_only` flag); drift scheduler has `layer_b: False` hardcoded; no UI for CM drift inbox | New: enable scheduler Layer B, build drift inbox UI, remediation workflow |

---

## Feature 1: CM Tool Selection in Settings

### What Already Exists

**Backend:**
- `projects.cm_tool VARCHAR NOT NULL DEFAULT 'none'` with CHECK constraint (`migration 019`)
- `routers/pipeline.py::_resolve_project_cm_tool()` reads it at pipeline start
- `routers/cm.py` — full binding CRUD: `POST/GET/PUT /{project_id}/bindings`, runs, verify, dry-run, preview-specs, preview
- `services/cm_runner.py` — pinned images per tool, argv tables, workspace rendering, inventory from tfstate outputs

**Frontend:**
- `settings/CmSettingsPanel.tsx` — tool picker cards (none/ansible/chef/puppet), binding form, save/cancel flow
- `projectService.updateProject(id, { cm_tool })` persists the election
- Binding auto-created on tool save with `cm_type: tool`

**What's missing:** No sandbox toggle, no drift toggle, no "simulate before deploy" option in the same settings panel. The tofu side has `sim_target` / `sim_profile_id` on `generation_jobs`; the CM side has nothing equivalent.

### Design Addition

Extend `CmSettingsPanel.tsx` with two new sections below the existing tool picker:

```
┌─────────────────────────────────────────────────────────┐
│ Configuration Tool                                       │
│  [None] [Ansible] [Chef] [Puppet]   ← existing         │
│                                                          │
│ Tool Details (syntax, agent, best-for) ← existing       │
│                                                          │
│ ─── Deployment Mode ─────────────────────────────────── │
│  ○ Real infrastructure (default)                        │
│  ● Simulated sandbox (containers as nodes)              │
│    Profile: [floci-native] [transform] [plan-only]      │
│    ← NEW: mirrors tofu sim_policy pattern               │
│                                                          │
│ ─── Drift Detection ─────────────────────────────────── │
│  ☑ Enable scheduled drift scans                         │
│    Interval: [Daily ▾]  Time: [03:00]                   │
│    Mechanism: [auto-select by tool]                     │
│    Alert channels: ☑ In-app  ☐ Email  ☐ Slack          │
│  ← NEW: wires to drift scheduler layer_b               │
│                                                          │
│ [Save] [Cancel]                                         │
└─────────────────────────────────────────────────────────────┘
```

**New DB columns** (migration 057; numbered 057 because 056 was taken by notifications_proposal_id before this card landed):
```sql
ALTER TABLE projects ADD COLUMN IF NOT EXISTS cm_sim_enabled BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS cm_sim_profile VARCHAR DEFAULT 'container-native';
ALTER TABLE projects ADD COLUMN IF NOT EXISTS cm_drift_enabled BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS cm_drift_interval_minutes INTEGER DEFAULT 1440;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS cm_drift_channels JSONB DEFAULT '["in-app"]';
```

**API changes:**
- `PUT /api/projects/{id}` accepts the new fields (already uses partial update pattern)
- `GET /api/cm/{project_id}/sandbox-status` — returns current sim profile + last sandbox run
- `POST /api/cm/{project_id}/sandbox-deploy` — triggers a simulated converge+verify cycle

---

## Feature 2: Deployment Sandbox for Ansible, Chef, Puppet

### Architecture Principle

**Containers ARE the nodes.** For tofu, Floci emulates cloud APIs. For CM tools, there is no cloud API to emulate — the "infrastructure" IS the set of machines running the playbooks/cookbooks/manifests. So the sandbox replaces real hosts with Docker containers that stand in for managed nodes.

This is exactly what the existing `cm_runner.py` already does (it runs `docker run --rm -v <workspace>:/workspace <image> <argv>`), but today it converges against whatever inventory is rendered from tfstate — which may point at real EC2 instances. The sandbox mode changes the inventory to point at ephemeral containers instead.

### Simulation Profiles for CM (mirrors tofu's 3-profile strategy)

| Profile | What it does | Fidelity | When to use |
|---|---|---|---|
| `container-native` | Spins up N Docker containers (configurable image, e.g. `ubuntu:24.04`, `amazonlinux:2023`) as targets; renders inventory/attributes/inventory.json pointing at them; converges; verifies; destroys | HIGH — real convergence against real OS | Default for simulator/workshop flows |
| `tfstate-mirror` | Uses the ACTUAL tfstate outputs (real IPs/hostnames) but in `--check`/`--noop`/`--why-run` mode only | MEDIUM — reads real state, never mutates | Pre-deploy validation against staging |
| `plan-only` | Lint + syntax-check + dependency install only; no convergence | LOW — structural validation only | CI gate, fast feedback |

### Container-as-Node Lifecycle (per tool)

#### Ansible (Molecule-inspired)
```
create → converge → verify → destroy

create:
  docker run -d --name iacgenie-node-{session}-{idx} \
    --label iacgenie-session={session_id} \
    ubuntu:24.04 sleep infinity
  
  Render inventory.ini:
    [managed]
    iacgenie-node-{session}-0 ansible_connection=docker
    iacgenie-node-{session}-1 ansible_connection=docker

converge:
  ansible-playbook site.yml -i inventory.ini

verify:
  ansible-playbook verify.yml -i inventory.ini
  (or: testinfra / inspec against docker:// containers)

destroy:
  docker rm -f iacgenie-node-{session}-*
```

#### Chef (Test Kitchen Dokken-inspired)
```
setup → converge → verify → destroy

setup:
  docker create --name iacgenie-chef-node-{session} chef/chef:latest sh
  docker start iacgenie-chef-node-{session}
  
  Render attributes.json + knife.rb pointing at container

converge:
  docker exec iacgenie-chef-node-{session} chef-client --once \
    --json-attributes /workspace/attributes.json

verify:
  docker exec iacgenie-chef-node-{session} chef-client --why-run \
    --json-attributes /workspace/attributes.json
  (Note: inspec not in pinned image — use why-run as advisory proxy)

destroy:
  docker rm -f iacgenie-chef-node-{session}
```

#### Puppet (Bolt targets-inspired)
```
create → converge → verify → destroy

create:
  docker run -d --name iacgenie-puppet-node-{session} \
    -p 2000:22 petems/stsshd:latest  (or custom SSH-enabled image)
  
  Render inventory.yaml (Bolt format):
    groups:
      - name: sandbox
        targets:
          - uri: localhost:2000
            name: iacgenie-puppet-node-{session}
        config:
          transport: ssh
          ssh: { user: root, password: root, host-key-check: false }

converge:
  bolt plan run iacgenie_configure --targets sandbox --inventory-file inventory.yaml

verify:
  bolt plan show --noop --targets sandbox --inventory-file inventory.yaml
  (or: puppet apply --noop site.pp inside container)

destroy:
  docker rm -f iacgenie-puppet-node-{session}
```

### Backend Implementation

**New module: `services/cm_sim_profiles.py`** (mirrors `sim_profiles.py` structure):

```python
# Public surface
PROFILES = {"container-native", "tfstate-mirror", "plan-only"}
TEMPLATES = { ... }  # curated nginx/webserver templates per tool

def resolve_policy(project_id) -> CmSimPolicy: ...
def materialize_targets(session_id, profile, count=1) -> List[TargetSpec]: ...
def render_inventory(profile, targets, tool) -> str: ...
def apply_guard(session_id, profile) -> None: ...  # refuses unless sim enabled
def teardown_targets(session_id) -> None: ...
def verify_targets(session_id, tool) -> VerifyResult: ...
```

**New runner modes in `cm_runner.py`:**
- `run_stream(..., sandbox=True)` — overrides inventory with container targets
- `spawn_node_containers(session_id, tool, count, image)` — creates labeled containers
- `teardown_node_containers(session_id)` — removes by label

**New API endpoints** (extend `routers/cm.py`):
- `POST /{project_id}/sandbox/deploy` — materialize targets → converge → verify → return results
- `GET /{project_id}/sandbox/status` — active containers, last run status
- `DELETE /{project_id}/sandbox` — teardown all sandbox containers for project
- `GET /{project_id}/sandbox/logs/{run_id}` — streamed output from last sandbox run

**WebSocket streaming:** Reuse existing WS pattern from tofu router — stream container stdout/stderr line-by-line during sandbox converge/verify.

### Frontend: Sandbox Panel

Add to project detail page (or as a tab within CmSettingsPanel):

```
┌─────────────────────────────────────────────────────────┐
│ Deployment Sandbox                              [● LIVE] │
│                                                          │
│ Profile: [container-native ▾]                           │
│ Nodes:   [2 ▾]    Image: [ubuntu:24.04 ▾]             │
│                                                          │
│ [▶ Deploy & Verify]    [⬛ Teardown All]                │
│                                                          │
│ ─── Last Run ─────────────────────────────────────────── │
│ Status: ✅ SUCCEEDED    Duration: 14s                   │
│ Converge: 12 tasks, 3 changed                           │
│ Verify:   4 controls passed, 0 failed                   │
│ [View Full Log]                                         │
│                                                          │
│ ─── Active Containers ───────────────────────────────── │
│ iacgenie-sandbox-abc123-0  ubuntu:24.04  RUNNING  2m   │
│ iacgenie-sandbox-abc123-1  ubuntu:24.04  RUNNING  2m   │
│                                              [Teardown] │
└─────────────────────────────────────────────────────────────┘
```

### Verification Strategy

After sandbox converge completes, run tool-specific verification:

| Tool | Verify Command | Output Parsing | Pass Criteria |
|---|---|---|---|
| Ansible | `ansible-playbook verify.yml -i inventory.ini` or inline testinfra | JSON callback stats | `failures=0, unreachable=0` |
| Chef | `chef-client --why-run` (advisory) OR InSpec if BYO-mounted | Why-run log / JSON report | Exit 0 + no unexpected changes |
| Puppet | `bolt plan show --noop` or `puppet apply --noop` | JSON report (`--format json`) | `status: no-changes` or `noop => true` |

Results feed into the same `drift_events` table as Layer B (with `source='sandbox'` tag) so the drift inbox shows sandbox-vs-real divergence too.

---

## Feature 3: Drift Management for All 3 Tools

### What Already Exists

**Layer B adapters (`services/drift/cm_events.py`):**
- `classify_ansible(check_diff_output)` → normalized events with file-path addresses
- `classify_chef(inspec_json_or_whyrun_log)` → events with `control:<id>` or resource addresses; `advisory_only=True` for why-run
- `classify_puppet(bolt_noop_or_facts)` → events with `Type[Title]` addresses; facts as `fact:<dotted.name>`
- `compute_fact_delta(old_facts, new_facts)` → fact-change events
- `record_events_for_cm_run(adapter, run_row)` → writes to `drift_events` table
- `normalize_completed_verify_run(adapter, run_row)` → the hook called by `cm_runner._normalize_verify_drift()`
- `maybe_track_facts()` / `latest_fact_snapshot()` → opt-in fact memory

**Schema (migrations 034, 038):**
- `drift_events.source` ∈ `{tofu_sandbox, ansible, chef, puppet}`
- `drift_events.advisory_only BOOLEAN NOT NULL DEFAULT FALSE`
- `drift_scans.layer` ∈ `{a, b}`, `drift_scans.tool` ∈ `{ansible, chef, puppet}`
- `cm_fact_snapshots` table for baseline comparison
- Index `idx_drift_events_source` for efficient filtering

**Drift notifier (`services/drift/notifier.py`):**
- Fans events out to: in-app notifications, email (SMTP2GO), webhook, Slack (Block Kit), Teams (MessageCard)
- Severity flooring + cooldown gate shared across all channels

**Drift scheduler (`services/drift/scheduler.py`):**
- Has `SCAN_LAYER_B = "b"` constant and Layer B scan path
- BUT: `"layer_b": False` is hardcoded — **Layer B is disabled**

### What's Missing

1. **Enable Layer B in the scheduler** — flip the flag, wire it to read `projects.cm_drift_enabled`
2. **Scheduled CM verify runs** — the scheduler must trigger `POST /api/cm/{project_id}/verify` on interval for projects with drift enabled
3. **CM drift inbox UI** — frontend page showing Layer B events filtered by source/tool
4. **Remediation workflow** — "re-converge this node" button that triggers a targeted CM run
5. **Fact snapshot scheduling** — periodic fact collection for delta detection (puppet/facter, ohai, ansible gathered_facts)

### Design: Enabled Layer B Pipeline

```
                    ┌──────────────────────┐
                    │  Drift Scheduler     │
                    │  (Celery Beat)       │
                    │                      │
                    │  Every N minutes:    │
                    │  SELECT projects     │
                    │  WHERE cm_drift_     │
                    │  enabled = TRUE      │
                    └──────────┬───────────┘
                               │
                    ┌──────────▼───────────┐
                    │  For each project:   │
                    │  Trigger CM verify   │
                    │  run (kind='verify') │
                    │  via cm_runner       │
                    └──────────┬───────────┘
                               │
                    ┌──────────▼───────────┐
                    │  cm_runner executes: │
                    │  ansible --check     │
                    │  chef --why-run      │
                    │  puppet --noop       │
                    └──────────┬───────────┘
                               │
                    ┌──────────▼───────────┐
                    │  _normalize_verify_  │
                    │  drift() hook fires   │
                    │  → cm_events          │
                    │    classify_*()       │
                    │  → record_events_     │
                    │    for_cm_run()       │
                    └──────────┬───────────┘
                               │
                    ┌──────────▼───────────┐
                    │  drift_events rows   │
                    │  written with:       │
                    │  source=tool_name    │
                    │  layer=b             │
                    │  advisory_only=T/F   │
                    └──────────┬───────────┘
                               │
                    ┌──────────▼───────────┐
                    │  Drift Notifier      │
                    │  dispatch_drift_     │
                    │  alerts()            │
                    │  → in-app / email /  │
                    │    slack / teams     │
                    └──────────────────────┘
```

### Scheduler Changes

In `services/drift/scheduler.py`:

```python
# Change from:
LAYER_CONFIG = {
    "layer_a": True,
    "layer_b": False,  # ← currently disabled
}

# To:
async def _get_layer_b_projects():
    """Projects with CM drift enabled."""
    sql = """
        SELECT id, cm_tool, cm_drift_interval_minutes 
        FROM projects 
        WHERE cm_drift_enabled = TRUE 
          AND cm_tool != 'none'
    """
    return await adapter.execute_query(sql)

async def schedule_layer_b_scans():
    """Trigger verify runs for all CM-drift-enabled projects."""
    projects = await _get_layer_b_projects()
    for proj in projects:
        # Respect per-project interval
        # Enqueue Celery task: run_cm_verify(project_id=proj.id)
        ...
```

### CM Drift Inbox UI

New page: `/projects/:id/drift` or a tab within the project dashboard.

```
┌─────────────────────────────────────────────────────────┐
│ Configuration Drift                          [⟳ Refresh] │
│                                                          │
│ Tool: Ansible · Last scan: 2026-12-18 03:00 UTC        │
│ Status: ⚠️ 3 hosts drifted                              │
│                                                          │
│ ─── Findings ─────────────────────────────────────────── │
│                                                          │
│ 🔴 HIGH  /etc/nginx/nginx.conf                          │
│   Host: web01.example.com                               │
│   Detected: 2026-12-18 03:00                            │
│   Diff: worker_processes changed from 4 to auto         │
│   [Re-converge] [Accept] [Ignore]                       │
│                                                          │
│ 🟡 MEDIUM  package[htop]                                │
│   Host: web02.example.com                               │
│   Detected: 2026-12-18 03:00                            │
│   Detail: version 2.0.2 → 2.1.0 available               │
│   [Re-converge] [Accept] [Ignore]                       │
│                                                          │
│ ℹ️ ADVISORY  fact:os.version                             │
│   Host: web03.example.com                               │
│   Detail: Ubuntu 22.04 → 24.04 (kernel upgrade)         │
│   [Acknowledge]                                         │
│                                                          │
│ ─── Trend ────────────────────────────────────────────── │
│ [Sparkline: drift count over last 30 days]              │
│                                                          │
│ ─── Scan History ─────────────────────────────────────── │
│ 2026-12-18 03:00  3 drifts  [View Report]               │
│ 2026-12-17 03:00  1 drift   [View Report]               │
│ 2026-12-16 03:00  0 drifts  [View Report]               │
└─────────────────────────────────────────────────────────────┘
```

### Remediation Workflow

Each finding offers three actions:

| Action | What happens | Backend call |
|---|---|---|
| **Re-converge** | Triggers a targeted CM run for just that host/resource | `POST /api/cm/{project_id}/runs` with `{"kind":"converge", "limit_host":"web01.example.com"}` |
| **Accept** | Marks the drift as acknowledged/waived; stores waiver with expiry | `PATCH /api/drift/events/{event_id}` with `{"status":"waived", "waiver_expiry":"..."}` |
| **Ignore** | Dismisses without waiver (no re-alert for this event) | `PATCH /api/drift/events/{event_id}` with `{"status":"dismissed"}` |

Waivers follow the Chef InSpec pattern: justification text + expiry date. Expired waivers re-surface as new findings.

### Fact Snapshot Scheduling

For tools that expose system facts (puppet/facter, ohai, ansible gathered_facts):

- After each verify run, `maybe_track_facts()` stores a snapshot in `cm_fact_snapshots`
- Next scan compares against latest snapshot via `compute_fact_delta()`
- Fact changes produce events with address `fact:<dotted.name>` and severity based on change magnitude
- Opt-in per project (checkbox in settings: "Track system fact changes")

### Per-Tool Drift Mechanism Summary

| Tool | Drift Probe | Evidence Quality | Address Format | Fact Source |
|---|---|---|---|---|
| Ansible | `ansible-playbook --check --diff` | PROVEN (compares live state) | File paths (`/etc/nginx/nginx.conf`), host aggregates (`host:web01`) | `gathered_facts` via setup module |
| Chef (InSpec) | `inspec exec profiles` | PROVEN (assertions against live) | `control:<control-id>` | Ohai via chef-client |
| Chef (why-run) | `chef-client --why-run` | ADVISORY (announces intent, measures nothing) | Resource strings (`package[htop]`) | Ohai |
| Puppet (Bolt noop) | `bolt plan show --noop` | PROVEN (catalog compile vs live) | `Type[Title]` (`File[/etc/motd]`) | Facter via Bolt |
| Puppet (facts) | `fetch_puppetdb_facts()` | PROVEN (PuppetDB query) | `fact:<dotted.name>` | PuppetDB |

The `advisory_only` flag ensures the UI ranks proven divergence above predictions — exactly as `cm_events.py` already implements.

---

## Deployment Plan

### Phase 1: Settings Extension (Week 1)
- Migration 056: add `cm_sim_enabled`, `cm_sim_profile`, `cm_drift_enabled`, `cm_drift_interval_minutes`, `cm_drift_channels` to `projects`
- Extend `CmSettingsPanel.tsx` with sandbox + drift sections
- Extend `PUT /api/projects/{id}` to accept new fields
- Tests: unit test for new columns, integration test for settings round-trip

### Phase 2: CM Sandbox Core (Weeks 2-3)
- New `services/cm_sim_profiles.py` with 3 profiles
- Extend `cm_runner.py` with `spawn_node_containers()` / `teardown_node_containers()`
- New API endpoints under `routers/cm.py`: sandbox deploy/status/teardown
- Container images: pre-build `iacgenie-sandbox-target` (Ubuntu 24.04 + Python + SSH for Bolt)
- Tests: E2E sandbox lifecycle per tool (create → converge → verify → destroy)

### Phase 3: Sandbox UI (Week 3-4)
- Sandbox panel component in project detail
- WebSocket log streaming (reuse tofu WS pattern)
- Active container list with teardown buttons
- Last-run summary card

### Phase 4: Drift Layer B Enablement (Week 4-5)
- Flip `layer_b: True` in scheduler config (gated by `cm_drift_enabled`)
- Wire scheduler to enqueue per-project verify runs at configured intervals
- Add `POST /api/cm/{project_id}/verify` batch trigger for scheduler
- Tests: scheduler fires verify for enabled projects, skips disabled ones

### Phase 5: Drift Inbox UI + Remediation (Week 5-6)
- Drift events page filtered by `source IN ('ansible','chef','puppet')`
- Finding cards with severity badges + advisory/proven distinction
- Re-converge / Accept / Ignore actions
- Waiver model + expiry re-surfacing
- Trend sparkline (drift count over time)

### Phase 6: Integration + Polish (Week 6-7)
- Cross-link: sandbox results appear in drift inbox as `source='sandbox'`
- Notification routing: CM drift alerts respect per-project channel config
- Documentation: user guide for each tool's sandbox + drift behavior
- Performance: ensure scheduler doesn't block on slow CM runs (Celery async)

---

## Risk Register

| Risk | Mitigation |
|---|---|
| Chef pinned image lacks InSpec → can't do proven drift | Use why-run as advisory proxy; document limitation; offer BYO-mount path |
| Container-as-node doesn't match real EC2 behavior | Honest labeling: "SIMULATED" watermark; tfstate-mirror profile for real-state reading |
| Drift scan on large fleets times out | Per-project timeout + pagination; skip-and-log on timeout (never lose a verdict) |
| Fact snapshots grow unbounded | TTL-based GC (retain 90 days); configurable per project |
| Sandbox containers leak | Label-based teardown + cron sweeper for orphaned `iacgenie-sandbox-*` containers |

---

## Key Architectural Decisions

1. **Containers ARE the nodes** — not another emulator layer. CM tools converge against real OS; we just make the OS ephemeral. This gives HIGH fidelity without needing Floci-class emulation.

2. **Reuse existing Layer B infrastructure** — `cm_events.py` adapters, `drift_events` schema, notifier fan-out are already built. The gap is purely operational (enable scheduler + build UI).

3. **Advisory vs proven distinction is non-negotiable** — Chef why-run gets `advisory_only=True`; ansible check and puppet noop get `False`. The UI must visually separate them. This was designed into migration 038 and must be respected.

4. **Per-project election, not global** — Each project independently chooses its CM tool, sandbox mode, and drift settings. No cross-project coupling.

5. **No LLM in the deploy path** — Tool selection, sandbox profiles, and drift mechanisms are all deterministic. The LLM generates HCL and repairs errors; it never decides infrastructure topology or drift policy.

---

## References

- Existing source: `cm_runner.py`, `cm_events.py`, `cm_stage_agent.py`, `sim_profiles.py`, `drift/scheduler.py`, `drift/notifier.py`, `CmSettingsPanel.tsx`
- Molecule workflow: docs.ansible.com/projects/molecule/workflow (create/converge/verify/destroy sequence)
- Kitchen Dokken: kitchen.ci/docs/drivers/dokken (Docker-based Chef converge/verify)
- Bolt targets: help.puppet.com/bolt/current/topics/getting_started_with_bolt.htm (Docker containers as targets)
- Ansible drift detection: runbook.academy/courses/ansible/lessons/ansible-drift-detection-with-check-mode (--check --diff as drift detector, recap parsing, exit code caveat)
- Chef InSpec compliance: docs.chef.io/solutions/compliance (audit→correct→confirm→repeat cycle, waiver model)
- Existing IaCGenie docs: TOFU_VERIFY_LOOP_PLAN.md §6, GENERATOR_TOFU_FLOW_SPEC.md, FIX-CM-CHEF-CLI-GAP-REPORT.md