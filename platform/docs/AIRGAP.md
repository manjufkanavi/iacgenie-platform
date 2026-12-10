# Air-Gapped Installation Guide (EVOLUTION-PLAN F9.8)

Running IaCGenie on a host with **no outbound internet**? That is a supported
deployment, not a degradation. Images, migrations, licences and **price data**
all ship inside the signed bundle; the platform simply stops trying to reach the
outside world once you declare it disconnected.

Related: `platform/docs/LICENSING.md` (offline activation), `docs/RUNBOOK-upgrades.md`
(bundle upgrades), `scripts/bundle/README.md` (building a bundle).

---

## 1. Declare air-gap mode

```dotenv
# .env (compose) — or the environment of the backend + celery worker
AIRGAP_MODE=true
```

Truthy spellings: `1`, `true`, `yes`, `on` (case-insensitive). **Anything else —
including an empty value — leaves the platform online-capable**, so a typo never
silently disables price refreshes.

What the switch actually does:

| Component | Behaviour while `AIRGAP_MODE` is set |
|---|---|
| `services/pricing/sync.py::fetch_and_ingest` | **Refuses before opening a socket** and raises `AirGapModeEnabled` (a `PricingSyncError`). This is the pricing package's ONLY external-talk point. |
| `celery_worker.price_sync_daily` (daily beat) | Logs the refusal per service and keeps the previous snapshot — a schedule never crashes on it. |
| `POST /api/cost/pricing/refresh` | Answers **409 `AIRGAP_REFRESH_REFUSED`** and points at the import endpoint. |
| `POST /api/cost/pricing/import-snapshots` | **Still works** — importing is database work, and it *is* the offline refresh path. |
| `GET /api/cost/prices-status` | Publishes `freshness.air_gap`, dated stamps and a staleness verdict. |
| Operator-injected transport | An explicit `transport=` callable (your internal mirror) is honoured with a loud warning — that is your egress decision, not ours. |

> Setting the variable on the **worker** matters as much as on the API: the daily
> price sync executes in the Celery worker lane. `infra/docker-compose/docker-compose.base.yml`
> exports `AIRGAP_MODE` to both services.

---

## 2. What ships in the bundle

`build-bundle.sh` fills a `prices/` directory (covered by `SHA256SUMS` like
everything else) and summarises it in `manifest.json` under `"prices"`:

```json
"prices": {
  "mode": "database-export",          // database-export | bundled-seed | provided-file
  "file": "prices/price-snapshots.json",
  "kind": "iacgenie-price-snapshots",
  "schema_version": 1,
  "origin": "bundle 1.4.0 (a1b2c3d4e5f6)",
  "fetched_at": "2026-12-01T00:00:00+00:00",   // the DATA's currency
  "prices_as_of": "2026-12-01",
  "snapshots": 5, "terms": 25, "services": ["AmazonEC2", "..."]
}
```

Producer priority (each step falls through to the next):

1. `--prices-file <path>` — a curated/audited dataset you generated yourself.
2. **Live export** — `platform/backend/scripts/export_price_snapshots.py` reads
   `price_snapshots` + `price_terms` from a reachable database
   (`--database-url`, `$DATABASE_URL`, or `POSTGRES_*`).
3. **Bundled seed catalogue** — `--from-seed`, no database required. Clearly
   labelled `source: "seed"`: approximate public list prices for demos, **not
   billing truth**.
4. Skip — last resort, warned loudly; the platform then boots on its compiled-in
   catalogue.

Regenerate or inspect a document by hand:

```sh
cd platform/backend
# from a live installation (inside the container, or anywhere Postgres is reachable)
python3 scripts/export_price_snapshots.py --out /tmp/price-snapshots.json --region us-east-1
# curated fallback for a build host with no database
python3 scripts/export_price_snapshots.py --from-seed --stdout | jq '.counts'
# recover inside a built image
docker run --rm iacgenie-backend \
  python /app/scripts/export_price_snapshots.py --from-seed --stdout > prices/price-snapshots.json
```

The document is **versioned and self-describing** (`kind` + `schema_version` +
`fetched_at`). A loader meeting an unknown `schema_version` refuses the file
instead of half-importing it — upgrade the platform first.

---

## 3. Importing snapshots (the refresh procedure)

### While installing

```sh
./bundle.sh load                                   # images (+ prices, when the stack is up)
IACGENIE_ADMIN_TOKEN=<admin-jwt> ./bundle.sh import-prices
```

`bundle.sh import-prices` POSTs the document to the backend's admin endpoint:

```sh
curl -fsS -X POST "$BACKEND/api/cost/pricing/import-snapshots" \
     -H 'Content-Type: application/json' \
     -H "Authorization: Bearer $IACGENIE_ADMIN_TOKEN" \
     --data-binary @prices/price-snapshots.json
```

Answer (abridged):

```json
{"imported": 5, "skipped": [], "items": 25, "prices_as_of": "2026-12-01",
 "fetched_at": "2026-12-01T00:00:00+00:00", "persisted": true, "air_gap": true}
```

Semantics worth knowing:

* Snapshots are **immutable and versioned** — importing twice updates the same
  `(service, region, effective_date, source)` slice instead of duplicating it.
