# Optional AWS Config / EventBridge relay (F7.2)

**Status: OPT-IN.** Pull-based polling stays the IaCGenie default for continuous
monitoring. This relay is a near-real-time *augmentation*, not a replacement, and
skipping it costs latency and nothing else.

---

## 1. Why this is optional

IaCGenie monitors cloud accounts by reaching **out** to the provider APIs with
read-only credentials:

* no inbound port, no public IP, no VPN and no peering are required;
* it works behind a NAT gateway, inside a locked-down VPC, and in air-gapped
  estates where nothing may be initiated from outside;
* freshness is bounded by the poll interval (minutes to hours), which is ample
  for nearly everyone.

Some teams want findings **within seconds** — a bucket that just became public
should not wait for the next sweep. That is design 1(b) of
[`EVOLUTION-PLAN.md`](EVOLUTION-PLAN.md) §F7: a small stack in the **customer's**
AWS account watches AWS Config and **pushes** signed notifications to the
platform. The trade-off is honest and should be stated plainly: the platform must
expose an **HTTPS endpoint reachable from the customer account**, which reintroduces
the inbound-path requirement the pull model was designed to avoid. Decide
deliberately; do not discover it accidentally.

Nothing else changes if you enable it. Polling continues to run, and the pushed
events land in an append-only ledger (`aws_config_events`, created by the
`migrations/versions/*_aws_config_events.py` Alembic revision) that polling
never depended on.

---

## 2. Architecture

```
   ┌───────────────────────────── customer AWS account ─────────────────────────────┐
   │                                                                                 │
   │   AWS Config recorder                                                           │
   │   (all supported resource types)                                                │
   │            │                                                                    │
   │            ▼                                                                    │
   │   EventBridge default bus                                                       │
   │     detail-type: "Config Configuration Item Change"    <- drift signal          │
   │     detail-type: "Config Rules Compliance Change"      <- policy signal         │
   │            │  (RetryPolicy: 2 attempts, bisect on retry)                        │
   │            ▼                                                                    │
   │   RelayForwardFunction  (Python 3.12, 128 MB, 10 s timeout)                     │
   │     · reads the shared secret from SSM Parameter Store (SecureString)           │
   │     · caches it in-process for ≤ 5 minutes                                      │
   │     · signs the body:  HMAC-SHA256(secret, ts + "." + body)                     │
   │            │                                                                    │
   └────────────┼────────────────────────────────────────────────────────────────────┘
                │  HTTPS POST  (TLS mandatory)
                ▼
   ┌────────────────────────────── IaCGenie platform ───────────────────────────────┐
   │   POST /api/monitoring/webhooks/aws-config                                     │
   │     1. relay armed?            (else 503 RELAY_NOT_CONFIGURED)                 │
   │     2. verify HMAC + window    (else 401 <code>)                               │
   │     3. parse envelope          (else 400 INVALID_ENVELOPE)                     │
   │     4. store, deduped by SHA-256 fingerprint of the raw body                   │
   │        (storage fault => 503 STORAGE_UNAVAILABLE, EventBridge retries)         │
   └────────────────────────────────────────────────────────────────────────────────┘
```

Files that matter:

| Concern | Location |
| --- | --- |
| Platform ingestion + status + template routes | `platform/backend/routers/monitoring_webhooks.py` |
| Signature, parsing, storage, status logic | `platform/backend/services/aws_config_relay.py` |
| Ledger table | `platform/backend/migrations/versions/020_aws_config_events.py` |
| Customer stack (downloadable) | `platform/backend/templates/cfn/aws_config_relay.yaml` |
| Lambda source of truth | `platform/backend/templates/cfn/lambda_forwarder.py` |
| Blob regenerator | `platform/backend/scripts/gen_cfn_lambda_zip.py` |
| End-to-end test sender | `platform/backend/scripts/send_test_aws_config_event.py` |

> The ingestion router is `routers/monitoring_webhooks.py`. It shares the
> `/api/monitoring` URL prefix with the F7.1 schedules router
> (`routers/monitoring.py`) — two modules, one prefix, disjoint paths. They stay
> separate on purpose: the webhook authenticates machines by signature while the
> schedules API authenticates humans by JWT, and merging them invites someone to
> hang a session dependency on a route no browser ever calls.

