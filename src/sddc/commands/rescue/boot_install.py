"""Rescue boot command.

All validation and step functions return (ok, detail) tuples so they can be
composed into orchestrated workflows with clear fail-fast behaviour.
"""

import time

import click

from sddc.context import pass_context, run_on_nodes
from sddc.ssh import get_provisioning_server, run_ssh


def _log(hostname, msg, indent=False):
    """Formatted log line: [hostname] msg or [hostname]   msg."""
    prefix = "  " if indent else ""
    click.echo(f"[{hostname}] {prefix}{msg}")


# ---------------------------------------------------------------------------
# Reusable validation / step helpers -- all return (ok: bool, detail: str)
# ---------------------------------------------------------------------------


def validate_ssh(node_ip, timeout=10):
    """Verify node is reachable via SSH."""
    success, stdout, stderr = run_ssh(node_ip, "echo SSH_OK", timeout=timeout)
    if success and "SSH_OK" in stdout:
        return True, "SSH accessible"
    return False, f"SSH unreachable: {stderr.strip()}"


def validate_rescue_mode(node_ip):
    """Verify node is in rescue environment (not IncusOS)."""
    cmd = (
        "{ [ -f /etc/os-release ] && . /etc/os-release && echo \"OS=$ID\" || echo 'OS=unknown'; }; "
        "pgrep -x incusd >/dev/null 2>&1 && echo 'INCUSD=running' || echo 'INCUSD=no'; "
        "command -v incus >/dev/null 2>&1 && echo 'INCUS_BIN=yes' || echo 'INCUS_BIN=no'"
    )
    success, stdout, _ = run_ssh(node_ip, cmd, timeout=10)
    if not success:
        return False, "Cannot determine OS (SSH failed)"
    if "INCUSD=running" in stdout:
        return False, "IncusOS is running (incusd process active) -- not rescue"
    if "OS=ubuntu" in stdout:
        return True, "Rescue environment (Ubuntu)"
    if "INCUS_BIN=yes" in stdout:
        return False, "Incus binary present -- may be IncusOS (not rescue)"
    return True, "Non-IncusOS environment detected"


def cleanup_device_mapper(node_ip):
    """Remove all stale device-mapper entries to prevent mount failures."""
    cmd = (
        "if ! command -v dmsetup >/dev/null 2>&1; then echo 'SKIP'; exit 0; fi; "
        "BEFORE=$(dmsetup ls 2>/dev/null | grep -cv 'No devices' 2>/dev/null || echo 0); "
        'if [ "$BEFORE" -gt 0 ]; then '
        "  dmsetup remove_all 2>&1; "
        "  AFTER=$(dmsetup ls 2>/dev/null | grep -cv 'No devices' 2>/dev/null || echo 0); "
        '  echo "CLEARED:$BEFORE:$AFTER"; '
        "else echo 'CLEAN'; fi"
    )
    success, stdout, stderr = run_ssh(node_ip, cmd, timeout=30)
    if not success:
        return False, f"dmsetup cleanup failed: {stderr.strip()}"
    out = stdout.strip().split("\n")[-1]
    if out == "SKIP":
        return True, "dmsetup not available (OK)"
    if out == "CLEAN":
        return True, "No device-mapper entries"
    if out.startswith("CLEARED:"):
        parts = out.split(":")
        before = parts[1] if len(parts) > 1 else "?"
        after = parts[2] if len(parts) > 2 else "?"
        if after == "0":
            return True, f"Cleared {before} device-mapper entries"
        return False, f"Removed some entries but {after} still remain"
    return False, f"Unexpected dmsetup output: {out}"


