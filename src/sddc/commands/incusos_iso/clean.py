"""IncusOS `clean-staging` command: recover from stuck post-install."""

import click

from sddc.context import pass_context
from sddc.output import SddcError, print_multi_node_results

from ._core import (
    _clear_ipmi_override,
    _finalize_boot_order,
    _wait_for_rescue_ssh,
    _wipe_nvme_staging,
)

# ---------------------------------------------------------------------------
# clean-staging command
# ---------------------------------------------------------------------------


@click.command(name="clean-staging")
@click.option(
    "--timeout", "api_timeout", default=600, type=int, help="Timeout waiting for IncusOS API after reboot (s)."
)
@pass_context
def clean_staging(nctx, api_timeout):
    """Recover from a stuck post-install state by wiping NVMe staging.

    \b
    What it does (per node):
      1. Boot node into rescue (PXE)
      2. Wipe NVMe staging partitions (nvme0n1, nvme1n1)
      3. Finalize EFI BootOrder: disk first, delete installer entry
      4. Switch GRUB back to local + power cycle into IncusOS
      5. Wait for IncusOS runtime API to respond on port 8443

    \b
    When to use this:
      - The runtime hit "install media detected" on first boot
        because the NVMe still carries the staging installer GPT.
      - As a defensive cleanup after any provision so the next reboot
        can't rediscover the staging install.

    \b
    Idempotent: safe to re-run. NVMe holds no live data on this cluster
    until the LINSTOR phase, so wiping NVMe never destroys persistent
    state at this stage.
    """
    from sddc.commands.incusos_iso import _log_installed_version, _wait_for_api
    from sddc.commands.rescue.boot_install import (
        _log,
        _run_step,
        cleanup_device_mapper,
        power_cycle_node,
        validate_rescue_mode,
        validate_ssh,
    )
    from sddc.grub import set_node_mode

    if not nctx.nodes:
        raise SddcError("No nodes specified. Use --node, --nodes, or --all.", json_mode=nctx.json_mode)

    TOTAL = 7
    results = []

    for node in nctx.nodes:
        hostname = node.os_hostname or node.hostname
        node_ip = node.os_ip
        step = 0

        if not node_ip or not node.console_ip:
            results.append({"node": node.hostname, "success": False, "error": "missing os_ip/console_ip"})
            continue

        click.echo(f"\n{'=' * 60}")
        click.echo(f"[{hostname}] clean-staging: os_ip={node_ip} bmc={node.console_ip}")
        click.echo(f"{'=' * 60}")

        try:
            client = nctx.get_client(node)

            # Step 1: GRUB to rescue
            step = 1
            _log(hostname, f"Step {step}/{TOTAL}: Setting GRUB mode to rescue...")
            set_node_mode(hostname, "rescue")

            # Step 2: Force PXE rescue boot
            step = 2
            from sddc.commands.rescue.boot_install import set_pxe_first_via_sum

            _log(hostname, f"Step {step}/{TOTAL}: Setting one-time PXE boot override...")
            ok, detail = set_pxe_first_via_sum(node.console_ip, nctx.username, nctx.password)
            if not ok:
                raise Exception(f"PXE override failed: {detail}")
            _run_step(hostname, step, TOTAL, "Power cycle (PXE -> rescue)", power_cycle_node, client)

            # Step 3: Wait for rescue SSH
            step = 3
            _log(hostname, f"Step {step}/{TOTAL}: Waiting for rescue SSH on {node_ip}...")
            if not _wait_for_rescue_ssh(node_ip, timeout=420):
                raise Exception("Rescue SSH not reachable within 7 minutes")
            ok, detail = validate_ssh(node_ip)
            if not ok:
                raise Exception(f"SSH check: {detail}")
            ok, detail = validate_rescue_mode(node_ip)
            if not ok:
                raise Exception(f"Rescue mode check: {detail}")
            cleanup_device_mapper(node_ip)
            _log(hostname, "Rescue SSH up, mode validated", indent=True)

            # Step 4: Wipe NVMe staging
            step = 4
            _log(hostname, f"Step {step}/{TOTAL}: Wiping NVMe staging...")
            _wipe_nvme_staging(node_ip)

            # Step 5: Finalize EFI BootOrder + delete installer entry
            step = 5
            _log(hostname, f"Step {step}/{TOTAL}: Finalizing EFI BootOrder...")
            _finalize_boot_order(node_ip)

            # Step 6: GRUB to local + clear IPMI override + power cycle
            step = 6
            _log(hostname, f"Step {step}/{TOTAL}: Switching GRUB to local, booting IncusOS...")
            set_node_mode(hostname, "local")
            _clear_ipmi_override(node.console_ip, nctx.username, nctx.password)
            ok, detail = power_cycle_node(client)
            if not ok:
                raise Exception(f"Power cycle failed: {detail}")

            # Step 7: Wait for IncusOS runtime API
            step = 7
            _log(hostname, f"Step {step}/{TOTAL}: Waiting for IncusOS API (timeout: {api_timeout}s)...")
            if not _wait_for_api(node_ip, api_timeout):
                raise Exception(f"IncusOS API did not come up within {api_timeout}s")
            _log(hostname, "IncusOS API is up", indent=True)
            _log_installed_version(hostname, node_ip)

            click.echo(f"[{hostname}] COMPLETE -- staging cleaned, runtime healthy")
            results.append({"node": node.hostname, "success": True, "data": {"os_ip": node_ip}})

        except Exception as e:
            click.echo(f"[{hostname}] ABORT at step {step}/{TOTAL}: {e}", err=True)
            try:
                set_node_mode(hostname, "local")
            except Exception:
                pass
            results.append({"node": node.hostname, "success": False, "error": f"step {step}/{TOTAL}: {e}"})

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
        click.echo(f"RESULT: All {len(results)} node(s) cleaned successfully")
        if nctx.json_mode:
            print_multi_node_results(results, json_mode=True)
