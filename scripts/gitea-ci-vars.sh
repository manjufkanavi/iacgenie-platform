#!/usr/bin/env bash
# Build ansible vars YAML for playbooks/prod-platform.yml from OpenBao (primary)
# with rendered-.env fallback. NEVER prints secret values. Caller must redirect
# stdout to a umask-077 file. Runs INSIDE the Gitea Actions job container on
# the VM. Contains NO secrets.
#
# Hard fixes vs. original plan (CARD G2):
#   F1: CI job runs as root ($HOME=/root) -> source /home/mkanavi/.bash_profile.
#   F2: grep anchors at line start; values may be quoted in the profile.
#   F3: kv-v2 read syntax (secret/<path>, -field=<name>) verified on the VM.
#   F4: PyYAML may be missing in the job image -> hand-rolled quoted-YAML
#       fallback; BOTH list form (openbao_unseal_keys) and scalar form
#       (openbao_unseal_key_1/2/3) are ALWAYS emitted so the output parses
#       as YAML either way and satisfies every consumer.
set -euo pipefail
umask 077
REPO="${REPO:-/home/mkanavi/iacgenie-platform}"
ENVF="$REPO/infra/docker-compose/environments/prod/.env"

# OpenBao root creds come from the host profile (never hardcoded here).
eval "$(grep -E '^export (OPENBAO_ROOT_TOKEN|OPENBAO_UNSEAL_KEY_[123])=' /home/mkanavi/.bash_profile)"
: "${OPENBAO_ROOT_TOKEN:?OPENBAO_ROOT_TOKEN not found in /home/mkanavi/.bash_profile}"
: "${OPENBAO_UNSEAL_KEY_1:?OPENBAO_UNSEAL_KEY_1 not found in /home/mkanavi/.bash_profile}"
: "${OPENBAO_UNSEAL_KEY_2:?OPENBAO_UNSEAL_KEY_2 not found in /home/mkanavi/.bash_profile}"
: "${OPENBAO_UNSEAL_KEY_3:?OPENBAO_UNSEAL_KEY_3 not found in /home/mkanavi/.bash_profile}"

# F5 (2026-12-22, prod-deploy task 47): after any OpenBao recreation/reboot the
# vault comes up SEALED and every kv read below returns empty -> pick() aborts
# with MISSING *before* the playbook's own unseal stage (Stage 5) can run.
# Self-heal: check seal-status and unseal with 2 of 3 keys (already sourced
# above) when needed. Same docker-exec transport as kv() (network-agnostic);
# key material is never printed. Status messages go to stderr (stdout stays
# pure YAML for the caller's redirect).
OPENBAO_BAO_ADDR="${BAO_ADDR:-http://127.0.0.1:8200}"
seal_state() {
  docker exec -i -e BAO_ADDR="$OPENBAO_BAO_ADDR" iacgenie_openbao \
    bao read -field=sealed sys/seal-status 2>/dev/null || echo unknown
}
SEALED="$(seal_state)"
if [ "$SEALED" = "true" ]; then
  echo "OpenBao is sealed -- unsealing before KV reads" >&2
  # NOTE: `bao operator unseal` does NOT read keys from piped stdin (tested
  # 2026-12-22 -- left the vault sealed). `bao write sys/unseal key=...` is a
  # plain API call through the CLI and works non-interactively; keys travel
  # via -e env (same pattern as kv()'s BAO_TOKEN), never on argv.
  for i in 1 2; do
    eval "K=\$OPENBAO_UNSEAL_KEY_$i"
    docker exec -i -e BAO_ADDR="$OPENBAO_BAO_ADDR" -e UNSEAL_K="$K" iacgenie_openbao \
      sh -c 'bao write sys/unseal key="$UNSEAL_K"' >/dev/null 2>&1 || true
  done
  SEALED="$(seal_state)"
  [ "$SEALED" = "false" ] || { echo "FATAL: OpenBao still sealed after unseal attempt" >&2; exit 1; }
