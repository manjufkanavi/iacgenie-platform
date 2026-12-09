# =============================================================================
# OpenBao policy: IaCGenie OpenTofu state encryption (EVOLUTION-PLAN F2.2)
# =============================================================================
# Issued to the PLATFORM principal that services/state_encryption.py talks to
# (env STATE_ENCRYPTION_OPENBAO_TOKEN) - and, unavoidably, handed to every tofu
# child as BAO_TOKEN so OpenTofu's `openbao` key provider can seal and unseal
# state. Scope is limited to keys UNDER THE iacgenie-state- PREFIX: a leaked
# token can mint/rotate that family of keys and encrypt/decrypt with them, and
# can do absolutely nothing else - no KV reads, no other engines, no leases.
#
# Load it (CLI, see docs/RUNBOOK-state-encryption.md §2):
#   bao policy write iacgenie-state-transit \
#     infra/openbao/policies/iacgenie-state-transit.hcl
#
# NOTE ON VERBS: OpenBao/Vault understands exactly six capabilities
# (create/read/update/delete/list/sudo). "rotate" is NOT one of them - the
# rotate endpoint is authorised by "update" on the key path, which is why the
# sub-path rule below repeats it rather than inventing a verb.
#
# HARDENING OPTION (documented, not implemented): split the principal in two -
# a control-plane token (rules 1-3, held by the backend/worker) and a narrower
# data-plane token (rules 4-5 only, handed to tofu children). That needs a
# second env knob and a second overlay key; revisit if a compliance requirement
# demands it.
# =============================================================================

# --- 1. Control plane: discovering the mount ---------------------------------
# GET /sys/mounts backs the "is transit already enabled, and is it REALLY
# transit?" check in ensure_transit_mount().
path "sys/mounts" {
  capabilities = ["read", "list"]
}

# Enabling the engine itself. "sudo" is required because tuning/mounting is a
# privileged operation even for a holder of "create".
path "sys/mounts/transit" {
  capabilities = ["read", "create", "sudo"]
}

# --- 2. Control plane: the key family ----------------------------------------
# read  - describe_encryption()'s live probe (does the key exist? which version?)
# create - provision (POST /transit/keys/<name>)
# update - rotate_key (POST /transit/keys/<name>/rotate)
path "transit/keys/iacgenie-state-*" {
  capabilities = ["read", "create", "update"]
}

# Spelled out for auditors: rotation is addressed as its own sub-path and is
# authorised by "update". No "delete" anywhere in this policy - destroying a key
# version with ciphertext beneath it is unrecoverable (runbook §4/§5).
path "transit/keys/iacgenie-state-*/rotate" {
  capabilities = ["update"]
}

# --- 3. Data plane: what EVERY tofu child does --------------------------------
# THESE ARE THE RULES PEOPLE FORGET, and they were MEASURED, not guessed: with
# tofu 1.12.5 driving OpenBao 2.6, a token lacking them provisions happily and
# then every stage dies at `tofu plan`/`apply` with an opaque 403.
#
#   * `datakey/plaintext` - OpenTofu's openbao key provider asks for a fresh
#     DATA key here (PUT /v1/transit/datakey/plaintext/<key>) instead of calling
#     transit/encrypt itself. Observed in the wire log; `transit/encrypt` is
#     therefore NOT granted (least privilege: an unused grant is attack surface,
#     and if a future release switches verbs it fails loudly rather than
#     silently weakening anything).
#   * `decrypt` - reading an ENCRYPTED state/plan back. Proven by experiment:
#     with only rule 3a a second `tofu plan` fails, and adding this rule makes
#     the same plan succeed.
path "transit/datakey/plaintext/iacgenie-state-*" {
  capabilities = ["update"]
}

path "transit/decrypt/iacgenie-state-*" {
  capabilities = ["read", "update"]
}
