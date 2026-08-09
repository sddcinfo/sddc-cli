"""GL.iNet travel-router (GL-BE10000 / Slate 7 Pro) tool-layer primitives.

The device runs GL.iNet firmware 4.x (OpenWrt) and synchronises time with
**chronyd**, which reads ``/etc/config/chrony`` -- NOT busybox ``sysntpd`` /
``system.ntp``. So NTP sources are configured via the chrony UCI tree; editing
``system.ntp`` is a no-op on this firmware.

Why plain NTP is the default here: on a travel router that roams onto captive /
guest networks, the firmware's stock all-NTS source list (every server tagged
``nts``) is fragile. NTS adds a TLS handshake (NTS-KE on TCP 4460) that
frequently fails over flaky or captive uplinks, and with no RTC the clock
starts wrong at boot -- creating a cert-validity chicken-and-egg. Plain NTP
(UDP 123) to a reliable anycast source such as ``time.cloudflare.com`` is far
more robust, so :func:`set_ntp_server` defaults to ``plain=True``.

All helpers are SSH-based and idempotent (safe to re-run).
"""

from __future__ import annotations

import os
import re
import shlex
import time

from sddc.tools.gb10 import run_remote

DEFAULT_HOST = "192.168.8.1"  # sddc-precommit: ignore  (GL-iNet universal default gateway)
DEFAULT_USER = "root"
DEFAULT_SSH_KEY = os.path.expanduser("~/.ssh/gl_be10000_ed25519")

# Device-side idempotent reconfigure run via `sh -c <script> _ SERVER PLAIN EXCLUSIVE`:
# $1 SERVER NTP source hostname
# $2 PLAIN "1" = plain NTP (drop NTS), "0" = keep NTS
# $3 EXCLUSIVE "1" = make SERVER the sole source (disable standalone servers)
_SET_SCRIPT = r"""
set -e
SERVER="$1"; PLAIN="$2"; EXCLUSIVE="$3"

# Point the pool entry at SERVER with fast initial sync (iburst).
if uci -q get chrony.@pool[0] >/dev/null 2>&1; then
  SEC="chrony.@pool[0]"
else
  uci add chrony pool >/dev/null
  SEC="chrony.@pool[-1]"
fi
uci set "$SEC.hostname=$SERVER"
uci set "$SEC.iburst=yes"
uci set "$SEC.maxpoll=12"
if [ "$PLAIN" = "1" ]; then uci set "$SEC.nts=0"; else uci set "$SEC.nts=1"; fi

# Optionally make SERVER the sole source by disabling the stock NTS servers.
if [ "$EXCLUSIVE" = "1" ]; then
  i=0
  while uci -q get "chrony.@server[$i]" >/dev/null 2>&1; do
    uci set "chrony.@server[$i].disabled=1"
    i=$((i+1))
  done
fi

uci commit chrony
/etc/init.d/chronyd restart
"""


def _run(host, user, key, cmd, *, check=True, timeout=45):
    """Run a shell command on the GL router; return stdout (stripped)."""
    _, out, _ = run_remote(host, user, key, cmd, check=check, timeout=timeout)
    return out


def set_ntp_server(host, user, key, server, *, plain=True, exclusive=True):
    """Point chrony at ``server`` and restart it (idempotent).

    With ``plain=True`` the source uses plain NTP (UDP 123) instead of NTS;
    with ``exclusive=True`` the firmware's stock standalone NTS servers are
    disabled so ``server`` becomes the sole upstream source.
    """
    cmd = "sh -c {} _ {} {} {}".format(
        shlex.quote(_SET_SCRIPT),
        shlex.quote(server),
        "1" if plain else "0",
        "1" if exclusive else "0",
    )
    _run(host, user, key, cmd, timeout=60)


def force_makestep(host, user, key):
    """Force chrony to step the clock immediately once a sample is available."""
    return _run(host, user, key, "chronyc -a makestep", check=False)


def _to_int(value):
    try:
        return int(str(value).strip())
    except TypeError, ValueError:
        return None


def parse_tracking(text):
    """Parse ``chronyc tracking`` output into a dict."""
    fields = {}
    for line in text.splitlines():
        if ":" in line:
            key, _, value = line.partition(":")
            fields[key.strip()] = value.strip()
    leap = fields.get("Leap status", "")
    return {
        "reference_id": fields.get("Reference ID", ""),
        "stratum": _to_int(fields.get("Stratum")),
        "leap_status": leap,
        "synchronised": leap.strip().lower() == "normal",
        "last_offset": fields.get("Last offset", ""),
        "system_time": fields.get("System time", ""),
    }


