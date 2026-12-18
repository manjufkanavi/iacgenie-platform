# SPDX-License-Identifier: MPL-2.0
# =============================================================================
# IaCGenie sandbox NODE image — cm-chef + OFFLINE nginx apt-cache
# (converge-in-node topology, card t_a24f8311)
# =============================================================================
# Same mechanism as sandbox-node-ansible: BUILD-time internet caches the nginx
# .deb closure (--download-only); RUNTIME (air-gapped) `apt-get install -y
# nginx` as root installs genuinely from /var/cache/apt/archives + the cached
# /var/lib/apt/lists. The cached lists are deliberately NOT cleaned.
#
# Built FROM the PINNED runner image (never modifying it) so the node bundles
# the exact chef-client/chef-apply the platform pins. Colima/macOS: build
# --platform linux/arm64.
# =============================================================================
ARG RUNNER_IMAGE=iacgenie-runner-cm-chef:1.0.0
FROM ${RUNNER_IMAGE}

# Convergence installs packages and starts a service: must run as root.
USER root

# Cache the nginx closure for offline install (debs only, not installed).
RUN apt-get update -qq \
    && apt-get install -y --download-only nginx

# Sanity: the cache must be populated, or the offline runtime install is a lie.
RUN test -d /var/cache/apt/archives \
    && ls /var/cache/apt/archives/*.deb >/dev/null 2>&1

# --- Chef 19 offline licensing bypass (sandbox-only) -------------------------
# Chef Infra 19 phones https://services.chef.io/licensing with NO offline
# escape, which kills air-gapped convergence. For THROWAWAY sandbox nodes we
# stub the license fetch/entitlement checks to synthetic values so a converge
# never touches the network. This is sandbox-only (SIMULATED watermark) and
# never applies to real Chef products or production infrastructure.
COPY chef-offline-licensing.rb /etc/chef/chef-offline-licensing.rb
ENV RUBYOPT="-r/etc/chef/chef-offline-licensing.rb"
ENV CHEF_LICENSE="accept-no-persist"