# cm-chef — bring-your-own Chef licence

**Status: F1.1 ships the tooling only.** The `iacgenie-runner-cm-chef` image
contains the freely-redistributable OSS gems (`chef-bin` → `knife`, `chef-apply`,
`berks`, and `inspec`) and **no licence material whatsoever**. Nothing in the
image, the build script or the bundle grants the right to run licensed Chef
Progress functionality.

## Why

Chef Progress components (Chef InSpec reporting integrations, Chef Automate /
Compliance connectors, Habitat-related entitlements, paid cookbooks/modules) are
licensed **per customer**. Baking a key into a shared, air-gap-shipped image
would (a) violate the Chef EULA, (b) leak the credential to everyone who can
`docker save` the bundle, and (c) make rotation impossible without rebuilding
and re-mirroring every image.

So: the image is licence-free, and the customer supplies the credential at run
time.

## Contract honoured by the image

| Item | Value |
| --- | --- |
| Mount point | `/etc/chef/license.json` |
| Directory | `/etc/chef` (exists, owned by `runner` uid 1001, mode `0755`) |
| Path override | `CHEF_LICENSE_PATH` (defaults to `/etc/chef/license.json`) |
| Shipped content | none — the mount point is empty |

Inspect it yourself:

```bash
docker run --rm iacgenie-runner-cm-chef:1.0.0 ls -la /etc/chef   # empty
docker image inspect iacgenie-runner-cm-chef:1.0.0 \
  --format '{{index .Config.Labels "io.iacgenie.license.mount-point"}}'
```

## Supplying the licence

### Docker Compose (bind mount, read-only)

```yaml
services:
  cm-chef-run:
    image: iacgenie-runner-cm-chef:1.0.0
    user: "1001:1001"
    volumes:
      - ./chef-licences/acme:/etc/chef:ro     # customer-supplied, git-ignored
    environment:
      CHEF_LICENSE_PATH: /etc/chef/license.json
```

Keep the file outside the repo (or encrypted at rest) and `chmod 400` it.

### Kubernetes

```yaml
volumes:
  - name: chef-license
    secret:
      secretName: chef-license          # created out-of-band by the operator
      defaultMode: 0400
volumeMounts:
  - name: chef-license
    mountPath: /etc/chef
    readOnly: true
```

### Plain `docker run`

```bash
docker run --rm -u 1001:1001 \
  -v "$PWD/chef-licences/acme:/etc/chef:ro" \
  -e CHEF_LICENSE_PATH=/etc/chef/license.json \
  iacgenie-runner-cm-chef:1.0.0 knife --version
```

## Operational rules

1. **Never** `COPY`, `ADD`, bake, or `docker commit` a licence into an image.
2. **Never** put a licence in `versions.env`, the compose files, `.env.example`,
   or an offline bundle's `env.example`.
3. Rotate by replacing the mounted file — no image rebuild, no re-bundle.
4. Air-gap sites: the licence travels through the customer's own secret channel,
   independently of `scripts/bundle/build-bundle.sh` output.
5. If a stage genuinely cannot run without a licence, it must fail with an
   actionable message naming `CHEF_LICENSE_PATH` rather than silently degrading.

## Related

- `infra/runner-images/README.md` — build / air-gap / refresh procedures.
- `infra/runner-images/versions.env` — gem pins (`CHEF_BIN_VERSION`, `INSPEC_VERSION`).
