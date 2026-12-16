# Skill Assignment Matrix — IaCGenie Platform

Maps Hermes skills to engineering roles. Skills live centrally in `~/.hermes/skills/` (git repo: `skills`).
Each Hermes profile gets a curated subset based on assignments below.

## Legend
- **PRIMARY** — Core skill, must-have for role
- **SECONDARY** — Useful context, load on-demand
- **—** — Not applicable

## Master Matrix

| Skill | Architect | Backend | Frontend | UX | UI Dev | DevOps | Security | QA | PM |
|-------|-----------|---------|----------|----|----|--------|----------|----|----|
| deep-research | PRIMARY | SECONDARY | SECONDARY | PRIMARY | — | SECONDARY | SECONDARY | — | PRIMARY |
| ansible-iac-patterns | SECONDARY | — | — | — | — | PRIMARY | SECONDARY | — | — |
| docker-troubleshooting | SECONDARY | SECONDARY | — | — | — | PRIMARY | — | SECONDARY | — |
| keycloak | SECONDARY | PRIMARY | SECONDARY | — | — | PRIMARY | PRIMARY | — | — |
| openbao-admin | — | SECONDARY | — | — | — | PRIMARY | PRIMARY | — | — |
| openbao-production | SECONDARY | SECONDARY | — | — | — | PRIMARY | PRIMARY | — | — |
| sast-autofix | — | SECONDARY | — | — | — | SECONDARY | PRIMARY | PRIMARY | — |
| security-audit | SECONDARY | SECONDARY | — | — | — | SECONDARY | PRIMARY | SECONDARY | — |
| auth-integration | SECONDARY | PRIMARY | PRIMARY | — | — | SECONDARY | PRIMARY | SECONDARY | — |
| resume-ats-fixer | — | — | — | — | — | — | — | — | — |
| testing | SECONDARY | PRIMARY | PRIMARY | — | — | SECONDARY | — | PRIMARY | — |
| debugging | SECONDARY | PRIMARY | PRIMARY | — | — | SECONDARY | — | PRIMARY | — |
| github | SECONDARY | PRIMARY | PRIMARY | — | — | PRIMARY | — | SECONDARY | PRIMARY |
| dev-workflow | SECONDARY | PRIMARY | PRIMARY | — | — | SECONDARY | — | SECONDARY | SECONDARY |
| codebase-inspection | PRIMARY | PRIMARY | PRIMARY | — | — | SECONDARY | SECONDARY | SECONDARY | — |
| vite | — | — | PRIMARY | — | PRIMARY | SECONDARY | — | SECONDARY | — |
| microsoft-office | — | — | — | SECONDARY | — | — | — | — | PRIMARY |
| pptx-maker | — | — | — | PRIMARY | — | — | — | — | PRIMARY |
| claude-design | SECONDARY | — | SECONDARY | PRIMARY | PRIMARY | — | — | — | — |
| popular-web-designs | — | — | SECONDARY | PRIMARY | PRIMARY | — | — | — | — |
| sketch | — | — | SECONDARY | PRIMARY | SECONDARY | — | — | — | — |
| html-to-pdf | — | — | — | SECONDARY | — | — | — | — | SECONDARY |
| kraken-optimization* | — | — | SECONDARY | — | PRIMARY | — | — | — | — |
| canvas-smart-filter* | — | — | — | — | PRIMARY | — | — | — | — |
| disney-pixar-video-generation | — | — | — | SECONDARY | — | — | — | — | SECONDARY |
| multi-agent-orchestration | PRIMARY | SECONDARY | — | — | — | SECONDARY | — | — | — |
| kanban | SECONDARY | SECONDARY | SECONDARY | SECONDARY | SECONDARY | SECONDARY | SECONDARY | SECONDARY | PRIMARY |
| n8n-deployment | — | SECONDARY | — | — | — | PRIMARY | — | — | — |
| git-dual-remote-sync | — | SECONDARY | SECONDARY | — | — | PRIMARY | — | — | — |
| gitea-infrastructure | — | — | — | — | — | PRIMARY | — | — | — |
| product-on-existing-infra | PRIMARY | SECONDARY | — | — | — | PRIMARY | — | — | PRIMARY |
| local-prototype-build | SECONDARY | SECONDARY | PRIMARY | PRIMARY | PRIMARY | — | — | — | SECONDARY |
| llm-deployment | SECONDARY | PRIMARY | — | — | — | PRIMARY | — | — | — |
| rag-pipeline | SECONDARY | PRIMARY | — | — | — | SECONDARY | — | — | — |
| retrieval-engineering | SECONDARY | PRIMARY | — | — | — | — | — | — | — |
| huggingface-hub | SECONDARY | PRIMARY | — | — | — | — | — | — | — |
| llamaindex/langchain* | SECONDARY | PRIMARY | — | — | — | — | — | — | — |
| research-evaluation | PRIMARY | SECONDARY | — | SECONDARY | — | — | — | — | SECONDARY |
| phd-research-scholar | SECONDARY | — | — | — | — | — | — | — | SECONDARY |
| wiki-compiler | PRIMARY | — | — | — | — | — | — | — | SECONDARY |
| crisis-comms-pipeline | — | — | — | — | — | PRIMARY | SECONDARY | — | — |
| ethically-hacking | — | — | — | — | — | SECONDARY | PRIMARY | SECONDARY | — |
| computer-use/browser | SECONDARY | SECONDARY | PRIMARY | SECONDARY | PRIMARY | — | — | PRIMARY | — |

\* Skills referenced from available_skills list; verify existence before assignment.

## Tech Docs Role Assignments (technical-documentation-engineer / iacgenie-docs)

Added 2026-12-16 with the Technical Documentation Engineer role. Kept as a dedicated
section (matrix columns unchanged) — promote into the master matrix at the next quarterly audit.

| Skill | Tech Docs | Rationale |
|-------|-----------|-----------|
| deep-research | PRIMARY | Grounding doc structure in current best practice (Diátaxis, Write the Docs) |
| wiki-compiler | PRIMARY | Multi-source research → structured documentation synthesis |
| microsoft-office | SECONDARY | Exportable docs artifacts (Word/PPT) for external audiences |
| html-to-pdf | SECONDARY | PDF deliverables from authored HTML docs |
| vite | SECONDARY | In-app docs pages live in the Vite frontend (platform/frontend) |
| computer-use/browser | SECONDARY | Accuracy verification loop: walk documented workflows against the shipped UI |
| github | SECONDARY | Docs-as-code: PRs, review flow, conventional commits |
| kanban | SECONDARY | Doc work tracked as board cards like all other roles |

## Assignment Rules

1. **Primary skills** are loaded into the role's Hermes profile skills directory
2. **Secondary skills** remain in central `~/.hermes/skills/` — accessible via skill_view when needed
3. **Conflicts resolved by**: Most recently updated version wins; duplicates archived to `_archive/`
4. **New skills**: Any skill created during role work starts as SECONDARY everywhere until promoted

## Maintenance Cadence
- Monthly: Review primary skill freshness (last-used timestamps)
- Quarterly: Full audit against competency maps in personas
- On-change: Update this matrix when skills are added/deprecated
