# ---------------------------------------------------------------------------
# Curated recipe: saas-backend / variant: dynamodb - OUTPUTS
# Table handles plus the accelerator address when DAX was requested. Consumers
# should prefer the DAX endpoint only when the cache flag is on, and fall back to
# the regional table endpoint otherwise.
# ---------------------------------------------------------------------------

output "table_name" {
  description = "Primary table name."
  value       = aws_dynamodb_table.this.name
}

output "table_arn" {
  description = "Table ARN for IAM policies scoped to this resource."
  value       = aws_dynamodb_table.this.arn
}

output "table_stream_arn" {
  description = "DynamoDB Streams ARN feeding fan-out consumers (Kinesis Data Firehose, Lambda)."
  value       = aws_dynamodb_table.this.stream_arn
}

output "billing_mode" {
  description = "Billing mode actually applied (PAY_PER_REQUEST or PROVISIONED)."
  value       = aws_dynamodb_table.this.billing_mode
}

output "hash_key" {
  description = "Partition key attribute the application must populate."
  value       = aws_dynamodb_table.this.hash_key
}

output "range_key" {
  description = "Sort key attribute, or null when the table has no composite key."
  value       = aws_dynamodb_table.this.range_key
}

output "lock_table_name" {
  description = "Auxiliary table suited to lease/leader-election rows."
  value       = aws_dynamodb_table.lock.name
}

output "accelerator_enabled" {
  description = "Whether the DAX cluster was created."
  value       = var.enable_cache
}

output "dax_primary_endpoint" {
  description = "DAX configuration endpoint when enabled, otherwise null."
  value       = var.enable_cache ? aws_dax_cluster.this[0].dg_endpoint_address : null
}

output "point_in_time_recovery" {
  description = "Restore window configuration reported by AWS."
  value       = aws_dynamodb_table.this.point_in_time_recovery
}
