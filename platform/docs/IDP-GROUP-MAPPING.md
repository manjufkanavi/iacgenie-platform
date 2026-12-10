# IdP group → role mapping (F8.7)

Admin-configurable mapping from an identity-provider group to a canonical app
role. Shipped as part of the F8 multi-user wave; SAML attribute contracts are out
of scope. SCIM provisioning (**P5.4**) has since landed in Phase 5 and consults
these very rows as one of its role candidates — see
[`SCIM-PROVISIONING.md`](./SCIM-PROVISIONING.md).

```
Keycloak group ──► idp_group_mappings (app DB) ──► SUGGESTED role at login
                                                      │
                     org_memberships / project_role_overrides  ◄── ALWAYS WINS
```

## The one rule

**The app database is the authorization source of truth.** A mapped group only
shapes the role a caller is *greeted* with when their token arrives; it never
admits, promotes or demotes anybody. Precedence, highest first
(`services/permissions.resolve_effective_role`):

| Rank | Source | Meaning |
| ---- | ------ | ------- |
| 1 | `project_role_overrides.role` | per-project grant — a DECISION |
| 2 | `org_memberships.role` | organisational membership — a DECISION |
| 3 | token role claims (`realm_access.roles`, client roles, `role`) | what the IdP asserted |
| 4 | **`idp_group_mappings.role`** | F8.7 **suggestion** — fills the gap only |
| 5 | `member` | the blanket default |

Inside `_extract_role` (`platform/backend/middleware/jwt_validator.py`) the
suggestion sits **behind every explicit role claim**, so a token that asserts a
role keeps it. The suggestion is also published as the `suggested_role` claim so
the UI can explain a greeting instead of hiding it.

## Configuration

Rows live in the app DB (migration `045_idp_group_mappings`) and are edited
under **Settings ▸ SSO** or through the API. The table ships **empty**: an
install that never configures a mapping behaves exactly as before F8.7.

The mapping is **instance-wide, not per-organisation** — the IdP realm belongs
to the installation, so the table deliberately has no `org_id` and no RLS
policy (same reasoning migration 044 documented for `audit_logs`).

### Environment variables

| Variable | Default | Effect |
| -------- | ------- | ------ |
| `IDP_GROUP_MAPPING_ENABLED` | `true` | `false` switches the lookup off entirely (rows stay, nothing reads them) |
| `IDP_GROUP_CLAIMS` | `realm_groups,groups` | claim names consulted for group membership, in order |

Both are documented in `platform/backend/.env.example` and passed through to the
backend, celery worker and beat containers in `infra/docker-compose/docker-compose.base.yml`.

## The claim-name caveat (read this first when "nothing happens")

There is **no single standard claim** for group membership:

* stock Keycloak's *Group Membership* mapper emits **`groups`**;
* several deployments add a mapper emitting **`realm_groups`** (the spelling
  §F8.7 names);
* realms nest values (`realm_access.groups`) or use bespoke names such as
  `realm_roles`.

Defaults consult `realm_groups` then `groups`. Replace them wholesale with
`IDP_GROUP_CLAIMS` — dotted paths are supported. The dashboard prints the
names it is actually reading, and `GET /api/idp-mappings` republishes them, so
the mismatch is visible without grepping logs.

Values may be a list or a comma-separated string. Keycloak group **paths**
(`/iacgenie/platform-leads`) match on either the full path or the leaf, and
comparison is case-insensitive.

When several groups match, the **strongest configured role wins**; equal ranks
tie-break alphabetically so two workers never disagree. Disabled rows and rows
holding a role outside the canonical vocabulary are ignored.

## Two role vocabularies — do not mix them

Rows **store** the canonical vocabulary (`owner` / `admin` / `member` /
`viewer`, the same closed set as `org_memberships`). Anything publishing a
suggestion into a **token-shaped** field must translate it first, because a bare
`admin` in a token claim means the legacy *platform* admin — which
`to_canonical_role` faithfully reads back as `owner`. `MappedRole.backend_role`
performs that translation (`admin → project-admin → admin`, losslessly);
`suggested_role` keeps the canonical spelling for display.

## HTTP surface (`routers/idp_mapping.py`)

| Method | Path | Floor | Notes |
| ------ | ---- | ----- | ----- |
| `GET` | `/api/idp-mappings` | any authenticated user | rows + `consulted_claims` + `assignable_roles` |
| `POST` | `/api/idp-mappings` | `identity:mapping-manage` (admin) | add, or replace an equivalently-spelled group |
| `PUT` | `/api/idp-mappings/{id}` | `identity:mapping-manage` | amend role / `enabled` / note |
| `DELETE` | `/api/idp-mappings/{id}` | `identity:mapping-manage` | withdraw (admitted people keep their role) |
| `GET` | `/api/idp-mappings/preview` | any authenticated user | the CALLER'S OWN groups + suggestion |

Mutations write an `audit_logs` row through the central F8.8 writer with
`org_id = NULL` (an installation-level action attributed to a tenant would be a
lie). Errors are reference-coded: `MAPPING_NOT_FOUND` (404), `INVALID_IDP_ROLE`
/ `INVALID_IDP_GROUP` (422), `IDP_MAPPING_STORE_UNAVAILABLE` (503 — the table
is missing or the pool is down; an operational problem, not bad input).

## Failure modes are quiet by design

An unmigrated install, a SQLite test run, a dead pool or a switched-off
subsystem all yield **"no suggestion"** plus a 60-second cooldown, never a 500
on the login path. Mapping rows are cached for 60 seconds; `clear_cache()` (and
any admin write) drops the snapshot.

## Dev-realm groups

`infra/scripts/kc_clients.py` grew an idempotent step that creates
`iacgenie-{owners,admins,members,viewers}` in the dev realm so there is
something to map. It is a **repo file**: invoking it contacts the Keycloak on
`127.0.0.1:8083`, so run it deliberately against a dev realm only.

> Flagged for a human: root-level `setup_keycloak_realm.py` does not parse at
> HEAD (line 56 contains a redaction artefact — an unterminated
> `Authorization: Bearer …` string). Repairing credential-bearing lines is out
> of scope for this card; the group step therefore landed in `kc_clients.py`.

## Deliberately absent

- **SCIM provisioning** — no longer absent: landed as P5.4 and consuming these
  rows as one of its role candidates (`platform/backend/scim/`,
  `platform/docs/SCIM-PROVISIONING.md`).
* **Automatic org join by email domain** — F8.9, deferred by the spec.
* **SAML attribute mapping** — the card covers OIDC group claims only.
