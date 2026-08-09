"""sddc gb10 net - network connectivity status and troubleshooting.

Works independently of meeting-scribe, Docker, and k3s. Shows the full
network topology (AP / STA / LAN / WARP) and lets the operator test or
restore connectivity from any state.

Commands:
    status   Table of all interfaces with IP, metric, state.
    test     Probe each active interface for internet reach.
    menu     Interactive numbered-choice troubleshooting menu.
"""

import re
import subprocess
from dataclasses import dataclass

import click

# ── Data types ───────────────────────────────────────────────────────────────


@dataclass
class IfaceInfo:
    name: str
    role: str  # "ap", "sta", "wired", "warp", "other"
    nm_profile: str = ""
    ip: str = ""
    metric: int | None = None
    state: str = "unknown"  # "up", "down", "unknown"
    extra: str = ""  # e.g. SSID, tunnel endpoint


# ── Helpers ──────────────────────────────────────────────────────────────────


def _run(*args: str, timeout: int = 8) -> tuple[int, str]:
    r = subprocess.run(list(args), capture_output=True, text=True, check=False, timeout=timeout)
    return r.returncode, r.stdout.strip()


def _nm_active_connections() -> dict[str, dict[str, str]]:
    """Return {iface: {name, type, state}} for active NM connections."""
    rc, out = _run("nmcli", "-t", "-f", "NAME,TYPE,DEVICE,STATE", "con", "show", "--active")
    result: dict[str, dict[str, str]] = {}
    if rc != 0:
        return result
    for line in out.splitlines():
        parts = line.split(":")
        if len(parts) < 4:
            continue
        name, ctype, device, state = parts[0], parts[1], parts[2], parts[3]
        if device:
            result[device] = {"name": name, "type": ctype, "state": state}
    return result


def _default_routes() -> list[tuple[str, int]]:
    """Return [(iface, metric)] for all IPv4 default routes, sorted by metric."""
    rc, out = _run("ip", "-4", "route", "show", "default")
    routes = []
    for line in out.splitlines():
        parts = line.split()
        if "dev" not in parts:
            continue
        iface = parts[parts.index("dev") + 1]
        metric = 0
        if "metric" in parts:
            try:
                metric = int(parts[parts.index("metric") + 1])
            except IndexError, ValueError:
                pass
        routes.append((iface, metric))
    return sorted(routes, key=lambda x: x[1])


def _iface_ip(iface: str) -> str:
    rc, out = _run("ip", "-4", "addr", "show", iface)
    m = re.search(r"inet (\d+\.\d+\.\d+\.\d+/\d+)", out)
    return m.group(1) if m else ""


def _gather_ifaces() -> list[IfaceInfo]:
    """Build a list of IfaceInfo for all interesting interfaces."""
    active = _nm_active_connections()
    default_routes = dict(_default_routes())

    # Known roles by interface name pattern
    known: dict[str, str] = {
        "wlP9s9": "ap",
        "wlan_sta": "sta",
        "enP7s7": "wired",
    }

    ifaces: list[IfaceInfo] = []
    seen: set[str] = set()

    for iface_name, role in known.items():
        seen.add(iface_name)
        conn = active.get(iface_name, {})
        ip = _iface_ip(iface_name)
        state = "up" if ip else ("up" if conn else "down")
        info = IfaceInfo(
            name=iface_name,
            role=role,
            nm_profile=conn.get("name", ""),
            ip=ip,
            metric=default_routes.get(iface_name),
            state="up" if (ip or conn) else "down",
        )
        ifaces.append(info)

    # Detect WARP (WireGuard iface)
    rc, wg_out = _run("ip", "link", "show", "type", "wireguard")
    if rc == 0:
        for line in wg_out.splitlines():
            m = re.match(r"^\d+: (\S+):", line)
            if m:
                wg_iface = m.group(1)
                if wg_iface not in seen:
                    seen.add(wg_iface)
                    conn = active.get(wg_iface, {})
                    ip = _iface_ip(wg_iface)
                    ifaces.append(
                        IfaceInfo(
                            name=wg_iface,
                            role="warp",
                            nm_profile=conn.get("name", ""),
                            ip=ip,
                            metric=default_routes.get(wg_iface),
                            state="up" if ip else "down",
                        )
                    )

    return ifaces


