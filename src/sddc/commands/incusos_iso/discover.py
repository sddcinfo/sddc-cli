"""IncusOS `discover-disks` command: find boot disk by-id symlinks."""

import click

from sddc.config import DEFAULT_CONFIG_DIR
from sddc.context import pass_context
from sddc.output import SddcError, print_multi_node_results
from sddc.ssh import run_ssh

from ._core import _parse_disk_id, _update_nodes_json

# ---------------------------------------------------------------------------
# discover-disks command (unchanged)
# ---------------------------------------------------------------------------


@click.command(name="discover-disks")
@pass_context
def discover_disks(nctx):
    """Discover boot disk IDs from nodes via SSH.

    \b
    Connects to each node's os_ip via SSH, finds the /dev/disk/by-id/
    symlink for the boot disk (sda), and saves it to nodes.json as
    boot_disk_id. Prefers ata-* IDs over wwn-* IDs.

    \b
    Nodes must be running (IncusOS or rescue) with SSH access.
    """
    if not nctx.nodes:
        raise SddcError("No nodes specified. Use --node, --nodes, or --all.", json_mode=nctx.json_mode)

    results = []
    updated_ids = {}

    for node in nctx.nodes:
        if not node.os_ip:
            results.append(
                {
                    "node": node.hostname,
                    "success": False,
                    "error": "No os_ip configured",
                }
            )
            continue

        boot_dev = node.boot_disk or "sda"

        try:
            # List all by-id entries for the boot disk
            cmd = f"ls -la /dev/disk/by-id/ | grep -w {boot_dev}$"
            success, stdout, stderr = run_ssh(node.os_ip, cmd)

            if not success:
                raise RuntimeError(f"SSH failed: {stderr.strip()}")

            disk_id = _parse_disk_id(stdout, boot_dev)

            if disk_id:
                updated_ids[node.hostname] = disk_id
                results.append(
                    {
                        "node": node.hostname,
                        "success": True,
                        "data": {
                            "message": f"Discovered boot disk ID: {disk_id}",
                            "boot_disk": boot_dev,
                            "boot_disk_id": disk_id,
                        },
                    }
                )
            else:
                results.append(
                    {
                        "node": node.hostname,
                        "success": False,
                        "error": f"No disk ID found for /dev/{boot_dev}",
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

    if updated_ids:
        config_dir = nctx.config_dir or str(DEFAULT_CONFIG_DIR)
        _update_nodes_json(config_dir, updated_ids)
        click.echo(f"\nUpdated {len(updated_ids)} boot_disk_id(s) in nodes.json")

    print_multi_node_results(results, json_mode=nctx.json_mode)
    if any(not r["success"] for r in results):
        raise click.exceptions.Exit(1)
