# Release Gate — proving the shipped artifact on an isolated runner (EVOLUTION-PLAN F9.10)

Phase 4 ends with a promise: **the artifact that is tested is the artifact that
ships.** Everything before this card is merged — the bundle builder (F9.1), the
one-script installer (F9.2), instance-bound licensing (F9.4), the open-core
split (F9.5) — and none of it is worth much until CI walks a freshly built
bundle through the operator's own path and refuses to sign off when anything
smells wrong.

That walk happens in [`.github/workflows/release-gate.yml`](../../.github/workflows/release-gate.yml):

```
build-bundle.sh ──► bundle.sh verify ──► load ──► up ──► smoke ──► fingerprints
                    └────────────── containment window (egress down) ─────────┘
                                    ‖
                    negative job: tamper the payload ⇒ verify MUST fail
```

Related: [`scripts/bundle/README.md`](../../scripts/bundle/README.md) (building
bundles), [`platform/docs/AIRGAP.md`](AIRGAP.md) (disconnected installs),
[`platform/docs/LICENSING.md`](LICENSING.md) (grants),
[`docs/RUNBOOK-upgrades.md`](../../docs/RUNBOOK-upgrades.md) (upgrades),
`platform/docs/EVOLUTION-PLAN.md` §F9 (rationale).

---

## 1. When it runs, and what it is allowed to sign

| Trigger | Signing key | Image scope | Self-test | Meaning |
|---|---|---|---|---|
| `release: published` | **release** ed25519 (`secrets.IACGENIE_BUNDLE_SIGNING_KEY`) | full | – | the release build itself |
| `push: tags v*` | **release** ed25519 | full | – | same, keyed off the tag |
| `workflow_dispatch` | throwaway test key | `full` \| `core` (choice) | opt-in checkbox | rehearse the gate, never mint a release |
| weekly schedule (Mon 05:40 UTC) | throwaway test key | full | always (`SELFTEST_FAST=1`) | soak: does the path still work? |

The asymmetry is deliberate. A tag/release **refuses to build** when the release
key secret is missing rather than quietly falling back to `--generate-test-key`;
a bundle signed with a throwaway key must never be mistaken for a signed
release. Conversely dispatch and the soak always use the obviously-labelled test
keypair, so no amount of workflow tinkering produces a "real-looking" signature.

`image_scope: core` drops `gitea`, `floci` and `pgbouncer` from the payload and
boots only the services the smoke probe needs. It exists so the gate fits a
smaller runner; **a core run is not a full release proof** and the summary says
so every time.

---

## 2. What each job proves

| Job | Assertion |
|---|---|
| `build-bundle` | the builder still produces one signed tarball + sidecar, and the fingerprint pack (SHA256SUMS, `.sig`, `manifest.json`, public key) is extractable straight from the tarball |
| `tamper-negative-test` | `bundle.sh verify` **rejects** a flipped byte inside an image tar, a forged `SHA256SUMS.sig`, and a substituted signer public key — and accepts the bundle again after each revert |
| `isolated-release-gate` | `verify` → `load` → `up` → `smoke` completes with measurable egress failure, and zero new images appear between load and smoke |
| `publish-fingerprints` | one place states the verdicts, the fingerprints and the image digests |

The negative job is **red by design**: every mutation is expected to be refused.
A mutation that is *accepted* fails the job — that is the moment an integrity
guard has silently evaporated. Each mutation is reverted and `verify` is re-run,
so a rejection can only ever come from the tamper and never from a broken
harness.

---

## 3. Threat model — read this before believing the word "isolated"

### 3.1 What the gate defends against

* **Accidental network dependence.** The classic air-gap failure: an image that
  is not in the bundle, a service that pulls at boot, a price sync that phones
  home, a font/telemetry/update check that stalls a customer install for thirty
  seconds and then fails obscurely. CI reproduces the disconnected host and
  turns that class of bug into a red X on the release.
