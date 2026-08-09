"""LAN interface, mode-detection, and direct-mode NM-profile helpers for
``sddc gb10 serve``.

Split out of ``gb10_serve.py`` to keep that module under the 1000-line hard
limit. Dependency order is one-directional: ``common ← net ← serve`` (this
module imports only from ``gb10_serve_common``, never from ``gb10_serve`` /
``gb10_serve_iso``).
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import click

from sddc.commands.gb10_serve_common import (
    _LAN_IP,
    _LAN_NM_PROFILE,
    _LAN_PREFIX,
    _PAYLOAD_DIR,
    _run,
)
from sddc.output import SddcError

# NetworkManager dispatcher hook that rolls the provisioning pods when the LAN
# iface's IPv4 changes, so they rebind to the new address with no operator
# action (convergence between provisioning sessions).
_NM_DISPATCHER_DST = Path("/etc/NetworkManager/dispatcher.d/90-gb10-provision")


def _iface_ipv4(iface: str) -> tuple[str | None, int | None]:
    """Return (ip, prefixlen) of the iface's first IPv4, or (None, None)."""
    import re

    r = _run(["ip", "-o", "-4", "addr", "show", "dev", iface], check=False)
    m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)/(\d+)", r.stdout)
    if not m:
        return None, None
    return m.group(1), int(m.group(2))


def _subnet_address(ip: str, prefix: int) -> str:
    import ipaddress

    return str(ipaddress.ip_network(f"{ip}/{prefix}", strict=False).network_address)


def _iface_has_carrier(iface: str) -> None:
    carrier = Path(f"/sys/class/net/{iface}/carrier")
    if not carrier.exists():
        raise SddcError(f"interface {iface!r} does not exist")
    try:
        if carrier.read_text().strip() != "1":
            raise SddcError(f"{iface} has no link/carrier. Connect the fresh GB10 and power it on.")
    except OSError as exc:
        raise SddcError(f"could not read carrier for {iface}: {exc}") from exc


def _detect_existing_dhcp(iface: str) -> bool:
    """True if another DHCP server answers on the wire (best-effort)."""
    if not shutil.which("nmap"):
        return False
    probe = _run(["nmap", "--script", "broadcast-dhcp-discover", "-e", iface], timeout=30, check=False)
    return any(s in probe.stdout for s in ("DHCPOFFER", "DHCP Message Type", "Server Identifier"))


def _resolve_mode(iface: str, requested: str) -> str:
    """Resolve auto → direct|proxy. Proxy when an existing DHCP server is present."""
    if requested != "auto":
        return requested
    mode = "proxy" if _detect_existing_dhcp(iface) else "direct"
    click.echo(f"  auto-detected mode: {mode}")
    return mode


def _preflight_iface(iface: str, mode: str) -> None:
    """Mode-aware iface preflight.

    direct: the iface must be isolated (no default route, no rogue DHCP) - we
    run a full DHCP server on 10.88.0.1.
    proxy: the iface must already have an IPv4 (we bind PXE there) and SHOULD
    see an existing DHCP server (proxy-DHCP only supplements it). No conflict
    because proxy mode never hands out addresses.
    """
    _iface_has_carrier(iface)

    bridge = _run(["bridge", "link", "show", "dev", iface], check=False)
    if bridge.returncode == 0 and bridge.stdout.strip():
        raise SddcError(f"{iface} is bridged ({bridge.stdout.strip()[:120]}). Use a plain physical port.")

    if mode == "direct":
        route = _run(["ip", "route", "show", "default"], check=False)
        tokens = route.stdout.split()
        for i, tok in enumerate(tokens):
            if tok == "dev" and i + 1 < len(tokens) and tokens[i + 1] == iface:
                raise SddcError(
                    f"--iface={iface} carries the default route (it's the WAN). Refusing full "
                    f"DHCP here.\n  Use --mode proxy for a shared switch, or pick an isolated port."
                )
        if _detect_existing_dhcp(iface):
            raise SddcError(
                f"Another DHCP server answered on {iface}; direct mode would conflict.\n"
                f"  Use --mode proxy (coexists with the existing DHCP) for a shared L2 switch."
            )
    elif mode == "proxy":
        ip, _prefix = _iface_ipv4(iface)
        if not ip:
            raise SddcError(
                f"--mode proxy needs {iface} to already have an IPv4 (it joins the existing "
                f"network). None found - bring the link up / get a DHCP lease first."
            )
        if not _detect_existing_dhcp(iface):
            click.secho(
                f"  WARNING: no existing DHCP detected on {iface}. Proxy mode only supplements a "
                f"primary DHCP server; if there truly is none, use --mode direct.",
                fg="yellow",
            )
    else:
        raise SddcError(f"unknown mode {mode!r} (expected direct|proxy)")


def _detect_lan_iface() -> str:
    """Detect the non-default-route UP ethernet interface for LAN use."""
    result = _run(["ip", "-o", "link", "show", "up"], timeout=10, check=False)
    default_route = _run(["ip", "route", "show", "default"], timeout=10, check=False)
    default_iface = ""
    tokens = default_route.stdout.split()
    for i, tok in enumerate(tokens):
        if tok == "dev" and i + 1 < len(tokens):
            default_iface = tokens[i + 1]
            break
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        name = parts[1].rstrip(":")
        if name in ("lo", default_iface):
            continue
        if name.startswith("wl") or name.startswith("wifi"):
            continue
        if name.startswith("eth") or name.startswith("en"):
            return name
    raise SddcError("Could not auto-detect a LAN interface. Specify one with --iface (e.g. --iface eth1).")