fi

# KV read via the openbao container (has bao binary + BAO_ADDR internally;
# network-agnostic from the job container thanks to docker.sock access).
# F3-CORRECTION (verified 2026-12-16 on the VM): the mount is kv-v2 but was
# seeded one field per secret -- values live at secret/data/<svc>/<field> with
# the payload under .data.value. So the working read is:
#   bao kv get -field=value "secret/<svc>/<field>"
# (the originally planned `kv get -field=<field> secret/<svc>` returns
#  "No value found at secret/data/<svc>"). All 12 paths verified readable.
kv() { # kv <path-under-secret/> <field>
  # BAO_ADDR must be explicit: the `bao` CLI defaults to HTTPS, but this dev/prod
  # OpenBao serves plain HTTP on 127.0.0.1:8200. Without it every read fails with
  # "server gave HTTP response to HTTPS client" and `|| true` turns that into a
  # silent MISSING for every secret (root-caused 2026-12-21, prod-deploy task 24).
  docker exec -i -e BAO_TOKEN="$OPENBAO_ROOT_TOKEN" -e BAO_ADDR="${BAO_ADDR:-http://127.0.0.1:8200}" iacgenie_openbao \
    bao kv get -field=value "secret/$1/$2" 2>/dev/null || true
}
envf() { grep -m1 -E "^$2=" "$ENVF" 2>/dev/null | cut -d= -f2- || true; }
pick() { local v; v="$(kv "$1" "$2")"; [ -n "$v" ] || v="$(envf x "$3")"; [ -n "$v" ] || { echo "MISSING:$1/$2" >&2; exit 1; }; printf '%s' "$v"; }

POSTGRES_PASSWORD="$(pick postgres password POSTGRES_PASSWORD)"
REDIS_PASSWORD="$(pick redis password REDIS_PASSWORD)"
MINIO_ROOT_USER="$(pick minio root_user MINIO_ROOT_USER)"
MINIO_ROOT_PASSWORD="$(pick minio root_password MINIO_ROOT_PASSWORD)"
KEYCLOAK_ADMIN_PASSWORD="$(pick keycloak admin_password KEYCLOAK_ADMIN_PASSWORD)"
KEYCLOAK_DB_PASSWORD="$(pick keycloak db_password KEYCLOAK_DB_PASSWORD)"
GITEA_DB_PASSWORD="$(pick gitea db_password GITEA_DB_PASSWORD)"
GITEA_ADMIN_PASSWORD="$(pick gitea admin_password GITEA_ADMIN_PASSWORD)"
IACGENIE_JWT_SECRET="$(pick backend jwt_secret IACGENIE_JWT_SECRET)"
FERNET_KEY="$(pick backend fernet_key FERNET_KEY)"
TOFU_SIDECAR_TOKEN="$(pick backend tofu_sidecar_token TOFU_SIDECAR_TOKEN)"
# seed_user_password: NO .env fallback (not present in rendered .env) -- fail loudly.
SEED_USER_PASSWORD="$(kv seed_user password)"
[ -n "$SEED_USER_PASSWORD" ] || { echo "MISSING: seed_user/password (no .env fallback)" >&2; exit 1; }

