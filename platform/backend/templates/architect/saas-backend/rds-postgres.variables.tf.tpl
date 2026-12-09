# ---------------------------------------------------------------------------
# Curated recipe: saas-backend / variant: rds-postgres
# Layer: input contract (provider wiring + tunables)
#
# The conservative default: one relational PostgreSQL instance with backups,
# encryption at rest and a vendor-managed master credential. Nothing in this file
# stores a password - the master secret is minted by AWS Secrets Manager and
# referenced, never embedded.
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
      variant    = "rds-postgres"
      managed_by = "iacgenie-architect"
    }
  }
}

variable "region" {
  description = "AWS region hosting the datastore."
  type        = string
  default     = "@@region@@"
}

variable "app_name" {
  description = "Lowercase, DNS-friendly application name used for naming and tags."
  type        = string
  default     = "@@app_name@@"
}

variable "db_instance_class" {
  description = "RDS instance shape. Graviton (t4g/r6g) classes are the cheapest per vCPU."
  type        = string
  default     = "@@db_instance_class@@"
}

variable "allocated_storage" {
  description = "Initial gp3 storage volume in GiB; autoscaling grows it, never shrinks it."
  type        = number
  default     = @@allocated_storage@@
}

variable "multi_az" {
  description = "Stand up a synchronous standby in a second AZ (roughly doubles the price)."
  type        = bool
  default     = @@multi_az@@
}

variable "enable_cache" {
  description = "Add an ElastiCache Redis-compatible replication group in front of the database."
  type        = bool
  default     = @@enable_cache@@
}

variable "capacity_mode" {
  description = "Accepted for cross-variant parity; consumed by the Aurora variant only."
  type        = string
  default     = "@@capacity_mode@@"
}

variable "table_billing" {
  description = "Accepted for cross-variant parity; consumed by the DynamoDB variant only."
  type        = string
  default     = "@@table_billing@@"
}

variable "engine_version" {
  description = "PostgreSQL major.minor version provisioned by RDS."
  type        = string
  default     = "16.4"
}

variable "master_username" {
  description = "Non-default login name; the password is generated and vaulted by RDS."
  type        = string
  default     = "appowner"
}

variable "allowed_cidrs" {
  description = "CIDR ranges permitted to reach port 5432 (your app tier / VPN range)."
  type        = list(string)
  default     = ["10.0.0.0/8"]
}

variable "backup_retention_days" {
  description = "Automated backup window in days."
  type        = number
  default     = 7
}

variable "vpc_cidr" {
  description = "CIDR block for the isolated data-tier VPC."
  type        = string
  default     = "10.50.0.0/16"
}
