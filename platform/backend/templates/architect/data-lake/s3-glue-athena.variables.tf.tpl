# ---------------------------------------------------------------------------
# Curated recipe: data-lake / variant: s3-glue-athena
# Layer: input contract (provider wiring + tunables)
#
# The cheapest serious lake: objects in S3, schemas inferred by Glue crawlers,
# queries executed by Athena where you pay per scanned byte. No cluster is ever
# alive, so an idle lake costs pennies - the trade-off is query latency measured
# in seconds rather than milliseconds.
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
      variant      = "s3-glue-athena"
      managed_by   = "iacgenie-architect"
    }
  }
}

variable "org_name" {
  description = "Organisation identifier; lowercase letters, digits and dashes only (bucket-name safe)."
  type        = string
  default     = "@@org_name@@"
}

variable "region" {
  description = "AWS region hosting the lake."
  type        = string
  default     = "@@region@@"
}

variable "crawler_schedule_cron" {
  description = "Glue crawler schedule expression; empty disables scheduled crawling."
  type        = string
  default     = "@@crawler_schedule_cron@@"
}

variable "athena_workgroup" {
  description = "Name of the Athena workgroup analysts submit queries to."
  type        = string
  default     = "@@athena_workgroup@@"
}

variable "warehouse_size" {
  description = "Accepted for cross-variant parity; consumed by the Redshift variant only."
  type        = string
  default     = "@@warehouse_size@@"
}

variable "trusted_account_ids" {
  description = "Extra AWS account ids allowed to read the trusted layer (cross-account analytics)."
  type        = list(string)
  default     = []
}

variable "raw_transition_days" {
  description = "Days after which raw objects move to Infrequent Access storage."
  type        = number
  default     = 30
}

variable "athena_scan_budget_bytes" {
  description = "Bytes scanned per query before Athena cancels it (guards runaway partitions)."
  type        = number
  default     = 10737418240
}
