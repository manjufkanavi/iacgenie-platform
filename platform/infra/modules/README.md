# Infra module catalog

Terraform/OpenTofu modules consumed by the IaCGenie generator and by hand-authored
root compositions (see `../main.tf`).

## GA GCP set (P5.2)

Vendor-current modules authored against `hashicorp/google ~> 7.0`, each with a
documented variable contract (description + type + validation per variable),
generator-consumable outputs, a validate-only `examples/minimal` wiring and
destroy-friendly dependency ordering. No apply-time code paths anywhere.

| Module | Covers | Headline outputs |
|--------|--------|------------------|
| [`gcp-network`](gcp-network/) | VPC, multi-region subnets (secondary ranges), firewall baseline | `network_self_link`, `subnet_self_links` |
| [`gcp-compute`](gcp-compute/) | Instance template, regional MIGs (+ autoscalers), standalone instances | `instance_template_self_link`, `instance_groups` |
| [`gcp-storage`](gcp-storage/) | GCS buckets, lifecycle rules, security-forward defaults | `buckets`, `bucket_names`, `bucket_urls` |
| [`gcp-iam`](gcp-iam/) | Service accounts, custom roles, project/WIF IAM bindings (no key files) | `service_account_emails`, `custom_roles` |
| [`gcp-gke`](gcp-gke/) | Optional GKE cluster, managed node pools, private-cluster posture | `endpoint`, `ca_certificate` (sensitive), `node_pools` |

Conventions (adapted from the generated AWS stacks' tagging contract):

- **Attribution labels**: modules stamp `managed-by=opentofu` under caller labels
  where the underlying GCP resources support labels (GCP labels are lowercase —
  the AWS-template `Project`/`ManagedBy` capitalisation does not translate).
- **Interface stability**: input/output NAMES are the contract; implementations
  stay vendor-native per EVOLUTION-PLAN F5 ("standardise the interface, not the
  implementation"). Future `modules/azure/` siblings must satisfy the same shapes.
- **Validation**: `tofu init -backend=false && tofu validate` passes for every
  module and every example (CI-shape check; no apply, no credentials).

## Validating locally

Every module and every `examples/minimal` wiring is **validate-only**: no
credentials, no backend, no state, no apply path anywhere in the set.

```bash
cd platform/infra/modules/gcp-network
tofu init -backend=false && tofu validate
```

The whole-set loop (same shape CI runs — `.github/workflows/tofu-gcp-modules.yml`):

```bash
for d in $(find platform/infra -path '*gcp*' -name '*.tf' -exec dirname {} \; | sort -u); do
  (cd "$d" && tofu init -backend=false -input=false && tofu validate) || echo "FAILED:$d"
done
```

First contact with a directory downloads ~120 MB of `hashicorp/google`. Give
OpenTofu a shared plugin cache and that becomes a local copy — either
`export TF_PLUGIN_CACHE_DIR=~/.cache/opentofu/plugin-cache` or a `~/.terraformrc`
holding `plugin_cache_dir = "<absolute path>"`. Afterwards a cold init costs
milliseconds instead of a minute.

Dependency lock files and `.terraform/` are gitignored on purpose: these are
library modules, so consumers (the root composition in `../main.tf`, the
generator) keep freedom to pin provider versions themselves.

## Legacy skeleton modules

`networking`, `cloud-sql`, `cloud-memory-store`, `artifact-registry`,
`gke-cluster` predate the GA set and remain wired into the root composition in
`../main.tf`. They are compatibility placeholders — new work targets the GA
modules above; migration of the root composition is a separate card.
