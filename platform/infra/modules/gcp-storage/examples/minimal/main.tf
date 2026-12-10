# Validate-only reference wiring for the gcp-storage module (no credentials,
# no apply — `tofu init -backend=false && tofu validate` must succeed).
terraform {
  required_version = ">= 1.5.0"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 7.0"
    }
  }
}

provider "google" {
  project = "example-iacgenie"
  region  = "us-central1"
}

module "storage" {
  source = "../.."

  project_id  = "example-iacgenie"
  name_prefix = "example"
  labels      = { environment = "dev" }

  buckets = {
    assets = {
      storage_class = "STANDARD"
      lifecycle_rules = [
        {
          action        = "SET_STORAGE_CLASS"
          age_days      = 30
          storage_class = "NEARLINE"
        },
        {
          action         = "DELETE"
          age_days       = 365
          matches_prefix = ["tmp/"]
        },
      ]
    },
    backups = {
      location           = "EU"
      storage_class      = "COLDLINE"
      versioning_enabled = false
      lifecycle_rules = [
        {
          action             = "DELETE"
          num_newer_versions = 3
          with_state         = "ANY_VERSION"
        },
      ]
    },
  }
}

output "bucket_urls" {
  value = module.storage.bucket_urls
}
