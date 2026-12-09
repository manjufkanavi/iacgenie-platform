# =============================================================================
# IaCGenie runner image — SCAN LAYER: discovery/import generator (task F6.2)
# =============================================================================
# Vendored aws2tf-class generator on top of iacgenie-runner-base. Inherits
# tofu/git/ssh/awscli/openbao/conftest/trivy/jq from the base.
#
# WHAT IS VENDORED (pins live in ../versions.env — single source of truth):
#   * aws-samples/aws2tf v6.53.2 (MIT, Amazon) — the brownfield importer the
#     F6 evolution plan selected: scans AWS via boto3, emits per-resource HCL
#     + declarative `import` blocks, de-references hardcoded values, and runs
#     its own plan/apply-import stages until the plan converges. Chosen over
#     CloudtoRepo (too young/single-maintainer) and terraformer (unmaintained —
#     banned by the plan). Source-only upstream release => fetched as a
#     SHA256-GATED tarball at build time, exactly like every other tool here.
#   * CPython 3.12.16 via python-build-standalone (release 20261201).
#     Why not bookworm's python3 (3.11): aws2tf DOCUMENTS Python 3.12+ as its
#     requirement floor; bookworm-backports has no python3.12; PBS gives a
#     portable, checksum-verifiable 3.12 without compiling anything.
#   * Pinned direct deps in an isolated venv: boto3 / requests / tqdm
#     (aws2tf requirements.txt floors: >=1.42.16 / >=2.33.1 / >=4.66.0).
#   * A DISCLOSING terraform->tofu shim (/usr/local/bin/terraform): aws2tf
#     invokes the literal `terraform` binary and parses its version banner;
#     OpenTofu is the runner lineage's TF engine. The shim forwards everything
#     to `tofu` and emulates only the parsed banner line, with the truth
#     printed beside it. See the shim's own header for the full disclosure.
#   * Wrapper scripts in /opt/iacgenie/bin:
#       iacgenie-scan           run the vendored generator (flags pass through)
#       iacgenie-scan-converge  iteration-until-empty-plan driver (plan/show
#                               ONLY — never applies); exit 0=converged,
#                               2=residual diff after max iterations, 1=error
#       iacgenie-scan-selftest  OFFLINE functional self-test (stubbed tofu,
#                               no AWS credentials, no network) — CI/smoke hook
#
# Design notes (same doctrine as base/Dockerfile):
#   * DUMB EXEC TARGET: CMD sleeps forever; the platform drives it via
#     docker exec / k8s Job command overrides (F6.3 wires the sessions).
#   * Every downloaded archive is SHA256-verified against
#     infra/runner-images/checksums.sha256 BEFORE unpacking; a pin with no
#     recorded checksum FAILS the build (fail-closed).
#   * Builder stages directly at the FINAL absolute paths (/opt/iacgenie/...)
#     so the venv's recorded interpreter paths stay valid after COPY --from
#     (same trick cm-ansible uses with /opt/ansible).
#   * BUILD CONTEXT is infra/runner-images/ (NOT this directory).
# =============================================================================
ARG BASE_IMAGE=iacgenie-runner-base:1.0.0

# --------------------------------------------------------------------------
# Stage 1 — fetch, checksum-verify, stage the scan payload at final paths
# --------------------------------------------------------------------------
FROM ${BASE_IMAGE} AS scan-builder

ARG TARGETARCH=""
ARG AWS2TF_VERSION=""
ARG PYTHON_BUILD_STANDALONE_RELEASE=""
ARG PYTHON_SCAN_VERSION=""
ARG BOTO3_VERSION=""
ARG REQUESTS_VERSION=""
ARG TQDM_VERSION=""

USER root

