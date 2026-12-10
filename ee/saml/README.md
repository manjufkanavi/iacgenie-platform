# `ee/saml/` — SAML connector extras

**Status: PLACEHOLDER — empty by design.** Policy only; no code has moved here
(see [`../README.md`](../README.md) for the occupants policy).

## Intended residents

Enterprise identity-provider ergonomics that sit beside — never inside — the core
authentication path (`platform/backend/middleware/jwt_validator.py`,
`platform/backend/auth_providers/`, `setup_keycloak_realm.py`):

* **Enterprise IdP connectors and quirk packs** — Entra ID, Okta, Ping and
  ForgeRock differences normalised behind one interface.
* **Attribute-mapping packs** — declarative claim→role translation tuned per IdP,
  feeding the core group-to-role mapping (application DB stays the authZ source
  of truth; mappings remain suggestions).
* **Metadata federation helpers** — bulk entity/metadata ingestion and rotation
  assistance for large federations.

## Why this is enterprise, not core

Core authenticates through OIDC/JWT against Keycloak and accepts IdP group
suggestions; that path is deliberately small and auditable. SAML federation
carries per-customer variability and support obligations that belong to a paid
relationship, and the core must keep booting cleanly when this area is absent.

## Promotion trigger

A signed design partner with a hard SAML deadline. Not before.
