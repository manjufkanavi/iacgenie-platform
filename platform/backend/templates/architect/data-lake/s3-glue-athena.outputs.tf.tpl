# ---------------------------------------------------------------------------
# Curated recipe: data-lake / variant: s3-glue-athena - OUTPUTS
# Lake coordinates: the three layer buckets, the catalog database analysts query
# and the workgroup their console session should be pointed at.
# ---------------------------------------------------------------------------

output "raw_bucket" {
  description = "Immutable intake bucket - producers write here, nobody edits in place."
  value       = aws_s3_bucket.layer[0].bucket
}

output "curated_bucket" {
  description = "Tidied, partitioned tables consumed by dashboards and notebooks."
  value       = aws_s3_bucket.layer[1].bucket
}

output "trusted_bucket" {
  description = "Certified datasets plus Athena query results."
  value       = aws_s3_bucket.layer[2].bucket
}

output "bucket_names_by_layer" {
  description = "Convenience mapping of layer name to bucket name."
  value       = local.bucket_names
}

output "glue_database" {
  description = "Glue Data Catalog database holding crawled tables."
  value       = aws_glue_catalog_database.lake.name
}

output "athena_workgroup" {
  description = "Workgroup enforcing the scan budget and result location."
  value       = aws_athena_workgroup.analysts.name
}

output "scan_budget_bytes" {
  description = "Per-query scan ceiling applied by the workgroup."
  value       = var.athena_scan_budget_bytes
}

output "crawler_schedule" {
  description = "Schedule driving the raw crawler, or null when crawling is manual."
  value       = var.crawler_schedule_cron == "" ? null : var.crawler_schedule_cron
}

output "kms_key_arn" {
  description = "Customer-managed key encrypting every layer."
  value       = aws_kms_key.lake.arn
}

output "account_id" {
  description = "Resolving account id, handy for cross-account grants."
  value       = local.account_id
}
