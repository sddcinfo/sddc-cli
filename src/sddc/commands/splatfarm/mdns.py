"""sddc splatfarm mdns - host-side Bonjour advertiser for zero-config phone discovery.

The iOS app's discovery cascade ends with a Bonjour browse for ``_splathaus._tcp``,
reading the coordinator's TLS fingerprint from the service's ``fp`` TXT record - but
**the pod never advertises**: a k3s pod can't multicast across the CNI boundary onto
the node's AP interface. So we advertise from the GB10 HOST instead, where avahi sees
the splatfarm-field AP subnet directly. With this running, a phone on the AP discovers
``10.42.0.1:8443`` + the pinned fingerprint with NO QR (first contact becomes
zero-touch; the QR/pairing path stays as a fallback).

Implementation: the system ``avahi-publish-service`` (avahi-daemon is already active
on the GB10) - no new Python dependency, fully offline. The TXT ``fp`` is read live
from the running pod's own ``splatfarm pairing-qr`` JSON, so the advertised pin always
matches what the coordinator actually serves.

    sddc splatfarm mdns serve            # foreground advertiser (what the unit runs)
    sddc splatfarm mdns up | down        # start/stop the systemd unit
    sddc splatfarm mdns status           # unit + avahi-daemon state + advertised fp
    sddc splatfarm mdns install-service  # write+enable splatfarm-mdns.service

`sddc k3s mode splat` starts this automatically; any other mode stops it.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import click

from sddc.commands.splatfarm._core import (
    SPLATFARM_NAMESPACE,
    _kubectl,
    _pod_name,
)
from sddc.commands.splatfarm._group import splatfarm
from sddc.output import SddcError

# Bonjour service the iOS CoordinatorBrowser browses for (see splathaus
# Core/Net/CoordinatorBrowser.swift: service type "_splathaus._tcp", TXT key "fp").
_SERVICE_NAME = "splatfarm"
_SERVICE_TYPE = "_splathaus._tcp"
_COORD_PORT = 8443
# The fixed field-AP gateway IP. Advertised in TXT (`host=`) because the GB10 is multi-homed:
# its `.local` hostname resolves to the LAN IP (unreachable from the AP), so the phone must be
# told the AP IP to connect to.
_AP_GATEWAY_IP = "10.42.0.1"

_MDNS_UNIT = "splatfarm-mdns.service"
_UNIT_PATH = Path("/etc/systemd/system") / _MDNS_UNIT


# ── fingerprint (read live from the pod) ──────────────────────────────────────


def coordinator_fingerprint() -> str | None:
    """The coordinator's pinned TLS fingerprint (hex), read from the running pod's
    own ``splatfarm pairing-qr --no-qr`` JSON, or None if the pod isn't up.

    Exec'ing the pod (rather than reading a file) guarantees the advertised pin is
    the SAME identity the coordinator serves with - the pairing.py contract."""
    pod = _pod_name()
    if not pod:
        return None
    res = _kubectl(
        [
            "exec",
            "-n",
            SPLATFARM_NAMESPACE,
            pod,
            "--",
            "splatfarm",
            "pairing-qr",
            "--host",
            "10.42.0.1",
            "--port",
            str(_COORD_PORT),
            "--no-qr",
        ],
        timeout=30,
    )
    out = (res.stdout or "").strip()
    if res.returncode != 0 or not out:
        return None
    # The payload line is JSON: {"v":1,"hosts":[...],"port":8443,"fp":"<hex>"}.
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("{") and '"fp"' in line:
            try:
                return str(json.loads(line).get("fp") or "") or None
            except json.JSONDecodeError:
                continue
    return None


# ── unit / process management ─────────────────────────────────────────────────


def _avahi_publish_bin() -> str:
    for cand in ("avahi-publish-service", "avahi-publish"):
        p = shutil.which(cand)
        if p:
            return p
    raise SddcError("avahi-publish not found (install avahi-utils; avahi-daemon must be active).")


def _unit_active() -> bool:
    r = subprocess.run(["systemctl", "is-active", _MDNS_UNIT], capture_output=True, text=True, check=False)
    return r.stdout.strip() == "active"


def _ensure_unit() -> None:
    """Write/enable the splatfarm-mdns unit if absent (idempotent; needs sudo)."""
    if _UNIT_PATH.exists():
        return
    sddc_bin = shutil.which("sddc") or "/usr/local/bin/sddc"
    content = f"""\
[Unit]
Description=splatfarm field mDNS advertiser (_splathaus._tcp for zero-config phone discovery)
After=avahi-daemon.service NetworkManager.service
Wants=avahi-daemon.service

