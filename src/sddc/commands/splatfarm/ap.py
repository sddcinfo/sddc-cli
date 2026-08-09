"""sddc splatfarm ap - the DEDICATED, autonomous splat WiFi AP (hostapd backend).

splatfarm's OWN access point, per-box. TWO profiles share one codebase (an `ApProfile`):

  * **field** (GB10, MediaTek MT7925, `wlP9s9`) - SSID `splatfarm-field`, gateway
    `10.42.0.1`. The MT7925 has ONE radio (`AP <= 1, #channels <= 1`) so the field AP is
    **mutually exclusive** with meeting-scribe's `DellDemo-AP` (NetworkManager); activating
    splat mode (`sddc k3s mode splat`) tears the scribe AP down and brings this up. 6GHz is
    expressible (hostapd, not NM) but Apple can't discover a standalone 6GHz AP, so 5GHz
    ch.36 OWE is the working band.

  * **home** (amd-gaming, Intel AX210, `wlp8s0`) - SSID `splatfarm-home`, gateway
    `192.168.42.1`. The AX210 phy is **self-managed-regulatory**: at country `00` every
    5GHz channel is `NO-IR` and a *standalone* 5GHz AP is refused (`5180 NO-IR`), AND on AP
    entry the firmware re-asserts world reg. The fix (proven live) is a **LAR-patched
    hostapd** (`/usr/local/sbin/hostapd-lar`, built by `build-lar-hostapd`) that scans
    *inside* its own init - adopting a neighbour AP's country IE (4 JP APs nearby) - before
    channel enumeration, plus `noscan=1` so later scans don't re-cripple 5GHz. amd has NO
    NetworkManager (systemd-networkd) and NO meeting-scribe, so the home profile uses no
    nmcli and is not scribe-exclusive. The gateway is `192.168.42.0/24`, deliberately
    **outside amd's k3s pod CIDR `10.42.0.0/16`** (cni0 itself holds 10.42.0.1) - using
    10.42.x there makes kube-router's pod-firewall drop every AP client. klipper's svclb
    binds the node ports on all ifaces, so the coordinator (8443) + viewer (443) are
    reachable on the AP gateway IP with no NAT.

**AP-iface exposed ports + their auth (the OWE/open downgrade's blast radius).** Only the
higher-layer-authenticated listeners bind the AP interface; nothing else does, so even a
degraded OPEN fallback never exposes an unauthenticated service:
  * `8443` - coordinator (offload/results). TLS with an mDNS-pinned leaf fingerprint +
    per-device Ed25519 identity (TOFU). The pin + signature are the trust boundary.
  * `9443`/`443` - in-pod viewer (HTTPS). Token-gated.
  * `:80` - captive success-responder only (serves no data).

Commands:
    create   Write the hostapd + dnsmasq confs and install the units (does not activate).
    up       Bring the box's AP up (field: takes DellDemo-AP down first).
    down     Take it down (field: does not restore the scribe AP).
    status   SSID / band / channel / security / connected clients.
    build-lar-hostapd   Build + install the LAR-patched hostapd (AX210 5GHz AP). amd only.

Helper functions ``activate_field_ap`` / ``deactivate_field_ap`` / ``restore_scribe_ap``
are imported by `sddc k3s mode` so the GB10 mode switch owns the scribe exclusivity handoff.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import click

from sddc.commands.splatfarm._group import splatfarm
from sddc.output import SddcError

# ── splatfarm-CLI delegation (full-migration: splatfarm owns the AP) ───────────
# The autonomous source of truth is the `splatfarm ap` CLI (splatfarm package). When it's
# present on the host we DELEGATE the AP lifecycle to it; otherwise we fall back to the native
# implementation below (the compatibility window until every host has the CLI). The native
# code is removed in a follow-up once bootstrap is confirmed everywhere. `BMAT_SPLATFARM_AP_NATIVE=1`
# forces native (debugging). All shell-outs are bounded so a hung CLI can't wedge a mode switch.
_SF_TIMEOUT = 10.0


def _splatfarm_cli() -> str | None:
    return shutil.which("splatfarm")


def _use_splatfarm() -> bool:
    """True iff the `splatfarm` CLI is present + responsive (so we should delegate). Probes
    `splatfarm ap managed-here` (rc 0=owns-AP, 1=not) within a bounded timeout; any
    missing-binary / timeout / unexpected rc ⇒ native fallback."""
    if os.environ.get("BMAT_SPLATFARM_AP_NATIVE") == "1":
        return False
    sf = _splatfarm_cli()
    if not sf:
        return False
    try:
        r = subprocess.run([sf, "ap", "managed-here"], capture_output=True, timeout=_SF_TIMEOUT)
    except subprocess.TimeoutExpired, OSError:
        return False
    return r.returncode in (0, 1)


def _sf_ap(*args: str) -> tuple[bool, str]:
    """Run `splatfarm ap <args>`; return (ok, message). DEGRADED (field 6GHz→5GHz-open) is
    reported by splatfarm with rc!=0 but the AP IS up, so treat a 'DEGRADED' message as ok."""
    sf = _splatfarm_cli() or "splatfarm"
    try:
        r = subprocess.run([sf, "ap", *args], capture_output=True, text=True, timeout=120)
    except (subprocess.TimeoutExpired, OSError) as e:
        return False, f"splatfarm ap {' '.join(args)} failed: {e}"
    msg = (r.stdout + r.stderr).strip().splitlines()[-1] if (r.stdout or r.stderr).strip() else ""
    return (r.returncode == 0 or "DEGRADED" in msg), msg


# AP profiles live in ap_profiles.py (split for the 1000-line ceiling); re-exported
# here because every caller and `sddc k3s mode` import them from this module.
from sddc.commands.splatfarm.ap_profiles import (
    FIELD_PROFILE as FIELD_PROFILE,
)
from sddc.commands.splatfarm.ap_profiles import (
    HOME_PROFILE as HOME_PROFILE,
)
from sddc.commands.splatfarm.ap_profiles import (
    PROFILES as PROFILES,
)
from sddc.commands.splatfarm.ap_profiles import (
    ApProfile as ApProfile,
)
from sddc.commands.splatfarm.ap_profiles import (
    profile_for_iface as profile_for_iface,
)

# ── Legacy field aliases (kept so existing callers/tests + `sddc k3s mode` are stable) ──

FIELD_AP_CON = FIELD_PROFILE.ssid
SCRIBE_AP_CON = "DellDemo-AP"  # meeting-scribe's NM AP the field profile yields to
_AP_IFACE = FIELD_PROFILE.iface
_AP_GATEWAY_IP = FIELD_PROFILE.gateway_ip
_AP_CIDR = FIELD_PROFILE.cidr
_DHCP_START = FIELD_PROFILE.dhcp_start
_DHCP_END = FIELD_PROFILE.dhcp_end
_HOSTAPD_CONF = FIELD_PROFILE.hostapd_conf
_DNSMASQ_CONF = FIELD_PROFILE.dnsmasq_conf
_HOSTAPD_CTRL = "/run/hostapd"  # hostapd_cli control socket dir (readiness probe)
_AP_UNIT = FIELD_PROFILE.ap_unit
_DHCP_UNIT = FIELD_PROFILE.dhcp_unit
_AP_UNIT_PATH = FIELD_PROFILE.ap_unit_path
_DHCP_UNIT_PATH = FIELD_PROFILE.dhcp_unit_path

# The LAR-patched hostapd the home (AX210) profile needs, built by `build-lar-hostapd`.
LAR_HOSTAPD = Path("/usr/local/sbin/hostapd-lar")
_HOSTAPD_SRC_URL = "https://w1.fi/releases/hostapd-2.10.tar.gz"
_LAR_PATCH_URL = (
    "https://raw.githubusercontent.com/randomizedcoder/tildearrow_hostapd_patch/main/hostapd-2.10-lar.patch"
)

# Band presets. 5GHz is the DEFAULT (ch.36, UNII-1, no DFS, 80MHz): iOS discovers 5GHz
# natively; a standalone 6GHz-only AP is undiscoverable by Apple (needs a co-located 2.4/5GHz
# RNR anchor a single radio can't emit). `seg0` is the 80MHz centre index (ch36-48 → 42).
_BANDS: dict[str, dict[str, str | bool]] = {
    "5g": {"hw_mode": "a", "channel": "36", "band5_vht80": True, "seg0": "42", "label": "5GHz ch.36 (80MHz)"},
    "6g": {"hw_mode": "a", "channel": "37", "op_class": "131", "he": True, "label": "6GHz ch.37"},
}

_AP_READY_TIMEOUT = 12.0  # seconds to wait for hostapd state=ENABLED (non-LAR)
_LAR_READY_TIMEOUT = 35.0  # LAR hostapd scans + sleeps ~11s before beaconing → wait longer


# ── Shell helpers ────────────────────────────────────────────────────────────


def _sh(*args: str, sudo: bool = False) -> subprocess.CompletedProcess:
    """Run a command, capturing output. Returns rc=127 if the binary is absent (off-box)."""
    cmd = ["sudo", *args] if sudo else list(args)
    try:
        return subprocess.run(cmd, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return subprocess.CompletedProcess(cmd, 127, "", "not found")


def _nmcli(*args: str, sudo: bool = False) -> tuple[int, str, str]:
    """NetworkManager manages the SCRIBE AP (DellDemo-AP) + the field iface flag. Returns
    (rc, stdout, stderr); rc=127 + 'nmcli not found' off-box (e.g. amd has no nmcli)."""
    cmd = (["sudo", "nmcli"] if sudo else ["nmcli"]) + list(args)
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return 127, "", "nmcli not found"
    return r.returncode, r.stdout.strip(), r.stderr.strip()


def _con_exists(name: str) -> bool:
    rc, out, _ = _nmcli("-t", "-f", "NAME", "con", "show")
    return rc == 0 and name in {ln.strip() for ln in out.splitlines()}


def _con_state(name: str) -> str:
    """'activated' | 'deactivated' | 'unknown' for an NM connection (used for the scribe AP)."""
    rc, out, _ = _nmcli("-t", "-f", "NAME,STATE", "con", "show", "--active")
    if rc != 0:
        return "unknown"
    for line in out.splitlines():
        n, _, state = line.partition(":")
        if n == name:
            return state or "activated"
    return "deactivated"


def _write_root(path: Path, content: str) -> None:
    """Write a root-owned file via sudo tee."""
    r = subprocess.run(["sudo", "tee", str(path)], input=content, capture_output=True, text=True, check=False)
    if r.returncode != 0:
        raise SddcError(f"could not write {path}: {r.stderr.strip()[:200]}")


def _resolve_bin(name: str, default: str) -> str:
    """Absolute path to a system daemon (hostapd/dnsmasq usually live in /usr/sbin, off PATH)."""
    r = _sh("bash", "-lc", f"command -v {name}")
    found = r.stdout.strip()
    if found:
        return found
    return default


def _hostapd_bin(profile: ApProfile) -> str:
    """The hostapd binary for this profile: the LAR-patched build for the AX210 home AP, the
    system hostapd otherwise."""
    if profile.lar:
        return str(LAR_HOSTAPD)
    return _resolve_bin("hostapd", "/usr/sbin/hostapd")


def ap_managed_here() -> bool:
    """True only on the box that owns the FIELD AP radio (the GB10), detected by its interface.
    Kept field-scoped so `sddc k3s mode` (scribe exclusivity) stays GB10-only; the home AP has
    its own gate (`home_ap_managed_here`)."""
    return Path(f"/sys/class/net/{FIELD_PROFILE.iface}").exists()


def home_ap_managed_here() -> bool:
    """True only on the box that owns the HOME AP radio (amd-gaming)."""
    return Path(f"/sys/class/net/{HOME_PROFILE.iface}").exists()


def lar_hostapd_present() -> bool:
    return LAR_HOSTAPD.exists()


def hostapd_present(profile: ApProfile | None = None) -> bool:
    """True if the hostapd the profile needs is installed. Default (no profile) checks the
    system hostapd - the field contract; the home profile needs the LAR build."""
    if profile is not None and profile.lar:
        return lar_hostapd_present()
    return bool(_resolve_bin("hostapd", "").strip()) or Path("/usr/sbin/hostapd").exists()


# ── Pure config builders (host-testable; no hardware, no sudo) ────────────────


def build_hostapd_conf(ssid: str, band: str, *, owe: bool, profile: ApProfile = FIELD_PROFILE) -> str:
    """Render the hostapd config for ``band`` on ``profile``. 6GHz is always OWE (open 6GHz is
    disallowed); 5GHz is OWE iff ``owe`` else plain open. A LAR profile (AX210) adds
    ``noscan=1`` so the LAR-patched hostapd's pre-enumeration scan isn't undone by later scans.
    The field defaults reproduce the configs proven live on the GB10."""
    if band not in _BANDS:
        raise SddcError(f"unknown band {band!r}; expected one of {sorted(_BANDS)}")
    spec = _BANDS[band]
    use_owe = owe or band == "6g"
    lines = [
        f"# {ssid} AP (managed by `sddc splatfarm ap`) - hostapd backend"
        + (" (LAR-patched, AX210 self-managed-reg workaround)" if profile.lar else ""),
        f"interface={profile.iface}",
        "driver=nl80211",
        f"ssid={ssid}",
        "country_code=JP",
        "ieee80211d=1",
    ]
    if profile.lar:
        # LAR-patched hostapd: scans before channel enumeration to adopt a neighbour country IE
        # (so 5GHz leaves NO-IR); noscan stops a later scan from re-crippling the 5GHz channels.
        lines.append("noscan=1")
    lines += [
        f"ctrl_interface={_HOSTAPD_CTRL}",
        "ctrl_interface_group=0",
        f"hw_mode={spec['hw_mode']}",
        f"channel={spec['channel']}",
        # Hold a joined station even when idle (a field phone backgrounds/locks) instead of the
        # 300s default deauth that dropped the rig mid-session.
        "ap_max_inactivity=7200",
        "skip_inactivity_poll=1",
    ]
    if band == "6g":  # 6GHz: 802.11ax + operating class + HE operation (20 MHz)
        lines += [
            f"op_class={spec['op_class']}",
            "ieee80211ax=1",
            "he_oper_chwidth=0",
            f"he_oper_centr_freq_seg0_idx={spec['channel']}",
        ]
    elif spec.get("band5_vht80"):  # 5GHz ch36 @ 80MHz: HT40+ → VHT80 → HE80 (Wi-Fi 6)
        lines += [
            "ieee80211n=1",
            "ht_capab=[HT40+]",
            "ieee80211ac=1",
            "vht_oper_chwidth=1",
            f"vht_oper_centr_freq_seg0_idx={spec['seg0']}",
            "ieee80211ax=1",
            "he_oper_chwidth=1",
            f"he_oper_centr_freq_seg0_idx={spec['seg0']}",
        ]
    if use_owe:  # OWE / Enhanced Open: link-encrypted, password-free, PMF required
        lines += [
            "wpa=2",
            "wpa_key_mgmt=OWE",
            "rsn_pairwise=CCMP",
            "group_cipher=CCMP",
            "ieee80211w=2",
        ]
    return "\n".join(lines) + "\n"


def build_dnsmasq_conf(profile: ApProfile = FIELD_PROFILE) -> str:
    """Render the dedicated AP dnsmasq config: DHCP for the profile's subnet + DNS that pins
    each OS captive-probe host to the gateway. `bind-dynamic`/`listen-address` keep it isolated
    so it can't clash with systemd-resolved / NM / meeting-scribe on other interfaces."""
    from sddc.commands.splatfarm.captive import _PROBE_HOSTS

    gw = profile.gateway_ip
    lines = [
        f"# {profile.ssid} DHCP+DNS (managed by `sddc splatfarm ap`) - own dnsmasq, no NM-shared",
        f"interface={profile.iface}",
        "bind-dynamic",
        f"listen-address={gw}",
        "except-interface=lo",
        "no-resolv",
        "no-hosts",
        "dhcp-authoritative",
        f"dhcp-range={profile.dhcp_start},{profile.dhcp_end},255.255.255.0,12h",
        f"dhcp-option=3,{gw}",  # router/gateway
        f"dhcp-option=6,{gw}",  # DNS server = us
    ]
    # Pin only the probe hosts to the gateway (NO forced-CNA option 114).
    lines += [f"address=/{h}/{gw}" for h in _PROBE_HOSTS]
    return "\n".join(lines) + "\n"


