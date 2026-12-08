# [iacgenie-sim] sim_native template pack — Floci-ready, curated by VFY-3.3.
terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}

provider "aws" {
  region                      = "us-east-1"
  access_key                  = "test"
  secret_key                  = "test"
  skip_credentials_validation = true
  skip_requesting_account_id  = true
  skip_metadata_api_check     = true
  s3_use_path_style           = true

  endpoints {
    dynamodb = "{ep}"
    s3       = "{ep}"
    sqs      = "{ep}"
  }
}

variable "name_prefix" {
  type    = string
  description = "Session-scoped name prefix (materializer pins it to iacgenie-<session-id>). No default ON PURPOSE."
}

variable "iacgenie_session" {
  type    = string
  description = "IaCGenie session id this stack belongs to (attribution + GC safety)."
}

resource "aws_s3_bucket" "assets" {
  bucket = "${var.name_prefix}-assets"

  tags = {
    Project   = "iacgenie"
    Session   = var.iacgenie_session
    ManagedBy = "opentofu"
  }
}

resource "aws_dynamodb_table" "locks" {
  name         = "${var.name_prefix}-locks"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "id"

  attribute {
    name = "id"
    type = "S"
  }

  tags = {
    Project   = "iacgenie"
    Session   = var.iacgenie_session
    ManagedBy = "opentofu"
  }
}

resource "aws_sqs_queue" "events" {
  name = "${var.name_prefix}-events"

  tags = {
    Project   = "iacgenie"
    Session   = var.iacgenie_session
    ManagedBy = "opentofu"
  }
}
