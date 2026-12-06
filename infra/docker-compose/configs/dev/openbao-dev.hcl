# =============================================================================
# OpenBao — local dev configuration
# Seeded by platform/run_local.sh into ${IACGENIE_CONFIG_DIR}/openbao/
# Differs from prod.hcl: binds 0.0.0.0 so other containers on the compose
# network can reach it (prod relies on host-local nginx termination).
# =============================================================================

ui = true

telemetry {
  prometheus_retention_time = "30s"
  disable_hostname          = true
}

listener "tcp" {
  address     = "0.0.0.0:8200"
  tls_disable = 1
}

cluster_addr = "http://127.0.0.1:8201"

storage "raft" {
  path    = "/openbao/storage"
  node_id = "node1"
}

default_lease_ttl = "768h"
max_lease_ttl     = "768h"

api_addr = "http://127.0.0.1:8200"

log_level = "info"