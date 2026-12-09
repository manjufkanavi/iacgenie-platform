# =============================================================================
# IaCGenie runner image — COMMON BASE (task F1.1)
# =============================================================================
# Carries the configuration-management-neutral toolchain every CM stage needs:
#   opentofu, git, openssh-client, awscli v2, openbao-cli, conftest, trivy.
#
# Fresh debian base, inherited BY the three slim CM layers
# (cm-ansible / cm-chef / cm-puppet).
#
# Design notes
#   * Mirrors platform/backend/Dockerfile: debian bookworm base, arch-aware
#     (`uname -m`) tool download, non-root user.
#   * DUMB EXEC TARGET: no daemon, no HTTP server, CMD sleeps forever. F1.2
#     drives it with `docker exec` / k8s Job command overrides.
#   * Every downloaded archive is SHA256-verified against
#     infra/runner-images/checksums.sha256 BEFORE unpacking. The build FAILS if
#     the artefact has no recorded checksum (pin drift must fail loudly).
#   * BUILD CONTEXT is infra/runner-images/ (NOT this directory) so that
#     checksums.sha256 is reachable. scripts/build-runner-images.sh runs:
#       docker build -f infra/runner-images/base/Dockerfile infra/runner-images
# =============================================================================

ARG DEBIAN_VER=bookworm-slim

# --------------------------------------------------------------------------
# Stage 1 — download, checksum-verify and unpack the pinned toolchains
# --------------------------------------------------------------------------
FROM debian:${DEBIAN_VER} AS tools

# BuildKit injects TARGETARCH; with the legacy builder it is empty and we fall
# back to the backend-Dockerfile `uname -m` mapping.
ARG TARGETARCH=""
ARG TOFU_VERSION=""
ARG AWSCLI_VERSION=""
ARG OPENBAO_VERSION=""
ARG CONFTEST_VERSION=""
ARG TRIVY_VERSION=""