def build_field_dnsmasq_conf() -> str:
    """Field-profile dnsmasq config (back-compat wrapper)."""
    return build_dnsmasq_conf(FIELD_PROFILE)


# ── LAR-patched hostapd build (AX210 5GHz AP; reproducible provisioning) ──────


def build_lar_hostapd() -> tuple[bool, str]:
    """Build + install the LAR-patched hostapd to /usr/local/sbin/hostapd-lar (idempotent;
    a no-op if already present). The AX210 phy is self-managed-regulatory and refuses a
    standalone 5GHz AP (`5180 NO-IR`); the tildearrow LAR patch makes hostapd scan inside its
    own init so it adopts a neighbour AP's country IE before channel enumeration, and adds the
    `noscan` option. Needs build deps (gcc/make/libnl-3-dev/libnl-genl-3-dev/libssl-dev,
    pkg-config). Run on amd-gaming. Returns (ok, message)."""
    if lar_hostapd_present():
        return True, f"{LAR_HOSTAPD} already present"
    script = f"""
set -e
work=$(mktemp -d /tmp/hostapd-lar.XXXXXX)
cd "$work"
curl -fsSL -o hostapd.tar.gz {_HOSTAPD_SRC_URL}
curl -fsSL -o lar.patch {_LAR_PATCH_URL}
tar xf hostapd.tar.gz
cd hostapd-2.10
patch -p1 < ../lar.patch
cd hostapd
cp defconfig .config
for opt in CONFIG_DRIVER_NL80211 CONFIG_IEEE80211AC CONFIG_IEEE80211AX CONFIG_OWE; do
  grep -q "^$opt=y" .config || echo "$opt=y" >> .config
done
make -j"$(nproc)"
install -m755 hostapd {LAR_HOSTAPD}
rm -rf "$work"
"""
    r = _sh("bash", "-lc", script, sudo=True)
    if r.returncode != 0:
        return False, f"LAR hostapd build failed: {(r.stderr or r.stdout).strip()[-300:]}"
    return True, f"built + installed {LAR_HOSTAPD}"


