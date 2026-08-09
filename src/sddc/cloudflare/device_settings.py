"""WARP device profiles, and the split tunnel that keeps a box reachable.

Ported from the Mac fleet CLI with one deliberate change, and it is the whole
reason this file needed writing rather than copying.

The upstream helper reads and writes the split tunnel with no profile id, which is
the account's **default** device profile. On a single-purpose account that is
harmless. On this one it is not: adding the operator's management address there
would route it outside WARP for every enrolled device in the sddcinfo
organisation, not only for the egress node that needed it. So the excludes go
on a dedicated profile, matched to this node's enrolment identity and given a
precedence that puts it ahead of the default.

The excludes themselves are not optional and are not tidiness. Full-tunnel WARP
captures the default route including its own management plane: without them,
inbound SSH replies get pulled into WARP and hang, and cloudflared cannot dial
the tunnel edge, so the IP-independent path never comes up either. The first
box built this way locked itself out, and survived a reboot still locked out.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .client import CFClient

# Cloudflare Tunnel (argotunnel) edge range. cloudflared dials these, and they
# MUST bypass WARP or the management tunnel routes into the very tunnel it
# manages and can never connect.
ARGOTUNNEL_EDGE_V4 = "198.41.192.0/20"


@dataclass
class SplitTunnelEntry:
    address: str | None = None
    host: str | None = None
    description: str = ""

    @classmethod
    def from_api(cls, data: Any) -> SplitTunnelEntry:
        return cls(
            address=getattr(data, "address", None),
            host=getattr(data, "host", None),
            description=getattr(data, "description", "") or "",
        )

    def as_body(self) -> dict[str, str]:
        body: dict[str, str] = {}
        if self.address:
            body["address"] = self.address
        elif self.host:
            body["host"] = self.host
        if self.description:
            body["description"] = self.description
        return body

    @property
    def key(self) -> str | None:
        return self.address or self.host


@dataclass
class DeviceProfile:
    id: str
    name: str
    precedence: float
    default: bool
    # The expression deciding which devices this profile applies to. Carried
    # because it is the field most able to be wrong without looking wrong: a
    # profile whose match selects no device still lists, still reports its
    # excludes, and still reads as provisioned. Leaving it off the model also
    # made every read of it answer None, which is not the same as knowing.
    match: str | None = None

    @classmethod
    def from_api(cls, data: Any) -> DeviceProfile:
        return cls(
            id=str(getattr(data, "policy_id", "") or getattr(data, "id", "")),
            name=str(getattr(data, "name", "") or ""),
            precedence=float(getattr(data, "precedence", 0) or 0),
            default=bool(getattr(data, "default", False)),
            match=getattr(data, "match", None),
        )


class DeviceSettingsManager:
    """Device profiles and their split tunnels.

    Every method that writes names the profile it writes to. There is no
    default-profile convenience, because the one time that convenience is used
    by accident it changes egress for every device in the organisation.
    """

    def __init__(self, client: CFClient):
        self.client = client
        self.account_id = client.require_account_id()

    def list_profiles(self) -> list[DeviceProfile]:
        # Custom profiles only. The default one is reached through its own
        # resource, which is a distinction worth keeping: this class should not
        # be able to touch it by accident.
        found = self.client.sdk.zero_trust.devices.policies.custom.list(account_id=self.account_id)
        return [DeviceProfile.from_api(entry) for entry in found]

    def get_profile_by_name(self, name: str) -> DeviceProfile | None:
        for profile in self.list_profiles():
            if profile.name == name:
                return profile
        return None

    def default_profile(self) -> DeviceProfile | None:
        """The account default, read only so a plan can name what it is leaving alone."""
        found = self.client.sdk.zero_trust.devices.policies.default.get(account_id=self.account_id)
        return DeviceProfile.from_api(found) if found else None

    def ensure_profile(
        self,
        name: str,
        *,
        match: str,
        precedence: int,
        service_mode: str = "warp",
    ) -> tuple[DeviceProfile, str]:
        """A profile scoped to one set of devices, created if absent.

        `match` is a Zero Trust expression selecting which devices this applies
        to. Scoping it is the point: a profile that matches everything is the
        default profile with extra steps.

        An existing profile has its match converged rather than being accepted
        as it stands. Returning early on "it exists" is how a profile created
        once with an expression that matches nothing stays that way: the
        excludes read back correctly, the profile looks provisioned, and every
        device silently falls through to the account default. On this node that
        meant full-tunnel WARP swallowing the management address and the tunnel
        edge, and a box reachable by nothing.
        """
        existing = self.get_profile_by_name(name)
        if existing:
            if existing.match == match:
                return existing, "exists"
            edited = self.client.sdk.zero_trust.devices.policies.custom.edit(
                policy_id=existing.id,
                account_id=self.account_id,
                match=match,
            )
            return DeviceProfile.from_api(edited), "match corrected"
        created = self.client.sdk.zero_trust.devices.policies.custom.create(
            account_id=self.account_id,
            name=name,
            match=match,
            precedence=float(precedence),
            enabled=True,
            service_mode_v2={"mode": service_mode},
        )
        return DeviceProfile.from_api(created), "created"

    def get_split_tunnel_excludes(self, profile_id: str) -> list[SplitTunnelEntry]:
        found = self.client.sdk.zero_trust.devices.policies.custom.excludes.get(
            policy_id=profile_id, account_id=self.account_id
        )
        return [SplitTunnelEntry.from_api(entry) for entry in found]

    def set_split_tunnel_excludes(self, profile_id: str, entries: list[SplitTunnelEntry]) -> None:
        self.client.sdk.zero_trust.devices.policies.custom.excludes.update(
            policy_id=profile_id,
            account_id=self.account_id,
            body=[entry.as_body() for entry in entries],
        )

    def ensure_excludes(self, profile_id: str, wanted: list[SplitTunnelEntry]) -> list[str]:
        """Add what is missing, preserving every existing entry verbatim.

        Returns what was added, so a caller can report it and roll it back. The
        preservation matters: this list is shared with whatever else the profile
        is for, and replacing it wholesale is how an unrelated exclusion
        disappears without anyone noticing.
        """
        current = self.get_split_tunnel_excludes(profile_id)
        held = {entry.key for entry in current}
        added: list[str] = []
        body = list(current)
        for entry in wanted:
            if entry.key and entry.key not in held:
                body.append(entry)
                added.append(entry.key)
        if added:
            self.set_split_tunnel_excludes(profile_id, body)
        return added
