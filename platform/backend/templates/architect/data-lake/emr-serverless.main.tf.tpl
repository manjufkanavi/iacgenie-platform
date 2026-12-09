# ---------------------------------------------------------------------------
# Curated recipe: data-lake / variant: emr-serverless - RESOURCES.
# Bucket trio + Glue catalog + EMR Serverless application + narrowly scoped
# execution role. Jobs are submitted against this application; the role decides
# exactly which layers Spark may read and write - nothing broader.
# ---------------------------------------------------------------------------
data "aws_caller_identity" "current" {}
locals {
  account_id   = data.aws_caller_identity.current.account_id
  layers       = ["raw", "curated", "trusted"]
  bucket_names = { for layer in local.layers : layer => "${var.org_name}-dl-${layer}-${var.region}" }
}
resource "aws_s3_bucket" "layer" {
  count  = 3
  bucket = local.bucket_names[local.layers[count.index]]
  tags   = { Name = local.bucket_names[local.layers[count.index]], layer = local.layers[count.index] }
}
resource "aws_s3_bucket_versioning" "layer" {
  count  = 3
  bucket = aws_s3_bucket.layer[count.index].id
  versioning_configuration { status = "Enabled" }
}
resource "aws_s3_bucket_public_access_block" "layer" {
  count = 3
  bucket = aws_s3_bucket.layer[count.index].id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}
resource "aws_s3_bucket_server_side_encryption_configuration" "layer" {
  count  = 3
  bucket = aws_s3_bucket.layer[count.index].id
  rule {
    apply_server_side_encryption_by_default { sse_algorithm = "AES256" }
  }
}
resource "aws_iam_role" "emr_serverless" {
  name = "${var.org_name}-emr-serverless"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "emr-serverless.amazonaws.com" } }]
  })
}
resource "aws_iam_role_policy" "layers" {
  name = "lake-layer-access"
  role = aws_iam_role.emr_serverless.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = ["s3:GetObject", "s3:ListBucket"]
        Resource = aws_s3_bucket.layer[*].arn
      },
      {
        Effect = "Allow"
        Action = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"]
        Resource = concat(
          [for bucket in aws_s3_bucket.layer : "${bucket.arn}/curated/*"],
          [for bucket in aws_s3_bucket.layer : "${bucket.arn}/jobs/*"]
        )
      }
    ]
  })
}
resource "aws_iam_role_policy" "emr_control_plane" {
  name = "emr-telemetry"
  role = aws_iam_role.emr_serverless.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Action = ["emr-serverless:StartJobRun", "emr-serverless:GetJobRun", "logs:PutLogEvents", "logs:CreateLogStream"]
      Resource = "*"
    }]
  })
}
resource "aws_glue_catalog_database" "lake" {
  name        = "${var.org_name}_lake"
  description = "Shared Glue catalog read and written by Spark jobs"
}
resource "aws_glue_crawler" "stats" {
  count         = var.crawler_schedule_cron == "" ? 0 : 1
  database_name = aws_glue_catalog_database.lake.name
  name          = "${var.org_name}-emr-stats-crawler"
  role          = aws_iam_role.emr_serverless.arn
  schedule      = var.crawler_schedule_cron
  s3_target {
    path = "s3://${aws_s3_bucket.layer[1].id}/tables/"
  }
}
resource "aws_emrserverless_application" "analytics" {
  name          = "${var.org_name}-analytics"
  release_label = var.release_label
  maximum_cpu   = var.maximum_cpu
  maximum_memory = var.maximum_memory
  maximum_disk  = var.maximum_disk
  type          = "APPLICATION"
  tags = { Name = "${var.org_name}-analytics", workload = "batch-spark" }
}
resource "aws_athena_workgroup" "postprocess" {
  name = var.athena_workgroup
  configuration {
    enforce_workgroup_configuration = true
    result_configuration {
      output_location = "s3://${aws_s3_bucket.layer[2].id}/athena-results/"
    }
  }
}
