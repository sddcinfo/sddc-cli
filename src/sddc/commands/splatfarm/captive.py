"""sddc splatfarm captive - offline captive-portal SUCCESS responder for the field AP.

The splat field hub is an OPEN network that must work **with or without internet**. Every OS
probes for a captive portal on join (iOS GETs http://captive.apple.com/hotspot-detect.html
expecting the body "Success"); with no local answer and no uplink it shows the "no internet"
/ CNA sheet and keeps the Wi-Fi limited, so the app's socket to the coordinator never
connects. This serves success on :80 so the join is clean, internet or not, and the app
reaches 10.42.0.1:8443 immediately.

**The probe-host DNS pinning lives in the field-AP dnsmasq now** (`ap.build_field_dnsmasq_conf`
folds in `_PROBE_HOSTS` - one resolver for the field AP, since the AP moved off NM `ipv4.method
shared` to a hostapd + dedicated dnsmasq backend). This module therefore only owns the **:80
success responder** and the **meeting-scribe-net handoff**: meeting-scribe's `meeting-scribe-net`
user daemon runs a real *login* portal on the same :80 (forced-CNA), the opposite of what splat
wants, so splat mode SUSPENDS it (freeing :80 for our responder) and `mode scribe` restores it.
**`:4443` (the sddc admin console) is a separate service and is never touched.** Every step is
reversible and a no-op off the GB10.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import click

from sddc.commands.splatfarm._group import splatfarm
from sddc.output import SddcError

_AP_IFACE = "wlP9s9"  # GB10 AP radio (presence = on-box)
_AP_GATEWAY_IP = "10.42.0.1"
# Canonical splat radio-claim flag (single source of truth is ap._RADIO_CLAIMED_FLAG;
# test_splatfarm asserts these two stay equal). Mirrored here so the unit's
# ConditionPathExists gate and start/stop flag handling don't import a private name.
_RADIO_CLAIMED_FLAG = "/run/splatfarm/radio-claimed"
_UNIT_PATH = Path("/etc/systemd/system/splatfarm-captive.service")
_MS_NET_UNIT = "meeting-scribe-net.service"
_MS_NET_USER = "delladmin"  # UID 1002 user manager
_MS_MAIN_UNITS = ("meeting-scribe.service", "meeting-scribe-dev.service")  # :443 servers that own the radio AP

# OS captive-probe hosts pinned to the gateway so the local responder answers them with no
# uplink. Deliberately NOT a full walled-garden: the app reaches the coordinator by IP, and
# pinning only the probe hosts avoids hijacking unrelated DNS.
_PROBE_HOSTS = (
    "captive.apple.com",  # iOS / macOS (primary)
    "connectivitycheck.gstatic.com",  # Android
    "clients3.google.com",  # Android (generate_204)
    "www.msftconnecttest.com",  # Windows
    "detectportal.firefox.com",  # Firefox
)

# Apple expects EXACTLY this body on the HTTP probe.
_APPLE_SUCCESS = b"<HTML><HEAD><TITLE>Success</TITLE></HEAD><BODY>Success</BODY></HTML>\n"

_COORD_PORT = 8443
# Cache the coordinator fingerprint (exec'ing the pod is ~1s) so the phone's first-contact
# fetch is instant and repeated probes don't hammer kubectl. Short TTL so a pod/CA rotation is
# picked up within a minute.
_FP_TTL_S = 60.0
_fp_cache: dict[str, float | str] = {}
_fp_lock = __import__("threading").Lock()


def _coordinator_info_json() -> bytes | None:
    """The field coordinator's `{hosts, port, fp}` as JSON bytes, or None if the pod's
    fingerprint can't be read. This is the IP-DIRECT discovery the phone uses on the field hub:
    it joins the AP (fixed gw 10.42.0.1), GETs this over the captive :80, and connects to
    10.42.0.1:8443 with the pinned fp - NO mDNS/Bonjour (which is unreliable over the
    single-radio 6GHz AP). Same trust level as the mDNS `fp=` TXT, just delivered over HTTP."""
    import json
    import time

    from sddc.commands.splatfarm.mdns import coordinator_fingerprint

    now = time.time()
    with _fp_lock:
        cached_fp = _fp_cache.get("fp")
        cached_at = float(_fp_cache.get("at", 0.0))
        if isinstance(cached_fp, str) and cached_fp and (now - cached_at) < _FP_TTL_S:
            fp: str | None = cached_fp
        else:
            fp = coordinator_fingerprint()
            if fp:
                _fp_cache["fp"] = fp
                _fp_cache["at"] = now
    if not fp:
        return None
    return json.dumps({"v": 1, "hosts": [_AP_GATEWAY_IP], "port": _COORD_PORT, "fp": fp}).encode()


def _sh(*args: str, sudo: bool = False, check: bool = False) -> subprocess.CompletedProcess:
    cmd = ["sudo", *args] if sudo else list(args)
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=check)
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, 127, "", "not found")


def captive_managed_here() -> bool:
    """True only on the GB10 (the AP radio exists). Off-box (Mac/amd-gaming) every entrypoint
    is a clean no-op."""
    return Path(f"/sys/class/net/{_AP_IFACE}").exists()


def _ms_net(action: str) -> tuple[bool, str]:
    """stop/start meeting-scribe's network daemon (a `delladmin` *user* service). No-op if the
    user manager isn't present."""
    r = _sh("systemctl", "--user", "-M", f"{_MS_NET_USER}@.host", action, _MS_NET_UNIT, sudo=True)
    if r.returncode == 0:
        return True, f"meeting-scribe-net: {action}"
    return False, f"meeting-scribe-net {action} WARN: {r.stderr.strip()[:120]}"


