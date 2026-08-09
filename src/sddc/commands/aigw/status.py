"""``sddc aigw status`` - show the gateway endpoint, health, and Langfuse target."""

from __future__ import annotations

import click

from sddc.commands.aigw import _core as c
from sddc.commands.aigw._group import aigw


@aigw.command("status")
def status() -> None:
    """Report gateway deployment state, LAN endpoint, and Langfuse target."""
    if not c.deployment_exists():
        click.secho(f"AI gateway not deployed (no Deployment in '{c.NS}').", fg="yellow")
        click.echo("Bring it up with: sddc aigw up")
        return

    ready = c.pod_ready()
    ip = c.lan_ip()
    host = c.creds.get_credential("LANGFUSE_HOST") or "<unset>"

    click.secho("AI gateway", bold=True)
    click.echo(f"  Pod:              {'Ready' if ready else 'NOT Ready'}")
    click.echo(f"  Endpoint (LAN):   http://{ip}:{c.LAN_PORT}/v1")
    click.echo("  Upstream:         http://autosre-vllm-local.autosre.svc:8010/v1 (ClusterIP)")
    click.echo(f"  Langfuse target:  {host}")
    if not ready:
        click.echo(f"  Logs:             kubectl -n {c.NS} logs deploy/{c.APP}")
