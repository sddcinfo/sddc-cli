"""sddc splatfarm - self-contained k3s-pod splat pipeline (GB10 / amd-gaming / cloud).

Public surface:
    sddc splatfarm up            - helm upgrade --install the pod (--profile local|cloud|gb10)
    sddc splatfarm down          - helm uninstall (hostPath data preserved)
    sddc splatfarm status        - pod phase + in-pod /health (jobs total/running)
    sddc splatfarm profile       - list deploy profiles + posture
    sddc splatfarm enroll-device - trust/revoke a device key in the pod TrustStore
    sddc splatfarm pairing       - emit the TOFU pairing QR a phone scans to enroll the pod
    sddc splatfarm parity        - enforce amd-gaming(home) <-> GB10(gb10) k3s posture parity
    sddc splatfarm viewer-url    - print the tokenized in-pod browser/VR viewer link
    sddc splatfarm viewer-ca     - export the viewer's local-CA trust anchor (WebGPU/WebXR)
    sddc splatfarm ap            - the dedicated, autonomous splat-field WiFi AP (scribe-exclusive)
    sddc splatfarm mdns          - host-side Bonjour advertiser so phones auto-discover the pod

Deploy parity: `sddc k3s deploy --stack splatfarm` runs the same chart install.
"""

from __future__ import annotations

# Command submodules - imported for the side-effect of attaching @splatfarm.command()
# subcommands to the group.
from sddc.commands.splatfarm import (  # noqa: F401
    ap,
    captive,
    down,
    enroll_device,
    field_status,
    mdns,
    pairing,
    parity,
    profile,
    status,
    up,
    viewer,
)
from sddc.commands.splatfarm._group import splatfarm

__all__ = ["splatfarm"]
