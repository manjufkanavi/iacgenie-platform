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
