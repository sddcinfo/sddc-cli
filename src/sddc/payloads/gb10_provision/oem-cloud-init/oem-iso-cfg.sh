#!/bin/bash
# oem-iso-cfg.sh - overrides Dell's stock /cdrom/oemdata/oem-iso-cfg.sh.
#
# Invoked by Dell's /ai/preseed.sh as a curtin late-command in the target
# chroot when the kernel cmdline contains `oem-iso-cfg`. Our build adds
# that arg to every Dell install menuentry.
#
# Two responsibilities:
#
# 1. Copy our cloud-init seed (/cdrom/oemdata/cloud-init/{cfg.d,seed}/) to
# the right places on the target system so cloud-init reads our user-
# data on first boot (this is THE thing - without it, no delldemo user
# gets created). This is the canonical OOBE-bypass mechanism per
# NVIDIA's "DGX Spark Custom Installation with Cloud-Init" Section 12.
#
# 2. Best-effort install of any Dell OEM packages from /cdrom/oemdata/debs.
# Dell's stock script hard-fails here in the offline DGX Spark recovery
# ISO because dell-dgx-wallpaper requires GNOME deps not in /pool, and
# dgx-oobe-customize requires dgx-oobe. We tolerate failure with `||
# true` so the install completes - the headless DGX OS doesn't need
# desktop wallpapers.
set -uo pipefail
exec > >(tee -a /var/log/oem-iso-cfg.log) 2>&1
echo "[oem] $(date -Iseconds) oem-iso-cfg.sh starting (sddc override)"

# ── 1. Cloud-init seed copy (the load-bearing step) ──────────────
SRC_CC=/cdrom/oemdata/cloud-init
if [ -d "$SRC_CC" ]; then
  echo "[oem] copying cloud-init seed from $SRC_CC"
  # This script runs with `set +e` (no errexit) so the best-effort deb section
  # below can tolerate failures. The seed copy is the load-bearing step though,
  # so fail loud (non-zero exit aborts the curtin late-command) rather than
  # leaving a box with no delldemo user and an install that "succeeded".
  if [ -d "$SRC_CC/cfg.d" ]; then
    mkdir -p /etc/cloud/cloud.cfg.d || { echo "[oem] FATAL: mkdir /etc/cloud/cloud.cfg.d failed"; exit 1; }
    cp -av "$SRC_CC/cfg.d/." /etc/cloud/cloud.cfg.d/ || { echo "[oem] FATAL: cfg.d seed copy failed"; exit 1; }
  fi
  if [ -d "$SRC_CC/seed" ]; then
    mkdir -p /var/lib/cloud/seed/nocloud || { echo "[oem] FATAL: mkdir nocloud seed dir failed"; exit 1; }
    cp -av "$SRC_CC/seed/." /var/lib/cloud/seed/nocloud/ || { echo "[oem] FATAL: nocloud seed copy failed"; exit 1; }
  fi
  echo "[oem] cloud-init seed copy done"
else
  echo "[oem] WARN: $SRC_CC missing - no cloud-init seed copied. The first" \
       "boot will not create the delldemo user."
fi

# ── 1b. Persist the provisioning server (dynamic - no baked IP) ──────────────
# grub built the kernel cmdline as url=http://<server>/dgx.iso from its own
# ${net_default_server} (the host we PXE-booted from). We run here as a curtin
# late-command in the installer, so /proc/cmdline still carries that url=. First
# boot won't, so recover the server NOW and persist it to the target - the
# first-boot bootstrap/onboard then reach the SAME host we booted from,
# whatever its current lease is. No DHCP reservation, no baked address.
SERVER_HOST=$(sed -n 's#.*url=http://\([^/ ]*\).*#\1#p' /proc/cmdline | head -1)
if [ -n "$SERVER_HOST" ]; then
  printf 'http://%s\n' "$SERVER_HOST" > /etc/sddc-provisioning-server
  echo "[oem] provisioning server persisted: http://$SERVER_HOST"
else
  echo "[oem] WARN: no url= on /proc/cmdline - /etc/sddc-provisioning-server not written;" \
       "first-boot bootstrap will fail unless SDDC_PROVISIONING_SERVER is set."
fi

# ── 2. Dell OEM debs (best-effort) ──────────────────────────────
# Dell's stock flow assumes GNOME is in the install pool - it isn't on the
# headless DGX OS recovery ISO. We try the install but never fail the
# overall install because of it.
OEM_DEB_SRC=/cdrom/oemdata/debs
if ls "$OEM_DEB_SRC"/*.deb >/dev/null 2>&1; then
  echo "[oem] best-effort install from $OEM_DEB_SRC"
  APT_DIR="$(mktemp -d /tmp/oem-apt-XXXXXX)"
  APT_ARCH="$(dpkg --print-architecture)"
  mkdir -p "$APT_DIR/lists" "$APT_DIR/cache" "$APT_DIR/state"
  cp -a "$OEM_DEB_SRC"/. "$APT_DIR/debs"
  cd "$APT_DIR/"
  dpkg-scanpackages debs /dev/null > "$APT_DIR/Packages" 2>/dev/null || true
  echo "deb [trusted=yes] file:$APT_DIR ./" > "$APT_DIR/oemrepo.list"
  PKGLIST=$(for deb in "$APT_DIR"/debs/*.deb; do dpkg -f "$deb" Package; done | xargs)
  echo "[oem] candidate packages: $PKGLIST"

  apt-get update \
      -o Dir::Etc::sourcelist="$APT_DIR/oemrepo.list" \
      -o Dir::Etc::sourceparts="-" \
      -o Dir::State="$APT_DIR/state" \
      -o Dir::Cache="$APT_DIR/cache" \
      -o Dir::State::Lists="$APT_DIR/lists" \
      -o APT::Architecture="$APT_ARCH" || true

  # || true: dell-dgx-wallpaper / dgx-oobe-customize have GNOME/dgx-oobe
  # dependencies that aren't in the offline /pool - failure is expected
  # and harmless for headless installs.
  echo "$PKGLIST" | xargs -r apt-get install -y --allow-downgrades \
      -o Dir::Etc::sourcelist="$APT_DIR/oemrepo.list" \
      -o Dir::Etc::sourceparts="-" \
      -o Dir::State="$APT_DIR/state" \
      -o Dir::Cache="$APT_DIR/cache" \
      -o Dir::State::Lists="$APT_DIR/lists" \
      -o APT::Architecture="$APT_ARCH" || \
      echo "[oem] OEM deb install failed (expected on headless DGX OS); continuing"

  rm -rf "$APT_DIR"
else
  echo "[oem] no OEM debs in $OEM_DEB_SRC - skipping"
fi

echo "[oem] $(date -Iseconds) oem-iso-cfg.sh done OK"
exit 0
