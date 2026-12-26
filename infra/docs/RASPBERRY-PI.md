# Raspberry Pi Infrastructure Documentation

## Overview

Raspberry Pi server at **192.168.0.103** running Ubuntu 25.10 (Questing Quokka) on ARM64 architecture.

## System Information

- **Hostname**: mkanavi
- **IP Address**: 192.168.0.103
- **OS**: Ubuntu 25.10 (Questing Quokka)
- **Kernel**: 6.17.0-1018-raspi aarch64
- **Architecture**: ARM64 (aarch64)
- **WiFi Interface**: wlan0 (MAC: 2c:cf:67:4f:24:70)

## Network Configuration

### WiFi Auto-Connect

WiFi is configured via **netplan** for automatic connection on boot:

**Config file**: `/etc/netplan/60-wifi.yaml`

```yaml
network:
  version: 2
  renderer: networkd
  wifis:
    wlan0:
      dhcp4: true
      access-points:
        "SilenceYourEgo_2.4g":
          password: "AndYourPowerWillRise"
```

**Network manager**: systemd-networkd (enabled)

**Legacy config**: Old wpa_supplicant.conf backed up to `/etc/wpa_supplicant/wpa_supplicant.conf.bak.*`

### Network Tools Installed

The following network diagnostic tools are installed:

- `nmap` - Network exploration and security scanner
- `netstat` - Network statistics (net-tools package)
- `traceroute` - Trace route to network hosts
- `iw` - Wireless configuration tool
- `dig`, `host`, `nslookup` - DNS lookup utilities (bind9-dnsutils)
- `iperf3` - Network bandwidth measurement
- `curl`, `wget` - HTTP clients
- `ping` - ICMP connectivity test
- `ss` - Socket statistics
- `tcpdump` - Packet analyzer

## SSH Access

### Key-Based Authentication

SSH key-based authentication is configured and password authentication is **disabled**.

**Local key location**: `~/.ssh/raspberry` (private key)  
**Public key comment**: `raspberry-pi-mac`

**SSH config alias**: `raspberry`

```bash
# Connect using alias
ssh raspberry

# Or explicit command
ssh -i ~/.ssh/raspberry mkanavi@192.168.0.103
```

**SSH config entry** (`~/.ssh/config`):

```
Host raspberry
    HostName 192.168.0.103
    User mkanavi
    IdentityFile ~/.ssh/raspberry
    IdentitiesOnly yes
```

**Key auto-loading**: Added to `~/.bash_profile` for automatic agent loading:

```bash
# Auto-load Raspberry Pi SSH key into agent
if [ -f ~/.ssh/raspberry ]; then
    ssh-add ~/.ssh/raspberry 2>/dev/null || true
fi
```

### Server SSH Configuration

**Password authentication**: Disabled  
**Public key authentication**: Enabled  
**Config file**: `/etc/ssh/sshd_config`

**Authorized keys**: `/home/mkanavi/.ssh/authorized_keys`

## Maintenance

### Backup Locations

- WiFi config backup: `/etc/wpa_supplicant/wpa_supplicant.conf.bak.*`
- Netplan config: `/etc/netplan/60-wifi.yaml`

### Service Management

```bash
# Check network status
systemctl status systemd-networkd

# Restart networking
sudo netplan apply

# Check WiFi status
iw dev wlan0 link
ip addr show wlan0

# View SSH config
sudo cat /etc/ssh/sshd_config | grep -E 'Password|Pubkey'
```

### Updating

```bash
# Update package lists
sudo apt-get update

# Upgrade packages
sudo apt-get upgrade

# Check for outdated packages
apt list --upgradable
```

## Security Notes

1. **Password auth disabled**: Only key-based SSH authentication allowed
2. **WiFi password**: Stored in plaintext in netplan config (consider using environment variables or encrypted storage for production)
3. **Firewall**: UFW installed (check status with `sudo ufw status`)
4. **Regular updates**: Keep system packages updated for security patches

## Troubleshooting

### WiFi Connection Issues

```bash
# Check if interface is up
ip link show wlan0

# Scan for available networks
sudo iw dev wlan0 scan | grep SSID

# Check current connection
iw dev wlan0 link

# Restart networking
sudo netplan apply
sudo systemctl restart systemd-networkd
```

### SSH Connection Issues

```bash
# Test key-based auth
ssh -v raspberry

# Check SSH service
sudo systemctl status ssh

# View SSH logs
sudo journalctl -u ssh -n 50
```

### Network Diagnostics

```bash
# Test connectivity
ping -c 4 8.8.8.8

# Trace route
traceroute 8.8.8.8

# Check open ports
netstat -tulpn

# Scan local network
nmap -sn 192.168.0.0/24
```

## Related Documentation