def _probe_internet(iface: str, timeout: int = 6) -> tuple[str, str | None]:
    """Probe internet connectivity bound to iface. Returns (state, portal_url|None)."""
    probe_url = "http://nmcheck.gnome.org/check_network_status.txt"
    expected = "NetworkManager is online"
    r = subprocess.run(
        [
            "curl",
            "--interface",
            iface,
            "-m",
            str(timeout),
            "-s",
            "-o",
            "-",
            "-w",
            "\n%{http_code}\n%{redirect_url}\n",
            probe_url,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout + 2,
    )
    if r.returncode not in (0, 6, 7):
        return "none", None
    lines = (r.stdout or "").splitlines()
    if len(lines) < 2:
        return "limited", None
    http_code = lines[-2].strip()
    redirect_url = lines[-1].strip() or None
    body = "\n".join(lines[:-2])
    if http_code == "200" and expected in body:
        return "full", None
    if http_code.startswith("3") and redirect_url:
        return "portal", redirect_url
    if http_code == "200":
        return "portal", None
    return "limited", None


# ── Command group ────────────────────────────────────────────────────────────


@click.group("net")
def net() -> None:
    """Network connectivity status and troubleshooting.

    \b
    Works independently of meeting-scribe, Docker, and k3s.
    Use 'sddc gb10 net menu' for an interactive troubleshooting session.
    """


@net.command("status")
def status() -> None:
    """Show all network interfaces: IP, metric, NM profile, state."""
    ifaces = _gather_ifaces()
    default_routes = _default_routes()

    # Header
    click.echo(click.style("Network Status", bold=True))
    click.echo()

    fmt = "  {:<12} {:<8} {:<22} {:<8} {}"
    click.echo(
        click.style(
            fmt.format("Interface", "Role", "IP / CIDR", "Metric", "Profile / State"),
            bold=True,
        )
    )
    click.echo("  " + "-" * 72)

    for iface in ifaces:
        metric_str = str(iface.metric) if iface.metric is not None else "-"
        ip_str = iface.ip or "-"
        profile = iface.nm_profile or "-"
        state_color = "green" if iface.state == "up" else "red"
        state_tag = click.style(iface.state, fg=state_color)
        click.echo(
            fmt.format(
                iface.name,
                iface.role,
                ip_str,
                metric_str,
                f"{profile} [{state_tag}]",
            )
        )

    click.echo()
    if default_routes:
        best_iface, best_metric = default_routes[0]
        click.echo(f"  Default route: {best_iface} (metric {best_metric})")
    else:
        click.echo(click.style("  No default route found!", fg="red"))

    # Warn if LAN metric is not lowest
    lans = [(iface, metric) for iface, metric in default_routes if iface == "enP7s7"]
    stas = [(iface, metric) for iface, metric in default_routes if iface == "wlan_sta"]
    if lans and stas:
        lan_metric = lans[0][1]
        sta_metric = stas[0][1]
        if sta_metric < lan_metric:
            click.echo()
            click.echo(
                click.style(
                    f"  WARNING: STA metric ({sta_metric}) < LAN metric ({lan_metric}). "
                    "LAN is not preferred - emergency cable access may be unreliable.",
                    fg="yellow",
                )
            )


@net.command("test")
def test() -> None:
    """Test internet connectivity on each active interface."""
    ifaces = _gather_ifaces()
    active = [i for i in ifaces if i.state == "up" and i.role in ("sta", "wired", "warp")]

    click.echo(click.style("Connectivity Test", bold=True))
    click.echo()

    if not active:
        click.echo(click.style("  No active WAN interfaces to test.", fg="yellow"))
        return

    for iface in active:
        click.echo(f"  Testing {iface.name} ({iface.role}, {iface.ip or '?'}) ...")
        try:
            conn_state, portal_url = _probe_internet(iface.name)
        except Exception as e:
            conn_state, portal_url = "error", str(e)[:80]

        color = "green" if conn_state == "full" else "yellow" if conn_state == "portal" else "red"
        label = click.style(conn_state, fg=color)
        line = f"    → {label}"
        if portal_url:
            line += f"  (portal: {portal_url})"
        click.echo(line)

    click.echo()


@net.command("menu")
def menu() -> None:
    """Interactive connectivity troubleshooting menu.

    \b
    Presents numbered choices for common operations.
    Works over SSH without needing a browser or meeting-scribe.
    """
    while True:
        click.echo()
        click.echo(click.style("── GB10 Connectivity Menu ──", bold=True))
        click.echo("  1) Show network status")
        click.echo("  2) Test internet connectivity")
        click.echo("  3) AP: bring up DellDemo-AP")
        click.echo("  4) AP: show status")
        click.echo("  5) WARP: bring up tunnel")
        click.echo("  6) WARP: bring down tunnel")
        click.echo("  7) Show default routes (ip route)")
        click.echo("  q) Quit")
        click.echo()

        choice = click.prompt("Choice", default="1").strip().lower()

        if choice == "q":
            break
        elif choice == "1":
            from sddc.commands.gb10_net import status as _status

            _status.invoke(_status.make_context("status", []))
        elif choice == "2":
            from sddc.commands.gb10_net import test as _test

            _test.invoke(_test.make_context("test", []))
        elif choice == "3":
            from sddc.commands.gb10_ap import up as _ap_up

            try:
                _ap_up.invoke(_ap_up.make_context("up", []))
            except SystemExit:
                pass
        elif choice == "4":
            from sddc.commands.gb10_ap import status as _ap_status

            _ap_status.invoke(_ap_status.make_context("status", []))
        elif choice == "5":
            rc, _ = _run("sddc", "gb10", "warp", "up")
            if rc != 0:
                click.echo(click.style("  WARP up failed (see above).", fg="red"))
        elif choice == "6":
            rc, _ = _run("sddc", "gb10", "warp", "down")
            if rc != 0:
                click.echo(click.style("  WARP down failed (see above).", fg="red"))
        elif choice == "7":
            _, out = _run("ip", "-4", "route", "show", "default")
            click.echo(out or "  (no default routes)")
        else:
            click.echo(click.style(f"  Unknown choice: {choice!r}", fg="yellow"))
