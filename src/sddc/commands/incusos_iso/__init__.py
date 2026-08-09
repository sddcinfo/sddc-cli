"""IncusOS ISO provisioning commands: generate-iso, install, provision, discover-disks.

Install method: NVMe staging + efibootmgr BootNext.
- Parse ISO GPT (2048-byte sectors) with iso_utils.parse_iso_gpt()
- Stage all partitions to /dev/nvme0n1 (512-byte sector GPT)
- Create EFI boot entry with efibootmgr, set BootNext
- After install: set BootOrder = PXE + Disk, delete installer entry

This module was split into a package; the poll/wait helpers below stay
in the package ``__init__`` (rather than a submodule) so their module
globals ARE the ``sddc.commands.incusos_iso`` namespace. That keeps
``unittest.mock.patch("sddc.commands.incusos_iso._check_api_once")`` (and
the sibling helpers) rebinding the exact name resolved at call time -
behavior-preserving relative to the original single-file module.
"""

import json
import subprocess
import time

import click

from ._core import (
    INSTALL_API_TIMEOUT,
    INSTALL_POLL_INTERVAL,
    _api_port,
    _base_image,
    _clear_ipmi_override,
    _finalize_boot_order,
    _find_install_disk,
    _get_prov_config,
    _image_dir,
    _parse_disk_id,
    _prov_cfg,
    _set_efibootmgr_bootnext,
    _stage_nvme_installer,
    _update_nodes_json,
    _wait_for_rescue_ssh,
    _wipe_nvme_aggressive,
    _wipe_nvme_staging,
)


def _wait_for_api(ip, timeout):
    """Poll IncusOS runtime API until it responds or timeout.

    Uses the same liveness signal as _check_api_once: any structured
    incus-osd response on /os/1.0 (sync or 403/error) proves the runtime
    is up. Joiners can't return sync without the mgmt-admin cert, so we
    must accept 403/error here too.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _check_api_once(ip):
            return True
        remaining = int(deadline - time.time())
        if remaining > 0:
            click.echo(f"  ... waiting ({remaining}s remaining)")
        time.sleep(INSTALL_POLL_INTERVAL)
    return False


def _check_api_once(ip):
    """Non-blocking single check if IncusOS runtime is listening on 8443.

    The /os/1.0 endpoint requires a trusted client cert -- without one,
    incus-osd returns a structured `{"error": "not authorized"}` (403).
    For the post-install polling we just want to know "is the runtime
    actually up", so any structured incus-osd response -- whether sync
    (authorized) or error (unauthorized) -- proves the daemon is alive.
    Joiners don't get the mgmt-admin cert preseeded (that only lands on
    the leader), so they will always be at the "error" state until the
    cluster join propagates trust certs.
    """
    try:
        r = subprocess.run(
            ["curl", "-sk", "--connect-timeout", "3", "--max-time", "5", f"https://{ip}:{_api_port()}/os/1.0"],
            capture_output=True,
            text=True,
            timeout=8,
        )
        if r.returncode != 0 or not r.stdout.strip():
            return False
        try:
            data = json.loads(r.stdout)
        except json.JSONDecodeError:
            return False
        return data.get("type") in ("sync", "error")
    except Exception:
        return False


def _check_apps_ready(ip):
    """Check if Incus daemon is running (apps installed and healthy).

    Queries /1.0 (Incus daemon API, not /os/1.0 which is incus-osd).
    Parses JSON and checks api_status == "stable".
    """
    try:
        r = subprocess.run(
            ["curl", "-sk", "--connect-timeout", "3", "--max-time", "5", f"https://{ip}:{_api_port()}/1.0"],
            capture_output=True,
            text=True,
            timeout=8,
        )
        if r.returncode != 0:
            return False
        data = json.loads(r.stdout)
        return data.get("metadata", {}).get("api_status") == "stable"
    except Exception:
        return False


def _wait_for_apps(ip, hostname, timeout=600):
    """Poll /1.0 until apps are ready or timeout."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _check_apps_ready(ip):
            click.echo(f"[{hostname}]   Apps are ready (api_status=stable)")
            return True
        remaining = int(deadline - time.time())
        if remaining > 0 and remaining % 60 < 16:
            click.echo(f"[{hostname}]   ... waiting for apps ({remaining}s remaining)")
        time.sleep(15)
    click.echo(f"[{hostname}]   Warning: apps not ready within {timeout}s")
    return False


