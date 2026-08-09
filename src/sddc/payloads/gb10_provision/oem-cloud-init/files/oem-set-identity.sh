#!/bin/bash
# First-boot-safe device identity (no curtin, no /target - operates on the LIVE
# installed system). Written to /usr/local/sbin by the OEM seed's write_files
# and run from its runcmd on first boot.
#
# The PIN is a HARD function of the Dell Service Tag: the last 4 digits of its
# Express Service Code (int(tag, 36) % 10000) - the SAME formula
# meeting-scribe's appliance_pin() uses (verified by a cross-language test).
# Those 4 digits are the tail of the EX number on the chassis sticker
# (ST 33CXM94 -> EX 6733469416 -> PIN 9416), so the operator can read it off
# the box. This script:
# 1. caches the Service Tag so meeting-scribe derives the identical PIN,
# 2. sets the delladmin OS password = DellMeetingAdmin<pin> (== web UI),
# 3. enables SSH password auth for delladmin.
# Result: one credential for both the web UI and `ssh delladmin@<ip>`.
#
# Differs from the retired installer set-identity.sh: that one ran in the
# curtin live installer and wrote into the /target mount via `curtin
# in-target`. Here we run on the booted system, so we write directly to / and
# call `chpasswd` locally.
set -euo pipefail

TAG=$(tr -d '[:space:]' < /sys/class/dmi/id/product_serial 2>/dev/null || true)
case "$(printf '%s' "$TAG" | tr 'A-Z' 'a-z')" in
    ""|"notspecified"|"systemserialnumber"|"tobefilledbyo.e.m."|"defaultstring"|"0123456789"|"none"|"0")
        TAG="" ;;
esac

if [ -n "$TAG" ]; then
    # Express Service Code = Service Tag in base-36. bash base#num needs the
    # letters lowercased (a-z = 10..35 for base 36).
    TL=$(printf '%s' "$TAG" | tr 'A-Z' 'a-z')
    PIN=$(printf '%04d' $(( 36#$TL % 10000 )))
    mkdir -p /etc/meeting-scribe
    printf '%s\n' "$TAG" > /etc/meeting-scribe/service-tag
else
    echo "WARNING: no Dell Service Tag readable - falling back to PIN 0000" >&2
    PIN="0000"
fi

PASS="DellMeetingAdmin${PIN}"
printf 'delladmin:%s\n' "$PASS" | chpasswd

mkdir -p /etc/ssh/sshd_config.d
cat > /etc/ssh/sshd_config.d/60-sddc-delladmin.conf <<'EOF'
# Enable password SSH for the delladmin support account. The password equals
# the web-UI admin password (DellMeetingAdmin<pin>), derived from the Dell
# Service Tag. Set during provisioning by oem-set-identity.sh.
PasswordAuthentication yes
KbdInteractiveAuthentication yes
EOF
# socket-activated sshd picks up config on next accept; reload the running one too.
systemctl reload ssh.service 2>/dev/null || systemctl restart ssh.socket 2>/dev/null || true

echo "delladmin identity applied (tag=${TAG:-none}, pin=${PIN})"
