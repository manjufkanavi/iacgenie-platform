# Validate-only reference wiring for the gcp-gke module (no credentials,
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

module "gke" {
  source = "../.."

  project_id = "example-iacgenie"
  name       = "example-gke"
  region     = "us-central1"

  network    = "https://www.googleapis.com/compute/v1/projects/example-iacgenie/global/networks/example-vpc"
  subnetwork = "https://www.googleapis.com/compute/v1/projects/example-iacgenie/regions/us-central1/subnetworks/example-private-us-central1"

  enable_private_nodes   = true
  master_ipv4_cidr_block = "172.16.0.0/28"
  resource_labels        = { environment = "dev" }

  node_pools = {
    general = {
      machine_type = "e2-standard-4"
      autoscaling  = { min = 1, max = 5 }
    }
    spot-batch = {
      machine_type  = "e2-standard-2"
      spot          = true
      disk_type     = "pd-balanced"
      initial_count = 2
    }
  }
}

output "cluster_endpoint" {
  value = module.gke.endpoint
}