COPY checksums.sha256 /tmp/checksums.sha256

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        tar \
        gzip \
    && rm -rf /var/lib/apt/lists/*

RUN set -eu; \
    for v in AWS2TF_VERSION PYTHON_BUILD_STANDALONE_RELEASE PYTHON_SCAN_VERSION \
             BOTO3_VERSION REQUESTS_VERSION TQDM_VERSION; do \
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
    case "$ARCH" in \
        amd64) PBS_ARCH="x86_64" ;; \
        arm64) PBS_ARCH="aarch64" ;; \
        *)     echo "ERROR: unsupported target arch: $ARCH" >&2; exit 1 ;; \
    esac; \
    echo "==> scan payload for linux/$ARCH (pbs=$PBS_ARCH)"; \
    \
    sum_for() { awk -v f="$1" '$2 == f { print $1; exit }' /tmp/checksums.sha256; }; \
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
    \
    # ---- CPython (python-build-standalone, install_only, relocatable) -----
    PBS_NAME="cpython-${PYTHON_SCAN_VERSION}+${PYTHON_BUILD_STANDALONE_RELEASE}-${PBS_ARCH}-unknown-linux-gnu-install_only.tar.gz"; \
    fetch_verified \
        "https://github.com/astral-sh/python-build-standalone/releases/download/${PYTHON_BUILD_STANDALONE_RELEASE}/${PBS_NAME}" \
        "$PBS_NAME"; \
    mkdir -p /opt/iacgenie; \
    tar -xzf "/tmp/$PBS_NAME" -C /opt/iacgenie; \
    mv /opt/iacgenie/python /opt/iacgenie/python3; \
    \
    # ---- aws2tf source (pinned tag tarball; LICENSE + DISCLAIMER ride along)
    fetch_verified \
        "https://github.com/aws-samples/aws2tf/archive/refs/tags/v${AWS2TF_VERSION}.tar.gz" \
        "aws2tf-${AWS2TF_VERSION}.tar.gz"; \
    mkdir -p /opt/iacgenie/aws2tf; \
    tar -xzf "/tmp/aws2tf-${AWS2TF_VERSION}.tar.gz" -C /opt/iacgenie/aws2tf --strip-components=1; \
    \
    # ---- isolated venv + pinned direct deps --------------------------------
    /opt/iacgenie/python3/bin/python3.12 -m venv /opt/iacgenie/scan-venv; \
    /opt/iacgenie/scan-venv/bin/pip install --no-cache-dir --disable-pip-version-check \
        "boto3==${BOTO3_VERSION}" "requests==${REQUESTS_VERSION}" "tqdm==${TQDM_VERSION}"; \
    /opt/iacgenie/scan-venv/bin/pip freeze > /opt/iacgenie/scan-pip-freeze.txt; \
    \
    # ---- builder-side sanity: interpreter + deps actually work --------------
    /opt/iacgenie/python3/bin/python3.12 -c \
        'import ssl, hashlib, sqlite3, lzma, bz2, ctypes; print("scan-builder: interp-ok")'; \
    /opt/iacgenie/scan-venv/bin/python -c \
        'import boto3, requests, tqdm, ssl; print("scan-builder: deps-ok", boto3.__version__)'; \
    rm -f "/tmp/$PBS_NAME" "/tmp/aws2tf-${AWS2TF_VERSION}.tar.gz"; \
    echo "==> scan-builder stage complete"

# --------------------------------------------------------------------------
# Stage 2 — slim runtime image
# --------------------------------------------------------------------------
FROM ${BASE_IMAGE}

ARG AWS2TF_VERSION=""
ARG PYTHON_BUILD_STANDALONE_RELEASE=""
ARG PYTHON_SCAN_VERSION=""
ARG BOTO3_VERSION=""
ARG REQUESTS_VERSION=""
ARG TQDM_VERSION=""
ARG SCAN_MAX_ITERATIONS="5"

USER root

COPY --from=scan-builder /opt/iacgenie/python3 /opt/iacgenie/python3
COPY --from=scan-builder /opt/iacgenie/scan-venv /opt/iacgenie/scan-venv
COPY --from=scan-builder /opt/iacgenie/aws2tf /opt/iacgenie/aws2tf
COPY --from=scan-builder /opt/iacgenie/scan-pip-freeze.txt /opt/iacgenie/scan-pip-freeze.txt
COPY scan/rootfs/opt/iacgenie/bin/ /opt/iacgenie/bin/
COPY scan/rootfs/usr/local/bin/terraform /usr/local/bin/terraform

RUN set -eu; \
    chmod 0755 /opt/iacgenie/bin/* /usr/local/bin/terraform; \
    { echo "# scan-layer additions (F6.2)"; \
      echo "aws2tf=v${AWS2TF_VERSION} (upstream source, MIT, Amazon — see /opt/iacgenie/aws2tf/LICENSE)"; \
      echo "python=${PYTHON_SCAN_VERSION} (python-build-standalone ${PYTHON_BUILD_STANDALONE_RELEASE})"; \
      echo "boto3=${BOTO3_VERSION} requests=${REQUESTS_VERSION} tqdm=${TQDM_VERSION}"; \
      echo "terraform-binary=/usr/local/bin/terraform (SHIM -> opentofu; see shim header)"; \
      echo "scan_max_iterations_default=${SCAN_MAX_ITERATIONS}"; \
      echo "## pip freeze (scan venv)"; \
      cat /opt/iacgenie/scan-pip-freeze.txt; \
    } >> /opt/iacgenie/build-info.txt; \
    chown -R runner:runner /opt/iacgenie

ENV PATH="/opt/iacgenie/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    AWS2TF_HOME="/opt/iacgenie/aws2tf" \
    SCAN_PYTHON="/opt/iacgenie/scan-venv/bin/python" \
    SCAN_MAX_ITERATIONS="${SCAN_MAX_ITERATIONS}"

USER runner
WORKDIR /workspace

LABEL io.iacgenie.runner.role="scan" \
      io.iacgenie.runner.base="iacgenie-runner-base" \
      io.iacgenie.runner.lineage="F6.2" \
      io.iacgenie.tool.aws2tf.version="${AWS2TF_VERSION}" \
      io.iacgenie.tool.aws2tf.license="MIT" \
      io.iacgenie.tool.aws2tf.upstream="https://github.com/aws-samples/aws2tf" \
      io.iacgenie.tool.python.version="${PYTHON_SCAN_VERSION}" \
      io.iacgenie.tool.python-build-standalone.release="${PYTHON_BUILD_STANDALONE_RELEASE}" \
      io.iacgenie.tool.boto3.version="${BOTO3_VERSION}" \
      io.iacgenie.generator.mode="aws2tf" \
      io.iacgenie.generator.iteration-support="until-empty-plan"

CMD ["sleep", "infinity"]