* **Payload substitution.** Somebody swaps a byte in an image tar, forges the
  signature file, or drops in their own public key. `bundle.sh verify` must say
  no — proven by the negative job, not assumed.
* **Silent regression of the operator path.** `bundle.sh` verbs, the installer's
  preflight, the compose topology and the signing dance all change over time;
  the gate re-walks them weekly whether anybody asked or not.

### 3.2 What it does **not** defend against

Being explicit is the point:

* **A hostile runner.** GitHub-hosted runners are shared, multi-tenant VMs. The
  host owns the kernel; anything executing as root inside the guest can lift a
  firewall rule, sniff the disk, or lie about results. Containment here raises
  the cost of a careless mistake — it is not a boundary against a determined
  adversary with code execution on the same machine.
* **The runner's own channel - partly, and knowingly.** The Actions runner talks
  to GitHub over the same NIC. The window admits flows that were *already
  established* when it opened (an `ESTABLISHED,RELATED` acceptance on the host
  `INPUT`/`OUTPUT` chains only), so the job can still stream logs and hand back
  a verdict instead of dying half-way up the ladder with the runner unplugged.
  No **new** destination is admitted - every probe opens a fresh connection - and
  `FORWARD` gets no such rule, so containers inherit nothing from it. Deleting
  those two rules is the one-line tightening available if a stricter rehearsal is
  wanted; what must never happen is an exemption naming a host, a registry or a
  port.
* **Attacks that need the target, not the network.** Privilege escalation,
  side channels, hardware-specific exploits: out of scope for a compose smoke.
* **Everything the smoke does not look at.** Two HTTP probes
  (`/api/health`, frontend `/`) plus `docker compose ps`. Deeper behavioural
  coverage belongs to the backend suites and the isolation gate
  (`.github/workflows/isolation-gate.yml`), not to a release rehearsal.

### 3.3 Defence in depth — five layers, each imperfect on its own

| # | Layer | Mechanism | Why it is not enough alone |
|---|---|---|---|
| L1 | host firewall | `iptables`/`ip6tables` `INPUT`+`FORWARD`+`OUTPUT` policy `DROP`; loopback and private space (RFC1918 / IPv6 ULA) only, plus already-established flows on the host chains | kernel is trusted; root can undo it |
| L2 | measurement | live probes (IPv4/IPv6 TCP from the host, then a socket connect from inside a running container) **must fail**, else the job dies immediately | measures at instants, not continuously |
| L3 | compose | `ci/docker-compose.zz-release-gate-isolation.yml`: `pull_policy: missing` on every service, `internal: true` on the tofu runner plane | only constrains compose, not arbitrary processes |
| L4 | pre-load | `bundle.sh load` imports every image before `up`; `bundle.sh up` passes `docker compose --pull never` | assumes the bundle really carries every image — which is what L5 checks |
| L5 | accounting | image inventory snapshotted after load, compared after smoke: a new image id means something pulled ⇒ fail | detects, does not prevent |

Two measured facts shaped L1 and L3; both were verified, not guessed:

1. **Container egress travels through `FORWARD`, not `OUTPUT`.** Blocking only
   the host's outbound chain leaves every container perfectly
   internet-connected. The gate denies all three chains and re-allows loopback
   plus private space - and the *whole* private range, not the bridge subnets the
   daemon knows at block time, because compose creates its networks during `up`,
   i.e. after the ruleset is written. Freezing today's `docker network ls` output
   would black-hole the container mesh the smoke test needs; none of the allowed
   space routes to the internet, so the assertion under test is untouched.