---

## 3. Setup walkthrough

Everything below assumes `cd platform/backend` and the project virtualenv
(`.venv/bin/python`).

1. **Generate a secret** (≥ 16 characters; 32 bytes of entropy is plenty):

   ```bash
   openssl rand -hex 32
   ```

2. **Store it in the CUSTOMER account** as an SSM Parameter Store `SecureString`:

   ```bash
   aws ssm put-parameter \
     --name /iacgenie/webhook-secret \
     --type SecureString \
     --value '<the secret from step 1>'
   ```

3. **Give the PLATFORM the same value.** The backend reads it from the environment
   variable `AWS_CONFIG_WEBHOOK_SECRET` (see `services/aws_config_relay.py`).
   Provision it wherever this deployment provisions its other backend secrets —
   the `platform/backend/.env` / `.env.example` pair for a source checkout, or the
   `environments/<env>/.env` file interpolated by the Compose stack under
   `infra/docker-compose/` for a VM/container deployment — then restart the backend
   so workers pick it up. Treat it like `JWT_SECRET` or `POSTGRES_PASSWORD`: a
   credential, never a config knob, and never committed.

4. **Download the CloudFormation template** — either as an owner/admin:

   ```
   GET /api/monitoring/webhooks/aws-config/template
   ```

   …or straight from the repository at
   `platform/backend/templates/cfn/aws_config_relay.yaml`.

5. **Deploy it into the customer account:**

   ```bash
   aws cloudformation deploy \
     --template-file iacgenie-aws-config-relay.yaml \
     --stack-name iacgenie-config-relay \
     --parameter-overrides \
       WebhookUrl=https://platform.example.com/api/monitoring/webhooks/aws-config \
       WebhookSecretParameterName=/iacgenie/webhook-secret \
       DeploySampleRules=true
   ```

   Append `?project_id=<uuid>` to `WebhookUrl` to attribute every event to one
   project. `DeploySampleRules=false` skips the four starter Config rules (you
   should eventually bring your own rule set).

6. **Verify the contract end to end** before blaming AWS for anything:

   ```bash
   .venv/bin/python scripts/send_test_aws_config_event.py \
     --url https://platform.example.com/api/monitoring/webhooks/aws-config \
     --secret ***
   ```

   It posts a realistic `Config Rules Compliance Change` envelope (the
   `encrypted-volumes` rule turning `NON_COMPLIANT` on `vol-0didactic123456789`)
   using the platform's own signer, prints the HTTP status and body, and exits
   non-zero on failure. Add `--project-id <uuid>` or `--event-file <json>` as needed.

7. **Watch the feed:**

   ```
   GET /api/monitoring/webhooks/aws-config/status      (owner/admin)
   ```

   Returns `configured`, `total_events`, `distinct_resources`, `last_event_at`,
   plus the template endpoint, this document's path and the replay window.

---

## 4. Signature contract

One canonical formulation is implemented in
`services/aws_config_relay.py::sign_payload` / `verify_webhook_request` and used
unchanged by the Lambda, the test sender and the tests — signer and verifier
cannot drift apart.

| Element | Value |
| --- | --- |
| Algorithm | HMAC-SHA256 |
| Key | the shared secret (UTF-8) |
| Signed input | `ascii(timestamp) + "." + raw_body_bytes` |
| Encoding of the digest | lowercase hex |
| `X-IaCGenie-Timestamp` | unix epoch **seconds**, decimal string |
| `X-IaCGenie-Signature` | `sha256=<hex>` (the `sha256=` prefix is mandatory) |
| Replay window | ±300 seconds (`REPLAY_WINDOW_SECONDS`), checked symmetrically |
| Comparison | `hmac.compare_digest` — constant time, never `==` |
| Minimum secret length | 16 characters; shorter ⇒ relay reports itself unconfigured |

Header names are matched case-insensitively. Because the timestamp is inside the
signed material, an attacker cannot recycle a captured request with a fresher
clock.

