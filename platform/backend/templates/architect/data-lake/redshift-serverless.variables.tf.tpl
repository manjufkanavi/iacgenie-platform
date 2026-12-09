# ---------------------------------------------------------------------------
# Curated recipe: data-lake / variant: redshift-serverless
# Layer: input contract (provider wiring + tunables)
#
# A warehouse that answers BI tools in sub-second fashion without capacity
# planning meetings: Redshift Serverless meters RPU-hours and pauses between
# bursts. Size is expressed as Small/Medium/Large rather than raw RPU counts so
# the choice stays a BUSINESS decision instead of an infrastructure one.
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
      organization = var.org_name
      recipe       = "data-lake"
      variant      = "redshift-serverless"
      managed_by   = "iacgenie-architect"
    }
  }
}

variable "org_name" {
  description = "Organisation identifier; lowercase letters, digits and dashes only (namespace safe)."
  type        = string
  default     = "@@org_name@@"
}

variable "region" {
  description = "AWS region hosting the warehouse and its landing buckets."
  type        = string
  default     = "@@region@@"
}

variable "warehouse_size" {
  description = "Business-sized warehouse envelope translated into Redshift RPU capacity."
  type        = string
  default     = "@@warehouse_size@@"
}

variable "crawler_schedule_cron" {
  description = "Optional Glue crawler schedule profiling the landing zone before loads."
  type        = string
  default     = "@@crawler_schedule_cron@@"
}

variable "athena_workgroup" {
  description = "Companion Athena workgroup for federated queries against the raw layer."
  type        = string
  default     = "@@athena_workgroup@@"
}

variable "admin_username" {
  description = "Warehouse administrator login; the password is generated and vaulted by Redshift."
  type        = string
  default     = "lakeadmin"
}

variable "snapshot_retention_days" {
  description = "Automatic snapshot retention for the warehouse namespace."
  type        = number
  default     = 7
}

variable "allowed_cidrs" {
  description = "CIDR ranges permitted to reach the warehouse endpoint (BI tier / VPN)."
  type        = list(string)
  default     = ["10.0.0.0/8"]
}

variable "vpc_cidr" {
  description = "CIDR block for the warehouse VPC."
  type        = string
  default     = "10.53.0.0/16"
}
