#!/usr/bin/env bash
# Install the Cloudflare client needed for remote support:
#   - cloudflared  (the connector; every box)
# The Zero Trust WARP client (cloudflare-warp) is intentionally NOT installed:
# the appliance uses wgcf WARP for egress (kernel WireGuard, routes AP clients),
# not the userspace warp-cli client. Idempotent: skips what is already present.
# Needs sudo + network.
set -euo pipefail

codename="$(lsb_release -cs 2>/dev/null || echo bookworm)"

install_cloudflared() {
    if command -v cloudflared >/dev/null 2>&1; then
        echo "cloudflared: present ($(command -v cloudflared))"; return
    fi
    echo "cloudflared: installing ..."
    sudo mkdir -p --mode=0755 /usr/share/keyrings
    curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg \
        | sudo tee /usr/share/keyrings/cloudflare-main.gpg >/dev/null
    echo "deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared ${codename} main" \
        | sudo tee /etc/apt/sources.list.d/cloudflared.list >/dev/null
    sudo apt-get update -qq
    sudo apt-get install -y cloudflared
}

install_cloudflared
echo "done."
