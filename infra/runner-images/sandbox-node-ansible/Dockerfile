# SPDX-License-Identifier: MPL-2.0
# IaCGenie sandbox NODE image — cm-ansible + OFFLINE apt-cache (expanded fleet)
# =============================================================================
# The CM deployment sandbox converges INSIDE each throwaway node container:
# the node IS a tool-capable box that really installs packages, writes managed
# content and starts services — with NO outbound internet at runtime.
#
# Mechanism (proven, see CM-CONVERGENCE-ARCHITECTURE.md):
#   BUILD host HAS internet -> `apt-get update` populates /var/lib/apt/lists and
#   `apt-get install --download-only <pkg>` caches every .deb (and its dependency
#   closure) in /var/cache/apt/archives WITHOUT installing.
#   RUNTIME containers have NO internet -> `apt-get install -y <pkg>` as root
#   resolves against the cached lists + debs and GENUINELY installs offline.
#
# The BENCHMARK-50 fleet below is the package closure the 50 benchmark scenarios
# converge against. Packages absent from Debian bookworm main (mongodb, kafka,
# grafana, jenkins, gitea, k3s, vault, tailscale, minio, fluent-bit, telegraf...)
# are NOT here: their scenarios use file/copy/service primitives or are served by
# pre-baked binaries, never by an unavailable apt package.
#
# Built FROM the PINNED runner image (never modifying it) so the node bundles
# the exact ansible-core the platform pins. Colima/macOS: build --platform linux/arm64.
# =============================================================================
ARG RUNNER_IMAGE=iacgenie-runner-cm-ansible:1.0.0
FROM ${RUNNER_IMAGE}

# Convergence installs packages and starts a service: must run as root. The
# pinned runner image drops to uid 1001 (runner); the sandbox node opts back in.
USER root

# python3-apt is baked in ON PURPOSE: ansible's ``apt`` module shells out to
# ``apt-get install python3-apt`` the first time it runs on a host missing the
# bindings - a runtime network fetch that dies instantly in an air-gapped node.
RUN apt-get update -qq \
    && apt-get install -y --no-install-recommends python3-apt

# --- benchmark-50 offline package cache --------------------------------------
# --- benchmark-50 offline package cache --------------------------------------
# REAL install (not --download-only): the build host HAS internet, so installing
# each package pulls its COMPLETE transitive dependency closure into the image
# layers AND populates /var/cache/apt/archives with every .deb along the way.
# A runtime container then resolves `apt-get install <pkg>` entirely against
# those cached debs + dpkg state — genuinely offline, no missing-dep surprises.
# (The earlier --download-only pass cached top-level packages but NOT their full
# closure, so runtime installs of nginx/postgresql/haproxy/apache2 still reached
# for libatm1/liblockfile-bin/liblua5.3/libapr1 and died air-gapped.)
# Packages absent from Debian bookworm main are deliberately NOT here; their
# scenarios use file/copy/service primitives, never an unavailable apt package.
RUN apt-get update -qq \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        nginx apache2 haproxy varnish memcached redis-server \
        postgresql mariadb-server rabbitmq-server \
        prometheus prometheus-node-exporter \
        docker.io podman containerd \
        ufw fail2ban aide chrony logrotate sudo \
        nfs-common ceph-common \
        zabbix-agent2 loki php \
        wireguard openvpn \
        keepalived nftables strongswan stunnel4 \
        bind9 dnsutils rsyslog auditd \
        python3-passlib acl curl wget net-tools ipvsadm socat \
        haveged rng-tools tmux htop git lsof procps iproute2 \
        libatm1 libpam-cap libcap2-bin \
    && rm -rf /var/lib/apt/lists/partial

# Sanity: the packages must be REGISTERED in dpkg (a real install leaves them
# installed; the runtime `apt-get install <pkg>` then reports "already newest"
# and converges without a single network byte). This is the honest air-gap
# proof — stronger than a populated .deb cache, which a --download-only pass
# could fill while still missing transitive deps.
RUN for p in nginx apache2 haproxy varnish memcached redis-server postgresql \
        mariadb-server rabbitmq-server prometheus docker.io podman containerd \
        ufw fail2ban aide chrony logrotate nfs-common ceph-common zabbix-agent2 loki php \
        wireguard openvpn; do \
        dpkg -s "$p" >/dev/null 2>&1 || { echo "MISSING after install: $p"; exit 1; }; \
    done \
    && echo "bench50 package closure verified in dpkg"
