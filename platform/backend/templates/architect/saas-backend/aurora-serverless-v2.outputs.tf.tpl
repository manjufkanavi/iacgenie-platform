# ---------------------------------------------------------------------------
# Curated recipe: saas-backend / variant: aurora-serverless-v2 - OUTPUTS
# Cluster-level facts. No credential material crosses this boundary: the master
# secret lives in Secrets Manager and is surfaced only as an ARN reference.
# ---------------------------------------------------------------------------

output "cluster_identifier" {
  description = "Aurora cluster identifier."
  value       = aws_rds_cluster.this.cluster_identifier
}

output "cluster_endpoint" {
  description = "Writer endpoint for the cluster."
  value       = aws_rds_cluster.this.endpoint
}

output "reader_endpoint" {
  description = "Load-balancing read endpoint across cluster instances."
  value       = aws_rds_cluster.this.reader_endpoint
}

output "cluster_port" {
  description = "Listening port (5432)."
  value       = aws_rds_cluster.this.port
}

output "database_name" {
  description = "Default database created with the cluster."
  value       = aws_rds_cluster.this.database_name
}

output "instance_endpoints" {
  description = "Per-instance endpoints - useful for pinning analytics or batch jobs."
  value       = aws_rds_cluster_instance.writer[*].endpoint
}

output "acu_range" {
  description = "Autoscaling envelope actually applied to the cluster."
  value = {
    min = local.min_capacity
    max = var.max_acu
    mode = var.capacity_mode
  }
}

output "master_secret_arn" {
  description = "Secrets Manager ARN holding the generated master credential."
  value       = aws_rds_cluster.this.master_user_secret[0].secret_arn
  sensitive   = true
}

output "cache_enabled" {
  description = "Whether the ElastiCache replication group was created."
  value       = var.enable_cache
}

output "cache_primary_endpoint" {
  description = "Cache endpoint when enabled, otherwise null."
  value       = var.enable_cache ? aws_elasticache_replication_group.this[0].primary_endpoint_address : null
}

output "vpc_id" {
  description = "Isolated data-tier VPC id."
  value       = aws_vpc.this.id
}
