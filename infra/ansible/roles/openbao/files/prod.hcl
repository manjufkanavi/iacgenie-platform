# =============================================================================
# OpenBao Production Configuration
# Managed by Ansible — DO NOT EDIT MANUALLY
# =============================================================================
# OpenBao 2.6.0 production config
# - TLS terminated at Cloudflare edge / Nginx reverse proxy
# - Raft storage with integrated snapshot
# - Prometheus telemetry
# =============================================================================

# === UI ===
ui = true

# === Telemetry ===
telemetry {
  prometheus_retention_time = "30s"
  disable_hostname          = true
}

# === Listener (HTTP — TLS terminated at Nginx) ===
# Bind 0.0.0.0 INSIDE the container: Docker's published-port forward targets the container IP,
# not the container loopback, so a 127.0.0.1 inner bind makes the service unreachable from the
# host (and from the playbook health check) despite the port being "published". External exposure
# is unchanged — the host publish is 127.0.0.1-only and nginx/Cloudflare terminate external TLS.
listener "tcp" {
  address     = "0.0.0.0:8200"
  tls_disable = 1
}

# === Cluster address (HTTP for single-node) ===
cluster_addr = "http://127.0.0.1:8201"

# === Storage (Raft) ===
storage "raft" {
  path    = "/openbao/raft"
  node_id = "node1"
}

# === Default/Max Lease TTL ===
default_lease_ttl = "768h"
max_lease_ttl     = "768h"

# === API Addr (for cluster discovery — HTTP) ===
api_addr = "http://127.0.0.1:8200"

# === Log level ===
log_level = "info"
