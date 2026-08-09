"""iPhone USB tethering as a WAN uplink for the GB10.

Completely independent of the WiFi hotspot. Attaching an iPhone makes
it a candidate default-route device; NetworkManager's ``ipv4.method
shared`` on the AP profile auto-installs masquerade to whatever the
default route is. You can run ``hotspot up`` with or without an
iPhone attached - guests just have no internet if no WAN is present.
"""

import subprocess

import click

# ipheth interfaces are named enxXXXXXXXXXXXX (12-hex BT MAC).
IPHONE_PATTERN = "enx"


# ── Helpers ──────────────────────────────────────────────────


def _run(cmd: str, *, check: bool = True, sudo: bool = False, timeout: int = 30):
    """Run a shell command. Returns (rc, stdout, stderr). Mirrors hotspot.py's helper."""
    if sudo:
        cmd = f"sudo {cmd}"
    proc = subprocess.run(
        cmd,
        shell=True,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if check and proc.returncode != 0:
        raise click.ClickException(f"Command failed (rc={proc.returncode}): {cmd}\n{proc.stderr.strip()}")
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def find_iphone_iface() -> str | None:
    """Return the first ipheth interface (``enxXXX``) or None."""
    rc, out, _ = _run("ip -o link show", check=False)
    if rc != 0 or not out:
        return None
    for line in out.splitlines():
        parts = line.split(": ")
        if len(parts) >= 2:
            iface = parts[1].strip()
            if iface.startswith(IPHONE_PATTERN):
                return iface
    return None


def iface_has_ipv4(iface: str) -> bool:
    rc, out, _ = _run(f"ip -4 addr show {iface} scope global", check=False)
    return rc == 0 and "inet " in out


def _step(msg: str) -> None:
    click.echo(click.style(f"→ {msg}", fg="cyan"))


def _ok(msg: str) -> None:
    click.echo(click.style(f"  ✓ {msg}", fg="green"))


def _warn(msg: str) -> None:
    click.echo(click.style(f"  ! {msg}", fg="yellow"))


# ── Command group ────────────────────────────────────────────


@click.group("iphone-wan")
def iphone_wan():
    """iPhone USB tethering as a WAN uplink (independent of the WiFi hotspot)."""


@iphone_wan.command()
def up():
    """Attach the iPhone USB device and verify internet reachability.

    Safe to run before or after ``hotspot up``; there is no ordering
    dependency. If the iPhone becomes the default-route device, NM's
    ``ipv4.method shared`` on the AP profile installs masquerade for
    10.42.0.0/24 clients automatically.
    """
    _step("Detecting iPhone USB tethering...")
    iface = find_iphone_iface()
    if not iface:
        raise click.ClickException(
            "No iPhone USB tethering interface found.\n"
            "  1. Connect iPhone via USB cable\n"
            "  2. On iPhone: Settings > Personal Hotspot > Allow Others to Connect\n"
            "  3. Trust this computer when prompted"
        )
    _ok(f"found {iface}")

    _step("Ensuring iPhone interface is up with an IP...")
    if not iface_has_ipv4(iface):
        _run(f"nmcli device connect {iface}", check=False, sudo=True)
        import time as _t

        _t.sleep(3)
    if not iface_has_ipv4(iface):
        raise click.ClickException(
            f"iPhone interface {iface} has no IP address.\n  Check that Personal Hotspot is enabled on the iPhone."
        )
    _, ip_info, _ = _run(f"ip -4 addr show {iface} scope global | grep inet")
    _ok(ip_info.strip())

    _step("Testing internet via iPhone...")
    rc, _, _ = _run(f"ping -c 1 -W 3 -I {iface} 8.8.8.8", check=False)
    if rc == 0:
        _ok("internet reachable via iPhone")
    else:
        _warn("ping to 8.8.8.8 via iPhone failed - iPhone is up but unreachable")

    click.echo()
    click.echo(click.style("iPhone WAN is up.", fg="green", bold=True))
    click.echo(f"  Interface: {iface}")
    click.echo(f"  Status:    {'internet reachable' if rc == 0 else 'no upstream ping'}")


@iphone_wan.command()
def down():
    """Disconnect the iPhone USB device.

    NetworkManager will auto-reconnect on the next USB re-enumeration
    unless ``nmcli device set <iface> managed no`` is set separately.
    """
    iface = find_iphone_iface()
    if not iface:
        click.echo(click.style("No iPhone interface present.", fg="yellow"))
        return
    _step(f"Disconnecting {iface}...")
    _run(f"nmcli device disconnect {iface}", check=False, sudo=True)
    _ok("disconnected")


@iphone_wan.command()
def status():
    """Show iPhone WAN status (interface, IP, internet reachability)."""
    click.echo(click.style("iPhone WAN Status", fg="cyan", bold=True))
    click.echo()

    iface = find_iphone_iface()
    if not iface:
        click.echo(f"  Interface:   {click.style('not connected', fg='red')}")
        click.echo()
        click.echo("  Plug in an iPhone with Personal Hotspot enabled, then run:")
        click.echo("    sddc gb10 iphone-wan up")
        return

    if iface_has_ipv4(iface):
        _, ip_info, _ = _run(
            f"ip -4 addr show {iface} scope global | grep inet",
            check=False,
        )
        click.echo(f"  Interface:   {click.style('connected', fg='green')} ({iface})")
        click.echo(f"  Address:     {ip_info.strip()}")
        rc, _, _ = _run(f"ping -c 1 -W 2 -I {iface} 8.8.8.8", check=False)
        inet = click.style("yes", fg="green") if rc == 0 else click.style("no", fg="red")
        click.echo(f"  Internet:    {inet}")
    else:
        click.echo(f"  Interface:   {click.style('no IP', fg='yellow')} ({iface})")
        click.echo("  Run: sddc gb10 iphone-wan up")
