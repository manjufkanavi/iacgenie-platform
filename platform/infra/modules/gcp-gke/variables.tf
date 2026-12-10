variable "project_id" {
  description = "GCP project ID hosting the cluster (6-30 lowercase chars, digits and hyphens)."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.project_id))
    error_message = "project_id must be a valid GCP project ID: 6-30 chars, lowercase letters/digits/hyphens, starting with a letter."
  }
}

variable "name" {
  description = "Cluster name (1-40 chars, lowercase RFC-1035 style — GKE's ceiling)."
  type        = string

  validation {
    condition     = can(regex("^[a-z][-a-z0-9]*[a-z0-9]$", var.name)) && length(var.name) <= 40
    error_message = "name must be lowercase RFC-1035 style and at most 40 characters."
  }
}

variable "region" {
  description = "Regional location for the cluster control plane and node pools (used when zonal = false)."
  type        = string
  default     = "us-central1"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]*[a-z0-9]$", var.region))
    error_message = "region must be a lowercase GCP region slug (e.g. us-central1)."
  }
}

variable "zonal" {
  description = "Create a zonal (single-zone control plane) cluster instead of regional. Cheaper for dev; weaker control-plane durability."
  type        = bool
  default     = false
}

variable "zone" {
  description = "Zone for the zonal control plane and node pools. Required whenever zonal = true (enforced by the cluster precondition); e.g. us-central1-a."
  type        = string
  default     = null

  validation {
    condition     = var.zone == null || can(regex("^[a-z][a-z0-9-]*[a-z0-9]-[a-z]$", var.zone))
    error_message = "zone must look like <region>-<letter> (e.g. us-central1-a)."
  }
}

variable "description" {
  description = "Free-form cluster description."
  type        = string
  default     = null
}

variable "network" {
  description = "VPC network for the cluster (name or self link) — typically gcp-network.network_self_link."
  type        = string
}

variable "subnetwork" {
  description = "Subnetwork for node IPs (name or self link). VPC-native aliasing is forced on, so the subnet should carry pod/service secondary ranges (gcp-network secondary_ranges)."
  type        = string
}

variable "node_locations" {
  description = "Extra zones for a zonal cluster's control plane / default spread. Ignored for regional clusters (zones implied by region)."
  type        = list(string)
  default     = []
}

variable "release_channel" {
  description = "GKE release channel governing version cadence."
  type        = string
  default     = "REGULAR"

  validation {
    condition     = contains(["UNSPECIFIED", "RAPID", "REGULAR", "STABLE"], var.release_channel)
    error_message = "release_channel must be one of: UNSPECIFIED, RAPID, REGULAR, STABLE."
  }
}

variable "workload_identity_enabled" {
  description = "Enable GKE Workload Identity (pod service accounts <-> GCP service accounts via IAM)."
  type        = bool
  default     = true
}

variable "enable_shielded_nodes" {
  description = "Enable Shielded Nodes (secure boot + integrity monitoring) on the control plane and nodes."
  type        = bool
  default     = true
}

variable "vertical_pod_autoscaling_enabled" {
  description = "Enable the Vertical Pod Autoscaling admission controller."
  type        = bool
  default     = true
}

variable "deletion_protection" {
  description = <<-EOT
    GKE API-level deletion protection. Defaults to false so `tofu destroy` works
    out of the box (destroy-friendly contract); flip to true for production
    clusters — remembering destroy then requires flipping it back first.
  EOT
  type        = bool
  default     = false
}

variable "remove_default_node_pool" {
  description = "Remove GKE's auto-created default node pool (strongly recommended; the module's node_pools replace it)."
  type        = bool
  default     = true
}

variable "initial_node_count" {
  description = "Node count for the default pool — only honoured when remove_default_node_pool = false."
  type        = number
  default     = 1

  validation {
    condition     = var.initial_node_count >= 1
    error_message = "initial_node_count must be >= 1."
  }
}

variable "enable_private_nodes" {
  description = "Give nodes private RFC-1928 IPs only (egress via Cloud NAT/router upstream of this module's scope)."
  type        = bool
  default     = true
}

