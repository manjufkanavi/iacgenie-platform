output "id" {
  description = "Fully qualified cluster ID."
  value       = google_container_cluster.this.id
}

output "name" {
  description = "Cluster name."
  value       = google_container_cluster.this.name
}

output "endpoint" {
  description = "Control plane endpoint (host:port) for kubeconfig assembly."
  value       = google_container_cluster.this.endpoint
}

output "ca_certificate" {
  description = "Base64 cluster CA certificate — sensitive material for kubeconfig rendering."
  value       = google_container_cluster.this.master_auth[0].cluster_ca_certificate
  sensitive   = true
}

output "workload_identity_pool" {
  description = "The project's Workload Identity pool (<project>.svc.id.goog) for annotating k8s service accounts."
  value       = "${var.project_id}.svc.id.goog"
}

output "node_pools" {
  description = "Managed node pools keyed by their var.node_pools key."
  value = {
    for key, p in google_container_node_pool.pool : key => {
      id                 = p.id
      name               = p.name
      instance_group_url = p.instance_group_url
    }
  }
}