# ── Unit + lifecycle management ──────────────────────────────────────────────


# Radio exclusivity (field/MT7925 only): the GB10 shares the single MT7925 radio with
# meeting-scribe's DellDemo-AP, so splat must (a) persistently mark the iface unmanaged by
# NetworkManager (a runtime `nmcli dev set managed no` does NOT hold - NM re-assumes on
# events, tears down hostapd, and flaps DellDemo-AP), and (b) raise a flag a running
# meeting-scribe reads to stand down off the radio. The home AP (AX210, dedicated, no
# scribe) needs neither, so these only fire on the scribe-exclusive profile.
_RADIO_CLAIMED_FLAG = "/run/splatfarm/radio-claimed"
_NM_UNMANAGED_CONF = Path("/etc/NetworkManager/conf.d/99-splatfarm-field-unmanaged.conf")


def _set_nm_unmanaged(unmanaged: bool) -> None:
    """PERSISTENTLY mark the field AP iface unmanaged by NetworkManager (or undo it) via a
    conf.d rule + NM reload, so NM can't re-assume the radio and flap DellDemo-AP."""
    if unmanaged:
        _write_root(_NM_UNMANAGED_CONF, f"[keyfile]\nunmanaged-devices=interface-name:{_AP_IFACE}\n")
    else:
        _sh("rm", "-f", str(_NM_UNMANAGED_CONF), sudo=True)
    _sh("nmcli", "general", "reload", sudo=True)


