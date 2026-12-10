# gcp-compute — instance template + regional managed instance groups + optional
# standalone instances (P5.2).
#
# Contract highlights:
#   * Exactly one reusable google_compute_instance_template encodes the golden
#     image/disks/network/security posture; instance_groups fan it out into
#     regional MIGs (one per entry, destroy-ordered after the template).
#   * standalone_instances cover singleton workloads that must not churn with
#     rolling group updates.
#   * Spot vs regular scheduling is a single boolean; Shielded VM defaults on.

locals {
  labels = merge({ "managed-by" = "opentofu" }, var.labels)

  boot_image_ref = var.boot_image != null ? var.boot_image : "projects/${var.boot_image_project}/global/families/${var.boot_image_family}"

  instance_metadata = length(var.metadata) > 0 ? var.metadata : null
}

resource "google_compute_instance_template" "this" {
  project      = var.project_id
  name         = "${var.name}-tmpl"
  machine_type = var.machine_type
  labels       = local.labels
  tags         = length(var.network_tags) > 0 ? var.network_tags : null
  metadata     = local.instance_metadata

  metadata_startup_script = var.startup_script
  can_ip_forward          = var.can_ip_forward
  min_cpu_platform        = var.min_cpu_platform

  disk {
    auto_delete  = true
    boot         = true
    disk_size_gb = var.boot_disk_size_gb
    disk_type    = var.boot_disk_type
    source_image = local.boot_image_ref
  }

  network_interface {
    network    = var.network_self_link
    subnetwork = var.subnetwork_self_link

    dynamic "access_config" {
      for_each = var.assign_external_ip ? [1] : []
      content {
        network_tier = "PREMIUM"
      }
    }
  }

  service_account {
    email  = coalesce(var.service_account_email, "default")
    scopes = var.oauth_scopes
  }

  shielded_instance_config {
    enable_secure_boot          = var.secure_boot
    enable_vtpm                 = var.enable_vtpm
    enable_integrity_monitoring = var.enable_integrity_monitoring
  }

  scheduling {
    on_host_maintenance = "TERMINATE"
    preemptible         = var.spot
    automatic_restart   = !var.spot
  }

  lifecycle {
    create_before_destroy = true
  }
}

resource "google_compute_region_instance_group_manager" "group" {
  for_each = var.instance_groups

  project            = var.project_id
  name               = "${var.name}-${each.key}-mig"
  region             = each.value.region
  base_instance_name = "${var.name}-${each.key}"
  target_size        = each.value.target_size

  version {
    instance_template = google_compute_instance_template.this.self_link
  }

  depends_on = [google_compute_instance_template.this]
}

# Dedicated autoscaler resources: provider 7.x removed the legacy inline
# autoscaling block from region instance group managers, so elasticity lives
# beside the manager (and dies with it) instead of inside it.
resource "google_compute_autoscaler" "group" {
  for_each = { for k, g in var.instance_groups : k => g if g.autoscaling != null }

  project = var.project_id
  name    = "${var.name}-${each.key}-as"
  target  = google_compute_region_instance_group_manager.group[each.key].self_link

  autoscaling_policy {
    min_replicas    = each.value.autoscaling.min
    max_replicas    = each.value.autoscaling.max
    cooldown_period = each.value.autoscaling.cooldown_period
  }

  depends_on = [google_compute_region_instance_group_manager.group]
}

resource "google_compute_instance" "standalone" {
  for_each = var.standalone_instances

  project      = var.project_id
  name         = each.key
  zone         = each.value.zone
  machine_type = coalesce(each.value.machine_type, var.machine_type)
  labels       = merge(local.labels, each.value.labels)
  tags         = length(var.network_tags) > 0 ? var.network_tags : null
  metadata     = local.instance_metadata

  metadata_startup_script   = var.startup_script
  can_ip_forward            = var.can_ip_forward
  min_cpu_platform          = var.min_cpu_platform
  allow_stopping_for_update = true

  boot_disk {
    initialize_params {
      image = local.boot_image_ref
      size  = var.boot_disk_size_gb
      type  = var.boot_disk_type
    }
  }

  network_interface {
    network    = var.network_self_link
    subnetwork = var.subnetwork_self_link

    dynamic "access_config" {
      for_each = var.assign_external_ip ? [1] : []
      content {
        network_tier = "PREMIUM"
      }
    }
  }

  service_account {
    email  = coalesce(var.service_account_email, "default")
    scopes = var.oauth_scopes
  }

  shielded_instance_config {
    enable_secure_boot          = var.secure_boot
    enable_vtpm                 = var.enable_vtpm
    enable_integrity_monitoring = var.enable_integrity_monitoring
  }

  scheduling {
    on_host_maintenance = "TERMINATE"
    preemptible         = var.spot
    automatic_restart   = !var.spot
  }

  lifecycle {
    create_before_destroy = true
  }
}
