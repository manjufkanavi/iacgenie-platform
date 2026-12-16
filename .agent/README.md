# .agent Directory — IaCGenie Platform Engineering Roles

This directory defines the engineering personas, MCP tool bundles, and skill assignments
for AI-assisted development on the IaCGenie platform.

## Structure

```
.agent/
├── personas/          # One markdown file per engineering role
│   ├── platform-architect.md
│   ├── backend-engineer.md
│   ├── frontend-engineer.md
│   ├── ux-designer.md
│   ├── ui-developer.md
│   ├── devops-engineer.md
│   ├── security-engineer.md
│   ├── qa-test-engineer.md
│   ├── product-manager.md
│   └── technical-documentation-engineer.md
├── mcps/              # MCP server configurations per role group
│   ├── shared-tools.json      # Everyone inherits these
│   ├── backend.mcps.json
│   ├── frontend.mcps.json
│   ├── design.mcps.json       # UX + UI Developer
│   ├── devops.mcps.json
│   ├── security.mcps.json
│   ├── testing.mcps.json
│   ├── product.mcps.json
│   └── documentation.mcps.json
├── skills-map.md      # Which Hermes skills belong to which role
└── README.md          # This file
```

## Usage

### Activating a Role (Hermes)

Each role maps to a dedicated Hermes profile:

```bash
# Example: work as Backend Engineer
hermes --profile iacgenie-backend "implement user registration endpoint"

# Available profiles:
#   iacgenie-architect
#   iacgenie-backend
#   iacgenie-frontend
#   iacgenie-ux
#   iacgenie-ui
#   iacgenie-devops
#   iacgenie-security
#   iacgenie-qa
#   iacgenie-product
#   iacgenie-docs       (Technical Documentation Engineer)
```

### Adding a New Role

1. Create `personas/<role-name>.md` following existing template structure
2. Add/update MCP bundle in `mcps/<role>.mcps.json` (inherit `shared-tools.json`)
3. Update `skills-map.md` with skill assignments
4. Create Hermes profile: `hermes init-profile --name iacgenie-<role>`

### MCP Bundle Convention

- Every bundle declares `"inherits": "shared-tools.json"` for baseline tools
- Role-specific servers listed under `"servers"` array
- Authentication via OpenBao — never hardcode credentials in these files
- Environment variable references use `${VAR_NAME}` syntax

## Relationship to Repo Structure

Per `WORKSPACE-CONVENTIONS.md`:
- `platform/` — Application code (primary focus for Backend/Frontend/UI/UX)
- `lightserv/` — LightSerp service (secondary focus)
- `infra/` — Shared infrastructure (DevOps/Security territory)
- `.agent/` — THIS directory (meta: role definitions, not application code)

## Governance

- Changes to personas require review by affected role owners
- MCP additions require security review (credential exposure risk)
- Skills promotions/demotions logged in skills-map.md changelog
