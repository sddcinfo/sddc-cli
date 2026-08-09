"""sddc gb10 firmware - host firmware/driver updates via fwupd + LVFS.

Brings the GB10's *host* firmware up to the LVFS baseline: the Embedded
Controller, UEFI/system firmware, the UEFI ``dbx`` revocation list,
Thunderbolt/USB4 controllers, docks, etc. Uses fwupd's capsule-on-disk flow -
most system-firmware updates are *staged* on disk and applied by UEFI on the
next reboot.

Distinct from the two upgrade surfaces it sits beside:
  * ``sddc firmware`` - Supermicro *BMC* firmware over Redfish (other HW).
  * ``sddc gb10 upgrade`` - the k3s *software* self-upgrade (git → helm).

Runs on THIS machine by default; pass ``--remote <host>`` to drive a different
GB10 over SSH (e.g. ``--remote <host>``). Privileged fwupd operations
(refresh/update) run under ``sudo`` so they work over a non-interactive SSH
session where polkit has no active login seat to authorize against.

Usage:
  sddc gb10 firmware status                  # devices + pending upgrades (read-only)
  sddc gb10 firmware status --refresh        # pull latest LVFS metadata first
  sddc gb10 firmware refresh                 # refresh LVFS metadata only
  sddc gb10 firmware list                    # raw `fwupdmgr get-upgrades`
  sddc gb10 firmware apply                   # refresh → stage all updates (no reboot)
  sddc gb10 firmware apply --reboot          # …then reboot to apply staged capsules
  sddc gb10 firmware apply --remote <host>
"""

from __future__ import annotations

import json

import click

from sddc.commands.gb10 import (
    _connection_options,
    _ok,
    _run_remote,
    _step,
    _target_desc,
    _warn,
    gb10,
)
from sddc.output import SddcError

# fwupd CLI exit codes (see fwupd's FwupdError / main.c):
# 0 = success, 1 = generic failure, 2 = nothing to do, 3 = not found.
# "nothing to do" is a SUCCESS for our idempotent flows - there were simply
# no pending upgrades / the metadata was already fresh.
_FWUPD_NOTHING_TO_DO = 2


def _fwupd_ok(rc: int) -> bool:
    return rc in (0, _FWUPD_NOTHING_TO_DO)


def _ensure_fwupd(host, user, key) -> None:
    """Make sure the fwupd client + daemon are present (idempotent)."""
    rc, _, _ = _run_remote(host, user, key, "command -v fwupdmgr", check=False)
    if rc == 0:
        return
    _step("fwupdmgr not found - installing fwupd")
    _run_remote(
        host,
        user,
        key,
        "sudo DEBIAN_FRONTEND=noninteractive apt-get update -qq 2>&1 || true && "
        "sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -qq fwupd",
        timeout=300,
    )
    _ok("installed")


def _refresh(host, user, key) -> None:
    """Pull the latest LVFS metadata (idempotent; tolerates 'already fresh')."""
    # --force re-downloads even when the local cache is recent, so the call is
    # deterministic rather than silently skipping on a "too soon" timer.
    rc, out, err = _run_remote(host, user, key, "sudo fwupdmgr refresh --force", check=False, timeout=120)
    if not _fwupd_ok(rc):
        raise SddcError(f"fwupdmgr refresh failed (exit {rc}):\n{(err or out).strip()[:400]}")
    last = (out or err).strip().splitlines()
    _ok(last[-1] if last else "metadata refreshed")


def _get_upgrades_json(host, user, key) -> tuple[int, list[dict]]:
    """Return ``(rc, devices)`` from ``fwupdmgr get-upgrades --json``.

    fwupd prints a JSON error object (and exits 2) when nothing is upgradable;
    we normalize that to an empty device list so callers don't special-case it.
    """
    rc, out, _ = _run_remote(host, user, key, "fwupdmgr get-upgrades --json", check=False, timeout=120)
    devices: list[dict] = []
    try:
        devices = json.loads(out).get("Devices", []) if out.strip() else []
    except json.JSONDecodeError, AttributeError:
        devices = []
    return rc, devices


def _summarize_upgrades(devices: list[dict]) -> None:
    """Print a one-line-per-pending-release summary of get-upgrades JSON."""
    if not devices:
        _ok("no pending firmware upgrades - at the LVFS baseline")
        return
    needs_reboot = False
    for dev in devices:
        name = dev.get("Name", "?")
        cur = dev.get("Version", "?")
        flags = dev.get("Flags", []) or []
        dev_reboot = "needs-reboot" in flags
        for rel in dev.get("Releases", []) or []:
            new = rel.get("Version", "?")
            urgency = rel.get("Urgency", "")
            rel_reboot = dev_reboot or ("needs-reboot" in (rel.get("Flags", []) or []))
            needs_reboot = needs_reboot or rel_reboot
            tag = " [reboot]" if rel_reboot else ""
            urg = f" ({urgency})" if urgency else ""
            click.echo(f"    • {name}: {cur} → {new}{urg}{tag}")
    if needs_reboot:
        click.echo()
        _warn("one or more updates stage a capsule that is applied on the NEXT REBOOT")


@gb10.group("firmware")
def firmware() -> None:
    """Host firmware/driver updates via fwupd + LVFS (EC, UEFI, dbx, TBT, dock)."""


