# ---------------------------------------------------------------------------
# Curated recipe: saas-backend / variant: dynamodb
# Layer: input contract (provider wiring + tunables)
#
# The lowest-operational-load backend: a single-digit-millisecond key/value store
# that scales throughput without anyone scheduling a migration. Billing mode is a
# parameter, not a rewrite - flip table_billing and the same table code serves
# steady traffic (provisioned) or spiky traffic (pay per request).
# ---------------------------------------------------------------------------

terraform {
  required_version = ">= 1.6"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}

provider "aws" {
  region = var.region

  default_tags {
    tags = {
      project    = var.app_name
      recipe     = "saas-backend"
      variant    = "dynamodb"
      managed_by = "iacgenie-architect"
    }
  }
}

variable "region" {
  description = "AWS region hosting the table."
  type        = string
  default     = "@@region@@"
}

variable "app_name" {
  description = "Lowercase, DNS-friendly application name used for naming and tags."
  type        = string
  default     = "@@app_name@@"
}

variable "table_billing" {
  description = "pay_per_request suits spiky traffic; provisioned suits predictable load."
  type        = string
  default     = "@@table_billing@@"
}

variable "enable_cache" {
  description = "Add a DAX cluster for microsecond reads on hot keys."
  type        = bool
  default     = @@enable_cache@@
}

variable "read_capacity" {
  description = "Provisioned read capacity units; used only when table_billing is provisioned."
  type        = number
  default     = 5
}

variable "write_capacity" {
  description = "Provisioned write capacity units; used only when table_billing is provisioned."
  type        = number
  default     = 5
}

variable "hash_key" {
  description = "Partition key attribute name for the primary table."
  type        = string
  default     = "pk"
}

variable "range_key" {
  description = "Sort key attribute name paired with the partition key."
  type        = string
  default     = "sk"
}

variable "pitr_days" {
  description = "Point-in-time-recovery window in days (24 hours is the practical floor)."
  type        = number
  default     = 7
}

variable "db_instance_class" {
  description = "Accepted for cross-variant parity; DynamoDB has no instance concept."
  type        = string
  default     = "@@db_instance_class@@"
}

variable "allocated_storage" {
  description = "Accepted for cross-variant parity; DynamoDB storage is metered per item."
  type        = number
  default     = @@allocated_storage@@
}

variable "multi_az" {
  description = "Accepted for cross-variant parity; DynamoDB replicates across AZs inherently."
  type        = bool
  default     = @@multi_az@@
}

variable "capacity_mode" {
  description = "Accepted for cross-variant parity; consumed by the Aurora variant only."
  type        = string
  default     = "@@capacity_mode@@"
}

variable "vpc_cidr" {
  description = "CIDR block for the small VPC hosting the optional DAX cluster."
  type        = string
  default     = "10.52.0.0/16"
}
