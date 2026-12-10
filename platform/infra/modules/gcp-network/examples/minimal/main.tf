# Validate-only reference wiring for the gcp-network module (no credentials,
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

module "network" {
  source = "../.."

  project_id = "example-iacgenie"
  name       = "example"

  subnets = [
    {
      subnet_name   = "example-private-us-central1"
      ip_cidr_range = "10.0.1.0/24"
      region        = "us-central1"
      secondary_ranges = {
        pods     = ["10.20.0.0/16"]
        services = ["10.30.0.0/20"]
      }
    },
    {
      subnet_name   = "example-private-us-east1"
      ip_cidr_range = "10.0.2.0/24"
      region        = "us-east1"
    },
  ]

  firewall_rules = [
    {
      name          = "allow-http"
      description   = "Public web ingress"
      direction     = "INGRESS"
      priority      = 900
      action        = "ALLOW"
      protocol      = "tcp"
      ports         = ["80", "443"]
      source_ranges = ["0.0.0.0/0"]
      target_tags   = ["web"]
    },
  ]
}

output "network_self_link" {
  value = module.network.network_self_link
}
