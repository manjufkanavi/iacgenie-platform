# ⚠️ DEPRECATED (2026-12-26) — OpenBao migrated to Raspberry Pi

OpenBao now runs **natively on the Raspberry Pi** (192.168.0.103:8200, systemd + auto-unseal).
This role is retained for historical reference only — do NOT run it against newvm anymore.
The openbao service was removed from `infra/docker-compose/docker-compose.base.yml` and consumers
were repointed to `OPENBAO_ADDR=http://192.168.0.103:8200`.

Current architecture + runbook: `infra/docs/RASPBERRY-PI.md` → "OpenBao Native Migration".
