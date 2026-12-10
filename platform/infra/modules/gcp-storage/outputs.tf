output "buckets" {
  description = "Managed buckets keyed by their var.buckets key, with the locator facts downstream stacks consume."
  value = {
    for key, b in google_storage_bucket.bucket : key => {
      id            = b.id
      name          = b.name
      url           = b.url
      self_link     = b.self_link
      location      = b.location
      storage_class = b.storage_class
    }
  }
}

output "bucket_names" {
  description = "Final GCS bucket names (\"<name_prefix>-<key>\") as a list — handy for IAM bindings and generator summaries."
  value       = [for b in google_storage_bucket.bucket : b.name]
}

output "bucket_urls" {
  description = "gs:// URLs keyed by var.buckets key."
  value       = { for key, b in google_storage_bucket.bucket : key => b.url }
}
