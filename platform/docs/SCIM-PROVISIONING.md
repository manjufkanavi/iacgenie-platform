# SCIM 2.0 provisioning (P5.4 / F8.10)

Machine-to-machine user and group provisioning so an external identity provider
(Okta, Entra ID, Google Workspace…) can drive **joiner–leaver** flows against
IaCGenie. Shipped as part of the Phase 5 wave on top of the F8 tenancy model.

```
Okta / Entra ──bearer token──► /scim/v2/Users ····► org_memberships   (ADMITTED)
                                     │        └──► invitations        (HELD, active=false)
                                     ├──► scim_groups.role ─┐
   Keycloak realm groups ─────────────┴──► idp_group_mappings ┴─► F8.7 resolver ─► role
```

Code: `platform/backend/scim/` (logic) + `platform/backend/routers/scim.py`
(HTTP) + `platform/backend/routers/orgs.py` (credential administration) +
migration `046_scim_provisioning`.

---

## 1. The two doctrines

**(1) The platform never invents accounts.** `POST /scim/v2/Users` for an address
with no `users` row does **not** fabricate one — passwords, SSO identity and the
Keycloak binding are out of scope. It issues a normal **F8.5 invitation** (same
hash-at-rest single-use token, same 7-day expiry, same accept ceremony) and
reports the principal as `active: false`. The IdP asks; the human answers.

**(2) A group confers a role; it never creates one.** Group rows feed
`services.idp_group_mapping.resolve_role_for_groups` — the F8.7 resolver — next to
the installation-wide `idp_group_mappings`, so the strongest configured role wins
and the vocabulary stays in one place. `owner` is **unreachable** from SCIM
(`SCIM_ASSIGNABLE_ROLES` withholds it): an IdP push can never mint a second owner.

| SCIM | Platform effect | Reported `active` |
|------|-----------------|-------------------|
| `POST /Users` (account exists) | `org_memberships` upsert | `true` |
| `POST /Users` (no account) | pending `invitations` row + invite mail | `false` |
| `PATCH … {"op":"replace","path":"active","value":false}` | membership **removed** (+ audit row) | `false` |
| `POST/PUT /Groups` | `scim_groups` row (role + synced roster) | — |

Departure deletes the membership row rather than flagging it: the platform has no
"inactive membership" state, and inventing one would fork the authorization model.
Re-enabling a departed user therefore arrives as a fresh `POST /Users`.

---

## 2. Authentication — deliberately unlike the platform JWT

Every other router authenticates with `Depends(verify_token)` (HS256 JWT, carries
`uid`/`role`). A SCIM connector has no user session, so `/scim/v2` uses an
**org-scoped bearer credential**:

| | Platform API | SCIM surface |
|---|---|---|
| Credential | user JWT (Keycloak-backed) | `scim_tokens` bearer (migration 046) |
| Verified by | `middleware/auth_middleware.verify_token` | `routers/scim.require_scim_principal` |
| Tenant source | JWT claims → membership lookup (`middleware/org_context`) | the **token row itself** |
| Errors | `{"error","message","code"}` | RFC 7644 §3.12 `Error` envelope |
| Media type | `application/json` | `application/scim+json` |
| Middleware | org context resolves `request.state.org_id` | `/scim` is **exempt** (no JWT to resolve from) |

Issuing a credential is an **admin action on the org surface**, not on the machine
path it unlocks:

```bash
curl -X POST https://host/api/orgs/<org_id>/scim-token \
     -H "Authorization: Bearer <admin-jwt>" -H 'Content-Type: application/json' \
     -d '{"name":"okta-production"}'
# => {"id": "...", "name": "okta-production", "token": "iscim_…", "token_hint": "iscim_…",
#     "note": "Copy this token now - only its SHA-256 hash is stored. …"}

curl -X DELETE https://host/api/orgs/<org_id>/scim-token/<token_id> -H "Authorization: Bearer <admin-jwt>"
```

Properties worth knowing:

* the plaintext is returned **exactly once**; only `SHA-256(plaintext)` is stored,
  plus a short non-secret `token_hint` so two rotated credentials stay
  distinguishable. Losing it means **rotating**, not recovering;
* re-issuing under a **live** name is `409 SCIM_TOKEN_NAME_TAKEN` — revoke first,
  so an operator can never end up with two indistinguishable live credentials;
* revocation stamps `revoked_at` (the row survives as evidence) and takes effect
  on the very next request;
* unknown, malformed and revoked credentials are **indistinguishable** to the
  caller (enumeration resistance);
* every SCIM mutation writes an `audit_logs` row through the central F8.8 writer
  with `org_id` set and the actor namespaced as `scim:<token name>`;
* the whole surface answers `403 invalidAuthZ` when `SCIM_ENABLED=false`.

Authorization for issuance/listing/revocation is doubly gated: the F8.4 ability
`identity:scim-token-manage` (admin floor) **and** the org-local admin check.

---

## 3. Endpoint surface

```
GET    /scim/v2/Users?startIndex=&count=&filter=   list (paged, filterable)
GET    /scim/v2/Users/{id}                         one principal
POST   /scim/v2/Users                              create (admit or HOLD)
PUT    /scim/v2/Users/{id}                         replace
PATCH  /scim/v2/Users/{id}                         Operations (RFC 7643 §3.5.1)
GET    /scim/v2/Groups?startIndex=&count=&filter=  list
GET    /scim/v2/Groups/{id}                        one group
POST   /scim/v2/Groups                             create
PUT    /scim/v2/Groups/{id}                        replace
```

`PATCH /Users/{id}` honours `active`, `groups`, `name`, `name.givenName` and
`name.familyName`. Anything else (`userName`, `externalId`, `emails`) is refused
with `400 invalidOperation` rather than silently ignored — a connector told "ok"
about a change that never landed is worse than one told "no". `userName` is
immutable: SCIM cannot rename or merge platform accounts.

Listing returns the RFC 7644 §3.4 `ListResponse` envelope
(`schemas` / `totalResults` / `itemsPerPage` / `startIndex` / `Resources`).
`startIndex` is **1-based**; `count` is capped at 200.

### Filter subset (RFC 7644 §3.4.2.2)

Supported: `eq ne co sw ew gt ge lt le`, `and` / `or` / `not`, parentheses,
double-quoted attributes and values (unquoted attribute names tolerated),
case-insensitive string comparison, multi-valued attributes (`emails.value`,
`members.value`) matched on ANY entry.

* Unsupported comparator (`pr`, `dt`) → `400 invalidFilter`.
* Malformed syntax → `400 invalidFilter`.
* **Unknown attribute → condition ignored** (interoperability: vendors sprinkle
  `memberOf`/`entitlements` into filters; failing the query would break a sync
  over a field we never claimed to store). Logged at DEBUG.

Known attributes — Users: `id`, `userName`, `externalId`, `nickName`,
`name.formatted|givenName|familyName|middleName`, `emails.value|type`, `active`,
`groups.value|display`. Groups: `id`, `displayName`, `externalId`,
`members.value|display`.

### Who is in a group?

The IdP owns that answer. `scim_groups.members` is a JSON roster refreshed
wholesale by the connector (last-write-wins); `User.groups` in a response is
**derived** from those rosters, never fabricated. Persisting a second copy of the
relation would guarantee drift.

---

## 4. Group → role mapping

Three sources compete, ranked by the F8.7 resolver (strongest wins, ties broken
alphabetically by group spelling):

1. the organisation's `scim_groups.role` (**tenant-scoped** — Acme's `Engineering`
   and Globex's `Engineering` are different groups);
2. the installation's `idp_group_mappings` (F8.7, no `org_id` by design);
3. `member` when nothing matches.

Mappings remain **suggestions** in the F8.7 sense — but note the asymmetry: a
SCIM push writes the resulting role into `org_memberships`, which *is* a decision.
That is the point of the card (an IdP asserting employment should be able to
grant), which is why `owner` is withheld and why every such write is audited.

---

