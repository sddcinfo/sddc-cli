"""GB10 uplink-preference commands (Wi-Fi STA vs. wired LAN routing).

The GB10 reaches the internet over its Wi-Fi STA; a wired port may be a
GB10<->GB10 crossover with no uplink (or any LAN that advertises its own
default route). If the wired connection's default-route metric is lower than
the Wi-Fi STA's, egress flips to the LAN and can blackhole the internet. These
commands pin the STA's route-metric below the wired default so Wi-Fi always
wins default-route selection. The change goes through NetworkManager (which
owns the routes and reaps raw ``ip route`` edits) and is reversible via
``uplink reset``.
"""

from __future__ import annotations

import os
import subprocess

import click

from sddc.config import SddcError

# NetworkManager's default IPv4 route-metric for wired ethernet connections.
# The Wi-Fi STA must sit below this to win default-route selection.
_LAN_DEFAULT_METRIC = 100
_DEFAULT_STA_METRIC = 50


def _run(args: list[str], *, root: bool = False) -> str:
    """Run a command, optionally via ``sudo -n``, returning stripped stdout."""
    cmd = list(args)
    if root and os.geteuid() != 0:
        cmd = ["sudo", "-n", *cmd]
    proc = subprocess.run(cmd, text=True, capture_output=True, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise SddcError(f"command failed ({proc.returncode}): {' '.join(cmd)}\n{detail}")
    return proc.stdout.strip()


def _wifi_devices() -> list[tuple[str, str]]:
    """Return ``(device, state)`` pairs for all Wi-Fi devices."""
    out = _run(["nmcli", "-t", "-f", "DEVICE,TYPE,STATE", "device"])
    devices = []
    for line in out.splitlines():
        parts = line.split(":")
        if len(parts) >= 3 and parts[1] == "wifi":
            devices.append((parts[0], parts[2]))
    return devices


def _sta_connection() -> tuple[str, str]:
    """Auto-detect the Wi-Fi STA ``(device, connection)``.

    The GB10's AP runs in ``ap`` mode (e.g. the meeting-scribe hotspot); the
    STA runs in infrastructure mode. We pick the connected wifi device whose
    active connection is not an AP.
    """
    candidates: list[tuple[str, str]] = []
    for dev, state in _wifi_devices():
        if "connected" not in state:
            continue
        con = _run(["nmcli", "-g", "GENERAL.CONNECTION", "device", "show", dev])
        if not con:
            continue
        mode = _run(["nmcli", "-g", "802-11-wireless.mode", "connection", "show", con])
        if mode.strip().lower() == "ap":
            continue
        candidates.append((dev, con))
    if not candidates:
        raise SddcError("no connected Wi-Fi STA (infrastructure-mode) device found")
    if len(candidates) > 1:
        listing = ", ".join(f"{d} ({c})" for d, c in candidates)
        raise SddcError(f"multiple Wi-Fi STA candidates; pass --iface to disambiguate: {listing}")
    return candidates[0]


def _resolve_sta(iface: str | None) -> tuple[str, str]:
    if iface:
        con = _run(["nmcli", "-g", "GENERAL.CONNECTION", "device", "show", iface])
        if not con:
            raise SddcError(f"interface '{iface}' has no active NetworkManager connection")
        return iface, con
    return _sta_connection()


def set_prefer_sta(metric: int = _DEFAULT_STA_METRIC, iface: str | None = None) -> tuple[str, str, int]:
    """Pin the Wi-Fi STA below the wired LAN. Returns ``(device, connection, metric)``.

    Shared by the CLI and the :4443 network portal so both drive identical
    NetworkManager state. Idempotent.
    """
    if metric >= _LAN_DEFAULT_METRIC:
        raise SddcError(
            f"metric must be below the wired LAN default ({_LAN_DEFAULT_METRIC}); got {metric}",
        )
    dev, con = _resolve_sta(iface)
    _run(["nmcli", "connection", "modify", con, "ipv4.route-metric", str(metric)], root=True)
    _run(["nmcli", "device", "reapply", dev], root=True)
    return dev, con, metric


def set_reset(iface: str | None = None) -> tuple[str, str]:
    """Restore the Wi-Fi STA to NetworkManager's default route-metric."""
    dev, con = _resolve_sta(iface)
    _run(["nmcli", "connection", "modify", con, "ipv4.route-metric", "-1"], root=True)
    _run(["nmcli", "device", "reapply", dev], root=True)
    return dev, con


def get_status(iface: str | None = None) -> dict:
    """Return the current uplink-preference state for display/APIs."""
    defaults = _run(["ip", "-4", "route", "show", "default"])
    info: dict = {"default_routes": defaults.splitlines()}
    try:
        dev, con = _resolve_sta(iface)
    except SddcError as exc:
        info["sta_error"] = str(exc)
        return info
    raw = _run(["nmcli", "-g", "ipv4.route-metric", "connection", "show", con])
    info["sta_device"] = dev
    info["sta_connection"] = con
    info["sta_metric"] = None if raw in ("", "-1") else int(raw)
    info["preferred"] = info["sta_metric"] is not None and info["sta_metric"] < _LAN_DEFAULT_METRIC
    return info


@click.group()
def uplink() -> None:
    """Control which interface is the preferred internet uplink."""


@uplink.command(name="prefer-sta")
@click.option(
    "--metric",
    type=int,
    default=_DEFAULT_STA_METRIC,
    show_default=True,
    help="IPv4 route-metric for the Wi-Fi STA (must be below the wired LAN metric).",
)
@click.option("--iface", default=None, help="Wi-Fi STA interface (auto-detected if omitted).")
def prefer_sta(metric: int, iface: str | None) -> None:
    """Make the Wi-Fi STA the preferred default route over wired LAN.

    Lowers the STA's NetworkManager IPv4 route-metric below the wired-ethernet
    default (NM uses 100), so the STA wins default-route selection even when a
    LAN cable is plugged in. Idempotent and reversible via ``uplink reset``.
    """
    dev, con, applied = set_prefer_sta(metric, iface)
    click.echo(f"Wi-Fi STA '{dev}' ({con}) preferred: ipv4.route-metric={applied} (< LAN {_LAN_DEFAULT_METRIC})")


@uplink.command(name="reset")
@click.option("--iface", default=None, help="Wi-Fi STA interface (auto-detected if omitted).")
def reset(iface: str | None) -> None:
    """Restore the Wi-Fi STA to NetworkManager's default route-metric."""
    dev, con = set_reset(iface)
    click.echo(f"Wi-Fi STA '{dev}' ({con}) route-metric reset to NetworkManager default")


@uplink.command(name="status")
@click.option("--iface", default=None, help="Wi-Fi STA interface (auto-detected if omitted).")
def status(iface: str | None) -> None:
    """Show default routes and the Wi-Fi STA route-metric."""
    info = get_status(iface)
    click.echo("Default routes:")
    for route in info["default_routes"] or ["  (none)"]:
        click.echo(f"  {route}")
    if "sta_error" in info:
        click.echo(f"\nWi-Fi STA: {info['sta_error']}")
        return
    metric = info["sta_metric"]
    label = "auto (NM default)" if metric is None else str(metric)
    flag = "preferred over LAN" if info["preferred"] else "NOT preferred over LAN"
    click.echo(f"\nWi-Fi STA: {info['sta_device']} ({info['sta_connection']})")
    click.echo(f"  ipv4.route-metric={label}  ->  {flag}")


def register_uplink_commands(gb10: click.Group) -> None:
    """Attach uplink-preference commands to the gb10 group."""
    gb10.add_command(uplink)
