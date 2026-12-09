# FIX Report — the cm-chef runner image does not bundle `inspec`/`knife` (graceful degradation)

**Card:** t_60410efb · backend must not assume inspec/knife CLIs inside the library-only cm-chef runner image
**Related cards:** t_7b5f8634 (library-only cm-chef image decision), F1.1 runner images, F1.2 cm runner, F1.4 preview specs
**Executor:** Hermes kanban worker (this task)
**Date of empirical verification:** December 2026, against the PINNED `:1.0.0` images
**Baseline:** `main` @ `ab453e0`
**Scope:** `platform/backend/services/cm_runner.py`, `platform/backend/services/preview.py`, `platform/backend/routers/cm.py`, three unit-test modules, this document. **Nothing under `infra/**` or `scripts/**` was touched** (owned by another agent).
**Status:** IMPLEMENTED + UNIT-VERIFIED (§7 pastes the real pytest summaries). Committed — see §8.

---

## 1. Finding

The card reported that the platform advertises capabilities the pinned runner images cannot deliver:

* `ARGV_ALLOWLIST["chef"]` permits `inspec`, and chef's **every look-only vector is `inspec exec profiles`** (`_LOOK_ARGV["chef"]`, mirrored by the `chef_inspec_verify` preview mechanism and by `POST /api/cm/{pid}/dry-run`). On the pinned image that argv cannot start — the request sails through policy validation, spends a workspace render, boots a container, and then dies with `exec: "inspec": executable file not found in $PATH` from inside a throwaway container. The operator sees an opaque exec error attributed to a run that "failed", with no hint that the tool was never there.
* `ARGV_ALLOWLIST["puppet"]` likewise lists `librarian-puppet`, which the pinned puppet-agent image does not ship.
* The allowlist comment claimed the program "must be one the corresponding runner image actually ships" — an assumption that had never been checked against the images, and is false for two of three tools.

Nobody lied on purpose: the platform confused **POLICY** (what a binding may request) with **DEPLOYMENT REALITY** (what the image ships), and had no table for the latter.

## 2. Ground truth

Verified with `command -v` inside each pinned image (December 2026). An installed gem library proves nothing about an executable being on `PATH` — only the probe counts.

### `iacgenie-runner-cm-chef:1.0.0`

