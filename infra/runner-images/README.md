# IaCGenie runner images (F1.1)

Standalone, version-labelled, air-gap-packagable **configuration-management
runner images**, plus the build/smoke tooling that produces them.

Delivered by kanban task `t_e26a1a8b` (evo-ref: `platform/docs/EVOLUTION-PLAN.md`
§F1 item 3). **Scope boundary:** F1.1 ships the images and their tooling. It does
**not** wire them into the running stack — the `cm.py` router and Celery tasks
that actually select and exec these images land in **F1.2**.

```
infra/runner-images/
├── README.md                  ← you are here
├── versions.env               ← SINGLE SOURCE OF TRUTH for every pin
├── checksums.sha256           ← SHA256 of every downloaded archive (amd64+arm64)
├── images.compose.yml         ← compose-shaped manifest for build-bundle.sh
├── base/Dockerfile            ← common base (tofu/git/ssh/awscli/openbao/conftest/trivy/checkov)
├── cm-ansible/{Dockerfile,requirements.yml}
├── cm-chef/{Dockerfile,LICENSE-README.md}
└── cm-puppet/{Dockerfile,Puppetfile.template}
scripts/build-runner-images.sh ← build + --refresh-checksums + --smoke
```

## The lineage

| Image | Tag | Adds on top of the base | Role label |
| --- | --- | --- | --- |
| `iacgenie-runner-base` | `:1.0.0` | opentofu, git, openssh-client, awscli v2, openbao-cli, conftest, trivy, **checkov** (G2 policy cross-check — private CPython 3.12 venv, F7.4-followup) | `io.iacgenie.runner.role=common-base` |
| `iacgenie-runner-cm-ansible` | `:1.0.0` | ansible-core + **ansible-lint** (G1 syntax gate, F7.4-followup) + pinned galaxy collections | `role=cm-ansible` |
| `iacgenie-runner-cm-chef` | `:1.0.0` | chef/inspec gem **libraries** + chef-bin binstubs — **no knife/inspec CLI** (upstream gap, t_7b5f8634; **BYO licence**) | `role=cm-chef` |
| `iacgenie-runner-cm-puppet` | `:1.0.0` | bolt + puppet-agent + Puppetfile template | `role=cm-puppet` |
| `iacgenie-runner-scan` | `:1.0.0` | discovery/import runner — vendored aws-samples/aws2tf (pinned tag, MIT) + CPython 3.12 venv (boto3/requests/tqdm pinned) + disclosing terraform→tofu shim + `iacgenie-scan` / `iacgenie-scan-converge` / `iacgenie-scan-selftest` wrappers | `role=scan` (lineage `F6.2`) |

Guarantees encoded in the Dockerfiles:

* **Pinned tags only** — every image is tagged `:<RUNNER_VERSION>`; `:latest` is
  never produced (repo-wide tagging rule, cf. `floci/floci:2.6.0`).
* **Versions in labels** — `org.opencontainers.image.version` plus
  `io.iacgenie.tool.<name>.version=…` per tool (and
  `io.iacgenie.collection.<ns>.<name>.version=…` for galaxy collections).
* **Dumb exec targets** — `CMD ["sleep", "infinity"]`. No daemon, no HTTP
  server. F1.2 drives them with `docker exec` / k8s Job command overrides.
* **Non-root** — uid/gid `1001` (`runner`), writable `/workspace`.
* **Checksummed inputs** — every downloaded archive is SHA256-verified before
  unpacking; a pin without a recorded checksum **fails the build**. Pip-hosted
  tools follow the same doctrine one level down: the **top-level wheel**
  (`ansible_lint-*.whl`, `checkov-*.whl`) is SHA256-gated in
  `checksums.sha256`; transitive deps resolve from PyPI at build time and are
  frozen into the image for audit (`/opt/iacgenie/build-info.txt` pip-freeze
  section, `/opt/iacgenie/checkov-pip-freeze.txt`).

## Building

