# VFY-4.2 nightly compatibility smoke fixture.
#
# Self-contained OpenTofu stack aimed at Floci (http://127.0.0.1:4566):
# S3 + DynamoDB + SQS — the services floci/floci:2.6.0 emulates reliably
# (see infra/docker-compose/docker-compose.base.yml floci notes). Provider
# endpoints/skip-flags mirror what services/sim_profiles.py emits for the
# `transform` profile; credentials are inert test values — never real cloud.
#
# Driven nightly by .github/workflows/nightly-tofu-compat.yml. Local
# reproduction:
#   docker run -d --name floci -p 127.0.0.1:4566:4566 floci/floci:2.6.0
#   cd platform/backend/tests/fixtures/compat_smoke
#   tofu init && tofu plan -out=tfplan && tofu apply -auto-approve tfplan \
#     && tofu destroy -auto-approve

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
    s3       = "http://127.0.0.1:4566"
    dynamodb = "http://127.0.0.1:4566"
    sqs      = "http://127.0.0.1:4566"
  }
}

variable "name_prefix" {
  type    = string
  default = "vfy42-nightly"
}

resource "aws_s3_bucket" "assets" {
  bucket = "${var.name_prefix}-assets"
}

resource "aws_dynamodb_table" "locks" {
  name         = "${var.name_prefix}-locks"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "pk"
  attribute {
    name = "pk"
    type = "S"
  }
}

resource "aws_sqs_queue" "events" {
  name = "${var.name_prefix}-events"
}
