output "instance_template_id" {
  description = "Fully qualified ID of the instance template."
  value       = google_compute_instance_template.this.id
}

output "instance_template_name" {
  description = "Name of the instance template (usable as a data-source key by other stacks)."
  value       = google_compute_instance_template.this.name
}

output "instance_template_self_link" {
  description = "Self link of the instance template — feed to third-party group/LT resources outside this module."
  value       = google_compute_instance_template.this.self_link
}

output "instance_groups" {
  description = "Regional managed instance groups keyed by their var.instance_groups key."
  value = {
    for k, g in google_compute_region_instance_group_manager.group : k => {
      name        = g.name
      region      = g.region
      self_link   = g.self_link
      target_size = g.target_size
    }
  }
}

output "standalone_instances" {
  description = "Standalone instances keyed by name, with the addressing facts runbooks need."
  value = {
    for k, i in google_compute_instance.standalone : k => {
      id          = i.id
      name        = i.name
      zone        = i.zone
      internal_ip = i.network_interface[0].network_ip
      external_ip = try(i.network_interface[0].access_config[0].nat_ip, null)
    }
  }
}