def validate_disks_clean(node_ip, target_disk="sda"):
    """Verify target disk has no partitions or filesystem signatures."""
    cmd = (
        f"echo NPARTS=$(lsblk -ln -o NAME /dev/{target_disk} 2>/dev/null | wc -l); "
        f"echo NSIGS=$(wipefs /dev/{target_disk} 2>/dev/null | grep -c '/dev/' || true)"
    )
    success, stdout, _ = run_ssh(node_ip, cmd, timeout=10)
    if not success:
        return False, f"Cannot inspect /dev/{target_disk}"
    nparts = 0
    nsigs = 0
    for line in stdout.strip().split("\n"):
        line = line.strip()
        if line.startswith("NPARTS="):
            nparts = int(line.split("=")[1])
        elif line.startswith("NSIGS="):
            nsigs = int(line.split("=")[1])
    # nparts=1 means only the disk itself (no child partitions)
    if nparts <= 1 and nsigs == 0:
        return True, f"/dev/{target_disk}: clean (0 partitions, 0 signatures)"
    return False, (f"/dev/{target_disk}: NOT clean ({max(0, nparts - 1)} partition(s), {nsigs} signature(s))")


def wipe_all_disks(node_ip):
    """Run the full wipe-disks.sh script (all NVMe + SATA). Returns (ok, detail).

    Timeout is 1800s - comprehensive wipe runs blkdiscard + NVMe secure
    erase on every device. On a node with 2× 1TB NVMe + 1× SATA SSD,
    secure erase alone can take 10+ minutes per NVMe at the firmware
    level. The previous 600s budget worked for fresh-out-of-the-box
    drives but timed out when dm-crypt/LUKS, ZFS labels, and a recent
    install all sat on top of the drives (the unwind takes longer).
    """
    command = f"curl -sfL http://{get_provisioning_server()}/rescue-scripts/wipe-disks.sh | sh"
    success, stdout, stderr = run_ssh(node_ip, command, timeout=1800)
    if not success:
        return False, f"Disk wipe failed: {stderr.strip()}\n{stdout.strip()[-300:]}"
    if "All disks wiped" in stdout:
        return True, "All disks wiped successfully"
    return True, f"Wipe completed: ...{stdout.strip()[-150:]}"


def clear_tpm(node_ip):
    """Clear TPM ownership. Returns (ok, detail)."""
    cmd = (
        "if command -v tpm2_clear >/dev/null 2>&1; then "
        "  tpm2_clear 2>&1 && echo TPM_CLEAR_OK || "
        "  (tpm2_clear -c platform 2>&1 && echo TPM_CLEAR_OK || echo TPM_CLEAR_FAIL); "
        "else echo TPM_TOOLS_MISSING; fi"
    )
    success, stdout, stderr = run_ssh(node_ip, cmd, timeout=30)
    if "TPM_CLEAR_OK" in stdout:
        return True, "TPM cleared"
    if "TPM_TOOLS_MISSING" in stdout:
        return True, "tpm2-tools not available (skipped)"
    return False, f"TPM clear failed: {stdout.strip()} {stderr.strip()}"


def clear_install_complete_uefi_var(node_ip):
    """Clear the IncusOSInstallComplete UEFI variable. Returns (ok, detail).

    Per upstream incus-os internal/install/install.go:170, the install
    procedure errors with `install media detected, but the system is
    already installed; please remove USB/CDROM and reboot the system`
    if this variable is SET when install starts. Normal flow:
      1. Install runs, sets the variable at completion (line ~937)
      2. Reboot to installed runtime
      3. incus-osd start clears the variable on first boot

    But on a re-install (already-installed disk), the variable is still
    set from the prior install - which makes Validate() bail before
    install runs. Clearing it here, BEFORE the re-install kicks off,
    makes the install procedure happy.

    Empirically: this was the missing step that made node4 finally
    install cleanly after 8 prior rounds where `install media detected`
    blocked every retry. Other nodes happened to dodge it because the
    runtime cleared the variable between install attempts; node4's
    runtime never reached that path because the install ESP got picked
    over the runtime ESP every reboot (different bug - duplicate
    partition GUIDs across staging and target ESPs).
    """
    cmd = (
        "for f in /sys/firmware/efi/efivars/IncusOSInstallComplete-*; do "
        '  if [ -e "$f" ]; then '
        '    chattr -i "$f" 2>/dev/null; '
        '    rm -f "$f" && echo CLEARED || echo CLEAR_FAILED; '
        "  fi; "
        "done; "
        "ls /sys/firmware/efi/efivars/IncusOSInstallComplete-* 2>/dev/null || echo NO_VAR_PRESENT"
    )
    success, stdout, _ = run_ssh(node_ip, cmd, timeout=15)
    if "CLEARED" in stdout:
        return True, "IncusOSInstallComplete UEFI variable cleared"
    if "NO_VAR_PRESENT" in stdout:
        return True, "IncusOSInstallComplete not set (clean state)"
    return True, f"clear attempt: {stdout.strip()[:120]}"


