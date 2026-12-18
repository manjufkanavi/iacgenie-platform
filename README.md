# IacGenie Platform

Unified monorepo for the entire IacGenie platform — IaCGenie (AI infrastructure code generation) and LightSerp (SERP/search MCP service) with shared infrastructure.

## Repository Structure

```
iacgenie-platform/
├── platform/          # IaCGenie application (backend + frontend)
├── lightserv/         # LightSerp service (API + WebUI + gateway + MCP server)
├── infra/             # Shared infrastructure (Docker, Ansible, Nginx, scripts)
├── shared/            # Cross-cutting docs and conventions
└── .github/workflows/ # CI/CD pipelines
```

## Quick Start

### Local development (Mac / Linux workstation)

```bash
# Create the dev env file from the template (first run only)
cp infra/docker-compose/environments/dev/.env.example \
   infra/docker-compose/environments/dev/.env

# Boot the full dev stack, health-check it, and seed dummy data
./platform/run_local.sh up
./platform/run_local.sh verify
./scripts/seed-dev-data.sh
```

See `platform/docs/DEV-STACK.md` for the full guide (services, ports, seeding,
troubleshooting).

### Server deployment

```bash
# Deploy full stack
./scripts/deploy.sh

# Deploy a single service group
./scripts/deploy.sh --group lightsrp
./scripts/deploy.sh --group iacgenie

# Run backups
./scripts/deploy.sh --backup
```

## Architecture

- **Shared Infrastructure**: PostgreSQL, Redis, MinIO, OpenBao, Keycloak, Gitea, SearXNG, NSQ, Loki/Prometheus/Grafana, Cloudflare Tunnel
- **IaCGenie**: NLP → Terraform/Docker/K8s generation with multi-model support — including an AI-drawn architecture diagram you review and approve before code generation (see `platform/docs/DIAGRAM-GATE.md`)
- **Mixed prompts**: one request can provision infrastructure AND configure software inside it — the composite path is documented in `docs/MIXED-INFRA-PROMPTS.md`
- **LightSerp**: Privacy-focused SERP extraction with MCP interface
- **All services bound to 127.0.0.1** — external access via Cloudflare Tunnel + Nginx

See `shared/docs/ARCHITECTURE.md` for full details.