# yaml-safe double-quoted scalar escape: backslash first, then double-quote.
ye() { local s="$1"; s="${s//\\/\\\\}"; s="${s//\"/\\\"}"; printf '%s' "$s"; }
emit_handrolled() {
  printf 'postgres_password: "%s"\n'          "$(ye "$POSTGRES_PASSWORD")"
  printf 'redis_password: "%s"\n'             "$(ye "$REDIS_PASSWORD")"
  printf 'minio_root_user: "%s"\n'            "$(ye "$MINIO_ROOT_USER")"
  printf 'minio_root_password: "%s"\n'        "$(ye "$MINIO_ROOT_PASSWORD")"
  printf 'keycloak_admin_password: "%s"\n'    "$(ye "$KEYCLOAK_ADMIN_PASSWORD")"
  printf 'keycloak_db_password: "%s"\n'       "$(ye "$KEYCLOAK_DB_PASSWORD")"
  printf 'gitea_db_password: "%s"\n'          "$(ye "$GITEA_DB_PASSWORD")"
  printf 'gitea_admin_password: "%s"\n'       "$(ye "$GITEA_ADMIN_PASSWORD")"
  printf 'iacgenie_jwt_secret: "%s"\n'        "$(ye "$IACGENIE_JWT_SECRET")"
  printf 'fernet_key: "%s"\n'                 "$(ye "$FERNET_KEY")"
  printf 'tofu_sidecar_token: "%s"\n'         "$(ye "$TOFU_SIDECAR_TOKEN")"
  printf 'openbao_root_token: "%s"\n'         "$(ye "$OPENBAO_ROOT_TOKEN")"
  printf 'openbao_unseal_key_1: "%s"\n'       "$(ye "$OPENBAO_UNSEAL_KEY_1")"
  printf 'openbao_unseal_key_2: "%s"\n'       "$(ye "$OPENBAO_UNSEAL_KEY_2")"
  printf 'openbao_unseal_key_3: "%s"\n'       "$(ye "$OPENBAO_UNSEAL_KEY_3")"
  printf 'openbao_unseal_keys:\n'
  printf '  - "%s"\n'                         "$(ye "$OPENBAO_UNSEAL_KEY_1")"
  printf '  - "%s"\n'                         "$(ye "$OPENBAO_UNSEAL_KEY_2")"
  printf '  - "%s"\n'                         "$(ye "$OPENBAO_UNSEAL_KEY_3")"
  printf 'seed_user_password: "%s"\n'         "$(ye "$SEED_USER_PASSWORD")"
  printf 'vault_postgres_password: "%s"\n'    "$(ye "$POSTGRES_PASSWORD")"
  printf 'vault_gitea_db_password: "%s"\n'    "$(ye "$GITEA_DB_PASSWORD")"
}

if python3 -c "import yaml" >/dev/null 2>&1; then
  python3 - "$POSTGRES_PASSWORD" "$REDIS_PASSWORD" "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD" \
          "$KEYCLOAK_ADMIN_PASSWORD" "$KEYCLOAK_DB_PASSWORD" "$GITEA_DB_PASSWORD" "$GITEA_ADMIN_PASSWORD" \
          "$IACGENIE_JWT_SECRET" "$FERNET_KEY" "$TOFU_SIDECAR_TOKEN" "$OPENBAO_ROOT_TOKEN" \
          "$OPENBAO_UNSEAL_KEY_1" "$OPENBAO_UNSEAL_KEY_2" "$OPENBAO_UNSEAL_KEY_3" "$SEED_USER_PASSWORD" <<'PY'
import sys, yaml
a = sys.argv[1:]
vars = {
  "postgres_password": a[0], "redis_password": a[1],
  "minio_root_user": a[2], "minio_root_password": a[3],
  "keycloak_admin_password": a[4], "keycloak_db_password": a[5],
  "gitea_db_password": a[6], "gitea_admin_password": a[7],
  "iacgenie_jwt_secret": a[8], "fernet_key": a[9], "tofu_sidecar_token": a[10],
  "openbao_root_token": a[11],
  "openbao_unseal_key_1": a[12], "openbao_unseal_key_2": a[13], "openbao_unseal_key_3": a[14],
  "openbao_unseal_keys": [a[12], a[13], a[14]],
  "seed_user_password": a[15],
  "vault_postgres_password": a[0], "vault_gitea_db_password": a[6],
}
sys.stdout.write(yaml.safe_dump(vars, default_flow_style=False))
PY
else
  emit_handrolled
fi
