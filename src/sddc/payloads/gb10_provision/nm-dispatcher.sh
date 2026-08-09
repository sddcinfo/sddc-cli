#!/bin/sh
# gb10-provision NetworkManager dispatcher hook.
#
# Installed by `sddc gb10 serve up` to /etc/NetworkManager/dispatcher.d/
# 90-gb10-provision (and removed by `serve down`). __IFACE__ is substituted
# with the resolved provisioning interface at install time.
#
# Purpose: the provisioning pods bind a concrete LAN IP (for isolation - plain
# HTTP/DHCP must not leak onto the WiFi AP or WAN), discovered once at pod start
# by their lan-setup initContainer. If the iface's IPv4 changes while the server
# is up, roll the pods so a fresh initContainer rebinds to the new address. This
# is event-driven (NM invokes us) - no polling, no daemon.
#
# Scope: convergence BETWEEN provisioning sessions. A mid-install lease flip is
# out of scope (the in-flight target re-PXEs).
#
# NM calls: $1 = interface, $2 = action.
IFACE="__IFACE__"
[ "$1" = "$IFACE" ] || exit 0
case "$2" in
    up|dhcp4-change|dhcp6-change) ;;
    *) exit 0 ;;
esac

export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
KUBECTL=/usr/local/bin/kubectl
NS=gb10-provision
STATE=/run/sddc-gb10-provision-lan-ip

# Only act when the stack is actually deployed.
"$KUBECTL" get ns "$NS" >/dev/null 2>&1 || exit 0

CUR=$(ip -4 -o addr show dev "$IFACE" 2>/dev/null | sed -n 's#.*inet \([0-9.]*\)/.*#\1#p' | head -1)
[ -n "$CUR" ] || exit 0   # no IPv4 yet (e.g. mid-renew) - a later event will fire
LAST=$(cat "$STATE" 2>/dev/null || echo "")

# Only roll on a genuine change. An empty LAST means first observation after a
# boot/install - the pods already bound the right IP at start, so just record it
# without a needless restart.
if [ -n "$LAST" ] && [ "$CUR" != "$LAST" ]; then
    logger -t gb10-provision-dispatcher "iface $IFACE IPv4 '$LAST' -> '$CUR'; rolling gb10-provision pods to rebind"
    "$KUBECTL" -n "$NS" rollout restart deploy >/dev/null 2>&1 || true
fi
printf '%s' "$CUR" > "$STATE"
