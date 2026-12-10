# gcp-network — VPC, subnets and firewall baseline (P5.2).
#
# Contract highlights:
#   * One custom-mode VPC per call, N subnets across any number of regions.
#   * Built-in, subnet-derived allow-internal + LB health-check rules so freshly
#     planned stacks are coherent without hand-written firewall boilerplate.
#   * Caller-supplied var.firewall_rules ride alongside the built-ins, namespaced
#     with the module's name stem.
#   * Destroy order is dependency-clean: custom/built-in firewalls -> subnets -> VPC.

locals {
  # Trusted sources for the internal rule: this module's own subnets plus anything
  # the operator declares as peered/on-prem space.
  internal_source_ranges = distinct(concat(
    [for s in var.subnets : s.ip_cidr_range],
    var.additional_internal_source_ranges,
  ))

  custom_rules_by_name = { for r in var.firewall_rules : r.name => r }
}

resource "google_compute_network" "this" {
  project                         = var.project_id
  name                            = "${var.name}-vpc"
  auto_create_subnetworks         = false
  routing_mode                    = var.routing_mode
  description                     = var.description
  delete_default_routes_on_create = var.delete_default_routes_on_create
}

resource "google_compute_subnetwork" "this" {
  for_each = { for s in var.subnets : s.subnet_name => s }

  project                  = var.project_id
  name                     = each.key
  region                   = each.value.region
  network                  = google_compute_network.this.id
  ip_cidr_range            = each.value.ip_cidr_range
  private_ip_google_access = each.value.private_ip_google_access
  description              = each.value.description

  dynamic "secondary_ip_range" {
    for_each = each.value.secondary_ranges
    content {
      range_name    = secondary_ip_range.key
      ip_cidr_range = secondary_ip_range.value
    }
  }

  depends_on = [google_compute_network.this]
}

resource "google_compute_firewall" "allow_internal" {
  count = length(local.internal_source_ranges) > 0 ? 1 : 0

  project     = var.project_id
  name        = "${var.name}-allow-internal"
  description = "Allow all traffic between addresses owned by this VPC (${join(", ", local.internal_source_ranges)}) and declared peer ranges."
  network     = google_compute_network.this.id
  direction   = "INGRESS"
  priority    = 1000

  allow {
    protocol = "all"
  }

  source_ranges = local.internal_source_ranges
}

resource "google_compute_firewall" "allow_lb_health_checks" {
  count = var.enable_lb_health_check_firewall ? 1 : 0

  project     = var.project_id
  name        = "${var.name}-allow-lb-health-checks"
  description = "Allow Google Cloud load balancer health checks and balancing traffic (TCP 80/443, ICMP)."
  network     = google_compute_network.this.id
  direction   = "INGRESS"
  priority    = 1000

  source_ranges = ["130.211.0.0/20", "35.191.0.0/16"]

  allow {
    protocol = "tcp"
    ports    = ["80", "443"]
  }

  allow {
    protocol = "icmp"
  }
}

resource "google_compute_firewall" "custom" {
  for_each = local.custom_rules_by_name

  project     = var.project_id
  name        = "${var.name}-${each.key}"
  description = each.value.description
  network     = google_compute_network.this.id
  direction   = each.value.direction
  priority    = each.value.priority

  dynamic "allow" {
    for_each = each.value.action == "ALLOW" ? [1] : []
    content {
      protocol = each.value.protocol
      ports    = length(each.value.ports) > 0 ? each.value.ports : null
    }
  }

  dynamic "deny" {
    for_each = each.value.action == "DENY" ? [1] : []
    content {
      protocol = each.value.protocol
      ports    = length(each.value.ports) > 0 ? each.value.ports : null
    }
  }

  source_ranges           = length(each.value.source_ranges) > 0 ? each.value.source_ranges : null
  destination_ranges      = length(each.value.destination_ranges) > 0 ? each.value.destination_ranges : null
  source_tags             = length(each.value.source_tags) > 0 ? each.value.source_tags : null
  source_service_accounts = length(each.value.source_service_accounts) > 0 ? each.value.source_service_accounts : null
  target_tags             = length(each.value.target_tags) > 0 ? each.value.target_tags : null
  target_service_accounts = length(each.value.target_service_accounts) > 0 ? each.value.target_service_accounts : null

  depends_on = [google_compute_network.this]
}
