# ---------------------------------------------------------------------------
# Curated recipe: containerized-web-app / variant: lambda-apigw
# Layer: input contract (provider wiring + tunables)
#
# The fastest delivery path: no servers, no clusters, no nodes to patch. Billing
# follows invocations, so an idle app costs cents while a spiky one scales to
# thousands of concurrent executions without a capacity conversation.
# the trade-off; provisioned concurrency is the remedy when latency matters.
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
      project     = var.app_name
      environment = var.environment
      recipe      = "containerized-web-app"
      variant     = "lambda-apigw"
      managed_by  = "iacgenie-architect"
    }
  }
}

variable "region" {
  description = "AWS region hosting the function and its edge."
  type        = string
  default     = "@@region@@"
}

variable "app_name" {
  description = "Lowercase, DNS-friendly application name used for naming and tags."
  type        = string
  default     = "@@app_name@@"
}

variable "environment" {
  description = "Deployment lane; becomes the API Gateway stage name."
  type        = string
  default     = "@@environment@@"
}

variable "enable_https" {
  description = "When true the CloudFront edge fronts the API (HTTPS at the edge)."
  type        = bool
  default     = @@enable_https@@
}

variable "container_port" {
  description = "Accepted for cross-variant parity; serverless has no listening port."
  type        = number
  default     = @@container_port@@
}

variable "desired_capacity" {
  description = "Accepted for cross-variant parity; concurrency scales automatically."
  type        = number
  default     = @@desired_capacity@@
}

variable "instance_type" {
  description = "Accepted for cross-variant parity; Lambda bills memory, not instances."
  type        = string
  default     = "@@instance_type@@"
}

variable "runtime" {
  description = "Lambda runtime identifier."
  type        = string
  default     = "nodejs20.x"
}

variable "handler" {
  description = "Entry point inside the packaged function archive."
  type        = string
  default     = "index.handler"
}

variable "artifact_bucket" {
  description = "Bucket holding the zipped function; upload the build before applying."
  type        = string
  default     = ""
}

variable "artifact_key" {
  description = "Object key of the zipped function inside artifact_bucket."
  type        = string
  default     = "functions/app.zip"
}

variable "memory_mb" {
  description = "Function memory allocation (drives CPU proportionally)."
  type        = number
  default     = 512
}

variable "timeout_seconds" {
  description = "Maximum execution time per invocation."
  type        = number
  default     = 30
}
