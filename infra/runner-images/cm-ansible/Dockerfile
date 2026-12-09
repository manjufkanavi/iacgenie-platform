# =============================================================================
# IaCGenie runner image — SLIM LAYER: cm-ansible (task F1.1)
# =============================================================================
# ansible-core + the pinned galaxy collections, on top of iacgenie-runner-base.
# Inherits tofu/git/ssh/awscli/openbao/conftest/trivy from the base.
#
# Why a virtualenv instead of `pip install --break-system-packages`:
#   debian bookworm ships pip 23.0.1, which predates that flag (PEP 668 landed
#   in pip 23.1) and refuses system-site installs anyway. An isolated venv is
#   both the portable and the auditable option; the entrypoints are linked onto
#   PATH so callers just type `ansible-playbook`.
#
# BUILD CONTEXT is infra/runner-images/ (see base/Dockerfile header).
# =============================================================================
ARG BASE_IMAGE=iacgenie-runner-base:1.0.0

FROM ${BASE_IMAGE} AS ansible-builder

ARG ANSIBLE_CORE_VERSION=""
ARG AMAZON_AWS_COLLECTION_VERSION=""
ARG COMMUNITY_GENERAL_COLLECTION_VERSION=""
ARG ANSIBLE_POSIX_COLLECTION_VERSION=""

USER root

# python3-venv provides ensurepip; nothing else is needed for ansible-core
# (pure-python wheel) nor for the galaxy downloads.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        python3 \
        python3-venv \
        git \
    && rm -rf /var/lib/apt/lists/*

COPY cm-ansible/requirements.yml /opt/ansible/requirements.yml

RUN set -eu; \
    [ -n "$ANSIBLE_CORE_VERSION" ] || { echo "ERROR: ANSIBLE_CORE_VERSION build-arg empty" >&2; exit 1; }; \
    python3 -m venv /opt/ansible/venv; \
    /opt/ansible/venv/bin/pip install --no-cache-dir --disable-pip-version-check \
        "ansible-core==${ANSIBLE_CORE_VERSION}"; \
    # expose the ansible entrypoints on PATH
    for bin in /opt/ansible/venv/bin/ansible*; do \
        ln -sfn "$bin" "/usr/local/bin/$(basename "$bin")"; \
    done; \
    export ANSIBLE_COLLECTIONS_PATH=/usr/local/share/ansible/collections; \
    mkdir -p "$ANSIBLE_COLLECTIONS_PATH"; \
    ansible-galaxy collection install \
        -r /opt/ansible/requirements.yml \
        -p "$ANSIBLE_COLLECTIONS_PATH" --force; \
    ansible-galaxy collection list > /opt/iacgenie/collections.txt; \
    ansible --version >> /opt/iacgenie/build-info.txt

# --------------------------------------------------------------------------
FROM ${BASE_IMAGE}

ARG ANSIBLE_CORE_VERSION=""
ARG AMAZON_AWS_COLLECTION_VERSION=""
ARG COMMUNITY_GENERAL_COLLECTION_VERSION=""
ARG ANSIBLE_POSIX_COLLECTION_VERSION=""

USER root

# Ship the prepared venv + collections, reinstall only the interpreter bits the
# venv needs at run time, and re-publish the entrypoints on PATH.
COPY --from=ansible-builder /opt/ansible /opt/ansible
COPY --from=ansible-builder /usr/local/share/ansible/collections /usr/local/share/ansible/collections
COPY --from=ansible-builder /opt/iacgenie/collections.txt /opt/iacgenie/collections.txt
RUN set -eu; \
    apt-get update \
    && apt-get install -y --no-install-recommends python3 python3-venv git \
    && rm -rf /var/lib/apt/lists/*; \
    for bin in /opt/ansible/venv/bin/ansible*; do \
        ln -sfn "$bin" "/usr/local/bin/$(basename "$bin")"; \
    done; \
    chown -R runner:runner /opt/ansible /opt/iacgenie

ENV ANSIBLE_COLLECTIONS_PATH=/usr/local/share/ansible/collections \
    ANSIBLE_NOCOLOR=1 \
    ANSIBLE_RETRY_FILES_ENABLED=0

USER runner
WORKDIR /workspace

LABEL io.iacgenie.runner.role="cm-ansible" \
      io.iacgenie.runner.base="iacgenie-runner-base" \
      io.iacgenie.tool.ansible-core.version="${ANSIBLE_CORE_VERSION}" \
      io.iacgenie.collection.amazon.aws.version="${AMAZON_AWS_COLLECTION_VERSION}" \
      io.iacgenie.collection.community.general.version="${COMMUNITY_GENERAL_COLLECTION_VERSION}" \
      io.iacgenie.collection.ansible.posix.version="${ANSIBLE_POSIX_COLLECTION_VERSION}"

CMD ["sleep", "infinity"]
