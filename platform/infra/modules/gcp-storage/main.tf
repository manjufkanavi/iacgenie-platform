# gcp-storage — GCS buckets with lifecycle governance (P5.2).
#
# Contract highlights:
#   * One call manages N buckets ("<name_prefix>-<key>"), each overridable per key.
#   * Security-forward defaults: uniform bucket-level access ON, public access
#     prevention ENFORCED, object versioning ON, force_destroy OFF.
#   * Lifecycle rules are expressed compactly (age/created-before/newer-versions
#     triggers; DELETE or SET_STORAGE_CLASS actions) and translated to the native
#     google_storage_bucket lifecycle_rule stanzas.

locals {
  baseline_labels = merge({ "managed-by" = "opentofu" }, var.labels)

  # NOTE: deliberate per-attribute coalesce instead of merge(defaults, override):
  # unset optional() attributes arrive as NULL and merge() would let those NULLs
  # clobber the defaults. Coalescing keeps "absent means default" honest.
  resolved_buckets = {
    for key, cfg in var.buckets : key => {
      name                        = "${var.name_prefix}-${key}"
      location                    = coalesce(cfg.location, var.default_location)
      storage_class               = coalesce(cfg.storage_class, var.default_storage_class)
      versioning_enabled          = coalesce(cfg.versioning_enabled, true)
      force_destroy               = coalesce(cfg.force_destroy, false)
      public_access_prevention    = coalesce(cfg.public_access_prevention, "enforced")
      uniform_bucket_level_access = coalesce(cfg.uniform_bucket_level_access, true)
      labels                      = merge(local.baseline_labels, cfg.labels)
      lifecycle_rules             = cfg.lifecycle_rules
    }
  }
}

resource "google_storage_bucket" "bucket" {
  for_each = local.resolved_buckets

  project                     = var.project_id
  name                        = each.value.name
  location                    = each.value.location
  storage_class               = each.value.storage_class
  force_destroy               = each.value.force_destroy
  public_access_prevention    = each.value.public_access_prevention
  uniform_bucket_level_access = each.value.uniform_bucket_level_access
  labels                      = each.value.labels

  versioning {
    enabled = each.value.versioning_enabled
  }

  dynamic "lifecycle_rule" {
    for_each = each.value.lifecycle_rules
    content {
      action {
        type          = upper(lifecycle_rule.value.action) == "DELETE" ? "Delete" : "SetStorageClass"
        storage_class = upper(lifecycle_rule.value.action) == "SET_STORAGE_CLASS" ? lifecycle_rule.value.storage_class : null
      }

      condition {
        age                   = lifecycle_rule.value.age_days
        created_before        = lifecycle_rule.value.created_before
        num_newer_versions    = lifecycle_rule.value.num_newer_versions
        with_state            = lifecycle_rule.value.with_state != null ? upper(lifecycle_rule.value.with_state) : null
        matches_prefix        = length(lifecycle_rule.value.matches_prefix) > 0 ? lifecycle_rule.value.matches_prefix : null
        matches_suffix        = length(lifecycle_rule.value.matches_suffix) > 0 ? lifecycle_rule.value.matches_suffix : null
        matches_storage_class = length(lifecycle_rule.value.matches_storage_class) > 0 ? [for s in lifecycle_rule.value.matches_storage_class : upper(s)] : null
      }
    }
  }
}