def _ms_main(action: str) -> tuple[bool, str]:
    """stop/start meeting-scribe's MAIN web servers (the :443 PROD + DEV services that own the
    DellDemo-AP / "Dell Meeting 9416" on the single MT7925). Splat mode takes the radio + :443,
    so BOTH go down WITH the k3s GPU side (operator: ABSOLUTELY mutually exclusive, never both at
    once). No-op per-unit if the user manager / unit is absent."""
    oks: list[bool] = []
    for unit in _MS_MAIN_UNITS:
        r = _sh("systemctl", "--user", "-M", f"{_MS_NET_USER}@.host", action, unit, sudo=True)
        oks.append(r.returncode == 0)
    if all(oks):
        return True, f"meeting-scribe(:443 prod+dev): {action}"
    return False, f"meeting-scribe(:443) {action}: some units absent/failed (ok if dev not installed)"


def start_captive() -> tuple[bool, str]:
    """Take the :80 layer over for splat: suspend meeting-scribe's login portal (frees :80) and
    (re)start our success responder. The probe-host DNS pinning is handled by the field-AP
    dnsmasq (`ap.build_field_dnsmasq_conf`), not here. Idempotent."""
    if not captive_managed_here():
        return True, "captive: not GB10 (skip)"
    msgs: list[str] = []
    _, m = _ms_net("stop")
    msgs.append(m)
    # Operator: meeting-scribe (the :443 server + DellDemo-AP owner) goes DOWN with the k3s GPU
    # side in splat mode - frees :443 for the splat viewer and yields the MT7925 radio.
    _, mmain = _ms_main("stop")
    msgs.append(mmain)

    # Claim the radio BEFORE starting the responder. The unit is gated on this flag
    # (ConditionPathExists), and meeting-scribe's wifi guard stands down on it, so it
    # MUST be set first: mode.py runs start_captive() before activate_field_ap (which
    # also sets it), so without this the gated unit would condition-skip here.
    from sddc.commands.splatfarm.ap import set_radio_claimed

    set_radio_claimed(True)
    install_unit()
    r = _sh("systemctl", "restart", "splatfarm-captive.service", sudo=True)
    msgs.append("responder: started" if r.returncode == 0 else f"responder WARN: {r.stderr.strip()[:120]}")
    return True, "; ".join(msgs)


def stop_captive(restore_web: bool = True) -> tuple[bool, str]:
    """Restore meeting-scribe's network layer (leaving splat mode): stop our responder and
    restart meeting-scribe-net. Idempotent.

    restore_web=False is the aidp posture: aidp's console pod owns :443 via a
    hostPort, so the scribe web tier must stay DOWN while the net daemon and
    the scribe AP come back (WiFi clients still reach the box, and the box's
    one primary UI on :443 is the active mode's, per the port contract).
    """
    if not captive_managed_here():
        return True, "captive: not GB10 (skip)"
    _sh("systemctl", "stop", "splatfarm-captive.service", sudo=True)
    # Release the radio claim BEFORE restarting meeting-scribe: its units ExecCondition-skip
    # while the flag is present, so they must see it cleared to actually start. mode.py's
    # restore_scribe_ap() also clears it (idempotent), but it runs AFTER this, so clearing
    # here is what lets the scribe units come back when leaving splat.
    from sddc.commands.splatfarm.ap import set_radio_claimed

    set_radio_claimed(False)
    _, m = _ms_net("start")
    action = "start" if restore_web else "stop"
    _, mmain = _ms_main(action)
    return True, "; ".join(["responder: stopped", m, mmain])


def _write_root(path: Path, content: str) -> None:
    """Write a root-owned file via sudo tee."""
    r = subprocess.run(["sudo", "tee", str(path)], input=content, capture_output=True, text=True, check=False)
    if r.returncode != 0:
        raise SddcError(f"could not write {path}: {r.stderr.strip()[:200]}")