- [Home Server Documentation](HOME-SERVER.md)
- [Infrastructure Architecture](../ARCHITECTURE.md)
- [OpenBao Secrets Management](../OPENBAO-SECRETS.md)

---

**Last Updated**: 2026-12-26  
**Maintained by**: Infrastructure Team


---

# Gitea Native Migration (2026-12-26)

Migrated Gitea + Actions runner from newvm (Docker) to this Pi as **native binaries** — no Docker daemon for the core stack. CI job execution uses **rootless Podman** (Docker-compatible socket).

## Architecture

| Component | Implementation | Port | systemd unit |
|---|---|---|---|
| Gitea 1.24.7 | native arm64 binary `/usr/local/bin/gitea` | 3000 (HTTP), 2222 (built-in SSH) | `gitea.service` (User=gitea) |
| PostgreSQL 17 | native (Ubuntu package) | 5432 (127.0.0.1 only) | `postgresql.service` |
| nginx | native (Ubuntu package) | 8081 → proxy 127.0.0.1:3000 | `nginx.service` |
| act_runner v0.6.1 | native arm64 binary | — (polls Gitea) | `gitea-runner.service` (User=git_runner) |
| Podman 5.4.2 rootless | CI job containers via unix socket | socket `/run/user/995/podman/podman.sock` | user unit `podman.socket` (git_runner, lingered) |
| cloudflared 2026.12.2 | binary installed; **tunnel NOT yet created** (creds blocker) | — | not enabled |

## Data Layout

