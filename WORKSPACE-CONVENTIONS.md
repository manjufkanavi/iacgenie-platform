# Workspace Conventions

## Repository Structure

```
iacgenie-platform/
├── platform/          # IaCGenie application code
│   ├── backend/       # Python FastAPI
│   ├── frontend/      # React/Next.js dashboard
│   ├── infra/         # Terraform modules
│   └── docs/          # Platform docs
│
├── lightserv/         # LightSerp service
│   ├── src/           # TypeScript API
│   ├── webui/         # Next.js WebUI
│   ├── scripts/       # Utility scripts
│   ├── infra/         # Service-specific infra
│   └── docs/          # Service docs
│
├── infra/             # Shared infrastructure (Docker, Ansible, Nginx)
│   ├── docker-compose/    # Docker Compose files
│   ├── ansible/           # Ansible roles and playbooks
│   ├── nginx/             # Nginx vHost configs
│   ├── certs/             # TLS certificates
│   ├── keycloak/          # Keycloak realm config
│   ├── configs/           # Prometheus, Loki, cloudflared
│   ├── systemd/           # Systemd units
│   ├── scripts/           # Deploy/backup/management scripts
│   ├── docs/              # Infrastructure docs
│   └── tests/             # Infrastructure integration tests
│
├── shared/            # Cross-cutting concerns
│   └── docs/              # Architecture, ops cheatsheet
│
└── scripts/           # Root-level scripts (deploy.sh)
```

## Conventions

### Code
- Python: ruff for formatting, mypy for type checking
- TypeScript: ESLint + Prettier (via webui/ and platform/frontend/)
- Go: Standard gofmt + golint

### Ansible
- Roles go in `infra/ansible/roles/<role-name>/`
- Playbooks go in `infra/ansible/playbooks/`
- Inventory in `infra/ansible/inventory/`
- Group vars in `infra/ansible/vars/`

### Docker
- Docker Compose files in `infra/docker-compose/`
- Per-service compose files: `docker-compose-<service>.yml`
- Unified compose: `docker-compose-unified.yml`

### Git
- Main branch: `main`
- Feature branches: `feat/<description>`
- Bug fixes: `fix/<description>`
- Commits: Conventional commits format

### Secrets
- Never commit secrets
- Use OpenBao for production secrets management
- `.env.example` files document required env vars
- Actual `.env` files are gitignored


## Alembic migration numbering (added 2026-12-10, supervised phase-2 pipeline)

- Revision IDs are sequential zero-padded strings matching the filename prefix (`020_xxx.py` -> `revision = "020"`).
- NEVER assume the next number: run `alembic heads` (or read the highest committed migration) and chain `down_revision` to THAT head. Parallel workstreams land out of numeral order; the chain is defined by ID linkage, not filename order.
- Uncommitted drafts in the tree that reuse `020` (`020_monitoring_schedules.py`, `020_aws_config_events.py`) MUST be renumbered (021, 022, ...) and re-chained (`down_revision` pointing at the preceding LANDED revision) before committing — duplicate revision IDs or branched chains break `alembic upgrade head` for everyone.
- Before committing a migration: verify single head with `alembic heads` (or the graph-walk check used in tests/unit/test_budget_gate.py).

## License headers (added 2026-12-10, card F9.5 open-core split)

- The core tree is **MPL-2.0** (root `LICENSE`); `ee/` is **BUSL-1.1** (`ee/LICENSE`).
  Positioning and contribution terms: `docs/OPEN-CORE.md`, `CONTRIBUTING.md`.
- Every Python source file carries `# SPDX-License-Identifier: MPL-2.0`; TypeScript /
  JavaScript sources carry `// SPDX-License-Identifier: MPL-2.0`. Placement is
  mechanical: **after** a shebang, **after** a PEP 263 `coding:` cookie (Python only
  honours it on lines 1-2), otherwise at the very top — which keeps the tag above a
  module docstring, so `__doc__` survives.
- Sweep and verify with the repo tooling; never hand-edit headers en masse:

  ```bash
  make license-headers         # stamp what is missing (idempotent)
  make license-headers-check   # CI-shaped: writes nothing, exits 1 if anything is bare
  ```

- Derived artefacts must be regenerated after a sweep-touching edit. Example: the
  embedded Lambda blob in `platform/backend/templates/cfn/aws_config_relay.yaml` is
  generated from `templates/cfn/lambda_forwarder.py` — after changing the latter run
  `cd platform/backend && .venv/bin/python scripts/gen_cfn_lambda_zip.py`, or
  `tests/unit/test_monitoring_aws_relay.py` fails by design.
- New files: add the header in the same commit as the file.
