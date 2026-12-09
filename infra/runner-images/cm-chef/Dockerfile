# =============================================================================
# IaCGenie runner image — SLIM LAYER: cm-chef (task F1.1)
# =============================================================================
# knife/chef-bin + InSpec on top of iacgenie-runner-base.
#
# LICENSING: NO chef license material is baked into this image. Progressively
# reduced Chef products require a licence key supplied by the CUSTOMER at run
# time. See cm-chef/LICENSE-README.md for the mount contract
# (/etc/chef/license.json, overridable via $CHEF_LICENSE_PATH).
#
# Build shape: chef/inspec ship native extensions, so the gems are compiled in a
# throw-away builder stage (build-essential + ruby-dev + libxml2/libxslt) and
# only the resulting $GEM_HOME tree + the ruby INTERPRETER are kept here.
#
# BUILD CONTEXT is infra/runner-images/ (see base/Dockerfile header).
# =============================================================================
ARG DEBIAN_VER=bookworm-slim
ARG BASE_IMAGE=iacgenie-runner-base:1.0.0

# --------------------------------------------------------------------------
# Stage 1 — compile the gems against bookworm's ruby (3.1)
# --------------------------------------------------------------------------
FROM debian:${DEBIAN_VER} AS gem-builder

ARG CHEF_BIN_VERSION=""
ARG INSPEC_VERSION=""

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
        libxml2-dev \
        libxslt1-dev \
        pkg-config \
        git \
        ca-certificates; \
    rm -rf /var/lib/apt/lists/*; \
    [ -n "$CHEF_BIN_VERSION" ] || { echo "ERROR: CHEF_BIN_VERSION build-arg empty" >&2; exit 1; }; \
    [ -n "$INSPEC_VERSION" ]    || { echo "ERROR: INSPEC_VERSION build-arg empty" >&2; exit 1; }; \
    mkdir -p "$GEM_HOME"; \
    # --no-document: skips ri/rdoc generation (biggest slice of gem build time)
    gem install --no-document \
        "chef-bin:${CHEF_BIN_VERSION}" \
        "inspec:${INSPEC_VERSION}"; \
    gem list --local > /gems-list.txt

# --------------------------------------------------------------------------
# Stage 2 — runtime layer
# --------------------------------------------------------------------------
FROM ${BASE_IMAGE}

ARG CHEF_BIN_VERSION=""
ARG INSPEC_VERSION=""

USER root

# Interpreter only (no compiler toolchain): the copied gems were built against
# exactly this ruby, so the ABI matches.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ruby \
        ca-certificates \
    && rm -rf /var/lib/apt/lists/*

ENV GEM_HOME=/gems \
    GEM_PATH=/gems \
    PATH="/gems/bin:${PATH}"

COPY --from=gem-builder /gems /gems
COPY --from=gem-builder /gems-list.txt /opt/iacgenie/gems.txt

# BYO-licence mount point — deliberately EMPTY in the image.
RUN set -eu; \
    mkdir -p /etc/chef \
    && chown runner:runner /etc/chef \
    && chmod 0755 /etc/chef; \
    chef --version >> /opt/iacgenie/build-info.txt 2>&1 || true; \
    inspec --version >> /opt/iacgenie/build-info.txt 2>&1 || true

ENV CHEF_LICENSE_PATH=/etc/chef/license.json

USER runner
WORKDIR /workspace

LABEL io.iacgenie.runner.role="cm-chef" \
      io.iacgenie.runner.base="iacgenie-runner-base" \
      io.iacgenie.tool.chef-bin.version="${CHEF_BIN_VERSION}" \
      io.iacgenie.tool.knife.version="${CHEF_BIN_VERSION}" \
      io.iacgenie.tool.inspec.version="${INSPEC_VERSION}" \
      io.iacgenie.license.required="true" \
      io.iacgenie.license.mount-point="/etc/chef/license.json"

CMD ["sleep", "infinity"]
