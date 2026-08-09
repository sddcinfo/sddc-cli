"""Raw IPMI command for rescue nodes."""

import click

from sddc.context import pass_context, run_on_nodes_ssh
from sddc.ssh import run_ssh


@click.command()
@click.argument("raw_cmd")
@pass_context
def ipmi_raw(nctx, raw_cmd):
    """Run raw ipmitool command on rescue node(s) in-band."""

    def _op(node):
        if not node.os_ip:
            return {"node": node.hostname, "success": False, "error": "No os_ip configured"}

        cmd = f"ipmitool {raw_cmd} 2>&1"
        success, stdout, stderr = run_ssh(node.os_ip, cmd)

        if success:
            return {"node": node.hostname, "success": True, "data": {"output": stdout.strip()}}
        else:
            return {
                "node": node.hostname,
                "success": False,
                "error": f"ipmitool failed: {stdout.strip()} {stderr.strip()}",
            }

    run_on_nodes_ssh(nctx, _op, label="ipmi-raw")