Requires docker (daemon running), `curl`, and `sha256sum`/`shasum`.

```bash
make build-runners                                  # == scripts/build-runner-images.sh
make runner-smoke                                   # == … --smoke (after a build)
bash scripts/build-runner-images.sh --help
```

Flags:

| Flag | Effect |
| --- | --- |
| *(none)* | build all four images, print tags + label summary |
| `--smoke` | after building, assert tool versions / labels / uid / inheritance |
| `--skip-builds --smoke` | assert against images that already exist (what CI does) |
| `--refresh-checksums` | re-download the pinned archives, rewrite `checksums.sha256` |
| `--platform linux/amd64` | cross-target build (default: daemon-native) |
| `--no-cache` | force a cold build |
| `--only cm-chef` | subset of images (repeatable) |

Images are built with the build context `infra/runner-images/` (the Dockerfiles
live one level down but need `checksums.sha256`, which sits beside them).

### Trying an image by hand

```bash
docker run --rm -it iacgenie-runner-base:1.0.0 tofu version
docker run --rm -it iacgenie-runner-cm-ansible:1.0.0 ansible-galaxy collection list
docker run --rm -it iacgenie-runner-cm-puppet:1.0.0 /opt/puppetlabs/bin/puppet --version
docker run --rm -it iacgenie-runner-cm-chef:1.0.0 chef-client --version   # libs-only image: no knife/inspec CLI (see cm-chef/LICENSE-README.md)
docker image inspect iacgenie-runner-cm-chef:1.0.0 \
  --format '{{index .Config.Labels "io.iacgenie.tool.inspec.version"}}'
```

## Changing a version (the only supported way to bump a pin)

1. Edit `infra/runner-images/versions.env` — it is the sole place pins live.
2. Refresh the checksum set (downloads both amd64 and arm64 artefacts):
   ```bash
   scripts/build-runner-images.sh --refresh-checksums
   ```
3. **Review** `git diff infra/runner-images/checksums.sha256` — an unexpected
   digest change means you grabbed the wrong artefact.
4. Rebuild and prove it: `make build-runners && make runner-smoke`.
5. Commit `versions.env` + `checksums.sha256` together. CI rejects a mismatch
   between the two (`.github/workflows/runner-images.yml` asserts an entry
   exists for every pinned artefact before building).

`cm-ansible/requirements.yml` repeats the galaxy pins (galaxy cannot read shell
environment), so the build script **diffs it against `versions.env`** and fails
on drift rather than letting two truths disagree.

### Verifying pins (what "verified" meant at implementation time)

Every pin in `versions.env` was checked to actually exist before committing:

| Pin | Source consulted | Result |
| --- | --- | --- |
| `TOFU_VERSION=1.12.5` | GitHub release assets | kept identical to `platform/backend/Dockerfile` and the nightly-compat workflow on purpose |
| `AWSCLI_VERSION=2.43.5` | `awscli.amazonaws.com/awscli-exe-linux-<arch>-<ver>.zip` | newest v2 line at implementation time; both arch URLs resolve |
| `OPENBAO_VERSION=2.6.0` | GitHub release assets | matched to the `OPENBAO_IMAGE` server pin in `docker-compose.base.yml` |
| `CONFTEST_VERSION=0.71.1` | GitHub release assets | newest release |
| `TRIVY_VERSION=0.77.0` | GitHub release assets | newest release |
| `CHECKOV_VERSION=3.4.14` | PyPI JSON | `requires_python>=3.10`; runs on the base's private CPython 3.12.16 (python-build-standalone `20261201` — same release the scan layer vendors, tarball checksum shared by filename); top-level wheel SHA256-gated |
| `ANSIBLE_CORE_VERSION=2.19.15` | PyPI `requires_python` | ceiling forced by the bookworm base (python 3.11): 2.20+ needs ≥3.12, 2.22+ needs ≥3.13 |
| `ANSIBLE_LINT_VERSION=26.11.1` | PyPI JSON | `requires_python>=3.10` (bookworm 3.11 OK) and `ansible-core>=2.16.19,!=2.17.*` (2.19.15 OK); joins the `/opt/ansible` venv; top-level wheel SHA256-gated |
| collections | ansible-galaxy content index + each `meta/runtime.yml` | `requires_ansible` floors all satisfied by 2.19.15 |
| `CHEF_BIN_VERSION`, `INSPEC_VERSION` | RubyGems API | `required_ruby_version` ≤ bookworm's ruby 3.1 |
| `BOLT_VERSION` | RubyGems API | ruby ≥ 2.5 |
| `PUPPET_AGENT_VERSION=8.10.0-1bookworm` | `apt.puppet.com/dists/bookworm/puppet8/binary-<arch>/Packages` | newest published for **both** amd64 and arm64 |