---

## 5. Failure modes

| HTTP | `code` | Meaning | Remedy |
| --- | --- | --- | --- |
| 401 | `MISSING_SIGNATURE_HEADERS` | Neither/one of the two headers present | Send both; check no proxy strips custom headers |
| 401 | `BAD_SIGNATURE_FORMAT` | Digest missing the `sha256=` prefix or not hex | Emit lowercase hex behind the prefix |
| 401 | `TIMESTAMP_OUT_OF_WINDOW` | Timestamp > 300 s from server time | Sync NTP on both sides; resend |
| 401 | `SIGNATURE_MISMATCH` | Digest does not match the bytes received | The two sides hold different secrets, or a proxy rewrote the body |
| 400 | `INVALID_ENVELOPE` | Body is not a JSON object | Fix the sender's serialiser; retrying will not help |
| 503 | `RELAY_NOT_CONFIGURED` | `AWS_CONFIG_WEBHOOK_SECRET` unset or < 16 chars | Set it and restart the backend |
| 503 | `STORAGE_UNAVAILABLE` | Database missing/unwritable | Restore the database — **EventBridge retries**, so deliveries drain once it is back |
| 500 | `TEMPLATE_MISSING` | Template not installed in this deployment | Take it from the repository path above |

The 503s are deliberate: acknowledging an event we could not durably store would
delete a finding silently. EventBridge's retry policy (2 attempts with bisecting,
plus any DLQ you attach) is the safety net.

---

## 6. Rotating the secret

1. Update the SSM `SecureString` in the customer account (`aws ssm put-parameter
   --overwrite`).
2. The Lambda caches the value for `CACHE_TTL_SECONDS` (default 300 s), so
   propagation takes **at most five minutes**; force it sooner by bumping the
   function (a redeploy clears the warm container cache).
3. Set the new value in `AWS_CONFIG_WEBHOOK_SECRET` on the platform and restart
   the backend. Between steps 2 and 3 both sides disagree, so deliveries answer
   401 `SIGNATURE_MISMATCH` and EventBridge retries — rotate during a quiet period
   and expect a short burst of retries, not lost events.

Never log, echo or persist the secret. Rows record `signature_scheme` and the
payload; keys never appear in a database column or a log line.

---

## 7. Cost and footprint

* **AWS Config** bills per recorded configuration item and per recorded change —
  the dominant cost, and small for a modest account.
* **EventBridge** ≈ US$1.00 per million custom events delivered; a Config feed
  rarely approaches that.
* **Lambda**: 128 MB, sub-second invocations — absorbed by the free tier, treat as
  negligible.
* **Footprint created**: 1 configuration recorder, up to 4 managed Config rules
  (`DeploySampleRules=false` creates none), 1 EventBridge rule, 1 Lambda function,
  2 IAM roles, 1 log group retained 14 days.
* **Deliberately omitted**: an `AWS::Config::DeliveryChannel`. Consumption flows
  through EventBridge; the optional S3/SNS snapshot export widens both footprint
  and bill without improving freshness.

---

## 8. Security notes

* **TLS is mandatory.** The Lambda refuses a non-`https` `WEBHOOK_URL`; signing a
  payload in cleartext would hand the signature basis to anyone on the path.
* **The template carries no secret** — only the *name* of the SSM parameter.
* **Least privilege.** The forwarder's role permits `logs:CreateLogStream`,
  `logs:PutLogEvents` on its own log group and `ssm:GetParameter` on that one
  parameter. It cannot enumerate or modify anything in your account.
* **Replay window** bounds the useful life of a captured request to five minutes.
* **Unsigned bodies are inert**: rejected before parsing, storing or logging.
* **Dedupe** uses the SHA-256 fingerprint of the raw body, so redeliveries do not
  duplicate the ledger.
* **The four sample Config rules are conversation starters**, not a compliance
  programme. Curate rules for your estate and set `DeploySampleRules=false`.
* **Ledger growth**: `aws_config_events` is append-only by design (nothing updates
  or deletes rows). Plan archival/pruning at your own retention horizon; the
  platform never prunes on your behalf.
