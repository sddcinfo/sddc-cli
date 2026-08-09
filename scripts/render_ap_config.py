#!/usr/bin/env python3
"""Render a splatfarm AP profile's host files from the code (no hardware, no sudo).

The Wi-Fi AP is the one documented host boundary k8s/helm can't own, so it lives in host
systemd units managed by `sddc splatfarm ap`. On a box that runs sddc you'd just call
`sddc splatfarm ap create`; on a box WITHOUT sddc installed (e.g. amd-gaming today) this
script renders the exact same artifacts from the SAME builders, so what lands on the box
is byte-identical to the committed code - no drift, no hand-editing.

Usage:
  python scripts/render_ap_config.py <field|home> <hostapd|dnsmasq|ap-unit|dhcp-unit>

Pipe into the box, e.g.:
  python scripts/render_ap_config.py home hostapd | ssh amd-gaming 'sudo tee /etc/hostapd/splatfarm-home.conf'
"""

from __future__ import annotations

import sys

from sddc.commands.splatfarm import ap

_PROFILES = {"field": ap.FIELD_PROFILE, "home": ap.HOME_PROFILE}


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] not in _PROFILES:
        print(__doc__, file=sys.stderr)
        return 2
    profile = _PROFILES[argv[0]]
    kind = argv[1]
    if kind == "hostapd":
        sys.stdout.write(ap.build_hostapd_conf(profile.ssid, profile.default_band, owe=True, profile=profile))
    elif kind == "dnsmasq":
        sys.stdout.write(ap.build_dnsmasq_conf(profile))
    elif kind in ("ap-unit", "dhcp-unit"):
        ap_unit, dhcp_unit = ap.render_units(profile)
        sys.stdout.write(ap_unit if kind == "ap-unit" else dhcp_unit)
    else:
        print(f"unknown kind {kind!r}; expected hostapd|dnsmasq|ap-unit|dhcp-unit", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