def set_radio_claimed(claimed: bool) -> None:
    """Set/clear the flag meeting-scribe's wifi guard reads to stand down off the shared MT7925
    (meetingscribe wifi_ap_state._splat_owns_radio), held while splatfarm-field owns the radio.

    Public so the captive layer (`captive.start_captive`/`stop_captive`) can set it BEFORE
    starting the gated splatfarm-captive unit and clear it BEFORE restarting meeting-scribe (whose
    units ExecCondition-skip while it is set). All callers are idempotent."""
    if claimed:
        _sh("mkdir", "-p", "/run/splatfarm", sudo=True)
        _sh("touch", _RADIO_CLAIMED_FLAG, sudo=True)
    else:
        _sh("rm", "-f", _RADIO_CLAIMED_FLAG, sudo=True)


def render_units(profile: ApProfile = FIELD_PROFILE) -> tuple[str, str]:
    """Pure renderer for the (ap_unit, dhcp_unit) systemd unit files. A LAR profile makes the AP
    unit self-contained (brings the iface up, sets managed type so the patched hostapd's internal
    scan can run, and assigns the gateway IP) so it survives a reboot with no orchestrator; the
    field unit keeps its lean form (the GB10 mode-switch assigns the IP). No side effects, so it
    is unit-testable and reusable by the render script that provisions a box."""
    hostapd_bin = _hostapd_bin(profile)
    dnsmasq_bin = _resolve_bin("dnsmasq", "/usr/sbin/dnsmasq")
    prestart = [f"ExecStartPre=/bin/mkdir -p {_HOSTAPD_CTRL}"]
    extra = ""
    if profile.lar:
        prestart += [
            f"ExecStartPre=/sbin/ip link set {profile.iface} up",
            f"ExecStartPre=-/sbin/iw dev {profile.iface} set type managed",
            f"ExecStartPre=/sbin/ip addr replace {profile.cidr} dev {profile.iface}",
        ]
        extra = "TimeoutStartSec=90\n"  # the LAR scan+sleep takes ~11s before AP-ENABLED
    ap_unit = f"""[Unit]
Description={profile.ssid} AP (hostapd{", LAR-patched" if profile.lar else ""})
After=network.target

[Service]
{chr(10).join(prestart)}
ExecStart={hostapd_bin} {profile.hostapd_conf}
Restart=on-failure
RestartSec=5
{extra}[Install]
WantedBy=multi-user.target
"""
    dhcp_unit = f"""[Unit]
Description={profile.ssid} DHCP+DNS (dnsmasq)
After={profile.ap_unit}

[Service]
ExecStart={dnsmasq_bin} --keep-in-foreground --conf-file={profile.dnsmasq_conf}
Restart=on-failure
RestartSec=2

[Install]
WantedBy=multi-user.target
"""
    return ap_unit, dhcp_unit


