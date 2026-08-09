#!/bin/bash
# OEM-seed late hook (recovered + adapted from the retired build-customer-iso
# flow at git tag c5a2238).
#
# In the k3s PXE flow the canonical install path is subiquity autoinstall
# driven by user-data.yaml.j2's `late-commands:` - those install
# sddc-onboard.service and run the sddc-cli bootstrap directly. This script is
# retained for the alternate OEM-seed path (where Dell's recovery installer
# copies a NoCloud seed to /var/lib/cloud/seed/nocloud/ on the target). It is
# staged for completeness and forward compatibility; it is a safe no-op when
# the autoinstall path already did the work.
set -euo pipefail

# Retry a network-touching command across transient drops on a flaky uplink.
retry() { n=0; until "$@"; do n=$((n+1)); [ "$n" -ge 5 ] && return 1; echo "retry $n: $*" >&2; sleep $((n*3)); done; }

SEED_DIR="${1:-/var/lib/cloud/seed/nocloud}"

# Resolve the provisioning server dynamically - never baked. Order: explicit env
# → already-persisted file → the boot cmdline's url= (set by grub's
# ${net_default_server}). Persist it so first-boot units reach the same host.
SERVER="${SDDC_PROVISIONING_SERVER:-}"
if [ -z "$SERVER" ] && [ -r /etc/sddc-provisioning-server ]; then
    SERVER="$(cat /etc/sddc-provisioning-server)"
fi
if [ -z "$SERVER" ]; then
    _host=$(sed -n 's#.*url=http://\([^/ ]*\).*#\1#p' /proc/cmdline | head -1)
    [ -n "$_host" ] && SERVER="http://$_host"
fi
if [ -n "$SERVER" ]; then
    printf '%s\n' "$SERVER" > /etc/sddc-provisioning-server
fi

if [ -f /var/lib/sddc-onboard/done ]; then
    echo "oem-iso-cfg: onboard already complete - nothing to do."
    exit 0
fi

mkdir -p "$SEED_DIR"
# Retry before giving up so a transient drop is not silently swallowed; the seed
# stays best-effort (the subiquity autoinstall path is the canonical one).
retry curl -fsSL "$SERVER/cloud-init/user-data" -o "$SEED_DIR/user-data" \
    || echo "oem-iso-cfg: WARN could not fetch user-data from $SERVER" >&2
retry curl -fsSL "$SERVER/cloud-init/meta-data" -o "$SEED_DIR/meta-data" \
    || echo "oem-iso-cfg: WARN could not fetch meta-data from $SERVER" >&2
echo "oem-iso-cfg: seeded NoCloud datasource from $SERVER into $SEED_DIR"
