# ---------------------------------------------------------------------------
# Curated recipe: saas-backend / variant: dynamodb - RESOURCES.
# Table + streams/PITR durability, plus an OPTIONAL DAX cluster gated by its own
# boolean. Everything optional here is a `count` ternary so the file stays linear
# and independently parsable whatever the flags say.
# ---------------------------------------------------------------------------
locals {
  az_suffixes      = ["a", "b"]
  billing_mode     = var.table_billing == "provisioned" ? "PROVISIONED" : "PAY_PER_REQUEST"
  provisioned_only = var.table_billing == "provisioned" ? [1] : []
  prefix           = var.app_name
}
resource "aws_dynamodb_table" "this" {
  name         = "${local.prefix}-store"
  billing_mode = local.billing_mode
  hash_key     = var.hash_key
  range_key    = var.range_key

  attribute {
    name = var.hash_key
    type = "S"
  }
  attribute {
    name = var.range_key
    type = "S"
  }

  dynamic "read_capacity" {
    for_each = local.provisioned_only
    content { read_capacity = var.read_capacity }
  }

  dynamic "write_capacity" {
    for_each = local.provisioned_only
    content { write_capacity = var.write_capacity }
  }

  stream_enabled   = true
  stream_view_type = "NEW_IMAGE"
  server_side_encryption { enabled = true }
  point_in_time_recovery { enabled = true }
  deletion_protection_enabled = false
  tags             = { Name = "${local.prefix}-store" }
  lifecycle { prevent_destroy = false }
}
resource "aws_vpc" "dax" {
  count              = var.enable_cache ? 1 : 0
  cidr_block         = var.vpc_cidr
  enable_dns_support = true
  tags               = { Name = "${local.prefix}-dax-vpc" }
}
resource "aws_subnet" "dax" {
  count             = var.enable_cache ? 2 : 0
  vpc_id            = aws_vpc.dax[0].id
  cidr_block        = cidrsubnet(var.vpc_cidr, 8, count.index)
  availability_zone = "${var.region}${element(local.az_suffixes, count.index)}"
  tags              = { Name = "${local.prefix}-dax-${count.index + 1}" }
}
resource "aws_security_group" "dax" {
  count       = var.enable_cache ? 1 : 0
  name_prefix = "${local.prefix}-dax-"
  description = "DAX cluster access for ${var.app_name}"
  vpc_id      = aws_vpc.dax[0].id
  ingress {
    description = "Memcached protocol used by DAX"
    from_port   = 8111
    to_port     = 8111
    protocol    = "tcp"
    cidr_blocks = [var.vpc_cidr]
  }
  egress {
    from_port = 0
    to_port = 0
    protocol = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
  tags      = { Name = "${local.prefix}-dax-sg" }
  lifecycle { create_before_destroy = true }
}
resource "aws_dynamodb_table" "lock" {
  name         = "${local.prefix}-locks"
  billing_mode = "PAY_PER_REQUEST"
  hash_key     = "lock_id"
  attribute {
    name = "lock_id"
    type = "S"
  }
  server_side_encryption { enabled = true }
  tags = { Name = "${local.prefix}-locks", purpose = "distributed-leasing" }
}
resource "aws_dax_cluster" "this" {
  count                  = var.enable_cache ? 1 : 0
  cluster_name           = substr("${local.prefix}-dax", 0, 28)
  node_type              = "dax.t3.small"
  replication_factor     = 1
  description            = "In-memory accelerator for ${var.app_name}"
  port                   = 8111
  parameter_group_name   = "default.dax1.0"
  notification_arn       = null
  subnet_group_name      = aws_dax_subnet_group.this[0].name
  security_group_ids     = [aws_security_group.dax[0].id]
  server_side_encryption { enabled = true }
  maintain_node_counts_through_scale_down = false
}
resource "aws_dax_subnet_group" "this" {
  count       = var.enable_cache ? 1 : 0
  name        = "${local.prefix}-dax-subnets"
  description = "Subnets for the ${var.app_name} DAX cluster"
  subnet_ids  = aws_subnet.dax[*].id
}
