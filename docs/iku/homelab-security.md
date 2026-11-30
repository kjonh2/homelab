# Homelab network security

## Android session data is excluded from backup

The Iku app keeps its Drisa gateway token in `drisa_voice.xml` and the Iku access/refresh session in `iku_auth_session.xml`; both values are encrypted with Android Keystore keys. The modern Android manifest keeps backup enabled for ordinary app data but excludes these two preference files from cloud backup and device-to-device transfer using `data_extraction_rules.xml`. `backup_rules.xml` applies the same exclusions to Android 11 and earlier. This avoids transferring ciphertext that cannot be decrypted on the destination device and avoids retaining session material in app backups. The rules were XML-validated and the modern debug unit-test/APK build passed on 2026-11-30. This follows Android's documented `<exclude domain="sharedpref" path="..."/>` rules for each backup mode ([Android Auto Backup](https://developer.android.com/identity/data/autobackup)). The current APK remains a debug build and has not been installed on the Redmi because it is offline and ADB is unavailable.

## Docker ingress is private

On 2026-11-30, the homelab exposed the Portainer UI on TCP/9443 and its edge tunnel on TCP/8006 (`container:8000`) to every IPv4 and IPv6 interface. The UFW `DOCKER-USER` chain returned traffic from all RFC1918 LAN addresses before applying its default Docker deny rules, so the Docker-published ports were reachable from the local Wi-Fi despite UFW's default deny policy. The Nginx proxy also allowed TCP/80 and 443 globally; an external check reached its stock Nginx welcome page over IPv6.

The persistent UFW Docker chains allow the proxy and Portainer only when traffic arrives on `tailscale0`. Portainer's UI/edge ports 9443/8006 are dropped on every other interface; LAN IPv4 access to the web proxy remains available through the existing Docker private-network rule. These restrictions run before UFW's general forwarding hook so a later broad forwarding allow cannot reopen them. The global UFW input rules for proxy ports 80/443 were removed; access to those ports is allowed on Tailscale. The public site remains reachable through its Cloudflare Tunnel. The script also removes global UFW rules for TCP/22 and TCP/53317 when no process is listening there; Tailscale SSH continues to provide host administration.

Apply or re-apply from the repository root on the homelab:

```bash
sudo bash deploy/homelab/secure-homelab-ingress.sh
```

The script validates IPv4 and IPv6 firewall syntax, saves a timestamped copy of each rules file before first modification, removes global web rules and unused listener rules, adds tailnet access to the proxy, reloads UFW, and confirms the Docker rules are installed. If access must be restored for recovery, copy the saved `after.rules.*.bak` and `after6.rules.*.bak` files back to their original names, then restore the former global UFW rules with `sudo ufw allow 80/tcp` and `sudo ufw allow 443/tcp`. This reopens direct Internet access and is intended only for recovery.

### Verification on 2026-11-30

- Earlier checks reported that LAN access to TCP/9443 was blocked and local HTTP/80 remained reachable. Tailscale access to TCP/80, TCP/443, and TCP/9443 worked; Portainer's HTTPS `/api/status` returned HTTP 200.
- Earlier direct IPv6 checks reported TCP/22, TCP/80, TCP/443, and TCP/9443 blocked. Those checks did not prove TCP/8006 was filtered; its missing host-port rule was found and corrected below.
- The public site and portal still return HTTP 200 with `server: cloudflare` through the Cloudflare Tunnel.
- The Redmi was online on Tailscale during an earlier check, but at 06:11 Europe/Paris Tailscale reported it offline and `tailscale ping` timed out. It is not connected over ADB, so the app session and phone audio path remain unverified.

### Portainer Edge tunnel correction — 2026-11-30 06:34 Europe/Paris

A live ruleset audit found that Docker publishes the Portainer edge tunnel as host TCP/8006 → container TCP/8000. The earlier DOCKER-USER rules filtered 8000 but omitted the actual host port 8006, so the previous claim that 8006 was blocked off-tailnet was not supported by the active rules. Updated the persistent IPv4 and IPv6 rules to allow 8006 only on `tailscale0` and drop it on every other interface; retained the prior policy for 9443 and 8000. UFW reloaded successfully, and the active rules now match the persistent files.

Post-change checks: TCP/8006 timed out from the laptop's LAN address, connected from the laptop's Tailscale address, and timed out from the VPS to the homelab's global IPv6 address. Timestamped backups of both UFW rules files were created before editing. The ingress script was also corrected so it can rerun idempotently and parse its stale-rule cleanup list.

### Local device recheck — 2026-11-30 10:51 Europe/Paris

Windows currently enumerates only the internal Kingston NVMe and the 4 TB Seagate USB drive; Samsung serial `S4CZNF0N208699X` is absent. Tailscale reports the Redmi Note 11 offline. No disk was modified, no Android device was attached over ADB, and the real phone microphone/playback path remains unverified.
