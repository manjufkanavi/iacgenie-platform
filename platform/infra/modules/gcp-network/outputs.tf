output "network_id" {
  description = "Numeric ID of the created VPC network."
  value       = google_compute_network.this.id
}

output "network_name" {
  description = "Short name of the created VPC network (pass to modules expecting a network name)."
  value       = google_compute_network.this.name
}

output "network_self_link" {
  description = "URI of the created VPC network (the form most downstream modules/resources expect)."
  value       = google_compute_network.this.self_link
}

output "subnets" {
  description = "Created subnets keyed by subnet_name, with the identifiers downstream modules (gcp-compute, gcp-gke) consume."
  value = {
    for name, s in google_compute_subnetwork.this : name => {
      id                       = s.id
      name                     = s.name
      region                   = s.region
      self_link                = s.self_link
      ip_cidr_range            = s.ip_cidr_range
      private_ip_google_access = s.private_ip_google_access
    }
  }
}

output "subnet_self_links" {
  description = "Subnet URIs keyed by subnet_name — shorthand for wiring gcp-compute/gcp-gke subnetwork inputs."
  value       = { for name, s in google_compute_subnetwork.this : name => s.self_link }
}

output "firewall_rule_names" {
  description = "Names of every firewall rule this module created (built-ins plus caller-supplied custom rules)."
  value = concat(
    google_compute_firewall.allow_internal[*].name,
    google_compute_firewall.allow_lb_health_checks[*].name,
    [for r in google_compute_firewall.custom : r.name],
  )
}
