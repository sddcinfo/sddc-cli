"""IncusOS `provision` command: rescue -> wipe -> NVMe install (e2e)."""

import os

import click

from sddc.context import pass_context
from sddc.output import SddcError, print_multi_node_results
from sddc.ssh import run_ssh

from ._core import (
    INSTALL_API_TIMEOUT,
    _api_port,
    _clear_ipmi_override,
    _finalize_boot_order,
    _image_dir,
    _set_efibootmgr_bootnext,
    _stage_nvme_installer,
    _wait_for_rescue_ssh,
    _wipe_nvme_staging,
)

# ---------------------------------------------------------------------------
# provision command (rewritten: NVMe staging + efibootmgr)
# ---------------------------------------------------------------------------


@click.command(name="provision")
@click.option("--skip-rescue-boot", is_flag=True, help="Skip rescue boot (already in rescue).")
@click.option("--skip-wipe", is_flag=True, help="Skip disk wipe (disks already clean).")
@click.option("--skip-tpm-clear", is_flag=True, help="Skip TPM clear.")
@click.option(
    "--timeout", "api_timeout", default=INSTALL_API_TIMEOUT, type=int, help="Timeout waiting for Incus API (seconds)."
)
@pass_context
def provision(nctx, skip_rescue_boot, skip_wipe, skip_tpm_clear, api_timeout):
    """Full end-to-end IncusOS provisioning: rescue -> wipe -> NVMe install.

    \b
    Steps:
      1.  Set GRUB mode to rescue
      2.  Power cycle (PXE -> GRUB rescue -> rescue SSH)
      3.  Wait for rescue SSH
      4.  Pre-flight: validate SSH, rescue mode, cleanup device-mapper
      5.  Set PXE-only BootOrder via efibootmgr (before wipe -- ESP still intact)
      6.  Wipe all disks (SDA + NVMe)
      7.  Verify disks clean
      8.  Clear TPM
      9.  Stage installer on NVMe
     10.  Set efibootmgr BootNext for NVMe ESP
     11.  Power cycle (installer runs)
     12.  Wait for IncusOS API or rescue SSH (dual-path)
          - SB path: installer -> IncusOS directly (API responds)
          - Non-SB path: installer -> PXE -> rescue (SSH responds)
     13-15. (rescue path only) Finalize boot, wipe NVMe, boot IncusOS

    \b
    GRUB stays in rescue mode from step 1 through step 14. It is ONLY
    set to local in step 15 (success) or the finally block (error).
    With Secure Boot, installer manages BootOrder and boots IncusOS
    directly -- steps 13-15 are skipped.

    \b
    Skip flags:
      --skip-rescue-boot Node is already in rescue
      --skip-wipe Disks are already clean
      --skip-tpm-clear Skip TPM ownership clear
    """
    from sddc.commands.incusos_iso import (
        _check_apps_ready,
        _log_installed_version,
        _wait_for_api,
        _wait_for_api_or_rescue,
        _wait_for_apps,
    )
    from sddc.commands.rescue.boot_install import (
        _log,
        _run_step,
        cleanup_device_mapper,
        clear_tpm,
        power_cycle_node,
        validate_disks_clean,
        validate_rescue_mode,
        validate_ssh,
        wipe_all_disks,
    )
    from sddc.grub import set_node_mode

    if not nctx.nodes:
        raise SddcError("No nodes specified. Use --node, --nodes, or --all.", json_mode=nctx.json_mode)

    TOTAL = 15
    results = []

    for node in nctx.nodes:
        hostname = node.os_hostname or node.hostname
        node_ip = node.os_ip
        target_disk = node.boot_disk or "sda"
        iso_path = f"{_image_dir()}/incus-os-{hostname}.iso"
        step = 0

        if not node_ip:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": "No os_ip configured",
                }
            )
            continue
        if not node.console_ip:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": "No console_ip (BMC) configured",
                }
            )
            continue
        if not os.path.exists(iso_path):
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": f"ISO not found: {iso_path} (run 'sddc incusos generate-iso' first)",
                }
            )
            continue

        steps_done = []
        click.echo(f"\n{'=' * 60}")
        click.echo(f"[{hostname}] Starting IncusOS provisioning")
        click.echo(f"[{hostname}] os_ip={node_ip} bmc={node.console_ip} target=/dev/{target_disk} iso={iso_path}")
        click.echo(f"{'=' * 60}")

        try:
            client = nctx.get_client(node)

            # Step 1: Set GRUB mode to rescue (persists through entire install)
            step = 1
            _log(hostname, f"Step {step}/{TOTAL}: Setting GRUB mode to rescue...")
            if not skip_rescue_boot:
                set_node_mode(hostname, "rescue")
            else:
                _log(hostname, "Rescue boot skipped, ensuring rescue mode...", indent=True)
                set_node_mode(hostname, "rescue")
            steps_done.append("grub_rescue")

            try:
                # Step 1b: Set one-time UEFI PXE boot via IPMI
                # Only needed when actually doing rescue boot (steps 2-3).
                # With --skip-rescue-boot, skip this to avoid conflicting
                # with BootNext at step 11 (both are one-time overrides).
                if not skip_rescue_boot:
                    from sddc.commands.rescue.boot_install import set_pxe_first_via_sum

                    _log(hostname, "Setting one-time PXE boot override...", indent=True)
                    ok, detail = set_pxe_first_via_sum(node.console_ip, nctx.username, nctx.password)
                    if not ok:
                        raise Exception(f"Failed to set PXE boot override: {detail}")
                    _log(hostname, detail, indent=True)

                # Step 2: Power cycle
                if not skip_rescue_boot:
                    step = 2
                    _run_step(hostname, step, TOTAL, "Power cycle (PXE -> rescue)", power_cycle_node, client)
                    steps_done.append("power_cycle_rescue")

                    # Step 3: Wait for rescue SSH
                    step = 3
                    _log(hostname, f"Step {step}/{TOTAL}: Waiting for rescue SSH on {node_ip}...")
                    if not _wait_for_rescue_ssh(node_ip, timeout=360):
                        raise Exception("Rescue SSH not reachable after 6 minutes")
                    _log(hostname, "Rescue SSH is up", indent=True)
                    steps_done.append("rescue_ssh")
                else:
                    _log(hostname, f"Steps 2-3/{TOTAL}: Rescue boot SKIPPED (--skip-rescue-boot)")
                    steps_done.append("rescue:skipped")

                # Step 4: Pre-flight checks
                step = 4
                _log(hostname, f"Step {step}/{TOTAL}: Pre-flight checks...")
                ok, detail = validate_ssh(node_ip)
                if not ok:
                    raise Exception(f"SSH check: {detail}")
                _log(hostname, f"SSH: {detail}", indent=True)

                ok, detail = validate_rescue_mode(node_ip)
                if not ok:
                    raise Exception(f"Mode check: {detail}")
                _log(hostname, f"Mode: {detail}", indent=True)

                ok, detail = cleanup_device_mapper(node_ip)
                if not ok:
                    raise Exception(f"DM cleanup: {detail}")
                _log(hostname, f"Device-mapper: {detail}", indent=True)
                steps_done.append("preflight")

                # Step 5: Set PXE-only BootOrder (BEFORE wipe -- ESP still intact on sda)
                step = 5
                _log(hostname, f"Step {step}/{TOTAL}: Setting PXE-only BootOrder...")
                ok, efi_out, stderr = run_ssh(node_ip, "efibootmgr -v", timeout=30)
                if not ok:
                    raise Exception(f"efibootmgr -v failed: {stderr.strip()}")
                from sddc.efi_utils import find_pxe_entry

                pxe_entry = find_pxe_entry(efi_out)
                if not pxe_entry:
                    raise Exception(f"No I350 PXE entry found. Entries:\n{efi_out}")
                ok, _, stderr = run_ssh(node_ip, f"efibootmgr -o {pxe_entry}", timeout=30)
                if not ok:
                    raise Exception(f"efibootmgr -o failed: {stderr.strip()}")
                _log(hostname, f"BootOrder set: {pxe_entry} (PXE only)", indent=True)
                steps_done.append("bootorder_pxe")

                # Step 6: Wipe disks
                step = 6
                if not skip_wipe:
                    _run_step(hostname, step, TOTAL, "Wipe all disks", wipe_all_disks, node_ip)
                    steps_done.append("wipe_disks")
                else:
                    _log(hostname, f"Step {step}/{TOTAL}: Disk wipe SKIPPED (--skip-wipe)")
                    steps_done.append("wipe_disks:skipped")

                # Step 7: Verify disks clean
                step = 7
                _run_step(
                    hostname,
                    step,
                    TOTAL,
                    f"Verify /dev/{target_disk} clean",
                    validate_disks_clean,
                    node_ip,
                    target_disk,
                )
                steps_done.append("disks_clean")

                # Step 8: Clear TPM + IncusOSInstallComplete UEFI variable
                step = 8
                if not skip_tpm_clear:
                    _run_step(hostname, step, TOTAL, "Clear TPM", clear_tpm, node_ip)
                    steps_done.append("tpm_clear")
                else:
                    _log(hostname, f"Step {step}/{TOTAL}: TPM clear SKIPPED (--skip-tpm-clear)")
                    steps_done.append("tpm_clear:skipped")

                # Always clear IncusOSInstallComplete here, after TPM. If a
                # prior install set the UEFI variable but the runtime never
                # got to clear it (boot loop / interrupted clean-staging /
                # half-baked install), the next install run will bail with
                # "install media detected, but the system is already
                # installed" before doing any work. Clearing this is cheap
                # and idempotent.
                from sddc.commands.rescue.boot_install import clear_install_complete_uefi_var

                ok, detail = clear_install_complete_uefi_var(node_ip)
                _log(hostname, detail, indent=True)
                steps_done.append("uefi_install_complete_cleared")

                # Step 9: Stage installer on NVMe
                step = 9
                _log(hostname, f"Step {step}/{TOTAL}: Staging installer on NVMe...")
                _stage_nvme_installer(node_ip, iso_path)
                steps_done.append("nvme_staged")

                # Step 10: Set efibootmgr BootNext
                step = 10
                _log(hostname, f"Step {step}/{TOTAL}: Setting efibootmgr BootNext...")
                _set_efibootmgr_bootnext(node_ip)
                steps_done.append("bootnext_set")

                # Step 11: Power cycle (installer runs)
                step = 11
                _run_step(hostname, step, TOTAL, "Power cycle (BootNext -> NVMe installer)", power_cycle_node, client)
                steps_done.append("power_cycle_install")

                # Step 12: Wait for IncusOS API or rescue SSH (dual-path)
                step = 12
                _log(hostname, f"Step {step}/{TOTAL}: Waiting for post-install response...")
                _log(hostname, f"Polling IncusOS API and rescue SSH (timeout: {api_timeout}s)", indent=True)
                result = _wait_for_api_or_rescue(node_ip, api_timeout)

                if result == "api":
                    _log(hostname, "IncusOS API is up (installer managed BootOrder)", indent=True)
                    _log_installed_version(hostname, node_ip)
                    if not _check_apps_ready(node_ip):
                        _log(hostname, "Waiting for apps to download from local mirror...", indent=True)
                        _wait_for_apps(node_ip, hostname, timeout=600)
                    # Steps 13-15 not needed: installer already set boot order
                    _clear_ipmi_override(node.console_ip, nctx.username, nctx.password)
                    steps_done.append("api_up")

                elif result == "rescue":
                    _log(hostname, "Rescue SSH is up", indent=True)
                    steps_done.append("rescue_ssh_post_install")

                    # Step 13: Finalize BootOrder
                    step = 13
                    _log(hostname, f"Step {step}/{TOTAL}: Finalizing BootOrder...")
                    _finalize_boot_order(node_ip)
                    steps_done.append("bootorder_final")

                    # Step 14: Wipe NVMe staging
                    step = 14
                    _log(hostname, f"Step {step}/{TOTAL}: Wiping NVMe staging...")
                    _wipe_nvme_staging(node_ip)
                    steps_done.append("nvme_wiped")

                    # Step 15: Revert GRUB to local + boot IncusOS
                    step = 15
                    _log(hostname, f"Step {step}/{TOTAL}: Switching GRUB to local, booting IncusOS...")
                    set_node_mode(hostname, "local")
                    _clear_ipmi_override(node.console_ip, nctx.username, nctx.password)
                    ok, detail = power_cycle_node(client)
                    if not ok:
                        raise Exception(f"Power cycle failed: {detail}")
                    _log(hostname, f"Waiting for Incus API (timeout: {api_timeout}s)...", indent=True)
                    _log(hostname, "Flow: Disk (first in BootOrder) -> IncusOS", indent=True)
                    if not _wait_for_api(node_ip, api_timeout):
                        raise Exception(f"Incus API did not come up at {node_ip}:{_api_port()} within {api_timeout}s")
                    _log(hostname, "Incus API is up", indent=True)
                    _log_installed_version(hostname, node_ip)
                    if not _check_apps_ready(node_ip):
                        _log(hostname, "Waiting for apps to download from local mirror...", indent=True)
                        _wait_for_apps(node_ip, hostname, timeout=600)
                    steps_done.append("api_up")

                else:
                    raise Exception(f"Neither IncusOS API nor rescue SSH reachable within {api_timeout}s")

            finally:
                # Safety net: always revert GRUB to local on exit
                try:
                    set_node_mode(hostname, "local")
                except Exception:
                    pass

            click.echo(f"[{hostname}] COMPLETE -- IncusOS provisioned successfully")
            results.append(
                {
                    "node": node.hostname,
                    "success": True,
                    "data": {
                        "message": f"IncusOS provisioned on {hostname}",
                        "steps": steps_done,
                        "os_ip": node_ip,
                        "iso": iso_path,
                    },
                }
            )

        except Exception as e:
            click.echo(f"[{hostname}] ABORT at step {step}/{TOTAL}: {e}", err=True)
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": f"Failed at step {step}/{TOTAL}: {e}",
                    "data": {"steps_completed": steps_done},
                }
            )

    # Final summary
    click.echo(f"\n{'=' * 60}")
    passed = [r for r in results if r["success"]]
    failed = [r for r in results if not r["success"]]
    if failed:
        click.echo(f"RESULT: {len(passed)}/{len(results)} succeeded, {len(failed)} FAILED")
        for r in failed:
            click.echo(f"  FAILED: {r['node']} -- {r['error']}")
        if nctx.json_mode:
            print_multi_node_results(results, json_mode=True)
        raise click.exceptions.Exit(1)
    else:
        click.echo(f"RESULT: All {len(results)} node(s) provisioned successfully")
        if nctx.json_mode:
            print_multi_node_results(results, json_mode=True)
