"""install-node-exporters - bare-metal node_exporter via Ansible."""

from __future__ import annotations

import click

from sddc.output import SddcError
from sddc.tools.ansible import run_playbook

from ._group import monitoring


@monitoring.command(name="install-node-exporters")
@click.option("--limit", default="metrics_nodes", show_default=True, help="Ansible host pattern.")
@click.pass_context
def install_node_exporters(ctx, limit):
    """Install node_exporter on the bare-metal Incus + mgmt hosts.

    Codified + idempotent: runs the provisioning playbook against the
    `[metrics_nodes]` inventory group. This is what actually installs
    the agent that kube-prometheus-stack's `incus-nodes` job scrapes -
    runs at provision time and on-demand post-wipe.
    """
    click.echo("--- Installing node_exporter on bare-metal hosts ---")
    ok, out, err = run_playbook("node-exporter.yml", limit=limit, timeout=1200)
    if out:
        click.echo(out[-4000:])
    if not ok:
        raise SddcError(f"node-exporter playbook failed: {err.strip()[-500:]}")
    click.echo("node_exporter installed/converged on metrics_nodes")