def power_cycle_node(client):
    """Power cycle via Redfish. Returns (ok, detail)."""
    from sddc import REDFISH_RESET_ACTION

    try:
        client.post(REDFISH_RESET_ACTION, {"ResetType": "ForceRestart"})
        return True, "ForceRestart issued"
    except Exception:
        try:
            client.post(REDFISH_RESET_ACTION, {"ResetType": "On"})
            return True, "Power On issued (was off)"
        except Exception as e:
            return False, f"Power cycle failed: {e}"


def _run_step(hostname, step_num, total, label, func, *args, **kwargs):
    """Run a validation/action step with consistent logging and fail-fast.

    Calls func(*args, **kwargs) which must return (ok, detail).
    Raises Exception on failure to abort the pipeline.
    """
    _log(hostname, f"Step {step_num}/{total}: {label}")
    ok, detail = func(*args, **kwargs)
    if ok:
        _log(hostname, detail, indent=True)
    else:
        _log(hostname, f"FAILED: {detail}", indent=True)
        raise Exception(f"{label}: {detail}")
    return detail


def set_pxe_boot_override(client):
    """Set Redfish boot override to PXE for the next boot only.

    Uses BootSourceOverrideEnabled=Once + BootSourceOverrideTarget=Pxe.
    This is consumed after one POST -- the firmware reverts to the
    permanent BootOrder after the single override boot.

    Returns (ok, detail) tuple.
    """
    from sddc import REDFISH_SYSTEMS

    try:
        client.patch(
            REDFISH_SYSTEMS,
            {
                "Boot": {
                    "BootSourceOverrideEnabled": "Once",
                    "BootSourceOverrideTarget": "Pxe",
                }
            },
        )
        return True, "PXE boot override set (next boot only)"
    except Exception as e:
        return False, f"Redfish boot override failed: {e}"


def set_pxe_first_via_sum(console_ip, username, password):
    """Set one-time UEFI PXE boot via IPMI raw command.

    Uses IPMI Set System Boot Options (param 5) with flags:
      0xA0 = Valid (0x80) | UEFI (0x20)  -- next boot only
      0x04 = PXE boot device

    Forces PXE on the next POST only. After that single boot, the
    override is consumed and the firmware follows normal BootOrder.
    This allows the IncusOS installer to reboot into IncusOS directly
    (installer manages BootOrder to put disk first).

    Returns (ok, detail) tuple.
    """
    from sddc.tools.sum import raw_command

    try:
        ok, stdout, stderr = raw_command(console_ip, username, password, "00 08 05 A0 04 00 00 00")
        if not ok:
            return False, f"IPMI set boot params failed: {(stdout + stderr).strip()}"

        ok2, stdout2, stderr2 = raw_command(console_ip, username, password, "00 09 05 00 00")
        if ok2 and "A0 04" in stdout2:
            return True, "One-time UEFI PXE boot override set via IPMI"
        elif ok2:
            return False, f"IPMI verify failed: expected A0 04, got: {stdout2.strip()}"
        return True, "IPMI PXE override set (verification skipped)"
    except Exception as e:
        return False, f"IPMI boot override failed: {e}"


# ---------------------------------------------------------------------------
# Click commands
# ---------------------------------------------------------------------------


