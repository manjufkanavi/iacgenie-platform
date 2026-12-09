# ---------------------------------------------------------------------------
# Curated recipe: data-lake / variant: emr-serverless - OUTPUTS
# Submission coordinates: point `aws emr-serverless start-job-run` at the
# application id, and read/write the layer buckets through these names.
# ---------------------------------------------------------------------------

output "application_id" {
  description = "EMR Serverless application id used when submitting job runs."
  value       = aws_emrserverless_application.analytics.id
}

output "application_name" {
  description = "Human-readable application name."
  value       = aws_emrserverless_application.analytics.name
}

output "release_label" {
  description = "Runtime release pinned for reproducibility."
  value       = var.release_label
}

output "spark_version" {
  description = "Spark version implied by the pinned release label."
  value       = var.spark_version
}

output "job_role_arn" {
  description = "Execution role assumed by every Spark job run."
  value       = aws_iam_role.emr_serverless.arn
}

output "raw_bucket" {
  description = "Intake bucket - jobs read raw payloads from here."
  value       = aws_s3_bucket.layer[0].bucket
}

output "curated_bucket" {
  description = "Jobs write transformed tables here."
  value       = aws_s3_bucket.layer[1].bucket
}

output "trusted_bucket" {
  description = "Certified output bucket plus Athena result staging."
  value       = aws_s3_bucket.layer[2].bucket
}

output "glue_database" {
  description = "Catalog database shared between Spark and Athena."
  value       = aws_glue_catalog_database.lake.name
}

output "resource_ceiling" {
  description = "Per-job ceilings protecting the account from a runaway shuffle."
  value = {
    cpu = var.maximum_cpu
    memory = var.maximum_memory
    disk = var.maximum_disk
  }
}

output "account_id" {
  description = "Resolving account id for cross-account catalog sharing."
  value       = local.account_id
}
