# VFY-1.6 E2E fixture — BROKEN (provider-free) config.
#
# References an UNDECLARED input variable inside a local. `tofu validate`
# must fail with "Reference to undeclared input variable" — the same
# diagnostics class the VFY-1.3/1.4 demos planted. Provider-free on purpose
# (see good_main.tf header: FINDING-C/D workaround).

terraform {
  required_version = ">= 1.6.0"
}

locals {
  environment = "dev"
  region      = "us-west-2"
  # BOGUS: undefined_ref_xyz is never declared -> validate error
  bucket_name = var.undefined_ref_xyz
}

output "stack_summary" {
  value       = local.bucket_name
  description = "Sanity output"
}