[Service]
Type=simple
ExecStart={sddc_bin} splatfarm mdns serve
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
"""
    w = subprocess.run(["sudo", "tee", str(_UNIT_PATH)], input=content, capture_output=True, text=True, check=False)
    if w.returncode != 0:
        raise SddcError(f"could not write {_UNIT_PATH}: {w.stderr.strip()[:200]}")
    subprocess.run(["sudo", "systemctl", "daemon-reload"], check=False)
    subprocess.run(["sudo", "systemctl", "enable", _MDNS_UNIT], check=False)


def start_advertiser() -> tuple[bool, str]:
    """Ensure+start the mDNS advertiser (called by `sddc k3s mode splat`)."""
    if shutil.which("avahi-publish-service") is None and shutil.which("avahi-publish") is None:
        return True, "avahi-publish absent - skipped (no host mDNS)"
    try:
        _ensure_unit()
    except SddcError as e:
        return False, str(e)
    if _unit_active():
        subprocess.run(["sudo", "systemctl", "restart", _MDNS_UNIT], check=False)
        return True, f"{_MDNS_UNIT}: restarted (fp refreshed)"
    r = subprocess.run(["sudo", "systemctl", "start", _MDNS_UNIT], capture_output=True, text=True, check=False)
    if r.returncode != 0:
        return False, f"{_MDNS_UNIT} start failed: {r.stderr.strip()[:160]}"
    return True, f"{_MDNS_UNIT}: started"


def stop_advertiser() -> tuple[bool, str]:
    """Stop the mDNS advertiser (called when leaving splat mode)."""
    if not _UNIT_PATH.exists():
        return True, f"{_MDNS_UNIT}: not installed (skip)"
    if not _unit_active():
        return True, f"{_MDNS_UNIT}: already stopped"
    r = subprocess.run(["sudo", "systemctl", "stop", _MDNS_UNIT], capture_output=True, text=True, check=False)
    if r.returncode != 0:
        return False, f"{_MDNS_UNIT} stop failed: {r.stderr.strip()[:160]}"
    return True, f"{_MDNS_UNIT}: stopped"


# ── commands ──────────────────────────────────────────────────────────────────


@splatfarm.group("mdns")
def mdns() -> None:
    """Host-side Bonjour advertiser so phones auto-discover the pod on the AP."""


@mdns.command("serve")
def serve() -> None:
    """Foreground: advertise _splathaus._tcp with the live coordinator fingerprint.

    Blocks (this is what the systemd unit runs). avahi-publish-service holds the
    record until killed; if the pod isn't up yet we still advertise host+port so the
    phone can find it (fp omitted → the phone falls back to QR/remembered pinning)."""
    bin_ = _avahi_publish_bin()
    fp = coordinator_fingerprint()
    # Advertise the AP IP explicitly so the phone connects to 10.42.0.1 instead of re-resolving
    # the multi-homed `.local` hostname (which points at the unreachable LAN IP).
    txt = [f"host={_AP_GATEWAY_IP}"]
    if fp:
        txt.append(f"fp={fp}")
    if not fp:
        click.secho(
            "WARNING: coordinator fingerprint unavailable (pod down?) - advertising host/port without fp.", fg="yellow"
        )
    cmd = [bin_, _SERVICE_NAME, _SERVICE_TYPE, str(_COORD_PORT), *txt]
    click.echo(f"advertising {_SERVICE_TYPE} :{_COORD_PORT} {'fp=' + fp[:12] + '…' if fp else '(no fp)'}")
    # exec-style: run in the foreground, propagate signals to avahi-publish.
    raise SystemExit(subprocess.run(cmd, check=False).returncode)


@mdns.command("up")
def up() -> None:
    """Start the mDNS advertiser systemd unit."""
    ok, msg = start_advertiser()
    click.secho(msg, fg="green" if ok else "red")
    if not ok:
        raise SddcError(msg)


@mdns.command("down")
def down() -> None:
    """Stop the mDNS advertiser systemd unit."""
    ok, msg = stop_advertiser()
    click.secho(msg, fg="green" if ok else "red")


@mdns.command("install-service")
def install_service() -> None:
    """Write + enable the splatfarm-mdns systemd unit (idempotent)."""
    _ensure_unit()
    click.secho(f"{_MDNS_UNIT} installed + enabled.", fg="green")
    click.echo("  Start it with: sddc splatfarm mdns up  (or `sddc k3s mode splat`).")


@mdns.command("status")
def status() -> None:
    """Show the advertiser unit state, avahi-daemon, and the advertised fingerprint."""
    avahi = subprocess.run(
        ["systemctl", "is-active", "avahi-daemon"], capture_output=True, text=True, check=False
    ).stdout.strip()
    unit_state = "active" if _unit_active() else ("installed" if _UNIT_PATH.exists() else "absent")
    fp = coordinator_fingerprint()
    click.secho("Splat mDNS advertiser", bold=True)
    click.echo(f"  Service:       {_SERVICE_TYPE} :{_COORD_PORT}")
    click.echo(f"  Unit:          {click.style(unit_state, fg='green' if unit_state == 'active' else 'yellow')}")
    click.echo(f"  avahi-daemon:  {click.style(avahi, fg='green' if avahi == 'active' else 'red')}")
    click.echo(f"  Coordinator fp:{(' ' + fp) if fp else ' (unavailable - pod down?)'}")