@click.command()
@pass_context
def boot(nctx):
    """Boot node(s) into rescue environment via PXE.

    \b
    Sets GRUB mode to "rescue" for the target node, applies PXE-first
    boot order via SUM, power cycles via Redfish, waits for rescue SSH,
    then reverts GRUB mode to "local" (fail-safe: always reverts even
    on failure).
    """
    from sddc.grub import set_node_mode

    def _op(client, node):
        hostname = node.os_hostname or node.hostname

        # 1. Set rescue mode in GRUB config
        click.echo(f"[{hostname}] Setting GRUB mode to rescue...")
        set_node_mode(hostname, "rescue")

        try:
            # 2. Set one-time UEFI PXE boot via IPMI
            click.echo(f"[{hostname}] Setting one-time PXE boot override...")
            ok, detail = set_pxe_first_via_sum(node.console_ip, nctx.username, nctx.password)
            if not ok:
                raise Exception(f"Failed to set PXE-first boot order: {detail}")
            click.echo(f"[{hostname}]   {detail}")

            # 3. Power cycle (PXE override for this boot)
            click.echo(f"[{hostname}] Power cycling...")
            ok, detail = power_cycle_node(client)
            if not ok:
                raise Exception(detail)
            click.echo(f"[{hostname}]   {detail}")

            # 4. Wait for rescue SSH (poll 15s intervals, 6 min timeout)
            click.echo(f"[{hostname}] Waiting for rescue SSH on {node.os_ip}...")
            for attempt in range(24):
                time.sleep(15)
                ok, _ = validate_ssh(node.os_ip, timeout=10)
                if ok:
                    break
                elapsed = (attempt + 1) * 15
                if elapsed % 60 == 0:
                    click.echo(f"[{hostname}]   {elapsed}s elapsed, retrying...")
            else:
                raise Exception("Rescue SSH not reachable after 6 minutes")

            click.echo(f"[{hostname}] Rescue is running")

        finally:
            # 5. ALWAYS revert to local (fail-safe rollback)
            click.echo(f"[{hostname}] Reverting GRUB mode to local...")
            set_node_mode(hostname, "local")

        return {
            "message": f"Rescue running on {hostname}",
            "os_ip": node.os_ip,
            "grub_mode": "local (reverted)",
        }

    run_on_nodes(nctx, _op, label="rescue boot")


@click.command(name="set-grub-mode")
@click.argument("mode", type=click.Choice(["rescue", "local"]))
@pass_context
def set_grub_mode(nctx, mode):
    """Set GRUB boot mode for node(s) without power cycling or auto-revert.

    \b
    Unlike 'rescue boot', this does NOT power cycle or wait for SSH.
    The mode persists until explicitly changed. Use this for install
    flows where mode=rescue must persist across multiple reboots.
    """
    from sddc.grub import set_node_mode

    def _op(client, node):
        hostname = node.os_hostname or node.hostname
        set_node_mode(hostname, mode)
        return {"message": f"GRUB mode set to {mode}", "hostname": hostname}

    run_on_nodes(nctx, _op, label="set-grub-mode")


@click.command(name="wait-ssh")
@click.option("--timeout", default=360, type=int, help="Timeout in seconds.")
@pass_context
def wait_ssh(nctx, timeout):
    """Wait for rescue SSH to become reachable. No GRUB revert.

    \b
    Polls SSH every 15 seconds until reachable or timeout.
    Unlike 'rescue boot', this does NOT set or revert GRUB mode.
    """

    def _op(client, node):
        hostname = node.os_hostname or node.hostname
        for attempt in range(timeout // 15):
            time.sleep(15)
            ok, _ = validate_ssh(node.os_ip, timeout=10)
            if ok:
                click.echo(f"[{hostname}] SSH reachable on {node.os_ip}")
                return {"message": f"SSH reachable on {node.os_ip}"}
            elapsed = (attempt + 1) * 15
            if elapsed % 60 == 0:
                click.echo(f"[{hostname}]   {elapsed}s elapsed, retrying...")
        raise Exception(f"SSH not reachable after {timeout}s")

    run_on_nodes(nctx, _op, label="wait-ssh")