def _install_units(profile: ApProfile = FIELD_PROFILE) -> None:
    """Write + register the hostapd + dnsmasq systemd units (idempotent)."""
    ap_unit, dhcp_unit = render_units(profile)
    _write_root(profile.ap_unit_path, ap_unit)
    _write_root(profile.dhcp_unit_path, dhcp_unit)
    _sh("systemctl", "daemon-reload", sudo=True)


def _wait_ap_ready(profile: ApProfile = FIELD_PROFILE, timeout: float | None = None) -> bool:
    """Poll hostapd_cli for `state=ENABLED` - `systemctl is-active` goes true before the BSS is
    usable, so this is the real readiness gate. LAR profiles get a longer default timeout."""
    if timeout is None:
        timeout = _LAR_READY_TIMEOUT if profile.lar else _AP_READY_TIMEOUT
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = _sh("hostapd_cli", "-p", _HOSTAPD_CTRL, "-i", profile.iface, "status", sudo=True)
        if r.returncode == 0 and "state=ENABLED" in r.stdout:
            return True
        time.sleep(0.5)
    return False


def _stop_units(profile: ApProfile = FIELD_PROFILE) -> None:
    """Stop the dnsmasq + hostapd units (idempotent)."""
    _sh("systemctl", "stop", profile.dhcp_unit, sudo=True)
    _sh("systemctl", "stop", profile.ap_unit, sudo=True)


# Back-compat alias (field).
def _stop_field_units() -> None:
    _stop_units(FIELD_PROFILE)


def _bring_up_band(band: str, *, owe: bool, profile: ApProfile = FIELD_PROFILE) -> bool:
    """Write confs for ``band``, (re)assign the gateway IP idempotently, start the AP unit,
    wait for readiness, then start DHCP. A LAR profile sets the iface to managed type first so
    the patched hostapd's internal scan can run. Returns True only once the BSS is ENABLED."""
    _write_root(profile.hostapd_conf, build_hostapd_conf(profile.ssid, band, owe=owe, profile=profile))
    _write_root(profile.dnsmasq_conf, build_dnsmasq_conf(profile))
    _install_units(profile)
    if profile.lar:
        # Managed type so the LAR-patched hostapd can scan to prime the regdomain before it
        # switches the iface to AP and enumerates channels.
        _sh("iw", "dev", profile.iface, "set", "type", "managed", sudo=True)
    # `addr replace` is idempotent - survives a partial prior run (plain `addr add` would EEXIST).
    _sh("ip", "addr", "replace", profile.cidr, "dev", profile.iface, sudo=True)
    _sh("ip", "link", "set", profile.iface, "up", sudo=True)
    _sh("systemctl", "restart", profile.ap_unit, sudo=True)
    if not _wait_ap_ready(profile):
        return False
    _sh("systemctl", "restart", profile.dhcp_unit, sudo=True)
    return True


def _rollback(prior_scribe_up: bool, profile: ApProfile = FIELD_PROFILE) -> None:
    """Total-failure rollback: never strand the radio with no working AP. Stop our units, drop
    our gateway address, hand the iface back to NM (field only), and restore DellDemo-AP if it
    had been up."""
    _stop_units(profile)
    if profile.scribe_exclusive:
        set_radio_claimed(False)
        # Drop the persistent unmanaged rule BEFORE re-managing, or NM keeps the iface
        # unmanaged and the DellDemo-AP restore below fails, leaving the box hotspot-less.
        _set_nm_unmanaged(False)
    # Remove ONLY our managed gateway address (not `addr flush`, which would collaterally drop
    # any unrelated address on the radio). Non-fatal if already gone.
    _sh("ip", "addr", "del", profile.cidr, "dev", profile.iface, sudo=True)
    if profile.manage_via_nm:
        _sh("nmcli", "dev", "set", profile.iface, "managed", "yes", sudo=True)
    if profile.scribe_exclusive and _con_exists(SCRIBE_AP_CON):
        # activate_ap turned autoconnect off; always give it back, then re-raise the scribe
        # AP if it had been up.
        _nmcli("con", "modify", SCRIBE_AP_CON, "connection.autoconnect", "yes", sudo=True)
        if prior_scribe_up:
            _nmcli("con", "up", SCRIBE_AP_CON, sudo=True)


def _profile_managed_here(profile: ApProfile) -> bool:
    return ap_managed_here() if profile is FIELD_PROFILE else home_ap_managed_here()


def ensure_ap(profile: ApProfile, band: str | None = None, ssid: str | None = None, *, owe: bool = True) -> None:
    """Write the hostapd + dnsmasq confs and install the units WITHOUT activating."""
    band = band or profile.default_band
    use_owe = owe or band == "6g"
    _write_root(profile.hostapd_conf, build_hostapd_conf(ssid or profile.ssid, band, owe=use_owe, profile=profile))
    _write_root(profile.dnsmasq_conf, build_dnsmasq_conf(profile))
    _install_units(profile)


def ensure_field_ap(band: str = "5g", ssid: str = FIELD_AP_CON, *, owe: bool = True) -> None:
    """Field-profile ensure (back-compat wrapper; default 5GHz, iOS-discoverable)."""
    ensure_ap(FIELD_PROFILE, band, ssid, owe=owe)


