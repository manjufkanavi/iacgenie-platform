# SPDX-License-Identifier: MPL-2.0
# =============================================================================
# IaCGenie sandbox NODE image — cm-ansible + OFFLINE nginx apt-cache
# (converge-in-node topology, card t_a24f8311)
# =============================================================================
# The CM deployment sandbox converges INSIDE each throwaway node container:
# the node IS a tool-capable box that really installs nginx, writes managed
# content and starts the service — with NO outbound internet at runtime.
#
# Mechanism (proven, see CM-CONVERGENCE-ARCHITECTURE.md):
#   BUILD host HAS internet -> `apt-get update` populates /var/lib/apt/lists and
#   `apt-get install --download-only nginx` caches every nginx .deb (and its
#   dependency closure) in /var/cache/apt/archives WITHOUT installing.
#   RUNTIME containers have NO internet -> `apt-get install -y nginx` as root
#   resolves against the cached lists + debs and GENUINELY installs offline.
#
# We deliberately do NOT `rm -rf /var/lib/apt/lists` here: the cached lists are
# what lets the runtime apt resolve the package offline. curl + pidof already
# ship in the pinned runner base (used for in-node HTTP/process verification),
# so no extra check tooling is installed.
#
# Built FROM the PINNED runner image (never modifying it) so the node bundles
# the exact ansible-core the platform pins. Colima/macOS: build --platform
# linux/arm64.
# =============================================================================
ARG RUNNER_IMAGE=iacgenie-runner-cm-ansible:1.0.0
FROM ${RUNNER_IMAGE}

# Convergence installs packages and starts a service: must run as root. The
# pinned runner image drops to uid 1001 (runner); the sandbox node opts back in.
USER root

# python3-apt is baked in ON PURPOSE: ansible's ``apt`` module shells out to
# ``apt-get install python3-apt`` the first time it runs on a host missing the
# bindings - a runtime network fetch that dies instantly in an air-gapped node
# (observed 2026-12-18: "Temporary failure resolving 'deb.debian.org'"). An
# apt-capable tool node MUST ship its apt bindings; this is node tooling, not
# the managed workload.
RUN apt-get update -qq \
    && apt-get install -y --no-install-recommends python3-apt

# Cache the nginx closure for offline install. --download-only fetches the .debs
# but does NOT configure/install them, so the image stays clean until runtime.
RUN apt-get install -y --download-only nginx

# Sanity: the cache must be populated, or the offline runtime install is a lie.
RUN test -d /var/cache/apt/archives \
    && ls /var/cache/apt/archives/*.deb >/dev/null 2>&1