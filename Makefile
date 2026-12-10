# =============================================================================
# IaCGenie Platform — local dev Makefile
# =============================================================================
# Wraps the canonical compose files + run_local.sh for convenience.
#
#   make dev-up / dev-down / dev-restart / dev-logs / dev-ps
#   make dev-verify  — health-check all services
#   make dev-seed    — seed dummy users, MinIO artifacts, Keycloak realm
#
# Config lives in infra/docker-compose/ (see infra/docker-compose/README.md).
# =============================================================================

SHELL := /bin/bash
.DEFAULT_GOAL := help

REPO_ROOT   := $(patsubst %/,%,$(dir $(abspath $(lastword $(MAKEFILE_LIST)))))
COMPOSE_DIR := $(REPO_ROOT)/infra/docker-compose
ENV_FILE    := $(COMPOSE_DIR)/environments/dev/.env

COMPOSE := docker compose \
	-f $(COMPOSE_DIR)/docker-compose.base.yml \
	-f $(COMPOSE_DIR)/environments/dev/docker-compose.override.yml \
	--env-file $(ENV_FILE)

.PHONY: help
help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

$(ENV_FILE):
	@cp $(COMPOSE_DIR)/environments/dev/.env.example $(ENV_FILE)
	@chmod 600 $(ENV_FILE)
	@echo "Created $(ENV_FILE) from template — review it before running the stack."

.PHONY: dev-env
dev-env: $(ENV_FILE) ## Create the dev .env file from the template (if missing)

.PHONY: dev-up
dev-up: $(ENV_FILE) ## Start the dev stack
	$(COMPOSE) up -d

.PHONY: dev-down
dev-down: ## Stop the dev stack (keeps volumes)
	$(COMPOSE) down

.PHONY: dev-restart
dev-restart: $(ENV_FILE) ## Restart the dev stack
	$(COMPOSE) restart

.PHONY: dev-logs
dev-logs: ## Tail the dev stack logs
	$(COMPOSE) logs -f

.PHONY: dev-ps
dev-ps: ## Show running dev services
	$(COMPOSE) ps

.PHONY: dev-verify
dev-verify: ## Health-check the dev stack (containers + localhost ports)
	./platform/run_local.sh verify

.PHONY: dev-seed
dev-seed: ## Seed dev data: dummy users, MinIO artifacts, Keycloak realm
	./scripts/seed-dev-data.sh

# --- F1 runner images (task F1.1; scan layer added by F6.2) ------------------
# Standalone image lineage under infra/runner-images/ (base + cm-ansible /
# cm-chef / cm-puppet / scan). Pins live in infra/runner-images/versions.env;
# these images are NOT wired into the compose stack yet (F1.2 does that).
.PHONY: build-runners runner-smoke

build-runners: ## Build iacgenie runner images (base + cm-ansible/chef/puppet/scan)
	bash scripts/build-runner-images.sh

runner-smoke: ## Smoke-test built runner images (versions + labels)
	bash scripts/build-runner-images.sh --smoke

# --- Open-core licensing (card F9.5) ----------------------------------------
# SPDX header sweep across the core tree (platform/backend + platform/frontend).
# Idempotent by construction: any file already carrying an SPDX-License-Identifier
# tag is left byte-for-byte alone, so a re-run produces an empty diff. `ee/` is
# BUSL-1.1, not MPL-2.0, and is stamped separately via
#   python3 scripts/licensing/add_headers.py --identifier BUSL-1.1 ee
# Positioning and contribution terms: docs/OPEN-CORE.md, CONTRIBUTING.md.
.PHONY: license-headers license-headers-check

license-headers: ## Stamp missing SPDX/MPL-2.0 headers onto core sources
	python3 scripts/licensing/add_headers.py

license-headers-check: ## Verify every core source carries an SPDX header (writes nothing)
	python3 scripts/licensing/add_headers.py --check
