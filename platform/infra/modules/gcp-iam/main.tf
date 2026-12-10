# gcp-iam — service accounts, custom roles and IAM bindings (P5.2).
#
# Contract highlights:
#   * Service accounts keyed by account_id; the module NEVER mints key files —
#     workload identity federation (workload_identity_bindings) is the sanctioned
#     auth path, keys are a rotation liability.
#   * Custom roles get deterministic role_ids ("roles/<key>") so sibling stacks
#     can grant them without circular references.
#   * Project-level grants expand one (role, members[]) entry into individual
#     google_project_iam_member bindings — destroy order reverses creation.

locals {
  # Expand { binding_key => { role, members } } into discrete grant entries keyed
  # deterministically so replans stay stable.
  binding_entries = merge([
    for binding_key, cfg in var.project_role_bindings : {
      for member in cfg.members : "${binding_key}|${member}" => {
        binding = binding_key
        role    = cfg.role
        member  = member
      }
    }
  ]...)

  # Resolve WIF targets: a key of var.service_accounts wins; anything else must
  # already be an absolute service account path.
  wif_sa_refs = {
    for wk, wb in var.workload_identity_bindings :
    wk => try(google_service_account.sa[wb.service_account].name, wb.service_account)
  }
}

resource "google_service_account" "sa" {
  for_each = var.service_accounts

  project      = var.project_id
  account_id   = each.key
  display_name = coalesce(each.value.display_name, each.key)
  description  = each.value.description
}

resource "google_project_iam_custom_role" "role" {
  for_each = var.custom_roles

  project     = var.project_id
  role_id     = "roles/${each.key}"
  title       = each.value.title
  description = each.value.description
  permissions = each.value.permissions
  stage       = upper(each.value.stage)
}

resource "google_project_iam_member" "grant" {
  for_each = local.binding_entries

  project = var.project_id
  role    = each.value.role
  member  = each.value.member
}

resource "google_service_account_iam_member" "wif_impersonate" {
  for_each = var.workload_identity_bindings

  service_account_id = local.wif_sa_refs[each.key]
  role               = "roles/iam.workloadIdentityUser"
  member             = each.value.member
}