def parse_sources(text):
    """Parse ``chronyc -n sources`` output into a list of source dicts."""
    rows = []
    for line in text.splitlines():
        line = line.rstrip()
        if not line or line.startswith("MS") or set(line) <= set("="):
            continue
        if line[0] not in "^=#~":  # mode column: ^ server, = peer, # local
            continue
        state = line[1] if len(line) > 1 else "?"
        rest = line[2:].split()
        if len(rest) < 4:
            continue
        rows.append(
            {
                "name": rest[0],
                "stratum": _to_int(rest[1]),
                "reach": rest[3],
                "state": state,
                "selected": state == "*",
            }
        )
    return rows


def ntp_status(host, user, key):
    """Return chrony sync state: tracking fields plus the source table."""
    tracking = _run(host, user, key, "chronyc tracking", check=False)
    sources = _run(host, user, key, "chronyc -n sources", check=False)
    status = parse_tracking(tracking)
    status["sources"] = parse_sources(sources)
    return status


def configure_ntp(
    host,
    user,
    key,
    server="time.cloudflare.com",
    *,
    plain=True,
    exclusive=True,
    wait=8,
):
    """Full idempotent reconfigure: set source, restart, force a step, verify.

    Returns the post-change :func:`ntp_status` dict augmented with what was
    applied. ``wait`` is the settle time (seconds) for chrony's iburst to
    collect initial samples before the forced makestep.
    """
    set_ntp_server(host, user, key, server, plain=plain, exclusive=exclusive)
    time.sleep(wait)  # let iburst gather initial samples
    force_makestep(host, user, key)
    time.sleep(2)
    status = ntp_status(host, user, key)
    status["server"] = server
    status["mode"] = "plain-ntp" if plain else "nts"
    status["exclusive"] = exclusive
    return status


# ── device status ──────────────────────────────────────────────────────────

# One round-trip for the scalar facts; key=value lines parsed by _parse_kv.
_STATUS_SYSINFO = (
    "echo fw=$(cat /etc/glversion 2>/dev/null); "
    "echo model=$(cat /proc/gl-hw-info/model 2>/dev/null); "
    "echo uptime=$(cut -d' ' -f1 /proc/uptime 2>/dev/null); "
    "echo clients=$(grep -c . /tmp/dhcp.leases 2>/dev/null || echo 0)"
)


def _parse_kv(text):
    """Parse whitespace-separated ``key=value`` tokens into a dict."""
    out = {}
    for token in text.split():
        if "=" in token:
            key, _, value = token.partition("=")
            out[key] = value
    return out


def _fmt_uptime(seconds_str):
    """Format /proc/uptime seconds as e.g. ``1d 2h 34m`` (None if unparseable)."""
    try:
        secs = int(float(seconds_str))
    except TypeError, ValueError:
        return None
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    parts.append(f"{minutes}m")
    return " ".join(parts)


def parse_iwinfo(text):
    """Parse ``iwinfo <iface> info`` into the repeater uplink metrics."""

    def find(pat):
        m = re.search(pat, text)
        return m.group(1) if m else None

    essid = find(r'ESSID:\s*"([^"]*)"')
    bitrate = find(r"Bit Rate:\s*([\d.]+)")
    return {
        "essid": essid if essid and essid.lower() != "unknown" else None,
        "bssid": find(r"Access Point:\s*([0-9A-Fa-f:]{17})"),
        "channel": _to_int(find(r"Channel:\s*(\d+)")),
        "signal_dbm": _to_int(find(r"Signal:\s*(-?\d+)\s*dBm")),
        "bitrate_mbps": float(bitrate) if bitrate else None,
    }


def parse_wg(text):
    """Parse ``wg show <iface>`` into WARP tunnel health fields."""

    def find(pat):
        m = re.search(pat, text)
        return m.group(1).strip() if m else None

    handshake = find(r"latest handshake:\s*(.+)")
    return {
        "up": handshake is not None,
        "endpoint": find(r"endpoint:\s*(\S+)"),
        "latest_handshake": handshake,
        "transfer": find(r"transfer:\s*(.+)"),
    }


def device_status(host, user, key):
    """Consolidated health snapshot: firmware, uptime, uplink, WARP, time-sync."""
    sysinfo = _parse_kv(_run(host, user, key, _STATUS_SYSINFO, check=False))
    uplink = parse_iwinfo(_run(host, user, key, "iwinfo apclii0 info", check=False))
    warp = parse_wg(_run(host, user, key, "wg show wgclient1", check=False))
    ntp = parse_tracking(_run(host, user, key, "chronyc tracking", check=False))
    return {
        "model": sysinfo.get("model") or None,
        "firmware": sysinfo.get("fw") or None,
        "uptime": _fmt_uptime(sysinfo.get("uptime")),
        "clients": _to_int(sysinfo.get("clients")),
        "uplink": uplink,
        "warp": warp,
        "ntp": {
            "synchronised": ntp["synchronised"],
            "reference_id": ntp["reference_id"],
            "last_offset": ntp["last_offset"],
        },
    }


