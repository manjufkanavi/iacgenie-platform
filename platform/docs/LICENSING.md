# Licensing (F9.4) — offline, instance-bound grants

Grants are **Ed25519-signed** and bound to *this installation's* Instance ID.
Activation is an **offline upload**; the platform never phones home. Lifecycle:
`valid` → `expiring_soon` (≤ 30 days left) → `grace` (≤ 14 days past expiry) →
`expired`. `no_license` is the unactivated state.

## Components

| Piece | Path |
|-------|------|
| Verification / state machine | `platform/backend/services/license_service.py` |
| Typed config | `platform/backend/config/license.py` |
| Read-only guard (opt-in) | `platform/backend/middleware/license_guard.py` |
| API | `platform/backend/routers/license.py` — `GET /api/license/status`, `GET /api/license/binding-request`, `POST /api/license/activate`, `DELETE /api/license` |
| Vendor CLI | `platform/backend/scripts/license_tool.py` (`genkey`, `sign`, `verify`, `inspect`) |
| Operator UI | `platform/frontend/pages/LicensePage.tsx` + `services/licenseService.ts` |

## Environment variables

| Variable | Default | Meaning |
|----------|---------|---------|
| `LICENSE_PUBLIC_KEY` | *(unset)* | **Path** to the issuer public key (compose ships `./data/licenses/license-public.pem`) **or** the inline PEM/base64 key. A single-line value naming a readable file is loaded from disk; anything else is taken verbatim. |
| `LICENSE_PUBLIC_KEY_FILE` | *(unset)* | Explicit path alternative, consulted only when `LICENSE_PUBLIC_KEY` is empty. |
| `LICENSE_STATE_DIR` | `<backend>/var/licensing` (compose: `/app/data/licenses`) | Holds `instance.id` + `license.lic`. **Must be persistent storage.** |
| `LICENSE_READ_ONLY_UNTIL_ACTIVATED` | `false` | `"true"/"1"/"yes"/"on"` turns on hard enforcement (mutations → `403 LICENSING_REQUIRED`). Absent/false ⇒ warn-only, so a community install is never bricked. |
| `LICENSE_PRODUCT_NAME` | `iacgenie` | Product identity checked inside a grant (grants may carry `"*"`). |

Every variable is declared in `platform/backend/.env.example` and passed through
by `infra/docker-compose/docker-compose.base.yml` (plus the dev/prod override
siblings).

## Deployment: the state directory is sacred

Regenerating `instance.id` **orphans every issued grant** — a renewal has to be
re-issued against a brand-new binding. Therefore:

* compose mounts the **named volume** `iacgenie_license_state` at
  `/app/data/licenses` (`LICENSE_STATE_DIR`), so container recreation and image
  upgrades keep the same instance id;
* `iacgenie-workspace-init` chowns that volume to `appuser` (uid 999) before the
  backend starts, exactly as it does for the workspace/plugin caches;
* the issuer public key is bind-mounted **read-only inside** that directory at
  the path `LICENSE_PUBLIC_KEY` names. Place it on the host at
  `${IACGENIE_DATA_DIR}/licenses/license-public.pem`. A missing file degrades to
  "activations unsupported" (status reports `activations_supported: false`); it
  never fails the boot. (Compose creates whatever it bind-mounts, so if the PEM
  was absent at first `up` Docker leaves an empty DIRECTORY behind — delete that
  directory, drop the real PEM in its place and recreate the backend.)

Never point `LICENSE_STATE_DIR` at a tmpfs, an anonymous volume or the image
layer. Clock tampering on the host is a known limitation of local-only expiry
checks.

## Key custody

The license-signing key is **separate** from the offline-bundle signer key
produced by F9.1 (`keys/signer-public.pem`): different trust domain, different
rotation cadence, different custodian. Only the public half ever reaches a
customer installation.

Vendor-side flow (commands run from `platform/backend`):

```bash
python3 scripts/license_tool.py genkey --out-dir ./keys          # once; keep licensee-private.key secret
python3 scripts/license_tool.py sign \
    --private-key ./keys/licensee-private.key \
    --customer "Acme Corp" --edition enterprise \
    --instance-id <instance-id-from-binding-request> \
    --days 365 --features ai,gov --out acme.lic
python3 scripts/license_tool.py verify --public-key ./keys/licensee-public.key --license-file acme.lic
```

`--instance-id '*'` produces a wildcard grant that binds to whichever
installation activates it. The instance id is served by
`GET /api/license/binding-request` (admins only) and shown on the Licensing page.

## Turning enforcement on

1. Mount the issuer public key and confirm `GET /api/license/status` reports
   `activations_supported: true`.
2. Activate a tested grant (`POST /api/license/activate` or the Licensing page).
3. Only then set `LICENSE_READ_ONLY_UNTIL_ACTIVATED=true` and roll the backend.

While enforcement is off the platform merely reports state and warns; with it on,
`/api/license/*`, `/api/auth/*`, health and docs stay reachable so an admin can
always repair the situation.

## Third-party diagram tooling

The AI Infrastructure Diagram Gate ([`DIAGRAM-GATE.md`](DIAGRAM-GATE.md)) ships
the following external components:

| Component | License | Attribution |
|-----------|---------|-------------|
| **next-ai-draw-io** (fork) | Apache-2.0 | © DayuanJiang. Maintained fork at `github.com/manjufkanavi/next-ai-draw-io`, pinned via `DIAGRAMMER_REF` in `infra/docker-compose/docker-compose.base.yml`. Upstream LICENSE + NOTICE are kept in the fork and image build. |
| **draw.io editor** | Apache-2.0 | The mxGraph/draw.io editor bundled inside next-ai-draw-io. |
| **AWS Architecture Icons** | Free to use for architecture diagrams per [aws.amazon.com/architecture/icons](https://aws.amazon.com/architecture/icons); © Amazon. No endorsement implied; icons are **not** open source and must not be modified — fine as-is inside diagrams. Shipped via draw.io's official `aws4` shape library. Cost: $0. |
