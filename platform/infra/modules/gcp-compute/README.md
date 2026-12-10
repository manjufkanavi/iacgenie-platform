# gcp-compute

GA GCP Terraform module: a reusable Compute Engine **instance template** plus
**regional managed instance groups** fanned out from it, with optional
singleton **standalone instances**. Part of the P5.2 GCP module set.

## Interface contract

| Input | Type | Required | Notes |
|-------|------|----------|-------|
| `project_id` | string | yes | Validated GCP project ID. |
| `name` | string | yes | <= 30 chars; template is `<name>-tmpl`, groups `<name>-<key>-mig` (<= 40 enforced). |
| `machine_type` | string | no | Default `e2-medium`. |
| `boot_image` | string | no | Overrides family/project when set. |
| `boot_image_project` / `boot_image_family` | string | no | Defaults `debian-cloud` / `debian-12`. |
| `boot_disk_size_gb` / `boot_disk_type` | number/string | no | `20` / `pd-balanced`; type restricted to pd-standard/pd-balanced/pd-ssd/hyperdisk-balanced. |
| `network_self_link` | string | yes | From `gcp-network.network_self_link`. |
| `subnetwork_self_link` | string | no | From `gcp-network.subnet_self_links[...]`. |
| `assign_external_ip` | bool | no | `true`; ephemeral PREMIUM egress IP on NIC 0. |
| `network_tags` | list(string) | no | Matched by `gcp-network` firewall `target_tags`. |
| `metadata` / `startup_script` | map/string | no | Guest customisation. |
| `service_account_email` | string | no | Null => project default compute SA; prefer a `gcp-iam` account. |
| `oauth_scopes` | list(string) | no | Default full cloud-platform scope. |
| `secure_boot` / `enable_vtpm` / `enable_integrity_monitoring` | bool | no | Shielded VM trio, all `true`. |
| `spot` | bool | no | Preemptible + no automatic restart. |
| `can_ip_forward` / `min_cpu_platform` | bool/string | no | Appliance/CPU pinning knobs. |
| `instance_groups` | map(object) | no | `{ key = { region, target_size, autoscaling? } }` — one regional MIG per entry. |
| `standalone_instances` | map(object) | no | `{ name = { zone, machine_type?, labels? } }` — singleton VMs. |
| `labels` | map(string) | no | Layered over `managed-by=opentofu`. |

| Output | Shape | Consumers |
|--------|-------|-----------|
| `instance_template_id/_name/_self_link` | string | external groups, launch templates elsewhere |
| `instance_groups` | map(key => object(name, region, self_link, target_size)) | runbooks, scaling dashboards |
| `standalone_instances` | map(name => object(id, name, zone, internal_ip, external_ip)) | inventories, smoke tests |

## Usage

See [`examples/minimal`](examples/minimal). Wire `network_self_link` /
`subnetwork_self_link` from the `gcp-network` module outputs; grant the
instance service account roles through the `gcp-iam` module.

## Operational notes

- **Destroy-friendly ordering:** MIGs `depends_on` the template; groups scale to
  zero cleanly and the template is replaced create-before-destroy.
- Entries with `autoscaling` get a dedicated `google_compute_autoscaler` (provider 7.x
  removed the legacy inline block); `target_size` seeds the initial replica count.
- Pure declarative HCL: no apply-time hooks, no remote-state reads.
