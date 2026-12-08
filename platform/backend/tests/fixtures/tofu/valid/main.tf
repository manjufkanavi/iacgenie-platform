variable "environment" {
  type    = string
  default = "dev"
}

locals {
  name = "demo-${var.environment}"
}

output "name" {
  value = local.name
}