## 5. Isolation

* The org id enters **only** through `ScimPrincipal`, derived from the verified
  credential row. No path segment, query parameter or body field can nominate a
  tenant.
* Every statement in `scim/` names `org_id`; a resource id belonging to another
  organisation answers `404 notFound`, identical to a typo.
* `scim_tokens` / `scim_groups` carry **no RLS policy** — the token lookup must
  answer "which org owns this credential?" *before* any tenant context exists
  (the same chicken-and-egg argument that put `organizations`, `org_memberships`
  and `invitations` in migration 043's `EXCLUDED_FROM_RLS`). Isolation is
  structural instead, and pinned by `tests/test_scim_api.py`.
* `middleware.rate_limiting` still fronts `/scim`: bursts are finite and a stolen
  token should not be able to hammer the tenant.

---

## 6. Configuration

| Variable | Default | Effect |
|----------|---------|--------|
| `SCIM_ENABLED` | `true` | `false` → every `/scim/v2` request answers `403 invalidAuthZ` |
| `IDP_GROUP_MAPPING_ENABLED` | `true` | F8.7 switch; also gates the installation-level candidates SCIM consults |
| `INVITE_BASE_URL` / `FRONTEND_BASE_URL` | `http://localhost:5173` | Where a SCIM-issued hold's accept link points |

Documented in `platform/backend/.env.example` and passed through to backend,
celery worker and beat in `infra/docker-compose/docker-compose.base.yml`.

---

## 7. Operational notes

* **Hold ≠ admission.** A held principal appears in listings with `active:false`
  until the invitee signs up and redeems the F8.5 invitation. Their SCIM id is
  the invitation UUID; after admission the id becomes the platform user id (the
  IdP should re-sync).
* **Mail is advisory.** A SCIM-created hold delivers the invite through the same
  transport as `POST /api/orgs/{id}/invitations`, off the request path in a daemon
  thread. A dead mailbox never fails the provisioning call.
* **Deleting the last owner is refused** (`403 invalidAuthZ`), mirroring
  `LAST_OWNER_PROTECTED` on the org surface — an IdP glitch must not lock a tenant.
* **Bulk syncs** page with `startIndex`/`count`; `totalResults` tells the connector
  when to stop.

---

## 8. EE boundary (why this package is shaped the way it is)

SCIM is a plausible BUSL-1.1 premium feature, so the core implementation obeys
four rules that make promotion mechanical:

1. **Framework-free** — nothing under `platform/backend/scim/` imports FastAPI or
   an ORM session; routing/content-negotiation lives in `routers/scim.py`, and
   refusals are raised as `ScimApiError` rendered at the edge.
2. **Lazy, function-local collaborators** — `repositories.org_repository`,
   `services.idp_group_mapping`, `services.audit`, `services.email_service` and
   the invite accept-link builder in `routers/orgs.py` are imported *inside* the
   functions that use them.
3. **Constructor injection** — repositories and the invite-notification hook are
   constructor arguments with lazy-singleton fallbacks.
4. **One tenant rule, stated once** — the org id arrives only via the verified
   credential.

Extraction recipe: copy `platform/backend/scim/` → `ee/scim/`, copy the two
routers out of `routers/scim.py`, re-point the lazy imports at their core homes,
and mount behind the licence guard in `app_factory`. No core module imports from
`ee/`, so the community build keeps compiling either way. Tracked in
[`docs/OPEN-CORE.md`](../../docs/OPEN-CORE.md).

---

## 9. Testing

```bash
cd platform/backend
.venv/bin/python -m pytest tests/test_scim_api.py tests/unit/test_scim_core.py -q
```

`tests/test_scim_api.py` covers user CRUD + deactivation, group sync, filtering
and paging, wrong-token `401`, the kill switch and **cross-org isolation** (two
orgs, independently scoped tokens) against in-memory doubles — no database, no
broker, no mail, no live IdP. `tests/unit/test_scim_core.py` pins the wire format,
the filter grammar, credential hashing/rotation and the migration's shape and
chain.