def install_unit() -> None:
    """Write the responder systemd unit (idempotent). Runs `sddc splatfarm captive serve` as
    root so it can bind :80. Pins PYTHONPATH to whichever sddc package is actually running (so a
    frozen /opt/sddc-cli install still loads this command via the dev checkout, same pattern as
    the mdns advertiser) - a no-op once the box runs the packaged code.

    This is a MODE-managed service, NOT a boot service, so it is deliberately neither enabled nor
    given an `[Install] WantedBy=`:

    * `/run/splatfarm/radio-claimed` lives on tmpfs and is cleared on every boot, so the box
      ALWAYS cold-boots into meeting-scribe mode, where `meeting-scribe-net` owns 10.42.0.1:80.
      An autostarting captive responder raced that net daemon for :80 and, because the net daemon
      fails fast on EADDRINUSE and trips its systemd start-limit, left meeting-scribe with no
      captive for the whole boot. The responder is started ONLY by `start_captive()` when entering
      splat mode.
    * As defense in depth it also carries `ConditionPathExists` on the radio-claim flag, so even a
      stray manual `systemctl start` in scribe mode cleanly condition-skips instead of squatting
      :80. `start_captive()` sets the flag before starting it, so a real splat entry passes.

    `install_unit()` actively `disable`s the unit to remediate boxes provisioned before this fix
    (they shipped it enabled with `WantedBy=multi-user.target`)."""
    import sddc as _sddc

    src_path = str(Path(_sddc.__file__).resolve().parents[1])  # .../src
    sddc_bin = _sh("bash", "-lc", "command -v sddc").stdout.strip() or "/usr/local/bin/sddc"
    unit = f"""[Unit]
Description=splatfarm offline captive-portal success responder (:80)
After=network.target
# Mode gate: only serve when splat owns the shared MT7925 radio. In scribe mode this flag is
# absent (tmpfs, cleared at boot), so the unit cleanly condition-skips instead of racing
# meeting-scribe-net for 10.42.0.1:80. Started only by `sddc splatfarm captive up` / mode splat.
ConditionPathExists={_RADIO_CLAIMED_FLAG}

[Service]
Environment=PYTHONPATH={src_path}
ExecStart={sddc_bin} splatfarm captive serve
Restart=on-failure
RestartSec=2
"""
    _write_root(_UNIT_PATH, unit)
    _sh("systemctl", "daemon-reload", sudo=True)
    # Mode-managed, never boot-managed: ensure it is NOT enabled. `disable` also remediates
    # pre-fix boxes that had it enabled (WantedBy=multi-user.target) and racing :80 at boot.
    _sh("systemctl", "disable", "splatfarm-captive.service", sudo=True)


# ── The responder ────────────────────────────────────────────────────────────


def _serve() -> None:
    """Block serving success on :80. Answers each OS's captive probe so the join is clean
    with no internet; a catch-all returns Apple's Success body (harmless for other probes)."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_a):  # quiet
            pass

        def _send(self, code: int, body: bytes = b"", ctype: str = "text/html") -> None:
            self.send_response(code)
            if body:
                self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if body:
                self.wfile.write(body)

        def do_GET(self) -> None:
            p = self.path.split("?", 1)[0]
            if p in ("/coordinator", "/coordinator.json"):
                # IP-direct discovery for the phone: the field coordinator's {hosts,port,fp}.
                # 503 (not Success) when the pod's fp is unavailable so the app can retry/fall
                # back rather than treat a captive-success page as a coordinator.
                info = _coordinator_info_json()
                if info:
                    self._send(200, info, "application/json")
                else:
                    self._send(503, b'{"error":"coordinator unavailable"}', "application/json")
            elif p in ("/generate_204", "/gen_204"):
                self._send(204)  # Android
            elif p == "/ncsi.txt":
                self._send(200, b"Microsoft NCSI", "text/plain")  # Windows
            elif p == "/connecttest.txt":
                self._send(200, b"Microsoft Connect Test", "text/plain")
            elif p == "/success.txt":
                self._send(200, b"success\n", "text/plain")  # Firefox
            else:
                self._send(200, _APPLE_SUCCESS)  # iOS/macOS + catch-all

    ThreadingHTTPServer((_AP_GATEWAY_IP, 80), Handler).serve_forever()


# ── Command group ────────────────────────────────────────────────────────────


@splatfarm.group("captive")
def captive() -> None:
    """The offline captive-portal success responder for the splat field AP."""


@captive.command("serve")
def serve() -> None:
    """Run the success responder in the foreground (what the systemd unit execs)."""
    _serve()


@captive.command("up")
def up() -> None:
    """Take the captive layer over for splat (suspend meeting-scribe, success-only DNS + :80)."""
    ok, msg = start_captive()
    click.secho(msg, fg="green" if ok else "red")


@captive.command("down")
def down() -> None:
    """Restore meeting-scribe's captive portal (leaving splat mode)."""
    ok, msg = stop_captive()
    click.secho(msg, fg="green" if ok else "red")


@captive.command("status")
def status() -> None:
    """Show which captive layer is active."""
    responder = _sh("systemctl", "is-active", "splatfarm-captive.service").stdout.strip()
    ms_net = (
        _sh("systemctl", "--user", "-M", f"{_MS_NET_USER}@.host", "is-active", _MS_NET_UNIT).stdout.strip() or "unknown"
    )
    click.echo(f"splat captive responder: {responder}")
    click.echo(
        f"meeting-scribe-net:      {ms_net} "
        f"{'(suspended - splat owns :80)' if ms_net != 'active' else '(login portal active)'}"
    )
    click.echo("DNS probe pinning:       served by the field-AP dnsmasq (see `sddc splatfarm ap status`)")
