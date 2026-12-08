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
    ssm      = "{ep}"
    sns      = "{ep}"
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

resource "aws_s3_bucket_versioning" "assets" {
  bucket = aws_s3_bucket.assets.id

  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_dynamodb_table" "jobs" {
  name         = "${var.name_prefix}-jobs"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"
  range_key    = "sk"

  attribute {
    name = "pk"
    type = "S"
  }

  attribute {
    name = "sk"
    type = "S"
  }

  tags = {
    Project   = "iacgenie"
    Session   = var.iacgenie_session
    ManagedBy = "opentofu"
  }
}

resource "aws_sqs_queue" "tasks_dlq" {
  name = "${var.name_prefix}-tasks-dlq"

  tags = {
    Project   = "iacgenie"
    Session   = var.iacgenie_session
    ManagedBy = "opentofu"
  }
}

resource "aws_sqs_queue" "tasks" {
  name                       = "${var.name_prefix}-tasks"
  visibility_timeout_seconds = 300

  # Inline redrive to the DLQ. The AWS provider spells a redrive policy as a JSON
  # policy STRING (camelCase, per the SQS API) — there is no block form for it.
  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.tasks_dlq.arn
    maxReceiveCount     = 3
  })

  tags = {
    Project   = "iacgenie"
    Session   = var.iacgenie_session
    ManagedBy = "opentofu"
  }
}

resource "aws_sns_topic" "updates" {
  name = "${var.name_prefix}-updates"

  tags = {
    Project   = "iacgenie"
    Session   = var.iacgenie_session
    ManagedBy = "opentofu"
  }
}

resource "aws_ssm_parameter" "config" {
  name  = "/${var.name_prefix}/config"
  type  = "String"
  value = "v1"

  tags = {
    Project   = "iacgenie"
    Session   = var.iacgenie_session
    ManagedBy = "opentofu"
  }
}

resource "aws_ssm_parameter" "flags" {
  name  = "/${var.name_prefix}/flags"
  type  = "String"
  value = "dark_ui=false"

  tags = {
    Project   = "iacgenie"
    Session   = var.iacgenie_session
    ManagedBy = "opentofu"
  }
}
