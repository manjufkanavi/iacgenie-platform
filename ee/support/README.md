# `ee/support/` — support features

**Status: PLACEHOLDER — empty by design.** Policy only; no code has moved here
(see [`../README.md`](../README.md) for the occupants policy).

## Intended residents

Tooling whose value is realised during a paid support relationship:

* **Diagnostics bundles** — one-command, redaction-first captures (config shapes,
  recent audit slices, migration state, licence state) sized for ticket upload.
* **Escalation tooling** — repro-package builders, replay harnesses for reported
  incidents, guided triage questionnaires.
* **Fleet health collectors** — scheduled posture checks across many installations
  for operators running IaCGenie as infrastructure rather than an app.

## Boundary discipline

Anything that helps a *community* operator debug their own install stays in the
core (docs, `platform/run_local.sh verify`, health endpoints, the F9.6/F9.7
runbooks). What lands here is the paid-support layer on top: aggregation across
fleets, vendor-side replay, contractual turnaround artefacts. Diagnostics here
must redact secrets by construction — the same stance as the OpenBao-centric
deployment docs.

## Promotion trigger

Two or more customers asking for the same support artefact, or a support contract
that names it.
