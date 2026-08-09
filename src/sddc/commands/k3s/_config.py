"""k3s server config generation (/etc/rancher/k3s/config.yaml).

Split out of ``_core`` (file-size ceiling); re-exported there so existing
``from ._core import ...`` call sites keep working.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import click

from sddc.commands.k3s._kubeconfig import _KUBECONFIG_GROUP

_K3S_CONFIG_PATH = Path("/etc/rancher/k3s/config.yaml")

# Use CIDRs that don't conflict with the GB10 WiFi AP (10.42.0.0/24 = meeting-scribe AP).
# The service-cidr (10.96.0.0/12) hosts the STATIC ClusterIP pins in
# ``registry.py``: the charts pin backend Services in the KEP-3070 lower band
# (10.96.0.0/24) and every host caller dials those constants, so there is no
# resolve-and-mirror step anywhere.
# Traefik (k3s's bundled ingress controller) AND servicelb (klipper LoadBalancer)
# are BOTH disabled: nothing routes through k3s ingress - backends are reached by
# pinned ClusterIP directly from the host app, there are no Ingress resources, and the
# host services bind real host ports directly (:443 app, :80 captive, :4443
# net_daemon). servicelb is the critical one: its svclb daemonset claims host
# ports for LoadBalancer services and DNAT-hijacks :443/:80 to traefik, which
# silently steals meeting-scribe's admin HTTPS + captive portal (the pod then
# falls back to a unix socket and the box looks "up" but serves a Go 404 +
# traefik's ephemeral cert). Disabling both keeps the host ports free.
# Pin the node IP to the always-on GB10 AP gateway instead of letting k3s
# auto-detect it. k3s picks its node IP from the interface that owns the default
# route; on the GB10 that route comes from the Wi-Fi STA uplink, which only
# associates ~60s into boot. Until it does, k3s crash-loops every 5s with
# "no default routes found in /proc/net/route" (~11 restarts, ~65s of boot on a
# cold start). The AP gateway (10.42.0.1, the meeting-scribe AP this box always
# serves) is brought up early by gb10-hotspot.service and never depends on the
# flaky uplink, so pinning it lets k3s start on the first try.
_K3S_NODE_IP = "10.42.0.1"

_K3S_CONFIG_YAML = f"""\
cluster-cidr: "10.244.0.0/16"
service-cidr: "10.96.0.0/12"
write-kubeconfig-mode: "0640"
write-kubeconfig-group: "{_KUBECONFIG_GROUP}"
disable:
  - traefik
  - servicelb