def _nm_profile_exists(name: str) -> bool:
    """True if a NetworkManager connection profile with this NAME exists."""
    r = _run(["nmcli", "-t", "-f", "NAME", "connection", "show"], check=False)
    return r.returncode == 0 and name in r.stdout.splitlines()


def _ensure_direct_lan_profile(iface: str) -> None:
    """Pin 10.88.0.1/24 to the LAN iface via a persistent NetworkManager profile.

    direct mode needs the LAN IP to survive reboots - and to survive NM's own
    DHCP-fail teardown on the isolated crossover, which can flush an ephemerally
    added address mid-session. A managed NM connection owns the address and
    reasserts it on every boot. Idempotent; replaces the old ephemeral
    ``ip addr add`` so the host layer never silently loses the IP.
    """
    settings = [
        "ipv4.method",
        "manual",
        "ipv4.addresses",
        _LAN_PREFIX,
        "ipv4.never-default",
        "yes",  # crossover carries no default route
        "ipv6.method",
        "ignore",
        "connection.autoconnect",
        "yes",
    ]
    if _nm_profile_exists(_LAN_NM_PROFILE):
        res = _run(
            ["sudo", "nmcli", "connection", "modify", _LAN_NM_PROFILE, "connection.interface-name", iface, *settings],
            check=False,
        )
        action = "modify"
    else:
        res = _run(
            [
                "sudo",
                "nmcli",
                "connection",
                "add",
                "type",
                "ethernet",
                "con-name",
                _LAN_NM_PROFILE,
                "ifname",
                iface,
                *settings,
            ],
            check=False,
        )
        action = "add"
    if res.returncode != 0:
        raise SddcError(f"nmcli connection {action} {_LAN_NM_PROFILE} failed: {res.stderr[:200]}")
    up = _run(["sudo", "nmcli", "connection", "up", _LAN_NM_PROFILE], check=False)
    if up.returncode != 0:
        raise SddcError(f"nmcli connection up {_LAN_NM_PROFILE} failed: {up.stderr[:200]}")
    click.secho(
        f"  Pinned {_LAN_IP}/24 to {iface} via persistent NM profile {_LAN_NM_PROFILE!r}.",
        fg="green",
    )


def _clear_direct_lan_profile(iface: str | None) -> None:
    """Remove the direct-mode NM profile + any stale static 10.88.0.1 (best-effort).

    Called on proxy/auto ``serve up`` (so a leftover 10.88.0.1 from a prior direct
    run can't be read as the proxy bind IP), on ``serve down``, and to roll back a
    failed direct ``serve up``. Idempotent - a no-op when nothing direct is set up.
    """
    if _nm_profile_exists(_LAN_NM_PROFILE):
        _run(["sudo", "nmcli", "connection", "down", _LAN_NM_PROFILE], check=False)
        _run(["sudo", "nmcli", "connection", "delete", _LAN_NM_PROFILE], check=False)
        click.echo(f"  Removed direct-mode NM profile {_LAN_NM_PROFILE!r}.")
    # Flush any lingering static 10.88.0.1 (e.g. an ephemeral add from before NM
    # owned it) so it can't shadow the real DHCP lease.
    if iface:
        _run(["sudo", "ip", "addr", "del", _LAN_PREFIX, "dev", iface], check=False)


def _install_lan_dispatcher(iface: str) -> None:
    """Install/refresh the NM dispatcher hook that rolls the provisioning pods
    when ``iface``'s IPv4 changes (so they rebind to the new lease, hands-off).

    Idempotent. Templated with the resolved iface; written root-owned 0755 as NM
    requires. Event-driven - NM invokes it; there is no daemon or polling loop.
    """
    template = _PAYLOAD_DIR / "nm-dispatcher.sh"
    if not template.exists():
        raise SddcError(f"NM dispatcher payload missing at {template}")
    script = template.read_text().replace("__IFACE__", iface)
    # `sudo tee` so the root-owned dispatcher file is written without needing a
    # shell redirect under sudo.
    written = subprocess.run(
        ["sudo", "tee", str(_NM_DISPATCHER_DST)],
        input=script,
        capture_output=True,
        text=True,
        check=False,
    )
    if written.returncode != 0:
        raise SddcError(f"failed to write {_NM_DISPATCHER_DST}: {written.stderr[:200]}")
    chmod = _run(["sudo", "chmod", "0755", str(_NM_DISPATCHER_DST)], check=False)
    if chmod.returncode != 0:
        raise SddcError(f"failed to chmod {_NM_DISPATCHER_DST}: {chmod.stderr[:200]}")
    click.secho(
        f"  Installed NM dispatcher {_NM_DISPATCHER_DST.name} - pods auto-rebind on an {iface} IP change.",
        fg="green",
    )


def _remove_lan_dispatcher() -> None:
    """Remove the NM dispatcher hook (best-effort, idempotent)."""
    if _NM_DISPATCHER_DST.exists():
        _run(["sudo", "rm", "-f", str(_NM_DISPATCHER_DST)], check=False)
        click.echo(f"  Removed NM dispatcher {_NM_DISPATCHER_DST.name}.")
