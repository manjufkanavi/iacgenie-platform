# Contributing to IaCGenie Platform

Thanks for considering a contribution. This repository is an open-core project:
the **core** is MPL-2.0 licensed and welcomes community patches; the
[`ee/`](ee/README.md) tree is commercially licensed and is *not* open for
unsolicited patches. Full positioning: [`docs/OPEN-CORE.md`](docs/OPEN-CORE.md).

Contents:

1. [Ground rules](#ground-rules)
2. [Getting a development environment](#getting-a-development-environment)
3. [Code standards](#code-standards)
4. [Submitting a change](#submitting-a-change)
5. [Developer Certificate of Origin (DCO)](#developer-certificate-of-origin-dco)
6. [Licensing your contribution](#licensing-your-contribution)
7. [Reporting a vulnerability](#reporting-a-vulnerability)

---

## Ground rules

* Be decent. Critique ideas, not people.
* Small, focused changes beat sweeping ones. A PR that does one thing reviews
  faster and reverts cleaner.
* Mechanical sweeps (license headers, renames, codemods) get **their own commit
  and their own PR** — never mixed with behavioural changes. Reviewers should be
  able to read the diff, not scan it.
* No speculative refactors. Match the style of the surrounding code.
* Never commit secrets, credentials, `.env` files or captured customer data.

## Getting a development environment

```bash
# Full local stack (Postgres, Redis, MinIO, OpenBao, Keycloak, ...)
cp infra/docker-compose/environments/dev/.env.example \
   infra/docker-compose/environments/dev/.env
./platform/run_local.sh up
./platform/run_local.sh verify
./scripts/seed-dev-data.sh
```

Guide, ports and troubleshooting: [`platform/docs/DEV-STACK.md`](platform/docs/DEV-STACK.md).
Layout and house conventions: [`WORKSPACE-CONVENTIONS.md`](WORKSPACE-CONVENTIONS.md).

Backend (`platform/backend`, Python 3.11+):

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cd platform/backend
.venv/bin/python -m pytest tests/isolation -q -p no:cacheprovider   # merge gate
.venv/bin/python -m pytest tests/unit -q                            # fast subset
```

Frontend (`platform/frontend`, Node 22 LTS):

```bash
npm ci
npm run typecheck
npx vitest run tests/
```

**Multi-tenancy is the one non-negotiable.** This platform isolates organisations
inside a single deployment. The isolation suite in `platform/backend/tests/isolation/`
is a merge gate (`.github/workflows/isolation-gate.yml`) and its expected tally is
declared in that workflow, in `tests/isolation/README.md` and in the test markers
as ONE contract. If your change alters tenant boundaries, update all three
together and expect scrutiny. Never weaken an assertion to make a suite green.

## Code standards

| Area | Tool | Notes |
|------|------|-------|
| Python | `ruff` (`.sast/ruff.toml`), `mypy` (`.sast/mypy.ini`) | Run on the files you touch; the tree is not globally clean and pre-existing noise is not yours to fix drive-by |
| TypeScript | `tsc --noEmit`, ESLint, Vitest | Strict mode; no `any` escapes without a comment saying why |
| Shell | `bash -n` at minimum | Scripts here deploy real infrastructure |
| Migrations | Alembic | **Never assume the next revision number.** Run `python -m alembic heads` from `platform/backend` and chain `down_revision` to *that* head. Duplicate IDs or a branched chain break `upgrade head` for everybody |
| Commits | Conventional commits | `<type>(<scope>): <summary>`, imperative mood, body explains *why* |

Add tests with the change. Behaviour without a test is a rumour. Integration-level
claims need an integration test; unit-testable logic should not require a database.

## Submitting a change

1. Fork, then branch: `feat/<short-description>` or `fix/<short-description>`.
2. Make the change, add/adjust tests, run the checks above.
3. **Sign off every commit** (next section) — this is enforced by CI.
4. Open a pull request against `main` describing: what changed, why, how you
   verified it, and any risk/rollback considerations. Link the tracking issue.
5. Expect review. Maintainers optimise for correctness and reversibility; a
   slower "no" beats a fast regrettable "yes".

Required checks: the isolation gate and the DCO checker. Anything else that goes
red is addressed before merge.

## Developer Certificate of Origin (DCO)

We use the **[Development Certificate of Origin](#developers-certificate-of-origin-text)**
instead of a Contributor Licence Agreement. No paperwork, no account portal, no
assignment of copyright — you certify, in the commit message, that you have the
right to submit what you submitted. Copyright stays with you.

Add the certificate to every commit:

```bash
git config user.name "Real Name"          # must match your GitHub account
git config user.email "you@example.com"   # must match the email on that account

git commit -s -m "feat(drift): notify on newly discovered drift"
# or, for an existing commit:
git commit --amend --signoff --no-edit
# or, for a whole branch:
git rebase --signoff HEAD~<n>
```

That appends a trailer to each commit message:

```
Signed-off-by: Real Name <you@example.com>
```

The [.github/workflows/dco.yml](.github/workflows/dco.yml) check scans every commit
in your pull request and fails with a list of the offending SHAs if any are
missing the trailer. Merge commits are exempt. Bot accounts and automation should
pass `--signoff` too.

Signing off is a statement about *provenance*, not a licence grant beyond what
section 5 describes.

## Licensing your contribution

* **Core** (`platform/`, `infra/`, `scripts/`, `docs/`, …) is MPL-2.0. By
  submitting a contribution you agree that it is provided under the MPL-2.0 and
  that incoming and outgoing licences stay aligned — nobody else should have to
  untangle a mixed-licence dependency afterwards.
* **Source files carry an SPDX identifier.** Python files use
  `# SPDX-License-Identifier: MPL-2.0`, TypeScript/JavaScript files use
  `// SPDX-License-Identifier: MPL-2.0`, placed after any shebang and before the
  module docstring. Sweep mechanically with:

  ```bash
  make license-headers          # apply
  make license-headers-check    # CI-shaped idempotence check (no writes)
  ```

* **`ee/` is excluded.** Enterprise-edition code is BUSL-1.1 / commercial and is
  contributed only under a signed agreement with the Licensor. Please do not open
  pull requests against that tree; maintainers will close them politely.
* Third-party code may be contributed only under a compatible OSI-approved
  licence, with its licence text preserved. Do not contribute vendored or
  generated blobs without saying so explicitly in the PR.

## Reporting a vulnerability

Do not open a public issue for a security problem. Use GitHub's private
vulnerability reporting on this repository (Security tab → *Report a vulnerability*),
or contact the maintainers listed in the repository metadata. Tenant-isolation
weaknesses, credential handling flaws and anything affecting the OpenBao secret
path are prioritised.

---

## Appendix — Developer's Certificate of Origin text

```text
Developer's Certificate of Origin 1.1

By making a contribution to this project, I certify that:

(a) The contribution was created in whole or in part by me and I
    have the right to submit it under the open source license
    indicated in the file; or

(b) The contribution is based upon previous work that, to the best
    of my knowledge, is covered under an appropriate open source
    license and I have the right under that license to submit that
    work with modifications, whether created in whole or in part
    by me, under the same open source license (unless I am
    permitted to submit under a different license), as indicated
    in the file; or

(c) The contribution was provided directly to me by some other
    person who certified (a), (b) or (c) and I have not modified
    it.

(d) I understand and agree that this project and the contribution
    are public and that a record of the contribution (including all
    personal information I submit with it, including my sign-off) is
    maintained indefinitely and may be redistributed consistent with
    this project or the open source license(s) involved.
```