- Gitea data dir: `/var/lib/gitea/` (owner `gitea:gitea`, 750) — repos under `git/repositories`, config `app.ini` (600)
- DB credentials env: `/etc/gitea-db.env` (root:root 600) → `EnvironmentFile=` in unit (mirrors prod container's env-override mechanism)
- Runner identity + config: `/home/git_runner/runner-conf/` (`.runner` JSON + `config.yaml`)
- Runner cache/workdirs: `/home/git_runner/.cache/actcache`

## Database Migration (newvm → Pi)

- Source: `iacgenie_postgres` container on newvm, `pg_dump -U gitea -d gitea` (plain SQL, 1.6 MB)
- Restored into native PG17 with 0 errors; parity verified: 2 repositories, 1 user
- Role `gitea` password = production value extracted from container env (OpenBao tokens were stale — see security note below)

## Critical Pitfalls Encountered

1. **`PASSWD` not `PASSWORD`**: Gitea 1.24 ini struct expects `PASSWD` in `[database]`. The legacy app.ini used `PASSWORD` (masked in prod by the container's `GITEA__database__PASSWORD` env override). Native install hit auth failures until the section was rewritten with `PASSWD`. Keep BOTH: app.ini `PASSWD` + `/etc/gitea-db.env` override.
2. **act_runner `-c` flag = config FILE path**, not directory: `daemon -c /home/git_runner/runner-conf/config.yaml` with `WorkingDirectory=/home/git_runner/runner-conf` (so `.runner` is found).
3. **Rootless podman cwd trap**: running podman as git_runner from a dir it can't read (e.g. /home/mkanavi) → "cannot chdir" errors. Always `cd /home/git_runner` or set WorkingDirectory in the unit.
4. **sudo `~` expansion**: `sudo -u user mkdir ~/.config/...` expands `~` as the INVOKING user's home before sudo runs. Use absolute paths.
5. **OpenBao token cascade failure**: all tokens (bash_profile + init_keys.json) rejected post-unseal — live extraction from running container env used instead. **User action needed: rotate/regenerate OpenBao tokens.**

## Runner Labels

```yaml
labels:
  - "prod-vm:host"
  - "ubuntu-latest:docker://docker.gitea.com/runner-images:ubuntu-latest"
  - "ubuntu-24.04:docker://docker.gitea.com/runner-images:ubuntu-24.04"
  - "ubuntu-22.04:docker://docker.gitea.com/runner-images:ubuntu-22.04"
```

E2E proven 2026-12-26: `migration-test` repo workflow ran green through rootless Podman (job 57, 366 s incl. one-time 2.05 GB image pull).

## Cutover Status: COMPLETE (2026-12-26)

1. ✅ Tunnel `raspberry-pi` (id `4b14c4ed-b674-49b2-bef2-5a2a4a3c748c`) created via fresh cert.pem (`cloudflared tunnel login`); creds + config + systemd deployed on Pi; 4 QUIC connections registered
2. ✅ DNS: explicit CNAME `gitea.iacgenie.com` → `4b14c4ed-….cfargotunnel.com` (record id `4d62712061b1661ec69834d10fa17ee3`); overrides wildcard `*.iacgenie.com`. **Rollback: delete that record** (falls back to wildcard → old tunnel)
3. ✅ Mac `~/.ssh/config`: `Host gitea gitea.iacgenie.com` → direct `192.168.0.103:2222`, **`User gitea`** (built-in server rejects `git`), `IdentityFile ~/.ssh/id_ed25519_iacgenie` (the `mac-dev` key in Gitea DB)
4. ✅ Backend: no GITEA_URL/GITEA_TOKEN was ever configured — nothing to change (client degrades gracefully)
5. ✅ Old runner on newvm: stopped + disabled. Old `iacgenie_gitea` container left running for 48 h soak rollback, then CLEANUP.C1 removes it + gitea DB + old ingress rule

### Post-cutover verification (2026-12-26 17:30 IST)
- All 5 services active + boot-enabled: gitea, postgresql, nginx, gitea-runner, cloudflared
- `https://gitea.iacgenie.com/` → 200 (served by Pi: tunnel connector linux_arm64 from Pi origin IP; old container logged 0 requests)
- Pi RAM: 731 MiB used of 7.7 GiB with full stack live
- git-over-SSH verified: `git ls-remote gitea:manjufkanavi/hisaab` → refs OK

## Verification Commands

```bash
ssh raspberry
systemctl status gitea postgresql nginx gitea-runner   # all active
curl -s http://127.0.0.1:3000/api/healthz              # {"status":"pass"}
curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8081/   # 200 via nginx
sudo -u postgres psql -d gitea -tAc 'select count(*) from repository;'  # 2
journalctl -u gitea-runner -n 20                       # runner polling
```


---

# OpenBao Native Migration (2026-12-26)

OpenBao (secrets manager) migrated from newvm Docker container to this Pi as a **native binary**.

## Architecture

| Component | Detail |
|---|---|
| Binary | `/usr/local/bin/openbao` (+ `bao` symlink) — built from source v2.6.0 tag, arm64, CGO |
| Service | `openbao.service` (User=openbao, Restart=always, boot-enabled) |
| Auto-unseal | `openbao-unseal.service` (oneshot, reads 2 of 3 shamir keys from init_keys.json) |
| Storage | Raft at `/var/lib/openbao/raft` |
| Config | `/var/lib/openbao/config/openbao.hcl` (listener 0.0.0.0:8200 — LAN-reachable for newvm consumers) |
| Init keys | `/var/lib/openbao/init_keys.json` (600, owner openbao) — root token + 3 unseal keys |
| KV | `secret/` mounted as KV v2; seeded: `secret/gitea` (db_password, username, dbname), `secret/gitea/smtp` |

## Why re-init instead of snapshot restore

Newvm's OpenBao was crash-looping (container ran as UID 100, data owned by UID 1000 → permission denied).
After reviving it, ALL stored auth tokens were stale (cascade failure) and manual rekey is disabled in
raft integrated-snapshot mode; recovery mode didn't serve the rekey API. With user approval, the store
was re-initialized fresh on the Pi and secrets re-seeded manually. The old raft data remains on newvm at
`~/docker/iacgenie/openbao_raft/` (unreadable without the old master key — kept as inert backup).

## Consumer integration (newvm)

- `docker-compose.base.yml` + `docker-compose.yml`: openbao service removed, `OPENBAO_ADDR` → `http://192.168.0.103:8200`
- `~/.bash_profile`: BAO_ADDR/VAULT_ADDR/OPENBAO_ADDR → Pi, fresh root token + unseal keys, BAO_TOKEN/VAULT_TOKEN exported
- `bao status` / `bao kv list secret/` verified working from newvm against the Pi
- Note: `STATE_ENCRYPTION_ENABLED=false` — state-encryption consumers dormant; AppRole injector configs never existed on newvm, so no consumer breakage

## Pitfalls learned

1. **No prebuilt arm64 binary exists** for OpenBao releases — must build from source (`go build ./`, Go 1.24+ on Pi, ~4-5 min cold / ~20s cached)
2. **Version string matters**: `fullVersion` in `version/version_base.go` feeds KV mount version parsing; a malformed string (e.g. `vv2.6.0` from double-v ldflags) breaks `sys/mounts` with HTTP 500. Patch the source constant, don't fight ldflags (`Version` var is function-initialized → `-X` can't override it)
3. **Raw bolt-file copy of a running raft node does not transplant** — fresh instance reports "not initialized" (raft log/index won't reconcile). Only integrated snapshots move data between instances
4. Init response keys are `keys_base64` (not `keys_b64`)
5. Auto-unseal script must be owned by the service user (root:700 → EXEC permission denied under User=openbao)

## Verification

```bash
ssh raspberry
systemctl status openbao openbao-unseal     # both active
curl -s http://127.0.0.1:8200/v1/sys/seal-status | grep sealed   # false
sudo -u openbao bao kv list secret/          # gitea, gitea/
# reboot test passed: all services auto-start, openbao auto-unseals
```
