# SPDX-License-Identifier: MPL-2.0
# Docker-exec bridge for the IaCGenie CM deployment sandbox.
#
# The backend container runs non-root WITHOUT a docker CLI, but the CM sandbox
# (services/cm_runner.py spawn_node_containers / run_stream) must launch
# throwaway node containers and run pinned CM runner images against them. This
# sidecar is the thin RPC bridge: the backend POSTs an argv vector + workspace
# path; the bridge executes docker on its behalf over the mounted host socket
# and streams merged output back.
#
# Hardening mirrors the tofu-runner sidecar contract:
#   * argv-only execution - the request body carries a LIST of strings, never
#     a shell string; the bridge prepends [docker, run, ...] itself.
#   * workspace confinement - every -v source must live under
#     BRIDGE_WORKSPACE_ROOT (/workspace/sandboxes).
#   * image allowlist - only the pinned CM runner images + documented sandbox
#     node images may be launched.
#   * optional shared secret via BRIDGE_TOKEN (X-Bridge-Token header).
#   * no shell interpolation anywhere; output capped like cm_runner.
FROM python:3.12-slim

# Static docker CLI from download.docker.com (Debian's docker.io package ships
# only the daemon on trixie; the bridge needs the CLIENT to talk to the
# mounted host socket).
RUN apt-get update -qq \
    && apt-get install -y -qq --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/* \
    && ARCH=$(dpkg --print-architecture) \
    && case "$ARCH" in amd64) A=amd64;; arm64) A=aarch64;; *) A=$ARCH;; esac \
    && curl -fsSL "https://download.docker.com/linux/static/stable/$A/docker-27.5.1.tgz" \
       | tar -xzf - -C /usr/local/bin --strip-components=1 docker/docker \
    && (groupadd -g 999 appgroup 2>/dev/null || true) \
    && (useradd -u 999 -g 999 -M appuser 2>/dev/null || true) \
    && mkdir -p /srv/bridge && chown -R 999:999 /srv/bridge

ENV BRIDGE_ALLOWED_IMAGES="iacgenie-runner-cm-ansible:1.0.0,iacgenie-runner-cm-chef:1.0.0,iacgenie-runner-cm-puppet:1.0.0,ubuntu:24.04,chef/chef:latest,lscr.io/linuxserver/openssh-server:latest,iacgenie-sandbox-node-ansible:latest,iacgenie-sandbox-node-chef:latest,iacgenie-sandbox-node-puppet:latest"
ENV BRIDGE_WORKSPACE_ROOT="/workspace/sandboxes"
ENV BRIDGE_PORT="8090"
ENV BRIDGE_TOKEN=""

COPY bridge_server.py /srv/bridge/bridge_server.py

# NOTE: runs as root BY DESIGN - the mounted docker socket is root:root and
# the socket IS the security boundary (argv-only RPC, image allowlist,
# workspace confinement, optional token). Same posture as docker-socket-proxy.
EXPOSE 8090
CMD ["python3", "/srv/bridge/bridge_server.py"]