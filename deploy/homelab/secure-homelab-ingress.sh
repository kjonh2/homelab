#!/usr/bin/env bash
set -euo pipefail

if [[ ${EUID:-$(id -u)} -ne 0 ]]; then
  echo "Run this script as root." >&2
  exit 1
fi

python3 - <<'PY'
from pathlib import Path
from datetime import datetime, timezone
import os
import shutil

stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
targets = (
    (Path("/etc/ufw/after.rules"), "ufw-user-forward"),
    (Path("/etc/ufw/after6.rules"), "ufw6-user-forward"),
)
tag = "# IKU Docker ingress: allow web and Portainer only from Tailscale before UFW forwarding."
rules = (
    tag + "\n"
    "-A DOCKER-USER -i tailscale0 -p tcp -m multiport --dports 80,443,9443,8000,8006 -j ACCEPT\n"
    "-A DOCKER-USER -p tcp -m multiport --dports 9443,8000,8006 -j DROP\n"
)
previous_rules = (
    tag + "\n"
    "-A DOCKER-USER -i tailscale0 -p tcp -m multiport --dports 80,443,9443,8000 -j ACCEPT\n"
    "-A DOCKER-USER -p tcp -m multiport --dports 9443,8000 -j DROP\n"
)
old_tag = "# IKU Portainer: permit Tailscale, deny LAN/WAN on the UI and edge tunnel ports."
old_rules = (
    old_tag + "\n"
    "-A DOCKER-USER -i tailscale0 -p tcp -m multiport --dports 9443,8000 -j ACCEPT\n"
    "-A DOCKER-USER -p tcp -m multiport --dports 9443,8000 -j DROP\n"
)

for path, chain in targets:
    contents = path.read_text()
    marker = f"-A DOCKER-USER -j {chain}\n"
    if contents.count(marker) != 1:
        raise SystemExit(f"Expected one DOCKER-USER insertion point in {path}; refusing to edit")

    if tag in contents:
        if rules in contents:
            if contents.index(tag) < contents.index(marker):
                print(f"Already configured: {path}")
                continue
            contents = contents.replace(rules, "", 1)
        elif previous_rules in contents:
            contents = contents.replace(previous_rules, "", 1)
        else:
            raise SystemExit(f"Custom ingress rules differ from expected in {path}; refusing to edit")
    elif old_tag in contents:
        if old_rules not in contents:
            raise SystemExit(f"Old Portainer rules differ from expected in {path}; refusing to edit")
        contents = contents.replace(old_rules, "", 1)

    backup = path.with_name(f"{path.name}.before-iku-ingress-{stamp}.bak")
    shutil.copy2(path, backup)
    # Run before the generic forwarding hook so broad rules cannot reopen ports.
    updated = contents.replace(marker, rules + marker, 1)
    temp = path.with_suffix(path.suffix + ".iku-tmp")
    temp.write_text(updated)
    shutil.copystat(path, temp)
    os.replace(temp, path)
    print(f"Updated {path}; backup at {backup}")
PY

# Remove global host INPUT rules that exposed the legacy Nginx container over
# IPv6. Keep local IPv4 Docker access and add tailnet access explicitly.
python3 - <<'PY'
import re
import subprocess

for port in (80, 443):
    status = subprocess.run(["ufw", "status", "numbered"], check=True, text=True, capture_output=True).stdout
    patterns = (
        re.compile(rf"^\s*\[\s*\d+\]\s+{port}/tcp\s+ALLOW IN\s+Anywhere\s*$"),
        re.compile(rf"^\s*\[\s*\d+\]\s+{port}/tcp \(v6\)\s+ALLOW IN\s+Anywhere \(v6\)\s*$"),
    )
    if any(pattern.match(line) for pattern in patterns for line in status.splitlines()):
        subprocess.run(["ufw", "--force", "delete", "allow", f"{port}/tcp"], check=True)
        print(f"Removed global UFW input rule for TCP/{port}")

    status = subprocess.run(["ufw", "status", "numbered"], check=True, text=True, capture_output=True).stdout
    if f"{port}/tcp on tailscale0" not in status and f"{port}/tcp (v6) on tailscale0" not in status:
        subprocess.run(
            ["ufw", "allow", "in", "on", "tailscale0", "to", "any", "port", str(port), "proto", "tcp", "comment", "iku-proxy-tailnet"],
            check=True,
        )
        print(f"Added Tailscale-only UFW input rule for TCP/{port}")

# Remove stale public firewall openings only when no process is listening.
listeners = subprocess.run(["ss", "-lntu"], check=True, text=True, capture_output=True).stdout
status = subprocess.run(["ufw", "status", "numbered"], check=True, text=True, capture_output=True).stdout

def has_listener(port):
    for line in listeners.splitlines():
        fields = line.split()
        if len(fields) > 4 and fields[4].rsplit(":", 1)[-1] == str(port):
            return True
    return False

def has_global_rule(port, protocol, action):
    patterns = (
        re.compile(rf"^\s*\[\s*\d+\]\s+{port}/{protocol}\s+{action}\s+IN\s+Anywhere(?:\s|$)"),
        re.compile(rf"^\s*\[\s*\d+\]\s+{port}/{protocol} \(v6\)\s+{action}\s+IN\s+Anywhere \(v6\)(?:\s|$)"),
    )
    return any(pattern.match(line) for pattern in patterns for line in status.splitlines())

for port, protocol, action, _verb, rule in (
    (22, "tcp", "LIMIT", "limit", ["limit", "22/tcp"]),
    (53317, "tcp", "ALLOW", "allow", ["allow", "53317/tcp"]),
    (53317, "udp", "ALLOW", "allow", ["allow", "53317/udp"]),
):
    if not has_listener(port) and has_global_rule(port, protocol, action):
        subprocess.run(["ufw", "--force", "delete", *rule], check=True)
        print(f"Removed unused global UFW rule for {protocol.upper()}/{port}")
PY

iptables-restore --test < /etc/ufw/after.rules
ip6tables-restore --test < /etc/ufw/after6.rules
ufw reload

iptables -C DOCKER-USER -i tailscale0 -p tcp -m multiport --dports 80,443,9443,8000,8006 -j ACCEPT
iptables -C DOCKER-USER -p tcp -m multiport --dports 9443,8000,8006 -j DROP
ip6tables -C DOCKER-USER -i tailscale0 -p tcp -m multiport --dports 80,443,9443,8000,8006 -j ACCEPT
ip6tables -C DOCKER-USER -p tcp -m multiport --dports 9443,8000,8006 -j DROP

echo "Homelab web proxy (80/443) and Portainer (9443/8006) are reachable through Tailscale; direct public web ingress is blocked."
