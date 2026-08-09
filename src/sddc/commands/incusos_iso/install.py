"""IncusOS `install` command: NVMe staging + efibootmgr BootNext."""

import os

import click

from sddc.context import pass_context
from sddc.output import SddcError, print_multi_node_results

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
# install command (rewritten: NVMe staging + efibootmgr)
# ---------------------------------------------------------------------------


@click.command(name="install")
@click.option(
    "--iso-path", default=None, help="Path to per-node ISO (default: /var/www/html/images/incus-os-<hostname>.iso)."
)
@click.option("--skip-tpm-clear", is_flag=True, help="Skip TPM clear.")
@click.option(
    "--timeout", "api_timeout", default=INSTALL_API_TIMEOUT, type=int, help="Timeout waiting for Incus API (seconds)."
)
@pass_context
def install(nctx, iso_path, skip_tpm_clear, api_timeout):
    """Install IncusOS on node(s) already in rescue mode.

    \b
    Uses NVMe staging + efibootmgr BootNext (no virtual media/UefiCd).
    Node MUST be in rescue mode with SSH access before running this.

    \b
    Steps:
      1.  Verify rescue SSH is reachable
      2.  Verify rescue mode (not IncusOS)
      3.  Pre-flight: cleanup device-mapper
      4.  Clear TPM (required for Secure Boot installs)
      5.  Power cycle to rescue (firmware processes TPM clear)
      6.  Wait for rescue SSH
      7.  Stage installer on NVMe
      8.  Set efibootmgr BootNext for NVMe installer
      9.  Power cycle (installer runs)
     10.  Wait for IncusOS API or rescue SSH (dual-path)
          - SB path: installer -> IncusOS directly (API responds)
          - Non-SB path: installer -> PXE -> rescue (SSH responds)
     11-13. (rescue path only) Finalize boot, wipe NVMe, boot IncusOS
    """
    from sddc.commands.incusos_iso import (
        _check_apps_ready,
        _log_installed_version,
        _wait_for_api,
        _wait_for_api_or_rescue,
        _wait_for_apps,
    )
    from sddc.commands.rescue.boot_install import (
        cleanup_device_mapper,
        clear_tpm,
        power_cycle_node,
        validate_rescue_mode,
        validate_ssh,
    )
    from sddc.grub import set_node_mode

    if not nctx.nodes:
        raise SddcError("No nodes specified. Use --node, --nodes, or --all.", json_mode=nctx.json_mode)

    results = []
    for node in nctx.nodes:
        hostname = node.os_hostname or node.hostname
        node_ip = node.os_ip

        if not node_ip:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": "No os_ip configured",
                }
            )
            continue

        node_iso = iso_path or f"{_image_dir()}/incus-os-{hostname}.iso"
        if not os.path.exists(node_iso):
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": f"ISO not found: {node_iso}",
                }
            )
            continue

        try:
            client = nctx.get_client(node)
            click.echo(f"[{hostname}] Installing IncusOS via NVMe staging")

            TOTAL = 13

            try:
                # Step 1: Verify rescue SSH
                click.echo(f"[{hostname}] Step 1/{TOTAL}: Verifying rescue SSH...")
                ok, detail = validate_ssh(node_ip)
                if not ok:
                    raise Exception(f"Rescue SSH not reachable: {detail}")
                click.echo(f"[{hostname}]   {detail}")

                # Step 2: Verify rescue mode
                click.echo(f"[{hostname}] Step 2/{TOTAL}: Verifying rescue mode...")
                ok, detail = validate_rescue_mode(node_ip)
                if not ok:
                    raise Exception(f"Not in rescue mode: {detail}")
                click.echo(f"[{hostname}]   {detail}")

                # Step 3: Pre-flight: cleanup device-mapper
                click.echo(f"[{hostname}] Step 3/{TOTAL}: Cleaning up device-mapper...")
                ok, detail = cleanup_device_mapper(node_ip)
                if not ok:
                    raise Exception(f"Device-mapper cleanup failed: {detail}")
                click.echo(f"[{hostname}]   {detail}")

                # Step 4: Clear TPM (required for Secure Boot installs)
                if not skip_tpm_clear:
                    click.echo(f"[{hostname}] Step 4/{TOTAL}: Clearing TPM...")
                    ok, detail = clear_tpm(node_ip)
                    if not ok:
                        raise Exception(f"TPM clear failed: {detail}")
                    click.echo(f"[{hostname}]   {detail}")

                    # Step 5: Power cycle to rescue (firmware processes TPM clear)
                    click.echo(f"[{hostname}] Step 5/{TOTAL}: Power cycle (firmware processes TPM clear)...")
                    ok, detail = power_cycle_node(client)
                    if not ok:
                        raise Exception(f"Power cycle failed: {detail}")
                    click.echo(f"[{hostname}]   {detail}")

                    # Step 6: Wait for rescue SSH
                    click.echo(f"[{hostname}] Step 6/{TOTAL}: Waiting for rescue SSH...")
                    if not _wait_for_rescue_ssh(node_ip, timeout=180):
                        raise Exception("Rescue SSH not reachable after TPM clear reboot (180s)")
                    click.echo(f"[{hostname}]   Rescue SSH is up")
                else:
                    click.echo(f"[{hostname}] Steps 4-6/{TOTAL}: TPM clear SKIPPED (--skip-tpm-clear)")

                # Step 7: Stage installer on NVMe
                click.echo(f"[{hostname}] Step 7/{TOTAL}: Staging installer on NVMe...")
                _stage_nvme_installer(node_ip, node_iso)

                # Step 8: Set efibootmgr BootNext
                click.echo(f"[{hostname}] Step 8/{TOTAL}: Setting efibootmgr BootNext...")
                _set_efibootmgr_bootnext(node_ip)

                # Step 9: Power cycle (installer runs)
                click.echo(f"[{hostname}] Step 9/{TOTAL}: Power cycle (installer boots)...")
                ok, detail = power_cycle_node(client)
                if not ok:
                    raise Exception(f"Power cycle failed: {detail}")
                click.echo(f"[{hostname}]   {detail}")

                # Step 10: Wait for IncusOS API or rescue SSH (dual-path)
                click.echo(f"[{hostname}] Step 10/{TOTAL}: Waiting for post-install response...")
                click.echo(f"[{hostname}]   Polling IncusOS API and rescue SSH (timeout: {api_timeout}s)")
                click.echo(f"[{hostname}]   SB path: installer -> IncusOS directly")
                click.echo(f"[{hostname}]   Non-SB path: installer -> PXE -> rescue SSH")
                result = _wait_for_api_or_rescue(node_ip, api_timeout)

                if result == "api":
                    # SB path: installer changed BootOrder, node booted into IncusOS
                    click.echo(f"[{hostname}]   IncusOS API is up (installer managed BootOrder)")
                    _log_installed_version(hostname, node_ip)
                    # Check if apps are ready; if not, inject mirror CA
                    if not _check_apps_ready(node_ip):
                        click.echo(f"[{hostname}]   Waiting for apps to download from local mirror...")
                        _wait_for_apps(node_ip, hostname, timeout=600)
                    # Steps 11-13 not needed: boot order already correct, NVMe can be
                    # wiped later via API. Still revert GRUB to local so next PXE boot
                    # falls through to disk.
                    set_node_mode(hostname, "local")
                    _clear_ipmi_override(node.console_ip, nctx.username, nctx.password)

                elif result == "rescue":
                    # Non-SB path: proceed with finalize via rescue
                    click.echo(f"[{hostname}]   Rescue SSH is up")

                    # Step 11: Finalize BootOrder
                    click.echo(f"[{hostname}] Step 11/{TOTAL}: Finalizing BootOrder...")
                    _finalize_boot_order(node_ip)

                    # Step 12: Wipe NVMe staging
                    click.echo(f"[{hostname}] Step 12/{TOTAL}: Wiping NVMe staging...")
                    _wipe_nvme_staging(node_ip)

                    # Step 13: Switch to local + boot to IncusOS
                    click.echo(f"[{hostname}] Step 13/{TOTAL}: Switching to local, booting IncusOS...")
                    set_node_mode(hostname, "local")
                    _clear_ipmi_override(node.console_ip, nctx.username, nctx.password)
                    ok, detail = power_cycle_node(client)
                    if not ok:
                        raise Exception(f"Power cycle failed: {detail}")
                    click.echo(f"[{hostname}]   Waiting for Incus API (timeout: {api_timeout}s)...")
                    if not _wait_for_api(node_ip, api_timeout):
                        raise Exception(f"Incus API did not come up at {node_ip}:{_api_port()} within {api_timeout}s")
                    _log_installed_version(hostname, node_ip)
                    if not _check_apps_ready(node_ip):
                        click.echo(f"[{hostname}]   Waiting for apps to download from local mirror...")
                        _wait_for_apps(node_ip, hostname, timeout=600)

                else:
                    raise Exception(f"Neither IncusOS API nor rescue SSH reachable within {api_timeout}s")

            finally:
                # Safety net: always revert GRUB to local on exit
                try:
                    set_node_mode(hostname, "local")
                except Exception:
                    pass

            click.echo(f"[{hostname}] COMPLETE -- IncusOS installed successfully")
            results.append(
                {
                    "node": node.hostname,
                    "success": True,
                    "data": {
                        "message": f"IncusOS installed on {hostname}",
                        "os_ip": node_ip,
                        "iso": node_iso,
                    },
                }
            )

        except Exception as e:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": str(e),
                }
            )

    print_multi_node_results(results, json_mode=nctx.json_mode)
    if any(not r["success"] for r in results):
        raise click.exceptions.Exit(1)
