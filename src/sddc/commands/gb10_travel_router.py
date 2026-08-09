"""`sddc gb10 travel-router` - local AP+STA travel-router orchestration.

Split out of ``gb10.py`` to keep it under the 1000-line hard limit. Registers
the ``travel-router`` group on the shared ``gb10`` group as an import
side-effect (cli.py imports this module), mirroring gb10_apt / gb10_firmware.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import click

from sddc.commands.gb10 import _ok, _step, _warn, gb10
from sddc.output import SddcError

__all__ = ["travel_router"]

# ── Travel-router orchestration (runs locally on the GB10) ───────────────

# Dell-site defaults. Channel 36 is non-DFS, so the MT7925 can run AP + STA on
# one radio without a DFS CAC stall (a DFS channel makes the AP fail to start).
_TR_UPSTREAM_SSID = "DellEfficiency_Guest"
_TR_AP_SSID = "Dell Meeting Demo 1618"
_TR_CHANNEL = 36


def _run_local(cmd, *, timeout=180):
    """Run a local meeting-scribe/sddc command; return CompletedProcess."""

    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)


def _last_line(proc) -> str:
    out = (proc.stdout or proc.stderr or "").strip()
    return out.splitlines()[-1] if out else ""


# Iface name owned by meeting-scribe for the upstream WiFi association.
# Kept in sync with meeting_scribe.wifi_sta.STA_IFACE; hard-coded here so
# this module stays usable without importing the meeting-scribe package.
_STA_IFACE = "wlan_sta"
_STA_PREFERRED_METRIC = 50


def _force_sta_preferred() -> bool:
    """Force the active STA NM profile's route-metric below the wired LAN's.

    Safety belt for prod meeting-scribe builds that don't yet ship the
    ``wifi wan prefer-sta`` subcommand (introduced on dev/main as part of
    the travel-router work). Idempotent - re-running with the metric
    already at the preferred value is a no-op the kernel + NM handle
    cleanly. No-op if no meeting-scribe-owned STA is active.
    """

    proc = subprocess.run(
        ["nmcli", "-t", "-f", "NAME,DEVICE", "con", "show", "--active"],
        capture_output=True,
        text=True,
        check=False,
    )
    name = None
    for line in proc.stdout.splitlines():
        n, _, dev = line.partition(":")
        if n.startswith("meeting-scribe-sta-") and dev == _STA_IFACE:
            name = n
            break
    if not name:
        return False
    subprocess.run(
        ["sudo", "nmcli", "con", "modify", name, "ipv4.route-metric", str(_STA_PREFERRED_METRIC)],
        check=False,
    )
    subprocess.run(["sudo", "nmcli", "con", "up", name], check=False)
    return True


@gb10.group("travel-router")
def travel_router():
    """Run the GB10 as a portable travel-router (WiFi-STA uplink + AP + NAT).

    Idempotent bring-up: serve an open (OWE) AP for laptops, associate the
    WiFi-STA to an upstream network on a non-DFS channel, authenticate its
    captive portal (Cisco ISE), prefer that uplink over wired, and NAT
    admin-authenticated clients out. Composed from the meeting-scribe wifi
    primitives so it's safe to re-run and to call at boot.
    """


@travel_router.command("up")
@click.option("--ssid", default=_TR_UPSTREAM_SSID, show_default=True, help="Upstream WiFi SSID to repeat.")
@click.option("--ap-ssid", default=_TR_AP_SSID, show_default=True, help="Open (OWE) AP SSID served to laptops.")
@click.option(
    "--channel",
    default=_TR_CHANNEL,
    show_default=True,
    type=int,
    help="Non-DFS 5 GHz channel for AP + STA coexistence.",
)
@click.option(
    "--warp",
    is_flag=True,
    default=False,
    hidden=True,
    help="DEPRECATED - WARP is now operator-initiated. "
    "Run `sddc gb10 warp up` AFTER the upstream portal is "
    "cleared. Passing this flag now errors out.",
)
def travel_router_up(ssid, ap_ssid, channel, warp):
    """Bring up the full travel-router stack (idempotent).

    \b
    WARP is intentionally NOT brought up here. Free-tier wgcf WARP has
    no client-side captive-portal detection (the feature lives in the
    Cloudflare Zero-Trust client), so auto-launching it across a hotel
    captive uplink sabotages its own DNS path. After this command
    succeeds and the operator has cleared the upstream captive portal
    from their phone, the operator runs `sddc gb10 warp up` explicitly
    - the WARP gate refuses to start unless STA reports
    `connectivity=full`, so it's a one-line manual step that can't
    misfire.
    """
    if warp:
        raise SddcError(
            "--warp has been removed. Run `sddc gb10 warp up` after the "
            "upstream captive portal is cleared. The WARP gate refuses to "
            "start unless STA connectivity is `full`, preventing the "
            "captive-portal sabotage this flag used to cause."
        )
    # 1. AP first so the radio settles on the non-DFS channel; the STA then
    # associates on that same channel (single-radio AP+STA constraint).
    _step(f"AP {ap_ssid!r} (admin/OWE, ch{channel})")
    r = _run_local(
        ["meeting-scribe", "wifi", "up", "--mode", "admin", "--ssid", ap_ssid, "--band", "a", "--channel", str(channel)]
    )
    if r.returncode != 0:
        raise SddcError(f"AP bring-up failed: {r.stderr.strip()[:200]}")
    _ok()

    # 2. STA uplink (now constrained to the AP's non-DFS channel).
    # --ssid alone errors when the user has multiple saved profiles for
    # the same SSID (band-auto + BSSID-pinned, etc.); fall back to the
    # operator-marked "Active:" profile id from `profiles ls`.
    _step(f"WiFi-STA uplink {ssid!r}")
    r = _run_local(["meeting-scribe", "wifi", "wan", "up", "--ssid", ssid])
    if r.returncode != 0:
        active_id = None
        ls = _run_local(["meeting-scribe", "wifi", "wan", "profiles", "ls"])
        for line in (ls.stdout or "").splitlines():
            if line.startswith("Active:"):
                active_id = line.split(":", 1)[1].strip() or None
                break
        if active_id:
            r = _run_local(["meeting-scribe", "wifi", "wan", "up", "--id", active_id])
        if r.returncode != 0:
            # Print the full stderr separately so a Python traceback isn't
            # silently truncated; SddcError keeps the headline tight.
            click.echo(r.stderr.rstrip(), err=True)
            raise SddcError(f"STA uplink failed (full stderr above): {(r.stderr.splitlines() or [''])[-1].strip()}")
    _ok()

    # 3. Captive-portal sign-in (idempotent - no-op if already online).
    _step("Captive-portal sign-in (Cisco ISE)")
    r = _run_local(["meeting-scribe", "wifi", "wan", "portal-login", "--ssid", ssid])
    if r.returncode != 0:
        _warn(f"portal-login: {_last_line(r) or 'failed'} (continuing - may already be authed)")
    else:
        _ok(_last_line(r) or "online")

    # 4. Prefer the STA uplink over the wired LAN. Try the meeting-scribe
    # helper first (dev/main); always run the direct nmcli safety belt
    # after so the metric flips even on a prod build that lacks the
    # helper. Both paths are idempotent.
    _step("Prefer STA uplink over wired LAN")
    _run_local(["meeting-scribe", "wifi", "wan", "prefer-sta", "--on"])
    _force_sta_preferred()
    _ok()

    # 5. Egress: captive (NAT gated on admin /auth sign-in).
    _step("Egress mode: captive (auth-gated NAT)")
    _run_local(["meeting-scribe", "wifi", "wan", "mode", "set", "captive"])
    _ok()

    # WARP is intentionally NOT brought up here. See the docstring. The
    # operator runs `sddc gb10 warp up` after clearing the upstream
    # captive portal from their phone; that command is gated on STA
    # connectivity=full so it can't sabotage its own DNS.

    click.echo()
    click.secho("travel-router up.", fg="green", bold=True)
    click.echo(f"  Join open AP {ap_ssid!r} → https://10.42.0.1 → admin sign-in → internet.")
    click.echo("  Once online (browser shows the meeting): `sddc gb10 warp up`.")


@travel_router.command("down")
def travel_router_down():
    """Tear down the STA uplink + AP (wired LAN left intact)."""
    _step("Tearing down travel-router (STA + AP)")
    _run_local(["meeting-scribe", "wifi", "wan", "down"])
    _run_local(["meeting-scribe", "wifi", "down"])
    _ok("down")


@travel_router.command("reset")
@click.option(
    "--ap-down/--keep-ap",
    default=False,
    show_default=True,
    help="Also tear down the local AP (10.42.0.1). Default keeps the AP up "
    "so you retain admin access to the appliance even after a reset.",
)
def travel_router_reset(ap_down):
    """Emergency reset: stop travel-router, return to wired-LAN-only.

    Use this when the travel-router stack is misbehaving and you want to
    drop back to a known-good state served by the wired interface:

    \b
      1. Disable the boot unit so it does NOT re-fire on next reboot.
      2. Tear down the WARP WireGuard tunnel.
      3. Tear down the WiFi-STA uplink.
      4. (Optionally) tear down the local AP - by default the AP is kept up
         so you can still SSH/HTTPS to 10.42.0.1.

    Idempotent - every step tolerates "already down" / "no such unit".
    """

    _step("1. Disable boot unit (sddc-travel-router.service)")
    subprocess.run(
        ["systemctl", "--user", "disable", "--now", "sddc-travel-router.service"],
        check=False,
        capture_output=True,
        text=True,
    )
    # Reset failed-state too so `is-active` doesn't read "failed" forever.
    subprocess.run(
        ["systemctl", "--user", "reset-failed", "sddc-travel-router.service"],
        check=False,
        capture_output=True,
        text=True,
    )
    _ok("disabled")

    _step("2. WARP tunnel down")
    r = _run_local(["sddc", "gb10", "warp", "down"])
    _ok() if r.returncode == 0 else _warn(_last_line(r) or "warp down had nothing to do")

    _step("3. WiFi-STA uplink down")
    r = _run_local(["meeting-scribe", "wifi", "wan", "down"])
    _ok() if r.returncode == 0 else _warn(_last_line(r) or "STA was not up")

    if ap_down:
        _step("4. AP down")
        r = _run_local(["meeting-scribe", "wifi", "down"])
        _ok() if r.returncode == 0 else _warn(_last_line(r) or "AP was not up")
    else:
        _step("4. AP left UP (use --ap-down to also tear it down)")
        _ok("kept (admin access on 10.42.0.1)")

    # Final visibility - show the default route so the operator can SEE
    # they're back on wired (no extra clicks).
    routes = subprocess.run(
        ["ip", "route", "show", "default"],
        capture_output=True,
        text=True,
        check=False,
    )
    click.echo()
    click.secho("LAN mode restored.", fg="green", bold=True)
    for line in (routes.stdout or "").splitlines():
        click.echo(f"  {line}")
    click.echo("  Re-enable the travel-router: `sddc gb10 travel-router install-boot`")


@travel_router.command("status")
def travel_router_status():
    """Show AP + uplink + egress state."""
    for label, cmd in (
        ("AP", ["meeting-scribe", "wifi", "status"]),
        ("WAN", ["meeting-scribe", "wifi", "wan", "status"]),
    ):
        r = _run_local(cmd, timeout=30)
        click.echo(click.style(f"── {label} ──", fg="cyan"))
        click.echo((r.stdout or r.stderr).rstrip())


@travel_router.command("install-boot")
@click.option("--warp/--no-warp", default=True, show_default=True, help="Include WARP restore in the boot bring-up.")
def travel_router_install_boot(warp):
    """Install a systemd --user unit that runs `travel-router up` at boot.

    Idempotent. The unit runs once after meeting-scribe.service + the network
    so the appliance comes up as a travel-router unattended. Remove with
    ``systemctl --user disable --now sddc-travel-router.service``.
    """
    import subprocess

    sddc_bin = shutil.which("sddc") or os.path.expanduser("~/.local/bin/sddc")
    warp_flag = " --warp" if warp else ""
    # The systemd --user default PATH is just the system bins; meeting-scribe
    # and sddc live in ~/.local/bin (and mise's installs dir). Without an
    # explicit PATH the orchestrator fails with FileNotFoundError: 'meeting-
    # scribe'. Pin the dirs we actually need so the unit doesn't depend on
    # a login shell having sourced .profile.
    home = str(Path.home())
    unit_path = ":".join(
        [
            f"{home}/.local/bin",
            f"{home}/.local/share/mise/installs/python/3.14.4/bin",
            "/usr/local/sbin",
            "/usr/local/bin",
            "/usr/sbin",
            "/usr/bin",
            "/sbin",
            "/bin",
        ]
    )
    unit_dir = Path.home() / ".config/systemd/user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit = unit_dir / "sddc-travel-router.service"
    unit.write_text(
        "[Unit]\n"
        "Description=GB10 travel-router bring-up (WiFi-STA uplink + AP + NAT)\n"
        "After=meeting-scribe.service network-online.target\n"
        "Wants=meeting-scribe.service\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        "RemainAfterExit=yes\n"
        f'Environment="PATH={unit_path}"\n'
        f"ExecStart={sddc_bin} gb10 travel-router up{warp_flag}\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )
    _step(f"wrote {unit}")
    for args in (["daemon-reload"], ["enable", "sddc-travel-router.service"]):
        subprocess.run(["systemctl", "--user", *args], check=False, capture_output=True, text=True)
    _ok("enabled - runs at boot; test now via `systemctl --user start sddc-travel-router.service`")
