"""Host-applicability gate for the admin console.

The console renders one control plane, but many cards drive appliance-only
machinery (the MT7925 radio, PXE provisioning, firmware/apt, GPU-mode
arbitration, WARP/WAN, self-update, remote-support enrollment). Off the gb10
appliance those capabilities do not exist, so the routes behind those cards are
refused SERVER-SIDE, not merely hidden in the browser: a hidden card is still a
reachable URL, and the review requires host-applicability enforced before job
creation, not just as app.js presentation.

This module owns the committed route-to-profile matrix and one middleware that
403s a gb10-only route on a non-gb10 host. Matching is prefix-based but
SEGMENT-AWARE, so gating ``/api/admin/host`` never catches the host-neutral
``/api/admin/host-profile`` endpoint that tells the frontend what to render.
"""

from __future__ import annotations

from sddc import host_profile

# Route prefixes that require the gb10 appliance profile. Everything behind one
# of these (reads AND mutations) is 403'd on a non-gb10 host: the card is hidden
# and its status endpoint must not leak appliance internals either. k3s
# topology/status stay OFF this list on purpose, since a linux-server also runs
# k3s, so the cluster view is host-neutral (system/security/ppt reads too).
GB10_ONLY_PREFIXES: tuple[str, ...] = (
    "/api/admin/gpu",  # GPU-mode switch/repair (appliance mode arbitration)
    "/api/admin/imagegen",  # imagegen GPU app up/down
    "/api/admin/host",  # host firmware-apply / apt-ensure / upgrade
    "/api/admin/splat",  # splatfarm radio + GPU mode
    "/api/admin/radio",  # MT7925 AP ownership
    "/api/admin/provision",  # PXE provisioning of other boxes
    "/api/admin/remote",  # remote-support enrollment (Dell serial posture)
    "/api/admin/versions",  # appliance min-version remediation
    "/api/admin/update",  # appliance self-update
    "/api/admin/wan",  # WAN/portal proxy to the net daemon (AP side)
    "/api/admin/warp",  # WARP egress proxy to the net daemon
)


def console_profile() -> str:
    """The console host's profile name, fail-closed. A misconfiguration reads as
    a NON-gb10 posture (the safe default keeps appliance routes refused)."""
    try:
        return host_profile.host_profile_name()
    except host_profile.HostProfileError:
        return host_profile.LINUX_SERVER


def is_gb10_host() -> bool:
    return console_profile() == host_profile.GB10


def _prefix_matches(path: str, prefix: str) -> bool:
    """Segment-aware: ``/api/admin/host`` matches ``/api/admin/host`` and
    ``/api/admin/host/x`` but NOT ``/api/admin/host-profile``."""
    return path == prefix or path.startswith(prefix + "/")


def is_gb10_only_path(path: str) -> bool:
    """True when a route path is appliance-only (should 403 off gb10)."""
    return any(_prefix_matches(path, p) for p in GB10_ONLY_PREFIXES)
