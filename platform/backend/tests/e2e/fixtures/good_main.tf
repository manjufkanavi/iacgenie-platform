# VFY-1.6 E2E fixture — GOOD (provider-free) config.
#
# Deliberately has NO required_providers/resources: the Phase-1 loop under test
# (fmt -> init -> validate + LLM repair) needs no cloud provider, and staying
# provider-free keeps the E2E deterministic on stacks where `tofu init` cannot
# download providers (backend /tmp tmpfs is 50M — VFY-1.6 FINDING-C/D).
# `tofu init` here is a fast no-op; `tofu validate` still performs full
# semantic checks.

terraform {
  required_version = ">= 1.6.0"
}

locals {
  environment = "dev"
  region      = "us-west-2"
}

output "stack_summary" {
  value       = "vfY-1.6 e2e good config"
  description = "Sanity output"
}