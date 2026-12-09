# cm-chef — bring-your-own Chef licence

**Status: F1.1 ships the tooling only; F-fix t_7b5f8634 corrected its claims.**
The `iacgenie-runner-cm-chef` image contains the freely-redistributable OSS gem
**libraries** (`chef`, `inspec`) plus the `chef-bin` satellite binstubs
(`chef-client`, `chef-apply`, `chef-solo`, `ohai`, `cookstyle`, …) and **no
licence material whatsoever**. It does **NOT** contain the `knife` or `inspec`
CLI executables — upstream no longer ships them in these gem versions (see
«The CLI gap» below). Nothing in the image, the build script or the bundle
grants the right to run licensed Chef Progress functionality.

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
| Bundled CLIs | none — `knife`/`inspec` absent by design (`io.iacgenie.cli.knife.bundled=false`, `io.iacgenie.cli.inspec.bundled=false`) |

Inspect it yourself:

```bash
docker run --rm iacgenie-runner-cm-chef:1.0.0 ls -la /etc/chef   # empty
docker image inspect iacgenie-runner-cm-chef:1.0.0 \
  --format '{{index .Config.Labels "io.iacgenie.license.mount-point"}}'
```

## The CLI gap (upstream packaging change — card t_7b5f8634, Dec 2026)

The F1.1 smoke originally asserted `knife --version` and `inspec --version`
inside this image. Those executables **cannot exist** with the current pins:

* **Knife** was removed from the chef repo in the 19.x line (chef/chef#15847,
  "Removing Knife from Chef"); the `chef`/`chef-bin` gems no longer declare it.
  The official channel for knife is now **Chef Workstation 26** (native
  package / HAB-based install), and every official download channel
  (mixlib-install, the download API, `knife bootstrap`, the web portal)
  **requires a Chef licence key at download time**.
* **InSpec 7.x** gems likewise ship no executable (gemspec declares no
  `executables`); the maintained CLI path is commercial Chef Compliance /
  Workstation-26-era tooling.
* Progress runtime licensing (announced Feb 2026): CLIs installed from
  rubygems.org (`gem install chef-bin`) require a **licence key at runtime**
  (`CHEF_LICENSE_KEY` env / `--license-key` / interactive prompt). `--version`
  works key-free; actual convergence/downloads hit the wall.

Options considered on the card:

| Option | Verdict |
| --- | --- |
| 1. Vendor official CLIs (Workstation 26 / HAB / native pkgs) into the image | **Rejected** — licence key required at download/build time; violates the BYO + air-gap stance |
| 2. Downgrade pins to chef 18.x / inspec 6.x (still bundle the CLIs) | **Rejected for now** — ages the toolchain onto an unsupported line and fights the licensing narrative; revisit only as an explicit product decision |
| 3. Library-only contract: assert gem libraries + disclose the gap | **Adopted** — honest, keeps pins, keeps the image licence-free |

What the image DOES guarantee (and the smoke asserts):

* `chef` and `inspec` gem **libraries** present at the pinned versions
  (`gem list --local '^chef$'`, `'^inspec$'`) and loadable via ruby
  (`require "chef/version"` / `require "inspec"`).
* The `chef-bin` satellite binstubs (`chef-client` et al.) answer `--version`
  **without** a licence key.
* `knife`/`inspec` are **positively absent** (`io.iacgenie.cli.*.bundled=false`).
* The build provenance (`/opt/iacgenie/build-info.txt`) carries an explicit
  `LIBRARY-ONLY` disclosure line.

Want knife/inspec at run time? Bring your own, licensed: mount a
customer-approved Workstation-26 artefact or mirror into the container (same
secret-channel rules as the licence itself — never bake it), or set
`CHEF_LICENSE_KEY` for the rubygems-installed binstubs when the workload
converges.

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
  iacgenie-runner-cm-chef:1.0.0 chef-client --version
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
