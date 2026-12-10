# gcp-network

GA GCP Terraform module: custom-mode VPC, multi-region subnets (incl. VPC-native
secondary ranges) and a firewall baseline. Part of the P5.2 GCP module set that
parallels the generated AWS stacks; per EVOLUTION-PLAN F5 the interface is
"standardised names and output structures, vendor-native implementation".

## Interface contract

| Input | Type | Required | Notes |
|-------|------|----------|-------|
| `project_id` | string | yes | Validated GCP project ID. |
| `name` | string | yes | <= 30 chars; resources are `<name>-vpc`, `<name>-fw-*`. |
| `subnets` | list(object) | yes | Unique `subnet_name`s, parseable IPv4 `ip_cidr_range`, per-entry `region`, optional `secondary_ranges` (pod/svc alias ranges). |
| `routing_mode` | string | no | `GLOBAL` (default) or `REGIONAL`. |
| `delete_default_routes_on_create` | bool | no | `false`; irreversible opt-in. |
| `additional_internal_source_ranges` | list(string) | no | Peered/on-prem CIDRs trusted by the internal rule. |
| `enable_lb_health_check_firewall` | bool | no | `true`; allows GCP LB probe ranges. |
| `firewall_rules` | list(object) | no | Extra ALLOW/DENY rules, namespaced `<name>-<rule>`. |

| Output | Shape | Consumers |
|--------|-------|-----------|
| `network_id` / `network_name` / `network_self_link` | string | gcp-gke, gcp-compute, raw `google_*` resources |
| `subnets` | map(name => object) | inspection, generator summaries |
| `subnet_self_links` | map(name => uri) | gcp-compute, gcp-gke |
| `firewall_rule_names` | list(string) | audits/runbooks |

## Usage

See [`examples/minimal`](examples/minimal) — validate-only reference wiring.

```hcl
module "network" {
  source     = "../../modules/gcp-network"
  project_id = "my-project"
  name       = "prod"
  subnets = [
    { subnet_name = "prod-private-us-central1", ip_cidr_range = "10.0.1.0/24", region = "us-central1",
      secondary_ranges = { pods = ["10.20.0.0/16"], services = ["10.30.0.0/20"] } },
  ]
}
```

## Operational notes

- **Destroy-friendly ordering:** custom/built-in firewalls and subnets declare
  explicit `depends_on` on the network; `tofu destroy` tears down leaf-first.
- **Label note:** GCP networks, subnets and (as of provider 7.x) firewall rules do not
  carry GCP labels, so unlike the compute/storage siblings this module exposes no
  `labels` input — attribution travels in the `<name>-` stem and rule descriptions.
- **No apply-time magic:** the module is pure declarative HCL — nothing here
  shells out, reads remote state, or requires credentials at plan time.
- Supersedes the historic skeleton `modules/networking` (kept in place for
  compatibility with the root `platform/infra` composition until callers migrate).
