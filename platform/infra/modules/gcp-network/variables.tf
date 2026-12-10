variable "project_id" {
  description = "GCP project ID that owns the VPC topology (6-30 lowercase chars, digits and hyphens)."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.project_id))
    error_message = "project_id must be a valid GCP project ID: 6-30 chars, lowercase letters/digits/hyphens, starting with a letter."
  }
}

variable "name" {
  description = <<-EOT
    Name stem for every resource this module creates ("<name>-vpc", "<name>-fw-...").
    Kept <= 30 chars so component suffixes stay inside GCP's 63-char resource-name ceiling.
  EOT
  type        = string

  validation {
    condition     = can(regex("^[a-z]([-a-z0-9]*[a-z0-9])?$", var.name)) && length(var.name) <= 30
    error_message = "name must be lowercase RFC-1035 style ([a-z]([-a-z0-9]*[a-z0-9])?) and at most 30 characters."
  }
}

variable "description" {
  description = "Free-form description attached to the VPC network resource."
  type        = string
  default     = null
}

variable "routing_mode" {
  description = "VPC routing mode: GLOBAL (default) aggregates routes across regions; REGIONAL confines them to one region."
  type        = string
  default     = "GLOBAL"

  validation {
    condition     = contains(["GLOBAL", "REGIONAL"], var.routing_mode)
    error_message = "routing_mode must be one of: GLOBAL, REGIONAL."
  }
}

variable "delete_default_routes_on_create" {
  description = <<-EOT
    When true, GCP removes the default egress routes (0.0.0.0/0) from the VPC at creation.
    Irreversible for the lifetime of the network - opt in deliberately; NAT/upstream routing
    must exist BEFORE flipping this on.
  EOT
  type        = bool
  default     = false
}

variable "subnets" {
  description = <<-EOT
    Subnets to carve out of the VPC, keyed logically by subnet_name (must be unique).
    Each entry declares its own region so one module call can span regions.
    secondary_ranges accepts alias ranges for VPC-native/GKE pods and services, e.g.
    { pod = ["10.20.0.0/16"], svc = ["10.30.0.0/20"] }.
  EOT
  type = list(object({
    subnet_name              = string
    ip_cidr_range            = string
    region                   = string
    private_ip_google_access = optional(bool, true)
    secondary_ranges         = optional(map(list(string)), {})
    description              = optional(string)
  }))

  validation {
    condition     = length(var.subnets) > 0
    error_message = "At least one subnet is required."
  }

  validation {
    condition     = length(distinct([for s in var.subnets : s.subnet_name])) == length(var.subnets)
    error_message = "subnet_name values must be unique within var.subnets."
  }

  validation {
    condition     = alltrue([for s in var.subnets : can(cidrhost(s.ip_cidr_range, 0))])
    error_message = "Every ip_cidr_range must be a parseable IPv4 CIDR block."
  }

  validation {
    condition     = alltrue([for s in var.subnets : can(regex("^[a-z]([-a-z0-9]*[a-z0-9])?$", s.subnet_name))])
    error_message = "Every subnet_name must be lowercase RFC-1035 style."
  }
}

variable "additional_internal_source_ranges" {
  description = "Extra CIDR ranges (peered networks, on-prem, etc.) trusted by the built-in allow-internal firewall rule, appended to the module's own subnet CIDRs."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for c in var.additional_internal_source_ranges : can(cidrhost(c, 0))])
    error_message = "Every additional_internal_source_ranges entry must be a parseable IPv4 CIDR block."
  }
}

variable "enable_lb_health_check_firewall" {
  description = "Create the built-in rule permitting GCP load balancer health checks / balancing traffic (RFC1918 probe ranges) on TCP 80/443 and ICMP."
  type        = bool
  default     = true
}

variable "firewall_rules" {
  description = <<-EOT
    Additional firewall rules, namespaced as "<name>-<rule name>" (raw names must be unique).
    action ALLOW emits an allow{} stanza (protocol defaults to tcp), DENY emits deny{}.
    Ports are only honoured for port-bearing protocols (tcp/udp). Target tags are matched
    against instance network tags produced by sibling modules (e.g. gcp-compute).
  EOT
  type = list(object({
    name                    = string
    description             = optional(string)
    direction               = optional(string, "INGRESS")
    priority                = optional(number, 1000)
    action                  = optional(string, "ALLOW")
    protocol                = optional(string, "tcp")
    ports                   = optional(list(string), [])
    source_ranges           = optional(list(string), [])
    destination_ranges      = optional(list(string), [])
    source_tags             = optional(list(string), [])
    source_service_accounts = optional(list(string), [])
    target_tags             = optional(list(string), [])
    target_service_accounts = optional(list(string), [])
  }))
  default = []

  validation {
    condition     = length(distinct([for r in var.firewall_rules : r.name])) == length(var.firewall_rules)
    error_message = "firewall rule names must be unique within var.firewall_rules."
  }

  validation {
    condition = alltrue([
      for r in var.firewall_rules :
      contains(["INGRESS", "EGRESS"], r.direction) &&
      contains(["ALLOW", "DENY"], r.action) &&
      r.priority >= 0 && r.priority <= 65535
    ])
    error_message = "direction must be INGRESS|EGRESS, action ALLOW|DENY, priority within 0-65535."
  }

  validation {
    condition = alltrue([
      for r in var.firewall_rules :
      contains(["tcp", "udp", "icmp", "esp", "ah", "sctp", "all"], r.protocol) || can(regex("^[0-9]+$", r.protocol))
    ])
    error_message = "protocol must be a named IP protocol (tcp/udp/icmp/esp/ah/sctp/all) or an IP protocol number."
  }
}
