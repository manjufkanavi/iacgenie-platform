# IaCGenie Helm chart (F9.3)

The **second distribution track**. The offline compose bundle (`scripts/bundle/`)
ships a tarball of images + compose files; this chart ships the *same images*
into Kubernetes. Nothing here forks the stack: image references are assembled
exactly like `infra/docker-compose/docker-compose.base.yml` does with its
`${*_IMAGE}` variables, so a registry mirror or a version bump moves both tracks
together.

```
charts/
├── README.md              this file
└── iacgenie/
    ├── Chart.yaml
    ├── values.yaml        defaults (compose parity, single-node shaped)
    ├── values-lite.yaml   1 replica everywhere + bundled dependencies
    ├── values-ha.yaml     replicas, anti-affinity, PDBs, external dependencies
    └── templates/         Deployment/Service/ConfigMap/Secret/PVC/Ingress
```

Components rendered: **backend** (API), **celery-worker**, **celery-beat**,
**frontend**, plus toggleable **postgres / redis / minio / openbao / keycloak**
dependency workloads. Templates stay thin and value-driven on purpose — chart
sprawl is the failure mode this card guards against.

## Prerequisites

- `helm` ≥ 3.9 (developed and verified against helm 4.x)
- a cluster with a default StorageClass (lite) or an RWX class (HA shared volumes)
- an ingress controller if you turn `ingress.enabled` on
- the images themselves: built locally, or mirrored into a registry you control

## Install

Trial on a single node (kind/k3s/small managed node):

```sh
helm install iacgenie ./charts/iacgenie \
  -f charts/iacgenie/values-lite.yaml \
  --set postgresql.password=$(openssl rand -hex 16) \
  --set redis.password=$(openssl rand -hex 16) \
  --set minio.rootUser=iacgenie --set minio.rootPassword=$(openssl rand -hex 20) \
  --set keycloak.adminPassword=$(openssl rand -hex 16) \
  --set keycloak.databasePassword=$(openssl rand -hex 16) \
  --set secrets.values.JWT_SECRET=$(openssl rand -hex 32)
```

Reach it:

```sh
kubectl port-forward svc/<release>-iacgenie-frontend 8080:80   # UI
kubectl port-forward svc/<release>-iacgenie-backend  8010:8010 # API
```

**The chart does not run migrations.** Once, before trusting the API
(migrations are forward-only — see `docs/RUNBOOK-upgrades.md`):

```sh
kubectl exec deploy/<release>-iacgenie-backend -- alembic upgrade head
```

## Image sourcing and the registry re-point

Every reference is `<registry>/<path>:<tag>`. `global.imageRegistry` re-points
the WHOLE stack in one value — including images that already carry a registry
host (`quay.io/keycloak/keycloak` becomes `<mirror>/keycloak/keycloak`):

```sh
helm upgrade --install iacgenie ./charts/iacgenie \
  -f charts/iacgenie/values-lite.yaml \
  --set global.imageRegistry=registry.internal.svc/iacgenie \
  --set-json 'global.imagePullSecrets=[{"name":"harbor-cred"}]'
```
(Quote the `--set-json` payload; bracket notation trips shell globbing.)

Per-image overrides remain available when only one image moved:

```sh
--set images.backend.repository=registry.internal.svc/iacgenie/backend
--set images.backend.tag=1.4.0
--set images.backend.pullPolicy=Always
```

### Tag single-source: the bundle `manifest.json`

**Do not hand-fork tags.** The authoritative tags belong to the release bundle:
`build-bundle.sh --helm` packages the chart into `helm/<chart>.tgz` **and**
writes `helm/image-tags.yaml`, a values fragment generated *from* that bundle's
`manifest.json`. The chart's own `values.yaml` tags are development defaults.

Inside a bundle built with `--helm`:

```sh
helm upgrade --install iacgenie helm/iacgenie-<version>.tgz \
  -f helm/image-tags.yaml \
  --set global.imageRegistry=registry.internal.svc/iacgenie
```

`manifest.json` grows a `helm` block (`chart`, `chart_version`, `image_tags`) so
the pairing is discoverable and checksum-covered like everything else in the
bundle. Air-gapped clusters still need the images *in* a registry: `./bundle.sh
load --registry registry.internal.svc/iacgenie` retags and pushes the archived
images, then the command above points Kubernetes at them.

## Lite vs HA

