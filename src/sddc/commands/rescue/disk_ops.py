"""Disk operations: wipe-disks, disk-info."""

import click

from sddc.context import pass_context, run_on_nodes_ssh
from sddc.ssh import get_provisioning_server, run_ssh


@click.command()
@click.option("--confirm", is_flag=True, required=True, help="Required safety flag to confirm destructive disk wipe.")
@pass_context
def wipe_disks(nctx, confirm):
    """Wipe all NVMe and SATA disks on rescue node(s)."""

    def _op(node):
        if not node.os_ip:
            return {"node": node.hostname, "success": False, "error": "No os_ip configured"}

        command = f"curl -sfL http://{get_provisioning_server()}/rescue-scripts/wipe-disks.sh | sh"
        click.echo(f"[{node.hostname}] Wiping disks on {node.os_ip}...")
        success, stdout, stderr = run_ssh(node.os_ip, command)

        if success:
            return {
                "node": node.hostname,
                "success": True,
                "data": {"message": f"Disk wipe completed on {node.hostname}", "output": stdout.strip()},
            }
        else:
            return {
                "node": node.hostname,
                "success": False,
                "error": f"Wipe failed: {stderr.strip()}\n{stdout.strip()[-200:]}",
            }

    run_on_nodes_ssh(nctx, _op, label="wipe-disks")


@click.command()
@pass_context
def disk_info(nctx):
    """Run disk diagnostics on rescue node(s)."""

    def _op(node):
        if not node.os_ip:
            return {"node": node.hostname, "success": False, "error": "No os_ip configured"}

        command = f"curl -sfL http://{get_provisioning_server()}/rescue-scripts/disk-info.sh | sh"
        success, stdout, stderr = run_ssh(node.os_ip, command)

        if success:
            return {"node": node.hostname, "success": True, "data": {"output": stdout.strip()}}
        else:
            return {"node": node.hostname, "success": False, "error": f"Disk info failed: {stderr.strip()}"}

    run_on_nodes_ssh(nctx, _op, label="disk-info")
