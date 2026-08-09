"""sddc gb10 ap - WiFi AP survivability management.

Manages the ``DellDemo-AP`` hotspot so it comes up on every boot
regardless of Docker, k3s, or meeting-scribe state. The key primitive
is a system-level ``gb10-hotspot.service`` unit that activates the AP
via nmcli independently of any user-session service.

Commands:
    install-service  Write + enable the system unit; set NM autoconnect=yes.
    status           Show AP NM state, system service state, connected clients.
    up               Idempotent ``nmcli con up DellDemo-AP``.
    down             ``nmcli con down DellDemo-AP`` (operator-only).
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import click

from sddc.output import SddcError

# ── Constants ────────────────────────────────────────────────────────────────

_AP_CON_NAME = "DellDemo-AP"
_UNIT_NAME = "gb10-hotspot.service"
_UNIT_PATH = Path("/etc/systemd/system") / _UNIT_NAME

_UNIT_CONTENT = """\
[Unit]
Description=GB10 WiFi AP - always-on hotspot (DellDemo-AP)
Documentation=https://github.com/sddcinfo/sddcinfo
# Bring up as soon as NetworkManager is ready. No dependency on Docker,
# k3s, or meeting-scribe - the AP must survive failures in all three.
After=NetworkManager.service
Wants=NetworkManager.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/bin/nmcli con up DellDemo-AP
ExecStop=/usr/bin/nmcli con down DellDemo-AP
# Retry if NM hasn't fully initialised the interface yet at early boot.
Restart=on-failure
RestartSec=10
TimeoutStartSec=30