Vendor arch spellings differ and are mapped explicitly in both the Dockerfile
and the build script: opentofu/openbao `amd64|arm64`, awscli `x86_64|aarch64`,
conftest `x86_64|arm64`, trivy `64bit|ARM64`.

## Air-gap packaging and registry mirroring

Packaging reuses the existing bundle tooling **unchanged** — it scrapes `image:`
lines from any `--compose` file, which is exactly what `images.compose.yml`
exists for:

```bash
./scripts/bundle/build-bundle.sh \
  --compose infra/runner-images/images.compose.yml \
  --only '^iacgenie-runner-' --generate-test-key --outdir dist/runners
```

(`--generate-test-key` is demo-only; production bundles sign with `--key`.)
Fold the runner refs into a full-stack bundle by passing both `--compose` files.

**Builder-arch caveat** (inherited from `build-bundle.sh`, unchanged): `docker save`
captures whatever architecture the *builder* has. For an opposite-arch bundle,
build (or `docker pull --platform`) that arch first, e.g.
`scripts/build-runner-images.sh --platform linux/amd64`.

Registry mirroring (offline sites generally prefer an internal registry):

```bash
skopeo copy docker-daemon:iacgenie-runner-base:1.0.0 oci-archive:runner-base.oci
skopeo copy oci-archive:runner-base.oci docker://internal.registry/iacgenie/runner-base:1.0.0
```

**Direction matters:** the internet-facing steps (GitHub/AWS/OpenBao downloads,
PyPI/RubyGems, ansible-galaxy, `apt.puppet.com`) all happen at **build** time.
Offline sites consume finished images via `docker load` / registry push, which is
the air-gap-safe direction.

## Chef licensing (bring your own)

Nothing licence-bearing is baked in. `/etc/chef` ships empty,
`CHEF_LICENSE_PATH` defaults to `/etc/chef/license.json`, and the customer mounts
their own credential at run time. Full procedure, compose/Kubernetes snippets and house rules:
[`cm-chef/LICENSE-README.md`](cm-chef/LICENSE-README.md).

Related hard truth (card t_7b5f8634): the image is **library-only** for
chef/inspec — upstream 19.x/7.x gems ship no `knife`/`inspec` executables and
the official CLI channel needs a licence key at download time. The smoke
contract asserts library presence + the disclosed gap instead of binaries;
full rationale and options matrix in [`cm-chef/LICENSE-README.md`](cm-chef/LICENSE-README.md)
§ "The CLI gap".

## Relation to the legacy tofu sidecar

The compose service `iacgenie-tofu-runner`
(`infra/docker-compose/docker-compose.base.yml`) is **deliberately untouched** by
F1.1: it imports backend Python code (`services/tofu_runner_sidecar.py`) and
therefore still runs the **backend image**. Migrating it onto
`iacgenie-runner-base` is a separate future task — it would require moving the
sidecar out of the backend tree or shipping backend code into the base, neither
of which belongs in an image-lineage task. `docker-compose.base.yml` gained **no**
services here; `images.compose.yml` is inert (profile-guarded) and starts nothing.

## Known limitations