| | `values-lite.yaml` | `values-ha.yaml` |
|---|---|---|
| Audience | trial, demo, dev cluster | production |
| Replicas | 1 (every component) | backend 3, worker 2, frontend 2, beat 1 |
| Placement | none | pod anti-affinity (node/zone spread) |
| Budgets | none | PodDisruptionBudget per replicated component |
| postgres / redis / minio | bundled (single instance) | **external** — set `*.host` |
| openbao | bundled **dev mode** | external, initialised |
| keycloak | bundled (needs a DB you create) | external IdP |
| Shared volumes | RWO, 5 Gi | **RWX** (EFS/FSx/CephFS/Azure Files), 20 Gi |
| Ingress | off (frontend NodePort) | on, TLS + cert-manager annotations |
| Footprint | ~4 GB node capacity | ≥ 3 nodes, ≥ 2 CPU / 4 Gi per app replica |

Rules that hold in both presets:

- **celery-beat is a singleton.** Two beats double-publish every scheduled tick,
  so `celeryBeat.replicaCount` other than 1 fails the render. It also gets no
  PodDisruptionBudget — protecting a designed singleton only stalls drains.
- **Bundled dependencies are simplified, not production-grade**: no replication,
  no TLS, no backup. Graduate each one by flipping `enabled: false` and filling
  the host/address fields; the chart then wires the app to your endpoints.
- **Shared state must survive.** `workspaces`, `plugin-cache` and especially
  `licenses` hold the licence instance id — regenerating it orphans every issued
  grant. Claims carry `helm.sh/resource-policy: keep` so uninstalling the
  release does not delete the data.

Moving one dependency at a time (mixed shapes are fine):

```sh
--set postgresql.enabled=false --set postgresql.host=db.internal \
--set postgresql.password=... --set postgresql.sslMode=require
```

### Bundled dependency caveats

- **keycloak** needs a database it owns. Under the bundled postgres create the
  role/database first (the postgres image only creates `POSTGRES_DB`):
  ```sh
  kubectl exec deploy/<release>-iacgenie-postgresql -- \
    psql -U iacgenie -d iacgenie -c "CREATE ROLE keycloak LOGIN PASSWORD '<pw>';" \
    && kubectl exec deploy/<release>-iacgenie-postgresql -- \
       createdb -U iacgenie -O keycloak keycloak
  ```
- **openbao** in the lite preset runs `server -dev`: uninitialised, fixed root
  token, data lost with the pod. Wire a real instance
  (`openbao.enabled=false`, `openbao.addr=http://…:8200`) before storing keys.
- **postgres** runs as uid/gid 70 (`postgres:*-alpine`); adjust
  `postgresql.podSecurityContext` if you swap the image.

## Secrets story (v1)

Deliberately boring, and documented rather than invented:

1. **values** — `secrets.values.*` plus credentials derived from the dependency
   switches (`POSTGRES_PASSWORD`, `DATABASE_URL`, `REDIS_URL`,
   `MINIO_ACCESS_KEY`/`MINIO_SECRET_KEY`, Keycloak bootstrap passwords) are
   rendered into a chart-owned Secret. Convenient for trials; rotate by
   re-installing with new values.
2. **OpenBao exterior** — for anything real, populate a Secret out-of-band
   (`bao kv get`, External Secrets Operator, sealed-secrets, your CI) and hand
   it to the chart with `secrets.existingSecret=<name>`. The chart then only
   *references* it and never creates one.

There is **no in-pod vault agent** in this chart. The compose track injects
secrets through `inject-secrets.sh` at container start; the Kubernetes equivalent
is a synced Secret plus a rolling restart, which is cheaper to operate and
auditable. Never commit real values — `values*.yaml` placeholders say `CHANGE ME`
for a reason.

## Verifying changes

```sh
helm lint charts/iacgenie
helm lint charts/iacgenie -f charts/iacgenie/values-lite.yaml
helm lint charts/iacgenie -f charts/iacgenie/values-ha.yaml
helm template rel charts/iacgenie -f charts/iacgenie/values-lite.yaml > /tmp/lite.yaml
helm template rel charts/iacgenie -f charts/iacgenie/values-ha.yaml   > /tmp/ha.yaml
```

Guard rails that fail the render on sight: missing external host for a disabled
mandatory dependency, `celeryBeat.replicaCount != 1`, and state encryption
switched on while OpenBao is switched off.

## Not in scope (yet)

NetworkPolicies, service monitors/Prometheus rules, a migration Job/Hook, CSI
secrets, and per-dependency subcharts (Bitnami-style). Each is a candidate once
a real deployment asks for it — adding them speculatively is how charts rot.