# ── reboot ───────────────────────────────────────────────────────────────────


def is_reachable(host, user, key, *, timeout=15):
    """Return True if the router answers a trivial SSH command."""
    try:
        rc, _, _ = run_remote(host, user, key, "true", check=False, timeout=timeout)
    except Exception:
        return False
    return rc == 0


def reboot(host, user, key, *, wait=False, timeout=180, poll=6):
    """Reboot the router. With ``wait``, poll until SSH answers again.

    The reboot tears down the SSH session, so the triggering call's error /
    timeout is expected and swallowed. Returns a dict describing the outcome;
    ``back_online`` is None when not waiting, else True/False.
    """
    try:
        run_remote(host, user, key, "reboot", check=False, timeout=15)
    except Exception:
        pass  # connection drop / timeout as the device goes down is expected

    result = {"rebooted": True, "waited": wait, "back_online": None}
    if not wait:
        return result

    time.sleep(poll)  # let it actually go down before we start probing
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if is_reachable(host, user, key):
            result["back_online"] = True
            return result
        time.sleep(poll)
    result["back_online"] = False
    return result


# ── repeater (WISP uplink) config ────────────────────────────────────────────

# Device-side, idempotent, minimally disruptive: only commits + reloads what
# actually changed. Args: SQM_KBIT DISABLE5G(1/0) BSSID CHANNEL (BSSID/CHANNEL
# empty = leave as-is). The SQM section is matched by interface, not name.
_REPEATER_SCRIPT = r"""
SQM="$1"; DISABLE5G="$2"; BSSID="$3"; CHANNEL="$4"
wifi_changed=0; sqm_changed=0

if [ "$DISABLE5G" = "1" ] && [ "$(uci -q get wireless.rai0.disabled)" != "1" ]; then
  uci set wireless.rai0.disabled=1; wifi_changed=1
fi
if [ -n "$BSSID" ] && [ "$(uci -q get wireless.sta.bssid)" != "$BSSID" ]; then
  uci set wireless.sta.bssid="$BSSID"; wifi_changed=1
fi
if [ -n "$CHANNEL" ] && [ "$(uci -q get wireless.MT7990_1_2.channel)" != "$CHANNEL" ]; then
  uci set wireless.MT7990_1_2.channel="$CHANNEL"; wifi_changed=1
fi
if [ "$wifi_changed" = "1" ]; then uci commit wireless; fi

SEC=$(uci show sqm 2>/dev/null | sed -n "s/^sqm\.\([^.]*\)\.interface='apclii0'\$/\1/p" | head -1)
if [ -n "$SQM" ] && [ -n "$SEC" ]; then
  if [ "$(uci -q get sqm.$SEC.download)" != "$SQM" ] || [ "$(uci -q get sqm.$SEC.enabled)" != "1" ]; then
    uci set "sqm.$SEC.download=$SQM"; uci set "sqm.$SEC.enabled=1"; uci commit sqm; sqm_changed=1
  fi
fi

if [ "$wifi_changed" = "1" ]; then wifi reload >/dev/null 2>&1 || true; fi
if [ "$sqm_changed" = "1" ]; then /etc/init.d/sqm restart >/dev/null 2>&1 || true; fi
echo "wifi_changed=$wifi_changed sqm_changed=$sqm_changed sqm_section=${SEC:-none}"
"""


def apply_repeater_config(
    host,
    user,
    key,
    *,
    sqm_cap=25000,
    disable_5g_ap=True,
    bssid=None,
    channel=None,
):
    """Apply the best-effort repeater config (idempotent). Returns a change dict.

    ``sqm_cap`` is the cake download cap in kbit (0 = leave unchanged); the
    optional ``bssid`` / ``channel`` pin the upstream AP / 5 GHz radio.
    """
    cmd = "sh -c {} _ {} {} {} {}".format(
        shlex.quote(_REPEATER_SCRIPT),
        shlex.quote(str(sqm_cap) if sqm_cap else ""),
        "1" if disable_5g_ap else "0",
        shlex.quote(bssid or ""),
        shlex.quote(str(channel) if channel else ""),
    )
    return _parse_kv(_run(host, user, key, cmd, timeout=60))
