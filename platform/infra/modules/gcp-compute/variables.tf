variable "project_id" {
  description = "GCP project ID that owns the compute resources (6-30 lowercase chars, digits and hyphens)."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.project_id))
    error_message = "project_id must be a valid GCP project ID: 6-30 chars, lowercase letters/digits/hyphens, starting with a letter."
  }
}

variable "name" {
  description = <<-EOT
    Name stem for every resource this module creates ("<name>-tmpl", "<name>-<group>-mig").
    Kept <= 30 chars so suffixed names stay inside GCP ceilings (instance group managers
    cap at 40 chars; the module validates composed names at plan time).
  EOT
  type        = string

  validation {
    condition     = can(regex("^[a-z]([-a-z0-9]*[a-z0-9])?$", var.name)) && length(var.name) <= 30
    error_message = "name must be lowercase RFC-1035 style ([a-z]([-a-z0-9]*[a-z0-9])?) and at most 30 characters."
  }
}

variable "machine_type" {
  description = "Default Compute Engine machine type for templates, groups and standalone instances (e.g. e2-medium, n2-standard-4)."
  type        = string
  default     = "e2-medium"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]*[a-z0-9]$", var.machine_type))
    error_message = "machine_type must be a lowercase GCP machine type slug."
  }
}

variable "boot_image" {
  description = "Optional full/partial boot image reference (e.g. projects/ubuntu-os-cloud/global/images/family/ubuntu-2204-lts). Overrides boot_image_project/boot_image_family when set."
  type        = string
  default     = null
}

variable "boot_image_project" {
  description = "Project hosting the boot image family when boot_image is not set (public families live in debian-cloud / ubuntu-os-cloud / centos-cloud / windows-cloud / rocky-linux-cloud)."
  type        = string
  default     = "debian-cloud"
}

variable "boot_image_family" {
  description = "Boot image family used when boot_image is not set."
  type        = string
  default     = "debian-12"
}

variable "boot_disk_size_gb" {
  description = "Boot disk size in GB (minimum 10)."
  type        = number
  default     = 20

  validation {
    condition     = var.boot_disk_size_gb >= 10
    error_message = "boot_disk_size_gb must be >= 10."
  }
}

variable "boot_disk_type" {
  description = "Boot disk type: pd-standard, pd-balanced, pd-ssd or hyperdisk-balanced."
  type        = string
  default     = "pd-balanced"

  validation {
    condition     = contains(["pd-standard", "pd-balanced", "pd-ssd", "hyperdisk-balanced"], var.boot_disk_type)
    error_message = "boot_disk_type must be one of: pd-standard, pd-balanced, pd-ssd, hyperdisk-balanced."
  }
}

variable "network_self_link" {
  description = "Self link (or name) of the VPC network instances attach to — typically gcp-network's network_self_link output."
  type        = string
}

variable "subnetwork_self_link" {
  description = "Optional self link of the subnetwork instances attach to (recommended; required for VPC-native/GKE-adjacent networks)."
  type        = string
  default     = null
}

variable "assign_external_ip" {
  description = "Attach a one-to-one ephemeral external IP to NIC 0. Leave false for private-only fleets fronted by a load balancer or IAP."
  type        = bool
  default     = true
}

variable "network_tags" {
  description = "Network tags applied to instances (matched by gcp-network firewall rules via target_tags)."
  type        = list(string)
  default     = []
}

variable "metadata" {
  description = "Additional instance metadata key/value pairs applied verbatim to the template and standalone instances (the guest startup script travels separately via startup_script)."
  type        = map(string)
  default     = {}
}

variable "startup_script" {
  description = "Optional guest OS startup script handed to instances via metadata_startup_script."
  type        = string
  default     = null
}

variable "service_account_email" {
  description = "Service account email instances run as; null uses the project default compute service account (prefer an explicit gcp-iam service account for real workloads)."
  type        = string
  default     = null
}

