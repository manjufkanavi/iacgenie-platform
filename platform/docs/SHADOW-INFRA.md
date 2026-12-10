# Layer-B shadow-infrastructure detection (F2.9)

**Status: OPT-IN, OFF BY DEFAULT.** `monitoring_schedules.layers_enabled.layer_b`
ships `false` (migration 021), so nothing in this document happens until an
operator switches it on per project. Skipping it costs one capability and nothing
else: Layer A drift detection and the F7.2 AWS Config relay are unaffected.

---

## 1. The question it answers

Layer A replans a workspace and diffs the answer: *"did anything I declared
change?"* It is structurally incapable of asking the other question -

> **"What is running in my account that nobody declared?"**

`tofu plan` only speaks about resources that are **in state**. A security group
clicked into existence in the console, a bucket created during a break-fix
experiment, an IAM user issued by a colleague: none of them appear in a plan, ever.
They are **shadow infrastructure**, and they are exactly where breaches start.

F2.9 closes that hole by **pulling** the AWS Config inventory and correlating it
against `state_addresses` (migration 036, F2.6) - the dictionary that maps tofu
addresses to cloud ids and ARNs.

### Pull, not push

[`AWS_CONFIG_RELAY.md`](AWS_CONFIG_RELAY.md) (F7.2) already ingests Config events
**pushed** from a customer-account Lambda. That feed fires on *change*, so a
resource created six months ago and never touched since never appears in it. A
complete baseline requires a **pull**. The two are complementary:

| | F7.2 relay (push) | F2.9 detector (pull) |
|---|---|---|
| Trigger | Config event, seconds | Scheduled scan / API call |
| Sees | Things that CHANGED | Everything that EXISTS |
| Writes | `aws_config_events` | `drift_events` (`source = 'aws_config'`) |
| Inbound path needed | Yes (signed HTTPS) | No - outbound only |

Neither replaces the other, and an installation that ignores both loses nothing
but awareness.

---

## 2. How a scan runs

```
   POST /api/drift/shadow-infra/scan        celery beat (hourly, layer_b projects)
                    │                                     │
                    └────────────► celery_worker.shadow_infra_detect ◄────┘
                                              │
                     ┌────────────────────────┴─────────────────────────┐
                     │ discover_shadow_resources()                      │
                     │   1. INSERT shadow_infra_snapshots (status=running)│
                     │   2. config:ListDiscoveredResources (paginated)   │
                     │   3. SELECT cloud_id, arn FROM state_addresses    │
                     │   4. partition → matched / SHADOW                 │
                     │   5. UPDATE snapshot (completed + counters)       │
                     ├────────────────────────┬─────────────────────────┤
                     │ reconcile_shadow_findings()                      │
                     │   re-correlate, dedupe, INSERT drift_events      │
                     │   (source='aws_config', severity='high',         │
                     │    resource_address=NULL, scan_id=snapshot id)   │
                     └──────────────────────────────────────────────────┘
                                       ▼
                              Drift Inbox (F2.8) ▸ triage
```

Findings land in the **same** `drift_events` table every other producer writes, so
triage, alerting and the remediation loop already understand them.

---

## 3. Enabling it

1. Apply migrations (`shadow_infra_snapshots` arrives with revision **040**).
2. Grant read-only Config permissions (below).
3. Turn the layer on for a project:
   `PUT /api/monitoring/schedules/{project_id}` with
   `{"layers_enabled": {"layer_a": true, "layer_b": true, "cm": false}}`.
4. Trigger a first scan manually and READ the result before trusting the beat:
   `POST /api/drift/shadow-infra/scan` with `{"workspace_id": "<sandbox>"}`, or
   the demo script in §6.

### IAM policy (minimum)

```json
{
  "Version": "2012-10-17",
  "Statement": [{
    "Effect": "Allow",
    "Action": [
      "config:ListDiscoveredResources",
      "config:GetResourceConfigurationTimeline",
      "config:DescribeAggregators"
    ],
    "Resource": "*"
  }]
}
```

The platform **never writes to AWS**. No tag edits, no recorder toggles, no
cleanup of what it finds - detecting shadow infrastructure is not a licence to
mutate the account that owns it.

### Credentials ladder

| Option | When | Notes |
|---|---|---|
| **1. Platform-wide env vars** *(shipped)* | SaaS / single tenant | `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` / `AWS_DEFAULT_REGION` |
| 2. Per-project role | Enterprise | `cloud_credentials` (migration 013) + STS `AssumeRole`; needs a `credential_profile_id` on the scan request |
| 3. Instance profile / IRSA | Production on ECS/EKS | Preferred: zero secrets in the environment |

Absent credentials degrade gracefully: the scan reports `total_found = 0` and a
warning instead of failing the worker.

---

## 4. Configuration

```bash
# Optional feature - see platform/backend/.env.example for the annotated block.
AWS_ACCESS_KEY_ID=
AWS_SECRET_ACCESS_KEY=
AWS_DEFAULT_REGION=us-east-1

SHADOW_INFRA_MAX_RESULTS_PER_PAGE=500   # page size; clamped 1..1000
SHADOW_INFRA_TIMEOUT_SECONDS=300        # whole-scan budget; clamped 5..3600
```

Hard ceilings (not tunable): 5000 resources per scan, 40 pages per type, 12
regions and 25 resource types per request. Truncation is logged, never hidden.

---

## 5. API

| Method · Path | Purpose |
|---|---|
| `POST /api/drift/shadow-infra/scan` | Queue a scan → `202 {"queued": true, "snapshot_id": …, "queue": "drift"}` |
| `GET /api/drift/shadow-infra/history?workspace_id=&limit=&offset=` | Past scans (trend line + debugging) |

Findings themselves are read from the existing inbox:
`GET /api/drift/events?source=aws_config&severity=high`.

---

## 6. Demo script

```bash
cd platform/backend
.venv/bin/python scripts/run_shadow_detection_demo.py --workspace-id sess-42f1
```

Prints reported / declared / shadow counts and a table of shadow resources.
**Dry run by default** - add `--persist` to file them as drift events, `--csv
PATH` for the spreadsheet review, `--region` / `--resource-type` (repeatable) to
widen the net.

---

## 7. Troubleshooting

| Symptom | Meaning | Fix |
|---|---|---|
| `total_found = 0` on an account that clearly has resources | Credentials missing/unauthorized, or Config recorder off in that region | Check the credential chain; confirm AWS Config is RECORDING in the region being pulled |
| `error = state_correlation_unavailable` | `state_addresses` could not be read (table unmigrated, DB down) | **By design nothing is reported.** Apply migration 036/refresh state, then re-scan |
| Thousands of events on the first scan | Expected for a brownfield estate - the sandbox declares little | Triage in bulk, then narrow `resource_types` per project |
| Scan stuck in `running` forever | Worker died mid-scan | The row is the evidence; re-trigger. `GET /shadow-infra/history` lists them |
| `ThrottlingException` warnings | Account hitting Config API quotas | Reduce `SHADOW_INFRA_MAX_RESULTS_PER_PAGE`, spread regions, or raise the scan interval |
| A resource is reported although it IS in state | State was never refreshed, or the provider recorded neither id nor ARN | Refresh state (F2.6 correlation), or ack/snooze the event |

### The one rule worth remembering

When the platform **cannot read** what is declared, it reports **nothing** rather
than calling the whole estate shadow. A detector that cries wolf once is ignored
forever, and an ignored detector is worse than no detector.