variable "enable_private_endpoint" {
  description = "Make the cluster control plane endpoint private-only (implies locked-down master authorized networks)."
  type        = bool
  default     = false
}

variable "master_ipv4_cidr_block" {
  description = "/28 range for the master-on-GCP peering network. REQUIRED whenever private nodes or a private endpoint are enabled."
  type        = string
  default     = null

  validation {
    condition     = var.master_ipv4_cidr_block == null || can(cidrhost(var.master_ipv4_cidr_block, 0))
    error_message = "master_ipv4_cidr_block must be a parseable IPv4 CIDR (a /28 is the GKE norm)."
  }

  validation {
    condition     = (!var.enable_private_nodes && !var.enable_private_endpoint) || var.master_ipv4_cidr_block != null
    error_message = "master_ipv4_cidr_block is required when enable_private_nodes or enable_private_endpoint is true (GKE masters-on-GCP need the /28 peering range)."
  }
}

variable "master_global_access" {
  description = "Allow Google access to the private control plane endpoint from Google services/APIs without passing through VPC."
  type        = bool
  default     = false
}

variable "authorized_networks" {
  description = "CIDR ranges allowed to reach the public control plane endpoint (meaningless when the endpoint is private)."
  type = list(object({
    cidr_block   = string
    display_name = optional(string)
  }))
  default = []

  validation {
    condition     = alltrue([for n in var.authorized_networks : can(cidrhost(n.cidr_block, 0))])
    error_message = "Every authorized_networks cidr_block must be a parseable IPv4 CIDR."
  }
}

variable "default_machine_type" {
  description = "Machine type for node pools that do not override it."
  type        = string
  default     = "e2-standard-4"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]*[a-z0-9]$", var.default_machine_type))
    error_message = "default_machine_type must be a lowercase GCP machine type slug."
  }
}

variable "node_pools" {
  description = <<-EOT
    Managed node pools keyed by pool name (<= 40 chars). A pool with autoscaling
    ignores initial_count for steady state (seeded at 1); without it, initial_count
    nodes are created. spot pools trade reliability for price; auto_upgrade stays
    false unless you ask (predictable maintenance windows beat surprise rollouts).
  EOT
  type = map(object({
    machine_type  = optional(string)
    disk_size_gb  = optional(number, 100)
    disk_type     = optional(string, "pd-standard")
    image_type    = optional(string)
    spot          = optional(bool, false)
    auto_repair   = optional(bool, true)
    auto_upgrade  = optional(bool, false)
    initial_count = optional(number, 1)
    autoscaling = optional(object({
      min = number
      max = number
    }))
    labels          = optional(map(string), {})
    tags            = optional(list(string), [])
    oauth_scopes    = optional(list(string), ["https://www.googleapis.com/auth/cloud-platform"])
    service_account = optional(string)
    version         = optional(string)
  }))
  default = {}

  validation {
    condition = alltrue([
      for k in keys(var.node_pools) :
      can(regex("^[a-z][-a-z0-9]*[a-z0-9]$", k)) && length(k) <= 40
    ])
    error_message = "Node pool keys must be lowercase RFC-1035 style and at most 40 characters."
  }

  validation {
    condition = alltrue([
      for p in values(var.node_pools) :
      p.disk_size_gb >= 10 &&
      contains(["pd-standard", "pd-balanced", "pd-ssd", "hyperdisk-balanced"], p.disk_type) &&
      (p.autoscaling == null || (p.autoscaling.min >= 0 && p.autoscaling.min <= p.autoscaling.max))
    ])
    error_message = "disk_size_gb >= 10, disk_type within the supported set, and autoscaling min/max satisfying 0 <= min <= max."
  }
}

variable "resource_labels" {
  description = <<-EOT
    GCP resource labels for the cluster and its node pools. Mirrors the
    generated-stack tagging convention: managed-by=opentofu is stamped underneath.
  EOT
  type        = map(string)
  default     = {}
}