COPY checksums.sha256 /tmp/checksums.sha256

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        unzip \
        tar \
        gzip \
    && rm -rf /var/lib/apt/lists/*

RUN set -eu; \
    for v in TOFU_VERSION AWSCLI_VERSION OPENBAO_VERSION CONFTEST_VERSION TRIVY_VERSION; do \
        eval "val=\${$v}"; \
        [ -n "$val" ] || { echo "ERROR: $v build-arg is empty (pass every pin from versions.env)" >&2; exit 1; }; \
    done; \
    \
    ARCH="${TARGETARCH}"; \
    if [ -z "$ARCH" ]; then \
        case "$(uname -m)" in \
            x86_64)        ARCH="amd64" ;; \
            aarch64|arm64) ARCH="arm64" ;; \
            *)             echo "ERROR: unsupported build host arch: $(uname -m)" >&2; exit 1 ;; \
        esac; \
    fi; \
    # NB: the arch token differs PER VENDOR — awscli says aarch64, conftest says
    # arm64, trivy says ARM64. Mapping them explicitly beats guessing.
    case "$ARCH" in \
        amd64) GOARCH="amd64"; CPU="x86_64";  CONF_ARCH="x86_64"; TRIVY_OS="64bit" ;; \
        arm64) GOARCH="arm64"; CPU="aarch64"; CONF_ARCH="arm64";  TRIVY_OS="ARM64" ;; \
        *)     echo "ERROR: unsupported target arch: $ARCH" >&2; exit 1 ;; \
    esac; \
    echo "==> runner base toolchain for linux/$ARCH (cpu=$CPU)"; \
    \
    # sha256 recorded for an artefact filename (checksums.sha256 layout)
    sum_for() { awk -v f="$1" '$2 == f { print $1; exit }' /tmp/checksums.sha256; }; \
    # download + MANDATORY checksum gate (fails closed when the sum is absent)
    fetch_verified() { \
        url="$1"; name="$2"; file="/tmp/$name"; \
        curl --proto '=https' --tlsv1.2 -fsSL --retry 3 --retry-delay 2 -o "$file" "$url"; \
        want="$(sum_for "$name")"; \
        if [ -z "$want" ]; then \
            echo "ERROR: no SHA256 recorded for '$name' in checksums.sha256" >&2; \
            echo "       refresh with: scripts/build-runner-images.sh --refresh-checksums" >&2; \
            exit 1; \
        fi; \
        echo "$want  $file" | sha256sum -c -; \
    }; \
    # unpack an archive and install exactly one executable onto PATH
    unpack_bin() { \
        archive="$1"; dir="$2"; bin="$3"; \
        mkdir -p "$dir"; \
        tar -xzf "$archive" -C "$dir"; \
        src="$(find "$dir" -type f -name "$bin" -perm -u+x | head -n 1)"; \
        [ -n "$src" ] || { echo "ERROR: '$bin' not found inside $archive" >&2; exit 1; }; \
        install -m 0755 "$src" "/usr/local/bin/$bin"; \
    }; \
    \
    # ---- opentofu (identical release URL shape to platform/backend/Dockerfile)
    fetch_verified \
        "https://github.com/opentofu/opentofu/releases/download/v${TOFU_VERSION}/tofu_${TOFU_VERSION}_linux_${GOARCH}.zip" \
        "tofu_${TOFU_VERSION}_linux_${GOARCH}.zip"; \
    unzip -q -o "/tmp/tofu_${TOFU_VERSION}_linux_${GOARCH}.zip" -d /tmp/tofu-unpack; \
    install -m 0755 /tmp/tofu-unpack/tofu /usr/local/bin/tofu; \
    \
    # ---- awscli v2 (official arch-aware zip + bundled installer) -----------
    fetch_verified \
        "https://awscli.amazonaws.com/awscli-exe-linux-${CPU}-${AWSCLI_VERSION}.zip" \
        "awscli-exe-linux-${CPU}-${AWSCLI_VERSION}.zip"; \
    unzip -q -o "/tmp/awscli-exe-linux-${CPU}-${AWSCLI_VERSION}.zip" -d /tmp/awscli-unpack; \
    /tmp/awscli-unpack/aws/install -i /usr/local/aws-cli -b /usr/local/bin >/dev/null; \
    \
    # ---- openbao CLI (aligned with the openbao SERVER image pin) ----------
    fetch_verified \
        "https://github.com/openbao/openbao/releases/download/v${OPENBAO_VERSION}/openbao_${OPENBAO_VERSION}_linux_${GOARCH}.tar.gz" \
        "openbao_${OPENBAO_VERSION}_linux_${GOARCH}.tar.gz"; \
    unpack_bin "/tmp/openbao_${OPENBAO_VERSION}_linux_${GOARCH}.tar.gz" /tmp/openbao-unpack bao; \
    \
    # ---- conftest (policy-as-code test runner) ----------------------------
    fetch_verified \
        "https://github.com/open-policy-agent/conftest/releases/download/v${CONFTEST_VERSION}/conftest_${CONFTEST_VERSION}_Linux_${CONF_ARCH}.tar.gz" \
        "conftest_${CONFTEST_VERSION}_Linux_${CONF_ARCH}.tar.gz"; \
    unpack_bin "/tmp/conftest_${CONFTEST_VERSION}_Linux_${CONF_ARCH}.tar.gz" /tmp/conftest-unpack conftest; \
    \
    # ---- trivy (filesystem / IaC scanner) ---------------------------------
    fetch_verified \
        "https://github.com/aquasecurity/trivy/releases/download/v${TRIVY_VERSION}/trivy_${TRIVY_VERSION}_Linux-${TRIVY_OS}.tar.gz" \
        "trivy_${TRIVY_VERSION}_Linux-${TRIVY_OS}.tar.gz"; \
    unpack_bin "/tmp/trivy_${TRIVY_VERSION}_Linux-${TRIVY_OS}.tar.gz" /tmp/trivy-unpack trivy; \
    \
    rm -rf /tmp/tofu-unpack /tmp/awscli-unpack /tmp/openbao-unpack \
           /tmp/conftest-unpack /tmp/trivy-unpack /tmp/*.zip /tmp/*.tar.gz; \
    echo "==> tools stage complete"

# --------------------------------------------------------------------------
# Stage 2 — slim runtime image
# --------------------------------------------------------------------------
FROM debian:${DEBIAN_VER}

ARG RUNNER_VERSION=""
# Literal default (a global ARG is not in scope here); the build
# script always passes --build-arg DEBIAN_VER from versions.env.
ARG DEBIAN_VER=bookworm-slim
ARG TOFU_VERSION=""
ARG AWSCLI_VERSION=""
ARG OPENBAO_VERSION=""
ARG CONFTEST_VERSION=""
ARG TRIVY_VERSION=""

# Runtime deps ONLY. Language runtimes (python/ruby) deliberately live in the
# CM layers that need them, so an ansible run does not inherit a ruby
# interpreter and vice versa.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        unzip \
        tar \
        gzip \
        git \
        openssh-client \
        jq \
        bash \
    && rm -rf /var/lib/apt/lists/*

# Toolchains produced by the checksum-verified tools stage.
COPY --from=tools /usr/local/bin/tofu /usr/local/bin/tofu
COPY --from=tools /usr/local/bin/bao /usr/local/bin/bao
COPY --from=tools /usr/local/bin/conftest /usr/local/bin/conftest
COPY --from=tools /usr/local/bin/trivy /usr/local/bin/trivy
COPY --from=tools /usr/local/aws-cli /usr/local/aws-cli
COPY --from=tools /usr/local/bin/aws /usr/local/bin/aws

# Normalise the awscli v2 shims (survive either symlink-preserving or
# dereferencing COPY semantics) and create the non-root execution identity.
RUN set -eu; \
    ln -sfn /usr/local/aws-cli/v2/current/bin/aws /usr/local/bin/aws; \
    ln -sfn /usr/local/aws-cli/v2/current/bin/aws_completer /usr/local/bin/aws_completer; \
    groupadd -r runner --gid 1001; \
    useradd -r -g runner -u 1001 -d /workspace -s /bin/bash runner; \
    mkdir -p /workspace /opt/iacgenie; \
    chown -R runner:runner /workspace /opt/iacgenie

# Provenance: exact apt versions are unknowable at authoring time, so labels
# carry the distro channel and THIS file carries the truth (asserted by --smoke).
RUN dpkg-query -W -f='${Package}=${Version}\n' \
        git openssh-client ca-certificates curl jq bash > /opt/iacgenie/tool-versions.txt 2>/dev/null \
        || dpkg-query -W -f='${Package}=${Version}\n' > /opt/iacgenie/tool-versions.txt; \
    { echo "# iacgenie runner-base build provenance"; \
      echo "runner_version=${RUNNER_VERSION}"; \
      echo "debian_ver=${DEBIAN_VER}"; \
      echo "tofu=${TOFU_VERSION}"; \
      echo "awscli=${AWSCLI_VERSION}"; \
      echo "openbao=${OPENBAO_VERSION}"; \
      echo "conftest=${CONFTEST_VERSION}"; \
      echo "trivy=${TRIVY_VERSION}"; \
      cat /opt/iacgenie/tool-versions.txt; \
    } > /opt/iacgenie/build-info.txt

ENV HOME=/workspace \
    PATH="/usr/local/bin:${PATH}" \
    TF_IN_AUTOMATION=1

USER runner
WORKDIR /workspace

LABEL org.opencontainers.image.title="iacgenie-runner-base" \
      org.opencontainers.image.description="IaCGenie configuration-management runner base image (tofu, git, ssh, awscli, openbao, conftest, trivy)" \
      org.opencontainers.image.version="${RUNNER_VERSION}" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.source="https://github.com/iacgenie/iacgenie-platform" \
      org.opencontainers.image.vendor="IaCGenie" \
      io.iacgenie.runner.role="common-base" \
      io.iacgenie.runner.lineage="F1.1" \
      io.iacgenie.tool.opentofu.version="${TOFU_VERSION}" \
      io.iacgenie.tool.git.version="apt:${DEBIAN_VER}" \
      io.iacgenie.tool.openssh.version="apt:${DEBIAN_VER}" \
      io.iacgenie.tool.awscli.version="${AWSCLI_VERSION}" \
      io.iacgenie.tool.openbao.version="${OPENBAO_VERSION}" \
      io.iacgenie.tool.conftest.version="${CONFTEST_VERSION}" \
      io.iacgenie.tool.trivy.version="${TRIVY_VERSION}"

CMD ["sleep", "infinity"]
