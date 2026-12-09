# ---------------------------------------------------------------------------
# Curated recipe: saas-backend / variant: rds-postgres - OUTPUTS
# Connection facts only. The master PASSWORD is deliberately absent: RDS keeps
# it in Secrets Manager and the application retrieves it through its own role.
# ---------------------------------------------------------------------------

output "db_instance_identifier" {
  description = "Identifier usable with `aws rds describe-db-instances`."
  value       = aws_db_instance.this.identifier
}

output "db_endpoint" {
  description = "Host:port writers connect to."
  value       = aws_db_instance.this.endpoint
}

output "db_reader_endpoint" {
  description = "Read-only endpoint; identical to the writer while multi_az is false."
  value       = aws_db_instance.this.read_replica_identifiers
}

output "db_port" {
  description = "Listening port (5432)."
  value       = aws_db_instance.this.port
}

output "db_name" {
  description = "Default database created with the instance."
  value       = aws_db_instance.this.db_name
}

output "master_secret_arn" {
  description = "Secrets Manager ARN holding the generated master credential."
  value       = aws_db_instance.this.master_user_secret[0].secret_arn
  sensitive   = true
}

output "db_security_group_id" {
  description = "Security group to allow from the application tier."
  value       = aws_security_group.db.id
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

output "subnet_ids" {
  description = "Private subnets backing the subnet group."
  value       = aws_subnet.data[*].id
}