def activate_ap(
    profile: ApProfile,
    band: str | None = None,
    *,
    owe: bool = True,
    allow_open_fallback: bool = False,
) -> tuple[bool, str]:
    """Bring up ``profile``'s AP. Field: yields the single radio from DellDemo-AP first
    (transactional - a 6GHz failure rolls back by default, never a silent open downgrade).
    Home: LAR-patched hostapd on 5GHz, no scribe, no nmcli. Returns (ok, message)."""
    band = band or profile.default_band
    if not _profile_managed_here(profile):
        return True, f"{profile.ssid}: not {profile.name}-box (skip)"
    if not hostapd_present(profile):
        if profile.lar:
            return False, (
                f"{LAR_HOSTAPD} missing - run `sddc splatfarm ap build-lar-hostapd` "
                "(the AX210 5GHz AP needs the LAR-patched hostapd)."
            )
        return False, "hostapd not installed - `sudo apt-get install -y hostapd` (the field AP needs it)."

    msgs: list[str] = []
    prior_scribe_up = False
    if profile.scribe_exclusive:
        prior_scribe_up = _con_state(SCRIBE_AP_CON) == "activated"
        # NM autoconnect on the scribe AP races to re-raise DellDemo-AP on the single radio
        # whenever the iface is managed; kill it while splat owns the radio (restored on exit).
        _nmcli("con", "modify", SCRIBE_AP_CON, "connection.autoconnect", "no", sudo=True)
        # Yield the radio: scribe AP down + NM releases the iface so hostapd can own it.
        if prior_scribe_up:
            _nmcli("con", "down", SCRIBE_AP_CON, sudo=True)
            msgs.append(f"{SCRIBE_AP_CON}: down")
        _sh("nmcli", "dev", "set", profile.iface, "managed", "no", sudo=True)
        _set_nm_unmanaged(True)  # PERSISTENT: stop NM re-assuming the iface + flapping DellDemo-AP
        set_radio_claimed(True)  # tell a running meeting-scribe to stand down off the MT7925

    use_owe = owe or band == "6g"
    if _bring_up_band(band, owe=use_owe, profile=profile):
        sec = "OWE (encrypted-open)" if use_owe else "OPEN"
        return True, "; ".join([*msgs, f"{profile.ssid}: {_BANDS[band]['label']} · {sec} active"])

    # Bring-up failed. Field 6GHz may fall back to 5GHz OPEN only on explicit opt-in.
    if profile.scribe_exclusive and band == "6g" and allow_open_fallback:
        msgs.append("6GHz AP did not reach ENABLED → DEGRADED fallback to 5GHz open (opted in)")
        _stop_units(profile)
        if _bring_up_band("5g", owe=False, profile=profile):
            return False, "; ".join(
                [
                    *msgs,
                    f"{profile.ssid}: 5GHz ch.36 · OPEN active (DEGRADED - wanted 6GHz OWE)",
                ]
            )
    elif profile.scribe_exclusive and band == "6g":
        msgs.append(
            "6GHz AP did not reach ENABLED → rolling back "
            "(5GHz-open fallback NOT enabled; pass --allow-open-fallback to permit it)"
        )

    _rollback(prior_scribe_up, profile)
    tail = "scribe restored" if profile.scribe_exclusive else "cleaned up"
    return False, "; ".join([*msgs, f"{profile.ssid}: activation FAILED - rolled back, {tail}"])


def activate_field_ap(
    band: str = "5g",
    *,
    owe: bool = True,
    allow_open_fallback: bool = False,
) -> tuple[bool, str]:
    """Field-profile activate (used by `sddc k3s mode splat`). Delegates to `splatfarm ap up`
    when the CLI is present; native fallback otherwise."""
    if _use_splatfarm():
        args = ["up", "--band", band]
        if not owe:
            args.append("--open")
        if allow_open_fallback:
            args.append("--allow-open-fallback")
        return _sf_ap(*args)
    return activate_ap(FIELD_PROFILE, band, owe=owe, allow_open_fallback=allow_open_fallback)


def activate_home_ap(*, owe: bool = True) -> tuple[bool, str]:
    """Home-profile activate (amd AX210, LAR-patched hostapd, 5GHz OWE)."""
    return activate_ap(HOME_PROFILE, "5g", owe=owe)


def deactivate_ap(profile: ApProfile = FIELD_PROFILE) -> tuple[bool, str]:
    """Take ``profile``'s AP down (idempotent): stop our units, drop the gateway IP, and (field)
    hand the interface back to NetworkManager. Returns (ok, message)."""
    if not _profile_managed_here(profile):
        return True, f"{profile.ssid}: not {profile.name}-box (skip)"
    _stop_units(profile)
    if profile.scribe_exclusive:
        set_radio_claimed(False)
        _set_nm_unmanaged(False)  # let NM manage the iface again (so scribe can run DellDemo-AP)
    _sh("ip", "addr", "del", profile.cidr, "dev", profile.iface, sudo=True)
    if profile.manage_via_nm:
        _sh("nmcli", "dev", "set", profile.iface, "managed", "yes", sudo=True)
    return True, f"{profile.ssid}: deactivated"


def deactivate_field_ap() -> tuple[bool, str]:
    """Field-profile deactivate. Delegates to `splatfarm ap down` when the CLI is present."""
    if _use_splatfarm():
        return _sf_ap("down")
    return deactivate_ap(FIELD_PROFILE)


def deactivate_home_ap() -> tuple[bool, str]:
    return deactivate_ap(HOME_PROFILE)


