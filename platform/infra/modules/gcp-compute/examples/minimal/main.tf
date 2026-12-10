# Validate-only reference wiring for the gcp-compute module (no credentials,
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

module "compute" {
  source = "../.."

  project_id = "example-iacgenie"
  name       = "example-api"
  labels     = { environment = "dev" }

  machine_type         = "e2-small"
  boot_image_family    = "debian-12"
  boot_disk_type       = "pd-balanced"
  network_self_link    = "https://www.googleapis.com/compute/v1/projects/example-iacgenie/global/networks/example-vpc"
  subnetwork_self_link = "https://www.googleapis.com/compute/v1/projects/example-iacgenie/regions/us-central1/subnetworks/example-private-us-central1"
  network_tags         = ["web"]

  instance_groups = {
    central = {
      region      = "us-central1"
      target_size = 2
      autoscaling = { min = 1, max = 6 }
    }
  }

  standalone_instances = {
    example-debug = {
      zone = "us-central1-a"
    }
  }
}

output "instance_template_self_link" {
  value = module.compute.instance_template_self_link
}