node-ip: "{_K3S_NODE_IP}"
"""


def _read_live_config() -> str:
    """The on-disk /etc/rancher/k3s/config.yaml text (empty string if absent)."""
    return subprocess.run(["sudo", "cat", str(_K3S_CONFIG_PATH)], capture_output=True, text=True, check=False).stdout


def _read_pinned_line(prefix: str) -> str | None:
    """Return a ``<key>:`` line pinned in the live config.yaml, if any.

    Some keys are box-specific (``node-name`` decouples k3s identity from the
    OS hostname; ``flannel-iface`` is a per-box interface name), so the base
    template does not carry them: config generation preserves whatever is
    already pinned on disk rather than stripping it on the next reconcile.
    Returns None on a fresh box.
    """
    for line in _read_live_config().splitlines():
        if line.startswith(prefix):
            return line.strip()
    return None


def _detect_ap_iface() -> str | None:
    """The interface that owns the pinned node IP (the AP gateway), or None."""
    try:
        out = subprocess.run(["ip", "-o", "-4", "addr", "show"], capture_output=True, text=True, timeout=5, check=False)
    except OSError, subprocess.SubprocessError:
        return None
    for line in out.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[2] == "inet" and parts[3].split("/")[0] == _K3S_NODE_IP:
            return parts[1]
    return None


def _flannel_iface_line() -> str | None:
    """The ``flannel-iface:`` pin: live-detected from the AP IP, else carried
    forward from disk.

    node-ip alone is NOT enough: flannel runs its own interface detection off
    the DEFAULT ROUTE, independent of the pinned node IP. With no WAN uplink at
    boot (the STA not yet associated, no ethernet), flannel exits with "unable
    to find default route" and k3s crash-loops until a route appears (252
    restarts over 44 minutes on 2026-07-10, which starved the boot-mode unit
    and every helm call). The AP interface is up early, carries the static
    10.42.0.1, and never depends on the uplink, so it is the boot-stable pin.
    """
    iface = _detect_ap_iface()
    if iface:
        return f'flannel-iface: "{iface}"'
    return _read_pinned_line("flannel-iface:")


def _build_k3s_config(profile: str = "gb10") -> str:
    """Desired /etc/rancher/k3s/config.yaml for this box.

    Only the ``gb10`` profile has a CLI-owned desired config: the base policy
    (CIDRs, disabled traefik/servicelb, kubeconfig perms, the pinned AP-gateway
    node-ip) is universal across GB10 appliances, and per-box pins (``node-name``,
    ``flannel-iface``) are derived or carried forward (see :func:`_read_pinned_line`).

    Every other profile is ASSERT-ONLY (see :func:`reconcile_k3s_config`): that
    box's k3s was installed and tuned outside this CLI (amd-gaming keeps traefik +
    servicelb ON and uses a different service CIDR), so there is no template to
    impose. The desired config for those profiles is defined as whatever is
    already on disk, which keeps any desired-vs-live diff drift-free.
    """
    if profile != "gb10":
        return _read_live_config()
    config = _K3S_CONFIG_YAML
    for extra in (_read_pinned_line("node-name:"), _flannel_iface_line()):
        if extra:
            config = f"{config}{extra}\n"
    return config


def _write_k3s_config() -> None:
    """Write /etc/rancher/k3s/config.yaml before k3s installation.

    Sets pod/service CIDRs that don't overlap with the GB10 WiFi AP (10.42.0.0/24).
    """
    import tempfile

    tmp = Path(tempfile.mktemp(suffix=".yaml"))
    tmp.write_text(_build_k3s_config())
    subprocess.run(
        ["sudo", "mkdir", "-p", "/etc/rancher/k3s"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["sudo", "cp", str(tmp), str(_K3S_CONFIG_PATH)],
        check=True,
        capture_output=True,
    )
    tmp.unlink(missing_ok=True)


def reconcile_k3s_config(profile: str = "gb10") -> bool:
    """Converge /etc/rancher/k3s/config.yaml to the desired content; return True if changed.

    GB10 profile (convergent): the install step is idempotent-SKIP when k3s is
    already active, which means config added AFTER the original install (e.g. a
    new ``disable:`` entry) would never reach an existing box - exactly how
    traefik/servicelb survived on a box installed by an older CLI. Calling this
    on every install run makes the config convergent: if it drifted, rewrite it
    and restart k3s so k3s removes the now-disabled addons (traefik HelmChart +
    svclb daemonset) and frees the host ports. No-op (no restart) when already
    current, so steady-state re-runs are cheap.

    Any other profile (ASSERT-ONLY): read the live config and report whether it
    matches the GB10 template, but NEVER rewrite it or restart k3s. Rewriting
    amd-gaming's config with the GB10 template would take its cluster (and
    splatfarm) down: node-ip 10.42.0.1 does not exist there, and removing
    servicelb kills splatfarm's LoadBalancer exposure. A difference from the GB10
    template is expected on those boxes, so the drift is informational only and
    the function makes no change (returns False).
    """
    current = _read_live_config()
    if profile != "gb10":
        drift = current.strip() != _build_k3s_config("gb10").strip()
        if drift:
            click.echo(
                f"  k3s config ({profile} profile): live config differs from the GB10 template "
                "(expected on this box) - assert-only, leaving it untouched."
            )
        else:
            click.echo(f"  k3s config ({profile} profile): matches the GB10 template - assert-only, no change.")
        return False
    if current.strip() == _build_k3s_config(profile).strip():
        return False
    _write_k3s_config()
    # Restart so k3s reconciles addons against the new disable list (it uninstalls
    # disabled addons that were previously deployed).
    subprocess.run(["sudo", "systemctl", "restart", "k3s"], capture_output=True, text=True, check=False, timeout=120)
    return True
