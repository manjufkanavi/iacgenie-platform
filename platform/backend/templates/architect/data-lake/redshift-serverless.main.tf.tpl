# ---------------------------------------------------------------------------
# Curated recipe: data-lake / variant: redshift-serverless - RESOURCES.
# Landing bucket trio + warehouse namespace/workgroup + ingest role. Business
# sizes map to RPU counts through a lookup table, so the parameter stays a
# decision an owner can make rather than a benchmark they must run.
# ---------------------------------------------------------------------------
data "aws_caller_identity" "current" {}
locals {
  account_id      = data.aws_caller_identity.current.account_id
  layers          = ["raw", "curated", "trusted"]
  bucket_names    = { for layer in local.layers : layer => "${var.org_name}-dl-${layer}-${var.region}" }
  rpu_by_size     = { Small = 8, Medium = 32, Large = 128 }
  base_capacity   = lookup(local.rpu_by_size, var.warehouse_size, 8)
}
resource "aws_vpc" "warehouse" {
  cidr_block           = var.vpc_cidr
  enable_dns_support   = true
  enable_dns_hostnames = true
  tags                 = { Name = "${var.org_name}-wh-vpc" }
}
resource "aws_subnet" "warehouse" {
  count             = 2
  vpc_id            = aws_vpc.warehouse.id
  cidr_block        = cidrsubnet(var.vpc_cidr, 8, count.index)
  availability_zone = "${var.region}${count.index == 0 ? "a" : "b"}"
  tags              = { Name = "${var.org_name}-wh-${count.index + 1}" }
}
resource "aws_security_group" "warehouse" {
  name_prefix = "${var.org_name}-wh-"
  description = "Redshift endpoint reachable from the BI tier only"
  vpc_id      = aws_vpc.warehouse.id
  ingress {
    description = "PostgreSQL wire protocol"
    from_port   = 5439
    to_port     = 5439
    protocol    = "tcp"
    cidr_blocks = var.allowed_cidrs
  }
  egress {
    from_port = 0
    to_port = 0
    protocol = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
  tags      = { Name = "${var.org_name}-wh-sg" }
  lifecycle { create_before_destroy = true }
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
resource "aws_iam_role" "ingest" {
  name = "${var.org_name}-redshift-ingest"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{ Action = "sts:AssumeRole", Effect = "Allow", Principal = { Service = "redshift.amazonaws.com" } }]
  })
}
resource "aws_iam_role_policy" "landing_zone" {
  name = "landing-zone-read"
  role = aws_iam_role.ingest.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect = "Allow"
      Action = ["s3:GetObject", "s3:ListBucket"]
      Resource = distinct(flatten([aws_s3_bucket.layer[*].arn, [for bucket in aws_s3_bucket.layer : "${bucket.arn}/*"]]))
    }]
  })
}
resource "aws_redshiftserverless_namespace" "lake" {
  namespace_name         = "${var.org_name}-lake"
  admin_username         = var.admin_username
  manage_admin_password  = true
  db_name                = "analytics"
  iam_roles              = [aws_iam_role.ingest.arn]
  snapshot_copy_retention_period = var.snapshot_retention_days
  enhancement            = "default"
  tags                   = { Name = "${var.org_name}-lake" }
}
resource "aws_redshiftserverless_workgroup" "bi" {
  workgroup_name     = "${var.org_name}-bi"
  namespace_name     = aws_redshiftserverless_namespace.lake.namespace_id
  base_capacity      = local.base_capacity
  enhance_vpc_routing = true
  publicly_accessible = false
  config_parameters {
    parameter_key   = "enable_user_activity_logging"
    parameter_value = "true"
  }
  final_snapshot_identifier = "${var.org_name}-bi-final"
  tags                      = { Name = "${var.org_name}-bi", size = var.warehouse_size }
}
resource "aws_glue_catalog_database" "profile" {
  name        = "${var.org_name}_landing"
  description = "Profiles the landing zone ahead of warehouse loads"
}
resource "aws_glue_crawler" "landing" {
  count         = var.crawler_schedule_cron == "" ? 0 : 1
  database_name = aws_glue_catalog_database.profile.name
  name          = "${var.org_name}-landing-crawler"
  role          = aws_iam_role.ingest.arn
  schedule      = var.crawler_schedule_cron
  s3_target {
    path = "s3://${aws_s3_bucket.layer[0].id}/incoming/"
  }
}
resource "aws_athena_workgroup" "federated" {
  name = var.athena_workgroup
  configuration {
    enforce_workgroup_configuration = true
    result_configuration {
      output_location = "s3://${aws_s3_bucket.layer[2].id}/athena-results/"
    }
  }
}