def _check_rescue_ssh_once(ip):
    """Non-blocking single check if rescue SSH is up."""
    from sddc.ssh import SSH_OPTS, get_ssh_key

    try:
        r = subprocess.run(
            ["ssh"] + SSH_OPTS + ["-i", get_ssh_key(), f"root@{ip}", "echo ok"],
            capture_output=True,
            text=True,
            timeout=8,
        )
        return r.returncode == 0
    except Exception:
        return False


def _wait_for_node_down(ip, timeout=60):
    """Wait for node to become unreachable (confirms power cycle happened)."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not _check_rescue_ssh_once(ip) and not _check_api_once(ip):
            return True
        time.sleep(3)
    return False


def _wait_for_api_or_rescue(ip, timeout):
    """Poll both IncusOS API and rescue SSH. Returns 'api', 'rescue', or None.

    First waits for the node to go DOWN (confirms power cycle), then
    polls for it to come back up. Whichever responds first wins.
    Timeout is caller-provided (default INSTALL_API_TIMEOUT=600s).
    """
    # Wait for node to go down (max 60s) -- prevents detecting
    # the pre-reboot rescue session as a post-install response
    click.echo("  Waiting for node to go down...")
    if _wait_for_node_down(ip, timeout=60):
        click.echo("  Node is down, waiting for post-install response...")
    else:
        click.echo("  Warning: node didn't go down within 60s, polling anyway...")

    deadline = time.time() + timeout
    while time.time() < deadline:
        if _check_api_once(ip):
            return "api"
        if _check_rescue_ssh_once(ip):
            return "rescue"
        remaining = int(deadline - time.time())
        if remaining > 0 and remaining % 60 < 16:
            click.echo(f"  ... waiting ({remaining}s remaining)")
        time.sleep(15)
    return None


def _log_installed_version(hostname, ip):
    """Query IncusOS API and log installed version. Non-fatal on failure."""
    try:
        r = subprocess.run(
            ["curl", "-sk", "--connect-timeout", "5", "--max-time", "10", f"https://{ip}:{_api_port()}/os/1.0"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if r.returncode == 0 and r.stdout.strip():
            data = json.loads(r.stdout)
            env = data.get("metadata", {}).get("environment", {})
            version = env.get("os_version", "unknown")
            click.echo(f"[{hostname}]   Installed version: {version}")
            return version
    except Exception as e:
        click.echo(f"[{hostname}]   Warning: could not verify version: {e}")
    return None


# Command callables - registered onto the `incusos` group in sddc.cli.
from .clean import clean_staging
from .discover import discover_disks
from .generate import generate_iso
from .install import install
from .provision import provision
from .verify import verify_iso_signing

__all__ = [
    "INSTALL_API_TIMEOUT",
    "INSTALL_POLL_INTERVAL",
    "_api_port",
    "_base_image",
    "_check_api_once",
    "_check_apps_ready",
    "_check_rescue_ssh_once",
    "_clear_ipmi_override",
    "_find_install_disk",
    "_finalize_boot_order",
    "_get_prov_config",
    "_image_dir",
    "_log_installed_version",
    "_parse_disk_id",
    "_prov_cfg",
    "_set_efibootmgr_bootnext",
    "_stage_nvme_installer",
    "_update_nodes_json",
    "_wait_for_api",
    "_wait_for_api_or_rescue",
    "_wait_for_apps",
    "_wait_for_node_down",
    "_wait_for_rescue_ssh",
    "_wipe_nvme_aggressive",
    "_wipe_nvme_staging",
    "clean_staging",
    "discover_disks",
    "generate_iso",
    "install",
    "provision",
    "verify_iso_signing",
]