variable "oauth_scopes" {
  description = "OAuth scopes attached to the instance service account."
  type        = list(string)
  default     = ["https://www.googleapis.com/auth/cloud-platform"]
}

variable "secure_boot" {
  description = "Enable Shielded VM Secure Boot."
  type        = bool
  default     = true
}

variable "enable_vtpm" {
  description = "Enable Shielded VM vTPM."
  type        = bool
  default     = true
}

variable "enable_integrity_monitoring" {
  description = "Enable Shielded VM integrity monitoring."
  type        = bool
  default     = true
}

variable "spot" {
  description = "Run instances as Spot/Preemptible VMs (cheaper, evictable). Sets preemptible=true and automatic_restart=false."
  type        = bool
  default     = false
}

variable "can_ip_forward" {
  description = "Allow the instance to send/receive packets with addresses other than its own (routing/NAT appliances)."
  type        = bool
  default     = false
}

variable "min_cpu_platform" {
  description = "Pin a minimum CPU platform (e.g. 'Intel Ice Lake'); null lets GCP choose."
  type        = string
  default     = null
}

variable "instance_groups" {
  description = <<-EOT
    Regional managed instance groups spawned from the module's instance template, keyed by
    logical name (keys double as MIG-name fragments; composed names must fit GCP's 40-char
    instance-group-manager ceiling). Each entry names its region and desired target_size;
    set autoscaling to attach a dedicated google_compute_autoscaler (min/max/cooldown; target_size then seeds the initial size).
  EOT
  type = map(object({
    region      = string
    target_size = number
    autoscaling = optional(object({
      min             = number
      max             = number
      cooldown_period = optional(number, 60)
    }))
  }))
  default = {}

  validation {
    condition = alltrue([
      for k, g in var.instance_groups :
      length("${var.name}-${k}-mig") <= 40 && can(regex("^[a-z]([-a-z0-9]*[a-z0-9])?$", k))
    ])
    error_message = "Each instance_groups key must be lowercase RFC-1035 style and yield a '<name>-<key>-mig' manager name of at most 40 characters."
  }

  validation {
    condition = alltrue([
      for g in values(var.instance_groups) :
      g.target_size >= 0 &&
      (g.autoscaling == null || (g.autoscaling.min >= 0 && g.autoscaling.min <= g.autoscaling.max))
    ])
    error_message = "target_size must be >= 0 and autoscaling min/max must satisfy 0 <= min <= max."
  }

  validation {
    condition = alltrue([
      for g in values(var.instance_groups) : can(regex("^[a-z][a-z0-9-]*[a-z0-9]$", g.region))
    ])
    error_message = "Each instance group region must be a lowercase GCP region slug (e.g. us-central1)."
  }
}

variable "standalone_instances" {
  description = <<-EOT
    Optional long-running standalone instances keyed by instance name (created WITHOUT an
    instance group — debug jump boxes, licensed singletons). They share the module's image,
    disks, network and security posture with templated/MIG workloads.
  EOT
  type = map(object({
    zone         = string
    machine_type = optional(string)
    labels       = optional(map(string), {})
  }))
  default = {}

  validation {
    condition = alltrue([
      for k, i in var.standalone_instances :
      length(k) <= 63 && can(regex("^[a-z]([-a-z0-9]*[a-z0-9])?$", k))
    ])
    error_message = "standalone_instances keys must be lowercase RFC-1035 style instance names of at most 63 characters."
  }

  validation {
    condition = alltrue([
      for i in values(var.standalone_instances) : can(regex("^[a-z][a-z0-9-]*[a-z0-9]-[a-z]$", i.zone))
    ])
    error_message = "Each standalone instance zone must look like <region>-<zone> (e.g. us-central1-a)."
  }
}

variable "labels" {
  description = <<-EOT
    GCP labels stamped onto templates, groups and standalone instances. Mirrors the
    generated-stack tagging convention: the module layers managed-by=opentofu underneath.
  EOT
  type        = map(string)
  default     = {}
}