2. **`internal: true` suppresses port publishing entirely.** A container whose
   every attachment is internal gets **no** `-p` mapping at all:

   ```console
   $ docker network create --internal n
   $ docker run -d -p 127.0.0.1:18080:8080 --network n <img>   # docker port ⇒ EMPTY
   $ docker network connect <normal-net> <ctr>                 # mapping returns
   ```

   Flipping `iacgenie-frontend`/`iacgenie-backend` would therefore delete the
   `127.0.0.1:3002/3003` mappings that `bundle.sh smoke` probes — it would break
   the gate, not tighten it. Those two networks stay routable and are contained
   by L1/L2 instead; only `iacgenie-runner-net` (no published ports, and
   `iacgenie-backend` keeps its mapping through its other attachment) is flipped.

Residual risk that remains after all five: the runner's kernel is trusted, the
window is finite, and a malicious image could attack the VM rather than the
network.

### 3.4 Fallback: a genuinely restricted runner

When a genuine air-gap rehearsal is required, move the job to a self-hosted
runner on a VLAN with **no default route** and no DNS, and let the network do
what a firewall rule only approximates. Swap `runs-on` and nothing else changes; the
probes still assert that egress is dead, so a mis-labelled runner fails loudly
instead of quietly passing. (Label precedent for self-hosted capacity:
`infra/runner-images/` + `runner-images.yml`.)

---

## 4. Reproducing the gate locally

```sh
# 1. builder plumbing, minus the slow image-load round trip
SELFTEST_FAST=1 bash scripts/bundle/selftest.sh

# 2. a real (test-key) bundle
scripts/bundle/build-bundle.sh --generate-test-key --skip-sbom --outdir dist

# 3. the operator path on your own machine
tar -xzf dist/iacgenie-bundle-*.tar.gz -C /tmp/bundle && cd /tmp/bundle
./bundle.sh verify
./bundle.sh load

# 4. the negative test by hand: verify must turn red
dd if=/dev/urandom of=images/<smallest>.tar.gz bs=1 seek=1000 conv=notrunc count=64
./bundle.sh verify        # => VERIFY FAILED, exit 1
```

Steps 1–4 are the parts a laptop can prove. The containment window itself needs
a Linux host with `iptables` (or the CI runner); on macOS the equivalent is a
pf anchor, but the CI job remains the authority.

---

## 5. Results, fingerprints, retention

* **Job summary** — verdict table, tarball/SHA256SUMS/`.sig` hashes, signer
  fingerprint, per-image digests.
* **Artifacts** — `bundle-dist` (tarball + `.sha256`, 14 days), `fingerprints`
  and `release-fingerprints` (90 days), `release-gate-evidence` (30 days:
  verify/load/up/smoke logs, compose `ps`, container log tails, disk usage,
  iptables snapshots).
* **Out of band** — the tarball SHA256 **and** the signer fingerprint belong in
  the release announcement; a download is only trustworthy when both arrive
  through channels an attacker cannot control simultaneously
  (`QUICKSTART.md`, `scripts/bundle/README.md` §Signing policy).

---

## 6. Maintenance rules

* **Grow the overlay with the stack.** `ci/docker-compose.zz-release-gate-isolation.yml`
  enumerates services explicitly. The gate compares it against
  `docker-compose.base.yml` at run time and warns about anything uncovered —
  extend the fragment in the same change that adds a service.
* **Exempt no destination from the firewall.** Not the Actions service, not a
  registry, not "just for debugging". The only tolerance is stateful: flows that
  predate the window keep running on the host chains so the job can report. If a
  run needs to *reach* something new, it is not a release-gate run.
* **Never soften a probe.** A successful egress probe is a hard error; turning
  it into a warning converts the gate into theatre.
* **Budget honestly.** Image loads dominate: 45-minute job ceilings, 20/12/10
  minute per-step ceilings. Raise them with evidence, and prefer `core` scope
  for iteration over trimming the proof.
* **Known, accepted gaps** (do not mistake silence for coverage): SBOMs are a
  release-host duty (`--skip-sbom` in CI, syft unpinned), price snapshots come
  from the bundled seed catalogue unless a curated `--prices-file` is supplied,
  and the upgrade path (F9.6) and backup/restore drills (F9.7) are runbook
  matters, not gate assertions.
