# ---------------------------------------------------------------------------
# Curated recipe: data-lake / variant: redshift-serverless - OUTPUTS
# Warehouse endpoints and the capacity actually purchased. The admin password is
# never emitted: `manage_admin_password` keeps it inside Redshift's own vault.
# ---------------------------------------------------------------------------

output "namespace_name" {
  description = "Namespace identifier clients connect through."
  value       = aws_redshiftserverless_namespace.lake.namespace_id
}

output "workgroup_name" {
  description = "Workgroup BI tools should target."
  value       = aws_redshiftserverless_workgroup.bi.workgroup_name
}

output "endpoint_address" {
  description = "Hostname of the warehouse endpoint."
  value       = aws_redshiftserverless_workgroup.bi.endpoint
}

output "port" {
  description = "Warehouse port (5439)."
  value       = aws_redshiftserverless_workgroup.bi.port
}

output "base_capacity_rpu" {
  description = "RPU capacity bought by the chosen business size."
  value       = local.base_capacity
}

output "requested_size" {
  description = "Business size label the capacity was derived from."
  value       = var.warehouse_size
}

output "landing_bucket" {
  description = "Raw landing bucket fed by producers and read by COPY."
  value       = aws_s3_bucket.layer[0].bucket
}

output "curated_bucket" {
  description = "Intermediate bucket for staged transforms."
  value       = aws_s3_bucket.layer[1].bucket
}

output "trusted_bucket" {
  description = "Certified bucket plus Athena federation results."
  value       = aws_s3_bucket.layer[2].bucket
}

output "ingest_role_arn" {
  description = "Role granted to the warehouse for landing-zone reads."
  value       = aws_iam_role.ingest.arn
}

output "snapshot_retention_days" {
  description = "Automatic snapshot retention configured on the namespace."
  value       = var.snapshot_retention_days
}
