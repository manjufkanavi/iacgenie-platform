# gcp-storage

GA GCP Terraform module: Cloud Storage buckets with lifecycle governance.
Part of the P5.2 GCP module set.

## Interface contract

| Input | Type | Required | Notes |
|-------|------|----------|-------|
| `project_id` | string | yes | Validated GCP project ID. |
| `name_prefix` | string | yes | Final names are `<name_prefix>-<key>`; 2-40 chars keeps totals under the 63-char GCS ceiling. |
| `default_location` | string | no | `US` (dual-region) — any GCS location token. |
| `default_storage_class` | string | no | `STANDARD`; STANDARD/NEARLINE/COLDLINE/ARCHIVE/REGIONAL/DRA. |
| `buckets` | map(object) | yes | Logical key => per-bucket overrides (all optional): `location`, `storage_class`, `versioning_enabled`, `force_destroy`, `public_access_prevention`, `uniform_bucket_level_access`, `labels`, `lifecycle_rules`. |
| `labels` | map(string) | no | Baseline labels layered under per-bucket labels; module stamps `managed-by=opentofu`. |

### Security-forward defaults

- `uniform_bucket_level_access = true` (ACLs off, IAM only)
- `public_access_prevention = "enforced"` (override per bucket only with a reason)
- `versioning_enabled = true` (accidental-delete insurance)
- `force_destroy = false` (destroying a bucket WITH objects stays loud on purpose)

### Lifecycle rule encoding

```hcl
lifecycle_rules = [{
  action               = "DELETE"          # or SET_STORAGE_CLASS (+ storage_class)
  age_days             = 30                # any ONE trigger is required:
  # created_before     = "2026-01-01"
  # num_newer_versions = 5                 # noncurrent versions to prune
  # matches_prefix     = ["logs/"]
  # matches_suffix     = [".tmp"]
  # matches_storage_class = ["STANDARD"]
  # with_state         = "ANY_VERSION"     # LIVE | ARCHIVED | ANY_VERSION
}]
```

Validated at plan time: action ∈ {DELETE, SET_STORAGE_CLASS}, storage_class required
for SET_STORAGE_CLASS, at least one trigger condition, with_state within enum.

| Output | Shape | Consumers |
|--------|-------|-----------|
| `buckets` | map(key => object(id, name, url, self_link, location, storage_class)) | app config, CDN origins |
| `bucket_names` | list(string) | gcp-iam bucket bindings, runbooks |
| `bucket_urls` | map(key => gs://…) | convenience |

## Usage

See [`examples/minimal`](examples/minimal). Bind bucket-level IAM through the
`gcp-iam` module (or native `google_storage_bucket_iam_member` fed by
`bucket_names`).

## Operational notes

- Buckets are independent: no artificial ordering between them; `tofu destroy`
  removes empty buckets and refuses non-empty ones unless `force_destroy` was opted in.
- Pure declarative HCL: no apply-time hooks, no remote-state reads.
