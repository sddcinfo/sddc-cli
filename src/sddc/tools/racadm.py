"""Dell racadm SSH companion - used only for ops Redfish doesn't expose.

Plan B for PERC RAID lifecycle (varies by firmware) and license import.
Same shape as sddc.tools.talosctl: a thin subprocess wrapper over a
remote CLI. Plugins prefer Redfish (sddc.tools.idrac) and only fall back
here when a capability check declares Redfish insufficient.
"""

from __future__ import annotations

import shutil
import subprocess

from sddc.output import SddcError


class RacadmError(SddcError):
    """racadm subprocess failure."""


def racadm(
    *,
    host: str,
    user: str,
    password: str,
    args: list[str],
    timeout: int = 120,
) -> tuple[int, str, str]:
    """Run `racadm` over SSH against `host`. Returns (rc, stdout, stderr)."""
    if shutil.which("racadm") is None:
        raise RacadmError("racadm CLI not found in PATH; install Dell racadm")
    cmd = [
        "racadm",
        "-r",
        host,
        "-u",
        user,
        "-p",
        password,
        "--nocertwarn",
        *args,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def export_scp(
    *,
    host: str,
    user: str,
    password: str,
    target: str = "ALL",
    timeout: int = 600,
) -> str:
    """Export the Server Configuration Profile XML for cloning across a fleet."""
    rc, out, err = racadm(
        host=host,
        user=user,
        password=password,
        args=["get", "-t", "xml", "-c", "iDRAC.*", "-f", "/dev/stdout"],
        timeout=timeout,
    )
    if rc != 0:
        raise RacadmError(f"racadm export failed: {err.strip()}")
    return out


def get_raid_controllers(
    *,
    host: str,
    user: str,
    password: str,
) -> list[str]:
    """List PERC controller FQDDs (e.g. RAID.Integrated.1-1)."""
    rc, out, err = racadm(
        host=host,
        user=user,
        password=password,
        args=["raid", "get", "controllers"],
    )
    if rc != 0:
        raise RacadmError(f"racadm raid get failed: {err.strip()}")
    fqdds: list[str] = []
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("RAID.") or line.startswith("Controller"):
            fqdds.append(line.split()[0])
    return fqdds