* `effective_date`, `source` and `checksum` are **preserved**, so an imported
  price never impersonates a fresh download.
* The document's `fetched_at` is restored as the snapshot's fetch stamp, which
  is what makes the staleness warning truthful months later.
* Entries that cannot be trusted (missing service/region, non-ISO date, zero
  terms) are **skipped with a reason**, never guessed at. A document that
  imports nothing is a `422`, not a silent success.

### Periodically, from a connected workstation

The usual rhythm for a disconnected estate:

1. On a machine WITH egress, refresh and export:
   ```sh
   curl -X POST "$BACKEND_ON_THE_BUILD_BOX/api/cost/pricing/refresh" -H "Authorization: Bearer $ADMIN_JWT" -d '{}'
   python3 scripts/export_price_snapshots.py --out price-snapshots-$(date +%F).json
   ```
   …or simply build a new release bundle, whose `prices/` is freshly exported.
2. Carry the file across the gap (your approved transfer process; it is covered
   by `SHA256SUMS` when it comes from a signed bundle).
3. Import it: `IACGENIE_ADMIN_TOKEN=<jwt> ./bundle.sh import-prices` (point
   `IACGENIE_BACKEND_URL` at the target stack if you run it remotely).
4. Confirm: `GET /api/cost/prices-status` → `freshness.prices_as_of` moved.

Recommended cadence: **monthly** (AWS list prices move slowly, but a year-old
snapshot eventually misleads a budget gate).

---

## 4. Staleness: how the platform tells the truth

`GET /api/cost/prices-status` answers with dated stamps, never vibes:

```json
"freshness": {
  "checked_at": "2026-12-10T08:51:37+00:00",
  "threshold_days": 30,
  "prices_as_of": "2026-12-01",        // OLDEST stamp in play (conservative)
  "newest_effective_date": "2026-12-12",
  "oldest_age_days": 9,
  "stale": false,                       // null when the stamps could not be read
  "stale_services": ["AmazonS3/eu-west-1 (95d)"],
  "per_service": [{"service_code": "AmazonEC2", "region": "us-east-1",
                   "effective_date": "2026-12-01", "fetched_at": "…", "age_days": 9}],
  "air_gap": true,
  "air_gap_note": "AIRGAP_MODE is set: external price fetches are DISABLED. …",
  "refresh_endpoint": "/api/cost/pricing/refresh"
}
```

Rules the UI and operators should respect:

* **Older than `PRICE_STALENESS_THRESHOLD_DAYS` (30) ⇒ `stale: true`** and a
  matching entry in `notes`. Show the date next to every dollar figure.
* **Mixed freshness is normal**: snapshots are per `(service, region)`. A total
  assembled from a fresh EC2 slice and a stale S3 slice is only as current as
  the stale one — that is why `prices_as_of` reports the OLDEST stamp.
* **Unknown ≠ zero.** Unpriceable resources stay `price_status: "unknown_price"`
  with `monthly_usd: null`; nothing in the pricing core converts an unknown into
  `$0`. A stale snapshot degrades confidence, it never manufactures precision.
* **Seed prices announce themselves** (`source: "seed"`, `prices_source` stamp):
  approximate list pricing for demos, never a negotiating position.

---

## 5. Verifying an air-gapped install

```sh
# 1. nothing tried to leave the building
docker compose logs iacgenie-backend | grep -i "price fetch refused" || true
# 2. prices are present and dated
curl -s -H "Authorization: Bearer $ADMIN_JWT" "$BACKEND/api/cost/prices-status" | jq '.freshness'
# 3. an estimate actually prices something (fail-closed otherwise)
curl -s -X POST "$BACKEND/api/cost/estimate" -H "Authorization: Bearer $ADMIN_JWT" \
     -H 'Content-Type: application/json' \
     -d '{"specs":[{"service":"AmazonEC2","region":"us-east-1","attributes":{"instance_type":"t3.micro"}}]}' \
     | jq '{total: .total_monthly_usd, coverage, prices_as_of, source}'
# 4. the refresh endpoint declines rather than sneaking egress
curl -s -o /dev/null -w '%{http_code}\n' -X POST "$BACKEND/api/cost/pricing/refresh" \
     -H "Authorization: Bearer $ADMIN_JWT" -d '{}'      # expect 409
```

Tests that pin this behaviour: `platform/backend/tests/unit/test_airgap_price_snapshots.py`
(export → import → resolver round trip, air-gap refusal, endpoint contracts).

---

## 6. Scope: what air-gap mode does NOT cover

`AIRGAP_MODE` governs the **pricing** subsystem — the only place in the platform
that fetches cloud price lists. It is not a firewall and does not disable:

* container image pulls (the bundle carries them; use `--pull never` / a mirror),
* Keycloak/OIDC, SMTP relays, OpenBao, MinIO — all internal services,
* LLM endpoints (point `model_configs.base_url` at your local vLLM/Ollama —
  see `platform/docs/LLM-HOSTING.md`; weights travel by your own transfer process
  and `scripts/download_models.sh --verify-only` proves them offline),
* cloud-provider API calls made by OpenTofu runs against real accounts.

Those are network-policy decisions for your egress proxy/firewall, and the
platform will fail loudly (never silently) when one of them is unreachable.
