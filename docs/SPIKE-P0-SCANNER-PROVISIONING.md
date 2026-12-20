# SPIKE P0 — Scanner Provisioning in the Tofu Runner Image

**Card:** t_0bdeeb10 · **Date:** 2026-12-20 · **Baseline HEAD:** `18fa20c`
**Question:** Do trivy and checkov actually execute inside the runner image that the
security-stage backend (gates service) resolves? The repo carries a contradiction:
`infra/runner-images/README.md` + `versions.env` claim both scanners are baked into
`iacgenie-runner-base`, while `platform/backend/services/gates/policy_g2.py::check_checkov`
still returns a loud SKIP ("checkov is not provisioned in the runner images yet").

## Verdict

**The README is RIGHT; the SKIP guard is STALE.** All three scanners execute inside
`iacgenie-runner-base:1.0.0` with versions matching `versions.env` pins exactly.

## Evidence (runtime probes, 2026-12-20)

```
$ docker run --rm --entrypoint sh iacgenie-runner-base:1.0.0 -c \
    "trivy --version; /opt/iacgenie/checkov-venv/bin/checkov --version; conftest --version"
Version: 0.77.0          <- TRIVY_VERSION="0.77.0"   (versions.env) ✓
3.4.14                   <- CHECKOV_VERSION="3.4.14" (versions.env) ✓
Conftest: 0.71.1         <- CONFTEST_VERSION="0.71.1" (versions.env) ✓

$ docker run --rm --entrypoint sh iacgenie-runner-base:1.0.0 -c "tofu version"
OpenTofu v1.12.5         <- TOFU_VERSION="1.12.5"    (versions.env) ✓
```

Local images present (built from this repo's `scripts/build-runner-images.sh`):
`iacgenie-runner-base:1.0.0` (9d820f1f0762), plus cm-ansible/chef/puppet and scan images,
all at tag 1.0.0 per `RUNNER_VERSION`.

## Which image does what (resolves the sidecar confusion)

| Consumer | Image resolved | Scanners inside? |
|---|---|---|
| `services/gates/gate_runner.py` (`BASE_IMAGE_FAMILY = "iacgenie-runner-base"`, tag from versions.env w/ `1.0.0` fallback) | `iacgenie-runner-base:1.0.0` | **YES — trivy + checkov + conftest** |
| Running `iacgenie_tofu_runner` container (docker-compose) | `iacgenie-backend:latest` | tofu stages only (fmt/init/validate/plan/apply) |
| `services/tofu_runner.py` sidecar mode | HTTP to the tofu-runner container | OpenTofu stages only |

**Architectural consequence for the security stage (plan decision D1, confirmed):**
the new `POST /api/tofu/{sid}/security` endpoint must launch scans through the
**gates-service `ToolLauncher`** (which resolves `iacgenie-runner-base:<pin>`), NOT
through the tofu sidecar. The sidecar image deliberately carries no scanners; the
gates image does. This also means `policy_g2.check_trivy`/`check_checkov` are the
correct reuse targets — no new scan implementation needed.

## Checkov binary location

Checkov runs from a private relocatable CPython 3.12 venv (python-build-standalone
release 20261201) at `/opt/iacgenie/checkov-venv`, exposed on PATH as
`/usr/local/bin/checkov` (wheel SHA256-gated via `checksums.sha256`; deps frozen at
build time in `/opt/iacgenie/checkov-pip-freeze.txt`). Plain `checkov --version`
resolves inside the image — no absolute-path workaround needed for P1.

## Required follow-ups (folded into existing cards, no new cards needed)

1. **P1a/P1b:** remove/adjust the stale SKIP message in `policy_g2.py` (~line 351) —
   keep the defensive `_is_missing_binary` branch, but the "not provisioned yet"
   wording is false as of image 1.0.0. Scanner versions (trivy 0.77.0, checkov 3.4.14)
   enter the scan-cache key (plan decision D6).
2. **P1a:** `checkov` resolves via PATH inside the image (`/usr/local/bin/checkov`) —
   add a unit test pinning that `ToolLauncher.launch(tool="checkov", ...)` succeeds
   against the real image (docker-backed integration test in P1b).
3. **P5b:** docs sync retires the stale note in `GENERATOR_TOFU_FLOW_SPEC.md`.

## Reproduction

```bash
docker run --rm --entrypoint sh iacgenie-runner-base:1.0.0 -c \
  "trivy --version | head -1; /opt/iacgenie/checkov-venv/bin/checkov --version; conftest --version | head -1"
```