def restore_scribe_ap() -> tuple[bool, str]:
    """Yield the radio back to meeting-scribe's AP (idempotent; GB10 only). Used when leaving
    splat mode so the box returns to its normal NM-managed hotspot. No-op off-box."""
    if _use_splatfarm():
        # `splatfarm ap down` stops our AP + releases the radio (clears the claim flag, restores
        # DellDemo-AP autoconnect/managed); meeting-scribe's reconcile then reclaims the radio.
        ok, msg = _sf_ap("down")
        return ok, f"{SCRIBE_AP_CON}: radio released via splatfarm ({msg})"
    if not ap_managed_here():
        return True, f"{SCRIBE_AP_CON}: not present (skip)"
    deactivate_field_ap()
    if not _con_exists(SCRIBE_AP_CON):
        return True, f"{SCRIBE_AP_CON}: not present (skip)"
    # Re-enable the autoconnect we disabled while splat owned the radio.
    _nmcli("con", "modify", SCRIBE_AP_CON, "connection.autoconnect", "yes", sudo=True)
    if _con_state(SCRIBE_AP_CON) == "activated":
        return True, f"{SCRIBE_AP_CON}: already active"
    rc, _, err = _nmcli("con", "up", SCRIBE_AP_CON, sudo=True)
    if rc != 0:
        return False, f"{SCRIBE_AP_CON} up failed: {err[:160]}"
    return True, f"{SCRIBE_AP_CON}: restored"


# ── State inspection ─────────────────────────────────────────────────────────


