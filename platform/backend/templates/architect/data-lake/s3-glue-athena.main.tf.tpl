# Curated recipe: data-lake / variant: s3-glue-athena - RESOURCES. Raw / curated /
# trusted bucket trio + CMK encryption + Glue crawlers + Athena workgroup. The
# three-layer convention keeps provenance legible: raw is immutable intake,
# curated is tidied Parquet, trusted is certified and query-result bearing.
data "aws_caller_identity" "current" {}
locals {
  account_id = data.aws_caller_identity.current.account_id
  layers     = ["raw", "curated", "trusted"]
  bucket_names = { for layer in local.layers : layer => "${var.org_name}-dl-${layer}-${var.region}" }
}
resource "aws_kms_key" "lake" {
  description             = "Lake encryption key for ${var.org_name}"
  deletion_window_in_days = 30
  enable_key_rotation     = true
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid = "AccountRootAdministration"
        Effect = "Allow"
        Principal = { AWS = "arn:aws:iam::${local.account_id}:root" }
        Action = "kms:*"
        Resource = "*"
      }
    ]
  })
}
resource "aws_kms_alias" "lake" {
  name = "alias/${var.org_name}-lake"
  target_key_id = aws_kms_key.lake.key_id
}
resource "aws_s3_bucket" "layer" {
  count  = 3
  bucket = local.bucket_names[local.layers[count.index]]
  tags   = { Name = local.bucket_names[local.layers[count.index]], layer = local.layers[count.index] }
}
resource "aws_s3_bucket_versioning" "layer" {
  count                          = 3
  bucket                         = aws_s3_bucket.layer[count.index].id
  versioning_configuration { status = "Enabled" }
}
resource "aws_s3_bucket_server_side_encryption_configuration" "layer" {
  count  = 3
  bucket = aws_s3_bucket.layer[count.index].id
  rule {
    apply_server_side_encryption_by_default {
      kms_master_key_id = aws_kms_key.lake.arn
      sse_algorithm     = "aws:kms"
    }
  }
}
resource "aws_s3_bucket_public_access_block" "layer" {
  count                   = 3
  bucket                  = aws_s3_bucket.layer[count.index].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}
resource "aws_s3_bucket_lifecycle_configuration" "raw" {
  bucket = aws_s3_bucket.layer[0].id
  rule {
    id     = "tier-raw-intake"
    status = "Enabled"
    transition {
      days          = var.raw_transition_days
      storage_class = "STANDARD_IA"
    }
    expiration { days = 3650 }
  }
}
resource "aws_iam_role" "glue" {
  name = "${var.org_name}-glue-crawler"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "glue.amazonaws.com" } }]
  })
}
resource "aws_iam_role_policy_attachment" "glue_service" {
  role = aws_iam_role.glue.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSGlueServiceRole"
}
resource "aws_iam_role_policy" "glue_layers" {
  name = "lake-layer-access"
  role = aws_iam_role.glue.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Action = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:ListBucket"]
      Resource = flatten([
        aws_s3_bucket.layer[*].arn,
        [for bucket in aws_s3_bucket.layer : "${bucket.arn}/*"]
      ])
    }]
  })
}
resource "aws_glue_catalog_database" "lake" {
  name        = "${var.org_name}_lake"
  description = "Curated Glue catalog for ${var.org_name}"
}
resource "aws_glue_crawler" "raw" {
  count         = var.crawler_schedule_cron == "" ? 0 : 1
  database_name = aws_glue_catalog_database.lake.name
  name          = "${var.org_name}-raw-crawler"
  role          = aws_iam_role.glue.arn
  schedule      = var.crawler_schedule_cron
  s3_target {
    path = "s3://${aws_s3_bucket.layer[0].id}/intake/"
  }
  configuration = jsonencode({ Version = 1.0, CrawlerOutput = { Partitions = { AddOrUpdateBehavior = "InheritNamespace" } } })
}
resource "aws_glue_crawler" "curated" {
  database_name = aws_glue_catalog_database.lake.name
  name          = "${var.org_name}-curated-crawler"
  role          = aws_iam_role.glue.arn
  s3_target {
    path = "s3://${aws_s3_bucket.layer[1].id}/tables/"
  }
}
resource "aws_athena_workgroup" "analysts" {
  name = var.athena_workgroup
  configuration {
    enforce_workgroup_configuration = true
    bytes_scanned_cutoff_per_query  = var.athena_scan_budget_bytes
    result_configuration {
      output_location = "s3://${aws_s3_bucket.layer[2].id}/athena-results/"
      encryption_configuration {
        encryption_option = "SSE_KMS"
        kms_key_arn       = aws_kms_key.lake.arn
      }
    }
  }
}