[Install]
WantedBy=multi-user.target
"""


# ── Helpers ──────────────────────────────────────────────────────────────────


def _run(cmd: list[str], *, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=capture,
        text=True,
        check=check,
    )


def _nmcli(*args: str, capture: bool = True) -> tuple[int, str]:
    r = subprocess.run(
        ["nmcli", *args],
        capture_output=capture,
        text=True,
        check=False,
    )
    return r.returncode, r.stdout.strip()


def _ap_nm_state() -> str:
    """Return NM connection state for DellDemo-AP: 'activated', 'deactivated', or 'unknown'."""
    rc, out = _nmcli("-t", "-f", "NAME,STATE", "con", "show", "--active")
    if rc != 0:
        return "unknown"
    for line in out.splitlines():
        name, _, state = line.partition(":")
        if name == _AP_CON_NAME:
            return state or "activated"
    return "deactivated"


def _ap_conn_exists() -> bool:
    rc, out = _nmcli("-t", "-f", "NAME", "con", "show")
    return _AP_CON_NAME in {line.strip() for line in out.splitlines()}


def _unit_active() -> bool:
    r = subprocess.run(
        ["systemctl", "is-active", _UNIT_NAME],
        capture_output=True,
        text=True,
        check=False,
    )
    return r.stdout.strip() == "active"


def _unit_enabled() -> bool:
    r = subprocess.run(
        ["systemctl", "is-enabled", _UNIT_NAME],
        capture_output=True,
        text=True,
        check=False,
    )
    return r.stdout.strip() == "enabled"


def _connected_clients() -> list[str]:
    """Return list of client IP addresses on the AP subnet (10.42.0.x)."""
    r = subprocess.run(
        ["ip", "neigh", "show"],
        capture_output=True,
        text=True,
        check=False,
    )
    clients = []
    for line in r.stdout.splitlines():
        parts = line.split()
        if not parts:
            continue
        ip = parts[0]
        if ip.startswith("10.42.0.") and ip != "10.42.0.1":
            state = parts[-1] if len(parts) > 1 else "?"
            if state in ("REACHABLE", "STALE", "DELAY", "PROBE"):
                clients.append(ip)
    return clients


# ── Command group ────────────────────────────────────────────────────────────


@click.group("ap")
def ap() -> None:
    """WiFi AP (DellDemo-AP) survivability management.

    \b
    The AP must come up on every boot regardless of Docker, k3s,
    or meeting-scribe state. Run ``install-service`` once to make
    it permanent.
    """


@ap.command("install-service")
def install_service() -> None:
    """Install the system-level AP service for boot-persistent hotspot.

    \b
    1. Writes /etc/systemd/system/gb10-hotspot.service (requires sudo).
    2. Enables and starts it immediately.
    3. Sets DellDemo-AP NM connection to autoconnect=yes (belt-and-suspenders).

    After this command, the AP survives Docker failures, k3s restarts,
    and meeting-scribe crashes.
    """
    if not _ap_conn_exists():
        raise SddcError(f"NM connection {_AP_CON_NAME!r} not found. Bring the AP up first: meeting-scribe wifi ap-up")

    click.echo(f"[1/3] Writing {_UNIT_PATH} ...")
    r = subprocess.run(
        ["sudo", "tee", str(_UNIT_PATH)],
        input=_UNIT_CONTENT,
        capture_output=True,
        text=True,
        check=False,
    )
    if r.returncode != 0:
        raise SddcError(f"Failed to write {_UNIT_PATH}: {r.stderr.strip()[:200]}")

    click.echo("[2/3] Enabling and starting gb10-hotspot.service ...")
    _run(["sudo", "systemctl", "daemon-reload"], check=True, capture=False)
    _run(["sudo", "systemctl", "enable", "--now", _UNIT_NAME], check=True, capture=False)

    click.echo(f"[3/3] Setting {_AP_CON_NAME} NM connection to autoconnect=yes ...")
    r2 = subprocess.run(
        [
            "sudo",
            "nmcli",
            "con",
            "modify",
            _AP_CON_NAME,
            "connection.autoconnect",
            "yes",
            "connection.autoconnect-priority",
            "10",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if r2.returncode != 0:
        click.echo(
            click.style(
                f"  WARNING: nmcli modify autoconnect failed: {r2.stderr.strip()[:200]}",
                fg="yellow",
            )
        )
    else:
        click.echo(f"  {_AP_CON_NAME}: autoconnect=yes, priority=10")

    click.echo()
    click.echo(click.style("AP survivability service installed.", fg="green", bold=True))
    click.echo(f"  Unit:        {_UNIT_PATH}")
    click.echo(f"  Connection:  {_AP_CON_NAME} (autoconnect=yes)")
    click.echo()
    click.echo("Run 'sddc gb10 ap status' to verify.")


@ap.command("status")
def status() -> None:
    """Show WiFi AP state: NM connection, system service, and connected clients."""
    nm_state = _ap_nm_state()
    nm_color = "green" if nm_state == "activated" else "red"

    unit_active = _unit_active()
    unit_enabled = _unit_enabled()
    unit_color = "green" if unit_active else "yellow" if unit_enabled else "red"

    _, autoconnect_out = _nmcli("-t", "-f", "connection.autoconnect", "con", "show", _AP_CON_NAME)
    autoconnect = autoconnect_out.split(":")[-1].strip() if ":" in autoconnect_out else autoconnect_out.strip()

    clients = _connected_clients()

    click.echo(click.style("AP Status", bold=True))
    click.echo(f"  NM connection:    {click.style(nm_state, fg=nm_color)}")
    click.echo(f"  NM autoconnect:   {autoconnect}")
    click.echo(
        f"  System service:   {click.style('active' if unit_active else 'inactive', fg=unit_color)}"
        f" ({'enabled' if unit_enabled else 'disabled'})"
    )

    if _UNIT_PATH.exists():
        click.echo(f"  Unit file:        {_UNIT_PATH} (present)")
    else:
        click.echo(click.style(f"  Unit file:        {_UNIT_PATH} (MISSING - run install-service)", fg="yellow"))

    if clients:
        click.echo(f"  Connected clients ({len(clients)}):")
        for c in clients:
            click.echo(f"    {c}")
    else:
        click.echo("  Connected clients: none")

    if nm_state != "activated":
        click.echo()
        click.echo(
            click.style(
                "AP is DOWN. Run: sddc gb10 ap up",
                fg="yellow",
            )
        )
    if not unit_enabled:
        click.echo()
        click.echo(
            click.style(
                "System service not installed. Run: sddc gb10 ap install-service",
                fg="yellow",
            )
        )


@ap.command("up")
def up() -> None:
    """Bring up the DellDemo-AP hotspot (idempotent)."""
    if _ap_nm_state() == "activated":
        click.echo(click.style(f"{_AP_CON_NAME}: already active", fg="green"))
        return
    if not _ap_conn_exists():
        raise SddcError(f"NM connection {_AP_CON_NAME!r} not found. Create it with: meeting-scribe wifi ap-up")
    r = subprocess.run(
        ["sudo", "nmcli", "con", "up", _AP_CON_NAME],
        capture_output=True,
        text=True,
        check=False,
    )
    if r.returncode != 0:
        raise SddcError(f"nmcli con up {_AP_CON_NAME!r} failed: {r.stderr.strip()[:200]}")
    click.echo(click.style(f"{_AP_CON_NAME}: activated", fg="green"))


@ap.command("down")
def down() -> None:
    """Take the AP down (operator-only; does not stop the system service)."""
    if _ap_nm_state() != "activated":
        click.echo(click.style(f"{_AP_CON_NAME}: already inactive", fg="yellow"))
        return
    r = subprocess.run(
        ["sudo", "nmcli", "con", "down", _AP_CON_NAME],
        capture_output=True,
        text=True,
        check=False,
    )
    if r.returncode != 0:
        raise SddcError(f"nmcli con down {_AP_CON_NAME!r} failed: {r.stderr.strip()[:200]}")
    click.echo(
        click.style(
            f"{_AP_CON_NAME}: deactivated. Note: gb10-hotspot.service will re-activate it on next boot.",
            fg="yellow",
        )
    )
    click.echo("To stop the system service too: sudo systemctl stop gb10-hotspot.service")