* **puppet-agent needs `apt.puppet.com` at build time.** Fully-offline *builds*
  would require vending the `.deb` alongside the repo — deferred; mirroring the
  finished image is sufficient for offline *deployment*.
* **Gem-heavy layers are slow.** `chef-bin` + `inspec` compile native extensions
  in a builder stage (minutes on first build, no compiler in the runtime image).
* **Per-architecture tags, not manifest lists.** Build once per arch
  (`--platform`) and push/ship that artefact; multi-arch manifest assembly is out
  of scope for F1.1. `checksums.sha256` nevertheless covers **both** amd64 and
  arm64 so either host can build.
* **Labels for apt-managed tools** carry the distro channel
  (`io.iacgenie.tool.git.version=apt:bookworm-slim`); the exact dpkg versions are
  recorded inside the image at `/opt/iacgenie/build-info.txt` and
  `/opt/iacgenie/tool-versions.txt`.
* **cm-chef is library-only for chef/inspec.** Upstream chef 19.x removed
  Knife (chef/chef#15847) and inspec 7.x ships no executable; the official
  CLI channel requires a licence key at download time (incompatible with the
  BYO/air-gap stance). The smoke contract therefore asserts gem-library
  presence, ruby-loadability and the POSITIVE absence of the CLIs
  (card t_7b5f8634) — supply knife/inspec at run time, licensed.

## Troubleshooting

| Symptom | Cause / fix |
| --- | --- |
| `no SHA256 recorded for '<artefact>' in checksums.sha256` | a pin was bumped without refreshing → `--refresh-checksums` |
| `pin drift: requirements.yml has X Y but versions.env says Z` | update both, or revert one — they must agree |
| smoke `FAIL label io.iacgenie.tool.…` | stale image from before a bump → rebuild (`--no-cache` if suspicious) |
| `docker build` fails resolving `apt.puppet.com` | corporate proxy/offline builder — see limitations above |
| `knife`/`inspec` commands missing in `cm-chef` | **expected** — upstream ships no CLI in chef 19.x / inspec 7.x; see `cm-chef/LICENSE-README.md` § "The CLI gap". If `chef-client` is ALSO missing, the gem builder stage failed — rerun with `--no-cache` and read the gem output |

## The scan image (F6.2)

`iacgenie-runner-scan` is the **brownfield discovery/import** runner of the
lineage (`EVOLUTION-PLAN.md` §F6, step 3): it turns a live AWS account into
reviewable Terraform/OpenTofu configuration instead of assuming greenfield.
Like every image here it is a **dumb exec target** — `CMD ["sleep","infinity"]`,
non-root uid 1001, writable `/workspace` — driven by `docker exec` today and by
k8s Job command overrides tomorrow; **F6.3** wires the actual sessions,
credentials injection and review flow. Nothing in this task talks to the
running stack.

### Why aws2tf (selection decision)

* **Chosen: [`aws-samples/aws2tf`](https://github.com/aws-samples/aws2tf)** —
  official aws-samples project, actively released, and it does the three things a
  brownfield importer must: writes native `import` blocks alongside the
  generated HCL, **de-references** hardcoded ids/accounts/regions, and runs its
  own plan-convergence stages until the plan stops changing. MIT licensed.
* **Noted for later: CloudtoRepo** — MIT, but young and effectively
  single-maintainer. Worth revisiting if F6.3 wants its per-service
  scaffolding/output layout.
* **Avoided: terraformer** — unmaintained; banned outright by the plan.
* **Avoided: Former2** — browser/desktop centric; not usable as a headless
  runner.

### Supply chain

Upstream publishes **source-only** releases (no wheels/assets), so the image
fetches the pinned tag tarball at build time and verifies it against
`checksums.sha256` — **fail-closed**: a pin with no recorded digest aborts the
build. Interpreter and dependencies come from the same doctrine:

| Component | Pin | Notes |
| --- | --- | --- |
| aws2tf | `AWS2TF_VERSION` (v6.53.2) | tag tarball, SHA256-gated |
| CPython | `PYTHON_SCAN_VERSION` 3.12.16 via python-build-standalone `20261201` | bookworm has no 3.12 and aws2tf documents 3.12+, so the documented floor is honoured without compiling anything |
| boto3 / requests / tqdm | `1.44.21` / `2.34.2` / `4.70.1` | isolated venv at `/opt/iacgenie/scan-venv`; upstream floors (≥1.42.16 / ≥2.33.1 / ≥4.66.0) satisfied |

The exact resolution is recorded in the image at
`/opt/iacgenie/scan-pip-freeze.txt` and echoed into
`/opt/iacgenie/build-info.txt`.

### The `terraform` shim (disclosure)

**Why:** aws2tf shells out to the literal binary name `terraform`
(`shutil.which("terraform")`) and gates on `terraform version`, parsing the
banner by splitting on `"rm v"`. This lineage runs **OpenTofu**.
**What it does:** `/usr/local/bin/terraform` forwards *everything* untouched to
`tofu`, and special-cases only `version` / `-version`, printing the emulated
banner line aws2tf parses plus a truthful disclosure line naming OpenTofu as
the backing runtime. **No HashiCorp code is distributed** with this image —
the shim is ours, and the disclosed banner exists purely so upstream's version
gate accepts the OpenTofu version number that *is* the engine that will run.

### Usage

```bash
docker exec -e AWS_ACCESS_KEY_ID=... iacgenie-runner-scan:1.0.0 \
  iacgenie-scan -t vpc -r eu-west-1
# then, inside the generated workspace:
iacgenie-scan-converge -w generated/tf-123456789012-eu-west-1 -n 5
```

Credentials and region arrive through the standard AWS mechanisms
(`AWS_PROFILE`, keys, `AWS_REGION`/`AWS_DEFAULT_REGION`) or aws2tf flags; the
wrappers never handle secrets themselves.

**Exit-code contract** (consumed by the F6.3 backend): `0` converged (empty
plan) · `2` residual diff after the iteration budget · `1` error.

**SAFETY:** `iacgenie-scan-converge` runs `init`, `validate`, `plan` and `show`
**only** — it never applies, imports, destroys or writes state. Mutation
decisions belong to the platform review flow, never to the runner.

### Offline self-test

```bash
docker run --rm iacgenie-runner-scan:1.0.0 iacgenie-scan-selftest
```

Proves the layer works with **no credentials and no network**: shim banner +
parse rule, venv stdlib/deps, `iacgenie-scan -h` boot, and two converge-loop
scenarios driven by a stubbed engine (residuals shrinking ⇒ exit 0; permanent
residual ⇒ exit 2). It is also wired into `scripts/build-runner-images.sh
--smoke`, so CI exercises it on every PR touching `infra/runner-images/**`.

### Attribution

aws2tf is MIT-licensed, © Amazon.com. Its `LICENSE` and `DISCLAIMER.md` ship
inside the image at `/opt/iacgenie/aws2tf/` (asserted by the smoke suite), and
the licence/upstream are recorded in the image labels
(`io.iacgenie.tool.aws2tf.license`, `…aws2tf.upstream`).

### Known limitations

* Runtime provider downloads need registry access (or a provider mirror) —
  bundling providers is F6.3 / air-gap-bundle territory, not F6.2.
* aws2tf state handling is **local-file only**; remote state backends are out.
* IAM is the roughest domain to reverse-engineer — upstream admits it; expect
  review attention there.
* First-run scans of large accounts are slow; narrow with `-t` type selectors or
  `-f` fast mode.

### Refreshing pins

Unchanged from the rest of the lineage: bump the pins in
`infra/runner-images/versions.env`, then

```bash
scripts/build-runner-images.sh --refresh-checksums   # reviews the diff
make build-runners && make runner-smoke              # rebuild + prove
```

Commit `versions.env` and `checksums.sha256` together — CI enforces that every
pinned artefact (including the aws2tf tarball and the CPython archive) has a
valid SHA256 entry before it builds anything.
