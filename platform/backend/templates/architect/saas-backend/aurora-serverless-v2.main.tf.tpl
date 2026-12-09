# ---------------------------------------------------------------------------
# Curated recipe: saas-backend / variant: aurora-serverless-v2 - RESOURCES.
# Isolated VPC + Aurora PostgreSQL Serverless v2 cluster + optional cache.
# Scale-to-zero is expressed through min_capacity, so the on_demand/provisioned
# switch is DATA (a variable) rather than duplicated resource blocks.
# ---------------------------------------------------------------------------
locals {
  az_suffixes    = ["a", "b"]
  instance_count = var.multi_az ? 2 : 1
  # on_demand may idle to zero ACUs; provisioned keeps a warm floor.
  min_capacity = var.capacity_mode == "provisioned" ? max(var.min_acu, 1) : var.min_acu
  prefix       = var.app_name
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
resource "aws_db_subnet_group" "this" {
  name       = "${local.prefix}-aurora-subnets"
  subnet_ids = aws_subnet.data[*].id
  tags       = { Name = "${local.prefix}-aurora-subnets" }
}
resource "aws_security_group" "db" {
  name_prefix = "${local.prefix}-aurora-"
  description = "Aurora PostgreSQL reachable only from the caller CIDRs"
  vpc_id      = aws_vpc.this.id
  ingress {
    description = "PostgreSQL wire protocol"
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
  tags      = { Name = "${local.prefix}-aurora-sg" }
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
resource "aws_rds_cluster" "this" {
  cluster_identifier       = "${local.prefix}-aurora"
  engine                   = "aurora-postgresql"
  engine_mode              = "provisioned"
  engine_version           = var.engine_version
  database_name            = replace(local.prefix, "-", "_")
  master_username          = var.master_username
  manage_master_user_password = true
  storage_encrypted        = true
  db_subnet_group_name     = aws_db_subnet_group.this.name
  vpc_security_group_ids   = [aws_security_group.db.id]
  serverlessv2_scaling_configuration {
    min_capacity = local.min_capacity
    max_capacity = var.max_acu
    seconds_until_auto_pause = 300
  }
  backup_retention_period = 7
  deletion_protection     = var.multi_az
  skip_final_snapshot     = !var.multi_az
  copy_tags_to_snapshot   = true
  tags                    = { Name = "${local.prefix}-aurora" }
}
resource "aws_rds_cluster_instance" "writer" {
  count              = local.instance_count
  identifier         = "${local.prefix}-aurora-${count.index + 1}"
  cluster_identifier = aws_rds_cluster.this.id
  instance_class     = "db.serverless"
  engine             = aws_rds_cluster.this.engine
  engine_version     = aws_rds_cluster.this.engine_version
  publicly_accessible = false
  auto_increment     = false
}
resource "aws_elasticache_subnet_group" "this" {
  count      = var.enable_cache ? 1 : 0
  name       = "${local.prefix}-cache-subnets"
  subnet_ids = aws_subnet.data[*].id
}
resource "aws_elasticache_replication_group" "this" {
  count                      = var.enable_cache ? 1 : 0
  replication_group_id       = substr("${local.prefix}-cache", 0, 40)
  description                = "Cache in front of ${var.app_name}"
  engine                     = "redis"
  engine_version             = "7.1"
  node_type                  = "cache.t4g.micro"
  num_cache_clusters         = 1
  port                       = 6379
  parameter_group_name       = "default.redis7"
  subnet_group_name          = aws_elasticache_subnet_group.this[0].name
  security_group_ids         = [aws_security_group.cache[0].id]
  automatic_failover_enabled = false
  at_rest_encryption_enabled = true
  transit_encryption_enabled = true
}
