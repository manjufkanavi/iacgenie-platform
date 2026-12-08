# VFY-1.6 E2E fixture — FIXED (provider-free) config.
#
# What the stub coder agent writes back when the repair node asks it to fix
# the undeclared-variable diagnostics: declare the variable. `tofu validate`
# goes green again. Provider-free on purpose (see good_main.tf header).

terraform {
  required_version = ">= 1.6.0"
}

variable "undefined_ref_xyz" {
  description = "Declared by the VFY-1.6 E2E repair stub"
  type        = string
  default     = "iacgenie-vfy16-demo-bucket"
}

locals {
  environment = "dev"
  region      = "us-west-2"
  bucket_name = var.undefined_ref_xyz
}

output "stack_summary" {
  value       = local.bucket_name
  description = "Sanity output"
}