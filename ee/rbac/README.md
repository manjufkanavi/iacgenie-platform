# `ee/rbac/` — advanced RBAC-override extras

**Status: PLACEHOLDER — empty by design.** Policy only; no code has moved here
(see [`../README.md`](../README.md) for the occupants policy).

## Intended residents

Extensions layered on top of the core organisation/permission model
(`platform/backend/config/roles.py`, `repositories/org_repository.py`,
`routers/orgs.py`) that only make sense at enterprise scale:

* **Cross-org role inheritance** — a parent organisation granting a role shape
  that child organisations inherit, with explicit deny precedence.
* **Break-glass elevation** — time-boxed privilege acquisition with mandatory
  justification, dual approval and an immutable audit trail (auditing itself is
  core; the *approval choreography* is the EE part).
* **Custom ability packs** — customer-defined ability vocabularies registered
  through the core ability map rather than baked into it.

## Why this is enterprise, not core

Core ships a complete, opinionated role hierarchy (`member`, `project-admin`,
`platform-admin`) plus per-project overrides. That covers ordinary teams. These
extras exist for organisations with formal segregation-of-duty regimes, and they
carry contractual weight (approval chains, retention) that the community project
cannot promise to maintain.

## Promotion trigger

Move code here when a paying engagement requires it **and** the core seam already
exists to hang it from. Until then it stays out.
