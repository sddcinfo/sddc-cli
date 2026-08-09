#!/bin/bash
# Derive the device identity from the Dell Service Tag and apply it to the
# freshly-installed system. Run from autoinstall late-commands in the LIVE
# installer (root); the target rootfs is mounted at $1 (default /target).
#
# The PIN is a HARD function of the Dell Service Tag: the last 4 digits of its
# Express Service Code (int(tag, 36) % 10000) - the SAME formula
# meeting-scribe's appliance_pin() uses (verified by a cross-language test).
# Those 4 digits are printed on the sticker as the tail of the EX number
# (ST 33CXM94 → EX 6733469416 → PIN 9416), so the operator can read it off
# the box. This script:
# 1. caches the Service Tag so meeting-scribe derives the identical PIN,
# 2. sets the delladmin OS password = DellMeetingAdmin<pin> (== web UI),
# 3. enables SSH password auth.
# Result: one credential for both the web UI and `ssh delladmin@<ip>`.
set -euo pipefail
TARGET="${1:-/target}"

clean_tag() {
    # Strip whitespace; blank out known placeholders so we never derive a PIN
    # from a templated DMI value.
    local t
    t=$(printf '%s' "$1" | tr -d '[:space:]')
    case "$(printf '%s' "$t" | tr 'A-Z' 'a-z')" in
        ""|"notspecified"|"systemserialnumber"|"tobefilledbyo.e.m."|"defaultstring"|"0123456789"|"none"|"0")
            printf '' ;;
        *) printf '%s' "$t" ;;
    esac
}

TAG=$(clean_tag "$(cat /sys/class/dmi/id/product_serial 2>/dev/null || true)")
# Some GB10 units leave the system serial blank but carry the real Service Tag
# in the baseboard serial, Dell-encoded as /<servicetag>/<mfg-data>/ (e.g.
# /2WJVCD4/TWCMT005AF0038/). Recover the first field so the PIN still matches
# the chassis sticker instead of falling back to 0000.
if [ -z "$TAG" ]; then
    BOARD=$(cat /sys/class/dmi/id/board_serial 2>/dev/null || true)
    case "$BOARD" in
        */*) TAG=$(clean_tag "$(printf '%s' "$BOARD" | cut -d/ -f2)") ;;
    esac
fi

if [ -n "$TAG" ]; then
    # Express Service Code = Service Tag in base-36. bash base#num needs the
    # letters lowercased (a-z = 10..35 for base 36).
    TL=$(printf '%s' "$TAG" | tr 'A-Z' 'a-z')
    PIN=$(printf '%04d' $(( 36#$TL % 10000 )))
    mkdir -p "$TARGET/etc/meeting-scribe"
    printf '%s\n' "$TAG" > "$TARGET/etc/meeting-scribe/service-tag"
else
    echo "WARNING: no Dell Service Tag readable - falling back to PIN 0000" >&2
    PIN="0000"
fi

PASS="DellMeetingAdmin${PIN}"
printf 'delladmin:%s\n' "$PASS" | curtin in-target --target="$TARGET" -- chpasswd

mkdir -p "$TARGET/etc/ssh/sshd_config.d"
cat > "$TARGET/etc/ssh/sshd_config.d/60-sddc-delladmin.conf" <<'EOF'
# Enable password SSH for the delladmin support account. The password equals
# the web-UI admin password (DellMeetingAdmin<pin>), derived from the Dell
# Service Tag. Set during provisioning by set-identity.sh.
PasswordAuthentication yes
KbdInteractiveAuthentication yes
EOF

echo "delladmin identity applied (tag=${TAG:-none}, pin=${PIN})"
