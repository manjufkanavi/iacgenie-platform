output "service_accounts" {
  description = "Service accounts keyed by account_id, with every identifier form downstream resources consume."
  value = {
    for key, sa in google_service_account.sa : key => {
      email     = sa.email
      unique_id = sa.unique_id
      name      = sa.name
      id        = sa.id
      member    = "serviceAccount:${sa.email}"
    }
  }
}

output "service_account_emails" {
  description = "Shorthand: account_id => email, for wiring gcp-compute/gcp-gke service_account_email inputs."
  value       = { for key, sa in google_service_account.sa : key => sa.email }
}

output "custom_roles" {
  description = "Custom roles keyed by their var.custom_roles key (role_id is deterministic: roles/<key>)."
  value       = { for key, r in google_project_iam_custom_role.role : key => { role_id = r.role_id, name = r.name } }
}

output "project_bindings" {
  description = "Project-level grants echoed structurally: binding_key => { role, members }."
  value       = var.project_role_bindings
}

output "workload_identity_bindings" {
  description = "Workload identity impersonation grants: key => { service_account (resolved SA name), member }."
  value = {
    for wk in keys(var.workload_identity_bindings) : wk => {
      service_account = local.wif_sa_refs[wk]
      member          = var.workload_identity_bindings[wk].member
    }
  }
}
