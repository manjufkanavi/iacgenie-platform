# ---------------------------------------------------------------------------
# Curated recipe: saas-backend / variant: rds-postgres - RESOURCES.
# Isolated data-tier VPC (NO internet gateway on purpose) + RDS PostgreSQL +
# optional ElastiCache. A datastore has no business holding a public route.
# ---------------------------------------------------------------------------
locals {
  az_suffixes = ["a", "b"]
  prefix      = var.app_name
}
resource "aws_vpc" "this" {
  cidr_block           = var.vpc_cidr
  enable_dns_support   = true
  enable_dns_hostnames = true
  tags                 = { Name = "${local.prefix}-data-vpc" }
}
resource "aws_subnet" "data" {
  count             = 2
  vpc_id            = aws_vpc.this.id
  cidr_block        = cidrsubnet(var.vpc_cidr, 8, count.index)
  availability_zone = "${var.region}${element(local.az_suffixes, count.index)}"
  tags              = { Name = "${local.prefix}-data-${count.index + 1}" }
}
resource "aws_db_parameter_group" "this" {
  name_prefix = "${local.prefix}-pg-"
  family      = "postgres16"
  parameter {
    name  = "log_min_duration_statement"
    value = "1000"
  }
  lifecycle { create_before_destroy = true }
}
resource "aws_db_subnet_group" "this" {
  name       = "${local.prefix}-db-subnets"
  subnet_ids = aws_subnet.data[*].id
  tags       = { Name = "${local.prefix}-db-subnets" }
}
resource "aws_security_group" "db" {
  name_prefix = "${local.prefix}-db-"
  description = "PostgreSQL reachable only from the caller CIDRs"
  vpc_id      = aws_vpc.this.id
  ingress {
    description = "PostgreSQL"
    from_port   = 5432
    to_port     = 5432
    protocol    = "tcp"
    cidr_blocks = var.allowed_cidrs
  }
  egress {
    from_port = 0
    to_port = 0
    protocol = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
  tags      = { Name = "${local.prefix}-db-sg" }
  lifecycle { create_before_destroy = true }
}
resource "aws_security_group" "cache" {
  count       = var.enable_cache ? 1 : 0
  name_prefix = "${local.prefix}-cache-"
  description = "Redis protocol reachable only from the caller CIDRs"
  vpc_id      = aws_vpc.this.id
  ingress {
    description = "Valkey/Redis"
    from_port   = 6379
    to_port     = 6379
    protocol    = "tcp"
    cidr_blocks = var.allowed_cidrs
  }
  egress {
    from_port = 0
    to_port = 0
    protocol = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
  tags      = { Name = "${local.prefix}-cache-sg" }
  lifecycle { create_before_destroy = true }
}
resource "aws_db_instance" "this" {
  identifier        = "${local.prefix}-pg"
  engine            = "postgres"
  engine_version    = var.engine_version
  instance_class    = var.db_instance_class
  allocated_storage = var.allocated_storage
  max_allocated_storage = var.allocated_storage * 4
  storage_type      = "gp3"
  storage_encrypted = true
  multi_az          = var.multi_az
  db_name           = replace(local.prefix, "-", "_")
  username          = var.master_username
  manage_master_user_password = true
  db_subnet_group_name   = aws_db_subnet_group.this.name
  vpc_security_group_ids = [aws_security_group.db.id]
  parameter_group_name   = aws_db_parameter_group.this.name
  publicly_accessible    = false
  backup_retention_period = var.backup_retention_days
  deletion_protection     = !var.multi_az
  performance_insights_enabled = true
  skip_final_snapshot       = !var.multi_az
  copy_tags_to_snapshot     = true
  tags                      = { Name = "${local.prefix}-pg" }
}
resource "aws_elasticache_subnet_group" "this" {
  count      = var.enable_cache ? 1 : 0
  name       = "${local.prefix}-cache-subnets"
  subnet_ids = aws_subnet.data[*].id
}
resource "aws_elasticache_replication_group" "this" {
  count                       = var.enable_cache ? 1 : 0
  replication_group_id        = substr("${local.prefix}-cache", 0, 40)
  description                 = "Cache in front of ${var.app_name}"
  engine                      = "redis"
  engine_version              = "7.1"
  node_type                   = "cache.t4g.micro"
  num_cache_clusters          = 1
  port                        = 6379
  parameter_group_name        = "default.redis7"
  subnet_group_name           = aws_elasticache_subnet_group.this[0].name
  security_group_ids          = [aws_security_group.cache[0].id]
  automatic_failover_enabled  = false
  at_rest_encryption_enabled  = true
  transit_encryption_enabled  = true
}
