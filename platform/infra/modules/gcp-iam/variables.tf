variable "project_id" {
  description = "GCP project ID whose IAM plane this module configures (6-30 lowercase chars, digits and hyphens)."
  type        = string

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", var.project_id))
    error_message = "project_id must be a valid GCP project ID: 6-30 chars, lowercase letters/digits/hyphens, starting with a letter."
  }
}

variable "service_accounts" {
  description = <<-EOT
    Workload service accounts keyed by account_id (the local part of the email; validated
    against GCP's 6-30 char rules). display_name/description are optional annotations.
    NOTE: this module never mints SA KEY FILES — federation (workload_identity_bindings)
    is the sanctioned authentication path; keys are a rotation liability.
  EOT
  type = map(object({
    display_name = optional(string)
    description  = optional(string)
  }))
  default = {}

  validation {
    condition = alltrue([
      for k in keys(var.service_accounts) :
      can(regex("^[a-z][a-z0-9-]{4,28}[a-z0-9]$", k))
    ])
    error_message = "Each service account key must be a valid GCP service account id: 6-30 chars, lowercase letters/digits/hyphens, starting with a letter."
  }
}

variable "custom_roles" {
  description = <<-EOT
    Project-level custom IAM roles keyed by logical name. The role slug is derived from
    the key verbatim (validated lowercase); grant it like any predefined role via project_role_bindings
    ("roles/<key>"). Permissions are Cloud IAM permission shortnames (e.g. storage.objects.get).
  EOT
  type = map(object({
    title       = string
    description = optional(string)
    permissions = list(string)
    stage       = optional(string, "GA")
  }))
  default = {}

  validation {
    condition = alltrue([
      for k in keys(var.custom_roles) : can(regex("^[a-z][a-z0-9_]{2,29}$", k))
    ])
    error_message = "Custom role keys must be 3-30 chars of lowercase letters/digits/underscore (they become the roles/<key> slug fragment)."
  }

  validation {
    condition = alltrue([
      for r in values(var.custom_roles) :
      contains(["ALPHA", "BETA", "GA"], upper(r.stage)) && length(r.permissions) > 0
    ])
    error_message = "stage must be ALPHA/BETA/GA and permissions must be non-empty."
  }
}

variable "project_role_bindings" {
  description = <<-EOT
    Project-level IAM grants keyed by logical name: one role, many members. Members must
    use recognised GCP identity forms (serviceAccount:/user:/group:/domain:/principalSet://
    /principal:// or the literals allUsers / allAuthenticatedUsers). Prefer granting to
    service accounts created in this same module via their email outputs.
  EOT
  type = map(object({
    role    = string
    members = list(string)
  }))
  default = {}

  validation {
    condition = alltrue([
      for b in values(var.project_role_bindings) :
      can(regex("^(roles|iam)/[A-Za-z0-9_.]+$", b.role)) && length(b.members) > 0
    ])
    error_message = "Each binding needs a role of the form roles/<name> or iam/<name> and at least one member."
  }

  validation {
    condition = alltrue(flatten([
      for b in values(var.project_role_bindings) : [
        for m in b.members : can(regex("^(serviceAccount:|user:|group:|domain:|principalSet://|principal://)[A-Za-z0-9._:@/%%{},-]+$", m)) ||
        contains(["allUsers", "allAuthenticatedUsers"], m)
      ]
    ]))
    error_message = "Members must be serviceAccount:/user:/group:/domain:/principalSet:///principal:// URIs or the literals allUsers/allAuthenticatedUsers."
  }
}

variable "workload_identity_bindings" {
  description = <<-EOT
    Workload Identity Federation grants: external OIDC principals (GitHub Actions,
    GitLabCI, Anthropic-style CI runners, other GCP projects) allowed to IMPERSONATE a
    service account from this module. service_account references a key from
    var.service_accounts, or an absolute service account path. Grants the fixed role
    roles/iam.workloadIdentityUser.
  EOT
  type = map(object({
    service_account = string
    member          = string
  }))
  default = {}

  validation {
    condition = alltrue([
      for b in values(var.workload_identity_bindings) :
      can(regex("^(principalSet://|principal://)[A-Za-z0-9._:@/%%{},-]+$", b.member))
    ])
    error_message = "workload_identity_bindings members must be principalSet:// or principal:// URIs."
  }
}
