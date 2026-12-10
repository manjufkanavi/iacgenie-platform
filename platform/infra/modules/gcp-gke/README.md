# gcp-gke

GA GCP Terraform module: optional GKE cluster with managed node pools. Part of
the P5.2 GCP module set (supersedes the historic skeleton `modules/gke-cluster`,
which stays in place for the root `platform/infra` composition until callers migrate).

## Interface contract

| Input | Type | Required | Notes |
|-------|------|----------|-------|
| `project_id` | string | yes | Validated GCP project ID. |
| `name` | string | yes | ≤ 40 chars (GKE ceiling), lowercase RFC-1035. |
| `region` / `zonal` / `zone` | string/bool/string | no | Regional default; `zone` enforced when `zonal = true`. |
| `network` / `subnetwork` | string | yes | From `gcp-network` outputs; subnet should carry pod/service secondary ranges. |
| `node_locations` | list(string) | no | Extra zones for zonal control planes. |
| `release_channel` | string | no | `REGULAR` default; UNSPECIFIED/RAPID/STABLE allowed. |
| `workload_identity_enabled` | bool | no | `true`. |
| `enable_shielded_nodes` | bool | no | `true`. |
| `vertical_pod_autoscaling_enabled` | bool | no | `true`. |
| `deletion_protection` | bool | no | `false` — destroy-friendly by default; flip for prod knowingly. |
| `remove_default_node_pool` | bool | no | `true`; `initial_node_count` only matters when false. |
| `enable_private_nodes` / `enable_private_endpoint` | bool | no | `true` / `false`. Private modes REQUIRE `master_ipv4_cidr_block` (validated). |
| `master_global_access` | bool | no | `false`. |
| `authorized_networks` | list(object) | no | `{cidr_block, display_name?}` for the PUBLIC endpoint. |
| `default_machine_type` | string | no | `e2-standard-4`. |
| `node_pools` | map(object) | no | Per-pool machine/disk/image/spot/auto_repair/auto_upgrade/counts/autoscaling/labels/tags/scopes/SA/version. |
| `resource_labels` | map(string) | no | Cluster + node pool GCP labels; `managed-by=opentofu` stamped underneath. |

| Output | Shape | Consumers |
|--------|-------|-----------|
| `id` / `name` | string | inventories |
| `endpoint` | string | kubeconfig assembly |
| `ca_certificate` | string (**sensitive**) | kubeconfig assembly |
| `workload_identity_pool` | string | k8s SA annotation docs |
| `node_pools` | map(key => object(id, name, instance_group_url)) | scaling/observability |

## Usage

See [`examples/minimal`](examples/minimal). Pair with `gcp-network` (secondary
ranges on the subnet!) and grant node/pod identities via `gcp-iam`.

## Operational notes

- **VPC-native aliasing is forced** (`ip_allocation_policy {}`) — subnets without
  secondary ranges will be rejected by GKE at apply time.
- **Destroy-friendly ordering:** node pools depend on the cluster and are removed
  first; `deletion_protection = false` keeps `tofu destroy` unblocked out of the box.
- **Zonal pairing** (`zonal = true` implies `zone` set) is asserted as a plan-time
  `lifecycle.precondition` on the cluster resource, NOT as a variable validation:
  OpenTofu does not evaluate references to *other* variables inside `validation`
  blocks (the condition compiles and then silently passes), so a variable-level
  check would be decoration. Don't reintroduce one.
- Pure declarative HCL: no apply-time hooks, no remote-state reads.
