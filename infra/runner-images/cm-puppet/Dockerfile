# =============================================================================
# IaCGenie runner image — SLIM LAYER: cm-puppet (task F1.1)
# =============================================================================
# Bolt orchestrator + puppet-agent (client/tooling) on top of
# iacgenie-runner-base, plus a Puppetfile template for downstream control repos.
#
# AIR-GAP CAVEAT (documented in infra/runner-images/README.md):
#   apt.puppet.com is contacted AT BUILD TIME ONLY to install puppet-agent.
#   Bundling/mirroring happens AFTER the build (docker save / skopeo), which is
#   the air-gap-safe direction: offline sites consume the finished image and
#   never need the puppet apt repo. Fully-offline *builds* would require
#   vending the .deb — deferred (see README "Known limitations").
#
# BUILD CONTEXT is infra/runner-images/ (see base/Dockerfile header).
# =============================================================================
ARG DEBIAN_VER=bookworm-slim
ARG BASE_IMAGE=iacgenie-runner-base:1.0.0

# --------------------------------------------------------------------------
# Stage 1 — compile the bolt gem (native extensions) against bookworm ruby
# --------------------------------------------------------------------------
FROM debian:${DEBIAN_VER} AS gem-builder

ARG BOLT_VERSION=""

ENV GEM_HOME=/gems \
    GEM_PATH=/gems

RUN set -eu; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        build-essential \
        ruby \
        ruby-dev \
        zlib1g-dev \
        libssl-dev \
        libffi-dev \
        libyaml-dev \
        pkg-config \
        git \
        ca-certificates; \
    rm -rf /var/lib/apt/lists/*; \
    [ -n "$BOLT_VERSION" ] || { echo "ERROR: BOLT_VERSION build-arg empty" >&2; exit 1; }; \
    mkdir -p "$GEM_HOME"; \
    gem install --no-document "bolt:${BOLT_VERSION}"; \
    gem list --local > /gems-list.txt

# --------------------------------------------------------------------------
# Stage 2 — runtime layer
# --------------------------------------------------------------------------
FROM ${BASE_IMAGE}

ARG BOLT_VERSION=""
ARG PUPPET_AGENT_MAJOR=""
ARG PUPPET_AGENT_VERSION=""
# Needed in THIS stage to build the vendor release-deb name. A global ARG is
# only visible to FROM lines, so re-declare it here (literal default; the build
# script passes --build-arg DEBIAN_VER from versions.env).
ARG DEBIAN_VER=bookworm-slim

USER root

# puppet-agent comes from the vendor apt repo; the release .deb wires up the
# keyring + pinning, exactly as Puppet documents it.
RUN set -eu; \
    apt-get update; \
    apt-get install -y --no-install-recommends \
        curl \
        gnupg \
        ca-certificates \
        ruby \
        lsb-release; \
    rm -rf /var/lib/apt/lists/*; \
    RELEASE_DEB="puppet${PUPPET_AGENT_MAJOR}-release-${DEBIAN_VER%%-*}.deb"; \
    curl --proto '=https' --tlsv1.2 -fsSL \
        "https://apt.puppet.com/${RELEASE_DEB}" -o /tmp/puppet-release.deb; \
    dpkg -i /tmp/puppet-release.deb; \
    rm -f /tmp/puppet-release.deb; \
    apt-get update; \
    [ -n "$PUPPET_AGENT_VERSION" ] || { echo "ERROR: PUPPET_AGENT_VERSION build-arg empty" >&2; exit 1; }; \
    apt-get install -y --no-install-recommends "puppet-agent=${PUPPET_AGENT_VERSION}"; \
    # freeze the pin: an accidental `apt upgrade` must not move the agent
    apt-mark hold puppet-agent; \
    rm -rf /var/lib/apt/lists/*

ENV GEM_HOME=/gems \
    GEM_PATH=/gems \
    PATH="/gems/bin:/opt/puppetlabs/bin:${PATH}"

COPY --from=gem-builder /gems /gems
COPY --from=gem-builder /gems-list.txt /opt/iacgenie/gems.txt
COPY cm-puppet/Puppetfile.template /opt/puppet/Puppetfile.template

RUN set -eu; \
    bolt --version >> /opt/iacgenie/build-info.txt 2>&1 || true; \
    /opt/puppetlabs/bin/puppet --version >> /opt/iacgenie/build-info.txt 2>&1 || true; \
    chown -R runner:runner /opt/puppet /opt/iacgenie

USER runner
WORKDIR /workspace

LABEL io.iacgenie.runner.role="cm-puppet" \
      io.iacgenie.runner.base="iacgenie-runner-base" \
      io.iacgenie.tool.bolt.version="${BOLT_VERSION}" \
      io.iacgenie.tool.puppet-agent.version="${PUPPET_AGENT_VERSION}" \
      io.iacgenie.tool.puppet-collection.major="${PUPPET_AGENT_MAJOR}"

CMD ["sleep", "infinity"]
