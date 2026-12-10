variable "project_id" {
  description = "GCP project ID that owns the buckets (6-30 lowercase chars, digits and hyphens)."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.project_id))
    error_message = "project_id must be a valid GCP project ID: 6-30 chars, lowercase letters/digits/hyphens, starting with a letter."
  }
}

variable "name_prefix" {
  description = <<-EOT
    Prefix for every bucket this module creates: final names are "<name_prefix>-<bucket key>".
    Keep it short — GCS bucket names cap at 63 characters globally.
  EOT
  type        = string

  validation {
    condition = (
      can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", var.name_prefix)) &&
      length(var.name_prefix) >= 2 && length(var.name_prefix) <= 40
    )
    error_message = "name_prefix must be lowercase alphanumeric-with-hyphens, 2-40 characters (leaves room under the 63-char GCS limit)."
  }
}

variable "default_location" {
  description = "Default bucket location for buckets that do not override it (e.g. US, EU, us-central1)."
  type        = string
  default     = "US"

  validation {
    condition     = can(regex("^[A-Za-z][A-Za-z0-9-]*$", var.default_location))
    error_message = "default_location must be a GCS location token (dual/multi-regions like US/EU or regions like us-central1)."
  }
}

variable "default_storage_class" {
  description = "Default storage class for buckets that do not override it."
  type        = string
  default     = "STANDARD"

  validation {
    condition = contains(
      ["STANDARD", "NEARLINE", "COLDLINE", "ARCHIVE", "REGIONAL", "DURABLE_REDUCED_AVAILABILITY"],
      var.default_storage_class,
    )
    error_message = "default_storage_class must be one of: STANDARD, NEARLINE, COLDLINE, ARCHIVE, REGIONAL, DURABLE_REDUCED_AVAILABILITY."
  }
}

variable "buckets" {
  description = <<-EOT
    Buckets to manage, keyed by logical name (final GCS name = "<name_prefix>-<key>").
    Every attribute is optional and falls back to the module defaults above; overrides win.
    lifecycle_rules encode object lifecycle transitions/deletions — see the README for the
    condition/action matrix. force_destroy stays false unless demanded: destroying a bucket
    WITH objects is intentionally loud, not silent.
  EOT
  type = map(object({
    location                    = optional(string)
    storage_class               = optional(string)
    versioning_enabled          = optional(bool)
    force_destroy               = optional(bool)
    public_access_prevention    = optional(string)
    uniform_bucket_level_access = optional(bool)
    labels                      = optional(map(string), {})
    lifecycle_rules = optional(list(object({
      action = string
      # SetStorageClass parameters
      storage_class = optional(string)
      # Trigger conditions (at least one required per rule)
      age_days              = optional(number)
      created_before        = optional(string)
      num_newer_versions    = optional(number)
      with_state            = optional(string)
      matches_prefix        = optional(list(string), [])
      matches_suffix        = optional(list(string), [])
      matches_storage_class = optional(list(string), [])
    })), [])
  }))

  validation {
    condition     = length(var.buckets) > 0
    error_message = "Declare at least one bucket."
  }

  validation {
    condition = alltrue([
      for k in keys(var.buckets) :
      can(regex("^[a-z0-9]([-a-z0-9]*[a-z0-9])?$", k)) && length("${var.name_prefix}-${k}") <= 63
    ])
    error_message = "Bucket keys must be lowercase alphanumeric-with-hyphens and '<name_prefix>-<key>' must fit the 63-character GCS limit."
  }

  validation {
    condition = alltrue([
      for b in values(var.buckets) :
      b.public_access_prevention == null || contains(["enforced", "inherited", "unspecified"], b.public_access_prevention)
    ])
    error_message = "public_access_prevention must be enforced, inherited or unspecified."
  }

  validation {
    condition = alltrue(flatten([
      for b in values(var.buckets) : [
        for r in b.lifecycle_rules :
        contains(["DELETE", "SET_STORAGE_CLASS"], upper(r.action)) &&
        (upper(r.action) != "SET_STORAGE_CLASS" || r.storage_class != null) &&
        (r.age_days != null || r.created_before != null || r.num_newer_versions != null ||
        length(r.matches_prefix) > 0 || length(r.matches_suffix) > 0 || length(r.matches_storage_class) > 0)
      ]
    ]))
    error_message = "Each lifecycle rule needs action DELETE|SET_STORAGE_CLASS (plus storage_class for SET_STORAGE_CLASS) and at least one trigger condition (age_days, created_before, num_newer_versions, matches_prefix, matches_suffix or matches_storage_class)."
  }

  validation {
    condition = alltrue(flatten([
      for b in values(var.buckets) : [
        for r in b.lifecycle_rules :
        r.with_state == null || contains(["LIVE", "ARCHIVED", "ANY_VERSION"], upper(r.with_state))
      ]
    ]))
    error_message = "lifecycle with_state must be LIVE, ARCHIVED or ANY_VERSION."
  }
}

variable "labels" {
  description = <<-EOT
    Baseline GCP labels layered UNDER per-bucket labels; the module stamps
    managed-by=opentofu beneath everything. Mirrors the generated-stack tagging convention.
  EOT
  type        = map(string)
  default     = {}
}
