# ---------------------------------------------------------------------------
# Curated recipe: data-lake / variant: emr-serverless
# Layer: input contract (provider wiring + tunables)
#
# Spark processing without a cluster to babysit: EMR Serverless boots compute per
# job run and releases it afterwards, so nightly transformations cost only the
# minutes they occupy. Bring-your-own-image is unnecessary here - curated
# applications ship the Spark runtime versions you nominate below.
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
      variant      = "emr-serverless"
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
  description = "AWS region hosting the lake and the EMR Serverless application."
  type        = string
  default     = "@@region@@"
}

variable "crawler_schedule_cron" {
  description = "Optional Glue crawler schedule refreshing catalog statistics for Spark."
  type        = string
  default     = "@@crawler_schedule_cron@@"
}

variable "athena_workgroup" {
  description = "Companion Athena workgroup used for post-processing and validation queries."
  type        = string
  default     = "@@athena_workgroup@@"
}

variable "warehouse_size" {
  description = "Accepted for cross-variant parity; consumed by the Redshift variant only."
  type        = string
  default     = "@@warehouse_size@@"
}

variable "release_label" {
  description = "EMR Serverless runtime release; pin it so reruns are reproducible."
  type        = string
  default     = "emr-7.0.0"
}

variable "spark_version" {
  description = "Spark version carried by the nominated release label."
  type        = string
  default     = "3.5.0"
}

variable "maximum_cpu" {
  description = "vCPU ceiling for a single job run (caps a runaway shuffle)."
  type        = string
  default     = "100 vCPU"
}

variable "maximum_memory" {
  description = "Memory ceiling for a single job run."
  type        = string
  default     = "400 GB"
}

variable "maximum_disk" {
  description = "Local scratch ceiling for a single job run."
  type        = string
  default     = "1 TB"
}
