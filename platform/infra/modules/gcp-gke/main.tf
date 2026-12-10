# gcp-gke — optional GKE cluster with managed node pools (P5.2).
#
# Contract highlights:
#   * VPC-native aliasing forced on (ip_allocation_policy {}) so pod/service IPs
#     come from the subnet's secondary ranges (pair with gcp-network).
#   * Private nodes by default; the master /28 peering CIDR is enforced by
#     variable validation whenever private mode is on.
#   * Default node pool removed; var.node_pools express the fleet with explicit
#     autoscaling/spot/upgrade stances.
#   * Destroy-friendly: deletion_protection defaults to false, node pools tear
#     down before the cluster (natural dependency order).

locals {
  resource_labels = merge({ "managed-by" = "opentofu" }, var.resource_labels)
  location        = var.zonal ? var.zone : var.region
}

resource "google_container_cluster" "this" {
  project     = var.project_id
  name        = var.name
  location    = local.location
  description = var.description

  network    = var.network
  subnetwork = var.subnetwork

  # VPC-native (alias IPs) is mandatory for private nodes and best practice
  # everywhere; forcing the empty policy block guarantees it.
  ip_allocation_policy {}

  remove_default_node_pool = var.remove_default_node_pool
  initial_node_count       = var.remove_default_node_pool ? 1 : var.initial_node_count
  node_locations           = var.zonal && length(var.node_locations) > 0 ? var.node_locations : null

  enable_shielded_nodes = var.enable_shielded_nodes
  deletion_protection   = var.deletion_protection
  resource_labels       = local.resource_labels

  release_channel {
    channel = var.release_channel
  }

  dynamic "workload_identity_config" {
    for_each = var.workload_identity_enabled ? [1] : []
    content {
      workload_pool = "${var.project_id}.svc.id.goog"
    }
  }

  dynamic "vertical_pod_autoscaling" {
    for_each = var.vertical_pod_autoscaling_enabled ? [1] : []
    content {
      enabled = true
    }
  }

  dynamic "private_cluster_config" {
    for_each = (var.enable_private_nodes || var.enable_private_endpoint) ? [1] : []
    content {
      enable_private_nodes    = var.enable_private_nodes
      enable_private_endpoint = var.enable_private_endpoint
      master_ipv4_cidr_block  = var.master_ipv4_cidr_block

      master_global_access_config {
        enabled = var.master_global_access
      }
    }
  }

  # Cross-variable invariants cannot live in variable validation (OpenTofu does
  # not evaluate references to OTHER variables there), so the zonal pairing is
  # asserted where both values meet: at plan time, before any API call.
  lifecycle {
    precondition {
      condition     = !var.zonal || var.zone != null
      error_message = "zone is required when zonal = true (a zonal control plane has no region to infer zones from)."
    }
  }

  dynamic "master_authorized_networks_config" {
    for_each = length(var.authorized_networks) > 0 ? [1] : []
    content {
      dynamic "cidr_blocks" {
        for_each = var.authorized_networks
        content {
          cidr_block   = cidr_blocks.value.cidr_block
          display_name = coalesce(cidr_blocks.value.display_name, cidr_blocks.value.cidr_block)
        }
      }
    }
  }
}

resource "google_container_node_pool" "pool" {
  for_each = var.node_pools

  project  = var.project_id
  cluster  = google_container_cluster.this.name
  name     = each.key
  location = local.location
  version  = each.value.version

  # Autoscaled pools seed at one node; fixed pools honour initial_count.
  initial_node_count = each.value.autoscaling != null ? 1 : coalesce(each.value.initial_count, 1)

  node_config {
    machine_type    = coalesce(each.value.machine_type, var.default_machine_type)
    disk_size_gb    = each.value.disk_size_gb
    disk_type       = each.value.disk_type
    image_type      = each.value.image_type
    spot            = each.value.spot
    oauth_scopes    = each.value.oauth_scopes
    service_account = each.value.service_account
    labels          = each.value.labels
    tags            = length(each.value.tags) > 0 ? each.value.tags : null
    resource_labels = local.resource_labels
  }

  management {
    auto_repair  = each.value.auto_repair
    auto_upgrade = each.value.auto_upgrade
  }

  dynamic "autoscaling" {
    for_each = each.value.autoscaling != null ? [each.value.autoscaling] : []
    content {
      min_node_count = autoscaling.value.min
      max_node_count = autoscaling.value.max
    }
  }

  depends_on = [google_container_cluster.this]
}