@firmware.command("status")
@_connection_options
@click.option("--refresh", "do_refresh", is_flag=True, help="Pull latest LVFS metadata before reporting.")
def status(host, user, key, do_refresh) -> None:
    """Show installed firmware versions + any pending LVFS upgrades.

    Read-only by default. Pending upgrades are only as fresh as the local LVFS
    metadata, so pass ``--refresh`` (or run ``sddc gb10 firmware refresh``) to
    pull the latest before reporting.
    """
    _step(f"fwupd device inventory ({_target_desc(host, user)})")
    _ensure_fwupd(host, user, key)

    if do_refresh:
        _step("Refreshing LVFS metadata")
        _refresh(host, user, key)

    _step("Installed firmware (fwupdmgr get-devices)")
    rc, out, err = _run_remote(host, user, key, "fwupdmgr get-devices", check=False, timeout=120)
    if not _fwupd_ok(rc):
        raise SddcError(f"fwupdmgr get-devices failed (exit {rc}):\n{(err or out).strip()[:400]}")
    click.echo((out or err).rstrip())

    _step("Pending upgrades (fwupdmgr get-upgrades)")
    grc, devices = _get_upgrades_json(host, user, key)
    if not _fwupd_ok(grc) and not devices:
        # A genuine error (not just "nothing to do" and not parseable JSON).
        _warn(f"get-upgrades returned exit {grc}; metadata may be stale (try --refresh)")
    _summarize_upgrades(devices)


@firmware.command("refresh")
@_connection_options
def refresh(host, user, key) -> None:
    """Pull the latest firmware metadata from LVFS (idempotent)."""
    _step(f"Refreshing LVFS metadata ({_target_desc(host, user)})")
    _ensure_fwupd(host, user, key)
    _refresh(host, user, key)


@firmware.command("list")
@_connection_options
def list_(host, user, key) -> None:
    """Show pending upgrades verbatim (raw ``fwupdmgr get-upgrades``)."""
    _ensure_fwupd(host, user, key)
    rc, out, err = _run_remote(host, user, key, "fwupdmgr get-upgrades", check=False, timeout=120)
    click.echo((out or err).rstrip())
    if not _fwupd_ok(rc):
        raise SddcError(f"fwupdmgr get-upgrades failed (exit {rc})")


@firmware.command("apply")
@_connection_options
@click.option(
    "--reboot/--no-reboot",
    default=False,
    show_default=True,
    help="Reboot after staging so UEFI applies the capsule(s). Default stages only.",
)
@click.option("--no-refresh", is_flag=True, help="Skip the LVFS metadata refresh (use the local cache).")
@click.option("--wait-timeout", default=1800, show_default=True, type=int, help="Timeout (s) for the update step.")
def apply(host, user, key, reboot, no_refresh, wait_timeout) -> None:
    """Bring host firmware to the LVFS baseline: refresh → stage all updates.

    \b
    Steps:
      1. ensure fwupd is installed
      2. refresh LVFS metadata (unless --no-refresh)
      3. fwupdmgr update -y --no-reboot-check  (stages capsule-on-disk updates)
      4. report what was staged; reboot if --reboot was given

    System-firmware updates (EC, UEFI) are staged on disk and only take effect
    after a reboot, when UEFI applies the capsule. The appliance keeps running
    normally until then, so staging is non-disruptive - schedule the reboot for
    a maintenance window, or pass --reboot to do it now.
    """
    target = _target_desc(host, user)
    click.secho(f"\n=== sddc gb10 firmware apply ({target}) ===", bold=True)

    _step("1/4 Ensure fwupd is installed")
    _ensure_fwupd(host, user, key)
    _ok()

    if no_refresh:
        _step("2/4 Refresh LVFS metadata - skipped (--no-refresh)")
    else:
        _step("2/4 Refresh LVFS metadata")
        _refresh(host, user, key)

    # Show the operator exactly what is about to be staged before we do it.
    _step("3/4 Pending upgrades")
    _, devices = _get_upgrades_json(host, user, key)
    _summarize_upgrades(devices)
    if not devices:
        click.secho("\n✓ already at the LVFS baseline - nothing to apply.", fg="green", bold=True)
        return

    _step("4/4 Stage updates (fwupdmgr update -y --no-reboot-check)")
    # --assume-yes answers every confirmation; --no-reboot-check keeps fwupd
    # from auto-rebooting (we own that decision via --reboot). Output is
    # captured then echoed since the gb10 SSH helper does not stream live.
    rc, out, err = _run_remote(
        host,
        user,
        key,
        "sudo fwupdmgr update --assume-yes --no-reboot-check",
        check=False,
        timeout=wait_timeout,
    )
    click.echo((out or err).rstrip())
    if not _fwupd_ok(rc):
        raise SddcError(f"fwupdmgr update failed (exit {rc}). Inspect `fwupdmgr get-results`.")
    _ok("updates staged")

    if reboot:
        _step("Rebooting to apply staged capsule(s)")
        # `&& exit 0` keeps the SSH channel teardown from looking like a failure
        # when the box drops the connection mid-reboot.
        _run_remote(host, user, key, "sudo systemctl reboot || sudo reboot", check=False, timeout=30)
        click.secho(
            f"\n✓ reboot issued - {target} will apply the firmware capsule(s) on boot.\n"
            "  Re-run `sddc gb10 firmware status` once it is back up to confirm the new versions.",
            fg="green",
            bold=True,
        )
    else:
        click.secho(
            "\n✓ firmware staged. A REBOOT is required to apply system-firmware capsules.\n"
            f"  Reboot when ready (e.g. `ssh ... sudo reboot`), or re-run with --reboot.\n"
            f"  Verify after boot: `sddc gb10 firmware status"
            f"{f' --remote {host}' if host else ''}`.",
            fg="green",
            bold=True,
        )