| Program | Bundled? | Note |
|---------|----------|------|
| `chef-client` | ✅ | converges; the only mutating vector chef has |
| `chef-apply` | ✅ | single-resource apply |
| `cookstyle` | ✅ | lint |
| `ohai` | ✅ | facts |
| `inspec` | ❌ | **ABSENT**: inspec 7.3.4 gem libraries are installed but carry no executable |
| `knife` | ❌ | **ABSENT**: upstream chef 19.x removed knife (chef/chef#15847) |

### `iacgenie-runner-cm-ansible:1.0.0`

| Program | Bundled? | Note |
|---------|----------|------|
| `ansible-playbook` | ✅ | |
| `ansible` | ✅ | |
| `ansible-lint` | ✅ | |
| `ansible-galaxy` | ✅ | all four allowlisted CLIs present — no gap |

### `iacgenie-runner-cm-puppet:1.0.0`

| Program | Bundled? | Note |
|---------|----------|------|
| `bolt` | ✅ | |
| `puppet` | ✅ | |
| `facter` | ✅ | ships inside puppet-agent |
| `librarian-puppet` | ❌ | allowlisted by policy, absent from the image |

Net effect: **two disclosed capability gaps** (chef `inspec`, puppet `librarian-puppet`) sit between the policy table and reality.

## 3. Decision

Product decision adopted for this card: **detect the missing CLI BEFORE spawning the container and fail with an actionable, classified message.**

| Option | Verdict | Reason |
|--------|---------|--------|
| (a) Vendor `inspec`/`knife` into the image | ❌ REJECTED | Downloads a licensed CLI at image-build time — a licence violation baked into a shared, air-gap-distributed artefact, and exactly what `infra/runner-images/cm-chef/LICENSE-README.md` forbids. |
| (b) Downgrade the chef pin to a knife-era release | ❌ REJECTED | Reopens card t_7b5f8634's decision; pins move forward deliberately, and an old chef drags EOL dependencies with it. |
| (c) Graceful degradation — detect before spawn, classify, tell the operator what to do | ✅ **ADOPTED** | Zero licence exposure, no pin churn, honest error surface, and the run row becomes machine-countable instead of mysterious. |

Option **(b′) — operator BYO mount — remains the documented future path**: the error text points operators straight at the operator-managed channel (mounted artefact / Chef Workstation) and at `infra/runner-images/cm-chef/LICENSE-README.md` («The CLI gap»). The allowlist therefore **keeps `inspec`**: the day an operator BYO-mounts a licensed CLI, the policy already allows the request and only the reality table needs updating.

Core design consequence: **policy and deployment reality become two separate tables**, and the delta between them is policed rather than assumed away.

## 4. Changes

### `platform/backend/services/cm_runner.py`
* New `IMAGE_BUNDLED_PROGRAMS: Dict[str, frozenset]` directly after `ARGV_ALLOWLIST` — the empirically verified bundled-executable manifest per pinned image, with inline notes for the chef (library-only image, chef/chef#15847) and puppet (`librarian-puppet`) gaps. Comment block above it states the provenance (`command -v` inside each `:1.0.0` image, Dec 2026) and that it is FACT while the allowlist is POLICY.
* `ARGV_ALLOWLIST` comment extended with one sentence cross-referring to `IMAGE_BUNDLED_PROGRAMS` (request vs shipment; guards bridge the two). Allowlist CONTENT unchanged.
* New `CmCliUnavailable(CmRuntimeError)` carrying `cm_type` and `program`. Chef messages explain the gem-libraries-only situation, cite `infra/runner-images/cm-chef/LICENSE-README.md` («The CLI gap»), and offer the BYO/licensed route or an argv change; other tools get a program+tool specific "not bundled in the pinned image" message. States outright that the platform will not fake a preview from a CLI that cannot run.
* New public helpers beside `validate_argv`/`build_argv`: `missing_cli_program(cm_type, argv) -> Optional[str]` (silent for unknown tools / empty argv — it never invents rejections) and `ensure_cli_available(cm_type, argv) -> None`. Private `_tool_for_image(image)` reverse-maps an image ref onto a tool through `IMAGE_BY_TYPE` family prefixes; unknown/third-party images are deliberately NOT policed.
* Guards: `run_stream` calls `ensure_cli_available` immediately after `_preflight_image`, and its docstring now documents the additional raise; `execute_cm_run` calls it right after `build_argv` (before the workspace render) and both try blocks gained an `except CmCliUnavailable` clause ordered **before** the broader `CmRuntimeError` clause, classifying the row as `cli_unavailable:<program>`.
* Module docstring rule 2 (NEVER FAKE SUCCESS) extended — heading count intentionally unchanged, since no fifth rule was invented.

### `platform/backend/services/preview.py`
* New public `cli_gap_note(mechanism) -> Optional[str]`: actionable note naming program + tool, stating the pinned image does not bundle it, advising a BYO licensed CLI (chef cites the LICENSE-README) or an argv adjustment; `None` when available or delegated.
* `_matrix_entry` emits two new keys per entry: `cli_available` (`None` for delegated mechanisms, otherwise whether the program is bundled) and `cli_gap` (the note, or `None`). The missing-program lookup happens **once** per entry and feeds both keys.
* `spec_matrix` docstring documents the two new keys. `PREVIEW_MECHANISMS`, `build_preview_argv`, the parsers and `_assert_table_integrity` untouched.

### `platform/backend/routers/cm.py`
* Imports `CmCliUnavailable`.
* `_execute_sync_preview`: `cm_runner.ensure_cli_available(cm_type, argv)` runs immediately after `build_plan()` and **before** `prepare_workspace`; both try blocks gained an `except CmCliUnavailable` clause ahead of the existing handlers, finishing the row with `cli_unavailable:<program>` and raising **HTTP 409 `CLI_UNAVAILABLE`** (never 422 — the argv was valid, reality cannot honour it). The second clause is defence in depth: `run_stream` raises the same exception itself.

### Tests
* `tests/unit/test_cm_runner.py` (+7): manifest-vs-allowlist deltas are pinned as the disclosed gaps; bundled vectors pass silently; inspec and librarian-puppet raise actionable exceptions; unknown tool / empty argv stay quiet; `run_stream` refuses an unbundled CLI **without spawning** (`FakePopen.instances == []`); unknown image families proceed normally.
* `tests/unit/test_preview.py` (+2): the chef matrix flags `chef_inspec_verify` as unavailable with a gap note naming `inspec` (while `chef_why_run` and the delegated `tofu_plan` behave correctly); ansible and puppet matrices report no gaps.
* `tests/unit/test_cm_api.py` (+3): the `/preview` door answers 409 `CLI_UNAVAILABLE` with `inspec` in the message and a `cli_unavailable:`-classified failed row; chef `/dry-run` hits the same wall; the worker path stores `error == "cli_unavailable:inspec"`. All three prove the container runtime is never reached.

## 5. Behavioural contract

| Surface | Before | After |
|---------|--------|-------|
| `cm_runs.error` (worker/Celery) | `runtime_unavailable`, or an opaque in-container exec failure recorded as `exit_<n>` | `cli_unavailable:<program>` (e.g. `cli_unavailable:inspec`), written before any container exists |
| Sync doors (`POST /api/cm/{pid}/preview`, `POST /api/cm/{pid}/dry-run`) | 503 `RUNTIME_UNAVAILABLE` / confusing failure | **409 `CLI_UNAVAILABLE`** with a message naming the program and the remedy; the run row is still finished and auditable |
| `GET /api/cm/{pid}/preview-specs` matrix | silent optimism | `cli_available: bool｜null` and `cli_gap: str｜null` per mechanism — the UI can grey out what cannot run |
| Third-party / custom images | unpolicied | still unpolicied — our manifest describes our images only |
| Allowlisted-but-absent CLI invoked through a BYO-mounted image | n/a | unaffected until the reality table is refreshed for the new pin |

## 6. What this deliberately does NOT do

* Does not downgrade pins, vendor licences, or auto-install anything at runtime.
* Does not shrink `ARGV_ALLOWLIST` — removing `inspec` would foreclose the BYO path that §3 keeps open.
* Does not upgrade any fidelity tier: an unavailable mechanism stays unavailable, and no exit code rescues it.
* Does not police images it does not recognise.

## 7. Verification

Real command output from this workstation (`platform/backend`, Python 3.14.6, pytest 9.0.3). No fabricated lines.

Commands actually issued from `platform/backend` (backgrounded with `nohup`, polled until each
log showed a summary line — this box runs other workloads concurrently, so wall-clock is inflated):

```console
$ python3 -m pytest tests/unit/test_cm_runner.py tests/unit/test_preview.py -q
collected 116 items

tests/unit/test_cm_runner.py ........................................... [ 37%]
.................................                                        [ 65%]
tests/unit/test_preview.py ........................................      [100%]

====================== 116 passed, 233 warnings in 1.42s =======================
```

```console
$ python3 -m pytest tests/unit/test_cm_api.py -q
collected 64 items

tests/unit/test_cm_api.py ................................................

================= 64 passed, 720 warnings in 170.57s (0:02:50) =================
```

Combined re-run of the three edited-module suites, AFTER every edit described in §4 was final:

```console
$ python3 -m pytest tests/unit/test_cm_runner.py tests/unit/test_preview.py tests/unit/test_cm_api.py -q
collected 180 items

tests/unit/test_cm_runner.py ........................................... [ 23%]
.................................                                        [ 42%]
tests/unit/test_preview.py ........................................      [ 64%]
tests/unit/test_cm_api.py .............................................. [ 90%]
..................                                                       [100%]

================ 180 passed, 941 warnings in 172.64s (0:02:52) =================
```

Lint (repository `ruff.toml`, ruff 0.15.13):

```console
$ python3 -m ruff check services/cm_runner.py services/preview.py routers/cm.py \
    tests/unit/test_cm_runner.py tests/unit/test_preview.py tests/unit/test_cm_api.py
All checks passed!
```

Counts: **+7** tests in `test_cm_runner.py`, **+2** in `test_preview.py`, **+3** in `test_cm_api.py`
(**12** new tests total; 180 collected across the three files versus 168 before this change).
No existing assertion was altered — the only behavioural deltas to pre-existing code paths are
additive keys in the preview matrix and the new pre-spawn guard.

### 7.1 Full unit suite (nice-to-have, run for completeness)

```console
$ python3 -m pytest tests/unit -q --continue-on-collection-errors
collected 1090 items / 3 deselected / 1087 selected
...
FAILED tests/unit/test_pricing_core.py::test_ingest_payload_dry_run_summarises_without_persisting
=== 1 failed, 1086 passed, 3 deselected, 2350 warnings in 187.40s (0:03:07) ====
```

**Attribution of the single failure — NOT caused by this change (proved on a pristine
checkout).** The failure reproduces in an isolated `git worktree` at the pristine base
`ab453e0` (this change entirely absent):

```console
$ git worktree add --detach ../wt-pristine ab453e0
$ cd ../wt-pristine/platform/backend && python3 -m pytest tests/unit/test_pricing_core.py -q
FAILED tests/unit/test_pricing_core.py::test_ingest_payload_dry_run_summarises_without_persisting
========================= 1 failed, 56 passed in 0.53s =========================
```

It also reproduces on its own in the working tree
(`python3 -m pytest tests/unit/test_pricing_core.py -q` → `1 failed, 56 passed`), and it
lives in the AWS-pricing domain, untouched by this card:

```
tests/unit/test_pricing_core.py:452: in test_ingest_payload_dry_run_summarises_without_persisting
    assert summary["effective_date"] == __import__("datetime").date.today().isoformat()
E   AssertionError: assert '2026-12-09' == '2026-12-10'
```

`routers/cost.py` seeds prices with a frozen `SEED_PRICES_AS_OF` date while the test demands
today's date — ordinary date rot in a module this task never opens. Every `cm_*` / `preview`
module in the same run was green (`test_cm_api.py` 64✅, `test_cm_runner.py` 76✅,
`test_preview.py` 40✅, plus `test_cm_inventory.py`, `test_cm_migration_024.py` and
`test_cm_pipeline_wiring.py`).

## 8. Commits

Executed from an ISOLATED clone of `main` (sibling card t_7b5f8634 holds uncommitted work
in `infra/runner-images/**` + `scripts/build-runner-images.sh`; none of those paths appear
in this change — verified with `git diff --stat` before committing).

| What | SHA | Notes |
|------|-----|-------|
| Pristine base (implementation time) | `ab453e0` | `feat(runner): F6.2 vendor aws2tf v6.53.2 …` — the commit this change was built on |
| Code + tests | `a9b8d61` | `fix(cm): graceful degradation for CLIs absent from pinned runner images` — 6 files, +439/−4 (pre-rebase SHA `86b9e03`) |
| Evidence doc | this commit | `docs/FIX-CM-CHEF-CLI-GAP-REPORT.md` (fills §7.1 attribution + this table) |

Siblings landed `f6d4acd`/`e862057`/`40ccb4a` on `origin/main` while this card worked;
`git diff --name-only` proved ZERO file overlap, so both commits were rebased onto
`40ccb4a` immediately before the push (no merge, no conflict). The three-file suite was
re-run green at the rebased HEAD.

Post-commit verification of the COMMITTED state (never the dirty worktree):

```console
$ git worktree add --detach ../wt-verify 86b9e03
$ cd ../wt-verify/platform/backend && python3 -m pytest \
    tests/unit/test_cm_runner.py tests/unit/test_preview.py tests/unit/test_cm_api.py -q
================ 180 passed, 941 warnings in 172.68s (0:02:52) =================
```

Push verification: `git ls-remote origin main` is re-checked after the push and must equal
the evidence-doc commit SHA (recorded on the kanban card, not here — a doc cannot quote its
own hash).
