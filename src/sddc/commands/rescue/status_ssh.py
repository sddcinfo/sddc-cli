"""Rescue status and SSH commands."""

import click

from sddc.context import pass_context, run_on_nodes_ssh
from sddc.ssh import run_ssh


@click.command()
@pass_context
def status(nctx):
    """Check if rescue environment is running on node(s)."""

    def _op(node):
        if not node.os_ip:
            return {"node": node.hostname, "success": False, "error": "No os_ip configured"}

        success, stdout, stderr = run_ssh(
            node.os_ip,
            "(grep DISTRIB_DESCRIPTION /etc/lsb-release 2>/dev/null | cut -d= -f2 | tr -d '\"' || cat /etc/alpine-release 2>/dev/null || echo unknown) && hostname && uptime",
        )

        if success and stdout.strip():
            lines = stdout.strip().split("\n")
            return {
                "node": node.hostname,
                "success": True,
                "data": {
                    "status": "RESCUE_RUNNING",
                    "os_version": lines[0] if lines else "unknown",
                    "hostname": lines[1] if len(lines) > 1 else "unknown",
                    "uptime": lines[2].strip() if len(lines) > 2 else "unknown",
                    "os_ip": node.os_ip,
                },
            }
        else:
            return {
                "node": node.hostname,
                "success": False,
                "error": f"Rescue not reachable at {node.os_ip}: {stderr.strip()}",
            }

    run_on_nodes_ssh(nctx, _op, label="rescue status")


@click.command()
@click.argument("cmd", nargs=-1, required=True)
@pass_context
def ssh_cmd(nctx, cmd):
    """Run arbitrary command(s) on rescue node(s) via SSH."""
    command_str = " ".join(cmd)

    def _op(node):
        if not node.os_ip:
            return {"node": node.hostname, "success": False, "error": "No os_ip configured"}

        success, stdout, stderr = run_ssh(node.os_ip, command_str)
        if success:
            return {"node": node.hostname, "success": True, "data": {"output": stdout.strip()}}
        else:
            return {"node": node.hostname, "success": False, "error": f"Command failed: {stderr.strip()}"}

    run_on_nodes_ssh(nctx, _op, label="ssh")
