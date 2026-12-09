# ---------------------------------------------------------------------------
# Curated recipe: saas-backend / variant: aurora-serverless-v2
# Layer: input contract (provider wiring + tunables)
#
# Aurora Serverless v2 scales ACUs in 0.5 ACU increments, so an overnight lull
# really does stop charging you for peak. Sixty-second failover and a replicated
# storage layer come along; the price per ACU-hour is higher than RDS, which is
# why resilience - not thrift - is this variant's badge.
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
      variant    = "aurora-serverless-v2"
      managed_by = "iacgenie-architect"
    }
  }
}

variable "region" {
  description = "AWS region hosting the cluster."
  type        = string
  default     = "@@region@@"
}

variable "app_name" {
  description = "Lowercase, DNS-friendly application name used for naming and tags."
  type        = string
  default     = "@@app_name@@"
}

variable "capacity_mode" {
  description = "on_demand scales from zero and back; provisioned reserves a floor of ACUs."
  type        = string
  default     = "@@capacity_mode@@"
}

variable "db_instance_class" {
  description = "Ignored by Aurora Serverless (instances are db.serverless); kept for parity."
  type        = string
  default     = "@@db_instance_class@@"
}

variable "allocated_storage" {
  description = "Reference figure only: Aurora storage bills per GB used, not provisioned."
  type        = number
  default     = @@allocated_storage@@
}

variable "multi_az" {
  description = "Spread cluster instances across two availability zones."
  type        = bool
  default     = @@multi_az@@
}

variable "enable_cache" {
  description = "Add an ElastiCache Redis-compatible replication group in front of the cluster."
  type        = bool
  default     = @@enable_cache@@
}

variable "table_billing" {
  description = "Accepted for cross-variant parity; consumed by the DynamoDB variant only."
  type        = string
  default     = "@@table_billing@@"
}

variable "min_acu" {
  description = "Minimum Aurora Capacity Units. Zero enables true scale-to-idle."
  type        = number
  default     = 0.5
}

variable "max_acu" {
  description = "Ceiling protecting the wallet during a runaway retry storm."
  type        = number
  default     = 4
}

variable "engine_version" {
  description = "Aurora PostgreSQL compatible version."
  type        = string
  default     = "15.4"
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

variable "vpc_cidr" {
  description = "CIDR block for the isolated data-tier VPC."
  type        = string
  default     = "10.51.0.0/16"
}
