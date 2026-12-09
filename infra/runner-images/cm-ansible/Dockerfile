# =============================================================================
# IaCGenie runner image — SLIM LAYER: cm-ansible (task F1.1)
# =============================================================================
# ansible-core + ansible-lint + the pinned galaxy collections, on top of
# iacgenie-runner-base. Inherits tofu/git/ssh/awscli/openbao/conftest/trivy/
# checkov from the base.
#
# Why a virtualenv instead of `pip install --break-system-packages`:
#   debian bookworm ships pip 23.0.1, which predates that flag (PEP 668 landed
#   in pip 23.1) and refuses system-site installs anyway. An isolated venv is
#   both the portable and the auditable option; the entrypoints are linked onto
#   PATH so callers just type `ansible-playbook`.
#
# ansible-lint (F7.4-followup) joins the SAME venv: the G1 syntax gate runs
# `ansible-lint --offline` and only degrades to `ansible-playbook --syntax-check`
# when the binary is absent — baking it in retires that degradation. The
# top-level wheel is SHA256-gated against checksums.sha256 (fail-closed);
# transitive pip deps resolve at build time and are recorded via pip freeze in
# /opt/iacgenie/build-info.txt. Compatibility verified on PyPI for the pin:
# requires_python>=3.10 (bookworm's 3.11 OK) and ansible-core>=2.16.19,!=2.17.*
# (our 2.19.15 ceiling OK).
#
# BUILD CONTEXT is infra/runner-images/ (see base/Dockerfile header).
# =============================================================================
ARG BASE_IMAGE=iacgenie-runner-base:1.0.0

FROM ${BASE_IMAGE} AS ansible-builder

ARG ANSIBLE_CORE_VERSION=""
ARG ANSIBLE_LINT_VERSION=""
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
COPY checksums.sha256 /tmp/checksums.sha256

RUN set -eu; \
    [ -n "$ANSIBLE_CORE_VERSION" ] || { echo "ERROR: ANSIBLE_CORE_VERSION build-arg empty" >&2; exit 1; }; \
    [ -n "$ANSIBLE_LINT_VERSION" ] || { echo "ERROR: ANSIBLE_LINT_VERSION build-arg empty" >&2; exit 1; }; \
    python3 -m venv /opt/ansible/venv; \
    /opt/ansible/venv/bin/pip install --no-cache-dir --disable-pip-version-check \
        "ansible-core==${ANSIBLE_CORE_VERSION}"; \
    # ---- ansible-lint: top-level wheel SHA256-gated (fail-closed) -----------
    sum_for() { awk -v f="$1" '$2 == f { print $1; exit }' /tmp/checksums.sha256; }; \
    /opt/ansible/venv/bin/pip download --no-deps --disable-pip-version-check \
        -d /tmp/lint-wheels "ansible-lint==${ANSIBLE_LINT_VERSION}"; \
    lint_whl="$(find /tmp/lint-wheels -maxdepth 1 -name 'ansible_lint-*-py3-none-any.whl' | head -n 1)"; \
    [ -n "$lint_whl" ] || { echo "ERROR: no ansible-lint wheel downloaded for ${ANSIBLE_LINT_VERSION}" >&2; exit 1; }; \
    want="$(sum_for "$(basename "$lint_whl")")"; \
    if [ -z "$want" ]; then \
        echo "ERROR: no SHA256 recorded for '$(basename "$lint_whl")' in checksums.sha256" >&2; \
        echo "       refresh with: scripts/build-runner-images.sh --refresh-checksums" >&2; \
        exit 1; \
    fi; \
    echo "$want  $lint_whl" | sha256sum -c -; \
    /opt/ansible/venv/bin/pip install --no-cache-dir --disable-pip-version-check "$lint_whl"; \
    rm -rf /tmp/lint-wheels; \
    # expose the ansible entrypoints on PATH (glob covers ansible-lint)
    for bin in /opt/ansible/venv/bin/ansible*; do \
        ln -sfn "$bin" "/usr/local/bin/$(basename "$bin")"; \
    done; \
    export ANSIBLE_COLLECTIONS_PATH=/usr/local/share/ansible/collections; \
    mkdir -p "$ANSIBLE_COLLECTIONS_PATH"; \
    ansible-galaxy collection install \
        -r /opt/ansible/requirements.yml \
        -p "$ANSIBLE_COLLECTIONS_PATH" --force; \
    ansible-galaxy collection list > /opt/iacgenie/collections.txt; \
    { ansible --version; \
      echo "## pip freeze (ansible venv)"; \
      /opt/ansible/venv/bin/pip freeze; \
    } >> /opt/iacgenie/build-info.txt

# --------------------------------------------------------------------------
FROM ${BASE_IMAGE}

ARG ANSIBLE_CORE_VERSION=""
ARG ANSIBLE_LINT_VERSION=""
ARG AMAZON_AWS_COLLECTION_VERSION=""
ARG COMMUNITY_GENERAL_COLLECTION_VERSION=""
ARG ANSIBLE_POSIX_COLLECTION_VERSION=""

USER root

# Ship the prepared venv + collections, reinstall only the interpreter bits the
# venv needs at run time, and re-publish the entrypoints on PATH.
COPY --from=ansible-builder /opt/ansible /opt/ansible
COPY --from=ansible-builder /usr/local/share/ansible/collections /usr/local/share/ansible/collections
COPY --from=ansible-builder /opt/iacgenie/collections.txt /opt/iacgenie/collections.txt
# builder inherited the base build-info and APPENDED ansible-core/ansible-lint
# provenance (incl. pip freeze) — ship the superset.
COPY --from=ansible-builder /opt/iacgenie/build-info.txt /opt/iacgenie/build-info.txt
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
      io.iacgenie.tool.ansible-lint.version="${ANSIBLE_LINT_VERSION}" \
      io.iacgenie.collection.amazon.aws.version="${AMAZON_AWS_COLLECTION_VERSION}" \
      io.iacgenie.collection.community.general.version="${COMMUNITY_GENERAL_COLLECTION_VERSION}" \
      io.iacgenie.collection.ansible.posix.version="${ANSIBLE_POSIX_COLLECTION_VERSION}"

CMD ["sleep", "infinity"]
