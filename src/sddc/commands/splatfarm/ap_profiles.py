"""AP profile declarations for the splatfarm access points.

Split out of ``ap.py`` to keep that module under the 1000-line ceiling. Pure
data: the profile dataclass, the two box profiles (GB10 field AP on the
MT7925, amd home AP on the AX210), and the which-box-am-I probe. The AP
lifecycle code in ``ap.py`` re-exports these names, so callers keep importing
them from ``ap``.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ApProfile:
    """Everything that differs between the GB10 field AP and the amd home AP. The lifecycle
    code is profile-driven so the two boxes can never silently diverge."""

    name: str  # "field" | "home"
    ssid: str
    iface: str
    chip: str  # documentary: which radio
    gateway_ip: str
    dhcp_start: str
    dhcp_end: str
    hostapd_conf: Path
    dnsmasq_conf: Path
    ap_unit: str
    dhcp_unit: str
    lar: bool  # AX210 self-managed → LAR-patched hostapd + noscan + scan-prime
    scribe_exclusive: bool  # GB10 yields DellDemo-AP on the single radio; amd has no scribe
    manage_via_nm: bool  # GB10 toggles the iface via nmcli; amd is systemd-networkd (no nmcli)
    bands: tuple[str, ...]  # bands this box may use
    default_band: str

    @property
    def cidr(self) -> str:
        return f"{self.gateway_ip}/24"

    @property
    def subnet_prefix(self) -> str:
        return self.gateway_ip.rsplit(".", 1)[0] + "."

    @property
    def ap_unit_path(self) -> Path:
        return Path(f"/etc/systemd/system/{self.ap_unit}")

    @property
    def dhcp_unit_path(self) -> Path:
        return Path(f"/etc/systemd/system/{self.dhcp_unit}")


FIELD_PROFILE = ApProfile(
    name="field",
    ssid="splatfarm-field",
    iface="wlP9s9",
    chip="MT7925",
    gateway_ip="10.42.0.1",
    dhcp_start="10.42.0.10",
    dhcp_end="10.42.0.254",
    hostapd_conf=Path("/etc/hostapd/splatfarm-field.conf"),
    dnsmasq_conf=Path("/etc/hostapd/splatfarm-field-dnsmasq.conf"),
    ap_unit="splatfarm-field-ap.service",
    dhcp_unit="splatfarm-field-dhcp.service",
    lar=False,
    scribe_exclusive=True,
    manage_via_nm=True,
    bands=("5g", "6g"),
    default_band="5g",
)
HOME_PROFILE = ApProfile(
    name="home",
    ssid="splatfarm-home",
    iface="wlp8s0",
    chip="AX210",
    # 192.168.42.0/24 - MUST stay outside amd's k3s pod CIDR 10.42.0.0/16 (cni0 = 10.42.0.1),
    # else kube-router's pod firewall drops every AP client (L2/DHCP work, L3 unicast dies).
    gateway_ip="192.168.42.1",
    dhcp_start="192.168.42.10",
    dhcp_end="192.168.42.254",
    hostapd_conf=Path("/etc/hostapd/splatfarm-home.conf"),
    dnsmasq_conf=Path("/etc/hostapd/splatfarm-home-dnsmasq.conf"),
    ap_unit="splatfarm-home-ap.service",
    dhcp_unit="splatfarm-home-dhcp.service",
    lar=True,
    scribe_exclusive=False,
    manage_via_nm=False,
    bands=("5g",),
    default_band="5g",  # AX210 LAR: 5GHz only (no 6g; 2.4 is disallowed by policy)
)
PROFILES: tuple[ApProfile, ...] = (FIELD_PROFILE, HOME_PROFILE)


def profile_for_iface() -> ApProfile | None:
    """The profile whose AP interface exists on THIS box (GB10→field, amd→home). None on a
    box with neither (a dev Mac / cloud), where every AP entrypoint no-ops."""
    for p in PROFILES:
        if Path(f"/sys/class/net/{p.iface}").exists():
            return p
    return None