def _connected_clients(profile: ApProfile = FIELD_PROFILE) -> list[str]:
    """Client IPs on the AP subnet (excluding the gateway)."""
    try:
        r = subprocess.run(["ip", "neigh", "show"], capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return []
    clients = []
    for line in r.stdout.splitlines():
        parts = line.split()
        if parts and parts[0].startswith(profile.subnet_prefix) and parts[0] != profile.gateway_ip:
            if parts[-1] in ("REACHABLE", "STALE", "DELAY", "PROBE"):
                clients.append(parts[0])
    return clients


def field_ap_ssid() -> str | None:
    """The SSID the field AP is configured to broadcast (read from the generated hostapd conf).
    None off-box."""
    if _HOSTAPD_CONF.exists():
        for line in _HOSTAPD_CONF.read_text().splitlines():
            if line.startswith("ssid="):
                val = line.split("=", 1)[1].strip()
                return val or FIELD_AP_CON
    return FIELD_AP_CON if ap_managed_here() else None


def ap_status(profile: ApProfile = FIELD_PROFILE) -> dict[str, str]:
    """Live AP posture: whether the BSS is ENABLED, plus band/channel/security from the
    generated conf (with hostapd_cli for liveness). Surfaces security explicitly so an open
    fallback is never silent."""
    info: dict[str, str] = {
        "active": "no",
        "ssid": "?",
        "band": "?",
        "channel": "?",
        "security": "?",
    }
    if not profile.hostapd_conf.exists():
        info["security"] = "not configured"
        return info
    conf = {
        k: v for k, _, v in (ln.partition("=") for ln in profile.hostapd_conf.read_text().splitlines() if "=" in ln)
    }
    info["ssid"] = conf.get("ssid", profile.ssid)
    chan = conf.get("channel", "?")
    is_6ghz = conf.get("op_class") == "131"
    info["band"] = "6GHz" if is_6ghz else "5GHz"
    info["channel"] = chan
    if conf.get("wpa_key_mgmt") == "OWE":
        info["security"] = "OWE (encrypted-open)"
    elif "wpa_key_mgmt" not in conf and "wpa" not in conf:
        info["security"] = "OPEN (unencrypted - 5GHz fallback)" if not is_6ghz else "OPEN"
    else:
        info["security"] = conf.get("wpa_key_mgmt", "?")
    r = _sh("hostapd_cli", "-p", _HOSTAPD_CTRL, "-i", profile.iface, "status", sudo=True)
    if r.returncode == 0 and "state=ENABLED" in r.stdout:
        info["active"] = "yes"
    return info


def field_ap_status() -> dict[str, str]:
    """Field-profile status (back-compat wrapper)."""
    return ap_status(FIELD_PROFILE)


# ── Command group ────────────────────────────────────────────────────────────


def _active_or_default() -> ApProfile:
    """The profile for this box (GB10→field, amd→home); falls back to field for off-box help."""
    return profile_for_iface() or FIELD_PROFILE


@splatfarm.group("ap")
def ap() -> None:
    """The dedicated, autonomous splat WiFi AP (hostapd; per-box field/home profile)."""


@ap.command("create")
@click.option(
    "--band",
    type=click.Choice(sorted(_BANDS)),
    default=None,
    help="Band (default: the box profile's default - 5GHz ch.36 OWE).",
)
@click.option("--ssid", default=None, help="AP SSID phones join (default: the box profile's SSID).")
@click.option(
    "--owe/--open",
    "owe",
    default=True,
    show_default=True,
    help="--owe = encrypted-open (Enhanced Open, no password); --open = plain open (5GHz only). 6GHz always uses OWE.",
)
def create(band: str | None, ssid: str | None, owe: bool) -> None:
    """Write the hostapd + dnsmasq confs and install the units (idempotent; does not activate)."""
    profile = _active_or_default()
    band = band or profile.default_band
    if band not in profile.bands:
        raise SddcError(f"{profile.name} AP supports bands {profile.bands}, not {band!r}")
    ensure_ap(profile, band, ssid, owe=owe)
    sec = "OWE (encrypted-open)" if (owe or band == "6g") else "OPEN (no password)"
    click.secho(f"{profile.ssid} configured: {ssid or profile.ssid} · {_BANDS[band]['label']} · {sec}", fg="green")
    click.echo("  No PSK - phones join by SSID; the app authenticates via device identity + mDNS pin.")
    click.echo("  Bring it up with: sddc splatfarm ap up")


def _refuse_uncoordinated_splat(force: bool) -> None:
    """Refuse a standalone splat AP/captive bring-up that would create a
    splat<->meeting-scribe half-state.

    The coordinated path is ``sddc k3s mode splat``, which stops meeting-scribe
    and claims the radio BEFORE the field AP comes up. Running ``ap up`` /
    ``captive up`` directly while meeting-scribe still owns the radio is exactly
    what once left its net daemon crash-looping on :80 and the box in a confusing
    half-state. ``--force`` bypasses (recovery / debugging). Best-effort: if the
    unit state can't be read (e.g. not the GB10), allow.
    """
    if force:
        return
    try:
        from sddc.commands.gb10_coherence import _user_unit_active

        scribe_up = _user_unit_active("meeting-scribe.service") or _user_unit_active("meeting-scribe-net.service")
    except Exception:  # pragma: no cover - defensive
        return
    if scribe_up:
        raise SddcError(
            "meeting-scribe still owns the radio (its units are active). Switch "
            "coherently with `sddc k3s mode splat` (it stops meeting-scribe and "
            "claims the radio first), or pass --force to bring the AP up anyway."
        )


@ap.command("up")
@click.option(
    "--band",
    type=click.Choice(sorted(_BANDS)),
    default=None,
    help="Band (default: the box profile's default - 5GHz ch.36).",
)
@click.option(
    "--owe/--open",
    "owe",
    default=True,
    show_default=True,
    help="--owe = encrypted-open (default); --open = plain open (5GHz only). 6GHz always OWE.",
)
@click.option(
    "--allow-open-fallback",
    is_flag=True,
    default=False,
    help="Field 6GHz only: permit a failed 6GHz bring-up to fall back to UNENCRYPTED "
    "5GHz open (a confidentiality downgrade). Off by default (rolls back instead).",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Bypass the meeting-scribe coordination guard (use `sddc k3s mode splat` for the coherent path).",
)
def up(band: str | None, owe: bool, allow_open_fallback: bool, force: bool) -> None:
    """Bring up this box's AP (field: takes DellDemo-AP down first - single radio; home: LAR
    hostapd on 5GHz). A failed field 6GHz bring-up rolls back unless --allow-open-fallback.
    Delegates to `splatfarm ap up` when the CLI is present (native fallback otherwise)."""
    _refuse_uncoordinated_splat(force)
    if _use_splatfarm():
        args = ["up"] + (["--band", band] if band else [])
        if not owe:
            args.append("--open")
        if allow_open_fallback:
            args.append("--allow-open-fallback")
        ok, msg = _sf_ap(*args)
        click.secho(msg, fg="green" if ok else "yellow")
        if not ok and "DEGRADED" not in msg:
            raise SddcError("splatfarm ap up failed.")
        return
    profile = _active_or_default()
    ok, msg = activate_ap(profile, band, owe=owe, allow_open_fallback=allow_open_fallback)
    click.secho(msg, fg="green" if ok else "yellow")
    if not ok and "DEGRADED" not in msg:
        raise SddcError(f"{profile.ssid} activation failed.")


@ap.command("down")
def down() -> None:
    """Take this box's AP down. Delegates to `splatfarm ap down` when the CLI is present."""
    if _use_splatfarm():
        ok, msg = _sf_ap("down")
        click.secho(msg, fg="green" if ok else "red")
        if not ok:
            raise SddcError(msg)
        return
    ok, msg = deactivate_ap(_active_or_default())
    click.secho(msg, fg="green" if ok else "red")
    if not ok:
        raise SddcError(msg)


@ap.command("build-lar-hostapd")
def build_lar_hostapd_cmd() -> None:
    """Build + install the LAR-patched hostapd (/usr/local/sbin/hostapd-lar) - required for the
    amd AX210 5GHz AP (the AX210 phy is self-managed-regulatory and refuses a standalone 5GHz
    AP without it). Idempotent. Needs gcc/make/libnl-3-dev/libnl-genl-3-dev/libssl-dev."""
    ok, msg = build_lar_hostapd()
    click.secho(msg, fg="green" if ok else "red")
    if not ok:
        raise SddcError(msg)


@ap.command("status")
def status() -> None:
    """Show this box's AP state: SSID / band / channel / security / clients."""
    profile = _active_or_default()
    if not profile.hostapd_conf.exists():
        click.secho(f"{profile.ssid}: not created. Run `sddc splatfarm ap create`.", fg="yellow")
        return
    s = ap_status(profile)
    clients = _connected_clients(profile)
    active = s["active"] == "yes"

    click.secho(f"Splat {profile.name} AP", bold=True)
    click.echo(f"  State:       {click.style('active' if active else 'inactive', fg='green' if active else 'yellow')}")
    click.echo(f"  SSID:        {s['ssid']}")
    click.echo(f"  Band/chan:   {s['band']} / {s['channel']}")
    click.echo(f"  Security:    {s['security']}")
    click.echo(f"  Gateway:     {profile.cidr}")
    if profile.scribe_exclusive:
        scribe_state = _con_state(SCRIBE_AP_CON)
        click.echo(
            f"  Scribe AP:   {SCRIBE_AP_CON} is {scribe_state} "
            f"{'(radio yielded ✓)' if active and scribe_state != 'activated' else ''}"
        )
        if active and scribe_state == "activated":
            click.secho(
                "  WARNING: both APs report active - single-radio HW says one must win. Re-run `sddc splatfarm ap up`.",
                fg="red",
            )
    if "fallback" in s["security"]:
        click.secho("  NOTE: running the DEGRADED 5GHz-open fallback (wanted 6GHz OWE).", fg="yellow")
    if clients:
        click.echo(f"  Clients ({len(clients)}): {', '.join(clients)}")
    else:
        click.echo("  Clients:     none")
