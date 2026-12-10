# Validate-only reference wiring for the gcp-iam module (no credentials,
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

module "iam" {
  source = "../.."

  project_id = "example-iacgenie"

  service_accounts = {
    api-runtime = {
      display_name = "Example API runtime"
      description  = "Runs the containerized API workloads"
    }
    batch-worker = {
      display_name = "Example batch worker"
    }
  }

  custom_roles = {
    artifact_pusher = {
      title       = "Example Artifact Pusher"
      description = "Push containers to the project registry"
      permissions = ["artifactregistry.repositories.uploadArtifacts"]
    }
  }

  project_role_bindings = {
    api_reads_objects = {
      role    = "roles/storage.objectViewer"
      members = ["serviceAccount:api-runtime@example-iacgenie.iam.gserviceaccount.com"]
    }
    workers_get_secrets = {
      role    = "roles/secretmanager.secretAccessor"
      members = ["serviceAccount:batch-worker@example-iacgenie.iam.gserviceaccount.com"]
    }
  }

  workload_identity_bindings = {
    github_actions_ci = {
      service_account = "api-runtime"
      member          = "principalSet://iam.googleapis.com/projects/123456789/locations/global/workloadIdentityPools/github/attribute.repo_example/org_iacgenie"
    }
  }
}

output "service_account_emails" {
  value = module.iam.service_account_emails
}
